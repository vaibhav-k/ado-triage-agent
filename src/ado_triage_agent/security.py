import hmac
from collections.abc import Callable
from typing import Annotated

from fastapi import Header, HTTPException, status

BEARER_PREFIX = "bearer "


def _extract_token(x_webhook_token: str | None, authorization: str | None) -> str | None:
    if x_webhook_token is not None:
        return x_webhook_token
    if authorization and authorization.lower().startswith(BEARER_PREFIX):
        return authorization[len(BEARER_PREFIX) :].strip()
    return None


def build_webhook_auth(secret: str) -> Callable[..., None]:
    """Return a FastAPI dependency that enforces a shared-secret webhook token.

    Accepts either ``X-Webhook-Token: <secret>`` or ``Authorization: Bearer <secret>``.
    Comparison is constant-time to avoid leaking the secret through timing.
    """
    expected = secret.encode("utf-8")

    def require_webhook_auth(
        x_webhook_token: Annotated[str | None, Header()] = None,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        supplied = _extract_token(x_webhook_token, authorization)
        if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing webhook credentials.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    return require_webhook_auth
