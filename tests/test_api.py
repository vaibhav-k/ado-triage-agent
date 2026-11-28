import asyncio
import json

import httpx
import pytest

from ado_triage_agent.ado_client import AzureDevOpsClient
from ado_triage_agent.main import create_app
from tests.conftest import WEBHOOK_SECRET, ado_route, json_response, make_decision

AUTH = {"X-Webhook-Token": WEBHOOK_SECRET}
PAYLOAD = {
    "source": "support-portal",
    "reporter": "alex@example.com",
    "raw_text": "Customers on Safari get a 502 Bad Gateway when applying a promo code.",
}


class StubEngine:
    """Replaces the LLM; guardrails are covered separately in test_guardrails.py."""

    def __init__(self, decision) -> None:
        self.decision = decision
        self.calls = 0

    async def evaluate(self, intake, candidates):
        self.calls += 1
        return self.decision


@pytest.fixture
async def make_api(settings):
    opened: list[tuple[httpx.AsyncClient, AzureDevOpsClient]] = []

    def factory(decision=None, app_settings=None):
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


def mock_search(router, ids=()):
    """Mock the keyword search (one WIQL call + optional item fetch)."""
    ado_route(router, "POST", "/wiql").respond(json={"workItems": [{"id": i} for i in ids]})
    ado_route(router, "GET", "/workitems").respond(
        json={
            "value": [
                {
                    "id": i,
                    "fields": {
                        "System.Title": "Checkout 502",
                        "System.State": "Active",
                        "System.WorkItemType": "Bug",
                        "System.AreaPath": "Demo\\Checkout",
                    },
                }
                for i in ids
            ]
        }
    )


# --------------------------------------------------------------------- auth


async def test_health_is_public(make_api) -> None:
    client, _ = make_api()
    resp = await client.get("/health")
    assert resp.status_code == 200 and resp.json()["status"] == "ok"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Webhook-Token": "wrong"},
        {"Authorization": "Bearer wrong"},
        {"Authorization": WEBHOOK_SECRET},
    ],
)
async def test_intake_rejects_bad_credentials(make_api, ado_mock, headers) -> None:
    client, engine = make_api()
    resp = await client.post("/webhooks/intake", json=PAYLOAD, headers=headers)
    assert resp.status_code == 401
    assert engine.calls == 0
    assert len(ado_mock.calls) == 0  # nothing reached Azure DevOps


async def test_intake_accepts_bearer_token(make_api, ado_mock, settings) -> None:
    mock_search(ado_mock)
    client, _ = make_api(app_settings=settings.model_copy(update={"dry_run": True}))
    resp = await client.post(
        "/webhooks/intake",
        json=PAYLOAD,
        headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
    )
    assert resp.status_code == 200


async def test_non_ascii_token_does_not_crash(make_api) -> None:
    client, _ = make_api()
    resp = await client.post(
        "/webhooks/intake",
        json=PAYLOAD,
        headers={"X-Webhook-Token": "pässwörd".encode("latin-1")},
    )
    assert resp.status_code == 401


async def test_payload_validation(make_api) -> None:
    client, _ = make_api()
    resp = await client.post(
        "/webhooks/intake", json={"source": "x", "raw_text": "hi"}, headers=AUTH
    )
    assert resp.status_code == 422


# ------------------------------------------------------------------- flows


async def test_dry_run_makes_no_writes(make_api, ado_mock, settings) -> None:
    mock_search(ado_mock)
    create = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 1})
    client, _ = make_api(app_settings=settings.model_copy(update={"dry_run": True}))

    resp = await client.post("/webhooks/intake", json=PAYLOAD, headers=AUTH)

    assert resp.status_code == 200
    assert resp.json()["action_taken"] == "dry_run"
    assert create.call_count == 0


async def test_creates_work_item(make_api, ado_mock) -> None:
    mock_search(ado_mock)
    create = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(
        json={
            "id": 101,
            "_links": {"html": {"href": "https://dev.azure.com/example/Demo/_workitems/edit/101"}},
        }
    )
    client, engine = make_api()

    resp = await client.post("/webhooks/intake", json=PAYLOAD, headers=AUTH)

    body = resp.json()
    assert resp.status_code == 200
    assert body["action_taken"] == "created"
    assert body["work_item_id"] == 101
    assert body["work_item_url"].endswith("/101")
    assert engine.calls == 1 and create.call_count == 1


async def test_human_approval_is_queued_and_tagged(make_api, ado_mock) -> None:
    mock_search(ado_mock)
    create = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 102})
    client, _ = make_api(make_decision(priority=1, requires_human_approval=True))

    resp = await client.post("/webhooks/intake", json=PAYLOAD, headers=AUTH)

    assert resp.json()["action_taken"] == "queued_for_approval"
    ops = json.loads(create.calls.last.request.content)
    tags = next(op["value"] for op in ops if op["path"] == "/fields/System.Tags")
    assert "needs-triage-approval" in tags
    # URL falls back to a constructed link when ADO omits _links
    assert resp.json()["work_item_url"].endswith("/_workitems/edit/102")


async def test_confident_duplicate_comments_on_existing_item(make_api, ado_mock) -> None:
    mock_search(ado_mock, ids=[7])
    patch = ado_route(ado_mock, "PATCH", "/workitems/7").respond(json={"id": 7})
    create = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 1})
    client, _ = make_api(make_decision(duplicate_of_id=7, requires_human_approval=False))
    payload = {**PAYLOAD, "raw_text": "<script>alert(1)</script> checkout 502 on promo"}

    resp = await client.post("/webhooks/intake", json=payload, headers=AUTH)

    assert resp.json()["action_taken"] == "linked_duplicate"
    assert resp.json()["work_item_id"] == 7
    assert create.call_count == 0
    assert b"<script>" not in patch.calls.last.request.content


async def test_uncertain_duplicate_creates_flagged_item_and_never_touches_target(
    make_api, ado_mock
) -> None:
    mock_search(ado_mock, ids=[7])
    patch = ado_route(ado_mock, "PATCH", "/workitems/7").respond(json={"id": 7})
    create = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 103})
    client, _ = make_api(make_decision(duplicate_of_id=7, requires_human_approval=True))

    resp = await client.post("/webhooks/intake", json=PAYLOAD, headers=AUTH)

    assert resp.json()["action_taken"] == "queued_for_approval"
    assert patch.call_count == 0
    ops = json.loads(create.calls.last.request.content)
    assert any(op["path"] == "/relations/-" for op in ops)


# ------------------------------------------------------------- idempotency


async def test_repeated_external_ref_is_not_reprocessed(make_api, ado_mock) -> None:
    ado_route(ado_mock, "POST", "/wiql").respond(json={"workItems": [{"id": 55}]})
    create = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 1})
    client, engine = make_api()

    resp = await client.post(
        "/webhooks/intake", json={**PAYLOAD, "external_ref": "SUP-1042"}, headers=AUTH
    )

    assert resp.json()["action_taken"] == "already_processed"
    assert resp.json()["work_item_id"] == 55
    assert engine.calls == 0 and create.call_count == 0


async def test_new_external_ref_tags_created_item(make_api, ado_mock) -> None:
    wiql = ado_route(ado_mock, "POST", "/wiql")
    wiql.side_effect = [
        json_response({"workItems": []}),
        json_response({"workItems": []}),
    ]
    create = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 104})
    client, _ = make_api()

    resp = await client.post(
        "/webhooks/intake", json={**PAYLOAD, "external_ref": "SUP-1042"}, headers=AUTH
    )

    assert resp.json()["action_taken"] == "created"
    ops = json.loads(create.calls.last.request.content)
    tags = next(op["value"] for op in ops if op["path"] == "/fields/System.Tags")
    assert "ref:support-portal:SUP-1042" in tags


async def test_concurrent_duplicate_delivery_gets_409(make_api, ado_mock) -> None:
    started, gate = asyncio.Event(), asyncio.Event()

    async def slow_wiql(request: httpx.Request) -> httpx.Response:
        started.set()
        await gate.wait()
        return httpx.Response(200, json={"workItems": []})

    ado_route(ado_mock, "POST", "/wiql").mock(side_effect=slow_wiql)
    ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 105})
    client, _ = make_api()
    payload = {**PAYLOAD, "external_ref": "SUP-9"}

    first = asyncio.create_task(client.post("/webhooks/intake", json=payload, headers=AUTH))
    await started.wait()
    second = await client.post("/webhooks/intake", json=payload, headers=AUTH)
    gate.set()
    first_resp = await first

    assert second.status_code == 409
    assert first_resp.status_code == 200


# ---------------------------------------------------------- error handling


async def test_ado_failure_returns_generic_502(make_api, ado_mock) -> None:
    ado_route(ado_mock, "POST", "/wiql").respond(500, text="internal pat=SUPERSECRET")
    client, _ = make_api()

    resp = await client.post("/webhooks/intake", json=PAYLOAD, headers=AUTH)

    assert resp.status_code == 502
    assert resp.json() == {"detail": "Azure DevOps request failed."}
    assert "SUPERSECRET" not in resp.text


async def test_unexpected_error_returns_generic_500(make_api, ado_mock) -> None:
    mock_search(ado_mock)
    client, engine = make_api()

    async def boom(*_args):
        raise RuntimeError("db password is hunter2")

    engine.evaluate = boom
    resp = await client.post("/webhooks/intake", json=PAYLOAD, headers=AUTH)

    assert resp.status_code == 500
    assert "hunter2" not in resp.text
