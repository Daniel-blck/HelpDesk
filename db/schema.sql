-- HelpDesk Copilot schema (PostgreSQL 15+)
-- Applied automatically by docker-compose on the first start of an empty database,
-- or manually:  psql "$DATABASE_URL" -f db/schema.sql

BEGIN;

-- ---------------------------------------------------------------------------
-- Reference data
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS sla_policies (
    priority          text PRIMARY KEY CHECK (priority IN ('P1', 'P2', 'P3', 'P4')),
    label             text NOT NULL,
    response_minutes  integer NOT NULL CHECK (response_minutes > 0),
    resolve_minutes   integer NOT NULL CHECK (resolve_minutes > response_minutes)
);

INSERT INTO sla_policies (priority, label, response_minutes, resolve_minutes) VALUES
    ('P1', 'Critical', 15,  240),
    ('P2', 'High',     60,  480),
    ('P3', 'Medium',   240, 1440),
    ('P4', 'Low',      480, 4320)
ON CONFLICT (priority) DO NOTHING;

CREATE TABLE IF NOT EXISTS kb_articles (
    id        serial PRIMARY KEY,
    slug      text NOT NULL UNIQUE,
    title     text NOT NULL,
    category  text NOT NULL,
    body      text NOT NULL,
    -- Full-text search vector, kept in sync by PostgreSQL itself.
    tsv       tsvector GENERATED ALWAYS AS (
                  setweight(to_tsvector('simple', coalesce(title, '')), 'A') ||
                  setweight(to_tsvector('simple', coalesce(body,  '')), 'B')
              ) STORED
);

CREATE INDEX IF NOT EXISTS kb_articles_tsv_idx ON kb_articles USING gin (tsv);

-- ---------------------------------------------------------------------------
-- Tickets
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS tickets (
    id                 bigserial PRIMARY KEY,
    requester_name     text NOT NULL,
    requester_email    text NOT NULL,
    subject            text NOT NULL CHECK (length(subject) BETWEEN 3 AND 200),
    description        text NOT NULL CHECK (length(description) BETWEEN 5 AND 5000),
    channel            text NOT NULL DEFAULT 'web'
                       CHECK (channel IN ('web', 'email', 'telegram', 'phone')),
    category           text,
    priority           text REFERENCES sla_policies (priority),
    status             text NOT NULL DEFAULT 'new'
                       CHECK (status IN ('new', 'open', 'pending', 'resolved', 'closed')),
    assignee           text,
    -- Office / location of the requester. Optional; used to spot clusters
    -- ("the first of thirty tickets from one site").
    site               text CHECK (site IS NULL OR length(site) BETWEEN 2 AND 100),
    -- Set when the ticket joins a cluster: points at the oldest ticket of it.
    parent_ticket_id   bigint REFERENCES tickets (id) ON DELETE SET NULL,
    created_at         timestamptz NOT NULL DEFAULT now(),
    first_response_at  timestamptz,
    resolved_at        timestamptz,
    response_due_at    timestamptz,
    resolve_due_at     timestamptz,
    CHECK (first_response_at IS NULL OR first_response_at >= created_at),
    CHECK (resolved_at IS NULL OR resolved_at >= created_at)
);

CREATE INDEX IF NOT EXISTS tickets_status_idx     ON tickets (status);
CREATE INDEX IF NOT EXISTS tickets_created_at_idx ON tickets (created_at DESC);
-- Partial index: the SLA monitor only ever scans tickets that are still open.
CREATE INDEX IF NOT EXISTS tickets_open_due_idx   ON tickets (resolve_due_at)
    WHERE status IN ('new', 'open', 'pending');

-- Every triage decision is stored, so AI suggestions can be compared with
-- what a human agent finally decided.
CREATE TABLE IF NOT EXISTS ticket_triage (
    id               bigserial PRIMARY KEY,
    ticket_id        bigint NOT NULL REFERENCES tickets (id) ON DELETE CASCADE,
    source           text NOT NULL CHECK (source IN ('llm', 'rules', 'human')),
    category         text NOT NULL,
    impact           text NOT NULL CHECK (impact  IN ('high', 'medium', 'low')),
    urgency          text NOT NULL CHECK (urgency IN ('high', 'medium', 'low')),
    priority         text NOT NULL REFERENCES sla_policies (priority),
    confidence       text CHECK (confidence IN ('high', 'medium', 'low')),
    needs_human      boolean NOT NULL DEFAULT false,
    summary          text,
    suggested_reply  text,
    kb_article_ids   integer[] NOT NULL DEFAULT '{}',
    -- Open tickets with the same symptom found when this decision was made.
    cluster_ticket_ids bigint[] NOT NULL DEFAULT '{}',
    model            text,
    input_tokens     integer,
    output_tokens    integer,
    latency_ms       integer,
    error            text,
    created_at       timestamptz NOT NULL DEFAULT now()
);

-- Databases created before the cluster check: add the new columns in place.
ALTER TABLE tickets       ADD COLUMN IF NOT EXISTS site text
    CHECK (site IS NULL OR length(site) BETWEEN 2 AND 100);
ALTER TABLE tickets       ADD COLUMN IF NOT EXISTS parent_ticket_id bigint
    REFERENCES tickets (id) ON DELETE SET NULL;
ALTER TABLE ticket_triage ADD COLUMN IF NOT EXISTS cluster_ticket_ids bigint[] NOT NULL DEFAULT '{}';

-- The cluster check scans recent open tickets of one category.
CREATE INDEX IF NOT EXISTS tickets_open_category_idx ON tickets (category, created_at)
    WHERE status IN ('new', 'open', 'pending');

-- The site spike check counts recent tickets of one site, in any status.
CREATE INDEX IF NOT EXISTS tickets_site_created_idx ON tickets (lower(site), created_at)
    WHERE site IS NOT NULL;

CREATE INDEX IF NOT EXISTS ticket_triage_ticket_idx ON ticket_triage (ticket_id, created_at);

CREATE TABLE IF NOT EXISTS ticket_events (
    id          bigserial PRIMARY KEY,
    ticket_id   bigint NOT NULL REFERENCES tickets (id) ON DELETE CASCADE,
    event_type  text NOT NULL CHECK (event_type IN
                ('created', 'triaged', 'reply_sent', 'status_changed', 'reclassified', 'note')),
    actor       text NOT NULL,
    payload     jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ticket_events_ticket_idx ON ticket_events (ticket_id, created_at);

-- ---------------------------------------------------------------------------
-- Reporting views
-- ---------------------------------------------------------------------------

-- One row per ticket with its SLA state. "at_risk" = less than 25 % of the
-- resolution window left and the ticket is still open.
CREATE OR REPLACE VIEW v_ticket_sla AS
SELECT
    t.id,
    t.subject,
    t.category,
    t.priority,
    t.status,
    t.assignee,
    t.created_at,
    t.response_due_at,
    t.resolve_due_at,
    t.first_response_at,
    t.resolved_at,
    round(extract(epoch FROM (t.first_response_at - t.created_at)) / 60)::int AS response_minutes,
    round(extract(epoch FROM (t.resolved_at       - t.created_at)) / 60)::int AS resolve_minutes,
    CASE
        WHEN t.response_due_at IS NULL THEN NULL
        WHEN t.first_response_at IS NOT NULL THEN t.first_response_at <= t.response_due_at
        WHEN now() > t.response_due_at THEN false
    END AS response_sla_met,
    CASE
        WHEN t.resolve_due_at IS NULL THEN NULL
        WHEN t.resolved_at IS NOT NULL THEN t.resolved_at <= t.resolve_due_at
        WHEN now() > t.resolve_due_at THEN false
    END AS resolve_sla_met,
    CASE
        WHEN t.resolve_due_at IS NULL THEN 'untriaged'
        WHEN t.status IN ('resolved', 'closed') AND t.resolved_at <= t.resolve_due_at THEN 'met'
        WHEN t.status IN ('resolved', 'closed') THEN 'breached'
        WHEN now() > t.resolve_due_at THEN 'breached'
        WHEN t.resolve_due_at - now() < (t.resolve_due_at - t.created_at) * 0.25 THEN 'at_risk'
        ELSE 'on_track'
    END AS sla_state
FROM tickets t;

-- Daily KPIs for the dashboard (last 30 days are selected by the app).
CREATE OR REPLACE VIEW v_sla_daily AS
SELECT
    date_trunc('day', created_at)::date                              AS day,
    count(*)                                                         AS tickets,
    count(*) FILTER (WHERE resolved_at IS NOT NULL)                  AS resolved,
    round(100.0 * count(*) FILTER (WHERE response_sla_met)
          / nullif(count(*) FILTER (WHERE response_sla_met IS NOT NULL), 0), 1) AS response_sla_pct,
    round(100.0 * count(*) FILTER (WHERE resolve_sla_met)
          / nullif(count(*) FILTER (WHERE resolve_sla_met IS NOT NULL), 0), 1)  AS resolve_sla_pct,
    round(avg(response_minutes))::int                                AS avg_response_minutes,
    round(avg(resolve_minutes))::int                                 AS avg_resolve_minutes
FROM v_ticket_sla
GROUP BY 1;

-- How often did a human keep the automatic triage? Compares the FIRST automatic
-- decision with the LATEST human decision for the same ticket.
CREATE OR REPLACE VIEW v_triage_agreement AS
WITH first_auto AS (
    SELECT DISTINCT ON (ticket_id) ticket_id, source, category, priority
    FROM ticket_triage
    WHERE source IN ('llm', 'rules')
    ORDER BY ticket_id, created_at
),
last_human AS (
    SELECT DISTINCT ON (ticket_id) ticket_id, category, priority
    FROM ticket_triage
    WHERE source = 'human'
    ORDER BY ticket_id, created_at DESC
)
SELECT
    a.source,
    count(*)                                              AS reviewed,
    count(*) FILTER (WHERE a.category = h.category)      AS category_kept,
    count(*) FILTER (WHERE a.priority = h.priority)      AS priority_kept,
    round(100.0 * count(*) FILTER (WHERE a.category = h.category) / count(*), 1) AS category_agreement_pct,
    round(100.0 * count(*) FILTER (WHERE a.priority = h.priority) / count(*), 1) AS priority_agreement_pct
FROM first_auto a
JOIN last_human h USING (ticket_id)
GROUP BY a.source;

COMMIT;
