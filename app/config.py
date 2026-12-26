from __future__ import annotations

from functools import lru_cache
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = Field(default="development", alias="APP_ENV")
    app_secret_key: str = Field(default="dev-secret-change-me", alias="APP_SECRET_KEY")
    eval_hooks: bool = Field(default=True, alias="EVAL_HOOKS")
    port: int = Field(default=8000, alias="PORT")

    database_url: str = Field(
        default="sqlite:///./dellivery_ndr.db",
        alias="DATABASE_URL",
    )

    tms_base_url: str = Field(
        default="https://d2fx6o52qv8n2b.cloudfront.net",
        alias="TMS_BASE_URL",
    )
    tms_api_key: str = Field(default="", alias="TMS_API_KEY")
    tms_rate_limit_per_min: int = Field(default=25, alias="TMS_RATE_LIMIT_PER_MIN")
    tms_poll_interval_seconds: int = Field(default=60, alias="TMS_POLL_INTERVAL_SECONDS")
    tms_poll_enabled: bool = Field(default=True, alias="TMS_POLL_ENABLED")

    llm_provider: str = Field(default="gemini", alias="LLM_PROVIDER")
    llm_model: str = Field(default="gemini-3.5-flash-lite", alias="LLM_MODEL")
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    llm_input_cost_per_1m_inr: float = Field(default=8.5, alias="LLM_INPUT_COST_PER_1M_INR")
    llm_output_cost_per_1m_inr: float = Field(default=34.0, alias="LLM_OUTPUT_COST_PER_1M_INR")

    reminder_delay_minutes: int = Field(default=30, alias="REMINDER_DELAY_MINUTES")
    desk_contact: str = Field(
        default="Dellivery NDR Desk: +91-124-400-0100 | ndr-desk@dellivery.example",
        alias="DESK_CONTACT",
    )

    ops_admin_username: str = Field(default="admin", alias="OPS_ADMIN_USERNAME")
    ops_admin_password: str = Field(default="admin-dev-pass", alias="OPS_ADMIN_PASSWORD")

    feature_decision_trail: bool = Field(default=False, alias="FEATURE_DECISION_TRAIL")
    feature_failure_demo: bool = Field(default=False, alias="FEATURE_FAILURE_DEMO")
    feature_quick_replies: bool = Field(default=False, alias="FEATURE_QUICK_REPLIES")
    feature_handoff_card: bool = Field(default=False, alias="FEATURE_HANDOFF_CARD")
    feature_voice_followup: bool = Field(default=False, alias="FEATURE_VOICE_FOLLOWUP")
    feature_brand_settings: bool = Field(default=False, alias="FEATURE_BRAND_SETTINGS")

    @property
    def sqlalchemy_database_url(self) -> str:
        url = self.database_url.strip()
        if url.startswith("postgres://"):
            return "postgresql+psycopg://" + url[len("postgres://") :]
        if url.startswith("postgresql://") and "+psycopg" not in url:
            return "postgresql+psycopg://" + url[len("postgresql://") :]
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()
