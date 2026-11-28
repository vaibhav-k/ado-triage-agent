import json
from typing import Any

import httpx
import pytest

from ado_triage_agent.ado_client import intake_ref_tag
from tests.conftest import ado_route, json_response, make_decision


def sent_json(route) -> Any:
    return json.loads(route.calls.last.request.content)


def op_values(ops: list[dict[str, Any]]) -> dict[str, Any]:
    return {op["path"]: op.get("value") for op in ops}


# ------------------------------------------------------------------- search


async def test_search_builds_wiql_and_returns_candidates(ado, ado_mock) -> None:
    wiql = ado_route(ado_mock, "POST", "/wiql").respond(json={"workItems": [{"id": 7}, {"id": 8}]})
    items = ado_route(ado_mock, "GET", "/workitems").respond(
        json={
            "value": [
                {
                    "id": 7,
                    "fields": {
                        "System.Title": "Checkout 502",
                        "System.State": "Active",
                        "System.WorkItemType": "Bug",
                        "System.AreaPath": "Demo\\Checkout",
                    },
                },
                {"id": 8, "fields": {"System.Title": "Promo bug"}},
            ]
        }
    )

    result = await ado.search_similar_work_items(["checkout", "o'brien"])

    query = sent_json(wiql)["query"]
    assert "[System.Title] CONTAINS 'checkout'" in query
    assert "CONTAINS 'o''brien'" in query  # single quotes escaped
    assert "@Today - 180" in query  # lookback window
    assert "@project" in query
    assert [c.id for c in result] == [7, 8]
    assert result[0].title == "Checkout 502"
    assert items.calls.last.request.url.params["ids"] == "7,8"


async def test_search_without_usable_keywords_makes_no_request(ado, ado_mock) -> None:
    result = await ado.search_similar_work_items(["a", "ab"])
    assert result == []
    assert len(ado_mock.calls) == 0


async def test_search_with_no_hits_skips_item_fetch(ado, ado_mock) -> None:
    ado_route(ado_mock, "POST", "/wiql").respond(json={"workItems": []})
    items = ado_route(ado_mock, "GET", "/workitems").respond(json={"value": []})
    assert await ado.search_similar_work_items(["checkout"]) == []
    assert items.call_count == 0


async def test_read_requests_are_retried_on_5xx(ado, ado_mock) -> None:
    wiql = ado_route(ado_mock, "POST", "/wiql")
    wiql.side_effect = [
        httpx.Response(503),
        httpx.Response(429),
        json_response({"workItems": []}),
    ]
    assert await ado.search_similar_work_items(["checkout"]) == []
    assert wiql.call_count == 3


async def test_read_requests_give_up_after_max_attempts(ado, ado_mock) -> None:
    wiql = ado_route(ado_mock, "POST", "/wiql").respond(500)
    with pytest.raises(httpx.HTTPStatusError):
        await ado.search_similar_work_items(["checkout"])
    assert wiql.call_count == 3


async def test_auth_header_is_basic_pat(ado, ado_mock) -> None:
    wiql = ado_route(ado_mock, "POST", "/wiql").respond(json={"workItems": []})
    await ado.search_similar_work_items(["checkout"])
    # base64(":fake-pat")
    assert wiql.calls.last.request.headers["Authorization"] == "Basic OmZha2UtcGF0"


async def test_find_work_item_by_ref_tag(ado, ado_mock) -> None:
    wiql = ado_route(ado_mock, "POST", "/wiql")
    wiql.side_effect = [
        json_response({"workItems": [{"id": 55}]}),
        json_response({"workItems": []}),
    ]
    tag = intake_ref_tag("support-portal", "SUP-1042")
    assert await ado.find_work_item_by_ref_tag(tag) == 55
    assert f"CONTAINS '{tag}'" in sent_json(wiql)["query"]
    assert await ado.find_work_item_by_ref_tag(tag) is None


def test_intake_ref_tag_is_sanitized() -> None:
    assert intake_ref_tag("slack", "A B;C") == "ref:slack:A_B_C"
    assert len(intake_ref_tag("s", "x" * 1000)) <= 200


# ------------------------------------------------------------------- create


async def test_create_bug_payload(ado, ado_mock) -> None:
    route = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 101})
    decision = make_decision(requires_human_approval=True, tags=["Checkout", "checkout", "auth"])

    result = await ado.create_work_item(decision, "Source: slack", extra_tags=["ref:slack:1"])

    assert result["id"] == 101
    request = route.calls.last.request
    assert request.headers["Content-Type"] == "application/json-patch+json"
    values = op_values(json.loads(request.content))
    tags = values["/fields/System.Tags"].split("; ")
    assert sorted(tags, key=str.lower) == tags
    assert len({t.lower() for t in tags}) == len(tags)  # case-insensitive dedupe
    assert {"triaged-by-agent", "needs-triage-approval", "ref:slack:1", "auth"} <= set(tags)
    assert values["/fields/Microsoft.VSTS.TCM.ReproSteps"].startswith("<ol>")
    assert "/fields/Microsoft.VSTS.Common.AcceptanceCriteria" not in values
    assert "/relations/-" not in values


async def test_approval_tag_not_added_when_not_required(ado, ado_mock) -> None:
    route = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 1})
    await ado.create_work_item(make_decision(requires_human_approval=False), "meta")
    tags = op_values(sent_json(route))["/fields/System.Tags"]
    assert "needs-triage-approval" not in tags


async def test_approval_tag_not_duplicated_if_model_emits_it(ado, ado_mock) -> None:
    route = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 1})
    decision = make_decision(requires_human_approval=True, tags=["needs-triage-approval"])
    await ado.create_work_item(decision, "meta")
    tags = op_values(sent_json(route))["/fields/System.Tags"].split("; ")
    assert tags.count("needs-triage-approval") == 1


async def test_user_story_uses_acceptance_criteria_and_encoded_type(ado, ado_mock) -> None:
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
    assert values["/fields/Microsoft.VSTS.Common.AcceptanceCriteria"] == "<ul><li>Works</li></ul>"
    assert "/fields/Microsoft.VSTS.TCM.ReproSteps" not in values


async def test_bug_never_gets_acceptance_criteria(ado, ado_mock) -> None:
    route = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 3})
    decision = make_decision(repro_steps_html=None, acceptance_criteria_html="<p>AC</p>")
    await ado.create_work_item(decision, "meta")
    values = op_values(sent_json(route))
    assert "/fields/Microsoft.VSTS.Common.AcceptanceCriteria" not in values


async def test_possible_duplicate_adds_related_link(ado, ado_mock) -> None:
    route = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 4})
    await ado.create_work_item(make_decision(duplicate_of_id=7), "meta")
    ops = sent_json(route)
    relation = next(op for op in ops if op["path"] == "/relations/-")
    assert relation["value"]["rel"] == "System.LinkTypes.Related"
    assert relation["value"]["url"] == "https://dev.azure.com/example/_apis/wit/workItems/7"


async def test_history_is_html_escaped(ado, ado_mock) -> None:
    route = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(json={"id": 5})
    decision = make_decision(triage_rationale="<script>alert(1)</script>")
    await ado.create_work_item(decision, "Reporter: <img src=x onerror=1>")
    history = op_values(sent_json(route))["/fields/System.History"]
    assert "<script>" not in history and "<img" not in history
    assert "&lt;script&gt;" in history


async def test_create_is_never_retried(ado, ado_mock) -> None:
    route = ado_route(ado_mock, "POST", "/workitems/$Bug").respond(503)
    with pytest.raises(httpx.HTTPStatusError):
        await ado.create_work_item(make_decision(), "meta")
    assert route.call_count == 1


# --------------------------------------------------------- duplicate comment


async def test_duplicate_comment_escapes_untrusted_text(ado, ado_mock) -> None:
    route = ado_route(ado_mock, "PATCH", "/workitems/7").respond(json={"id": 7})
    await ado.add_duplicate_comment(7, "<script>x</script>", "same <b>bug</b>", "Ref: A&B")
    value = op_values(sent_json(route))["/fields/System.History"]
    assert "<script>" not in value
    assert "&lt;script&gt;x&lt;/script&gt;" in value
    assert "same &lt;b&gt;bug&lt;/b&gt;" in value
    assert "Ref: A&amp;B" in value
    assert route.calls.last.request.headers["Content-Type"] == "application/json-patch+json"
