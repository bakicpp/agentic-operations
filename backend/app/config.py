"""Runtime configuration, loaded from environment variables (prefix ``AOPS_``)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AOPS_", env_file=".env", extra="ignore")

    # Persistence. Postgres in every real deployment; SQLite is supported for tests.
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/agentic_ops"

    # Agent reasoning backend.
    #   claude    - Claude via the Anthropic SDK (requires ANTHROPIC_API_KEY or an `ant auth login` profile)
    #   heuristic - deterministic rule-based analyzer over the same tool outputs (no LLM; tests / offline demo)
    #   auto      - claude when credentials are present, otherwise heuristic
    agent_mode: Literal["claude", "heuristic", "auto"] = "auto"
    # Any Claude model id. Request shape and pricing come from app/agent/model_profiles.py; for a
    # model not listed there, set the two price overrides to enable spend tracking and caps.
    claude_model: str = "claude-haiku-5-5"
    # Opus / Fable / Mythos are refused unless this is set: no accidental premium spend.
    claude_allow_premium_models: bool = False
    # Server-side refusal fallback may answer on another model; off so the configured model is the
    # only one ever billed. A response from any other model is rejected.
    claude_server_fallback: bool = False
    claude_price_input_per_mtok: float | None = None
    claude_price_output_per_mtok: float | None = None
    # Hard USD ceiling on Claude API spend for this process (None = no cap). A call is refused when
    # its worst-case cost would cross the cap.
    claude_max_spend_usd: float | None = Field(default=None, gt=0)
    claude_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    claude_max_tokens: int = 16000
    claude_request_timeout_s: float = 180.0
    claude_max_turns: int = Field(default=12, ge=2, le=40)
    # Hard cost ceiling per analysis (sum of input tokens across model turns). Exceeding it ends the
    # analysis with a ReasoningError -> failed_safe, never a silent fallback.
    claude_max_input_tokens_per_analysis: int = Field(default=250_000, ge=10_000)

    # Reliability bounds.
    tool_timeout_s: float = 10.0
    tool_max_attempts: int = Field(default=3, ge=1, le=5)
    tool_backoff_base_s: float = 0.2
    max_proposals: int = Field(default=3, ge=1, le=5)
    verify_checks: int = Field(default=3, ge=1, le=10)
    verify_interval_s: float = 0.5

    # Simulated environment pacing (makes the live timeline readable in the dashboard).
    sim_tool_latency_ms: int = 250

    cors_origins: list[str] = ["http://localhost:3000"]
    resume_on_startup: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
