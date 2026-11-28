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
ADO_BASE_PATH = "/example/Demo/_apis/wit"
WEBHOOK_SECRET = "s3cret-" + "x" * 24


class IsolatedSettings(Settings):
    """Settings that never read a developer's real .env file."""

    model_config = SettingsConfigDict(env_file=None)


@pytest.fixture
def settings() -> Settings:
    return IsolatedSettings(
        ado_org_url="https://dev.azure.com/example",
        ado_project="Demo",
        ado_pat=SecretStr("fake-pat"),
        ado_default_area_path="Demo",
        ado_default_iteration_path="Demo",
        openai_api_key=SecretStr("sk-test"),
        webhook_secret=SecretStr(WEBHOOK_SECRET),
        dry_run=False,
    )


@pytest.fixture
def ado_mock():
    """Active respx router. Unmatched outbound requests fail the test."""
    with respx.mock(using="httpcore", assert_all_called=False) as router:
        yield router


@pytest.fixture
async def ado(settings):
    client = AzureDevOpsClient(settings, retry_backoff_seconds=0)
    yield client
    await client.aclose()


def ado_route(router, method: str, path_suffix: str):
    return router.route(method=method, host=ADO_HOST, path=f"{ADO_BASE_PATH}{path_suffix}")


def make_decision(**overrides) -> TriageDecision:
    data: dict[str, Any] = dict(
        work_item_type="Bug",
        title="Checkout fails with 502 on expired token",
        description_html="<p>502 returned during checkout.</p>",
        repro_steps_html="<ol><li>Wait for token expiry</li><li>Submit order</li></ol>",
        area_path="Demo\\Checkout",
        iteration_path="Demo\\Sprint 1",
        priority=2,
        tags=["checkout", "auth"],
        duplicate_of_id=None,
        confidence=0.95,
        requires_human_approval=False,
        triage_rationale="Production checkout failure mapped to Checkout area.",
    )
    data.update(overrides)
    return TriageDecision.model_validate(data)


def make_candidate(id: int = 7, **overrides) -> CandidateWorkItem:
    data: dict[str, Any] = dict(
        id=id,
        title="Checkout 502",
        state="Active",
        work_item_type="Bug",
        area_path="Demo\\Checkout",
    )
    data.update(overrides)
    return CandidateWorkItem.model_validate(data)


def json_response(payload: dict, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=payload)
