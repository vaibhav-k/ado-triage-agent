import asyncio
from collections.abc import AsyncIterator
from typing import Any, Protocol

import httpx
import pytest
import respx

from ado_triage_agent.ado_client import AzureDevOpsClient
from ado_triage_agent.config import Settings
from ado_triage_agent.main import create_app
from ado_triage_agent.models import CandidateWorkItem, IntakeRequest, TriageDecision
from tests.conftest import (
    BUG_PATH,
    INTAKE_URL,
    RELATIONS_PATH,
    WEBHOOK_SECRET,
    WIQL_PATH,
    WORKITEMS_PATH,
    ado_item,
    ado_route,
    items_response,
    json_response,
    make_decision,
    sent_json,
    sent_tags,
    wiql_ids,
)

AUTH_HEADER = "Authorization"
AUTH = {"X-Webhook-Token": WEBHOOK_SECRET}
RAW_TEXT = "raw_text"
DRY_RUN = {"dry_run": True}
PAYLOAD = {
    "source": "support-portal",
    "reporter": "alex@example.com",
    RAW_TEXT: "Customers on Safari get a 502 Bad Gateway when applying a promo code.",
}
WITH_REF = {**PAYLOAD, "external_ref": "SUP-1042"}
ACTION = "action_taken"
WORK_ITEM_ID = "work_item_id"
EMPTY_RESULT: dict[str, Any] = wiql_ids()
DUPLICATE_PATH = f"{WORKITEMS_PATH}/7"


class StubEngine:
    """Replaces the LLM; guardrails are covered separately in test_guardrails.py."""

    def __init__(self, decision: TriageDecision) -> None:
        self.decision = decision
        self.calls = 0
        self.error: Exception | None = None

    async def evaluate(
        self, _intake: IntakeRequest, _candidates: list[CandidateWorkItem]
    ) -> TriageDecision:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.decision


class ApiFactory(Protocol):
    def __call__(
        self,
        decision: TriageDecision | None = None,
        app_settings: Settings | None = None,
    ) -> tuple[httpx.AsyncClient, StubEngine]: ...


@pytest.fixture
async def make_api(settings: Settings) -> AsyncIterator[ApiFactory]:
    opened: list[tuple[httpx.AsyncClient, AzureDevOpsClient]] = []

    def factory(
        decision: TriageDecision | None = None, app_settings: Settings | None = None
    ) -> tuple[httpx.AsyncClient, StubEngine]:
        cfg = app_settings or settings
        ado = AzureDevOpsClient(cfg, retry_backoff_seconds=0)
        engine = StubEngine(decision or make_decision())
        app = create_app(cfg, ado_client=ado, triage_engine=engine)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        opened.append((client, ado))
        return client, engine

    yield factory
    for client, ado in opened:
        await client.aclose()
        await ado.aclose()


def mock_search(router: respx.MockRouter, ids: tuple[int, ...] = ()) -> None:
    """Mock the keyword search (one WIQL call + the item fetch)."""
    ado_route(router, "POST", WIQL_PATH).respond(json=wiql_ids(*ids))
    ado_route(router, "GET", WORKITEMS_PATH).respond(json=items_response(*map(ado_item, ids)))


# --------------------------------------------------------------------- auth


async def test_health_is_public(make_api: ApiFactory) -> None:
    client, _ = make_api()
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


async def test_root_redirects_to_docs(make_api: ApiFactory) -> None:
    client, _ = make_api()
    resp = await client.get("/")
    assert resp.status_code == 307
    assert resp.headers["location"] == "/docs"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Webhook-Token": "wrong"},
        {AUTH_HEADER: "Bearer wrong"},
        {AUTH_HEADER: WEBHOOK_SECRET},
    ],
)
async def test_intake_rejects_bad_credentials(
    make_api: ApiFactory, ado_mock: respx.MockRouter, headers: dict[str, str]
) -> None:
    client, engine = make_api()
    resp = await client.post(INTAKE_URL, json=PAYLOAD, headers=headers)
    assert resp.status_code == 401
    assert engine.calls == 0
    assert len(ado_mock.calls) == 0  # nothing reached Azure DevOps


async def test_intake_accepts_bearer_token(
    make_api: ApiFactory, ado_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_search(ado_mock)
    client, _ = make_api(app_settings=settings.model_copy(update=DRY_RUN))
    resp = await client.post(
        INTAKE_URL, json=PAYLOAD, headers={AUTH_HEADER: f"Bearer {WEBHOOK_SECRET}"}
    )
    assert resp.status_code == 200


async def test_non_ascii_token_does_not_crash(make_api: ApiFactory) -> None:
    client, _ = make_api()
    resp = await client.post(
        INTAKE_URL,
        json=PAYLOAD,
        headers=[(b"x-webhook-token", "pässwörd".encode("latin-1"))],
    )
    assert resp.status_code == 401


async def test_payload_validation(make_api: ApiFactory) -> None:
    client, _ = make_api()
    resp = await client.post(INTAKE_URL, json={"source": "x", RAW_TEXT: "hi"}, headers=AUTH)
    assert resp.status_code == 422


# ------------------------------------------------------------------- flows


async def test_dry_run_makes_no_writes(
    make_api: ApiFactory, ado_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_search(ado_mock)
    create = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 1})
    client, _ = make_api(app_settings=settings.model_copy(update=DRY_RUN))

    resp = await client.post(INTAKE_URL, json=PAYLOAD, headers=AUTH)

    assert resp.status_code == 200
    assert resp.json()[ACTION] == "dry_run"
    assert create.call_count == 0


async def test_creates_work_item(make_api: ApiFactory, ado_mock: respx.MockRouter) -> None:
    mock_search(ado_mock)
    html_href = "https://dev.azure.com/example/Demo/_workitems/edit/101"
    create = ado_route(ado_mock, "POST", BUG_PATH).respond(
        json={"id": 101, "_links": {"html": {"href": html_href}}}
    )
    client, engine = make_api()

    resp = await client.post(INTAKE_URL, json=PAYLOAD, headers=AUTH)

    body = resp.json()
    assert resp.status_code == 200
    assert body[ACTION] == "created"
    assert body[WORK_ITEM_ID] == 101
    assert body["work_item_url"] == html_href
    assert engine.calls == 1
    assert create.call_count == 1


async def test_human_approval_is_queued_and_tagged(
    make_api: ApiFactory, ado_mock: respx.MockRouter
) -> None:
    mock_search(ado_mock)
    create = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 102})
    client, _ = make_api(make_decision(priority=1, requires_human_approval=True))

    resp = await client.post(INTAKE_URL, json=PAYLOAD, headers=AUTH)

    assert resp.json()[ACTION] == "queued_for_approval"
    assert "needs-triage-approval" in sent_tags(create)
    # URL falls back to a constructed link when ADO omits _links
    assert resp.json()["work_item_url"].endswith("/_workitems/edit/102")


async def test_confident_duplicate_comments_on_existing_item(
    make_api: ApiFactory, ado_mock: respx.MockRouter
) -> None:
    mock_search(ado_mock, ids=(7,))
    patch = ado_route(ado_mock, "PATCH", DUPLICATE_PATH).respond(json={"id": 7})
    create = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 1})
    client, _ = make_api(make_decision(duplicate_of_id=7, requires_human_approval=False))
    payload = {**PAYLOAD, RAW_TEXT: "<script>alert(1)</script> checkout 502 on promo"}

    resp = await client.post(INTAKE_URL, json=payload, headers=AUTH)

    assert resp.json()[ACTION] == "linked_duplicate"
    assert resp.json()[WORK_ITEM_ID] == 7
    assert create.call_count == 0
    assert b"<script>" not in patch.calls.last.request.content


async def test_uncertain_duplicate_creates_flagged_item_and_never_touches_target(
    make_api: ApiFactory, ado_mock: respx.MockRouter
) -> None:
    mock_search(ado_mock, ids=(7,))
    patch = ado_route(ado_mock, "PATCH", DUPLICATE_PATH).respond(json={"id": 7})
    create = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 103})
    client, _ = make_api(make_decision(duplicate_of_id=7, requires_human_approval=True))

    resp = await client.post(INTAKE_URL, json=PAYLOAD, headers=AUTH)

    assert resp.json()[ACTION] == "queued_for_approval"
    assert patch.call_count == 0
    assert any(op["path"] == RELATIONS_PATH for op in sent_json(create))


# ------------------------------------------------------------- idempotency


async def test_repeated_external_ref_is_not_reprocessed(
    make_api: ApiFactory, ado_mock: respx.MockRouter
) -> None:
    ado_route(ado_mock, "POST", WIQL_PATH).respond(json=wiql_ids(55))
    create = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 1})
    client, engine = make_api()

    resp = await client.post(INTAKE_URL, json=WITH_REF, headers=AUTH)

    assert resp.json()[ACTION] == "already_processed"
    assert resp.json()[WORK_ITEM_ID] == 55
    assert engine.calls == 0
    assert create.call_count == 0


async def test_new_external_ref_tags_created_item(
    make_api: ApiFactory, ado_mock: respx.MockRouter
) -> None:
    wiql = ado_route(ado_mock, "POST", WIQL_PATH)
    wiql.side_effect = [json_response(EMPTY_RESULT), json_response(EMPTY_RESULT)]
    create = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 104})
    client, _ = make_api()

    resp = await client.post(INTAKE_URL, json=WITH_REF, headers=AUTH)

    assert resp.json()[ACTION] == "created"
    assert "ref:support-portal:SUP-1042" in sent_tags(create)


async def test_concurrent_duplicate_delivery_gets_409(
    make_api: ApiFactory, ado_mock: respx.MockRouter
) -> None:
    started, gate = asyncio.Event(), asyncio.Event()

    async def slow_wiql(_request: httpx.Request) -> httpx.Response:
        started.set()
        await gate.wait()
        return httpx.Response(200, json=EMPTY_RESULT)

    ado_route(ado_mock, "POST", WIQL_PATH).mock(side_effect=slow_wiql)
    ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 105})
    client, _ = make_api()
    payload = {**PAYLOAD, "external_ref": "SUP-9"}

    first = asyncio.create_task(client.post(INTAKE_URL, json=payload, headers=AUTH))
    await started.wait()
    second = await client.post(INTAKE_URL, json=payload, headers=AUTH)
    gate.set()
    first_resp = await first

    assert second.status_code == 409
    assert first_resp.status_code == 200


# ---------------------------------------------------------- error handling


async def test_ado_failure_returns_generic_502(
    make_api: ApiFactory, ado_mock: respx.MockRouter
) -> None:
    ado_route(ado_mock, "POST", WIQL_PATH).respond(500, text="internal pat=SUPERSECRET")
    client, _ = make_api()

    resp = await client.post(INTAKE_URL, json=PAYLOAD, headers=AUTH)

    assert resp.status_code == 502
    assert resp.json() == {"detail": "Azure DevOps request failed."}
    assert "SUPERSECRET" not in resp.text


async def test_unexpected_error_returns_generic_500(
    make_api: ApiFactory, ado_mock: respx.MockRouter
) -> None:
    mock_search(ado_mock)
    client, engine = make_api()
    engine.error = RuntimeError("db password is hunter2")

    resp = await client.post(INTAKE_URL, json=PAYLOAD, headers=AUTH)

    assert resp.status_code == 500
    assert "hunter2" not in resp.text
