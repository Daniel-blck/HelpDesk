"""Load the knowledge base and generate a month of synthetic ticket history.

    python -m scripts.seed                # KB + 240 demo tickets, rule-based triage (free)
    python -m scripts.seed --llm 10       # additionally triage the 10 newest tickets with Claude
    python -m scripts.seed --kb-only      # only (re)load knowledge-base articles

Re-running replaces all tickets (knowledge-base articles are upserted).
"""

import argparse
import random
import sys
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from app import repo
from app.config import settings
from app.domain import priority_for
from app.triage.rules import triage_with_rules
from scripts.demo_tickets import FIRST_NAMES, LAST_NAMES, TEMPLATES

ROOT = Path(__file__).resolve().parent.parent
AGENTS = ["k.nowak", "m.zielinska", "o.melnyk", "p.mazur"]

# Typical handling times in minutes (first response, resolution) per priority.
# Sampled with noise, so roughly 10-15 % of tickets breach their SLA.
HANDLING = {"P1": (6, 100), "P2": (25, 220), "P3": (100, 650), "P4": (200, 1700)}


def load_kb(conn) -> int:
    count = 0
    for path in sorted((ROOT / "kb").glob("*.md")):
        lines = path.read_text(encoding="utf-8").splitlines()
        title = lines[0].removeprefix("# ").strip()
        category = lines[1].removeprefix("category:").strip()
        body = "\n".join(lines[2:]).strip()
        repo.upsert_kb_article(conn, path.stem, title, category, body)
        count += 1
    return count


def ascii_slug(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def business_time(rng: random.Random, now: datetime, days_back: int) -> datetime:
    """A random moment in the past, weighted towards working hours on weekdays."""
    while True:
        day = now - timedelta(days=rng.uniform(0, days_back))
        if day.weekday() >= 5 and rng.random() < 0.85:
            continue
        hour = rng.choices(range(24), weights=[1] * 7 + [6, 10, 10, 9, 8, 7, 9, 9, 8, 6, 3] + [1] * 6)[0]
        moment = day.replace(hour=hour, minute=rng.randrange(60), second=rng.randrange(60), microsecond=0)
        if moment < now:
            return moment


def seed_tickets(conn, count: int, rng: random.Random, live: int = 10) -> list[int]:
    """`count` historical tickets over 30 days plus `live` tickets from the last hours
    that are still being worked on, so the queue never looks empty."""
    now = datetime.now(UTC)
    created_ids = []
    rows = []
    for i in range(count + live):
        subject, description, cat, impact, urgency = rng.choice(TEMPLATES)
        first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
        is_live = i >= count
        rows.append({
            "name": f"{first} {last}",
            "email": f"{ascii_slug(first)}.{ascii_slug(last)}@example.com",
            "subject": subject, "description": description,
            "truth": (cat, impact, urgency),
            "channel": rng.choices(["web", "email", "telegram", "phone"], weights=[5, 3, 1, 1])[0],
            "created": now - timedelta(minutes=rng.uniform(5, 420)) if is_live else business_time(rng, now, 30),
            "live": is_live,
        })
    rows.sort(key=lambda r: r["created"])

    for r in rows:
        created = r["created"]
        tid = repo.insert_ticket(conn, requester_name=r["name"], requester_email=r["email"],
                                 subject=r["subject"], description=r["description"],
                                 channel=r["channel"], created_at=created)
        created_ids.append(tid)
        kb = repo.search_kb(conn, f"{r['subject']} {r['description']}")
        auto = triage_with_rules(r["subject"], r["description"], kb)
        auto.latency_ms = rng.randint(2, 9)
        repo.save_triage(conn, tid, auto, at=created + timedelta(seconds=2))

        # An agent reviews about 70 % of tickets and records the correct triage.
        cat, impact, urgency = r["truth"]
        priority = priority_for(impact, urgency)
        agent = rng.choice(AGENTS)
        review_at = created + timedelta(minutes=rng.uniform(2, 25))
        if review_at < now and rng.random() < (0.4 if r["live"] else 0.7):
            human = triage_with_rules(r["subject"], r["description"], kb)
            human.source, human.model, human.latency_ms = "human", agent, None
            human.category, human.impact, human.urgency, human.priority = cat, impact, urgency, priority
            human.confidence, human.needs_human, human.suggested_reply = "high", False, ""
            repo.save_triage(conn, tid, human, at=review_at)
            if (cat, priority) != (auto.category, auto.priority):
                repo.add_event(conn, tid, "reclassified", agent,
                               {"category": cat, "priority": priority}, at=review_at)
        else:
            priority = auto.priority

        resp_mean, res_mean = HANDLING[priority]
        response_at = created + timedelta(minutes=rng.lognormvariate(0, 0.55) * resp_mean)
        resolved_at = response_at + timedelta(minutes=rng.lognormvariate(0, 0.6) * res_mean)

        if r["live"]:
            # Still in progress: maybe answered, never resolved.
            if response_at < now and rng.random() < 0.5:
                repo.record_reply(conn, tid, agent, "Hello, we are looking into it. — IT Service Desk", at=response_at)
            continue
        if response_at < now:
            repo.record_reply(conn, tid, agent, "Hello, we are looking into it. — IT Service Desk", at=response_at)
            # History is fully worked off; only the "live" batch above is still open.
            if resolved_at < now:
                repo.set_status(conn, tid, "resolved", agent, at=resolved_at)
                close_at = resolved_at + timedelta(days=2)
                if close_at < now:
                    repo.set_status(conn, tid, "closed", "system", at=close_at)
            elif rng.random() < 0.3:
                repo.set_status(conn, tid, "pending", agent, at=response_at + timedelta(minutes=5))
    return created_ids


def triage_newest_with_claude(conn, ids: list[int], n: int) -> None:
    from app.triage.llm import LlmTriageError, triage_with_claude

    if not settings.anthropic_api_key:
        sys.exit("ANTHROPIC_API_KEY is not set: cannot use --llm.")
    # Only tickets no agent has reviewed yet, so the simulated human decisions stay intact.
    pending = conn.execute(
        """
        SELECT id FROM tickets t
        WHERE id = ANY(%s)
          AND NOT EXISTS (SELECT 1 FROM ticket_triage x WHERE x.ticket_id = t.id AND x.source = 'human')
        ORDER BY created_at DESC LIMIT %s
        """,
        (ids, n),
    ).fetchall()
    for row in pending:
        tid = row["id"]
        t = repo.get_ticket(conn, tid)
        kb = repo.search_kb(conn, f"{t['subject']} {t['description']}")
        try:
            result = triage_with_claude(t["subject"], t["description"], kb)
        except LlmTriageError as exc:
            print(f"  #{tid}: failed ({exc})")
            continue
        # Replace the rule-based decision with Claude's, timed right after creation.
        conn.execute("DELETE FROM ticket_triage WHERE ticket_id = %s AND source = 'rules'", (tid,))
        repo.save_triage(conn, tid, result, at=t["created_at"] + timedelta(seconds=3))
        print(f"  #{tid}: {result.category} / {result.priority} "
              f"({result.input_tokens} in, {result.output_tokens} out, {result.latency_ms} ms)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tickets", type=int, default=240)
    parser.add_argument("--llm", type=int, default=0, help="triage the N newest tickets with Claude (costs money)")
    parser.add_argument("--kb-only", action="store_true")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        print(f"Knowledge base: {load_kb(conn)} articles")
        if args.kb_only:
            return
        conn.execute("TRUNCATE tickets RESTART IDENTITY CASCADE")
        ids = seed_tickets(conn, args.tickets, random.Random(args.seed))
        print(f"Tickets: {len(ids)}")
        if args.llm:
            print(f"Claude triage for the {args.llm} newest tickets:")
            triage_newest_with_claude(conn, ids, args.llm)


if __name__ == "__main__":
    main()
