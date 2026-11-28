"""Intake orchestration: dedupe -> search -> triage -> write to Azure DevOps."""

from typing import Any

from ado_triage_agent.ado_client import AzureDevOpsClient
from ado_triage_agent.config import Settings
from ado_triage_agent.models import (
    ActionTaken,
    IntakeRequest,
    TriageDecision,
    TriageResult,
)
from ado_triage_agent.triage_engine import TriageEvaluator, extract_keywords


def _source_meta(payload: IntakeRequest) -> str:
    return (
        f"Source: {payload.source} | Reporter: {payload.reporter or 'N/A'} "
        f"| Ref: {payload.external_ref or 'N/A'}"
    )


class IntakeService:
    def __init__(self, settings: Settings, ado: AzureDevOpsClient, engine: TriageEvaluator) -> None:
        self._settings = settings
        self._ado = ado
        self._engine = engine

    def _html_url(self, item: dict[str, Any], work_item_id: int) -> str:
        href = item.get("_links", {}).get("html", {}).get("href")
        return href or self._ado.work_item_url(work_item_id)

    async def _already_processed(self, ref_tag: str) -> TriageResult | None:
        existing_id = await self._ado.find_work_item_by_ref_tag(ref_tag)
        if existing_id is None:
            return None
        return TriageResult(
            action_taken="already_processed",
            work_item_id=existing_id,
            work_item_url=self._ado.work_item_url(existing_id),
        )

    async def _link_duplicate(
        self,
        target_id: int,
        payload: IntakeRequest,
        decision: TriageDecision,
        source_meta: str,
    ) -> TriageResult:
        updated = await self._ado.add_duplicate_comment(
            target_id=target_id,
            raw_text=payload.raw_text,
            rationale=decision.triage_rationale,
            source_meta=source_meta,
        )
        return TriageResult(
            action_taken="linked_duplicate",
            work_item_id=updated["id"],
            work_item_url=self._html_url(updated, updated["id"]),
            decision=decision,
        )

    async def _create(
        self, decision: TriageDecision, source_meta: str, ref_tag: str | None
    ) -> TriageResult:
        created = await self._ado.create_work_item(
            decision, source_meta=source_meta, extra_tags=[ref_tag] if ref_tag else []
        )
        action: ActionTaken = (
            "queued_for_approval" if decision.requires_human_approval else "created"
        )
        return TriageResult(
            action_taken=action,
            work_item_id=created["id"],
            work_item_url=self._html_url(created, created["id"]),
            decision=decision,
        )

    async def process(self, payload: IntakeRequest, ref_tag: str | None) -> TriageResult:
        if ref_tag and (previous := await self._already_processed(ref_tag)):
            return previous

        candidates = await self._ado.search_similar_work_items(extract_keywords(payload.raw_text))
        decision = await self._engine.evaluate(payload, candidates)

        if self._settings.dry_run:
            return TriageResult(action_taken="dry_run", decision=decision)

        source_meta = _source_meta(payload)
        # Only a *confident* duplicate is auto-linked. An uncertain one falls through to creating
        # a new item flagged for approval, with a Related link to the candidate.
        target_id = decision.duplicate_of_id
        if target_id is not None and not decision.requires_human_approval:
            return await self._link_duplicate(target_id, payload, decision, source_meta)
        return await self._create(decision, source_meta, ref_tag)
