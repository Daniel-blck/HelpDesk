"""All SQL lives here. Plain parameterised queries, no ORM."""

from typing import Any

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from .triage import KbCandidate, TriageResult

Conn = Connection[DictRow]


# ---------------------------------------------------------------- knowledge base

def search_kb(conn: Conn, text: str, limit: int = 4) -> list[KbCandidate]:
    """Full-text search with OR semantics: any shared word counts, ranked by ts_rank."""
    rows = conn.execute(
        """
        WITH q AS (
            -- Turn the ticket text into "word1 | word2 | ..." (quoted, so symbols are safe).
            SELECT string_agg(quote_literal(lexeme), ' | ')::tsquery AS query
            FROM unnest(to_tsvector('simple', %(text)s))
            WHERE length(lexeme) >= 3
        )
        SELECT a.id, a.title, a.category, left(a.body, 600) AS excerpt,
               ts_rank(a.tsv, q.query) AS rank
        FROM kb_articles a, q
        WHERE q.query IS NOT NULL AND a.tsv @@ q.query
        ORDER BY rank DESC
        LIMIT %(limit)s
        """,
        {"text": text, "limit": limit},
    ).fetchall()
    return [KbCandidate(r["id"], r["title"], r["category"], r["excerpt"], float(r["rank"])) for r in rows]


def get_kb_articles(conn: Conn, ids: list[int]) -> list[dict[str, Any]]:
    if not ids:
        return []
    return conn.execute(
        "SELECT id, slug, title, category, body FROM kb_articles WHERE id = ANY(%s) ORDER BY id",
        (ids,),
    ).fetchall()


def upsert_kb_article(conn: Conn, slug: str, title: str, category: str, body: str) -> None:
    conn.execute(
        """
        INSERT INTO kb_articles (slug, title, category, body)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (slug) DO UPDATE
        SET title = EXCLUDED.title, category = EXCLUDED.category, body = EXCLUDED.body
        """,
        (slug, title, category, body),
    )


# ---------------------------------------------------------------- tickets

def insert_ticket(
    conn: Conn,
    *,
    requester_name: str,
    requester_email: str,
    subject: str,
    description: str,
    channel: str = "web",
    site: str | None = None,
    created_at=None,
) -> int:
    row = conn.execute(
        """
        INSERT INTO tickets (requester_name, requester_email, subject, description, channel, site, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, coalesce(%s, now()))
        RETURNING id
        """,
        (requester_name, requester_email, subject, description, channel, site or None, created_at),
    ).fetchone()
    ticket_id = row["id"]
    add_event(conn, ticket_id, "created", requester_email, {"channel": channel}, at=created_at)
    return ticket_id


def save_triage(conn: Conn, ticket_id: int, t: TriageResult, at=None) -> None:
    """Store the triage decision and apply it to the ticket, including SLA due dates."""
    conn.execute(
        """
        INSERT INTO ticket_triage
            (ticket_id, source, category, impact, urgency, priority, confidence, needs_human,
             summary, suggested_reply, kb_article_ids, cluster_ticket_ids, model, input_tokens,
             output_tokens, latency_ms, error, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, coalesce(%s, now()))
        """,
        (ticket_id, t.source, t.category, t.impact, t.urgency, t.priority, t.confidence,
         t.needs_human, t.summary, t.suggested_reply, t.kb_article_ids, t.cluster_ticket_ids, t.model,
         t.input_tokens, t.output_tokens, t.latency_ms, t.error, at),
    )
    # Due dates are always counted from ticket creation, using the SLA policy table.
    conn.execute(
        """
        UPDATE tickets t
        SET category        = %(category)s,
            priority        = %(priority)s,
            response_due_at = t.created_at + make_interval(mins => p.response_minutes),
            resolve_due_at  = t.created_at + make_interval(mins => p.resolve_minutes)
        FROM sla_policies p
        WHERE t.id = %(id)s AND p.priority = %(priority)s
        """,
        {"id": ticket_id, "category": t.category, "priority": t.priority},
    )
    add_event(conn, ticket_id, "triaged", t.source,
              {"category": t.category, "priority": t.priority, "model": t.model}, at=at)


# ---------------------------------------------------------------- clusters

def find_cluster_candidates(conn: Conn, ticket_id: int, category: str, window_minutes: int,
                            min_shared_words: int = 2) -> list[dict[str, Any]]:
    """Open tickets that look like the same problem as `ticket_id`.

    Same problem = same category, opened within `window_minutes` before this
    ticket, at least `min_shared_words` words in common (English stemming,
    stop words removed) and the same site when both tickets name one.
    """
    return conn.execute(
        """
        WITH me AS (
            SELECT id, site, created_at,
                   array(SELECT DISTINCT lexeme
                         FROM unnest(to_tsvector('english', subject || ' ' || description))
                         WHERE length(lexeme) >= 3) AS words
            FROM tickets WHERE id = %(id)s
        )
        SELECT t.id, t.subject, t.site, t.created_at, t.priority, t.parent_ticket_id, shared.n AS shared_words
        FROM tickets t
        CROSS JOIN me
        CROSS JOIN LATERAL (
            SELECT count(DISTINCT u.lexeme) AS n
            FROM unnest(to_tsvector('english', t.subject || ' ' || t.description)) u
            WHERE u.lexeme = ANY (me.words)
        ) shared
        WHERE t.id <> me.id
          AND t.status IN ('new', 'open', 'pending')
          AND t.category = %(category)s
          AND t.created_at BETWEEN me.created_at - make_interval(mins => %(window)s) AND me.created_at
          AND (me.site IS NULL OR t.site IS NULL OR lower(t.site) = lower(me.site))
          AND shared.n >= %(min_shared)s
        ORDER BY t.created_at
        """,
        {"id": ticket_id, "category": category, "window": window_minutes, "min_shared": min_shared_words},
    ).fetchall()


def site_volume(conn: Conn, ticket_id: int, window_minutes: int, weeks: int) -> dict[str, Any] | None:
    """Tickets from this ticket's site in the last window, and the usual count.

    `count` includes every ticket from the site (any category, any status)
    opened in the `window_minutes` up to this ticket, the ticket itself too.
    `baseline` is the average count in the same window 1..`weeks` weeks ago:
    same weekday and hour, so a busy Monday morning is compared with other
    Monday mornings. Returns None when the ticket has no site.
    """
    return conn.execute(
        """
        WITH me AS (SELECT id, site, created_at FROM tickets WHERE id = %(id)s AND site IS NOT NULL)
        SELECT me.site,
               (SELECT count(*) FROM tickets t
                WHERE lower(t.site) = lower(me.site)
                  AND t.created_at >  me.created_at - make_interval(mins => %(window)s)
                  AND t.created_at <= me.created_at) AS count,
               (SELECT count(*)::float / %(weeks)s
                FROM generate_series(1, %(weeks)s) AS k
                JOIN tickets t
                  ON lower(t.site) = lower(me.site)
                 AND t.created_at >  me.created_at - make_interval(days => 7 * k, mins => %(window)s)
                 AND t.created_at <= me.created_at - make_interval(days => 7 * k)) AS baseline
        FROM me
        """,
        {"id": ticket_id, "window": window_minutes, "weeks": weeks},
    ).fetchone()


def link_cluster(conn: Conn, ticket_ids: list[int]) -> int:
    """Point every ticket of a cluster at its oldest ticket (the parent incident)."""
    parent = conn.execute(
        """
        SELECT coalesce(min(parent_ticket_id), min(id)) AS parent
        FROM tickets WHERE id = ANY(%s)
        """,
        (ticket_ids,),
    ).fetchone()["parent"]
    conn.execute(
        """
        UPDATE tickets SET parent_ticket_id = %s
        WHERE id = ANY(%s) AND id <> %s AND parent_ticket_id IS NULL
        """,
        (parent, ticket_ids, parent),
    )
    return parent


def cluster_members(conn: Conn, ticket_id: int) -> list[dict[str, Any]]:
    """Tickets in the same cluster as `ticket_id` (parent and siblings), without the ticket itself."""
    return conn.execute(
        """
        WITH root AS (SELECT coalesce(parent_ticket_id, id) AS id FROM tickets WHERE id = %(id)s)
        SELECT t.id, t.subject, t.site, t.status, t.priority, t.created_at, t.requester_name
        FROM tickets t, root
        WHERE (t.id = root.id OR t.parent_ticket_id = root.id) AND t.id <> %(id)s
        ORDER BY t.created_at
        """,
        {"id": ticket_id},
    ).fetchall()


def add_event(conn: Conn, ticket_id: int, event_type: str, actor: str,
              payload: dict | None = None, at=None) -> None:
    conn.execute(
        """
        INSERT INTO ticket_events (ticket_id, event_type, actor, payload, created_at)
        VALUES (%s, %s, %s, %s, coalesce(%s, now()))
        """,
        (ticket_id, event_type, actor, Jsonb(payload or {}), at),
    )


def list_tickets(conn: Conn, *, status: str | None = None, priority: str | None = None,
                 sla_state: str | None = None, q: str | None = None,
                 limit: int = 100) -> list[dict[str, Any]]:
    return conn.execute(
        """
        SELECT s.*, t.requester_name, t.channel
        FROM v_ticket_sla s
        JOIN tickets t USING (id)
        WHERE (%(status)s::text   IS NULL OR s.status    = %(status)s)
          AND (%(priority)s::text IS NULL OR s.priority  = %(priority)s)
          AND (%(sla)s::text      IS NULL OR s.sla_state = %(sla)s)
          AND (%(q)s::text        IS NULL OR s.subject ILIKE '%%' || %(q)s || '%%')
        ORDER BY
          CASE WHEN s.status IN ('resolved', 'closed') THEN 1 ELSE 0 END,
          s.priority NULLS FIRST,
          s.resolve_due_at NULLS FIRST
        LIMIT %(limit)s
        """,
        {"status": status, "priority": priority, "sla": sla_state, "q": q, "limit": limit},
    ).fetchall()


def get_ticket(conn: Conn, ticket_id: int) -> dict[str, Any] | None:
    return conn.execute(
        """
        SELECT t.*, s.sla_state, s.response_sla_met, s.resolve_sla_met
        FROM tickets t JOIN v_ticket_sla s USING (id)
        WHERE t.id = %s
        """,
        (ticket_id,),
    ).fetchone()


def latest_triage(conn: Conn, ticket_id: int) -> dict[str, Any] | None:
    return conn.execute(
        "SELECT * FROM ticket_triage WHERE ticket_id = %s ORDER BY created_at DESC, id DESC LIMIT 1",
        (ticket_id,),
    ).fetchone()


def first_auto_triage(conn: Conn, ticket_id: int) -> dict[str, Any] | None:
    return conn.execute(
        """
        SELECT * FROM ticket_triage
        WHERE ticket_id = %s AND source IN ('llm', 'rules')
        ORDER BY created_at, id LIMIT 1
        """,
        (ticket_id,),
    ).fetchone()


def ticket_events(conn: Conn, ticket_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT * FROM ticket_events WHERE ticket_id = %s ORDER BY created_at, id",
        (ticket_id,),
    ).fetchall()


def record_reply(conn: Conn, ticket_id: int, agent: str, body: str, at=None) -> None:
    """Agent sends the first (or a further) reply. Sets first_response_at only once."""
    conn.execute(
        """
        UPDATE tickets
        SET first_response_at = coalesce(first_response_at, coalesce(%(at)s, now())),
            status   = CASE WHEN status = 'new' THEN 'open' ELSE status END,
            assignee = coalesce(assignee, %(agent)s)
        WHERE id = %(id)s
        """,
        {"id": ticket_id, "agent": agent, "at": at},
    )
    add_event(conn, ticket_id, "reply_sent", agent, {"body": body}, at=at)


def set_status(conn: Conn, ticket_id: int, status: str, agent: str, at=None) -> None:
    conn.execute(
        """
        UPDATE tickets
        SET status = %(status)s,
            resolved_at = CASE
                WHEN %(status)s IN ('resolved', 'closed') THEN coalesce(resolved_at, coalesce(%(at)s, now()))
                ELSE NULL END
        WHERE id = %(id)s
        """,
        {"id": ticket_id, "status": status, "at": at},
    )
    add_event(conn, ticket_id, "status_changed", agent, {"status": status}, at=at)


# ---------------------------------------------------------------- reporting

def open_tickets_board(conn: Conn) -> list[dict[str, Any]]:
    """Open tickets with their SLA windows, for the live wallboard."""
    return conn.execute(
        """
        SELECT s.id, s.subject, s.category, s.priority, s.status, s.assignee, s.sla_state,
               s.created_at, s.response_due_at, s.resolve_due_at, s.first_response_at,
               t.requester_name, t.channel
        FROM v_ticket_sla s JOIN tickets t USING (id)
        WHERE s.status IN ('new', 'open', 'pending') AND s.resolve_due_at IS NOT NULL
        ORDER BY s.resolve_due_at
        LIMIT 60
        """
    ).fetchall()


def at_risk_tickets(conn: Conn) -> list[dict[str, Any]]:
    """Open tickets whose SLA is at risk or already breached (used by the n8n monitor)."""
    return conn.execute(
        """
        SELECT id, subject, priority, status, assignee, sla_state,
               resolve_due_at,
               round(extract(epoch FROM (resolve_due_at - now())) / 60)::int AS minutes_left
        FROM v_ticket_sla
        WHERE status IN ('new', 'open', 'pending')
          AND sla_state IN ('at_risk', 'breached')
        ORDER BY resolve_due_at
        """
    ).fetchall()


def dashboard_stats(conn: Conn) -> dict[str, Any]:
    kpi = conn.execute(
        """
        SELECT
            count(*) FILTER (WHERE status IN ('new', 'open', 'pending'))           AS open_tickets,
            count(*) FILTER (WHERE sla_state = 'at_risk')                          AS at_risk,
            count(*) FILTER (WHERE sla_state = 'breached'
                             AND status IN ('new', 'open', 'pending'))             AS breached_open,
            round(100.0 * count(*) FILTER (WHERE resolve_sla_met)
                  / nullif(count(*) FILTER (WHERE resolve_sla_met IS NOT NULL), 0), 1) AS resolve_sla_pct,
            round(100.0 * count(*) FILTER (WHERE response_sla_met)
                  / nullif(count(*) FILTER (WHERE response_sla_met IS NOT NULL), 0), 1) AS response_sla_pct,
            round(avg(response_minutes))::int                                      AS avg_response_minutes
        FROM v_ticket_sla
        WHERE created_at > now() - interval '30 days'
        """
    ).fetchone()
    daily = conn.execute(
        "SELECT * FROM v_sla_daily WHERE day > current_date - 30 ORDER BY day"
    ).fetchall()
    by_category = conn.execute(
        """
        SELECT coalesce(category, 'Untriaged') AS category, count(*) AS tickets,
               round(avg(resolve_minutes) / 60.0, 1) AS avg_resolve_hours
        FROM v_ticket_sla
        WHERE created_at > now() - interval '30 days'
        GROUP BY 1 ORDER BY 2 DESC
        """
    ).fetchall()
    by_priority = conn.execute(
        """
        SELECT p.priority, p.label, count(s.id) AS tickets,
               count(s.id) FILTER (WHERE s.resolve_sla_met = false) AS breached
        FROM sla_policies p
        LEFT JOIN v_ticket_sla s
               ON s.priority = p.priority AND s.created_at > now() - interval '30 days'
        GROUP BY p.priority, p.label ORDER BY p.priority
        """
    ).fetchall()
    agreement = conn.execute("SELECT * FROM v_triage_agreement ORDER BY source").fetchall()
    ai_usage = conn.execute(
        """
        SELECT count(*) AS calls,
               coalesce(sum(input_tokens), 0)  AS input_tokens,
               coalesce(sum(output_tokens), 0) AS output_tokens,
               round(avg(latency_ms))::int     AS avg_latency_ms,
               count(*) FILTER (WHERE error IS NOT NULL) AS fallbacks
        FROM ticket_triage
        WHERE source = 'llm' OR error IS NOT NULL
        """
    ).fetchone()
    return {
        "kpi": kpi,
        "daily": daily,
        "by_category": by_category,
        "by_priority": by_priority,
        "agreement": agreement,
        "ai_usage": ai_usage,
    }
