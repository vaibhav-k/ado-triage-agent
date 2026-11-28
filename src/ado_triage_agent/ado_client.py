import asyncio
import base64
import html
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

import httpx

from ado_triage_agent.config import Settings
from ado_triage_agent.models import CandidateWorkItem, TriageDecision

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
JSON = "application/json"
JSON_PATCH = "application/json-patch+json"
API_VERSION = "api-version"
MIN_TERM_LENGTH = 3
MAX_SEARCH_TERMS = 8
MAX_REF_TAG_LENGTH = 200

APPROVAL_TAG = "needs-triage-approval"
AGENT_TAG = "triaged-by-agent"

FIELD_TITLE = "System.Title"
FIELD_STATE = "System.State"
FIELD_TYPE = "System.WorkItemType"
FIELD_AREA = "System.AreaPath"
FIELD_ITERATION = "System.IterationPath"
FIELD_DESCRIPTION = "System.Description"
FIELD_TAGS = "System.Tags"
FIELD_HISTORY = "System.History"
FIELD_PRIORITY = "Microsoft.VSTS.Common.Priority"
FIELD_REPRO = "Microsoft.VSTS.TCM.ReproSteps"
FIELD_ACCEPTANCE = "Microsoft.VSTS.Common.AcceptanceCriteria"
CANDIDATE_FIELDS = ",".join(["System.Id", FIELD_TITLE, FIELD_STATE, FIELD_TYPE, FIELD_AREA])


def intake_ref_tag(source: str, external_ref: str) -> str:
    """Deterministic tag used as an idempotency marker for an upstream (source, ref) pair."""
    raw = re.sub(r"[^A-Za-z0-9._:-]", "_", f"{source}:{external_ref}")
    return f"ref:{raw}"[:MAX_REF_TAG_LENGTH]


def _wiql_literal(value: str) -> str:
    return value.replace("'", "''")


def _patch_add(path: str, value: Any) -> dict[str, Any]:
    return {"op": "add", "path": path, "value": value}


def _add_field(field: str, value: Any) -> dict[str, Any]:
    return _patch_add(f"/fields/{field}", value)


def _merge_tags(decision: TriageDecision, extra_tags: Iterable[str]) -> list[str]:
    """Union of model, agent and caller tags. ADO tags are case-insensitive: first spelling wins."""
    wanted = [*decision.tags, AGENT_TAG, *extra_tags]
    if decision.requires_human_approval:
        wanted.append(APPROVAL_TAG)
    unique: dict[str, str] = {}
    for tag in wanted:
        clean = tag.strip()
        if clean:
            unique.setdefault(clean.lower(), clean)
    return sorted(unique.values(), key=str.lower)


def _type_specific_ops(decision: TriageDecision) -> list[dict[str, Any]]:
    if decision.work_item_type == "Bug":
        if decision.repro_steps_html:
            return [_add_field(FIELD_REPRO, decision.repro_steps_html)]
        return []
    if decision.acceptance_criteria_html:
        return [_add_field(FIELD_ACCEPTANCE, decision.acceptance_criteria_html)]
    return []


def _related_link_op(org_url: str, target_id: int) -> dict[str, Any]:
    return _patch_add(
        "/relations/-",
        {
            "rel": "System.LinkTypes.Related",
            "url": f"{org_url}/_apis/wit/workItems/{target_id}",
            "attributes": {"comment": "Possible duplicate flagged by triage agent"},
        },
    )


def _history_html(rationale: str, source_meta: str) -> str:
    return (
        f"<b>Automated Triage Rationale:</b> {html.escape(rationale)}"
        f"<br/><i>{html.escape(source_meta)}</i>"
    )


def _duplicate_comment_html(raw_text: str, rationale: str, source_meta: str) -> str:
    parts = [
        "<b>Duplicate Intake Linked by Triage Agent:</b><br/>",
        f"Rationale: {html.escape(rationale)}<br/>",
    ]
    if source_meta:
        parts.append(f"<i>{html.escape(source_meta)}</i><br/>")
    parts.append(f"<blockquote>{html.escape(raw_text)}</blockquote>")
    return "".join(parts)


def _build_search_wiql(terms: list[str], lookback_days: int) -> str:
    clauses = " OR ".join(f"[{FIELD_TITLE}] CONTAINS '{_wiql_literal(term)}'" for term in terms)
    return (
        "SELECT [System.Id] FROM WorkItems "
        "WHERE [System.TeamProject] = @project "
        f"AND [{FIELD_STATE}] <> 'Removed' "
        f"AND [System.ChangedDate] >= @Today - {lookback_days} "
        f"AND ({clauses}) "
        "ORDER BY [System.ChangedDate] DESC"
    )


def _to_candidate(raw: dict[str, Any]) -> CandidateWorkItem:
    fields = raw.get("fields", {})
    return CandidateWorkItem(
        id=raw["id"],
        title=fields.get(FIELD_TITLE, ""),
        state=fields.get(FIELD_STATE, ""),
        work_item_type=fields.get(FIELD_TYPE, ""),
        area_path=fields.get(FIELD_AREA, ""),
    )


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
        self._headers = {"Authorization": f"Basic {token}", "Accept": JSON}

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

    async def _try_once(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        options: dict[str, Any],
        *,
        is_last: bool,
    ) -> httpx.Response | None:
        """One attempt. Returns None when the failure is transient and another try is allowed."""
        try:
            resp = await self._client.request(method, url, headers=headers, **options)
        except httpx.TransportError:
            if is_last:
                raise
            return None
        if resp.status_code in RETRYABLE_STATUS and not is_last:
            return None
        resp.raise_for_status()
        return resp

    async def _request(
        self,
        method: str,
        url: str,
        *,
        retry: bool,
        content_type: str | None = None,
        **options: Any,
    ) -> httpx.Response:
        """Send a request. Only idempotent/read-only calls (``retry=True``) are retried."""
        headers = dict(self._headers)
        if content_type:
            headers["Content-Type"] = content_type
        attempts = self._max_attempts if retry else 1

        for attempt in range(1, attempts + 1):
            resp = await self._try_once(method, url, headers, options, is_last=attempt == attempts)
            if resp is not None:
                return resp
            await asyncio.sleep(self._backoff * 2 ** (attempt - 1))
        raise RuntimeError("retry loop exited without a response")  # pragma: no cover

    async def _run_wiql(self, wiql: str, top: int) -> list[int]:
        resp = await self._request(
            "POST",
            f"{self.base_url}/_apis/wit/wiql",
            retry=True,  # WIQL is a read-only query sent via POST
            content_type=JSON,
            params={"$top": top, API_VERSION: self.api_version},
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
                API_VERSION: self.api_version,
            },
        )
        return [_to_candidate(raw) for raw in resp.json().get("value", [])]

    # --------------------------------------------------------------- queries

    async def search_similar_work_items(
        self, keywords: list[str], top: int | None = None
    ) -> list[CandidateWorkItem]:
        terms = [kw for kw in keywords if len(kw) >= MIN_TERM_LENGTH][:MAX_SEARCH_TERMS]
        if not terms:
            return []
        ids = await self._run_wiql(
            _build_search_wiql(terms, self.lookback_days), top or self.max_candidates
        )
        return await self._get_candidates(ids)

    async def find_work_item_by_ref_tag(self, tag: str) -> int | None:
        """Return the id of an existing work item carrying the idempotency tag, if any."""
        wiql = (
            "SELECT [System.Id] FROM WorkItems "
            "WHERE [System.TeamProject] = @project "
            f"AND [{FIELD_TAGS}] CONTAINS '{_wiql_literal(tag)}' "
            "ORDER BY [System.ChangedDate] DESC"
        )
        ids = await self._run_wiql(wiql, top=1)
        return ids[0] if ids else None

    # ---------------------------------------------------------------- writes

    def _build_create_ops(
        self, decision: TriageDecision, source_meta: str, extra_tags: Iterable[str]
    ) -> list[dict[str, Any]]:
        ops = [
            _add_field(FIELD_TITLE, decision.title),
            _add_field(FIELD_DESCRIPTION, decision.description_html),
            _add_field(FIELD_AREA, decision.area_path),
            _add_field(FIELD_ITERATION, decision.iteration_path),
            _add_field(FIELD_PRIORITY, decision.priority),
            _add_field(FIELD_TAGS, "; ".join(_merge_tags(decision, extra_tags))),
            _add_field(FIELD_HISTORY, _history_html(decision.triage_rationale, source_meta)),
            *_type_specific_ops(decision),
        ]
        if decision.duplicate_of_id is not None:
            ops.append(_related_link_op(self.org_url, decision.duplicate_of_id))
        return ops

    async def create_work_item(
        self,
        decision: TriageDecision,
        source_meta: str,
        extra_tags: Iterable[str] = (),
    ) -> dict[str, Any]:
        type_segment = quote(f"${decision.work_item_type}", safe="$")
        resp = await self._request(
            "POST",
            f"{self.base_url}/_apis/wit/workitems/{type_segment}",
            retry=False,  # never retry a create: it could produce duplicate work items
            content_type=JSON_PATCH,
            params={API_VERSION: self.api_version},
            json=self._build_create_ops(decision, source_meta, extra_tags),
        )
        return resp.json()

    async def add_duplicate_comment(
        self, target_id: int, raw_text: str, rationale: str, source_meta: str = ""
    ) -> dict[str, Any]:
        value = _duplicate_comment_html(raw_text, rationale, source_meta)
        resp = await self._request(
            "PATCH",
            f"{self.base_url}/_apis/wit/workitems/{target_id}",
            retry=False,
            content_type=JSON_PATCH,
            params={API_VERSION: self.api_version},
            json=[_add_field(FIELD_HISTORY, value)],
        )
        return resp.json()
