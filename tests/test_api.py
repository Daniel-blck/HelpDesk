"""End-to-end tests against a real PostgreSQL database.

They run when TEST_DATABASE_URL points at an empty-able database with
db/schema.sql applied (CI does this with a service container). Tickets are
truncated before each test, so never point it at data you want to keep.
"""

import os

import pytest

TEST_DB = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")

if TEST_DB:
    os.environ["DATABASE_URL"] = TEST_DB
    os.environ["ANTHROPIC_API_KEY"] = ""  # always rule-based in tests


@pytest.fixture(scope="module")
def app_client():
    from fastapi.testclient import TestClient

    from app.main import app

    # One app start per module: the connection pool cannot be reopened after closing.
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def client(app_client):
    from app.db import pool
    from scripts.seed import load_kb

    with pool.connection() as conn:
        conn.execute("TRUNCATE tickets RESTART IDENTITY CASCADE")
        load_kb(conn)
    return app_client


def new_ticket(client, subject="VPN down for the whole team",
               description="Nobody can connect, all of us blocked, urgent."):
    r = client.post("/api/tickets", json={
        "requester_name": "Test User", "requester_email": "test@example.com",
        "subject": subject, "description": description,
    })
    assert r.status_code == 201, r.text
    return r.json()


def test_create_ticket_is_triaged_with_sla(client):
    body = new_ticket(client)
    t, triage = body["ticket"], body["triage"]
    assert t["priority"] == "P1"
    assert t["category"] == "Network & VPN"
    assert t["response_due_at"] and t["resolve_due_at"]
    assert t["sla_state"] == "on_track"
    assert triage["source"] == "rules"
    assert triage["kb_article_ids"], "VPN article should be suggested"


def test_validation_rejects_bad_email(client):
    r = client.post("/api/tickets", json={
        "requester_name": "X Y", "requester_email": "not-an-email",
        "subject": "Hello", "description": "Something broke",
    })
    assert r.status_code == 422


def test_reply_review_and_resolve_flow(client):
    tid = new_ticket(client)["ticket"]["id"]

    assert client.post(f"/tickets/{tid}/reply", data={"body": "On it"}, follow_redirects=False).status_code == 303
    client.post(f"/tickets/{tid}/review", data={"category": "Network & VPN", "impact": "high", "urgency": "medium"})
    client.post(f"/tickets/{tid}/status", data={"status": "resolved"})

    t = client.get(f"/api/tickets/{tid}").json()["ticket"]
    assert t["status"] == "resolved"
    assert t["first_response_at"] and t["resolved_at"]
    assert t["priority"] == "P2"            # human correction applied
    assert t["sla_state"] == "met"

    stats = client.get("/api/stats").json()
    agreement = {row["source"]: row for row in stats["agreement"]}
    assert agreement["rules"]["reviewed"] == 1
    assert float(agreement["rules"]["priority_agreement_pct"]) == 0.0


def test_at_risk_endpoint_and_pages(client):
    new_ticket(client)
    assert client.get("/api/sla/at-risk").json()["count"] == 0
    for path in ("/tickets", "/tickets/1", "/dashboard", "/portal", "/about", "/health"):
        assert client.get(path).status_code == 200, path
    assert client.get("/tickets/999").status_code == 404


def test_unknown_status_rejected(client):
    tid = new_ticket(client)["ticket"]["id"]
    assert client.post(f"/tickets/{tid}/status", data={"status": "deleted"}).status_code == 422


def test_stream_pipeline_emits_every_step_in_order(client):
    import json

    r = client.post("/api/tickets/stream", json={
        "requester_name": "Test User", "requester_email": "test@example.com",
        "subject": "Printer error", "description": "The printer on floor 2 shows an error, not urgent.",
    })
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in r.text.splitlines() if line]
    steps = [e["step"] for e in events]
    assert steps == ["received", "kb", "triage_started", "triage", "priority", "sla", "notify", "done"]
    done = events[-1]
    assert done["suggested_reply"]
    ticket = client.get(f"/api/tickets/{done['ticket_id']}").json()["ticket"]
    assert ticket["priority"] == events[4]["priority"]


def test_board_and_home(client):
    new_ticket(client)
    board = client.get("/api/board").json()["tickets"]
    assert len(board) == 1 and board[0]["priority"] == "P1"
    assert client.get("/").status_code == 200
    assert client.get("/board").status_code == 200
