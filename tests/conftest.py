import json
import secrets
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from pydantic_settings import SettingsConfigDict

from ado_triage_agent.ado_client import AzureDevOpsClient
from ado_triage_agent.config import Settings
from ado_triage_agent.models import CandidateWorkItem, TriageDecision

ADO_HOST = "dev.azure.com"
PROJECT = "Demo"
CHECKOUT_AREA = f"{PROJECT}\\Checkout"
ADO_BASE_PATH = f"/example/{PROJECT}/_apis/wit"

# Route path suffixes (relative to ADO_BASE_PATH) and request-body paths.
WIQL_PATH = "/wiql"
WORKITEMS_PATH = "/workitems"
BUG_PATH = "/workitems/$Bug"
TAGS_FIELD = "/fields/System.Tags"
HISTORY_FIELD = "/fields/System.History"
RELATIONS_PATH = "/relations/-"
INTAKE_URL = "/webhooks/intake"
JSON_PATCH = "application/json-patch+json"

# Random per test run, so no credential-like literal lives in the source.
WEBHOOK_SECRET = secrets.token_urlsafe(24)


class IsolatedSettings(Settings):
    """Settings that never read a developer's real .env file."""

    model_config = SettingsConfigDict(env_file=None)


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "ado_org_url": "https://dev.azure.com/example",
        "ado_project": PROJECT,
        "ado_pat": SecretStr("fake-pat"),
        "ado_default_area_path": PROJECT,
        "ado_default_iteration_path": PROJECT,
        "azure_openai_endpoint": "https://example.openai.azure.com",
        "azure_openai_api_key": SecretStr("test-key"),
        "azure_openai_deployment": "gpt-4o-mini",
        "webhook_secret": SecretStr(WEBHOOK_SECRET),
        "dry_run": False,
    }
    values.update(overrides)
    return IsolatedSettings(**values)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def ado_mock() -> Iterator[respx.MockRouter]:
    """Active respx router. Unmatched outbound requests fail the test."""
    with respx.mock(using="httpcore", assert_all_called=False) as router:
        yield router


@pytest.fixture
async def ado(settings: Settings) -> AsyncIterator[AzureDevOpsClient]:
    client = AzureDevOpsClient(settings, retry_backoff_seconds=0)
    try:
        yield client
    finally:
        await client.aclose()


def ado_route(router: respx.MockRouter, method: str, path_suffix: str) -> respx.Route:
    return router.route(method=method, host=ADO_HOST, path=f"{ADO_BASE_PATH}{path_suffix}")


def sent_json(route: respx.Route) -> Any:
    """JSON body of the most recent request that hit ``route``."""
    return json.loads(route.calls.last.request.content)


def op_values(ops: list[dict[str, Any]]) -> dict[str, Any]:
    return {op["path"]: op.get("value") for op in ops}


def sent_tags(route: respx.Route) -> list[str]:
    return op_values(sent_json(route))[TAGS_FIELD].split("; ")


def make_decision(**overrides: Any) -> TriageDecision:
    data: dict[str, Any] = {
        "work_item_type": "Bug",
        "title": "Checkout fails with 502 on expired token",
        "description_html": "<p>502 returned during checkout.</p>",
        "repro_steps_html": "<ol><li>Wait for token expiry</li><li>Submit order</li></ol>",
        "area_path": CHECKOUT_AREA,
        "iteration_path": f"{PROJECT}\\Sprint 1",
        "priority": 2,
        "tags": ["checkout", "auth"],
        "duplicate_of_id": None,
        "confidence": 0.95,
        "requires_human_approval": False,
        "triage_rationale": "Production checkout failure mapped to Checkout area.",
    }
    data.update(overrides)
    return TriageDecision.model_validate(data)


def make_candidate(item_id: int = 7, **overrides: Any) -> CandidateWorkItem:
    data: dict[str, Any] = {
        "id": item_id,
        "title": "Checkout 502",
        "state": "Active",
        "work_item_type": "Bug",
        "area_path": CHECKOUT_AREA,
    }
    data.update(overrides)
    return CandidateWorkItem.model_validate(data)


def ado_item(item_id: int, title: str = "Checkout 502") -> dict[str, Any]:
    """An Azure DevOps work item as returned by GET /workitems."""
    return {
        "id": item_id,
        "fields": {
            "System.Title": title,
            "System.State": "Active",
            "System.WorkItemType": "Bug",
            "System.AreaPath": CHECKOUT_AREA,
        },
    }


def wiql_ids(*ids: int) -> dict[str, Any]:
    """A WIQL query response listing the given work item ids."""
    return {"workItems": [{"id": i} for i in ids]}


def items_response(*items: dict[str, Any]) -> dict[str, Any]:
    """A GET /workitems response."""
    return {"value": list(items)}


def json_response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=payload)
