"""Deterministic planning briefs for context-grounded hour planning.

The burn-down planner says how many hours must land each week and which clients
starve if they do not. It cannot say *what work to do*, because that answer lives
in Gong calls, Slack threads, account plans, and open customer asks — none of
which this process can see.

This module draws the line. It builds a **brief**: a compact, fully deterministic
statement of what the hours require, assembled only from the reconciled report.
It contains no suggestions, no prose, and nothing a model produced. Glean Pi
reads the brief, gathers real context through the user's authenticated session,
and proposes a plan back into a private local store for review.

That split is not stylistic. The local process holds no SaaS credentials and
cannot call Pi's connected tools, so any design where `app.py` "asks an AI" is
architecturally impossible here. The brief is also the audit anchor: every
suggestion records the digest of the brief it answered, so a plan built against
last week's hours is visibly stale rather than quietly wrong.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .dates import parse_date
from .projection import (
    DEFAULT_WINDOW,
    OBSERVED_WINDOWS,
    ZERO_TOLERANCE,
    burnable_packages,
    project_portfolio,
)

SCHEMA_VERSION = 1

#: How much recent delivery history to characterise. Long enough to show what
#: the account actually buys, short enough to still be true.
RECENT_ACTIVITY_DAYS = 56

#: Distinct recent work categories to carry per account. A brief is a prompt
#: input, not an archive; the full entry list is already in the report.
MAX_CATEGORIES = 6
MAX_ACTIVITIES = 5


def _float(value: Any) -> float:
    try:
        return float(value if value not in (None, "") else 0)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return 0.0


def _entry_hours(entry: Mapping[str, Any]) -> float:
    if entry.get("hours") is not None:
        return _float(entry.get("hours"))
    return _float(entry.get("minutes")) / 60.0


def _recent_activity(
    entries: Sequence[Mapping[str, Any]], as_of: date
) -> Dict[str, Any]:
    """What this account has actually been buying lately.

    Categories and activity names are the only description of delivered work the
    sources carry, so they are the honest starting point for "more of this" or
    "this has stalled". Counts and hours come with them: a category with one
    30-minute entry should not read like a programme.
    """
    window_start = as_of - timedelta(days=RECENT_ACTIVITY_DAYS - 1)
    categories: Dict[str, Dict[str, Any]] = {}
    activities: List[Dict[str, Any]] = []
    contributors: Dict[str, float] = {}
    last_entry: Optional[date] = None
    recent_hours = 0.0

    for entry in entries or []:
        raw = entry.get("date")
        if not raw:
            continue
        try:
            entry_date = parse_date(raw)
        except (TypeError, ValueError):
            continue
        if entry_date > as_of:
            continue
        hours = _entry_hours(entry)
        if last_entry is None or entry_date > last_entry:
            last_entry = entry_date
        if entry_date < window_start or hours <= 0:
            continue
        recent_hours += hours
        name = str(entry.get("category") or "").strip()
        if name:
            row = categories.setdefault(name, {"category": name, "hours": 0.0, "entries": 0})
            row["hours"] += hours
            row["entries"] += 1
        activity = str(entry.get("activity_name") or "").strip()
        if activity:
            activities.append({"activity": activity, "date": entry_date.isoformat(), "hours": round(hours, 2)})
        who = str(entry.get("user_email") or "").strip()
        if who:
            contributors[who] = contributors.get(who, 0.0) + hours

    ranked = sorted(categories.values(), key=lambda item: (-item["hours"], item["category"]))
    activities.sort(key=lambda item: (item["date"], item["activity"]), reverse=True)
    return {
        "window_days": RECENT_ACTIVITY_DAYS,
        "hours": round(recent_hours, 2),
        "last_entry_date": last_entry.isoformat() if last_entry else None,
        "days_since_last_entry": (as_of - last_entry).days if last_entry else None,
        "categories": [
            {"category": row["category"], "hours": round(row["hours"], 2), "entries": row["entries"]}
            for row in ranked[:MAX_CATEGORIES]
        ],
        "recent_activities": activities[:MAX_ACTIVITIES],
        "contributors": [
            {"email": email, "hours": round(hours, 2)}
            for email, hours in sorted(contributors.items(), key=lambda item: (-item[1], item[0]))
        ],
    }


def _account_brief(
    account: Mapping[str, Any],
    as_of: date,
    exceptions: Mapping[str, Sequence[str]],
) -> Dict[str, Any]:
    projection = account.get("projection") or {}
    packages = burnable_packages(account, as_of)
    projects = [{
        "id": str(project.get("id") or ""),
        "name": str(project.get("name") or ""),
        "status": str(project.get("status") or ""),
        "owner_email": str(project.get("owner_email") or ""),
        "archived": bool(project.get("archived")),
    } for project in (account.get("projects") or [])]
    return {
        "account_id": str(account.get("id") or ""),
        "account_name": str(account.get("name") or ""),
        "burnable_hours": projection.get("burnable_hours"),
        "first_deadline": projection.get("first_deadline"),
        "final_deadline": projection.get("final_deadline"),
        "weeks_to_first_deadline": projection.get("weeks_to_first_deadline"),
        "required_weekly_hours": projection.get("required_weekly_hours"),
        "observed_weekly_hours": projection.get("observed_weekly_hours"),
        "verdict": projection.get("verdict"),
        # Only packages a plan may actually draw on, with the exact IDs a
        # suggestion has to cite. A plan that names no package cannot be checked.
        "packages": [{
            "package_id": item["package_id"] if "package_id" in item else item["id"],
            "label": item["label"],
            "remaining_hours": round(_float(item["remaining_hours"]), 2),
            "opens_on": item["close_date"],
            "expires_on": item["expiration_date"],
            "starts_later": item["starts_later"],
        } for item in packages],
        "projects": projects,
        "recent_activity": _recent_activity(account.get("entries") or [], as_of),
        # What these hours are supposed to buy. Without this a planner knows the
        # deadline but not the programme, and proposes generic "working sessions"
        # instead of the workshop the account has never had.
        "adoption_os": _adoption_os_brief(account),
        # Known data problems belong in the brief: a plan built on an account
        # whose hours are disputed should say so rather than sound confident.
        "data_quality_flags": list(exceptions.get(str(account.get("id") or ""), ())),
    }


def _adoption_os_brief(account: Mapping[str, Any]) -> Dict[str, Any]:
    """The recommended-shape gaps, trimmed to what a planner needs to decide.

    Only under-served phases are included. A phase already at or beyond its
    recommended hours is not a planning opportunity, and listing it invites a
    planner to propose more of what the account already has too much of.
    """
    catalog = account.get("catalog") or {}
    if not catalog.get("available"):
        return {"available": False, "reason": catalog.get("reason") or "no_catalog"}
    template = catalog.get("template") or {}
    plan = catalog.get("plan") or {}
    return {
        "available": True,
        "template": f"{template.get('package_hours')}h {template.get('label')}".strip(),
        "template_basis": template.get("basis"),
        "business_unit_target": template.get("business_unit_target"),
        "recommended_shape_gap_hours": plan.get("template_gap_hours"),
        "suggested_phases": [{
            "phase": item["phase"],
            "hours": item["hours"],
            "activities": item["activities"],
        } for item in (plan.get("sessions") or [])],
        "surplus_beyond_shape_hours": plan.get("surplus_hours"),
        "off_template_hours": catalog.get("off_template_hours"),
        "source": (catalog.get("provenance") or {}).get("url"),
    }


def build_brief(
    report: Mapping[str, Any],
    *,
    window: str = DEFAULT_WINDOW,
    capacity_weekly_hours: Optional[float] = None,
) -> Dict[str, Any]:
    """Assemble the planning brief for the whole portfolio.

    ``capacity_weekly_hours`` is the operator's honest weekly availability. It
    changes the plan's shape completely: without it the brief asks "how do I land
    everything", with it the brief asks "what do I sacrifice", and those are
    different requests that deserve different answers.
    """
    basis = window if window in OBSERVED_WINDOWS else DEFAULT_WINDOW
    meta = report.get("meta") or {}
    try:
        as_of = parse_date(meta.get("as_of"))
    except (TypeError, ValueError):
        as_of = date.today()

    portfolio = project_portfolio(
        report, as_of, window=basis, capacity_weekly_hours=capacity_weekly_hours
    )
    flags: Dict[str, List[str]] = {}
    for item in report.get("exceptions") or []:
        account_id = str(item.get("account_id") or "")
        kind = str(item.get("type") or "")
        if account_id and kind and kind not in flags.setdefault(account_id, []):
            flags[account_id].append(kind)
    accounts = [
        _account_brief(account, as_of, flags)
        for account in (report.get("accounts") or [])
        if int((account.get("projection") or {}).get("package_count") or 0) > 0
    ]
    accounts.sort(key=lambda item: (str(item["first_deadline"] or "9999-12-31"), item["account_name"]))

    triage = {row["account_id"]: row for row in portfolio.get("triage") or []}
    for account in accounts:
        row = triage.get(account["account_id"])
        if row:
            account["at_planned_capacity"] = {
                "state": row["state"],
                "delivered_hours": row["delivered_hours"],
                "expiring_unused_hours": row["expiring_unused_hours"],
            }

    brief: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "as_of": as_of.isoformat(),
        "observed_window": basis,
        "requester_email": str((meta.get("requester") or {}).get("email") or ""),
        "scope_id": str(meta.get("scope_id") or ""),
        "capacity_weekly_hours": capacity_weekly_hours,
        "portfolio": {
            "burnable_hours": portfolio.get("burnable_hours"),
            "required_weekly_hours": portfolio.get("required_weekly_hours"),
            "observed_weekly_hours": portfolio.get("observed_weekly_hours"),
            "binding_deadline": portfolio.get("binding_deadline"),
            "cliffs": portfolio.get("cliffs"),
            "triage_basis": portfolio.get("triage_basis"),
            "headline": portfolio.get("headline"),
        },
        "accounts": accounts,
        "constraints": [
            "Every proposed session must cite an existing package_id from this brief.",
            "Proposed hours for a package must not exceed its remaining_hours.",
            "Scheduled dates must fall between the package opens_on and expires_on.",
            "Sessions are proposals for review; nothing is booked, sent, or written anywhere.",
            "Prefer the named activities in adoption_os.suggested_phases over generic sessions; "
            "those phases are the ones this account has actually under-received.",
        ],
    }
    brief["digest"] = brief_digest(brief)
    return brief


def brief_digest(brief: Mapping[str, Any]) -> str:
    """Stable digest of the facts a plan was built against.

    Excludes the digest itself so it can be recomputed, and is order-independent
    so a re-serialised brief does not look like new data.
    """
    payload = {key: value for key, value in brief.items() if key != "digest"}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def validate_suggestion(
    brief: Mapping[str, Any], suggestion: Mapping[str, Any]
) -> List[str]:
    """Check one proposed plan against the brief it claims to answer.

    A suggestion is model output, so it is treated as untrusted input: package
    IDs must exist, hours must fit inside the entitlement, and dates must fall
    inside the service window. Returning problems rather than raising lets a
    caller reject one session and keep the rest.
    """
    problems: List[str] = []
    packages: Dict[str, Mapping[str, Any]] = {}
    for account in brief.get("accounts") or []:
        for package in account.get("packages") or []:
            packages[str(package["package_id"])] = {**package, "account_id": account["account_id"]}

    sessions = suggestion.get("sessions") or []
    if not sessions:
        problems.append("suggestion contains no sessions")
    per_package: Dict[str, float] = {}
    for index, session in enumerate(sessions):
        where = f"session {index + 1}"
        package_id = str(session.get("package_id") or "")
        package = packages.get(package_id)
        if not package:
            problems.append(f"{where}: package_id {package_id!r} is not in the brief")
            continue
        account_id = str(session.get("account_id") or "")
        if account_id and account_id != package["account_id"]:
            problems.append(f"{where}: account_id {account_id!r} does not own package {package_id!r}")
        hours = _float(session.get("hours"))
        if hours <= 0:
            problems.append(f"{where}: hours must be positive")
        per_package[package_id] = per_package.get(package_id, 0.0) + hours
        raw = session.get("scheduled_for")
        if not raw:
            problems.append(f"{where}: scheduled_for is required")
        else:
            try:
                scheduled = parse_date(raw)
            except (TypeError, ValueError):
                problems.append(f"{where}: scheduled_for {raw!r} is not a date")
            else:
                if scheduled > parse_date(package["expires_on"]):
                    problems.append(f"{where}: {raw} is after the package expires on {package['expires_on']}")
                if scheduled < parse_date(package["opens_on"]):
                    problems.append(f"{where}: {raw} is before the package opens on {package['opens_on']}")
        if not str(session.get("summary") or "").strip():
            problems.append(f"{where}: summary is required")
    for package_id, hours in per_package.items():
        package = packages.get(package_id)
        if package and hours > _float(package["remaining_hours"]) + ZERO_TOLERANCE:
            problems.append(
                f"package {package_id}: proposed {round(hours, 2)}h exceeds "
                f"{package['remaining_hours']}h remaining"
            )
    return problems
