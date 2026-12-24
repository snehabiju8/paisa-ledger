from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # The API and worker connect as the least-privileged application role.
    database_url: str = "postgresql://ledger_app:app@localhost:5544/paisa"
    db_pool_min: int = 2
    db_pool_max: int = 20

    # Redis URL (for future caching/rate limits; money paths stay in Postgres).
    redis_url: str = "redis://localhost:6379/0"
    sqs_endpoint_url: str | None = None

    admin_token: str = "dev-admin-token"
    lab_mode: bool = False

    # Flat fee charged on each withdrawal (assumption; 0 turns it off).
    withdrawal_fee_paise: int = Field(default=500, ge=0)

    # Risk-check overall budget (ms) and fallback hold threshold (integer paise; 0 = always hold).
    risk_check_timeout_ms: int = Field(default=200, ge=1, le=30_000)
    risk_check_fallback_hold_paise: int = Field(default=1_000_000, ge=0)

    llm_provider: Literal["mock", "ollama"] = "mock"
    llm_model: str = "qwen2.5:3b-instruct"
    ollama_base_url: str = "http://localhost:11434"
    llm_timeout_seconds: float = 60.0

    recon_cron: str = "0 2 * * *"
    scheduler_timezone: str = "Asia/Kolkata"

    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
