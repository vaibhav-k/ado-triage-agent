from ado_triage_agent.triage_engine import TITLE_MAX, apply_guardrails
from tests.conftest import make_candidate, make_decision


def test_clean_decision_passes_through(settings) -> None:
    out = apply_guardrails(make_decision(), [make_candidate()], settings)
    assert out.requires_human_approval is False
    assert out.area_path == "Demo\\Checkout"


def test_p1_always_requires_approval(settings) -> None:
    out = apply_guardrails(make_decision(priority=1), [], settings)
    assert out.requires_human_approval is True


def test_low_confidence_requires_approval(settings) -> None:
    out = apply_guardrails(make_decision(confidence=0.5), [], settings)
    assert out.requires_human_approval is True


def test_out_of_range_numbers_are_clamped(settings) -> None:
    out = apply_guardrails(make_decision(priority=9, confidence=3.0), [], settings)
    assert out.priority == 4
    assert out.confidence == 1.0


def test_hallucinated_duplicate_id_is_dropped(settings) -> None:
    out = apply_guardrails(make_decision(duplicate_of_id=999), [make_candidate(7)], settings)
    assert out.duplicate_of_id is None
    assert out.requires_human_approval is True
    assert "Guardrails" in out.triage_rationale and "999" in out.triage_rationale


def test_valid_duplicate_id_is_kept(settings) -> None:
    out = apply_guardrails(make_decision(duplicate_of_id=7), [make_candidate(7)], settings)
    assert out.duplicate_of_id == 7
    assert out.requires_human_approval is False


def test_paths_outside_project_fall_back_to_defaults(settings) -> None:
    decision = make_decision(area_path="Other\\Team", iteration_path="Elsewhere")
    out = apply_guardrails(decision, [], settings)
    assert out.area_path == settings.ado_default_area_path
    assert out.iteration_path == settings.ado_default_iteration_path
    assert out.requires_human_approval is True


def test_path_check_is_case_insensitive(settings) -> None:
    out = apply_guardrails(make_decision(area_path="demo\\checkout"), [], settings)
    assert out.area_path == "demo\\checkout"
    assert out.requires_human_approval is False


def test_title_is_truncated(settings) -> None:
    out = apply_guardrails(make_decision(title="x" * 500), [], settings)
    assert len(out.title) <= TITLE_MAX


def test_tags_are_sanitized_and_deduped(settings) -> None:
    out = apply_guardrails(
        make_decision(tags=["checkout", "Checkout", "auth; sso", " "]), [], settings
    )
    assert out.tags == ["checkout", "auth sso"]


def test_input_decision_is_not_mutated(settings) -> None:
    original = make_decision(priority=1)
    apply_guardrails(original, [], settings)
    assert original.requires_human_approval is False
