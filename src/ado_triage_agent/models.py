from typing import Literal

from pydantic import BaseModel, Field

ActionTaken = Literal[
    "dry_run",
    "created",
    "linked_duplicate",
    "queued_for_approval",
    "already_processed",
]


class IntakeRequest(BaseModel):
    source: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Origin channel, e.g., slack, support-portal, sentry",
    )
    raw_text: str = Field(
        ...,
        min_length=5,
        max_length=20_000,
        description="Raw bug report, ticket, or feature request",
    )
    reporter: str | None = Field(default=None, max_length=200)
    external_ref: str | None = Field(
        default=None,
        max_length=200,
        description="External ticket/alert ID. Used as an idempotency key together with `source`.",
    )


class CandidateWorkItem(BaseModel):
    id: int
    title: str
    state: str
    work_item_type: str
    area_path: str


class TriageDecision(BaseModel):
    """Structured LLM output.

    Numeric/length bounds (title <= 120 chars, priority 1-4, confidence 0-1) are deliberately
    NOT declared in the schema sent to the model, because structured-output schemas do not
    reliably support them. They are enforced afterwards by
    ``triage_engine.apply_guardrails``.
    """

    work_item_type: Literal["Bug", "User Story", "Task", "Feature"]
    title: str
    description_html: str
    acceptance_criteria_html: str | None = None
    repro_steps_html: str | None = None
    area_path: str
    iteration_path: str
    priority: int
    tags: list[str] = Field(default_factory=list)
    duplicate_of_id: int | None = None
    confidence: float
    requires_human_approval: bool
    triage_rationale: str


class TriageResult(BaseModel):
    action_taken: ActionTaken
    work_item_id: int | None = None
    work_item_url: str | None = None
    decision: TriageDecision | None = None
