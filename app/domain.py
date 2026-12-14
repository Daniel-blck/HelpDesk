"""Domain vocabulary shared by the rules engine, the LLM triage and the UI."""

from typing import Literal

Level = Literal["high", "medium", "low"]
Priority = Literal["P1", "P2", "P3", "P4"]

CATEGORIES: dict[str, str] = {
    "Account & Access": "Login problems, password resets, locked accounts, MFA, permissions to folders or apps.",
    "Email & Calendar": "Outlook / Microsoft 365 mail, shared mailboxes, calendar, distribution lists.",
    "Hardware": "Laptops, monitors, docking stations, keyboards, phones, broken or new equipment.",
    "Network & VPN": "Wi-Fi, VPN, slow or no internet, network drives that cannot be reached.",
    "Printing": "Printers, scanners, print queues, toner.",
    "Software & Apps": "Installing or updating software, licences, application errors and crashes.",
    "CRM & Business Apps": "CRM records, automations, reports, integrations of business systems.",
    "Security": "Phishing, suspicious e-mails or logins, malware, lost devices, data exposure.",
    "Other": "Anything that does not fit the categories above.",
}

CategoryName = Literal[
    "Account & Access",
    "Email & Calendar",
    "Hardware",
    "Network & VPN",
    "Printing",
    "Software & Apps",
    "CRM & Business Apps",
    "Security",
    "Other",
]

# ITIL-style priority matrix: priority = f(impact, urgency).
# Impact  = how many people / how much of the business is affected.
# Urgency = how quickly the business needs it fixed.
PRIORITY_MATRIX: dict[tuple[str, str], Priority] = {
    ("high", "high"): "P1",
    ("high", "medium"): "P2",
    ("high", "low"): "P3",
    ("medium", "high"): "P2",
    ("medium", "medium"): "P3",
    ("medium", "low"): "P4",
    ("low", "high"): "P3",
    ("low", "medium"): "P4",
    ("low", "low"): "P4",
}


def priority_for(impact: str, urgency: str) -> Priority:
    """Return the priority for an impact/urgency pair (deterministic, no AI)."""
    try:
        return PRIORITY_MATRIX[(impact, urgency)]
    except KeyError:
        raise ValueError(f"unknown impact/urgency: {impact!r}/{urgency!r}") from None


STATUSES = ("new", "open", "pending", "resolved", "closed")
