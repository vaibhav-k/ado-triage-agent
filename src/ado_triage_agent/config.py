from functools import lru_cache
from typing import Annotated, Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MIN_WEBHOOK_SECRET_LENGTH = 16


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Azure DevOps ---
    ado_org_url: str
    ado_project: str
    ado_pat: SecretStr
    ado_api_version: str = "7.1"
    ado_default_area_path: str
    ado_default_iteration_path: str
    ado_duplicate_lookback_days: int = Field(default=180, ge=1, le=3650)
    ado_max_candidates: int = Field(default=10, ge=1, le=50)
    http_timeout_seconds: float = Field(default=20.0, gt=0)

    # --- LLM (Azure OpenAI) ---
    azure_openai_endpoint: str  # e.g. https://my-resource.openai.azure.com
    azure_openai_api_key: SecretStr
    azure_openai_deployment: str  # the *deployment name*, not the base model name
    azure_openai_api_version: str = "2024-10-21"  # GA version that supports structured outputs
    # None = don't send `temperature` (required for reasoning models such as o-series/gpt-5,
    # which only accept the default). Set e.g. 0.1 for models that support it (gpt-4o, gpt-4.1).
    azure_openai_temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    azure_openai_timeout_seconds: float = Field(default=60.0, gt=0)
    azure_openai_max_retries: int = Field(default=2, ge=0, le=10)

    # --- Webhook security ---
    webhook_secret: SecretStr

    # --- Agent behaviour ---
    # Comma-separated in .env (ALLOWED_TAGS=checkout,auth,billing). Empty = no restriction.
    allowed_tags: Annotated[list[str], NoDecode] = Field(default_factory=list)
    auto_apply_confidence_threshold: float = Field(default=0.80, ge=0.0, le=1.0)
    dry_run: bool = True

    @field_validator("ado_org_url", "azure_openai_endpoint")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("allowed_tags", mode="before")
    @classmethod
    def _split_allowed_tags(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [tag.strip() for tag in value.split(",") if tag.strip()]
        return value

    @field_validator("webhook_secret")
    @classmethod
    def _require_strong_secret(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_WEBHOOK_SECRET_LENGTH:
            raise ValueError(
                f"WEBHOOK_SECRET must be at least {MIN_WEBHOOK_SECRET_LENGTH} characters long"
            )
        return value


@lru_cache
def get_settings() -> Settings:
    """Load settings lazily so importing the package never requires env vars."""
    return Settings()  # type: ignore[call-arg]
