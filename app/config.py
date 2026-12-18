"""Application settings, read once from environment variables."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    # Claude is optional: without an API key the app falls back to rule-based triage.
    anthropic_api_key: str | None
    claude_model: str
    llm_enabled: bool
    # Optional n8n webhook that receives new P1/P2 tickets.
    n8n_webhook_url: str | None
    # Cluster check: this many open tickets with the same symptom (the new one
    # included), opened within the window, raise impact to high.
    cluster_threshold: int = 3
    cluster_window_minutes: int = 60


def load_settings() -> Settings:
    api_key = os.getenv("ANTHROPIC_API_KEY") or None
    return Settings(
        database_url=os.getenv(
            "DATABASE_URL", "postgresql://helpdesk:helpdesk@localhost:5433/helpdesk"
        ),
        anthropic_api_key=api_key,
        claude_model=os.getenv("CLAUDE_MODEL", "claude-opus-5-5"),
        llm_enabled=api_key is not None and os.getenv("LLM_TRIAGE", "on").lower() != "off",
        n8n_webhook_url=os.getenv("N8N_WEBHOOK_URL") or None,
        cluster_threshold=int(os.getenv("CLUSTER_THRESHOLD", "3")),
        cluster_window_minutes=int(os.getenv("CLUSTER_WINDOW_MINUTES", "60")),
    )


settings = load_settings()
