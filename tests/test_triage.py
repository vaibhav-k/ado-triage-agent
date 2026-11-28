import os

os.environ.setdefault("ADO_ORG_URL", "https://dev.azure.com/example")
os.environ.setdefault("ADO_PROJECT", "Demo")
os.environ.setdefault("ADO_PAT", "fake-pat")
os.environ.setdefault("ADO_DEFAULT_AREA_PATH", "Demo")
os.environ.setdefault("ADO_DEFAULT_ITERATION_PATH", "Demo")
os.environ.setdefault("OPENAI_API_KEY", "sk-test")

from ado_triage_agent.models import TriageDecision
from ado_triage_agent.triage_engine import extract_keywords


def test_extract_keywords_filters_noise() -> None:
    text = "Checkout service fails with HTTP 502 error when session token expires"
    keywords = extract_keywords(text)
    assert "checkout" in keywords
    assert "session" in keywords
    assert "with" not in keywords


def test_triage_decision_validation() -> None:
    decision = TriageDecision(
        work_item_type="Bug",
        title="Checkout fails with 502 on expired token",
        description_html="<p>502 returned during checkout.</p>",
        repro_steps_html="<ol><li>Wait for token expiry</li><li>Submit order</li></ol>",
        area_path="Demo\\Checkout",
        iteration_path="Demo\\Sprint 1",
        priority=1,
        tags=["checkout", "auth"],
        duplicate_of_id=None,
        confidence=0.92,
        requires_human_approval=True,
        triage_rationale="Production checkout failure mapped to Checkout area.",
    )
    assert decision.priority == 1
    assert decision.work_item_type == "Bug"
