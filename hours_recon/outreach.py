"""Deterministic weekly outreach drafts for internal partners and clients.

Drafting is local and read-only. Messages are built only from reconciled report
facts and explicitly configured client follow-ups; no model output enters this
path. Queueing and delivery are separate operations so a rendered draft can
never imply that Slack or Gmail was contacted.
"""

from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
import re
from typing import Any, DefaultDict, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .dates import parse_date

ACTIVE_WORKSTREAM_STATUSES = {"open", "acknowledged", "in_progress", "needs_review"}
OUTREACH_VERDICTS = {"behind", "unreachable", "no_signal"}
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
MAX_SLACK_ACCOUNTS = 12
MAX_AGENDA_ITEMS = 3


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _hours(value: Any) -> str:
    return f"{round(_num(value), 2):g}h"


def _long_date(value: Any) -> str:
    parsed = parse_date(str(value or "")) if value else None
    if not parsed:
        return "an unrecorded date"
    return f"{parsed.strftime('%b')} {parsed.day}, {parsed.year}"


def _first_name(value: Any) -> str:
    return str(value or "").strip().split(" ")[0] or "there"


def _stable_id(*parts: Any) -> str:
    material = "\x1f".join(str(part or "") for part in parts)
    return sha256(material.encode("utf-8")).hexdigest()[:20]


def _active_workstreams(account: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    remediation = account.get("remediation") or {}
    return [
        item for item in remediation.get("workstreams") or []
        if str(item.get("status") or "") in ACTIVE_WORKSTREAM_STATUSES
    ]


def _needs_outreach(account: Mapping[str, Any]) -> bool:
    projection = account.get("projection") or {}
    return bool(
        _num(account.get("at_risk_hours")) > 0
        or str(projection.get("verdict") or "") in OUTREACH_VERDICTS
        or _active_workstreams(account)
    ) and _num(account.get("remaining_hours")) > 0


def _deadline(account: Mapping[str, Any]) -> Optional[str]:
    projection = account.get("projection") or {}
    return projection.get("first_deadline") or (projection.get("binding_deadline") or {}).get("expiration_date")


def _account_fact(account: Mapping[str, Any]) -> Dict[str, Any]:
    projection = account.get("projection") or {}
    workstreams = _active_workstreams(account)
    return {
        "account_id": str(account.get("id") or ""),
        "account_name": str(account.get("name") or account.get("id") or "Unknown account"),
        "remaining_hours": round(_num(account.get("remaining_hours")), 2),
        "at_risk_hours": round(_num(account.get("at_risk_hours")), 2),
        "required_weekly_hours": round(_num(projection.get("required_weekly_hours")), 2),
        "observed_weekly_hours": (
            round(_num(projection.get("observed_weekly_hours")), 2)
            if projection.get("observed_weekly_hours") is not None else None
        ),
        "deadline": _deadline(account),
        "verdict": projection.get("verdict"),
        "open_workstream_count": len(workstreams),
        "open_workstream_titles": [str(item.get("title") or "Data-quality item") for item in workstreams],
    }


def _staff_recipients(account: Mapping[str, Any]) -> Iterable[Tuple[str, str, str]]:
    """Yield (email, name, role) for the account's AE and Rocketlane AISM."""
    owner_email = str(account.get("owner_email") or "").strip().lower()
    if owner_email:
        yield owner_email, str(account.get("owner_name") or owner_email), "AE"
    seen = set()
    for project in account.get("projects") or []:
        email = str(project.get("owner_email") or "").strip().lower()
        if not email or email in seen:
            continue
        seen.add(email)
        yield email, str(project.get("owner_name") or email), "AISM"


def _slack_line(fact: Mapping[str, Any]) -> str:
    parts = [f"{fact['account_name']} — {_hours(fact['remaining_hours'])} remaining"]
    if _num(fact.get("at_risk_hours")) > 0:
        parts.append(f"{_hours(fact['at_risk_hours'])} at risk")
    if _num(fact.get("required_weekly_hours")) > 0:
        parts.append(f"needs {_hours(fact['required_weekly_hours'])}/week")
    if fact.get("deadline"):
        parts.append(f"first deadline {_long_date(fact['deadline'])}")
    if int(fact.get("open_workstream_count") or 0):
        parts.append(f"{fact['open_workstream_count']} source item{'s' if fact['open_workstream_count'] != 1 else ''} open")
    return "• " + "; ".join(parts) + "."


def build_staff_slack_drafts(report: Mapping[str, Any]) -> List[Dict[str, Any]]:
    as_of = str((report.get("meta") or {}).get("as_of") or "")
    requester = (report.get("meta") or {}).get("requester") or {}
    requester_email = str(requester.get("email") or "").strip().lower()
    grouped: DefaultDict[str, Dict[str, Any]] = defaultdict(lambda: {
        "name": "", "roles": set(), "accounts": {}, "account_roles": defaultdict(set),
    })
    for account in report.get("accounts") or []:
        if not _needs_outreach(account):
            continue
        fact = _account_fact(account)
        for email, name, role in _staff_recipients(account):
            if email == requester_email:
                continue
            group = grouped[email]
            group["name"] = group["name"] or name
            group["roles"].add(role)
            group["accounts"][fact["account_id"]] = fact
            group["account_roles"][fact["account_id"]].add(role)

    drafts: List[Dict[str, Any]] = []
    for email, group in sorted(grouped.items()):
        facts = sorted(
            group["accounts"].values(),
            key=lambda item: (-_num(item["at_risk_hours"]), str(item["deadline"] or "9999"), item["account_name"]),
        )
        shown = facts[:MAX_SLACK_ACCOUNTS]
        roles = sorted(group["roles"])
        lines = [
            f"Hi {_first_name(group['name'])} — weekly Hours Recon follow-up for "
            f"{len(facts)} account{'s' if len(facts) != 1 else ''} where you are the {' / '.join(roles)}.",
            "",
            *[_slack_line(item) for item in shown],
        ]
        if len(facts) > len(shown):
            lines.extend(["", f"Plus {len(facts) - len(shown)} more account(s) in Hours Recon."])
        partner_ask = []
        if "AE" in roles:
            partner_ask.append("confirm the next client sync and any commercial constraints")
        if "AISM" in roles:
            partner_ask.append("confirm delivery ownership and this week's session plan")
        lines.extend([
            "",
            "Could you " + "; and ".join(partner_ask) + "? Nothing is booked or changed by this message.",
            "",
            "— sent via Glean Pi",
        ])
        internal_recipient = bool(EMAIL_RE.match(email)) and email.endswith("@glean.com")
        drafts.append({
            "draft_id": _stable_id(as_of, "slack", email, *roles),
            "channel": "slack",
            "kind": "staff_weekly_digest",
            "recipient": email,
            "recipients": [email],
            "recipient_name": group["name"],
            "roles": roles,
            "subject": None,
            "body": "\n".join(lines),
            "account_ids": [item["account_id"] for item in facts],
            "basis": {"as_of": as_of, "accounts": facts},
            "queueable": internal_recipient,
            "queue_blocked_reason": None if internal_recipient else "The AE/AISM must have a valid @glean.com email for Slack lookup.",
            "delivery": "draft_not_queued",
        })
    return drafts


def _account_config(config: Mapping[str, Any], account: Mapping[str, Any]) -> Mapping[str, Any]:
    accounts = config.get("accounts") or {}
    return accounts.get(str(account.get("id") or "")) or accounts.get(str(account.get("name") or "")) or {}


def _contacts(config: Mapping[str, Any], account: Mapping[str, Any]) -> List[Dict[str, str]]:
    result = []
    for raw in _account_config(config, account).get("contacts") or []:
        if not isinstance(raw, Mapping):
            continue
        email = str(raw.get("email") or "").strip().lower()
        if not EMAIL_RE.match(email):
            continue
        result.append({
            "name": str(raw.get("name") or "").strip(),
            "email": email,
            "role": str(raw.get("role") or "").strip(),
        })
    return result


def _outstanding_items(config: Mapping[str, Any], account: Mapping[str, Any]) -> List[Dict[str, Any]]:
    result = []
    for raw in _account_config(config, account).get("outstanding_items") or []:
        if isinstance(raw, str) and raw.strip():
            result.append({"item": raw.strip(), "due_on": None})
        elif isinstance(raw, Mapping) and str(raw.get("item") or "").strip():
            result.append({
                "item": str(raw.get("item") or "").strip(),
                "due_on": str(raw.get("due_on") or "").strip() or None,
            })
    return result


def _agenda(account: Mapping[str, Any]) -> List[str]:
    agenda: List[str] = []
    for session in ((account.get("catalog") or {}).get("plan") or {}).get("sessions") or []:
        phase = str(session.get("phase") or "").strip()
        activities = [str(item).strip() for item in session.get("activities") or [] if str(item).strip()]
        if phase:
            detail = f" — {', '.join(activities[:2])}" if activities else ""
            agenda.append(phase + detail)
        if len(agenda) >= MAX_AGENDA_ITEMS:
            break
    return agenda


def _signature(report: Mapping[str, Any]) -> List[str]:
    requester = (report.get("meta") or {}).get("requester") or {}
    name = str(requester.get("name") or "").strip()
    return (["", "Best,", name] if name else []) + ["", "— sent via Glean Pi"]


def _sync_email(report: Mapping[str, Any], account: Mapping[str, Any], contacts: Sequence[Mapping[str, str]], enabled: bool) -> Dict[str, Any]:
    as_of = str((report.get("meta") or {}).get("as_of") or "")
    fact = _account_fact(account)
    greeting = _first_name(contacts[0].get("name")) if contacts else "there"
    agenda = _agenda(account) or ["Confirm the highest-priority outcomes", "Agree on owners and a delivery cadence"]
    lines = [
        f"Hi {greeting},",
        "",
        f"I'd like to schedule a working session to align on the remaining AI Outcomes work for {fact['account_name']}.",
        f"Our current records show {_hours(fact['remaining_hours'])} remaining"
        + (f", with {_hours(fact['at_risk_hours'])} approaching {_long_date(fact['deadline'])}" if fact["at_risk_hours"] and fact["deadline"] else "")
        + ".",
        "",
        "Proposed agenda:",
        *[f"• {item}" for item in agenda],
        "",
        "Could you share a few times that work over the next two weeks?",
        *_signature(report),
    ]
    recipients = [item["email"] for item in contacts]
    queueable = enabled and bool(recipients)
    blocked = []
    if not enabled:
        blocked.append("External email queueing is disabled in config/client_contacts.json.")
    if not recipients:
        blocked.append("Add a client contact before queueing this draft.")
    reason = " ".join(blocked) or None
    return {
        "draft_id": _stable_id(as_of, "email", "client_sync_request", fact["account_id"]),
        "channel": "email",
        "kind": "client_sync_request",
        "recipient": recipients[0] if recipients else "",
        "recipients": recipients,
        "recipient_name": contacts[0].get("name", "") if contacts else "",
        "subject": f"Working session for {fact['account_name']}",
        "body": "\n".join(lines),
        "account_ids": [fact["account_id"]],
        "basis": {"as_of": as_of, "account": fact, "agenda": agenda},
        "queueable": queueable,
        "queue_blocked_reason": reason,
        "delivery": "draft_not_queued",
    }


def _followup_email(
    report: Mapping[str, Any], account: Mapping[str, Any], contacts: Sequence[Mapping[str, str]],
    items: Sequence[Mapping[str, Any]], enabled: bool,
) -> Dict[str, Any]:
    as_of = str((report.get("meta") or {}).get("as_of") or "")
    name = str(account.get("name") or account.get("id") or "your team")
    greeting = _first_name(contacts[0].get("name")) if contacts else "there"
    bullets = [
        f"• {item['item']}" + (f" (target: {_long_date(item['due_on'])})" if item.get("due_on") else "")
        for item in items
    ]
    lines = [
        f"Hi {greeting},", "",
        f"Following up on the open items for {name}:",
        *bullets,
        "",
        "Could you send an update on these items, including any blockers or revised timing?",
        *_signature(report),
    ]
    recipients = [item["email"] for item in contacts]
    queueable = enabled and bool(recipients)
    blocked = []
    if not enabled:
        blocked.append("External email queueing is disabled in config/client_contacts.json.")
    if not recipients:
        blocked.append("Add a client contact before queueing this draft.")
    reason = " ".join(blocked) or None
    return {
        "draft_id": _stable_id(as_of, "email", "client_outstanding_followup", str(account.get("id") or "")),
        "channel": "email",
        "kind": "client_outstanding_followup",
        "recipient": recipients[0] if recipients else "",
        "recipients": recipients,
        "recipient_name": contacts[0].get("name", "") if contacts else "",
        "subject": f"Follow-up on open items for {name}",
        "body": "\n".join(lines),
        "account_ids": [str(account.get("id") or "")],
        "basis": {"as_of": as_of, "outstanding_items": list(items)},
        "queueable": queueable,
        "queue_blocked_reason": reason,
        "delivery": "draft_not_queued",
    }


def build_client_email_drafts(report: Mapping[str, Any], config: Mapping[str, Any]) -> List[Dict[str, Any]]:
    enabled = config.get("external_email_enabled") is True
    drafts: List[Dict[str, Any]] = []
    for account in sorted(report.get("accounts") or [], key=lambda item: str(item.get("name") or "")):
        contacts = _contacts(config, account)
        if _needs_outreach(account):
            drafts.append(_sync_email(report, account, contacts, enabled))
        items = _outstanding_items(config, account)
        if items:
            drafts.append(_followup_email(report, account, contacts, items, enabled))
    return drafts


def build_outreach(report: Mapping[str, Any], config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Build every reviewable outreach draft for the active report."""
    resolved = dict(config or {})
    slack = build_staff_slack_drafts(report)
    email = build_client_email_drafts(report, resolved)
    return {
        "schema_version": 1,
        "as_of": str((report.get("meta") or {}).get("as_of") or ""),
        "external_email_enabled": resolved.get("external_email_enabled") is True,
        "slack_drafts": slack,
        "email_drafts": email,
        "counts": {
            "slack": len(slack),
            "email": len(email),
            "queueable_email": sum(1 for item in email if item["queueable"]),
            "missing_contact": sum(1 for item in email if not item["recipients"]),
        },
        "delivery": "drafts_only",
    }
