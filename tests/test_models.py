import pytest
from pydantic import ValidationError

from ado_triage_agent.models import IntakeRequest
from tests.conftest import make_decision


def test_triage_decision_validation() -> None:
    decision = make_decision(priority=1, confidence=0.92, requires_human_approval=True)
    assert decision.priority == 1
    assert decision.work_item_type == "Bug"


def test_invalid_work_item_type_rejected() -> None:
    with pytest.raises(ValidationError):
        make_decision(work_item_type="Epic")


def test_intake_rejects_short_and_oversized_text() -> None:
    with pytest.raises(ValidationError):
        IntakeRequest(source="slack", raw_text="hi")
    with pytest.raises(ValidationError):
        IntakeRequest(source="slack", raw_text="x" * 20_001)
