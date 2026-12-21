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
from .domain import priority_for
from .triage import TriageResult, triage_ticket
from .triage.cluster import apply_cluster
from .triage.site_volume import apply_site_spike, is_site_spike

log = logging.getLogger(__name__)


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def ticket_pipeline(*, requester_name: str, requester_email: str, subject: str,
                    description: str, channel: str = "web", site: str | None = None) -> Iterator[dict]:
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
            site=site,
        )
    yield {"step": "received", "ms": _ms(t0), "ticket_id": ticket_id, "channel": channel, "site": site}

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

    # 4. Cluster check: is this one of several open tickets with the same symptom?
    #    Site spike check: are there far more tickets than usual from this site?
    #    Then 5. priority (deterministic matrix) and SLA due dates (policy table).
    t0 = time.perf_counter()
    with pool.connection() as conn:
        result, cluster = check_cluster(conn, ticket_id, result)
        result, cluster["site_volume"] = check_site_volume(conn, ticket_id, result)
        repo.save_triage(conn, ticket_id, result)
        if cluster["is_cluster"]:
            cluster["parent_ticket_id"] = repo.link_cluster(conn, [ticket_id, *result.cluster_ticket_ids])
            cluster["escalated_ticket_ids"] = escalate_cluster(conn, result.cluster_ticket_ids, ticket_id)
        ticket = repo.get_ticket(conn, ticket_id)
    yield {"step": "cluster", "ms": _ms(t0), **cluster}
    t0 = time.perf_counter()
    yield {"step": "priority", "impact": result.impact, "urgency": result.urgency, "priority": result.priority}
    yield {"step": "sla", "ms": _ms(t0), "priority": result.priority,
           "created_at": ticket["created_at"], "response_due_at": ticket["response_due_at"],
           "resolve_due_at": ticket["resolve_due_at"]}

    # 6. Alert the team for P1/P2.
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
            "cluster_size": cluster["size"] if cluster["is_cluster"] else None,
            "site": site,
            "site_spike": bool(cluster["site_volume"] and cluster["site_volume"]["spike"]),
        })
        if not sent:
            reason = "n8n webhook not configured or unreachable"
    yield {"step": "notify", "priority": result.priority, "sent": sent, "reason": reason}

    yield {"step": "done", "ticket_id": ticket_id, "suggested_reply": result.suggested_reply,
           "triage": {k: v for k, v in asdict(result).items() if k != "suggested_reply"}}


def check_cluster(conn, ticket_id: int, result: TriageResult) -> tuple[TriageResult, dict]:
    """Look for open tickets with the same symptom and apply the cluster rule."""
    rows = repo.find_cluster_candidates(conn, ticket_id, result.category, settings.cluster_window_minutes)
    impact_before = result.impact
    result, raised = apply_cluster(result, [r["id"] for r in rows], settings.cluster_threshold)
    size = len(rows) + 1
    return result, {
        "is_cluster": size >= settings.cluster_threshold,
        "size": size,
        "threshold": settings.cluster_threshold,
        "window_minutes": settings.cluster_window_minutes,
        "related": [{"id": r["id"], "subject": r["subject"], "site": r["site"]} for r in rows],
        "impact_before": impact_before,
        "impact_after": result.impact,
        "raised": raised,
        "parent_ticket_id": None,
        "escalated_ticket_ids": [],
    }


def check_site_volume(conn, ticket_id: int, result: TriageResult) -> tuple[TriageResult, dict | None]:
    """Compare the site's ticket count with its usual count; on a spike, ask for a human.

    Returns None as the info when the ticket names no site.
    """
    row = repo.site_volume(conn, ticket_id, settings.cluster_window_minutes, settings.site_baseline_weeks)
    if row is None:
        return result, None
    count, baseline = row["count"], round(row["baseline"], 1)
    spike = is_site_spike(count, baseline, settings.site_spike_min, settings.site_spike_factor)
    if spike:
        repo.add_event(conn, ticket_id, "note", "site-spike-rule",
                       {"text": f"{row['site']}: {count} tickets in the last {settings.cluster_window_minutes} min, "
                                f"usually {baseline:g} at this hour and weekday. Check whether they are one "
                                f"incident; impact was not changed."})
    return apply_site_spike(result, spike), {
        "site": row["site"],
        "count": count,
        "baseline": baseline,
        "window_minutes": settings.cluster_window_minutes,
        "baseline_weeks": settings.site_baseline_weeks,
        "min_count": settings.site_spike_min,
        "factor": settings.site_spike_factor,
        "spike": spike,
    }


def escalate_cluster(conn, member_ids: list[int], trigger_id: int) -> list[int]:
    """Raise impact on earlier tickets of a cluster too: the first "nothing works" was part of it.

    A human decision is never overridden; the rule only adds a new automatic
    decision to tickets that are still on their automatic triage.
    """
    escalated = []
    cluster_ids = sorted({trigger_id, *member_ids})
    for member_id in member_ids:
        latest = repo.latest_triage(conn, member_id)
        if not latest or latest["source"] == "human" or latest["impact"] == "high":
            continue
        repo.save_triage(conn, member_id, TriageResult(
            source="rules", category=latest["category"], impact="high", urgency=latest["urgency"],
            priority=priority_for("high", latest["urgency"]), confidence=latest["confidence"],
            needs_human=True, summary=latest["summary"] or "", suggested_reply=latest["suggested_reply"] or "",
            kb_article_ids=latest["kb_article_ids"] or [],
            cluster_ticket_ids=[i for i in cluster_ids if i != member_id], model="cluster-rule",
        ))
        repo.add_event(conn, member_id, "note", "cluster-rule",
                       {"text": f"Impact raised to high: ticket #{trigger_id} has the same symptom "
                                f"({len(cluster_ids)} open tickets)."})
        escalated.append(member_id)
    return escalated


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
