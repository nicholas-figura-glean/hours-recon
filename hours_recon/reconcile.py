"""Deterministic reconciliation, FIFO allocation, risk, and weekly compliance."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Tuple

from .consumption import attach_consumption
from .dates import monday_of, parse_date
from .evidence import attach_governance
from .inference import infer_packages
from .matching import match_projects_with_evidence

RISK_ORDER = {"overage": 0, "expired": 1, "critical": 2, "high": 3, "medium": 4, "healthy": 5, "exhausted": 6, "none": 7}


def _d(value: Any) -> Decimal:
    return Decimal(str(value or 0))


def _hours(entry: Mapping[str, Any]) -> Decimal:
    if entry.get("hours") is not None:
        return _d(entry["hours"])
    return _d(entry.get("minutes")) / Decimal("60")


def _requester_identity(salesforce: Mapping[str, Any], rocketlane: Mapping[str, Any]) -> Tuple[set, set]:
    """Collect every known email and Rocketlane user id for the requesting AIOM.

    Salesforce and Rocketlane frequently identify the same person with different
    email addresses, so time-entry attribution must match on any known identity
    (preferring the stable Rocketlane user id) rather than the Salesforce login
    email alone.
    """
    emails: set = set()
    user_ids: set = set()
    sf_requester = salesforce.get("requester") or {}
    if sf_requester.get("email"):
        emails.add(str(sf_requester["email"]).strip().lower())
    rl_requester = rocketlane.get("requester") or {}
    for key in ("email", "emailId", "user_email"):
        value = rl_requester.get(key)
        if value:
            emails.add(str(value).strip().lower())
    for key in ("user_id", "userId", "id"):
        value = rl_requester.get(key)
        if value not in (None, ""):
            user_ids.add(str(value))
    return emails, user_ids


def _entry_is_requester(entry: Mapping[str, Any], emails: set, user_ids: set) -> bool:
    user_id = entry.get("user_id")
    if user_id not in (None, "") and str(user_id) in user_ids:
        return True
    email = str(entry.get("user_email") or "").strip().lower()
    return bool(email) and email in emails


def _round(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01")))


def package_risk(remaining: Decimal, expiration: date, as_of: date) -> Tuple[str, int]:
    days = (expiration - as_of).days
    if remaining <= 0:
        return "exhausted", days
    if days < 0:
        return "expired", days
    if days <= 30:
        return "critical", days
    if days <= 60:
        return "high", days
    if days <= 90:
        return "medium", days
    return "healthy", days


def reconcile(
    salesforce: Mapping[str, Any],
    rocketlane: Mapping[str, Any],
    *,
    package_config: Mapping[str, Any],
    account_aliases: Mapping[str, Any],
    as_of: Optional[date] = None,
    mode: str = "live",
    governance_mode: str = "observe_only",
    time_entry_exclusions: Optional[Mapping[str, Mapping[str, Any]]] = None,
    hours_adjustments: Optional[Mapping[str, Mapping[str, Any]]] = None,
    source_coverage: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    report_date = as_of or date.today()
    requester = dict(salesforce.get("requester", {}))
    accounts = [dict(item) for item in salesforce.get("accounts", [])]
    opportunities = [dict(item) for item in salesforce.get("opportunities", [])]
    projects = [dict(item) for item in rocketlane.get("projects", [])]
    billable_entries = [dict(item) for item in rocketlane.get("entries", []) if item.get("billable", True)]
    dated_entries = [item for item in billable_entries if item.get("date")]
    entries = [item for item in dated_entries if parse_date(item["date"]) <= report_date]
    future_entry_count = len(dated_entries) - len(entries)
    undated_entry_count = len(billable_entries) - len(dated_entries)

    project_map, match_exceptions, project_match_evidence = match_projects_with_evidence(
        accounts, projects, account_aliases, opportunities=opportunities
    )
    exceptions: List[Dict[str, Any]] = list(match_exceptions)
    if future_entry_count:
        exceptions.append({
            "type": "future_entries_excluded",
            "message": f"{future_entry_count} future-dated billable time entries were excluded from this as-of report.",
            "count": future_entry_count,
        })
    if undated_entry_count:
        exceptions.append({
            "type": "undated_entries_excluded",
            "message": f"{undated_entry_count} billable time entries had no usable date and were excluded from this as-of report.",
            "count": undated_entry_count,
        })
    account_results: Dict[str, Dict[str, Any]] = {}
    for account in accounts:
        account_id = str(account["id"])
        result = dict(account)
        result.update({
            "id": account_id,
            "name": account["name"],
            "packages": [],
            "projects": [],
            "entries": [],
            "allocations": [],
            "package_exceptions": [],
        })
        account_results[account_id] = result

    for project in projects:
        project_id = str(project.get("id", ""))
        account_id = project_map.get(project_id)
        if account_id in account_results:
            project["match_evidence"] = dict(project_match_evidence.get(project_id, {}))
            account_results[account_id]["projects"].append(project)

    for opportunity in opportunities:
        account_id = str(opportunity.get("account_id", ""))
        if account_id not in account_results:
            continue
        packages, package_exceptions = infer_packages(opportunity, package_config)
        account_results[account_id]["packages"].extend(packages)
        account_results[account_id]["package_exceptions"].extend(package_exceptions)
        exceptions.extend(package_exceptions)

    unmatched_entry_count = 0
    for entry in entries:
        project_id = str(entry.get("project_id", ""))
        account_id = project_map.get(project_id)
        if account_id in account_results:
            account_results[account_id]["entries"].append(entry)
        else:
            unmatched_entry_count += 1
    if unmatched_entry_count:
        exceptions.append({
            "type": "unmatched_entries_excluded",
            "message": f"{unmatched_entry_count} loaded time entries belonged to unmatched projects and were excluded.",
            "count": unmatched_entry_count,
        })

    current_week = monday_of(report_date)
    previous_week = current_week - timedelta(days=7)
    requester_emails, requester_ids = _requester_identity(salesforce, rocketlane)

    for account in account_results.values():
        adjustment = (hours_adjustments or {}).get(str(account.get("id")))
        _allocate_account(account, report_date, hours_adjustment=adjustment)
        if account.get("pre_entitlement_hours", 0) > 0:
            exceptions.append({
                "type": "pre_entitlement_activity",
                "account_id": account["id"],
                "account_name": account["name"],
                "hours": account["pre_entitlement_hours"],
                "count": account["pre_entitlement_entry_count"],
                "message": (
                    f"{account['pre_entitlement_hours']} billable hours across "
                    f"{account['pre_entitlement_entry_count']} entries occurred before their allocated package closed. "
                    "They consume sold capacity but are retained as a timing warning."
                ),
            })
        if account.get("unapplied_correction_hours", 0) > 0:
            exceptions.append({
                "type": "unapplied_negative_correction",
                "account_id": account["id"],
                "account_name": account["name"],
                "message": f"{account['unapplied_correction_hours']} correction hours exceeded prior allocated usage and need review.",
            })
        if account.get("unapplied_hours_adjustment", 0) > 0:
            exceptions.append({
                "type": "hours_adjustment_exceeds_source_remaining",
                "account_id": account["id"],
                "account_name": account["name"],
                "message": (
                    f"{account['unapplied_hours_adjustment']}h of the saved outstanding-hours "
                    "correction now exceeds the source balance. Review or clear the correction."
                ),
            })
        account_entries = account["entries"]
        for entry in account_entries:
            entry["hours"] = _round(_hours(entry))
        current_entries = [item for item in account_entries if current_week <= parse_date(item["date"]) <= report_date and _hours(item) > 0]
        previous_entries = [item for item in account_entries if previous_week <= parse_date(item["date"]) < current_week and _hours(item) > 0]
        account["weekly"] = {
            "current_week_start": current_week.isoformat(),
            "previous_week_start": previous_week.isoformat(),
            "account_active_current": bool(current_entries),
            "account_active_previous": bool(previous_entries),
            "aiom_active_current": any(_entry_is_requester(item, requester_emails, requester_ids) for item in current_entries),
            "aiom_active_previous": any(_entry_is_requester(item, requester_emails, requester_ids) for item in previous_entries),
        }
        account["project_count"] = len(account["projects"])
        account["entry_count"] = len(account_entries)
        account["risk"] = _account_risk(account)
        # An entitled account with no Rocketlane project reports zero billed
        # hours, which is indistinguishable from genuinely unused hours unless it
        # is surfaced. Only an explicit disposition makes the absence expected.
        exempt = {"none", "not_expected", "not_applicable", "ended"}
        disposition = str(account.get("entitlement_disposition") or "").strip().lower()
        if not account["projects"] and float(account.get("sold_hours", 0) or 0) > 0 and disposition not in exempt:
            exceptions.append({
                "type": "account_without_project",
                "account_id": account["id"],
                "account_name": account["name"],
                "sold_hours": account.get("sold_hours", 0),
                "message": (
                    f"{account['name']} holds {account.get('sold_hours', 0)} sold hours but matched no Rocketlane "
                    "project, so billed hours cannot be reconciled. Broaden the project search, add a cross-system "
                    "identifier, or record an explicit no-entitlement disposition."
                ),
            })

    ordered_accounts = sorted(account_results.values(), key=lambda item: (RISK_ORDER.get(item["risk"], 99), item["name"].lower()))
    metrics = _portfolio_metrics(ordered_accounts)
    metrics["unmatched_projects"] = sum(1 for item in exceptions if item.get("type") in {
        "unmatched_project", "account_collision", "customer_id_collision", "explicit_account_out_of_scope",
        "invalid_project_id", "project_id_collision",
    })
    metrics["unresolved_packages"] = sum(1 for item in exceptions if item.get("type") == "unresolved_package")
    metrics["accounts_missing_projects"] = sum(1 for item in exceptions if item.get("type") == "account_without_project")

    report = {
        "meta": {
            "as_of": report_date.isoformat(),
            "generated_at": report_date.isoformat(),
            "mode": mode,
            "requester": requester,
            "allocation_method": "FIFO by package expiration; pre-entitlement activity uses the earliest later package active by the report date",
            "expiration_rule": "Observe-only reported allocation remains Close date + 1 year; explicit service dates are scored as evidence for future governed enforcement. Expiration is inclusive.",
            "risk_thresholds": {"critical_days": 30, "high_days": 60, "medium_days": 90},
        },
        "metrics": metrics,
        "risk_distribution": _risk_distribution(ordered_accounts),
        "accounts": ordered_accounts,
        "exceptions": sorted(exceptions, key=lambda item: (item.get("type", ""), item.get("account_name") or item.get("rocketlane_customer") or "")),
    }
    attach_attention(report)
    # Percentages are derived from the hours above, never used to compute them,
    # so allocation and every existing metric stay byte-identical.
    attach_consumption(report)
    return attach_governance(
        report,
        project_match_evidence=project_match_evidence,
        mode=governance_mode,
        source_coverage=source_coverage,
        # Exclusions suppress data-quality flagging only. They are applied after all
        # hours math above, so billed/sold totals are byte-identical either way.
        time_entry_exclusions=time_entry_exclusions,
    )


def attach_attention(report: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """Derive the act-on-these list and its headline figures.

    Kept separate and idempotent so a report cached by an earlier build gains
    these fields on load instead of silently rendering an empty hero.
    """
    accounts = list(report.get("accounts", []))
    metrics = report.setdefault("metrics", {})
    attention = _attention_items(accounts)
    at_risk_accounts = [item for item in accounts if float(item.get("at_risk_hours", 0) or 0) > 0]
    soonest = min(
        (found for found in (_soonest_expiration(item) for item in at_risk_accounts) if found is not None),
        default=None,
    )
    metrics["at_risk_account_count"] = len(at_risk_accounts)
    metrics["overage_account_count"] = sum(1 for item in accounts if float(item.get("overage_hours", 0) or 0) > 0)
    metrics["attention_account_count"] = len({item["account_id"] for item in attention})
    metrics["soonest_expiration_days"] = soonest[0] if soonest else None
    metrics["soonest_expiration_date"] = soonest[1] if soonest else None
    report["attention"] = attention
    return report


def _allocate_account(
    account: MutableMapping[str, Any],
    as_of: date,
    *,
    hours_adjustment: Optional[Mapping[str, Any]] = None,
) -> None:
    packages = sorted(
        account["packages"],
        key=lambda item: (item["expiration_date"], item["close_date"], item["id"]),
    )
    balances: Dict[str, Decimal] = {item["id"]: _d(item["sold_hours"]) for item in packages}
    consumed: Dict[str, Decimal] = {item["id"]: Decimal("0") for item in packages}
    overage = Decimal("0")
    pre_entitlement_hours = Decimal("0")
    pre_entitlement_entry_ids = set()
    allocations: List[Dict[str, Any]] = []

    entries = sorted(account["entries"], key=lambda item: (item.get("date", ""), str(item.get("id", ""))))
    for entry in entries:
        amount = _hours(entry)
        entry_date = parse_date(entry["date"])
        if amount > 0:
            remaining = amount
            for package in packages:
                if remaining <= 0:
                    break
                package_id = package["id"]
                if not (parse_date(package["close_date"]) <= entry_date <= parse_date(package["expiration_date"])):
                    continue
                applied = min(remaining, balances[package_id])
                if applied <= 0:
                    continue
                balances[package_id] -= applied
                consumed[package_id] += applied
                remaining -= applied
                allocations.append({"entry_id": str(entry.get("id", "")), "package_id": package_id, "hours": _round(applied)})
            # If no package was active on the entry date, allow historical
            # activity to consume the earliest later package that has actually
            # closed by the report date. This keeps overage tied to total
            # eligible sold capacity while preserving the timing issue.
            if remaining > 0:
                for package in packages:
                    if remaining <= 0:
                        break
                    package_id = package["id"]
                    close_date = parse_date(package["close_date"])
                    if not (entry_date < close_date <= as_of):
                        continue
                    applied = min(remaining, balances[package_id])
                    if applied <= 0:
                        continue
                    balances[package_id] -= applied
                    consumed[package_id] += applied
                    remaining -= applied
                    pre_entitlement_hours += applied
                    pre_entitlement_entry_ids.add(str(entry.get("id", "")))
                    entry["pre_entitlement_hours"] = _round(_d(entry.get("pre_entitlement_hours")) + applied)
                    allocations.append({
                        "entry_id": str(entry.get("id", "")),
                        "package_id": package_id,
                        "hours": _round(applied),
                        "reason": "Pre-entitlement activity allocated to earliest later package",
                        "pre_entitlement": True,
                    })
            if remaining > 0:
                overage += remaining
                allocations.append({"entry_id": str(entry.get("id", "")), "package_id": None, "hours": _round(remaining), "reason": "No eligible package capacity"})
        elif amount < 0:
            credit = -amount
            reduce_overage = min(credit, overage)
            overage -= reduce_overage
            credit -= reduce_overage
            for package in reversed(packages):
                if credit <= 0:
                    break
                package_id = package["id"]
                adjustment = min(credit, consumed[package_id])
                if adjustment <= 0:
                    continue
                consumed[package_id] -= adjustment
                balances[package_id] += adjustment
                credit -= adjustment
            allocations.append({"entry_id": str(entry.get("id", "")), "package_id": None, "hours": _round(amount), "reason": "Negative correction reversed latest consumption"})

    # Outstanding-hours corrections are not time entries: billed and consumed
    # remain source facts. Apply the saved delta only to active balances, nearest
    # expiration first, which is the same capacity a missing historical entry
    # would have consumed. Keep the unadjusted balance beside every corrected one
    # so the override is visible and reversible rather than a silent rewrite.
    source_balances = dict(balances)
    adjusted_by_package: Dict[str, Decimal] = {item["id"]: Decimal("0") for item in packages}
    requested_adjustment = max(_d((hours_adjustment or {}).get("adjustment_hours")), Decimal("0"))
    adjustment_left = requested_adjustment
    for package in packages:
        if adjustment_left <= 0:
            break
        package_id = package["id"]
        expiration = parse_date(package["expiration_date"])
        close_date = parse_date(package["close_date"])
        if expiration < as_of or close_date > as_of:
            continue
        applied = min(adjustment_left, balances[package_id])
        if applied <= 0:
            continue
        balances[package_id] -= applied
        adjusted_by_package[package_id] += applied
        adjustment_left -= applied

    sold = Decimal("0")
    used = Decimal("0")
    available = Decimal("0")
    source_available = Decimal("0")
    expired_unused = Decimal("0")
    at_risk = Decimal("0")
    future_entitlement = Decimal("0")
    unapplied_correction = Decimal("0")
    for package in packages:
        package_id = package["id"]
        package_remaining = balances[package_id]
        source_remaining = source_balances[package_id]
        expiration = parse_date(package["expiration_date"])
        risk, days = package_risk(package_remaining, expiration, as_of)
        package["consumed_hours"] = _round(consumed[package_id])
        package["effective_consumed_hours"] = _round(consumed[package_id] + adjusted_by_package[package_id])
        package["source_remaining_hours"] = _round(source_remaining)
        package["hours_adjustment"] = _round(adjusted_by_package[package_id])
        package["remaining_hours"] = _round(package_remaining)
        package["risk"] = risk
        package["days_to_expiration"] = days
        sold += _d(package["sold_hours"])
        used += consumed[package_id]
        close_date = parse_date(package["close_date"])
        if expiration < as_of:
            expired_unused += package_remaining
        elif close_date > as_of:
            future_entitlement += package_remaining
        else:
            source_available += source_remaining
            available += package_remaining
            if days <= 90:
                at_risk += package_remaining

    # A correction can exceed all previous overage and consumed capacity. Keep
    # that residual explicit so signed billed totals remain explainable.
    if entries:
        total_negative = sum((-_hours(item) for item in entries if _hours(item) < 0), Decimal("0"))
        # Allocation rows record the full correction; derive the residual from
        # net billed versus remaining capacity.
        positive = sum((_hours(item) for item in entries if _hours(item) > 0), Decimal("0"))
        net_capacity_usage = sum(consumed.values(), Decimal("0")) + overage
        unapplied_correction = max(total_negative - positive + net_capacity_usage, Decimal("0"))

    billed = sum((_hours(item) for item in account["entries"]), Decimal("0"))
    account["packages"] = packages
    account["allocations"] = allocations
    account["sold_hours"] = _round(sold)
    applied_adjustment = requested_adjustment - adjustment_left
    account["billed_hours"] = _round(billed)
    account["consumed_hours"] = _round(used)
    account["effective_consumed_hours"] = _round(used + applied_adjustment)
    account["source_remaining_hours"] = _round(source_available)
    account["remaining_hours"] = _round(available)
    account["hours_adjustment"] = _round(applied_adjustment)
    account["requested_hours_adjustment"] = _round(requested_adjustment)
    account["unapplied_hours_adjustment"] = _round(adjustment_left)
    account["hours_adjustment_detail"] = dict(hours_adjustment or {}) if requested_adjustment > 0 else None
    account["expired_unused_hours"] = _round(expired_unused)
    account["future_entitlement_hours"] = _round(future_entitlement)
    account["at_risk_hours"] = _round(at_risk)
    account["overage_hours"] = _round(max(overage, Decimal("0")))
    account["pre_entitlement_hours"] = _round(pre_entitlement_hours)
    account["pre_entitlement_entry_count"] = len(pre_entitlement_entry_ids)
    account["unapplied_correction_hours"] = _round(unapplied_correction)


def _account_risk(account: Mapping[str, Any]) -> str:
    if _d(account.get("overage_hours")) > 0:
        return "overage"
    package_risks = [item["risk"] for item in account.get("packages", []) if item["risk"] != "exhausted"]
    if not package_risks:
        return "none" if not account.get("packages") else "exhausted"
    return min(package_risks, key=lambda risk: RISK_ORDER.get(risk, 99))


def _portfolio_metrics(accounts: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    rows = list(accounts)
    sum_field = lambda field: round(sum(float(item.get(field, 0)) for item in rows), 2)
    return {
        "account_count": len(rows),
        "sold_hours": sum_field("sold_hours"),
        "billed_hours": sum_field("billed_hours"),
        "source_remaining_hours": sum_field("source_remaining_hours"),
        "remaining_hours": sum_field("remaining_hours"),
        "hours_adjustment": sum_field("hours_adjustment"),
        "unapplied_hours_adjustment": sum_field("unapplied_hours_adjustment"),
        "at_risk_hours": sum_field("at_risk_hours"),
        "expired_unused_hours": sum_field("expired_unused_hours"),
        "future_entitlement_hours": sum_field("future_entitlement_hours"),
        "overage_hours": sum_field("overage_hours"),
        "unapplied_correction_hours": sum_field("unapplied_correction_hours"),
        "weekly_account_gaps": sum(1 for item in rows if not item["weekly"]["account_active_current"]),
        "weekly_aiom_gaps": sum(1 for item in rows if not item["weekly"]["aiom_active_current"]),
    }


def _risk_distribution(accounts: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    rows = list(accounts)
    return [
        {"risk": risk, "accounts": sum(1 for item in rows if item["risk"] == risk), "remaining_hours": round(sum(float(item.get("remaining_hours", 0)) for item in rows if item["risk"] == risk), 2)}
        for risk in ["overage", "expired", "critical", "high", "medium", "healthy", "exhausted", "none"]
    ]


def _days_phrase(days: int) -> str:
    if days < 0:
        return f"{abs(days)} days ago"
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    return f"in {days} days"


def _soonest_expiration(account: Mapping[str, Any]) -> Optional[Tuple[int, str]]:
    """Days and date for the first package still holding usable hours."""
    candidates = [
        (int(item["days_to_expiration"]), str(item.get("expiration_date") or ""))
        for item in account.get("packages", [])
        if float(item.get("remaining_hours", 0) or 0) > 0 and item.get("days_to_expiration") is not None
    ]
    return min(candidates) if candidates else None


def _attention_items(accounts: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """The short list an AIOM should act on, in the order money is being lost.

    This is intentionally about hours and dates only. Evidence quality has its
    own section; mixing the two is what buried the actionable rows.
    """
    items: List[Dict[str, Any]] = []
    for account in accounts:
        account_id = str(account.get("id") or "")
        name = str(account.get("name") or account_id)
        overage = float(account.get("overage_hours", 0) or 0)
        expired = float(account.get("expired_unused_hours", 0) or 0)
        at_risk = float(account.get("at_risk_hours", 0) or 0)
        sold = float(account.get("sold_hours", 0) or 0)
        billed = float(account.get("billed_hours", 0) or 0)
        base = {"account_id": account_id, "account_name": name, "risk": account.get("risk")}
        if overage > 0:
            items.append({**base, "kind": "overage", "severity": 0, "hours": round(overage, 2), "days": None,
                          "headline": f"{round(overage, 2):g}h delivered beyond what was sold",
                          "action": "Confirm the overage and decide whether to bill, absorb, or expand."})
        if expired > 0:
            items.append({**base, "kind": "expired_unused", "severity": 0, "hours": round(expired, 2), "days": None,
                          "headline": f"{round(expired, 2):g}h expired without being used",
                          "action": "Review whether the entitlement can be extended or should be written off."})
        soonest = _soonest_expiration(account)
        if at_risk > 0 and soonest is not None:
            days, expiration = soonest
            if days <= 30:
                severity, kind = 0, "expiring_now"
            elif days <= 90:
                severity, kind = 2, "expiring_soon"
            else:
                severity, kind = None, None
            if severity is not None:
                items.append({**base, "kind": kind, "severity": severity, "hours": round(at_risk, 2), "days": days,
                              "expiration_date": expiration,
                              "headline": f"{round(at_risk, 2):g}h expires {_days_phrase(days)}",
                              "action": "Schedule the remaining hours or start a renewal conversation."})
        if billed > 0 and sold <= 0:
            items.append({**base, "kind": "usage_without_entitlement", "severity": 1, "hours": round(billed, 2), "days": None,
                          "headline": f"{round(billed, 2):g}h billed with no recognized entitlement",
                          "action": "Find the missing Salesforce entitlement or confirm this work is unfunded."})
    items.sort(key=lambda item: (item["severity"], -float(item["hours"]), str(item["account_name"]).lower()))
    return items
