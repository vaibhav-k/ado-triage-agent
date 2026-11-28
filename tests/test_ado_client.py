import json
from typing import Any

import httpx
import pytest
import respx

from ado_triage_agent.ado_client import AzureDevOpsClient, intake_ref_tag
from tests.conftest import (
    BUG_PATH,
    HISTORY_FIELD,
    JSON_PATCH,
    RELATIONS_PATH,
    WIQL_PATH,
    WORKITEMS_PATH,
    ado_item,
    ado_route,
    items_response,
    json_response,
    make_decision,
    op_values,
    sent_json,
    sent_tags,
    wiql_ids,
)

REPRO_FIELD = "/fields/Microsoft.VSTS.TCM.ReproSteps"
ACCEPTANCE_FIELD = "/fields/Microsoft.VSTS.Common.AcceptanceCriteria"
APPROVAL_TAG = "needs-triage-approval"
EMPTY_RESULT = wiql_ids()
KEYWORD = "checkout"

# ------------------------------------------------------------------- search


async def test_search_builds_wiql_and_returns_candidates(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    wiql = ado_route(ado_mock, "POST", WIQL_PATH).respond(json=wiql_ids(7, 8))
    items = ado_route(ado_mock, "GET", WORKITEMS_PATH).respond(
        json=items_response(ado_item(7), ado_item(8, "Promo bug"))
    )

    result = await ado.search_similar_work_items([KEYWORD, "o'brien"])

    query = sent_json(wiql)["query"]
    assert f"[System.Title] CONTAINS '{KEYWORD}'" in query
    assert "CONTAINS 'o''brien'" in query  # single quotes escaped
    assert "@Today - 180" in query  # lookback window
    assert "@project" in query
    assert [c.id for c in result] == [7, 8]
    assert result[0].title == "Checkout 502"
    assert items.calls.last.request.url.params["ids"] == "7,8"


async def test_search_without_usable_keywords_makes_no_request(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    assert await ado.search_similar_work_items(["a", "ab"]) == []
    assert len(ado_mock.calls) == 0


async def test_search_with_no_hits_skips_item_fetch(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    ado_route(ado_mock, "POST", WIQL_PATH).respond(json=EMPTY_RESULT)
    items = ado_route(ado_mock, "GET", WORKITEMS_PATH).respond(json=items_response())
    assert await ado.search_similar_work_items([KEYWORD]) == []
    assert items.call_count == 0


async def test_read_requests_are_retried_on_5xx(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    wiql = ado_route(ado_mock, "POST", WIQL_PATH)
    wiql.side_effect = [
        httpx.Response(503),
        httpx.Response(429),
        json_response(EMPTY_RESULT),
    ]
    assert await ado.search_similar_work_items([KEYWORD]) == []
    assert wiql.call_count == 3


async def test_read_requests_give_up_after_max_attempts(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    wiql = ado_route(ado_mock, "POST", WIQL_PATH).respond(500)
    with pytest.raises(httpx.HTTPStatusError):
        await ado.search_similar_work_items([KEYWORD])
    assert wiql.call_count == 3


async def test_read_requests_are_retried_on_transport_errors(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    wiql = ado_route(ado_mock, "POST", WIQL_PATH)
    wiql.side_effect = [httpx.ConnectError("boom"), json_response(EMPTY_RESULT)]
    assert await ado.search_similar_work_items([KEYWORD]) == []
    assert wiql.call_count == 2


async def test_auth_header_is_basic_pat(ado: AzureDevOpsClient, ado_mock: respx.MockRouter) -> None:
    wiql = ado_route(ado_mock, "POST", WIQL_PATH).respond(json=EMPTY_RESULT)
    await ado.search_similar_work_items([KEYWORD])
    # base64(":fake-pat")
    assert wiql.calls.last.request.headers["Authorization"] == "Basic OmZha2UtcGF0"


async def test_find_work_item_by_ref_tag(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    wiql = ado_route(ado_mock, "POST", WIQL_PATH)
    wiql.side_effect = [json_response(wiql_ids(55)), json_response(EMPTY_RESULT)]
    tag = intake_ref_tag("support-portal", "SUP-1042")
    assert await ado.find_work_item_by_ref_tag(tag) == 55
    assert f"CONTAINS '{tag}'" in sent_json(wiql)["query"]
    assert await ado.find_work_item_by_ref_tag(tag) is None


def test_intake_ref_tag_is_sanitized() -> None:
    assert intake_ref_tag("slack", "A B;C") == "ref:slack:A_B_C"
    assert len(intake_ref_tag("s", "x" * 1000)) <= 200


# ------------------------------------------------------------------- create


async def test_create_bug_payload(ado: AzureDevOpsClient, ado_mock: respx.MockRouter) -> None:
    route = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 101})
    decision = make_decision(requires_human_approval=True, tags=["Checkout", "checkout", "auth"])

    result = await ado.create_work_item(decision, "Source: slack", extra_tags=["ref:slack:1"])

    assert result["id"] == 101
    request = route.calls.last.request
    assert request.headers["Content-Type"] == JSON_PATCH
    values = op_values(json.loads(request.content))
    tags = sent_tags(route)
    assert sorted(tags, key=str.lower) == tags
    assert len({t.lower() for t in tags}) == len(tags)  # case-insensitive dedupe
    assert {"triaged-by-agent", APPROVAL_TAG, "ref:slack:1", "auth"} <= set(tags)
    assert values[REPRO_FIELD].startswith("<ol>")
    assert ACCEPTANCE_FIELD not in values
    assert RELATIONS_PATH not in values


async def test_approval_tag_not_added_when_not_required(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    route = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 1})
    await ado.create_work_item(make_decision(requires_human_approval=False), "meta")
    assert APPROVAL_TAG not in sent_tags(route)


async def test_approval_tag_not_duplicated_if_model_emits_it(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    route = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 1})
    decision = make_decision(requires_human_approval=True, tags=[APPROVAL_TAG])
    await ado.create_work_item(decision, "meta")
    assert sent_tags(route).count(APPROVAL_TAG) == 1


async def test_user_story_uses_acceptance_criteria_and_encoded_type(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    route = ado_mock.route(
        method="POST",
        host="dev.azure.com",
        path__regex=r".*/workitems/\$User( |%20)Story$",
    ).respond(json={"id": 2})
    decision = make_decision(
        work_item_type="User Story",
        repro_steps_html=None,
        acceptance_criteria_html="<ul><li>Works</li></ul>",
    )
    await ado.create_work_item(decision, "meta")
    values = op_values(sent_json(route))
    assert values[ACCEPTANCE_FIELD] == "<ul><li>Works</li></ul>"
    assert REPRO_FIELD not in values


async def test_bug_never_gets_acceptance_criteria(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    route = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 3})
    decision = make_decision(repro_steps_html=None, acceptance_criteria_html="<p>AC</p>")
    await ado.create_work_item(decision, "meta")
    assert ACCEPTANCE_FIELD not in op_values(sent_json(route))


async def test_possible_duplicate_adds_related_link(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    route = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 4})
    await ado.create_work_item(make_decision(duplicate_of_id=7), "meta")
    ops: list[dict[str, Any]] = sent_json(route)
    relation = next(op for op in ops if op["path"] == RELATIONS_PATH)
    assert relation["value"]["rel"] == "System.LinkTypes.Related"
    assert relation["value"]["url"] == "https://dev.azure.com/example/_apis/wit/workItems/7"


async def test_history_is_html_escaped(ado: AzureDevOpsClient, ado_mock: respx.MockRouter) -> None:
    route = ado_route(ado_mock, "POST", BUG_PATH).respond(json={"id": 5})
    decision = make_decision(triage_rationale="<script>alert(1)</script>")
    await ado.create_work_item(decision, "Reporter: <img src=x onerror=1>")
    history = op_values(sent_json(route))[HISTORY_FIELD]
    assert "<script>" not in history
    assert "<img" not in history
    assert "&lt;script&gt;" in history


async def test_create_is_never_retried(ado: AzureDevOpsClient, ado_mock: respx.MockRouter) -> None:
    route = ado_route(ado_mock, "POST", BUG_PATH).respond(503)
    with pytest.raises(httpx.HTTPStatusError):
        await ado.create_work_item(make_decision(), "meta")
    assert route.call_count == 1


# --------------------------------------------------------- duplicate comment


async def test_duplicate_comment_escapes_untrusted_text(
    ado: AzureDevOpsClient, ado_mock: respx.MockRouter
) -> None:
    route = ado_route(ado_mock, "PATCH", f"{WORKITEMS_PATH}/7").respond(json={"id": 7})
    await ado.add_duplicate_comment(7, "<script>x</script>", "same <b>bug</b>", "Ref: A&B")
    value = op_values(sent_json(route))[HISTORY_FIELD]
    assert "<script>" not in value
    assert "&lt;script&gt;x&lt;/script&gt;" in value
    assert "same &lt;b&gt;bug&lt;/b&gt;" in value
    assert "Ref: A&amp;B" in value
    assert route.calls.last.request.headers["Content-Type"] == JSON_PATCH
