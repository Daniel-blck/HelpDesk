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
    assert steps == ["received", "kb", "triage_started", "triage", "cluster", "priority", "sla", "notify", "done"]
    done = events[-1]
    assert done["suggested_reply"]
    assert events[4]["is_cluster"] is False
    ticket = client.get(f"/api/tickets/{done['ticket_id']}").json()["ticket"]
    assert ticket["priority"] == events[5]["priority"]


def test_board_and_home(client):
    new_ticket(client)
    board = client.get("/api/board").json()["tickets"]
    assert len(board) == 1 and board[0]["priority"] == "P1"
    assert client.get("/").status_code == 200
    assert client.get("/board").status_code == 200


def _printer_ticket(client, name, site="Kraków office", subject="Printer shows an error"):
    r = client.post("/api/tickets", json={
        "requester_name": name, "requester_email": f"{name.split()[0].lower()}@example.com",
        "subject": subject, "description": "The printer on floor 2 shows an error and does not print.",
        "site": site,
    })
    assert r.status_code == 201, r.text
    return r.json()


def test_cluster_of_three_raises_impact_for_every_ticket(client):
    first = _printer_ticket(client, "Anna Nowak")
    second = _printer_ticket(client, "Jan Kowalski")
    assert first["triage"]["impact"] == "medium" and second["triage"]["impact"] == "medium"
    assert second["triage"]["cluster_ticket_ids"] == [first["ticket"]["id"]]   # 2 < threshold 3

    third = _printer_ticket(client, "Ola Wiśniewska")
    assert third["triage"]["impact"] == "high"
    assert third["triage"]["needs_human"] is True
    assert third["ticket"]["parent_ticket_id"] == first["ticket"]["id"]
    assert len(third["cluster"]) == 2

    # The earlier tickets were part of the same outage: the rule raises them too.
    for earlier in (first, second):
        body = client.get(f"/api/tickets/{earlier['ticket']['id']}").json()
        assert body["triage"]["impact"] == "high"
        assert body["triage"]["model"] == "cluster-rule"
        assert body["ticket"]["priority"] == third["ticket"]["priority"]
    assert client.get(f"/tickets/{first['ticket']['id']}").status_code == 200


def test_other_site_or_other_symptom_is_not_a_cluster(client):
    _printer_ticket(client, "Anna Nowak", site="Kraków office")
    _printer_ticket(client, "Jan Kowalski", site="Warsaw office")
    vpn = new_ticket(client, subject="VPN keeps disconnecting", description="My VPN drops every few minutes.")
    third = _printer_ticket(client, "Ola Wiśniewska", site="Gdańsk office")
    assert third["triage"]["impact"] == "medium"
    assert third["triage"]["cluster_ticket_ids"] == []
    assert vpn["triage"]["cluster_ticket_ids"] == []


def test_human_decision_is_not_overridden_by_cluster(client):
    first = _printer_ticket(client, "Anna Nowak")
    tid = first["ticket"]["id"]
    client.post(f"/tickets/{tid}/review", data={"category": "Printing", "impact": "low", "urgency": "low"})
    _printer_ticket(client, "Jan Kowalski")
    _printer_ticket(client, "Ola Wiśniewska")
    body = client.get(f"/api/tickets/{tid}").json()
    assert (body["triage"]["source"], body["triage"]["impact"]) == ("human", "low")


# One network outage, reported as five different problems from one office.
OUTAGE = [
    ("Printer does not print", "The printer on floor 2 shows an error and nothing prints."),
    ("Outlook is not receiving email", "No new mail since this morning, Outlook says disconnected."),
    ("Internet is very slow", "Web pages take a minute to load."),
    ("Cannot open the shared drive", "The S: drive is not available on my laptop."),
    ("Teams calls keep dropping", "Every call drops after a few seconds."),
]


def _stream(client, subject, description, site):
    import json

    r = client.post("/api/tickets/stream", json={
        "requester_name": "Test User", "requester_email": "test@example.com",
        "subject": subject, "description": description, "site": site,
    })
    assert r.status_code == 200, r.text
    return {e["step"]: e for e in (json.loads(line) for line in r.text.splitlines() if line)}


def test_site_spike_flags_a_human_without_raising_impact(client):
    for subject, description in OUTAGE[:4]:
        events = _stream(client, subject, description, "Kraków office")
        assert events["cluster"]["site_volume"]["spike"] is False
    events = _stream(client, *OUTAGE[4], "kraków office")   # site matched case-insensitively

    volume = events["cluster"]["site_volume"]
    assert (volume["count"], volume["baseline"], volume["spike"]) == (5, 0, True)
    assert events["cluster"]["is_cluster"] is False          # different symptoms: no cluster
    assert events["priority"]["impact"] == events["triage"]["impact"]   # impact not changed
    tid = events["done"]["ticket_id"]
    body = client.get(f"/api/tickets/{tid}").json()
    assert body["triage"]["needs_human"] is True
    assert body["ticket"]["priority"] == events["priority"]["priority"]


def test_site_spike_compares_with_the_same_hour_in_past_weeks(client):
    from datetime import UTC, datetime, timedelta

    from app import repo
    from app.db import pool

    # A busy site: 4 tickets in this hour on each of the last 4 weeks.
    week_ago = datetime.now(UTC) - timedelta(days=7, minutes=10)
    with pool.connection() as conn:
        for week in range(4):
            for i in range(4):
                repo.insert_ticket(conn, requester_name="Past User", requester_email="past@example.com",
                                   subject=f"Old ticket {week}-{i}", description="Something from before.",
                                   site="Kraków office",
                                   created_at=week_ago - timedelta(days=7 * week, minutes=i))
    for subject, description in OUTAGE:
        events = _stream(client, subject, description, "Kraków office")
    volume = events["cluster"]["site_volume"]
    assert (volume["count"], volume["baseline"], volume["spike"]) == (5, 4, False)   # 5 < 3 x 4


def test_ticket_without_site_has_no_site_check(client):
    events = _stream(client, *OUTAGE[0], None)
    assert events["cluster"]["site_volume"] is None
