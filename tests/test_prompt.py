from ado_triage_agent.models import IntakeRequest
from ado_triage_agent.triage_engine import TriageEngine
from tests.conftest import make_settings

INTAKE = IntakeRequest(source="slack", raw_text="Checkout returns 502 on promo codes")


def test_prompt_lists_allowed_tags() -> None:
    engine = TriageEngine(make_settings(allowed_tags=["checkout", "auth"]))
    assert "Allowed Tags: checkout, auth" in engine.build_user_prompt(INTAKE, [])


def test_prompt_states_no_restriction_when_list_is_empty() -> None:
    engine = TriageEngine(make_settings())
    assert "Allowed Tags: (no restriction)" in engine.build_user_prompt(INTAKE, [])
