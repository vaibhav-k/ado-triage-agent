from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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

    # --- LLM ---
    openai_api_key: SecretStr
    openai_model: str = "gpt-4o-mini"
    openai_timeout_seconds: float = Field(default=60.0, gt=0)
    openai_max_retries: int = Field(default=2, ge=0, le=10)

    # --- Webhook security ---
    webhook_secret: SecretStr

    # --- Agent behaviour ---
    auto_apply_confidence_threshold: float = Field(default=0.80, ge=0.0, le=1.0)
    dry_run: bool = True

    @field_validator("ado_org_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("webhook_secret")
    @classmethod
    def _require_strong_secret(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < 16:
            raise ValueError("WEBHOOK_SECRET must be at least 16 characters long")
        return value


@lru_cache
def get_settings() -> Settings:
    """Load settings lazily so importing the package never requires env vars."""
    return Settings()  # type: ignore[call-arg]
