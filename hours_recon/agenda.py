"""The weekly agenda: which client gets which hours, on which week.

A rate answers "am I behind". It does not answer "what do I do on Monday". This
module turns the pooled requirement into dated weeks, each naming the client, the
hours, the activity those hours should buy, and who has delivered there before.

Allocation is earliest-deadline-first, matching ``projection.simulate`` and the
allocator it mirrors. Two consequences worth stating plainly:

* A week is the smallest unit. A package whose window opens midweek is treated as
  available for that whole week, because booking sessions to the day is a fiction
  the source data cannot support.
* The agenda plans capacity, not calendars. It says a client needs three hours in
  a given week; it does not know anyone's availability, and it books nothing.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .dates import monday_of, parse_date
from .projection import ZERO_TOLERANCE, portfolio_packages, required_weekly_hours

#: Weeks returned by default. Long enough to cover the binding deadline on a
#: typical portfolio, short enough that the list stays a plan rather than a
#: forecast nobody reads.
DEFAULT_WEEKS = 8

#: Hard ceiling, so a distant expiration cannot generate an unbounded response.
MAX_WEEKS = 104


def _round(value: float) -> float:
    return round(value + 0.0, 2)


def _allocate(
    packages: Sequence[Mapping[str, Any]],
    balances: Dict[str, float],
    as_of: date,
    horizon_end: date,
    weekly_hours: float,
    max_per_account: Optional[float],
) -> Dict[str, Dict[str, Any]]:
    """Burn day by day and bucket the result into weeks.

    Deliberately day-granular, matching ``projection.simulate`` exactly: same
    daily budget, same earliest-deadline-first order, same expiry rule. An
    earlier version allocated a whole week at a time and was systematically
    optimistic — it granted a full week of capacity from the Monday before
    ``as_of`` and let a package expiring midweek absorb the whole week — which
    reported up to 6h less loss than the projection panel for the same capacity.
    Two panels disagreeing about the same number is worse than either being
    coarse, so the burn math is shared and only the presentation is weekly.

    ``max_per_account`` is the one deliberate divergence: a weekly ceiling on what
    a single client absorbs. It is off by default precisely so the default agenda
    reproduces the projection panel.
    """
    daily = max(weekly_hours, 0.0) / 7.0
    ordered = sorted(packages, key=lambda item: (item["end"], item["start"], item["id"]))
    weeks: Dict[str, Dict[str, Any]] = {}

    def week_bucket(day: date) -> Dict[str, Any]:
        start = monday_of(day)
        key = start.isoformat()
        if key not in weeks:
            weeks[key] = {
                "week_start": key,
                "week_end": (start + timedelta(days=6)).isoformat(),
                "by_package": {},
                "losses": [],
                "per_account": {},
            }
        return weeks[key]

    day = as_of
    while day <= horizon_end:
        bucket = week_bucket(day)
        budget = daily
        for package in ordered:
            if budget <= ZERO_TOLERANCE:
                break
            if not (package["start"] <= day <= package["end"]):
                continue
            balance = balances.get(package["id"], 0.0)
            if balance <= ZERO_TOLERANCE:
                continue
            allowance = budget
            if max_per_account is not None:
                spent = bucket["per_account"].get(package["account_id"], 0.0)
                allowance = min(allowance, max(0.0, max_per_account - spent))
            applied = min(allowance, balance)
            if applied <= ZERO_TOLERANCE:
                continue
            balances[package["id"]] = balance - applied
            budget -= applied
            bucket["per_account"][package["account_id"]] = (
                bucket["per_account"].get(package["account_id"], 0.0) + applied
            )
            row = bucket["by_package"].setdefault(package["id"], {
                "account_id": package["account_id"],
                "account_name": package["account_name"],
                "package_id": package["id"],
                "package_label": package["label"],
                "hours": 0.0,
                "expires_on": package["expiration_date"],
                "expires_this_week": monday_of(day) <= package["end"] <= monday_of(day) + timedelta(days=6),
            })
            row["hours"] += applied
        for package in ordered:
            if package["end"] != day:
                continue
            balance = balances.get(package["id"], 0.0)
            if balance <= ZERO_TOLERANCE:
                continue
            balances[package["id"]] = 0.0
            bucket["losses"].append({
                "account_id": package["account_id"],
                "account_name": package["account_name"],
                "package_id": package["id"],
                "hours": _round(balance),
                "expired_on": package["expiration_date"],
            })
        day += timedelta(days=1)
    return weeks


def _context(report: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Per-account owner, next activity, and who has delivered there.

    The agenda is only actionable if it carries these. Hours alone do not tell
    anyone what to book or who to ask.
    """
    context: Dict[str, Dict[str, Any]] = {}
    for account in report.get("accounts") or []:
        catalog = account.get("catalog") or {}
        sessions = ((catalog.get("plan") or {}).get("sessions") or [])
        delivery = account.get("delivery") or {}
        active = [person["name"] for person in (delivery.get("people") or []) if person.get("active")]
        context[str(account.get("id") or "")] = {
            "owner_email": account.get("owner_email"),
            "owner_name": account.get("owner_name"),
            # The earliest under-served Adoption OS phase, which is what these
            # hours are supposed to buy.
            "next_phase": sessions[0]["phase"] if sessions else None,
            "next_activities": list(sessions[0]["activities"]) if sessions else [],
            "delivered_by": [person["name"] for person in (delivery.get("people") or [])][:3],
            "active_deliverers": active,
            "no_self_delivery": bool(delivery.get("no_self_delivery")),
        }
    return context


def build_agenda(
    report: Mapping[str, Any],
    *,
    as_of: Optional[date] = None,
    weekly_hours: Optional[float] = None,
    weeks: int = DEFAULT_WEEKS,
    max_per_account: Optional[float] = None,
    conceded_account_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Dated weekly plan for the pooled portfolio.

    Defaults to the rate that clears every package before it expires, so the
    agenda answers "what does landing everything look like". Supply
    ``weekly_hours`` to see the plan a real capacity buys, including who is left
    unserved.
    """
    meta = report.get("meta") or {}
    if as_of is None:
        try:
            as_of = parse_date(meta.get("as_of"))
        except (TypeError, ValueError):
            as_of = date.today()

    conceded = {str(item) for item in (conceded_account_ids or ())}
    accounts = report.get("accounts") or []
    # A conceded account is excluded from the plan, never from the accounting.
    # Its hours remain in at_risk_hours and every reconciled total; this view
    # simply stops spending attention on them.
    schedulable = [item for item in accounts if str(item.get("id")) not in conceded]
    packages = portfolio_packages(schedulable, as_of)
    if not packages:
        return {
            "available": False,
            "reason": "all_conceded" if conceded else "no_burnable_packages",
            "as_of": as_of.isoformat(),
            "weeks": [],
            "conceded_hours": _round(sum(float(item.get("remaining_hours") or 0) for item in accounts
                                         if str(item.get("id")) in conceded)),
        }

    required, _ = required_weekly_hours(packages, as_of)
    capacity = weekly_hours if weekly_hours is not None else required
    basis = "supplied" if weekly_hours is not None else "required"
    if not capacity or capacity <= 0:
        return {
            "available": False,
            "reason": "no_capacity",
            "as_of": as_of.isoformat(),
            "required_weekly_hours": required,
            "weeks": [],
        }

    horizon_end = max(package["end"] for package in packages)
    week_cap = max(1, min(int(weeks or DEFAULT_WEEKS), MAX_WEEKS))
    balances = {package["id"]: float(package["remaining_hours"]) for package in packages}
    context = _context(report)
    conceded_rows = [{
        "account_id": str(item.get("id")),
        "account_name": str(item.get("name") or ""),
        "hours": _round(float(item.get("remaining_hours") or 0)),
    } for item in accounts if str(item.get("id")) in conceded]

    buckets = _allocate(packages, balances, as_of, horizon_end, float(capacity), max_per_account)
    rows: List[Dict[str, Any]] = []
    planned_total = 0.0
    lost_total = 0.0
    total_weeks = 0
    for key in sorted(buckets):
        bucket = buckets[key]
        raw = [row for row in bucket["by_package"].values() if row["hours"] > ZERO_TOLERANCE]
        losses = bucket["losses"]
        if not raw and not losses:
            continue
        total_weeks += 1
        # Totals accumulate the unrounded values. Summing the per-session rounded
        # figures instead drifted away from projection.simulate over a long run.
        planned_total += sum(row["hours"] for row in raw)
        lost_total += sum(item["hours"] for item in losses)
        if len(rows) >= week_cap:
            continue
        sessions = sorted(
            ({**row, "hours": _round(row["hours"])} for row in raw),
            key=lambda item: (item["expires_on"], -item["hours"], item["account_name"]),
        )
        for row in sessions:
            detail = context.get(row["account_id"], {})
            row.update({
                "owner_email": detail.get("owner_email"),
                "next_phase": detail.get("next_phase"),
                "next_activities": detail.get("next_activities", []),
                "active_deliverers": detail.get("active_deliverers", []),
                "no_self_delivery": detail.get("no_self_delivery", False),
            })
        rows.append({
            "week_start": bucket["week_start"],
            "week_end": bucket["week_end"],
            "week_index": total_weeks,
            "planned_hours": _round(sum(item["hours"] for item in sessions)),
            "account_count": len({item["account_id"] for item in sessions}),
            "sessions": sessions,
            "losses": losses,
            "lost_hours": _round(sum(item["hours"] for item in losses)),
            # A week that loses hours is where the plan stops being recoverable.
            "is_cliff": bool(losses),
        })

    planned = _round(sum(row["planned_hours"] for row in rows))
    lost = _round(sum(row["lost_hours"] for row in rows))
    unserved = sorted(
        ({
            "account_id": package["account_id"],
            "account_name": package["account_name"],
            "hours": _round(balances[package["id"]]),
            "expires_on": package["expiration_date"],
        } for package in packages if balances[package["id"]] > ZERO_TOLERANCE),
        key=lambda item: (-item["hours"], item["account_name"]),
    )
    return {
        "available": bool(rows),
        "as_of": as_of.isoformat(),
        "weekly_hours": _round(float(capacity)),
        "capacity_basis": basis,
        "required_weekly_hours": required,
        "max_per_account_weekly": max_per_account,
        "weeks_shown": len(rows),
        "weeks_total": total_weeks,
        "planned_hours_shown": planned,
        "lost_hours_shown": lost,
        "planned_hours_total": _round(planned_total),
        "lost_hours_total": _round(lost_total),
        # Weeks where a single client absorbs the entire capacity. Mathematically
        # optimal, operationally unlikely, so it is counted rather than hidden.
        "single_account_weeks": sum(1 for row in rows if row["account_count"] == 1 and row["planned_hours"] > 0),
        "beyond_horizon": unserved,
        "conceded": sorted(conceded_rows, key=lambda item: (-item["hours"], item["account_name"])),
        "conceded_hours": _round(sum(item["hours"] for item in conceded_rows)),
        "weeks": rows,
        "headline": _headline(
            rows, basis, float(capacity), required, _round(lost_total),
            _round(sum(item["hours"] for item in conceded_rows)),
        ),
    }


def _headline(
    rows: Sequence[Mapping[str, Any]],
    basis: str,
    capacity: float,
    required: Optional[float],
    lost_total: float,
    conceded_hours: float = 0.0,
) -> str:
    if not rows:
        return "Nothing left to schedule."
    first = rows[0]
    lead = ", ".join(
        f"{item['account_name']} {item['hours']:g}h" for item in (first.get("sessions") or [])[:3]
    )
    opening = f"Week of {first['week_start']}: {lead}." if lead else f"Week of {first['week_start']}."
    # Conceded hours are always stated next to the loss. Excluding an account
    # from the plan makes this number look better, and a headline that quietly
    # banked that improvement would turn conceding into a way to hide a loss.
    conceded = f" {conceded_hours:g}h conceded and excluded from this plan." if conceded_hours > 0 else ""
    if basis == "required" and lost_total <= 0:
        return f"{opening} At {capacity:g}h/week nothing else expires unused.{conceded}" if conceded \
            else f"{opening} At {capacity:g}h/week nothing expires unused."
    tail = f" {lost_total:g}h expire unused overall." if lost_total > 0 else " Nothing else expires unused."
    if required and abs(capacity - required) > 0.005:
        return f"{opening} This is {capacity:g}h/week against {required:g}h/week needed.{tail}{conceded}"
    return f"{opening}{tail}{conceded}"
