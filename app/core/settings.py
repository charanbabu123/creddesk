"""Application settings: one pydantic-settings model holding every SPEC §28 variable.

Values come from the environment and `.env` (gitignored). Secrets are `SecretStr`, so they never
appear in reprs or logs. Keep `.env.example` in sync: a test checks both directions.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

CommaList = Annotated[list[str], NoDecode]


def _split_csv(value: Any) -> Any:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


def normalize_base_url(url: str) -> str:
    """Strip whitespace, trailing slashes and a trailing `/v1`, so `/v1` is never doubled."""
    cleaned = url.strip().rstrip("/")
    if cleaned.lower().endswith("/v1"):
        cleaned = cleaned[: -len("/v1")].rstrip("/")
    return cleaned


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        env_ignore_empty=True,
    )

    # --- LLM gateway ---
    llm_provider: Literal["bifrost"] = "bifrost"
    bifrost_base_url: str = ""
    bifrost_api_key: SecretStr = SecretStr("")
    bifrost_max_concurrency: int = Field(default=2, ge=1, le=16)
    bifrost_timeout_s: float = Field(default=60.0, gt=0)

    # --- Model per role ---
    model_triage: str = "gemma3-12b"
    model_reasoning: str = "qwen3-14b"
    model_judge: str = "qwen3-14b"
    model_generator: CommaList = Field(default_factory=lambda: ["qwen3-14b", "gemma3-12b"])
    tco_models: CommaList = Field(
        default_factory=lambda: ["bifrost:gemma3-12b", "bifrost:qwen3-14b"]
    )
    reasoning_thinking: bool = False

    # --- Token budgets ---
    daily_token_budget: int = Field(default=10_000_000, ge=0)
    batch_token_budget: int = Field(default=2_000_000, ge=0)

    # --- Database and embeddings ---
    database_url: str = "postgresql+psycopg://creddesk:creddesk@localhost:5432/creddesk"
    # ADR-007: embeddings go through the gateway by default; verified by the embeddings probe
    embeddings_provider: Literal["bifrost", "fastembed", "fake"] = "bifrost"
    embedding_model: str = "qwen3-embedding:0.6b"
    embedding_dimension: int = Field(default=1024, ge=1, le=2000)  # HNSW indexes up to 2,000
    embedding_batch_size: int = Field(default=32, ge=1, le=256)

    # --- App ---
    admin_api_key: SecretStr = SecretStr("change-me")
    demo_emails: CommaList = Field(default_factory=list)
    # Off by default (draft-only): turn on only after evals.calibrate demonstrates the wrong-auto-
    # reply bound on dev data (docs/METHODOLOGY.md). Not demonstrated as of 2026-11-27.
    auto_reply_enabled: bool = False
    intel_dry_run: bool = True
    seed: int = 42

    # --- Jira Service Management ---
    jsm_base_url: str = ""
    jsm_email: str = ""
    jsm_api_token: SecretStr = SecretStr("")
    jsm_service_desk_id: str = ""
    # accountId of CredDesk's own Atlassian account. Every JSM/Jira write checks /myself against
    # it; empty = writes refused (CLAUDE.md rule 5). Not a secret.
    jsm_bot_account_id: str = Field(default="", pattern=r"^[A-Za-z0-9:_-]*$", max_length=128)
    # The dedicated sandbox project: the only project CredDesk accepts events from or writes to.
    jsm_project_key: str = Field(default="CRED", pattern=r"^[A-Z][A-Z0-9]{1,9}$")
    jsm_webhook_secret: SecretStr = SecretStr("")
    # Per-client token bucket on POST /webhooks/jsm (429 above it; Jira retries deliveries).
    webhook_rate_per_minute: float = Field(default=120.0, gt=0, le=100_000)
    webhook_burst: int = Field(default=60, ge=1, le=100_000)
    ops_monitor_interval_s: int = Field(default=300, ge=30, le=86_400)
    sla_monitor_interval_s: int = Field(default=300, ge=10)
    sla_warn_minutes: int = Field(default=30, ge=0)

    # --- Jira projects for product intelligence ---
    jira_eng_project_key: str = ""
    jira_ops_project_key: str = ""

    # --- Slack and Langfuse ---
    slack_webhook_url: SecretStr = SecretStr("")
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_monthly_unit_cap: int = Field(default=45_000, ge=0)

    # --- Tunnel ---
    ngrok_authtoken: SecretStr = SecretStr("")
    ngrok_domain: str = ""

    # --- Optional CRM ---
    hubspot_token: SecretStr = SecretStr("")

    _split_lists = field_validator("model_generator", "tco_models", "demo_emails", mode="before")(
        _split_csv
    )

    @field_validator("bifrost_base_url", mode="after")
    @classmethod
    def _normalize_gateway_url(cls, value: str) -> str:
        return normalize_base_url(value)

    @field_validator("model_generator", mode="after")
    @classmethod
    def _generator_not_empty(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("MODEL_GENERATOR needs at least one model")
        return value

    @property
    def gateway_api_base(self) -> str:
        """Base URL for the OpenAI SDK: the gateway URL plus exactly one `/v1`."""
        return f"{self.bifrost_base_url}/v1" if self.bifrost_base_url else ""

    @property
    def gateway_host(self) -> str:
        """Hostname of the gateway (lowercase), or "" when unset. Never log or display it."""
        if not self.bifrost_base_url:
            return ""
        return (urlsplit(self.bifrost_base_url).hostname or "").lower()

    def secret_values(self) -> list[str]:
        """Every secret value that must never reach a log line, trace or committed file."""
        values: list[str] = []
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, SecretStr):
                raw = value.get_secret_value()
                if raw and raw != "change-me":
                    values.append(raw)
        return values


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
