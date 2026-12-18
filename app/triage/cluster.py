"""Cluster check: impact from the queue, not only from the ticket text.

One person writing "nothing works" reads the same as the first of thirty
tickets from one office. Before the priority is fixed, the pipeline looks for
other open tickets with the same symptom (same category, shared words, same
site when known) opened in a short window. If enough of them are found, the
rule below raises impact to high and asks for a human.

It is a rule, not a model decision, for the same reason the priority matrix
is fixed: "why is this P1?" must have a short, checkable answer.
"""

from dataclasses import replace

from ..domain import priority_for
from .models import TriageResult


def apply_cluster(result: TriageResult, related_ids: list[int], threshold: int) -> tuple[TriageResult, bool]:
    """Return the triage with cluster information and whether impact was raised.

    `related_ids` are the other open tickets with the same symptom; the new
    ticket itself counts too, so the cluster size is len(related_ids) + 1.
    """
    related = sorted(set(related_ids))
    if len(related) + 1 < threshold or result.impact == "high":
        return replace(result, cluster_ticket_ids=related), False
    return replace(
        result,
        impact="high",
        priority=priority_for("high", result.urgency),
        needs_human=True,
        cluster_ticket_ids=related,
    ), True
