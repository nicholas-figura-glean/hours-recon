"""Compose the one message this dashboard could never send: an ask for hours.

Attribution shows the requester delivers roughly a fifth of the hours on this
portfolio and eleven other people deliver the rest, so the weekly requirement is
mostly a brokering job. Every other panel here reports; none of them ask. This
module turns a planned week into a reviewable request for capacity.

The draft is deterministic and built from reconciled facts only: hours, the
deadline they expire against, the required weekly rate, the Adoption OS phase
those hours serve, and the recipient's own delivery history on that account. No
model output enters the local process on this path, and nothing here sends
anything — delivery is a separate, explicitly instructed step through the user's
authenticated Slack identity in Glean Pi.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

from .dates import parse_date

#: Activities named in the ask. Four is the whole phase list in the catalog; two
#: keeps the message scannable in a Slack sidebar.
MAX_ACTIVITIES = 2


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _trim(value: float) -> str:
    return f"{round(value, 2):g}"


def _long_date(value: Any) -> str:
    """Format a date without platform-specific strftime padding directives."""
    parsed = parse_date(str(value or "")) if value else None
    if not parsed:
        return "an unrecorded date"
    return f"{parsed.strftime('%b')} {parsed.day}, {parsed.year}"


def _first_name(name: str) -> str:
    return str(name or "").strip().split(" ")[0] or "there"


def _history(person: Optional[Mapping[str, Any]]) -> str:
    """State why this person and not someone else, using their own logged time."""
    if not person:
        return ""
    hours = _num(person.get("hours"))
    if hours <= 0:
        return ""
    if person.get("last_delivered_on"):
        return f"You have delivered {_trim(hours)}h there, most recently on {_long_date(person['last_delivered_on'])}."
    return f"You have delivered {_trim(hours)}h there."


def compose_ask(
    account: Mapping[str, Any],
    *,
    hours: float,
    person: Optional[Mapping[str, Any]] = None,
    week_start: Optional[str] = None,
    phase: Optional[str] = None,
    activities: Optional[Sequence[str]] = None,
    asker_name: str = "",
) -> Dict[str, Any]:
    """Build a reviewable capacity request for one account.

    Returns the draft plus the facts it was derived from, so the dashboard can
    show the reader what the sentence is claiming before they queue it.
    """
    projection = account.get("projection") or {}
    catalog = account.get("catalog") or {}
    name = str(account.get("name") or account.get("id") or "this client")
    asked = round(_num(hours), 2)
    remaining = _num(account.get("remaining_hours"))
    at_risk = _num(account.get("at_risk_hours"))
    deadline = projection.get("first_deadline") or (projection.get("binding_deadline") or {}).get("expiration_date")
    required = _num(projection.get("required_weekly_hours"))

    resolved_phase = str(phase or "")
    resolved_activities: List[str] = [str(item) for item in (activities or []) if str(item).strip()]
    if not resolved_phase:
        for session in (catalog.get("plan") or {}).get("sessions") or []:
            if session.get("covers_gap") and session.get("phase"):
                resolved_phase = str(session["phase"])
                resolved_activities = [str(item) for item in (session.get("activities") or [])]
                break

    greeting = f"Hi {_first_name(str(person.get('name') or '')) if person else 'there'}"
    week_text = f"the week of {_long_date(week_start)}" if week_start else "the next two weeks"

    lines: List[str] = [f"{greeting} — asking for {_trim(asked)}h of delivery on {name}."]
    why = (
        f"{_trim(at_risk or remaining)}h of sold hours expire on {_long_date(deadline)}"
        if deadline else f"{_trim(at_risk or remaining)}h of sold hours are unspent"
    )
    if required > 0:
        why += f", and the account needs {_trim(required)}h/week to land them"
    lines.append(f"Why: {why}.")
    history = _history(person)
    if history:
        lines.append(history)

    ask = f"Ask: can you take {_trim(asked)}h in {week_text}"
    if resolved_phase:
        activity_text = ", ".join(resolved_activities[:MAX_ACTIVITIES])
        ask += f", on {resolved_phase}"
        if activity_text:
            ask += f" ({activity_text})"
    lines.append(f"{ask}?")
    lines.append(
        "If that week does not work, tell me which one does and I will re-plan around it. "
        "Nothing is booked yet."
    )
    if asker_name:
        lines.append(f"— {asker_name}")
    # Same attribution the remediation handoffs carry: the recipient should never
    # have to guess whether a human or a tool composed the request.
    lines.append("— sent via Glean Pi")

    return {
        "account_id": str(account.get("id") or ""),
        "account_name": name,
        "recipient": str((person or {}).get("email") or ""),
        "recipient_name": str((person or {}).get("name") or ""),
        "hours": asked,
        "week_start": str(week_start or "") or None,
        "phase": resolved_phase or None,
        "activities": resolved_activities[:MAX_ACTIVITIES],
        "deadline": deadline,
        "required_weekly_hours": round(required, 2) or None,
        "message": "\n\n".join(lines),
        "basis": {
            "remaining_hours": round(remaining, 2),
            "at_risk_hours": round(at_risk, 2),
            "observed_weekly_hours": round(_num(projection.get("observed_weekly_hours")), 2),
            "verdict": projection.get("verdict"),
        },
        "delivery": "draft_not_queued",
    }


def default_recipient(account: Mapping[str, Any], self_email: str = "") -> Optional[Dict[str, Any]]:
    """Who to ask first: the most recent active deliverer, excluding the requester."""
    people = [
        person for person in ((account.get("delivery") or {}).get("people") or [])
        if person.get("email") and str(person["email"]).lower() != str(self_email or "").lower()
    ]
    if not people:
        return None
    active = [person for person in people if person.get("active")]
    pool = active or people
    return max(pool, key=lambda person: (_num(person.get("hours")), str(person.get("name") or "")))
