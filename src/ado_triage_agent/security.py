import hmac
from collections.abc import Callable

from fastapi import Header, HTTPException, status

WEBHOOK_HEADER = "X-Webhook-Token"


def build_webhook_auth(secret: str) -> Callable[..., None]:
    """Return a FastAPI dependency that enforces a shared-secret webhook token.

    Accepts either ``X-Webhook-Token: <secret>`` or ``Authorization: Bearer <secret>``.
    Comparison is constant-time to avoid leaking the secret through timing.
    """
    expected = secret.encode("utf-8")

    def require_webhook_auth(
        x_webhook_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> None:
        supplied = x_webhook_token
        if supplied is None and authorization and authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()

        if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing webhook credentials.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    return require_webhook_auth
