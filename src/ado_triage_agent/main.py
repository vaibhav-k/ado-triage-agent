import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import RedirectResponse
from openai import OpenAIError

from ado_triage_agent import __version__
from ado_triage_agent.ado_client import AzureDevOpsClient, intake_ref_tag
from ado_triage_agent.config import Settings, get_settings
from ado_triage_agent.models import IntakeRequest, TriageResult
from ado_triage_agent.security import build_webhook_auth
from ado_triage_agent.service import IntakeService
from ado_triage_agent.triage_engine import TriageEngine, TriageError, TriageEvaluator

logger = logging.getLogger("ado_triage_agent")

ADO_FAILED = "Azure DevOps request failed."
LLM_FAILED = "Triage model request failed."
INTERNAL_ERROR = "Internal server error."
IN_PROGRESS = "An intake with this external_ref is already in progress."
LOG_BODY_LIMIT = 500


def _to_http_error(exc: Exception) -> HTTPException:
    """Log the real failure server-side; give callers only a generic message."""
    bad_gateway = status.HTTP_502_BAD_GATEWAY
    if isinstance(exc, httpx.HTTPStatusError):
        logger.error(
            "Azure DevOps returned %s for %s %s: %s",
            exc.response.status_code,
            exc.request.method,
            exc.request.url,
            exc.response.text[:LOG_BODY_LIMIT],
            exc_info=exc,
        )
        return HTTPException(bad_gateway, ADO_FAILED)
    if isinstance(exc, httpx.TransportError):
        logger.error("Azure DevOps unreachable: %r", exc, exc_info=exc)
        return HTTPException(bad_gateway, ADO_FAILED)
    if isinstance(exc, OpenAIError | TriageError):
        logger.error("LLM triage failed: %r", exc, exc_info=exc)
        return HTTPException(bad_gateway, LLM_FAILED)
    logger.error("Unhandled error while processing intake", exc_info=exc)
    return HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, INTERNAL_ERROR)


def _ref_tag_for(payload: IntakeRequest) -> str | None:
    if not payload.external_ref:
        return None
    return intake_ref_tag(payload.source, payload.external_ref)


@contextmanager
def _claim_ref(in_flight: set[str], ref_tag: str | None) -> Iterator[None]:
    """Reject a concurrent delivery of the same (source, external_ref) with 409."""
    if ref_tag is None:
        yield
        return
    if ref_tag in in_flight:
        raise HTTPException(status.HTTP_409_CONFLICT, IN_PROGRESS)
    in_flight.add(ref_tag)
    try:
        yield
    finally:
        in_flight.discard(ref_tag)


def create_app(
    settings: Settings | None = None,
    *,
    ado_client: AzureDevOpsClient | None = None,
    triage_engine: TriageEvaluator | None = None,
) -> FastAPI:
    """Application factory. Run with: uvicorn ado_triage_agent.main:create_app --factory"""
    settings = settings or get_settings()
    owns_ado = ado_client is None
    ado = ado_client or AzureDevOpsClient(settings)
    service = IntakeService(settings, ado, triage_engine or TriageEngine(settings))
    in_flight: set[str] = set()  # best-effort guard against concurrent retries (single process)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_ado:
                await ado.aclose()

    app = FastAPI(
        title="Azure DevOps Intake & Triage Agent",
        version=__version__,
        lifespan=lifespan,
    )
    require_webhook_auth = build_webhook_auth(settings.webhook_secret.get_secret_value())

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.get("/health")
    async def health() -> dict[str, str | bool]:
        return {"status": "ok", "dry_run": settings.dry_run}

    @app.post(
        "/webhooks/intake",
        response_model=TriageResult,
        dependencies=[Depends(require_webhook_auth)],
    )
    async def intake_work_item(payload: IntakeRequest) -> TriageResult:
        ref_tag = _ref_tag_for(payload)
        with _claim_ref(in_flight, ref_tag):
            try:
                result = await service.process(payload, ref_tag)
            except Exception as exc:
                raise _to_http_error(exc) from exc
        logger.info(
            "intake source=%r ref=%r action=%s work_item=%s",
            payload.source,
            payload.external_ref,
            result.action_taken,
            result.work_item_id,
        )
        return result

    return app
