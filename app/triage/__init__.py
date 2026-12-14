"""Ticket triage: Claude when configured, keyword rules as a fallback.

The rest of the app only calls `triage_ticket()`; it never needs to know
which engine produced the result.
"""

import logging
import time

from ..config import settings
from .models import KbCandidate, TriageResult
from .rules import triage_with_rules

log = logging.getLogger(__name__)

__all__ = ["KbCandidate", "TriageResult", "triage_ticket"]


def triage_ticket(subject: str, description: str, kb: list[KbCandidate]) -> TriageResult:
    if settings.llm_enabled:
        from .llm import LlmTriageError, triage_with_claude

        started = time.perf_counter()
        try:
            return triage_with_claude(subject, description, kb)
        except LlmTriageError as exc:
            log.warning("LLM triage failed, using rules: %s", exc)
            result = triage_with_rules(subject, description, kb)
            result.error = str(exc)[:500]
            result.latency_ms = int((time.perf_counter() - started) * 1000)
            return result
    return triage_with_rules(subject, description, kb)
