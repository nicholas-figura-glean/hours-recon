"""Who actually delivers the hours.

The burn-down states a weekly requirement as if one person had to satisfy it.
On this portfolio the requester delivered roughly a fifth of the hours; the rest
came from eleven other people. A requirement of 8.27 h/week reads as impossible
for one calendar and entirely reasonable as "about two hours of mine plus
brokering the rest", so the difference between those two readings decides
whether the number gets acted on or ignored.

This module reports the delivery mix from logged time. Three honesty rules shape
it:

* Shares are historical, never commitments. A person's hours here are what they
  logged against these packages, not their capacity or their availability.
* Absence is not unavailability. Someone missing from an account has not
  declined to help; they were simply never booked.
* The implied personal share is an extrapolation of the observed mix and is
  labelled as one, because a mix measured over months says nothing certain about
  next week.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Mapping, MutableMapping, Optional, Sequence

from .dates import parse_date

#: A deliverer seen within this many days is treated as currently engaged. Eight
#: weeks matches the default observed-pace window in ``projection``, so "active"
#: here and "observed pace" there describe the same stretch of time.
ACTIVE_WINDOW_DAYS = 56


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _entry_hours(entry: Mapping[str, Any]) -> float:
    if entry.get("hours") is not None:
        return _float(entry.get("hours"))
    return _float(entry.get("minutes")) / 60.0


def _counted(entries: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """Every entry the reconciler counted as consumption.

    Deliberately unfiltered. Two flags look like they should exclude an entry and
    must not:

    * ``excluded`` is a governance annotation from the remediation store. Approved
      exclusions do not reduce ``billed_hours``, and it is set later in the report
      pipeline than this module runs, so filtering on it would both disagree with
      the headline total and depend on attach order.
    * ``billable`` is unreliable as intent: several categories are named
      "(Non-Billable)" while carrying ``billable: true``.

    Attribution therefore uses the same basis as the reported hours, and the
    flagged and excluded portions are reported separately as a caveat.
    """
    return list(entries or [])


def _quality_hours(entries: Sequence[Mapping[str, Any]]) -> Dict[str, float]:
    """Hours carrying a data-quality caveat, so attribution can admit doubt."""
    excluded = sum(_entry_hours(e) for e in entries or [] if e.get("excluded"))
    flagged = sum(
        _entry_hours(e) for e in entries or []
        if not e.get("excluded") and (e.get("quality_signals") or [])
    )
    return {"excluded_hours": round(excluded, 2), "flagged_hours": round(flagged, 2)}


def display_name(email: str) -> str:
    """Readable name from an email local part.

    Rocketlane returns ``user_name: null`` on every entry in this portfolio, so
    the email is the only name available. Deriving it here keeps that fallback in
    one place instead of scattered through the UI.
    """
    local = str(email or "").split("@")[0]
    if not local:
        return "Unknown"
    parts = [piece for piece in local.replace("_", ".").split(".") if piece]
    return " ".join(piece[:1].upper() + piece[1:] for piece in parts) or local


def _person_rows(
    buckets: Mapping[str, Dict[str, Any]],
    total_hours: float,
    as_of: date,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for email, bucket in buckets.items():
        last = bucket["last"]
        days_since = (as_of - last).days if last else None
        rows.append({
            "email": email,
            "name": display_name(email),
            "hours": round(bucket["hours"], 2),
            "share_pct": round(bucket["hours"] / total_hours * 100, 1) if total_hours else 0.0,
            "entry_count": bucket["entries"],
            "last_delivered_on": last.isoformat() if last else None,
            "days_since_last": days_since,
            "active": days_since is not None and days_since <= ACTIVE_WINDOW_DAYS,
            "recent_hours": round(bucket["recent"], 2),
            "account_count": len(bucket["accounts"]),
            "accounts": sorted(
                ({"account_id": aid, "account_name": name, "hours": round(hours, 2)}
                 for aid, (name, hours) in bucket["accounts"].items()),
                key=lambda item: (-item["hours"], item["account_name"]),
            ),
        })
    rows.sort(key=lambda item: (-item["hours"], item["name"]))
    return rows


def account_delivery(
    account: Mapping[str, Any],
    *,
    as_of: date,
    self_email: str = "",
) -> Dict[str, Any]:
    """Who has delivered on this account, and whether the AIOM is among them.

    ``no_self_delivery`` is the useful flag: an account with hours at risk and no
    AIOM time logged is not behind on scheduling, it has never been worked.
    """
    counted = _counted(account.get("entries") or [])
    buckets: Dict[str, Dict[str, Any]] = {}
    for entry in counted:
        email = str(entry.get("user_email") or "").strip().lower() or "(unknown)"
        bucket = buckets.setdefault(email, {"hours": 0.0, "entries": 0, "recent": 0.0, "last": None, "accounts": {}})
        hours = _entry_hours(entry)
        bucket["hours"] += hours
        bucket["entries"] += 1
        try:
            when = parse_date(entry.get("date"))
        except (TypeError, ValueError):
            when = None
        if when:
            if bucket["last"] is None or when > bucket["last"]:
                bucket["last"] = when
            if (as_of - when).days <= ACTIVE_WINDOW_DAYS:
                bucket["recent"] += hours

    total = round(sum(bucket["hours"] for bucket in buckets.values()), 2)
    people = _person_rows(buckets, total, as_of)
    self_hours = round(sum(p["hours"] for p in people if p["email"] == self_email), 2)
    return {
        "available": bool(people),
        "total_hours": total,
        "people": people,
        "distinct_people": len(people),
        "self_hours": self_hours,
        "self_share_pct": round(self_hours / total * 100, 1) if total else 0.0,
        "brokered_hours": round(total - self_hours, 2),
        # An at-risk account nobody from the AIOM side has touched is a
        # different problem from one that is merely behind pace.
        "no_self_delivery": bool(people) and self_hours <= 0,
        "primary_deliverer": people[0]["name"] if people else None,
        **_quality_hours(counted),
    }


def build_delivery(
    report: Mapping[str, Any],
    *,
    as_of: Optional[date] = None,
    self_email: str = "",
) -> Dict[str, Any]:
    """Portfolio-wide delivery mix, plus what it implies for the requirement."""
    meta = report.get("meta") or {}
    if as_of is None:
        try:
            as_of = parse_date(meta.get("as_of"))
        except (TypeError, ValueError):
            as_of = date.today()
    if not self_email:
        self_email = str(((meta.get("requester") or {}).get("email")) or "").strip().lower()

    buckets: Dict[str, Dict[str, Any]] = {}
    all_entries: List[Mapping[str, Any]] = []
    for account in report.get("accounts") or []:
        account_id = str(account.get("id") or "")
        account_name = str(account.get("name") or "")
        for entry in _counted(account.get("entries") or []):
            all_entries.append(entry)
            email = str(entry.get("user_email") or "").strip().lower() or "(unknown)"
            bucket = buckets.setdefault(email, {"hours": 0.0, "entries": 0, "recent": 0.0, "last": None, "accounts": {}})
            hours = _entry_hours(entry)
            bucket["hours"] += hours
            bucket["entries"] += 1
            name, existing = bucket["accounts"].get(account_id, (account_name, 0.0))
            bucket["accounts"][account_id] = (name, existing + hours)
            try:
                when = parse_date(entry.get("date"))
            except (TypeError, ValueError):
                when = None
            if when:
                if bucket["last"] is None or when > bucket["last"]:
                    bucket["last"] = when
                if (as_of - when).days <= ACTIVE_WINDOW_DAYS:
                    bucket["recent"] += hours

    total = round(sum(bucket["hours"] for bucket in buckets.values()), 2)
    people = _person_rows(buckets, total, as_of)
    self_hours = round(sum(p["hours"] for p in people if p["email"] == self_email), 2)
    self_share = self_hours / total if total else 0.0
    active = [p for p in people if p["active"]]

    portfolio = ((report.get("projection") or {}).get("portfolio") or {})
    required = portfolio.get("required_weekly_hours")
    implied_self = round(_float(required) * self_share, 2) if required else None

    return {
        "available": bool(people),
        "as_of": as_of.isoformat(),
        "active_window_days": ACTIVE_WINDOW_DAYS,
        "total_hours": total,
        "people": people,
        "distinct_people": len(people),
        "active_people": len(active),
        "self_email": self_email,
        "self_name": display_name(self_email) if self_email else None,
        "self_hours": self_hours,
        "self_share_pct": round(self_share * 100, 1),
        "brokered_hours": round(total - self_hours, 2),
        "brokered_share_pct": round((1 - self_share) * 100, 1) if total else 0.0,
        "required_weekly_hours": required,
        # The reframe that makes the requirement actionable. Explicitly an
        # extrapolation of the observed mix, not a forecast or an allocation.
        "implied_self_weekly_hours": implied_self,
        "implied_basis": (
            "Historical mix only: the observed split of delivered hours applied to the pooled "
            "weekly requirement. It is not a forecast, an allocation, or anyone's commitment."
        ),
        **_quality_hours(all_entries),
        "headline": _headline(total, self_hours, self_share, len(people), required, implied_self),
    }


def _headline(
    total: float,
    self_hours: float,
    self_share: float,
    people: int,
    required: Optional[float],
    implied_self: Optional[float],
) -> str:
    if not total:
        return "No delivered hours to attribute yet."
    lead = (
        f"You delivered {self_hours:g}h of {total:g}h ({self_share * 100:.0f}%); "
        f"{people - 1} other {'person' if people == 2 else 'people'} delivered the rest."
    )
    if required and implied_self is not None:
        return (
            f"{lead} At that mix, the {required:g}h/week requirement is about "
            f"{implied_self:g}h/week of your own time plus brokering."
        )
    return lead


def attach_delivery(
    report: MutableMapping[str, Any],
    *,
    as_of: Optional[date] = None,
    self_email: str = "",
) -> MutableMapping[str, Any]:
    """Attach the delivery mix in place, per account and pooled.

    Read-only with respect to reconciled hours: it re-reads the same entries the
    reconciler already counted and never adjusts a total.
    """
    summary = build_delivery(report, as_of=as_of, self_email=self_email)
    try:
        basis = parse_date(summary["as_of"])
    except (TypeError, ValueError):
        basis = date.today()
    for account in report.get("accounts") or []:
        account["delivery"] = account_delivery(account, as_of=basis, self_email=summary["self_email"])
    report["delivery"] = summary
    metrics = report.setdefault("metrics", {})
    metrics["delivery_distinct_people"] = summary["distinct_people"]
    metrics["delivery_self_share_pct"] = summary["self_share_pct"]
    metrics["delivery_implied_self_weekly_hours"] = summary["implied_self_weekly_hours"]
    metrics["delivery_accounts_without_self_hours"] = sum(
        1 for account in report.get("accounts") or []
        if (account.get("delivery") or {}).get("no_self_delivery")
    )
    return report
