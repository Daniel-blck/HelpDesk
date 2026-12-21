"""Site spike check: many tickets from one site, whatever they are about.

The cluster check only links tickets with the same symptom. One network
outage can arrive as a printing ticket, an email ticket and "the internet is
slow": three categories, no shared words. What they do share is the site, so
the pipeline also counts every ticket from the site in the last window and
compares it with the usual count for the same hour and weekday.

This signal is weaker than a cluster: it says "something is going on at this
site", not what. So it never changes impact or priority; it only asks a human
to look, with the numbers that triggered it.
"""

from dataclasses import replace

from .models import TriageResult


def is_site_spike(count: int, baseline: float, min_count: int, factor: float) -> bool:
    """A spike is at least `min_count` tickets and `factor` times the usual count.

    `min_count` keeps a quiet site from alerting on two tickets instead of
    zero; `factor` keeps a busy site from alerting on an ordinary Monday morning.
    """
    return count >= min_count and count >= factor * baseline


def apply_site_spike(result: TriageResult, spike: bool) -> TriageResult:
    """Ask for a human; impact and priority stay as they are."""
    return replace(result, needs_human=True) if spike else result
