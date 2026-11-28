import asyncio
import base64
import html
import logging
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

import httpx

from ado_triage_agent.config import Settings
from ado_triage_agent.models import CandidateWorkItem, TriageDecision

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
CANDIDATE_FIELDS = "System.Id,System.Title,System.State,System.WorkItemType,System.AreaPath"
APPROVAL_TAG = "needs-triage-approval"
AGENT_TAG = "triaged-by-agent"


def intake_ref_tag(source: str, external_ref: str) -> str:
    """Deterministic tag used as an idempotency marker for an upstream (source, ref) pair."""
    raw = re.sub(r"[^A-Za-z0-9._:-]", "_", f"{source}:{external_ref}")
    return f"ref:{raw}"[:200]


def _wiql_literal(value: str) -> str:
    return value.replace("'", "''")


class AzureDevOpsClient:
    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
        *,
        max_attempts: int = 3,
        retry_backoff_seconds: float = 0.5,
    ) -> None:
        self.org_url = settings.ado_org_url.rstrip("/")
        self.base_url = f"{self.org_url}/{quote(settings.ado_project)}"
        self.api_version = settings.ado_api_version
        self.lookback_days = settings.ado_duplicate_lookback_days
        self.max_candidates = settings.ado_max_candidates

        token = base64.b64encode(f":{settings.ado_pat.get_secret_value()}".encode()).decode()
        self._headers = {
            "Authorization": f"Basic {token}",
            "Accept": "application/json",
        }

        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=settings.http_timeout_seconds)
        self._max_attempts = max(1, max_attempts)
        self._backoff = retry_backoff_seconds

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def work_item_url(self, work_item_id: int) -> str:
        return f"{self.base_url}/_workitems/edit/{work_item_id}"

    # ------------------------------------------------------------------ HTTP

    async def _request(
        self,
        method: str,
        url: str,
        *,
        retry: bool,
        content_type: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send a request. Only idempotent/read-only calls (``retry=True``) are retried."""
        headers = dict(self._headers)
        if content_type:
            headers["Content-Type"] = content_type
        attempts = self._max_attempts if retry else 1

        for attempt in range(1, attempts + 1):
            try:
                resp = await self._client.request(method, url, headers=headers, **kwargs)
            except httpx.TransportError:
                if attempt == attempts:
                    raise
            else:
                if resp.status_code not in RETRYABLE_STATUS or attempt == attempts:
                    resp.raise_for_status()
                    return resp
            await asyncio.sleep(self._backoff * 2 ** (attempt - 1))
        raise RuntimeError("unreachable")  # pragma: no cover

    async def _run_wiql(self, wiql: str, top: int) -> list[int]:
        resp = await self._request(
            "POST",
            f"{self.base_url}/_apis/wit/wiql",
            retry=True,  # WIQL is a read-only query sent via POST
            content_type="application/json",
            params={"$top": top, "api-version": self.api_version},
            json={"query": wiql},
        )
        return [item["id"] for item in resp.json().get("workItems", [])][:top]

    async def _get_candidates(self, ids: list[int]) -> list[CandidateWorkItem]:
        if not ids:
            return []
        resp = await self._request(
            "GET",
            f"{self.base_url}/_apis/wit/workitems",
            retry=True,
            params={
                "ids": ",".join(str(i) for i in ids),
                "fields": CANDIDATE_FIELDS,
                "api-version": self.api_version,
            },
        )
        candidates: list[CandidateWorkItem] = []
        for raw in resp.json().get("value", []):
            fields = raw.get("fields", {})
            candidates.append(
                CandidateWorkItem(
                    id=raw["id"],
                    title=fields.get("System.Title", ""),
                    state=fields.get("System.State", ""),
                    work_item_type=fields.get("System.WorkItemType", ""),
                    area_path=fields.get("System.AreaPath", ""),
                )
            )
        return candidates

    # --------------------------------------------------------------- queries

    async def search_similar_work_items(
        self, keywords: list[str], top: int | None = None
    ) -> list[CandidateWorkItem]:
        top = top or self.max_candidates
        cleaned = [kw for kw in keywords if len(kw) >= 3][:8]
        if not cleaned:
            return []

        clauses = " OR ".join(f"[System.Title] CONTAINS '{_wiql_literal(kw)}'" for kw in cleaned)
        wiql = (
            "SELECT [System.Id] FROM WorkItems "
            "WHERE [System.TeamProject] = @project "
            "AND [System.State] <> 'Removed' "
            f"AND [System.ChangedDate] >= @Today - {self.lookback_days} "
            f"AND ({clauses}) "
            "ORDER BY [System.ChangedDate] DESC"
        )
        ids = await self._run_wiql(wiql, top)
        return await self._get_candidates(ids)

    async def find_work_item_by_ref_tag(self, tag: str) -> int | None:
        """Return the id of an existing work item carrying the idempotency tag, if any."""
        wiql = (
            "SELECT [System.Id] FROM WorkItems "
            "WHERE [System.TeamProject] = @project "
            f"AND [System.Tags] CONTAINS '{_wiql_literal(tag)}' "
            "ORDER BY [System.ChangedDate] DESC"
        )
        ids = await self._run_wiql(wiql, top=1)
        return ids[0] if ids else None

    # ---------------------------------------------------------------- writes

    async def create_work_item(
        self,
        decision: TriageDecision,
        source_meta: str,
        extra_tags: Iterable[str] = (),
    ) -> dict[str, Any]:
        # ADO tags are case-insensitive; dedupe case-insensitively, keep first spelling.
        tag_map: dict[str, str] = {}
        candidates = [*decision.tags, AGENT_TAG, *extra_tags]
        if decision.requires_human_approval:
            candidates.append(APPROVAL_TAG)
        for tag in candidates:
            tag = tag.strip()
            if tag:
                tag_map.setdefault(tag.lower(), tag)
        tags = sorted(tag_map.values(), key=str.lower)

        history = (
            f"<b>Automated Triage Rationale:</b> {html.escape(decision.triage_rationale)}"
            f"<br/><i>{html.escape(source_meta)}</i>"
        )
        patch_ops: list[dict[str, Any]] = [
            {"op": "add", "path": "/fields/System.Title", "value": decision.title},
            {
                "op": "add",
                "path": "/fields/System.Description",
                "value": decision.description_html,
            },
            {
                "op": "add",
                "path": "/fields/System.AreaPath",
                "value": decision.area_path,
            },
            {
                "op": "add",
                "path": "/fields/System.IterationPath",
                "value": decision.iteration_path,
            },
            {
                "op": "add",
                "path": "/fields/Microsoft.VSTS.Common.Priority",
                "value": decision.priority,
            },
            {"op": "add", "path": "/fields/System.Tags", "value": "; ".join(tags)},
            {"op": "add", "path": "/fields/System.History", "value": history},
        ]

        if decision.work_item_type == "Bug":
            if decision.repro_steps_html:
                patch_ops.append(
                    {
                        "op": "add",
                        "path": "/fields/Microsoft.VSTS.TCM.ReproSteps",
                        "value": decision.repro_steps_html,
                    }
                )
        elif decision.acceptance_criteria_html:
            patch_ops.append(
                {
                    "op": "add",
                    "path": "/fields/Microsoft.VSTS.Common.AcceptanceCriteria",
                    "value": decision.acceptance_criteria_html,
                }
            )

        if decision.duplicate_of_id is not None:
            patch_ops.append(
                {
                    "op": "add",
                    "path": "/relations/-",
                    "value": {
                        "rel": "System.LinkTypes.Related",
                        "url": f"{self.org_url}/_apis/wit/workItems/{decision.duplicate_of_id}",
                        "attributes": {"comment": "Possible duplicate flagged by triage agent"},
                    },
                }
            )

        resp = await self._request(
            "POST",
            f"{self.base_url}/_apis/wit/workitems/{quote('$' + decision.work_item_type, safe='$')}",
            retry=False,  # never retry a create: it could produce duplicate work items
            content_type="application/json-patch+json",
            params={"api-version": self.api_version},
            json=patch_ops,
        )
        return resp.json()

    async def add_duplicate_comment(
        self, target_id: int, raw_text: str, rationale: str, source_meta: str = ""
    ) -> dict[str, Any]:
        value = (
            "<b>Duplicate Intake Linked by Triage Agent:</b><br/>"
            f"Rationale: {html.escape(rationale)}<br/>"
            + (f"<i>{html.escape(source_meta)}</i><br/>" if source_meta else "")
            + f"<blockquote>{html.escape(raw_text)}</blockquote>"
        )
        resp = await self._request(
            "PATCH",
            f"{self.base_url}/_apis/wit/workitems/{target_id}",
            retry=False,
            content_type="application/json-patch+json",
            params={"api-version": self.api_version},
            json=[{"op": "add", "path": "/fields/System.History", "value": value}],
        )
        return resp.json()
