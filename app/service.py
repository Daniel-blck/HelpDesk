"""Use cases that combine SQL, triage and notifications.

The ticket pipeline is written as a generator of step events. The JSON API
simply runs it to the end; the portal streams the same events to the browser,
so the "live pipeline" view shows what really happens, step by step.
"""

import logging
import time
from collections.abc import Iterator
from dataclasses import asdict

import httpx

from . import repo
from .config import settings
from .db import pool
from .triage import triage_ticket

log = logging.getLogger(__name__)


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def ticket_pipeline(*, requester_name: str, requester_email: str, subject: str,
                    description: str, channel: str = "web") -> Iterator[dict]:
    # 1. Save the ticket first: even if triage fails, the request is never lost.
    t0 = time.perf_counter()
    with pool.connection() as conn:
        ticket_id = repo.insert_ticket(
            conn,
            requester_name=requester_name,
            requester_email=requester_email,
            subject=subject,
            description=description,
            channel=channel,
        )
    yield {"step": "received", "ms": _ms(t0), "ticket_id": ticket_id, "channel": channel}

    # 2. Knowledge-base search (PostgreSQL full-text search).
    t0 = time.perf_counter()
    with pool.connection() as conn:
        kb = repo.search_kb(conn, f"{subject} {description}")
    yield {"step": "kb", "ms": _ms(t0),
           "articles": [{"id": a.id, "title": a.title, "category": a.category, "rank": round(a.rank, 3)}
                        for a in kb]}

    # 3. Triage without holding a database connection (the LLM call takes seconds).
    engine = "llm" if settings.llm_enabled else "rules"
    yield {"step": "triage_started", "engine": engine,
           "model": settings.claude_model if engine == "llm" else "rules-v1"}
    t0 = time.perf_counter()
    result = triage_ticket(subject, description, kb)
    yield {"step": "triage", "ms": _ms(t0), "source": result.source, "model": result.model,
           "category": result.category, "impact": result.impact, "urgency": result.urgency,
           "confidence": result.confidence, "needs_human": result.needs_human,
           "summary": result.summary, "kb_article_ids": result.kb_article_ids,
           "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
           "error": result.error}

    # 4. Priority (deterministic matrix) and SLA due dates (policy table).
    t0 = time.perf_counter()
    with pool.connection() as conn:
        repo.save_triage(conn, ticket_id, result)
        ticket = repo.get_ticket(conn, ticket_id)
    yield {"step": "priority", "impact": result.impact, "urgency": result.urgency, "priority": result.priority}
    yield {"step": "sla", "ms": _ms(t0), "priority": result.priority,
           "created_at": ticket["created_at"], "response_due_at": ticket["response_due_at"],
           "resolve_due_at": ticket["resolve_due_at"]}

    # 5. Alert the team for P1/P2.
    sent, reason = False, "only P1/P2 tickets trigger an alert"
    if result.priority in ("P1", "P2"):
        reason = None
        sent = notify_n8n({
            "event": "high_priority_ticket",
            "ticket_id": ticket_id,
            "priority": result.priority,
            "category": result.category,
            "summary": result.summary,
            "needs_human": result.needs_human,
        })
        if not sent:
            reason = "n8n webhook not configured or unreachable"
    yield {"step": "notify", "priority": result.priority, "sent": sent, "reason": reason}

    yield {"step": "done", "ticket_id": ticket_id, "suggested_reply": result.suggested_reply,
           "triage": {k: v for k, v in asdict(result).items() if k != "suggested_reply"}}


def create_and_triage_ticket(**kwargs) -> int:
    ticket_id = None
    for event in ticket_pipeline(**kwargs):
        if event["step"] == "received":
            ticket_id = event["ticket_id"]
    return ticket_id


def notify_n8n(payload: dict) -> bool:
    """Best effort: a notification problem must never break ticket creation."""
    if not settings.n8n_webhook_url:
        return False
    try:
        r = httpx.post(settings.n8n_webhook_url, json=payload, timeout=5.0)
        return r.is_success
    except httpx.HTTPError as exc:
        log.warning("n8n webhook failed: %s", exc)
        return False
