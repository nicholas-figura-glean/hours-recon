"""Map remaining package hours onto the named Adoption OS activities.

The burn-down says how many hours are left. It cannot say what those hours are
supposed to buy, so an account with 43 unspent hours looks the same whether the
adoption programme never started or is simply back-loaded.

This module closes that gap by comparing delivered time against the published
Adoption OS hour shape for the package size, then naming the activities sitting
in the phases that are behind. The hour allocations and activity names come from
``config/adoption_os_catalog.json`` and are transcribed from Glean's own scoping
deck; nothing here invents a number.

Two deliberate boundaries:

* The recommended shape is a *recommendation*. Every source slide says hours can
  be realigned to client priorities, so this module reports gaps and never
  claims an entitlement.
* SA-delivered technical work consumes package hours but is not part of the AIOM
  motion. It is reported beside the template rather than inside it, because
  crediting it to an AIOM phase would hide that the enablement budget was spent
  on something else.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CATALOG_PATH = ROOT / "config" / "adoption_os_catalog.json"

_CACHE: Dict[str, Any] = {}


def load_catalog(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load and validate the catalog, caching by resolved path and mtime."""
    target = Path(path) if path else DEFAULT_CATALOG_PATH
    try:
        stamp = target.stat().st_mtime_ns
    except OSError:
        return {}
    key = f"{target}:{stamp}"
    if key not in _CACHE:
        _CACHE.clear()
        _CACHE[key] = _validate(json.loads(target.read_text(encoding="utf-8")))
    return _CACHE[key]


def _validate(catalog: Mapping[str, Any]) -> Dict[str, Any]:
    """Reject a catalog that would silently produce wrong phase totals."""
    phases = {str(item["id"]) for item in catalog.get("phases") or []}
    if not phases:
        raise ValueError("adoption catalog defines no phases")
    for template in catalog.get("templates") or []:
        unknown = set(template.get("allocations") or {}) - phases
        if unknown:
            raise ValueError(
                f"template {template.get('package_hours')} allocates unknown phases: {sorted(unknown)}"
            )
    unknown_mapped = set((catalog.get("category_phase_map") or {}).values()) - phases
    if unknown_mapped:
        raise ValueError(f"category_phase_map targets unknown phases: {sorted(unknown_mapped)}")
    return dict(catalog)


def phase_order(catalog: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return sorted((catalog.get("phases") or []), key=lambda item: int(item.get("order") or 0))


def select_template(catalog: Mapping[str, Any], sold_hours: float) -> Optional[Dict[str, Any]]:
    """Pick the published shape for this package size.

    Exact sizes are used verbatim. Anything else (a 300-hour Strategic package, a
    partial package, a multi-package account) is scaled from the nearest
    published size and flagged, because inventing a new shape would be presenting
    a local guess as company guidance.
    """
    templates = sorted((catalog.get("templates") or []), key=lambda item: float(item.get("package_hours") or 0))
    if not templates or sold_hours <= 0:
        return None
    for template in templates:
        if abs(float(template["package_hours"]) - sold_hours) < 0.01:
            return {**template, "basis": "published", "scale_factor": 1.0}
    nearest = min(templates, key=lambda item: abs(float(item["package_hours"]) - sold_hours))
    published = float(nearest["package_hours"])
    factor = sold_hours / published if published else 1.0
    return {
        **nearest,
        "allocations": {key: round(value * factor, 2) for key, value in (nearest.get("allocations") or {}).items()},
        "basis": "scaled",
        "scale_factor": round(factor, 4),
        "scaled_from_package_hours": published,
    }


def _counted_entries(entries: Iterable[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """Every entry the reconciler counted as consumption.

    Deliberately unfiltered, so phase totals reconcile with the reported billed
    hours. Two flags look like they should exclude an entry and must not:

    * ``excluded`` is a governance annotation. An approved exclusion does not
      reduce ``billed_hours``, and it is attached later in the report pipeline
      than this module runs, so filtering on it would disagree with the headline
      and depend on attach order.
    * ``billable`` is unreliable as intent: several categories are named
      "(Non-Billable)" while carrying ``billable: true``.

    Hours carrying a quality caveat are reported separately instead.
    """
    return list(entries or [])


def _quality_hours(entries: Iterable[Mapping[str, Any]]) -> Dict[str, float]:
    rows = list(entries or [])
    excluded = sum(_hours(item) for item in rows if item.get("excluded"))
    flagged = sum(
        _hours(item) for item in rows
        if not item.get("excluded") and (item.get("quality_signals") or [])
    )
    return {"excluded_hours": round(excluded, 2), "flagged_hours": round(flagged, 2)}


def _hours(entry: Mapping[str, Any]) -> float:
    if entry.get("hours") is not None:
        try:
            return float(entry.get("hours"))
        except (TypeError, ValueError):
            return 0.0
    try:
        return float(entry.get("minutes") or 0) / 60.0
    except (TypeError, ValueError):
        return 0.0


def _mix(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Split delivered time into programme, overhead, and outside-template work.

    The guardrail for the burn-down. Landing hours is easy if the hours go into
    meetings, and a dashboard that only counts hours delivered would score that
    as a win. The comparison is against the template's own overhead budget rather
    than any opinion of mine: the scoping deck allocates roughly a tenth of a
    package to "Meetings & Ad Hoc Support", so anything far above that is
    overspending by the source's own standard.
    """
    overhead = next((row for row in rows if row["phase_id"] == "meetings_ad_hoc"), None)
    external = next((row for row in rows if row["phase_id"] == "sa_technical"), None)
    programme_rows = [row for row in rows if row["phase_id"] not in {"meetings_ad_hoc", "sa_technical"}]

    delivered_total = sum(row["delivered_hours"] for row in rows)
    recommended_total = sum(row["recommended_hours"] for row in rows)
    overhead_hours = overhead["delivered_hours"] if overhead else 0.0
    overhead_budget = overhead["recommended_hours"] if overhead else 0.0

    share = (overhead_hours / delivered_total * 100) if delivered_total else 0.0
    budget_share = (overhead_budget / recommended_total * 100) if recommended_total else 0.0
    return {
        "attributed_hours": round(delivered_total, 2),
        "programme_hours": round(sum(row["delivered_hours"] for row in programme_rows), 2),
        "overhead_hours": round(overhead_hours, 2),
        "external_hours": round(external["delivered_hours"], 2) if external else 0.0,
        "overhead_share_pct": round(share, 1),
        "recommended_overhead_share_pct": round(budget_share, 1),
        # None when there is nothing to compare against, so the UI can stay quiet
        # rather than printing a ratio derived from zero.
        "overhead_ratio": round(share / budget_share, 1) if budget_share and delivered_total else None,
        "over_budget": bool(budget_share and share > budget_share),
    }


def analyze_account(
    account: Mapping[str, Any],
    *,
    catalog: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Compare delivered time against the recommended shape for this account."""
    catalog = catalog if catalog is not None else load_catalog()
    if not catalog:
        return {"available": False, "reason": "no_catalog"}

    packages = list(account.get("packages") or [])
    sold = round(sum(float(item.get("sold_hours") or 0) for item in packages), 2)
    remaining = round(sum(float(item.get("remaining_hours") or 0) for item in packages), 2)
    template = select_template(catalog, sold)
    if not template:
        return {"available": False, "reason": "no_package_hours", "sold_hours": sold}

    mapping = catalog.get("category_phase_map") or {}
    phases = phase_order(catalog)
    delivered: Dict[str, float] = {item["id"]: 0.0 for item in phases}
    unmapped: Dict[str, float] = {}
    counted = _counted_entries(account.get("entries"))
    for entry in counted:
        hours = _hours(entry)
        category = str(entry.get("category") or "").strip()
        phase = mapping.get(category)
        if phase:
            delivered[phase] += hours
        else:
            unmapped[category or "(uncategorised)"] = round(unmapped.get(category or "(uncategorised)", 0.0) + hours, 2)

    allocations = template.get("allocations") or {}
    activities = template.get("activities") or {}
    rows: List[Dict[str, Any]] = []
    for phase in phases:
        pid = phase["id"]
        recommended = round(float(allocations.get(pid) or 0.0), 2)
        done = round(delivered.get(pid, 0.0), 2)
        rows.append({
            "phase_id": pid,
            "phase": phase["name"],
            "order": int(phase.get("order") or 0),
            "in_aiom_template": bool(phase.get("in_aiom_template")),
            "recommended_hours": recommended,
            "delivered_hours": done,
            "gap_hours": round(max(0.0, recommended - done), 2),
            "overspend_hours": round(max(0.0, done - recommended), 2),
            "activities": list(activities.get(pid) or []),
        })

    plan = _fit_remaining(rows, remaining)
    template_delivered = round(sum(r["delivered_hours"] for r in rows if r["in_aiom_template"]), 2)
    off_template = [r for r in rows if not r["in_aiom_template"] and r["delivered_hours"] > 0]

    return {
        "available": True,
        "sold_hours": sold,
        "remaining_hours": remaining,
        "template": {
            "package_hours": float(template["package_hours"]),
            "label": str(template.get("label") or ""),
            "basis": template["basis"],
            "scale_factor": template.get("scale_factor"),
            "scaled_from_package_hours": template.get("scaled_from_package_hours"),
            "business_unit_target": template.get("business_unit_target"),
            "multi_package": len(packages) > 1,
        },
        "phases": rows,
        "plan": plan,
        "delivered_in_template_hours": template_delivered,
        "off_template_hours": round(sum(r["delivered_hours"] for r in off_template), 2),
        "off_template_phases": [
            {"phase": r["phase"], "phase_id": r["phase_id"], "delivered_hours": r["delivered_hours"]}
            for r in off_template
        ],
        "unmapped_categories": [
            {"category": name, "hours": hours}
            for name, hours in sorted(unmapped.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "unmapped_hours": round(sum(unmapped.values()), 2),
        "mix": _mix(rows),
        **_quality_hours(counted),
        "headline": _headline(rows, plan, remaining),
        "provenance": (catalog.get("provenance") or {}).get("hour_allocations", {}),
    }


def _fit_remaining(rows: Sequence[Mapping[str, Any]], remaining: float) -> Dict[str, Any]:
    """Spend the remaining hours on the earliest under-served phases first.

    Adoption OS is sequential: a business-unit workshop before a success plan
    exists is theatre. So gaps are filled in phase order rather than by size,
    and anything left over after the recommended shape is satisfied is reported
    as surplus instead of being padded onto the last phase.
    """
    budget = round(max(0.0, remaining), 2)
    allocated: List[Dict[str, Any]] = []
    for row in sorted(rows, key=lambda item: item["order"]):
        if budget <= 0:
            break
        if not row["in_aiom_template"] or row["gap_hours"] <= 0:
            continue
        take = round(min(budget, row["gap_hours"]), 2)
        if take <= 0:
            continue
        budget = round(budget - take, 2)
        allocated.append({
            "phase_id": row["phase_id"],
            "phase": row["phase"],
            "hours": take,
            "covers_gap": take >= row["gap_hours"] - 0.001,
            "gap_hours": row["gap_hours"],
            "activities": list(row["activities"]),
        })
    total_gap = round(sum(r["gap_hours"] for r in rows if r["in_aiom_template"]), 2)
    return {
        "sessions": allocated,
        "planned_hours": round(sum(item["hours"] for item in allocated), 2),
        "surplus_hours": budget,
        "unfunded_gap_hours": round(max(0.0, total_gap - sum(item["hours"] for item in allocated)), 2),
        "template_gap_hours": total_gap,
    }


def _headline(rows: Sequence[Mapping[str, Any]], plan: Mapping[str, Any], remaining: float) -> str:
    if remaining <= 0:
        return "No hours left to spend against the Adoption OS shape."
    sessions = plan.get("sessions") or []
    if not sessions:
        overspent = [r for r in rows if r["in_aiom_template"] and r["overspend_hours"] > 0]
        if overspent:
            return (
                f"{remaining:g}h left, but every recommended phase is already met or exceeded "
                f"\u2014 heaviest over-delivery is {overspent[0]['phase']}."
            )
        return f"{remaining:g}h left with no recommended phase behind."
    lead = sessions[0]
    tail = f" then {sessions[1]['phase']}" if len(sessions) > 1 else ""
    surplus = plan.get("surplus_hours") or 0
    extra = f" {surplus:g}h beyond the recommended shape." if surplus > 0 else ""
    return (
        f"{remaining:g}h left. The recommended shape is short {plan['template_gap_hours']:g}h, "
        f"starting with {lead['phase']} ({lead['gap_hours']:g}h){tail}.{extra}"
    )


def attach_catalog(report: Dict[str, Any], *, catalog: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Attach per-account catalog analysis and portfolio-level phase rollups."""
    catalog = catalog if catalog is not None else load_catalog()
    if not catalog:
        return report
    accounts = report.get("accounts") or []
    rollup: Dict[str, Dict[str, float]] = {}
    for account in accounts:
        analysis = analyze_account(account, catalog=catalog)
        account["catalog"] = analysis
        if not analysis.get("available"):
            continue
        for row in analysis["phases"]:
            bucket = rollup.setdefault(row["phase_id"], {
                "recommended_hours": 0.0, "delivered_hours": 0.0, "gap_hours": 0.0, "overspend_hours": 0.0,
            })
            for field in bucket:
                bucket[field] += row[field]

    names = {item["id"]: item["name"] for item in phase_order(catalog)}
    orders = {item["id"]: int(item.get("order") or 0) for item in phase_order(catalog)}
    portfolio = [
        {
            "phase_id": pid,
            "phase": names.get(pid, pid),
            "order": orders.get(pid, 0),
            **{key: round(value, 2) for key, value in values.items()},
        }
        for pid, values in rollup.items()
    ]
    portfolio.sort(key=lambda item: item["order"])
    report["catalog"] = {
        "available": bool(portfolio),
        "phases": portfolio,
        "mix": _mix(portfolio),
        "accounts_analyzed": sum(1 for a in accounts if (a.get("catalog") or {}).get("available")),
        "unmapped_hours": round(sum((a.get("catalog") or {}).get("unmapped_hours") or 0 for a in accounts), 2),
        "off_template_hours": round(sum((a.get("catalog") or {}).get("off_template_hours") or 0 for a in accounts), 2),
        "provenance": (catalog.get("provenance") or {}).get("hour_allocations", {}),
    }
    metrics = report.setdefault("metrics", {})
    metrics["catalog_template_gap_hours"] = round(
        sum(((a.get("catalog") or {}).get("plan") or {}).get("template_gap_hours") or 0 for a in accounts), 2
    )
    metrics["catalog_off_template_hours"] = report["catalog"]["off_template_hours"]
    metrics["catalog_unmapped_hours"] = report["catalog"]["unmapped_hours"]
    metrics["catalog_overhead_share_pct"] = report["catalog"]["mix"]["overhead_share_pct"]
    metrics["catalog_recommended_overhead_share_pct"] = report["catalog"]["mix"]["recommended_overhead_share_pct"]
    return report
