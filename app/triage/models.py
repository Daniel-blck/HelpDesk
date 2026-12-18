from dataclasses import dataclass, field

from ..domain import Level, Priority


@dataclass
class KbCandidate:
    """A knowledge-base article found by full-text search for a ticket."""

    id: int
    title: str
    category: str
    excerpt: str
    rank: float = 0.0


@dataclass
class TriageResult:
    source: str  # "llm" or "rules"
    category: str
    impact: Level
    urgency: Level
    priority: Priority
    confidence: Level
    needs_human: bool
    summary: str
    suggested_reply: str
    kb_article_ids: list[int] = field(default_factory=list)
    cluster_ticket_ids: list[int] = field(default_factory=list)
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: int | None = None
    error: str | None = None
