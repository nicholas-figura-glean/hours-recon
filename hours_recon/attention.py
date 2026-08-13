"""Turn the attention list into differentiated, decision-bearing rows.

``reconcile.attach_attention`` deliberately knows only hours and dates, which is
why every expiring account received the same sentence: "Schedule the remaining
hours or start a renewal conversation." Five identical rows sorted by cost teach
a reader to skim the one list that exists to stop them skimming.

The signals that make those rows different are already computed, just later in
the pipeline: pace and required rate (``projection``), who has delivered and
whether the AIOM ever has (``delivery``), which Adoption OS phase comes next
(``catalog``), and whether the account is still being chased (``concessions``).

This module runs after all of them and rewrites only presentation: the guidance
sentence, a small set of signal chips, and the one action most likely to move the
account. It never touches an hour, a total, or a tier. A test pins that.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, MutableMapping, Optional

#: Windows are labelled from the projection's own observed window so the row and
#: the planner panel can never disagree about what "current pace" means.
WINDOW_LABELS = {"4w": "4 weeks", "8w": "8 weeks", "13w": "13 weeks"}

#: Kinds whose guidance depends on pace and deliverer mix. Overage and
#: unfunded-usage rows are already specific and are left alone.
_SCHEDULING_KINDS = {"expiring_now", "expiring_soon"}


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _trim(value: float) -> str:
    """Format hours the way the dashboard does: no trailing zeros."""
    return f"{round(value, 2):g}"


def _next_phase(account: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The earliest under-served Adoption OS phase, if the catalog resolved one."""
    catalog = account.get("catalog") or {}
    if not catalog.get("available"):
        return None
    for session in (catalog.get("plan") or {}).get("sessions") or []:
        if session.get("covers_gap") and session.get("phase"):
            return {
                "phase": str(session["phase"]),
                "hours": _num(session.get("hours")),
                "activities": list(session.get("activities") or [])[:4],
            }
    return None


def _broker_candidate(account: Mapping[str, Any], self_email: str = "") -> Optional[Dict[str, Any]]:
    """The person to ask for hours: most recent active deliverer, else the largest.

    Recency beats volume here. Someone who delivered 20h a year ago is evidence
    of a relationship, not of available capacity, and the delivery panel already
    marks that difference. The requester is excluded: offering to ask yourself
    for hours is not a handoff, it is a to-do, and the row already says so.
    """
    delivery = account.get("delivery") or {}
    people = [
        person for person in (delivery.get("people") or [])
        if person.get("email") and str(person.get("email")).lower() != str(self_email or "").lower()
    ]
    if not people:
        return None
    active = [person for person in people if person.get("active")]
    pool = active or people
    best = max(pool, key=lambda person: (_num(person.get("hours")), str(person.get("name") or "")))
    return {
        "name": str(best.get("name") or best.get("email")),
        "email": str(best.get("email")),
        "hours": _num(best.get("hours")),
        "active": bool(best.get("active")),
        "days_since_last": best.get("days_since_last"),
    }


def _signals(account: Mapping[str, Any], phase: Optional[Mapping[str, Any]]) -> List[Dict[str, str]]:
    projection = account.get("projection") or {}
    delivery = account.get("delivery") or {}
    verdict = str(projection.get("verdict") or "")
    required = _num(projection.get("required_weekly_hours"))
    observed = _num(projection.get("observed_weekly_hours"))
    lift = projection.get("lift_ratio")
    window = WINDOW_LABELS.get(str(projection.get("observed_window")), "the recent window")
    signals: List[Dict[str, str]] = []

    if account.get("conceded"):
        signals.append({"label": "not being chased", "tone": "info"})
    if required > 0:
        signals.append({
            "label": f"needs {_trim(required)}h/wk",
            "tone": "bad" if verdict == "unreachable" else "warn" if verdict != "on_pace" else "info",
        })
    if verdict == "no_signal" or observed <= 0:
        signals.append({"label": f"nothing logged in {window}", "tone": "bad"})
    elif observed > 0:
        signals.append({
            "label": f"{_trim(observed)}h/wk now",
            "tone": "good" if verdict == "on_pace" else "warn",
        })
    if lift and _num(lift) >= 1.5:
        signals.append({"label": f"{_trim(_num(lift))}x lift", "tone": "bad" if _num(lift) >= 4 else "warn"})
    if delivery.get("available") and delivery.get("no_self_delivery"):
        signals.append({"label": "no AIOM time ever", "tone": "bad"})
    if phase:
        signals.append({"label": f"next: {phase['phase']}", "tone": "info"})
    return signals


def _guidance(
    account: Mapping[str, Any],
    item: Mapping[str, Any],
    phase: Optional[Mapping[str, Any]],
    broker: Optional[Mapping[str, Any]],
) -> str:
    projection = account.get("projection") or {}
    delivery = account.get("delivery") or {}
    verdict = str(projection.get("verdict") or "")
    required = _trim(_num(projection.get("required_weekly_hours")))
    observed = _num(projection.get("observed_weekly_hours"))
    lift = projection.get("lift_ratio")
    window = WINDOW_LABELS.get(str(projection.get("observed_window")), "the recent window")
    phase_text = phase["phase"] if phase else None
    start = f"Start {phase_text}" if phase_text else "Schedule the remaining hours"
    # Name the person the row's own button would ask. Naming the largest-ever
    # contributor while offering to message the most recent one is the kind of
    # small inconsistency that makes a reader distrust the whole panel.
    primary = (broker or {}).get("name") or str(delivery.get("primary_deliverer") or "")
    never_self = bool(delivery.get("available") and delivery.get("no_self_delivery"))

    if account.get("conceded"):
        return "Not being chased. Choose “Chase again” to put these hours back in the plan."
    if verdict == "unreachable":
        return (
            f"Needs {required}h/wk, which no calendar absorbs. Decide between a renewal conversation "
            "and stopping the chase — leaving it on the list changes nothing."
        )
    if never_self and (verdict == "no_signal" or observed <= 0):
        return (
            f"Never worked by you, and nothing logged at all in {window}. "
            f"{start} yourself, or ask {primary} to take it." if primary
            else f"Never worked by you, and nothing logged at all in {window}. {start}."
        )
    if never_self:
        return (
            f"{primary} delivers here and you never have. Needs {required}h/wk: broker it with "
            f"{primary} or take {phase_text or 'the next phase'} yourself."
            if primary else
            f"No AIOM time has ever been logged here. Needs {required}h/wk — {start.lower()}."
        )
    if verdict == "no_signal":
        return f"Nothing logged in {window}. Needs {required}h/wk from now, and {start.lower()}."
    if verdict == "behind":
        lift_text = f", a {_trim(_num(lift))}x lift on the current {_trim(observed)}h/wk" if lift else ""
        return f"Needs {required}h/wk{lift_text}. {start} next."
    if verdict == "on_pace":
        return f"On pace at {_trim(observed)}h/wk. Keep {phase_text or 'the plan'} moving and it lands."
    return str(item.get("action") or "")


def enrich_attention(report: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """Differentiate attention rows using pace, deliverer mix, and phase gaps.

    Idempotent and presentation-only. Called after ``attach_projection``,
    ``attach_catalog``, ``attach_delivery``, and concession loading, because it
    reads all four.
    """
    accounts = {str(account.get("id")): account for account in report.get("accounts") or []}
    self_email = str(((report.get("delivery") or {}).get("self_email")) or "")
    for item in report.get("attention") or []:
        account = accounts.get(str(item.get("account_id")))
        if not account:
            continue
        scheduling = item.get("kind") in _SCHEDULING_KINDS
        phase = _next_phase(account)
        broker = _broker_candidate(account, self_email)
        projection = account.get("projection") or {}
        item["conceded"] = bool(account.get("conceded"))
        # Pace and phase chips describe scheduling. On an overage or unfunded-work
        # row they are noise: those rows are answered by Salesforce, not a calendar.
        item["signals"] = _signals(account, phase) if scheduling else []
        item["required_weekly_hours"] = _num(projection.get("required_weekly_hours")) or None
        item["observed_weekly_hours"] = _num(projection.get("observed_weekly_hours"))
        item["verdict"] = projection.get("verdict")
        item["lift_ratio"] = projection.get("lift_ratio")
        item["next_phase"] = phase
        item["expiration_date"] = item.get("expiration_date") or projection.get("first_deadline")
        item["can_concede"] = bool(
            not account.get("conceded")
            and _num(account.get("remaining_hours")) > 0
            and scheduling
        )
        item["broker"] = broker if scheduling else None
        if scheduling:
            item["action"] = _guidance(account, item, phase, broker)
    _attach_focus_metrics(report)
    return report


def _attach_focus_metrics(report: MutableMapping[str, Any]) -> None:
    """Week-to-date coverage over accounts that are actually in the plan.

    ``weekly_account_gaps`` counts every account, including ones with nothing
    left to burn and ones deliberately conceded, so it reads 100% red every
    Monday and stays useless by Wednesday. These metrics use the same underlying
    ``weekly`` flags over the accounts a plan would actually schedule, and are
    added alongside rather than replacing the originals.
    """
    metrics = report.setdefault("metrics", {})
    focus = [
        account for account in report.get("accounts") or []
        if _num(account.get("remaining_hours")) > 0 and not account.get("conceded")
    ]
    weekly = [account.get("weekly") or {} for account in focus]
    metrics["weekly_focus_accounts"] = len(focus)
    metrics["weekly_focus_touched"] = sum(1 for item in weekly if item.get("account_active_current"))
    metrics["weekly_focus_self_touched"] = sum(1 for item in weekly if item.get("aiom_active_current"))
