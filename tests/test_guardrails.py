from ado_triage_agent.config import Settings
from ado_triage_agent.triage_engine import TITLE_MAX, apply_guardrails
from tests.conftest import CHECKOUT_AREA, make_candidate, make_decision, make_settings

TAG = "checkout"
TITLED_TAG = "Checkout"
WANTED_TAG = "wanted"


def test_clean_decision_passes_through(settings: Settings) -> None:
    out = apply_guardrails(make_decision(), [make_candidate()], settings)
    assert out.requires_human_approval is False
    assert out.area_path == CHECKOUT_AREA


def test_p1_always_requires_approval(settings: Settings) -> None:
    out = apply_guardrails(make_decision(priority=1), [], settings)
    assert out.requires_human_approval is True


def test_low_confidence_requires_approval(settings: Settings) -> None:
    out = apply_guardrails(make_decision(confidence=0.5), [], settings)
    assert out.requires_human_approval is True


def test_out_of_range_numbers_are_clamped(settings: Settings) -> None:
    out = apply_guardrails(make_decision(priority=9, confidence=3.0), [], settings)
    assert out.priority == 4
    assert out.confidence == 1.0


def test_hallucinated_duplicate_id_is_dropped(settings: Settings) -> None:
    out = apply_guardrails(make_decision(duplicate_of_id=999), [make_candidate(7)], settings)
    assert out.duplicate_of_id is None
    assert out.requires_human_approval is True
    assert "Guardrails" in out.triage_rationale
    assert "999" in out.triage_rationale


def test_valid_duplicate_id_is_kept(settings: Settings) -> None:
    out = apply_guardrails(make_decision(duplicate_of_id=7), [make_candidate(7)], settings)
    assert out.duplicate_of_id == 7
    assert out.requires_human_approval is False


def test_paths_outside_project_fall_back_to_defaults(settings: Settings) -> None:
    decision = make_decision(area_path="Other\\Team", iteration_path="Elsewhere")
    out = apply_guardrails(decision, [], settings)
    assert out.area_path == settings.ado_default_area_path
    assert out.iteration_path == settings.ado_default_iteration_path
    assert out.requires_human_approval is True


def test_path_check_is_case_insensitive(settings: Settings) -> None:
    out = apply_guardrails(make_decision(area_path="demo\\checkout"), [], settings)
    assert out.area_path == "demo\\checkout"
    assert out.requires_human_approval is False


def test_title_is_truncated(settings: Settings) -> None:
    out = apply_guardrails(make_decision(title="x" * 500), [], settings)
    assert len(out.title) <= TITLE_MAX


def test_tags_are_sanitized_and_deduped(settings: Settings) -> None:
    out = apply_guardrails(make_decision(tags=[TAG, TITLED_TAG, "auth; sso", " "]), [], settings)
    assert out.tags == [TAG, "auth sso"]


def test_input_decision_is_not_mutated(settings: Settings) -> None:
    original = make_decision(priority=1)
    apply_guardrails(original, [], settings)
    assert original.requires_human_approval is False


def test_allow_list_drops_unlisted_tags_and_normalizes_case() -> None:
    cfg = make_settings(allowed_tags=[TITLED_TAG, "Auth"])
    decision = make_decision(tags=[TAG, "AUTH", "Bug", "SUP-1042"])
    out = apply_guardrails(decision, [], cfg)
    assert out.tags == [TITLED_TAG, "Auth"]


def test_allow_list_can_leave_no_tags() -> None:
    cfg = make_settings(allowed_tags=["billing"])
    out = apply_guardrails(make_decision(tags=[TAG, "auth"]), [], cfg)
    assert out.tags == []


def test_empty_allow_list_does_not_filter(settings: Settings) -> None:
    out = apply_guardrails(make_decision(tags=[TAG, "auth"]), [], settings)
    assert out.tags == [TAG, "auth"]


def test_tag_count_is_capped(settings: Settings) -> None:
    tags = [f"tag{i}" for i in range(12)]
    out = apply_guardrails(make_decision(tags=tags), [], settings)
    assert len(out.tags) == 5


def test_allow_list_is_applied_before_the_tag_cap() -> None:
    cfg = make_settings(allowed_tags=[WANTED_TAG])
    tags = [f"noise{i}" for i in range(8)] + [WANTED_TAG]
    out = apply_guardrails(make_decision(tags=tags), [], cfg)
    assert out.tags == [WANTED_TAG]
