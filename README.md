# HelpDesk Copilot

A small IT service desk with AI-assisted triage, SLA tracking and n8n alerts.
Personal portfolio project: built to practise the day-to-day work of a first-line
support / application support team, with synthetic demo data.

![Live triage pipeline](docs/screenshots/pipeline.gif)

*A real phishing report processed end to end in about 6 seconds: knowledge-base search, Claude analysis,
priority matrix, SLA clock and a Telegram alert. Each step is streamed from the server as it happens.*

## What it does

1. **An employee reports a problem** in the portal (or through the REST API, e.g. forwarded by n8n from e-mail or Telegram).
   Tickets can be written in English, Polish or Ukrainian.
2. **Knowledge-base search.** PostgreSQL full-text search finds the most relevant help articles.
3. **Triage.** Claude returns a structured result: category, impact, urgency, a one-line summary and a
   draft reply in the requester's language. Without an API key, a transparent keyword engine does the same job.
4. **Cluster check.** Impact is hard to read from one ticket: "nothing works" from one person looks the same
   as the first of thirty tickets from one office. Before the priority is set, the app looks for open tickets
   with the same symptom (same category, shared words, same site) opened in the last 60 minutes. From 3 such
   tickets a rule raises impact to *high* for all of them, links them under the oldest one as the parent
   incident and flags them for a human.
   A second, weaker check counts *all* tickets from the same site in that hour, whatever they are about: one
   network outage can arrive as a printing ticket, an email ticket and "the internet is slow". If the count is
   far above the usual one for that hour and weekday, the ticket is flagged for a human with the numbers.
   This check never changes impact: it says something is going on at the site, not what.
5. **Priority and SLA.** Priority is *not* picked by the AI. It is calculated from impact × urgency with an
   ITIL-style matrix, and the response / resolution deadlines come from an `sla_policies` table.
6. **Human in the loop.** An agent confirms or corrects the triage and edits the reply before sending it.
   Every decision is stored, so the dashboard can show how often the automatic triage was right.
7. **Monitoring.** An n8n workflow checks `/api/sla/at-risk` every 10 minutes and posts a Telegram alert
   before an SLA is breached; another one alerts instantly on new P1/P2 tickets.

| Overview | SLA wallboard (live timers) |
|---|---|
| ![Overview](docs/screenshots/overview.png) | ![SLA wallboard](docs/screenshots/board.png) |
| **Agent view** | **Dashboard** |
| ![Ticket](docs/screenshots/ticket.png) | ![Dashboard](docs/screenshots/dashboard.png) |

## Architecture

```mermaid
flowchart LR
    U[Employee<br/>portal / API] --> A[FastAPI app]
    A -->|full-text search| DB[(PostgreSQL<br/>tickets, triage, events,<br/>SLA views)]
    A -->|structured output| C[Claude API]
    A -.->|no key or error| R[Rule engine]
    A -->|webhook P1/P2| N[n8n]
    N -->|every 10 min: /api/sla/at-risk| A
    N --> T[Telegram]
    G[Agent] -->|review, reply, resolve| A
```

## Tech stack

- **Python 3.13, FastAPI, Jinja2.** Server-rendered pages and a JSON API with OpenAPI docs at `/docs`.
- **PostgreSQL 17, raw SQL via psycopg 3.** No ORM: views for SLA reporting, a generated `tsvector` column
  with a GIN index for search, a partial index for open tickets, `FILTER` aggregates and `DISTINCT ON`.
- **Anthropic Python SDK.** Structured outputs validated by a Pydantic model, prompt caching, and a server-side
  fallback model when a request is declined.
- **n8n** for scheduling and notifications. **Docker Compose** for the whole stack.
- **pytest + GitHub Actions.** Unit tests with Claude mocked, plus API tests against a real PostgreSQL service container.

## Design decisions

- **AI suggests, rules decide, humans approve.** The model only estimates impact and urgency; the priority
  matrix and SLA policy are deterministic and easy to audit. Replies are never sent automatically.
- **Clusters are a rule too.** The cluster check is SQL plus a fixed threshold, not a model call, so
  "why did this become P1?" has a checkable answer ("3 open printer tickets from Kraków in 60 minutes").
  The window is short on purpose: it is meant to catch an outage that is happening *now*. Over a whole day,
  three printer tickets in a large office are normal background noise. Recurring problems over weeks belong
  to problem management, not to the priority of today's ticket. Threshold and window are configurable
  (`CLUSTER_THRESHOLD`, `CLUSTER_WINDOW_MINUTES`); a human decision is never overridden.
- **A site spike asks, it does not decide.** Different symptoms from one site are weaker evidence than one
  symptom repeated: it can be one outage, or a Monday morning, a password-expiry day or a group of new
  starters. So the site check only flags a human. Its baseline is the same hour and weekday over the last
  4 weeks, because a plain daily average would flag every busy morning. A spike needs at least 5 tickets
  and 3× the usual count (`SITE_SPIKE_MIN`, `SITE_SPIKE_FACTOR`, `SITE_BASELINE_WEEKS`). It only works when
  tickets name a site; in a real deployment monitoring usually sees a network outage before the queue does.
- **Untrusted input.** Ticket text goes to the model wrapped in tags, and the system prompt treats it as data.
  Even a successful prompt injection can only change suggested fields that a human reviews. Article IDs
  returned by the model are filtered against the ones it was given.
- **Failure is boring.** The ticket is saved before triage starts. If the API is down, rate-limited or the
  answer is cut off, the rule engine takes over and the error is shown on the ticket.
- **Measurable.** `ticket_triage` keeps every automatic and human decision, and the view `v_triage_agreement`
  turns them into an agreement rate per engine.

## Triage quality

`python -m scripts.eval_triage --llm` runs both engines on 36 labelled tickets (`scripts/demo_tickets.py`,
English, Polish and Ukrainian):

| Engine | Category correct | Priority exact | Priority within one level | Avg latency | Cost |
|---|---|---|---|---|---|
| Rules | 32/36 (89%) | 16/36 (44%) | 34/36 (94%) | <1 ms | free |
| Claude (`claude-opus-5-5`, effort low) | 35/36 (97%) | 23/36 (64%) | 33/36 (92%) | ~3.9 s | ~$0.016 / ticket |

What the numbers say:
- Claude understands context that keywords miss: a *swollen battery* is a safety issue even though nobody
  wrote "urgent", and it got the category right for 35 of 36 tickets.
- Its main error is systematic: it **over-rates impact for single-user problems** (e.g. "forgot my password"
  became P2 instead of P4). Over-prioritising is the safer direction of error, but it would flood a real queue.
  Next step: calibrate the impact definitions in the prompt and re-measure on a separate held-out set,
  so the prompt is not tuned to the same 36 tickets it is scored on.
- The labels are my own judgement, so treat this as a sanity check, not a benchmark.

## Quick start

Requirements: Docker Desktop.

```bash
cp .env.example .env              # optional: add ANTHROPIC_API_KEY
docker compose up -d --build      # app :8000, n8n :5678, postgres :5433
docker compose exec app python -m scripts.seed   # knowledge base + 250 demo tickets
```

Open http://localhost:8000. Without an API key everything works with rule-based triage.

**n8n alerts (optional).** Create a Telegram bot with @BotFather, put your chat ID in `.env` as
`TELEGRAM_CHAT_ID`, then:

```bash
docker compose up -d                                   # reload .env
docker compose exec n8n n8n import:workflow --separate --input=/workflows
```

In n8n (http://localhost:5678), create a Telegram credential named **HelpDesk Telegram bot** with the bot token
(the workflows reference it by that name), then activate both workflows.
Set `N8N_WEBHOOK_URL=http://n8n:5678/webhook/helpdesk-high-priority` in `.env` to get instant P1/P2 alerts.

**Local development without Docker for the app:**

```bash
python -m venv .venv && .venv/Scripts/activate      # Windows; use bin/activate elsewhere
pip install -r requirements-dev.txt
docker compose up -d db
python -m scripts.seed
uvicorn app.main:app --reload
TEST_DATABASE_URL=postgresql://helpdesk:helpdesk@localhost:5433/helpdesk_test pytest
```

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/tickets` | Create a ticket (optional `site`); it is triaged synchronously |
| `POST` | `/api/tickets/stream` | Same pipeline, streamed as NDJSON (one event per step); powers the live view |
| `GET` | `/api/board` | Open tickets with SLA windows (wallboard) |
| `GET` | `/api/tickets?status=&priority=&sla=` | List tickets with their SLA state |
| `GET` | `/api/tickets/{id}` | Ticket and its latest triage |
| `GET` | `/api/sla/at-risk` | Open tickets that are at risk or breached (used by n8n) |
| `GET` | `/api/stats` | Dashboard numbers |

## Project structure

```
app/
  main.py          routes (pages + JSON API)
  service.py       create ticket → search KB → triage → save → notify
  repo.py          all SQL
  domain.py        categories, priority matrix
  triage/llm.py    Claude triage (structured output)
  triage/rules.py  keyword fallback
  triage/cluster.py  cluster rule (same symptom in the open queue raises impact)
  triage/site_volume.py  site spike rule (unusual ticket count from one site asks for a human)
db/schema.sql      tables, indexes, reporting views
kb/                knowledge-base articles (Markdown)
n8n/               importable n8n workflows
scripts/           demo data and triage evaluation
tests/
```

## Limitations

- No authentication: every visitor acts as `demo.agent`. A real deployment needs SSO and roles.
- SLA clocks run in calendar time, not business hours, and do not pause while a ticket is *pending*.
- Triage runs inside the request (a few seconds with Claude). At higher volume it would move to a queue.
- The knowledge base and all tickets are invented.

## Roadmap

- [x] Cluster check: same symptom in the open queue raises impact
- [x] Site spike check: unusual ticket count from one site, any category, flags a human
- [ ] Compare the cluster count with the normal rate per category and site, instead of a fixed threshold
- [ ] Calibrate impact estimation (held-out evaluation set)
- [ ] E-mail to ticket through n8n (IMAP trigger → `POST /api/tickets`)
- [ ] Business-hours SLA calendar and pause on *pending*
- [ ] Public read-only demo deployment
- [ ] Power BI report on top of the SQL views
