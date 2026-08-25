"""Compact data-quality scorecard derived from governance and remediation state.

The remediation workspace is intentionally detailed. Summary views should not
reimplement its lifecycle rules in JavaScript, so this module collapses the
already-attached report into a small, deterministic set of headline metrics.
It never changes evidence, workstream state, or reconciled hours.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, Mapping


RESOLVED_WORKSTREAM_STATUSES = {"governed", "waived"}
ACTIVE_OUTBOX_STATUSES = {"pending", "executing", "sending", "needs_review"}


def _number(value: Any) -> float:
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def summarize_data_quality(report: Mapping[str, Any]) -> Dict[str, Any]:
    """Return trusted-hours, backlog, due-date, and freshness headlines."""
    governance = report.get("governance") or {}
    queue = report.get("remediation_queue") or {}
    freshness = (report.get("meta") or {}).get("freshness") or {}
    remaining = ((governance.get("metrics") or {}).get("remaining_hours") or {})
    governed = _number(remaining.get("governed"))
    provisional = _number(remaining.get("provisional"))
    classified = governed + provisional

    try:
        as_of = date.fromisoformat(str((report.get("meta") or {}).get("as_of") or ""))
    except ValueError:
        as_of = date.today()
    week_end = as_of + timedelta(days=7)

    workstreams = list(queue.get("workstreams") or [])
    active = [item for item in workstreams if str(item.get("status")) not in RESOLVED_WORKSTREAM_STATUSES]
    due_this_week = [
        item for item in active
        if str(item.get("priority")) == "P0"
        or (
            item.get("due_on")
            and str(item.get("due_on")) <= week_end.isoformat()
        )
    ]
    affected_accounts = {
        str(instance.get("account_id"))
        for item in active
        for instance in item.get("instances") or []
        if instance.get("account_id")
    }
    source_actions = [
        action
        for item in workstreams
        for action in item.get("source_action_outbox") or []
    ]
    source_pending = [
        action for action in source_actions
        if str(action.get("status")) in ACTIVE_OUTBOX_STATUSES
    ]

    priority_counts = {
        priority: sum(1 for item in active if str(item.get("priority")) == priority)
        for priority in ("P0", "P1", "P2")
    }
    trusted_pct = round((governed / classified) * 100, 1) if classified else None
    return {
        "available": bool(queue.get("available")),
        "overall_tier": governance.get("overall_tier"),
        "minimum_governed_tier": governance.get("minimum_governed_tier"),
        "account_tier_counts": dict(governance.get("account_tier_counts") or {}),
        "governed_remaining_hours": governed,
        "provisional_remaining_hours": provisional,
        "trusted_remaining_pct": trusted_pct,
        "coverage_capped_account_count": int(governance.get("coverage_capped_account_count") or 0),
        "open_workstream_count": len(active),
        "open_instance_count": sum(int(item.get("active_instance_count") or 0) for item in active),
        "affected_account_count": len(affected_accounts),
        "due_this_week_count": len(due_this_week),
        "due_this_week_workstream_ids": [str(item.get("fingerprint") or "") for item in due_this_week],
        "priority_counts": priority_counts,
        "pending_source_action_count": len(source_pending),
        "matching_exception_count": len(report.get("exceptions") or []),
        "freshness_state": freshness.get("state") or "unknown",
        "freshness_current": bool(freshness.get("is_current")),
        "as_of": as_of.isoformat(),
        "week_end": week_end.isoformat(),
    }
