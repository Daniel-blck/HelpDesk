"""Compare rule-based and Claude triage on the labelled demo tickets.

    python -m scripts.eval_triage            # rules only (free)
    python -m scripts.eval_triage --llm      # rules + Claude (~36 API calls)

Needs the database (for the knowledge-base search). Writes a Markdown table
to stdout and the details to eval_results.csv.
"""

import argparse
import csv
import json
from datetime import date
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from app import repo
from app.config import settings
from app.domain import priority_for
from app.triage.rules import triage_with_rules
from scripts.demo_tickets import TEMPLATES


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--llm", action="store_true", help="also evaluate Claude (costs money)")
    args = parser.parse_args()

    engines = {"rules": triage_with_rules}
    if args.llm:
        if not settings.anthropic_api_key:
            raise SystemExit("ANTHROPIC_API_KEY is not set.")
        from app.triage.llm import triage_with_claude
        engines["claude"] = triage_with_claude

    rows = []
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        for subject, description, cat, impact, urgency in TEMPLATES:
            kb = repo.search_kb(conn, f"{subject} {description}")
            expected_priority = priority_for(impact, urgency)
            for name, engine in engines.items():
                r = engine(subject, description, kb)
                rows.append({
                    "engine": name, "subject": subject,
                    "expected_category": cat, "category": r.category,
                    "expected_priority": expected_priority, "priority": r.priority,
                    "input_tokens": r.input_tokens or 0, "output_tokens": r.output_tokens or 0,
                    "latency_ms": r.latency_ms or 0,
                })

    with open("eval_results.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    # Summary shown on the overview page (app/eval_summary.json is committed with the code).
    summary = {"date": date.today().isoformat(), "tickets": len(TEMPLATES), "engines": {}}
    for name in engines:
        rs = [r for r in rows if r["engine"] == name]
        n = len(rs)
        summary["engines"][name] = {
            "model": settings.claude_model if name == "claude" else "rules-v1",
            "category_pct": round(100 * sum(r["category"] == r["expected_category"] for r in rs) / n),
            "priority_pct": round(100 * sum(r["priority"] == r["expected_priority"] for r in rs) / n),
            "avg_latency_ms": round(sum(r["latency_ms"] for r in rs) / n),
        }
    if args.llm:  # only a full comparison replaces the published numbers
        out = Path(__file__).resolve().parent.parent / "app" / "eval_summary.json"
        out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    print(f"Labelled tickets: {len(TEMPLATES)}\n")
    print("| Engine | Category correct | Priority exact | Priority within 1 level | Avg latency |")
    print("|---|---|---|---|---|")
    for name in engines:
        rs = [r for r in rows if r["engine"] == name]
        n = len(rs)
        cat_ok = sum(r["category"] == r["expected_category"] for r in rs)
        pri_ok = sum(r["priority"] == r["expected_priority"] for r in rs)
        pri_near = sum(abs(int(r["priority"][1]) - int(r["expected_priority"][1])) <= 1 for r in rs)
        latency = sum(r["latency_ms"] for r in rs) / n
        print(f"| {name} | {cat_ok}/{n} ({100 * cat_ok / n:.0f}%) | {pri_ok}/{n} ({100 * pri_ok / n:.0f}%) "
              f"| {pri_near}/{n} ({100 * pri_near / n:.0f}%) | {latency:.0f} ms |")
    if args.llm:
        cl = [r for r in rows if r["engine"] == "claude"]
        print(f"\nClaude tokens: {sum(r['input_tokens'] for r in cl)} in, {sum(r['output_tokens'] for r in cl)} out")


if __name__ == "__main__":
    main()
