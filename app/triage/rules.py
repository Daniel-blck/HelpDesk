"""Keyword-based triage. Used when no API key is set, when Claude fails,
and to bulk-triage demo data without spending money.

It is intentionally simple and transparent: every decision can be traced
back to a keyword list below.
"""

import re

from ..domain import Level, priority_for
from .models import KbCandidate, TriageResult

# Order matters: the first category with the most hits wins; Security is
# checked first so that "phishing e-mail" is not filed under Email.
CATEGORY_KEYWORDS: dict[str, list[str]] = {
    "Security": ["phishing", "suspicious*", "malware", "virus", "hacked", "stolen", "lost laptop",
                 "ransomware", "unknown login", "podejrzan*", "wirus*"],
    "Account & Access": ["password*", "locked", "login", "log in", "sign in", "mfa", "2fa",
                         "authenticator", "access to", "permission", "hasł*", "hasla", "zablokowan*",
                         "dostęp*", "uprawnie*"],
    "Email & Calendar": ["outlook", "email", "e-mail", "mailbox", "calendar", "teams meeting",
                         "distribution list", "poczt*", "skrzynk*", "kalendarz*"],
    "Network & VPN": ["vpn", "wifi", "wi-fi", "internet", "network", "network drive",
                      "no connection", "sieć", "sieci", "połączeni*"],
    "Printing": ["printer", "print", "scanner", "toner", "drukark*", "skaner*"],
    "Hardware": ["laptop", "monitor", "screen", "keyboard", "mouse", "docking", "battery",
                 "headset", "charger", "ekran*", "klawiatur*", "bateri*"],
    "CRM & Business Apps": ["crm", "bitrix", "lead", "deal", "pipeline", "invoice", "erp",
                            "report", "automation", "n8n", "integration", "faktur*"],
    "Software & Apps": ["install*", "update*", "licence", "license", "crash*", "error*",
                        "excel", "word", "application", "app", "program", "aplikacj*",
                        "instalac*"],
}

HIGH_IMPACT = ["everyone", "all users", "whole team", "entire", "whole office", "department",
               "all of us", "nobody can", "company-wide", "wszyscy", "cały zespół", "nikt nie"]
LOW_IMPACT_HINTS = ["just me", "only me", "when you have time", "nice to have", "new employee next"]

HIGH_URGENCY = ["urgent", "asap", "immediately", "cannot work", "can't work", "down",
                "blocked", "stopped working", "right now", "deadline today", "client meeting",
                "pilne", "natychmiast", "nie mogę pracować", "nie działa"]
LOW_URGENCY = ["when you have time", "no rush", "next week", "not urgent", "whenever",
               "nice to have", "request", "could you", "nie pilne"]

SECURITY_URGENT = ["clicked", "entered my password", "ransomware", "stolen", "lost laptop", "hacked"]


def _pattern(word: str) -> str:
    # "down" must not match "download"; a trailing "*" marks a stem, so
    # "zablokowan*" matches "zablokowane" and "zablokowany".
    if word.endswith("*"):
        return r"(?<!\w)" + re.escape(word[:-1])
    return r"(?<!\w)" + re.escape(word) + r"(?!\w)"


def _count(text: str, words: list[str]) -> int:
    return sum(1 for w in words if re.search(_pattern(w), text))


def _normalise(subject: str, description: str) -> str:
    return re.sub(r"\s+", " ", f"{subject} {description}".lower())


def classify_category(text: str) -> tuple[str, int]:
    best, best_hits = "Other", 0
    for category, words in CATEGORY_KEYWORDS.items():
        hits = _count(text, words)
        if hits > best_hits:
            best, best_hits = category, hits
    return best, best_hits


def estimate_impact(text: str) -> Level:
    if _count(text, HIGH_IMPACT):
        return "high"
    if _count(text, LOW_IMPACT_HINTS):
        return "low"
    return "medium"


NEGATED_URGENCY = ["not urgent", "nie pilne", "nie jest pilne", "no rush"]


def estimate_urgency(text: str, category: str) -> Level:
    if category == "Security" and _count(text, SECURITY_URGENT):
        return "high"
    # "not urgent" contains "urgent": drop negated phrases before looking for urgency words.
    positive = text
    for phrase in NEGATED_URGENCY:
        positive = positive.replace(phrase, " ")
    if _count(positive, HIGH_URGENCY):
        return "high"
    if _count(text, LOW_URGENCY):
        return "low"
    return "medium"


def triage_with_rules(subject: str, description: str, kb: list[KbCandidate]) -> TriageResult:
    text = _normalise(subject, description)
    category, hits = classify_category(text)
    impact = estimate_impact(text)
    urgency = estimate_urgency(text, category)

    confidence: Level = "medium" if hits >= 2 else "low"
    related = [a for a in kb if a.category == category][:2] or kb[:1]

    reply_lines = [
        "Hello,",
        "",
        (f"thank you for contacting the IT Service Desk. Your request has been registered "
         f"in the \"{category}\" queue and an agent will get back to you shortly."),
    ]
    if related:
        reply_lines += ["", "In the meantime, this article may help:"]
        reply_lines += [f"- {a.title}" for a in related]
    reply_lines += ["", "Kind regards,", "IT Service Desk"]

    return TriageResult(
        source="rules",
        category=category,
        impact=impact,
        urgency=urgency,
        priority=priority_for(impact, urgency),
        confidence=confidence,
        needs_human=confidence == "low" or category == "Security",
        summary=subject.strip()[:200],
        suggested_reply="\n".join(reply_lines),
        kb_article_ids=[a.id for a in related],
        model="rules-v1",
    )
