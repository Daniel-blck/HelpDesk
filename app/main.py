"""FastAPI entry point: HTML pages for requesters and agents, JSON API for n8n."""

import json
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, EmailStr, Field, field_validator

from . import repo, service
from .config import settings
from .db import pool
from .domain import CATEGORIES, PRIORITY_MATRIX, STATUSES, Level, priority_for
from .triage import TriageResult, triage_ticket

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

BASE = Path(__file__).parent
AGENT = "demo.agent"  # no authentication in this demo, see README "Limitations"


@asynccontextmanager
async def lifespan(_: FastAPI):
    pool.open(wait=True, timeout=30)
    yield
    pool.close()


app = FastAPI(title="HelpDesk Copilot", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")
def _json_default(value):
    # Charts receive rows straight from PostgreSQL: dates and NUMERIC values need converting.
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


templates.env.policies["json.dumps_function"] = lambda obj, **kw: json.dumps(obj, default=_json_default, **kw)
templates.env.globals.update(
    categories=list(CATEGORIES),
    statuses=STATUSES,
    levels=("high", "medium", "low"),
    matrix=PRIORITY_MATRIX,
    llm_enabled=settings.llm_enabled,
    model_name=settings.claude_model,
)


# ------------------------------------------------------------------ pages

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def home(request: Request):
    with pool.connection() as conn:
        stats = repo.dashboard_stats(conn)
        totals = conn.execute(
            """
            SELECT count(*) AS tickets,
                   count(DISTINCT category) AS categories,
                   (SELECT count(*) FROM kb_articles) AS articles
            FROM tickets WHERE created_at > now() - interval '30 days'
            """
        ).fetchone()
    eval_file = BASE / "eval_summary.json"
    evaluation = json.loads(eval_file.read_text(encoding="utf-8")) if eval_file.exists() else None
    return templates.TemplateResponse(request, "home.html", {"s": stats, "totals": totals, "ev": evaluation})


@app.get("/board", response_class=HTMLResponse, include_in_schema=False)
def board(request: Request):
    return templates.TemplateResponse(request, "board.html", {})


@app.get("/portal", response_class=HTMLResponse, include_in_schema=False)
def portal(request: Request):
    return templates.TemplateResponse(request, "portal.html", {"created": None})


@app.post("/portal", response_class=HTMLResponse, include_in_schema=False)
def portal_submit(
    request: Request,
    requester_name: Annotated[str, Form(min_length=2, max_length=100)],
    requester_email: Annotated[EmailStr, Form()],
    subject: Annotated[str, Form(min_length=3, max_length=200)],
    description: Annotated[str, Form(min_length=5, max_length=5000)],
    site: Annotated[str, Form(max_length=100)] = "",
):
    ticket_id = service.create_and_triage_ticket(
        requester_name=requester_name, requester_email=str(requester_email),
        subject=subject, description=description, channel="web", site=site.strip() or None,
    )
    return templates.TemplateResponse(request, "portal.html", {"created": ticket_id})


@app.get("/tickets", response_class=HTMLResponse, include_in_schema=False)
def tickets_page(request: Request, status: str | None = None, priority: str | None = None,
                 sla: str | None = None, q: str | None = None):
    with pool.connection() as conn:
        rows = repo.list_tickets(conn, status=status or None, priority=priority or None,
                                 sla_state=sla or None, q=q or None)
    return templates.TemplateResponse(request, "tickets.html", {
        "tickets": rows,
        "filters": {"status": status or "", "priority": priority or "", "sla": sla or "", "q": q or ""},
    })


@app.get("/tickets/{ticket_id}", response_class=HTMLResponse, include_in_schema=False)
def ticket_page(request: Request, ticket_id: int):
    with pool.connection() as conn:
        ticket = repo.get_ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(404, "Ticket not found")
        triage = repo.latest_triage(conn, ticket_id)
        auto = repo.first_auto_triage(conn, ticket_id)
        articles = repo.get_kb_articles(conn, (auto or {}).get("kb_article_ids") or [])
        events = repo.ticket_events(conn, ticket_id)
        cluster = repo.cluster_members(conn, ticket_id)
    return templates.TemplateResponse(request, "ticket.html", {
        "t": ticket, "triage": triage, "auto": auto, "articles": articles, "events": events,
        "cluster": cluster,
    })


@app.post("/tickets/{ticket_id}/reply", include_in_schema=False)
def ticket_reply(ticket_id: int, body: Annotated[str, Form(min_length=1, max_length=5000)]):
    with pool.connection() as conn:
        _require_ticket(conn, ticket_id)
        repo.record_reply(conn, ticket_id, AGENT, body)
    return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)


@app.post("/tickets/{ticket_id}/status", include_in_schema=False)
def ticket_status(ticket_id: int, status: Annotated[str, Form()]):
    if status not in STATUSES:
        raise HTTPException(422, "Unknown status")
    with pool.connection() as conn:
        _require_ticket(conn, ticket_id)
        repo.set_status(conn, ticket_id, status, AGENT)
    return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)


@app.post("/tickets/{ticket_id}/review", include_in_schema=False)
def ticket_review(ticket_id: int, category: Annotated[str, Form()],
                  impact: Annotated[Level, Form()], urgency: Annotated[Level, Form()]):
    """The agent confirms or corrects the automatic triage. Stored as a 'human' decision."""
    if category not in CATEGORIES:
        raise HTTPException(422, "Unknown category")
    with pool.connection() as conn:
        _require_ticket(conn, ticket_id)
        previous = repo.latest_triage(conn, ticket_id) or {}
        decision = TriageResult(
            source="human", category=category, impact=impact, urgency=urgency,
            priority=priority_for(impact, urgency), confidence="high", needs_human=False,
            summary=previous.get("summary") or "", suggested_reply="",
            kb_article_ids=previous.get("kb_article_ids") or [], model=AGENT,
        )
        repo.save_triage(conn, ticket_id, decision)
        repo.add_event(conn, ticket_id, "reclassified", AGENT,
                       {"category": category, "priority": decision.priority})
    return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)


@app.post("/tickets/{ticket_id}/retriage", include_in_schema=False)
def ticket_retriage(ticket_id: int):
    with pool.connection() as conn:
        t = _require_ticket(conn, ticket_id)
        kb = repo.search_kb(conn, f"{t['subject']} {t['description']}")
    result = triage_ticket(t["subject"], t["description"], kb)
    with pool.connection() as conn:
        result, cluster = service.check_cluster(conn, ticket_id, result)
        result, _ = service.check_site_volume(conn, ticket_id, result)
        repo.save_triage(conn, ticket_id, result)
        if cluster["is_cluster"]:
            repo.link_cluster(conn, [ticket_id, *result.cluster_ticket_ids])
    return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)


@app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard(request: Request):
    with pool.connection() as conn:
        stats = repo.dashboard_stats(conn)
    return templates.TemplateResponse(request, "dashboard.html", {"s": stats})


@app.get("/about", response_class=HTMLResponse, include_in_schema=False)
def about(request: Request):
    return templates.TemplateResponse(request, "about.html", {"matrix": PRIORITY_MATRIX})


# ------------------------------------------------------------------ JSON API

class TicketIn(BaseModel):
    requester_name: str = Field(min_length=2, max_length=100)
    requester_email: EmailStr
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=5, max_length=5000)
    channel: str = Field(default="web", pattern="^(web|email|telegram|phone)$")
    site: str | None = Field(default=None, min_length=2, max_length=100)

    @field_validator("site", mode="before")
    @classmethod
    def blank_site_is_none(cls, v):
        # The portal form always sends the field, often empty.
        return (v.strip() or None) if isinstance(v, str) else v


@app.post("/api/tickets", status_code=201, tags=["tickets"])
def api_create_ticket(body: TicketIn):
    ticket_id = service.create_and_triage_ticket(
        requester_name=body.requester_name, requester_email=str(body.requester_email),
        subject=body.subject, description=body.description, channel=body.channel, site=body.site,
    )
    return api_get_ticket(ticket_id)


@app.post("/api/tickets/stream", tags=["tickets"])
def api_create_ticket_stream(body: TicketIn):
    """Same pipeline as POST /api/tickets, streamed as NDJSON: one JSON event per step."""
    events = service.ticket_pipeline(
        requester_name=body.requester_name, requester_email=str(body.requester_email),
        subject=body.subject, description=body.description, channel=body.channel, site=body.site,
    )
    lines = (json.dumps(e, default=_json_default, ensure_ascii=False) + "\n" for e in events)
    return StreamingResponse(lines, media_type="application/x-ndjson")


@app.get("/api/board", tags=["sla"])
def api_board():
    """Open tickets with SLA windows, polled by the wallboard."""
    with pool.connection() as conn:
        return {"tickets": repo.open_tickets_board(conn)}


@app.get("/api/tickets", tags=["tickets"])
def api_list_tickets(status: str | None = None, priority: str | None = None,
                     sla: str | None = None, limit: int = 100):
    with pool.connection() as conn:
        return repo.list_tickets(conn, status=status, priority=priority,
                                 sla_state=sla, limit=min(limit, 500))


@app.get("/api/tickets/{ticket_id}", tags=["tickets"])
def api_get_ticket(ticket_id: int):
    with pool.connection() as conn:
        ticket = _require_ticket(conn, ticket_id)
        triage = repo.latest_triage(conn, ticket_id)
        cluster = repo.cluster_members(conn, ticket_id)
    return {"ticket": ticket, "triage": triage, "cluster": cluster}


@app.get("/api/sla/at-risk", tags=["sla"])
def api_at_risk():
    """Polled by the n8n SLA monitor workflow."""
    with pool.connection() as conn:
        rows = repo.at_risk_tickets(conn)
    return {"count": len(rows), "tickets": rows}


@app.get("/api/stats", tags=["reporting"])
def api_stats():
    with pool.connection() as conn:
        return repo.dashboard_stats(conn)


@app.get("/health", tags=["ops"])
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok", "llm_enabled": settings.llm_enabled}


def _require_ticket(conn, ticket_id: int):
    ticket = repo.get_ticket(conn, ticket_id)
    if not ticket:
        raise HTTPException(404, "Ticket not found")
    return ticket
