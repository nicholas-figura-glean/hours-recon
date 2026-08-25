"""Orchestrate data retrieval, reconciliation, governance, caching, and remediation."""

from __future__ import annotations

import json
import copy
import re
import secrets
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any, Dict, List, Mapping, Optional, Sequence
from uuid import uuid4

from .config import ROOT
from .dates import business_today
from .demo import demo_report
from .evidence import attach_governance
from .freshness import describe_freshness
from .matching import match_projects
from .mcp_snapshot import McpSnapshotError, load_mcp_snapshot
from .consumption import attach_consumption
from .notifications import (
    assert_allowlisted,
    detect as detect_thresholds,
    digest_window_key,
    group_for_digest,
    load_policy,
    render_digest,
    render_subject,
    source_note_from_meta,
)
from .brokering import compose_ask, default_recipient
from .outreach import build_outreach
from .attention import enrich_attention
from .reconcile import attach_attention, reconcile
from .planning import build_brief, validate_suggestion
from .agenda import DEFAULT_WEEKS as AGENDA_DEFAULT_WEEKS, build_agenda
from .catalog import attach_catalog
from .delivery import attach_delivery
from .projection import (
    DEFAULT_WINDOW as PROJECTION_DEFAULT_WINDOW,
    attach_projection,
    portfolio_scenario_response,
    scenario_response,
)
from .quality import summarize_data_quality
from .remediation_execution import build_execution_workspace
from .remediation_store import QueueConflict, QueueError, QueueValidationError, RemediationStore
from .rocketlane import RocketlaneClient
from .salesforce import SalesforceClient
from .source_refresh import SourceRefreshRunner
from .storage import read_cache, write_cache
from .trend import advance as advance_trend_baseline
from .trend import attach_trend


class HoursAdjustmentsUnavailable(RuntimeError):
    """Raised when saved hours corrections cannot be read during a reconcile.

    Reported separately from a source failure because the remedy is different:
    the source data is fine, the local correction store is not, and publishing
    uncorrected totals would look like the corrections had been deleted.
    """


class ReconciliationService:
    MIN_REFRESH_INTERVAL_SECONDS = 5

    def __init__(self, app_settings: Mapping[str, Any]) -> None:
        self.settings = dict(app_settings)
        self.lock = Lock()
        self.last_refresh_attempt = None
        self.remediation_store: Optional[RemediationStore] = None
        self.remediation_error: Optional[str] = None
        self.notification_error: Optional[str] = None
        self.action_token = secrets.token_urlsafe(32)
        configured_mode = self.settings["mode"]
        remediation_mode = self.settings.get("remediation_mode", "off")
        if remediation_mode == "observe_only" and configured_mode != "demo":
            try:
                self.remediation_store = RemediationStore(self.settings["remediation_db_path"])
            except Exception as exc:
                self.remediation_error = f"{type(exc).__name__}: {exc}"

        cached = None
        if configured_mode != "demo":
            cached = read_cache(self.settings["cache_path"], self.settings["cache_max_age_days"])
            if cached and cached.get("meta", {}).get("mode") != configured_mode:
                cached = None
            if cached and configured_mode == "mcp":
                expected_email = str(self.settings.get("mcp_requester_email") or "").strip().lower()
                cached_email = str(cached.get("meta", {}).get("mcp_requester_email") or cached.get("meta", {}).get("requester", {}).get("email") or "").strip().lower()
                if not expected_email or not cached_email or not secrets.compare_digest(expected_email, cached_email):
                    cached = None
            if (
                cached
                and self.settings.get("governance_mode", "observe_only") == "observe_only"
                and "governance" not in cached
                and configured_mode == "mcp"
                and self.settings.get("mcp_snapshot_path")
                and self.settings["mcp_snapshot_path"].exists()
            ):
                cached = None
        self._data = cached
        if self._data is not None:
            self._downgrade_stale_cached_governance(self._data)
        if self._data is not None and self.remediation_store and "governance" in self._data:
            self._observe_source(self._data)
        mcp_snapshot_error = None
        if self._data is None and configured_mode == "mcp" and self.settings["mcp_snapshot_path"].exists():
            try:
                self._data = self._load_mcp_report()
            except McpSnapshotError as exc:
                mcp_snapshot_error = str(exc)
            else:
                self._observe_source(self._data)
                write_cache(self.settings["cache_path"], self._data)
        if self._data is None:
            self._data = demo_report(
                self.settings["packages"],
                self.settings["account_aliases"],
                as_of=business_today(self.settings["timezone"]),
            )
            if configured_mode == "mcp":
                self._data["meta"]["notice"] = (
                    mcp_snapshot_error
                    or "Demo data is shown until Glean Pi writes the first MCP snapshot."
                )
            else:
                self._data["meta"]["notice"] = "Demo data is shown until the first successful live refresh."
        self._record_trend(self._data)

        # A full source pull needs the authenticated MCP session this process does
        # not hold, so "Refresh from source" runs a configured local command and
        # then imports through the ordinary path, which re-applies saved
        # outstanding-hours corrections to the published totals.
        self.source_refresh = SourceRefreshRunner(
            command=self.settings.get("source_refresh_command"),
            snapshot_path=self.settings.get("mcp_snapshot_path") or Path("var/mcp_snapshot.json"),
            log_path=self.settings.get("source_refresh_log_path") or Path("var/source_refresh.log"),
            cwd=ROOT,
            timeout_seconds=self.settings.get("source_refresh_timeout_seconds") or 1800,
            reimport=self.refresh_after_source_pull,
        )

    def _trend_path(self):
        configured = self.settings.get("trend_path")
        if configured:
            return configured
        cache_path = self.settings["cache_path"]
        return cache_path.with_name(f"{cache_path.stem}_trend.json")

    def _record_trend(self, result: Dict[str, Any]) -> None:
        """Attach movement since the previous report and advance the baseline.

        Sample data never touches the baseline, so switching to demo mode cannot
        corrupt the comparison for real data.
        """
        if not isinstance(result, dict):
            return
        if result.get("meta", {}).get("mode") == "demo":
            attach_trend(result, None)
            return
        try:
            baseline = read_cache(self._trend_path(), -1)
        except Exception:
            baseline = None
        attach_trend(result, baseline)
        try:
            write_cache(self._trend_path(), advance_trend_baseline(baseline, result))
        except OSError:
            # Movement is a convenience. Losing it must never break the report.
            pass

    @property
    def data(self) -> Dict[str, Any]:
        result = copy.deepcopy(self._data)
        # Derived presentation fields are recomputed on read so a report cached
        # by an earlier build never renders an empty hero or attention list.
        attach_attention(result)
        attach_consumption(result)
        # Depends on the allocated hours above, so it is attached after them and
        # written under separate keys. Idempotent, so a cached report gains the
        # projection on read instead of rendering an empty panel.
        attach_projection(result)
        result.setdefault("meta", {})["freshness"] = describe_freshness(
            result.get("meta", {}), report_date=business_today(self.settings["timezone"]),
        )
        self._attach_remediation(result)
        result["data_quality_summary"] = summarize_data_quality(result)
        # Both of these read entry-level quality flags, which _attach_remediation
        # above is what sets. Attaching them earlier reported every account as
        # having zero excluded and zero flagged hours.
        #
        # Names what the remaining hours are supposed to buy. Read-only and
        # independent of the reconciled totals: it compares delivered time to
        # the published Adoption OS shape and never adjusts hours.
        attach_catalog(result)
        # Who delivers the hours. Reads the pooled weekly requirement from the
        # projection above to reframe it as a personal share.
        attach_delivery(result)
        result["concessions"] = self.concessions()
        conceded = {row["account_id"] for row in result["concessions"]}
        for account in result.get("accounts") or []:
            account["conceded"] = str(account.get("id")) in conceded
        # Presentation only, and last on purpose: it reads the projection,
        # catalog, delivery, and concession state attached above to make each
        # attention row say something the others do not.
        enrich_attention(result)
        result["notifications"] = self.notification_summary(result)
        result["layout"] = self.layout_preference()
        # Suggestions are read-only here; each is flagged stale when the report
        # has moved past the brief it was planned against.
        result["plan_suggestions"] = self.plan_suggestions(
            (result.get("projection") or {}).get("as_of")
        )
        # Asking someone for hours is the other half of this job, so the queue of
        # asks travels with the report the way the Slack outbox does.
        result["brokering"] = {
            "available": bool(self.remediation_store),
            "requires_pi_command": True,
            "command": "send pending Hours Recon asks",
            "sender": "Your connected Slack identity via Glean Pi",
            "queued": self.brokering_outbox(result),
        }
        result["outreach"] = self.outreach_summary(result)
        return result

    def _downgrade_stale_cached_governance(self, result: Dict[str, Any]) -> None:
        meta = result.get("meta", {})
        if meta.get("mode") != "mcp" or "governance" not in result:
            return
        through_date = meta.get("mcp_through_date")
        try:
            current = bool(through_date) and date.fromisoformat(str(through_date)) == business_today(self.settings["timezone"])
        except ValueError:
            current = False
        if current:
            return
        project_evidence = {
            str(project.get("id")): dict(project.get("match_evidence") or {})
            for account in result.get("accounts", [])
            for project in account.get("projects", [])
            if project.get("id")
        }
        stale_coverage = dict(meta.get("mcp_coverage") or {})
        stale_coverage["complete"] = False
        stale_coverage["through_date_current"] = False
        attach_governance(
            result,
            project_match_evidence=project_evidence,
            mode=self.settings.get("governance_mode", "observe_only"),
            source_coverage=stale_coverage,
        )
        meta["mcp_coverage"] = stale_coverage
        meta["mcp_data_coverage_complete"] = False
        meta["mcp_coverage_complete"] = False
        meta["cache_stale_for_governance"] = True

    def _active_scope_id(self, result: Optional[Mapping[str, Any]] = None) -> str:
        source = result or self._data
        meta = source.get("meta", {}) if isinstance(source, Mapping) else {}
        return str(
            self.settings.get("remediation_scope_id")
            or meta.get("mcp_scope_id")
            or meta.get("source_scope_id")
            or "local-default"
        )

    def _active_portfolio_id(self, result: Optional[Mapping[str, Any]] = None) -> str:
        """Return the requester-bound portfolio identity used by planner v2.

        The connector scope identifies the shared Salesforce/Rocketlane tenant;
        it does not identify which AIOM's account portfolio is currently loaded.
        Keeping both identities prevents systemic workstreams from crossing a
        requester boundary while leaving room for explicit sharing in a future
        authenticated multiplayer deployment.
        """
        source = result or self._data
        meta = source.get("meta", {}) if isinstance(source, Mapping) else {}
        requester = meta.get("requester") if isinstance(meta.get("requester"), Mapping) else {}
        return str(
            meta.get("mcp_requester_email")
            or requester.get("email")
            or self.settings.get("mcp_requester_email")
            or self.settings.get("requester_email")
            or "local-default"
        ).strip().lower()

    def _owned_account_ids(self, result: Optional[Mapping[str, Any]] = None) -> List[str]:
        """Account IDs held by the current requester in the active report."""
        source = result if result is not None else self._data
        accounts = source.get("accounts", []) if isinstance(source, Mapping) else []
        return sorted({str(account.get("id")) for account in accounts if account.get("id")})

    def _source_execution_status(self) -> Dict[str, Any]:
        return {
            "mode": "glean_pi_source_action_outbox",
            "available": self.remediation_store is not None,
            "executor": "Authenticated Salesforce/Rocketlane tools via Glean Pi",
            "requires_pi_command": True,
            "command": "execute pending Hours Recon source actions",
            "final_confirmation_required": True,
        }

    def _slack_delivery_status(self) -> Dict[str, Any]:
        return {
            "mode": "glean_slack_mcp_outbox",
            "available": self.remediation_store is not None,
            "sender": "Your connected Slack identity via Glean Pi",
            "requires_pi_command": True,
            "command": "send pending Hours Recon messages",
            "supports": ["direct_message", "channel"],
        }

    def _unavailable_remediation_summary(self) -> Dict[str, Any]:
        configured_mode = self.settings["mode"]
        remediation_mode = self.settings.get("remediation_mode", "off")
        if configured_mode == "demo":
            reason = "demo"
            message = (
                "Data quality checks run on your own live data. Connect Salesforce and Rocketlane "
                "in Glean Pi, then run a refresh."
            )
        elif remediation_mode != "observe_only":
            reason = "disabled"
            message = "Data quality checks are turned off. Set HOURS_RECON_REMEDIATION_MODE=observe_only to enable them."
        else:
            reason = "error"
            message = "Data quality checks could not start. The dashboard numbers above are unaffected."
        return {
            "schema_version": 2,
            "mode": remediation_mode,
            "available": False,
            "unavailable_reason": reason,
            "unavailable_message": message,
            "error": self.remediation_error,
            "workstreams": [],
            "workstream_count": 0,
            "active_workstream_count": 0,
            "active_instance_count": 0,
            "governed_instance_count": 0,
            "slack_delivery": self._slack_delivery_status(),
            "source_execution": self._source_execution_status(),
        }

    def _attach_flagged_entries(self, result: Dict[str, Any], exclusions: Mapping[str, Any]) -> None:
        """Tag each account's entries so the UI can list and exclude the flagged ones."""
        from .evidence import entry_quality_signals
        for account in result.get("accounts", []):
            projects = {str(item.get("id")): item for item in account.get("projects", [])}
            flagged = 0
            excluded = 0
            for entry in account.get("entries", []):
                entry_id = str(entry.get("id") or "")
                signals = entry_quality_signals(entry, projects.get(str(entry.get("project_id"))))
                entry["quality_signals"] = signals
                record = exclusions.get(entry_id) if signals else None
                is_excluded = bool(record) and not (set(signals) - set(record.get("signals") or []))
                entry["excluded"] = is_excluded
                if is_excluded:
                    entry["exclusion_reason"] = record.get("reason")
                    excluded += 1
                elif signals:
                    flagged += 1
            account["flagged_entry_count"] = flagged
            account["excluded_entry_count"] = excluded

    def _attach_remediation(self, result: Dict[str, Any]) -> None:
        if not self.remediation_store:
            result["remediation_queue"] = self._unavailable_remediation_summary()
            return
        try:
            scope_id = self._active_scope_id(result)
            portfolio_id = self._active_portfolio_id(result)
            summary = self.remediation_store.summary(
                scope_id=scope_id,
                portfolio_id=portfolio_id,
                account_ids=self._owned_account_ids(result),
            )
            summary["available"] = True
            summary["action_token"] = self.action_token
            summary["slack_delivery"] = self._slack_delivery_status()
            summary["source_execution"] = self._source_execution_status()
            workstream_titles = {
                str(item.get("fingerprint")): str(item.get("title") or "Hours Recon handoff")
                for item in summary.get("workstreams", [])
            }
            outbox_rows = self.remediation_store.list_slack_outbox(
                scope_id=scope_id,
                portfolio_id=portfolio_id,
                status=None,
                account_ids=self._owned_account_ids(result),
            )
            visible_outbox = [
                {
                    key: item.get(key)
                    for key in (
                        "id", "workstream_fingerprint", "recipient_query", "status", "queued_at",
                        "claimed_at", "sent_at", "permalink", "error", "version",
                    )
                } | {"workstream_title": workstream_titles.get(str(item.get("workstream_fingerprint")), "Hours Recon handoff")}
                for item in outbox_rows
            ]
            summary["slack_outbox"] = visible_outbox
            # Exclusions are operator state, so they ship with the payload and stay
            # visible rather than silently shaping the numbers.
            exclusions = self.remediation_store.active_time_entry_exclusions(
                scope_id=scope_id, portfolio_id=portfolio_id,
            )
            summary["time_entry_exclusions"] = exclusions
            summary["time_entry_exclusion_count"] = len(exclusions)
            self._attach_flagged_entries(result, exclusions)
            summary["slack_outbox_counts"] = {
                status: sum(1 for item in visible_outbox if item.get("status") == status)
                for status in ("pending", "sending", "needs_review", "sent", "cancelled")
            }
            by_account: Dict[str, List[Dict[str, Any]]] = {}
            for workstream in summary.get("workstreams", []):
                for instance in workstream.get("instances", []):
                    by_account.setdefault(str(instance["account_id"]), []).append({
                        "workstream_fingerprint": workstream["fingerprint"],
                        "title": workstream["title"],
                        "status": workstream["status"],
                        "priority": workstream["priority"],
                        "route": workstream["route"],
                        "due_on": workstream["due_on"],
                        "dimension": instance["dimension"],
                        "current_tier": instance["validation_tier"],
                        "unverified_observed_tier": instance["unverified_observed_tier"],
                        "minimum_target_met": instance["minimum_target_met"],
                        "selected_target_met": instance["selected_target_met"],
                    })
            for account in result.get("accounts", []):
                linked = by_account.get(str(account.get("id")), [])
                active = [item for item in linked if item["status"] not in {"governed", "waived"}]
                account["remediation"] = {
                    "workstreams": linked,
                    "workstream_count": len(linked),
                    "active_workstream_count": len(active),
                    "highest_priority": min(
                        (item["priority"] for item in active if item.get("priority")),
                        key=lambda value: {"P0": 0, "P1": 1, "P2": 2}.get(str(value), 99),
                        default=None,
                    ),
                } if linked else None
            result["remediation_queue"] = summary
        except Exception as exc:
            self.remediation_error = f"{type(exc).__name__}: {exc}"
            result["remediation_queue"] = self._unavailable_remediation_summary()

    def status(self) -> Dict[str, Any]:
        queue_health: Dict[str, Any]
        if self.remediation_store:
            try:
                queue_health = self.remediation_store.health(
                    scope_id=self._active_scope_id(),
                    portfolio_id=self._active_portfolio_id(),
                )
            except Exception as exc:
                queue_health = {"available": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            queue_health = {"available": False, "error": self.remediation_error}
        return {
            "configured_mode": self.settings["mode"],
            "requester_email": self.settings["requester_email"],
            "has_live_cache": self.settings["cache_path"].exists() and self._data.get("meta", {}).get("mode") in {"live", "mcp"},
            "displayed_mode": self._data.get("meta", {}).get("mode"),
            "freshness": describe_freshness(
                self._data.get("meta", {}), report_date=business_today(self.settings["timezone"]),
            ),
            "governance_mode": self.settings.get("governance_mode", "observe_only"),
            "governance_policy_version": self._data.get("governance", {}).get("policy_version"),
            "remediation_mode": self.settings.get("remediation_mode", "off"),
            "remediation_queue": queue_health,
            "slack_delivery": self._slack_delivery_status(),
            "source_execution": self._source_execution_status(),
            "source_refresh": self.source_refresh.describe(),
        }

    def _time_entry_exclusions(self) -> Dict[str, Dict[str, Any]]:
        """Operator-accepted time entries, reloaded on every refresh.

        Keyed on entry ID within the configured scope, so an exclusion survives a
        refresh. Demo mode is excluded on purpose: sample data must never be shaped
        by real operator state.
        """
        if not self.remediation_store or self.settings.get("mode") == "demo":
            return {}
        try:
            return self.remediation_store.active_time_entry_exclusions(
                scope_id=self._active_scope_id(),
                portfolio_id=self._active_portfolio_id(),
            )
        except Exception:
            # A degraded exclusion read must never block a refresh; the worst case is
            # that an accepted entry is flagged again, which is the safe direction.
            return {}

    def _hours_adjustments(self) -> Dict[str, Dict[str, Any]]:
        """Operator corrections to overstated outstanding hours.

        Demo data is never shaped by real operator state.

        This read deliberately fails closed. Swallowing the error and returning
        ``{}`` silently republished every corrected account at its source total,
        so a transient database lock during a reload looked exactly like the
        operator having cleared the correction. A refresh that cannot prove the
        saved corrections must abort instead: ``/api/refresh`` preserves the last
        successful report, which is the corrected one.
        """
        if not self.remediation_store or self.settings.get("mode") == "demo":
            return {}
        try:
            return self.remediation_store.active_hours_adjustments(
                scope_id=self._active_scope_id(),
                portfolio_id=self._active_portfolio_id(),
            )
        except Exception as exc:
            raise HoursAdjustmentsUnavailable(
                "Saved outstanding-hours corrections could not be read, so this refresh "
                "was stopped rather than reporting uncorrected source totals. "
                f"Underlying error: {type(exc).__name__}: {exc}"
            ) from exc

    def _exclusion_digest(self) -> str:
        """Fingerprint the exclusion state for the planner's retrieval identity.

        The planner dedupes observations on retrieval_id. Accepting or restoring an
        entry changes the derived evidence without changing the snapshot, so without
        this the change would show in the report but never reach the work queue.
        """
        if not self.remediation_store or self.settings.get("mode") == "demo":
            return ""
        try:
            return self.remediation_store.time_entry_exclusion_revision(
                scope_id=self._active_scope_id(),
                portfolio_id=self._active_portfolio_id(),
            )
        except Exception:
            return ""

    def _load_mcp_report(self) -> Dict[str, Any]:
        return load_mcp_snapshot(
            self.settings["mcp_snapshot_path"],
            package_config=self.settings["packages"],
            account_aliases=self.settings["account_aliases"],
            timezone_name=self.settings["timezone"],
            governance_mode=self.settings.get("governance_mode", "observe_only"),
            expected_requester_email=self.settings.get("mcp_requester_email", ""),
            time_entry_exclusions=self._time_entry_exclusions(),
            hours_adjustments=self._hours_adjustments(),
        )

    def _observe_source(self, result: Dict[str, Any]) -> None:
        if not self.remediation_store or result.get("meta", {}).get("mode") == "demo":
            return
        meta = result.setdefault("meta", {})
        mode = str(meta.get("mode") or "")
        if mode == "mcp":
            retrieval_id = str(meta.get("mcp_retrieval_id") or "")
            configured_scope = str(self.settings.get("remediation_scope_id") or "").strip()
            source_scope = str(meta.get("mcp_scope_id") or "").strip()
            if configured_scope and source_scope and not secrets.compare_digest(configured_scope, source_scope):
                meta["remediation_observation"] = {
                    "new_source_observation": False,
                    "revalidation_performed": False,
                    "reason": "scope_mismatch_quarantined",
                    "configured_scope_id": configured_scope,
                    "source_scope_id": source_scope,
                }
                return
            scope_id = self._active_scope_id(result)
            coverage_complete = (
                meta.get("mcp_data_coverage_complete") is True
                and meta.get("mcp_scope_verified") is True
                and bool(configured_scope)
                and secrets.compare_digest(configured_scope, source_scope)
            )
            digest = str(meta.get("mcp_snapshot_digest") or "")
        else:
            retrieval_id = str(meta.get("source_retrieval_id") or f"live-{uuid4().hex}")
            scope_id = self._active_scope_id(result)
            coverage_complete = meta.get("source_coverage_complete") is True
            digest = sha256(str(meta).encode("utf-8")).hexdigest()
        exclusion_digest = self._exclusion_digest()
        if exclusion_digest:
            retrieval_id = f"{retrieval_id}:x{exclusion_digest}"
            digest = f"{digest}:x{exclusion_digest}"
            meta["time_entry_exclusion_digest"] = exclusion_digest
        try:
            observation = self.remediation_store.observe(
                result,
                retrieval_id=retrieval_id,
                scope_id=scope_id,
                portfolio_id=self._active_portfolio_id(result),
                coverage_complete=coverage_complete,
                report_digest=digest,
            )
            meta["remediation_observation"] = observation
        except Exception as exc:
            self.remediation_error = f"{type(exc).__name__}: {exc}"
            meta["remediation_observation"] = {
                "new_source_observation": False,
                "revalidation_performed": False,
                "reason": "queue_unavailable",
                "error": self.remediation_error,
            }
        self._evaluate_thresholds(result, coverage_complete=coverage_complete)

    def _evaluate_thresholds(self, result: Dict[str, Any], *, coverage_complete: bool) -> None:
        """Detect newly crossed usage thresholds and record them.

        Runs inside the same gate as source observation: verified scope, complete
        coverage, current data. Detection is recorded even in observe_only mode,
        where crossings are logged but never become deliverable, which is what
        lets the ladder be seeded silently before the first real digest.
        """
        meta = result.setdefault("meta", {})
        mode = str(self.settings.get("notify_mode", "off")).lower()
        if mode == "off":
            meta["notification_observation"] = {"mode": "off", "evaluated": False, "reason": "disabled"}
            return
        if not self.remediation_store:
            meta["notification_observation"] = {"mode": mode, "evaluated": False, "reason": "store_unavailable"}
            return
        try:
            policy = load_policy(self.settings.get("notification_policy"))
            freshness = describe_freshness(meta, report_date=business_today(self.settings["timezone"]))
            scope_id = self._active_scope_id(result)
            portfolio_id = self._active_portfolio_id(result)
            state_rows = self.remediation_store.load_threshold_state(
                scope_id=scope_id, portfolio_id=portfolio_id,
            )
            evaluation = detect_thresholds(
                result, state_rows, policy=policy,
                coverage_complete=coverage_complete, freshness=freshness,
            )
            if evaluation["skipped"]:
                meta["notification_observation"] = {
                    "mode": mode, "evaluated": False, "reason": evaluation["reason"],
                }
                return
            retrieval_id = str(
                meta.get("mcp_retrieval_id") or meta.get("source_retrieval_id") or ""
            ).strip()
            if not retrieval_id:
                meta["notification_observation"] = {
                    "mode": mode, "evaluated": False, "reason": "missing_retrieval_id",
                }
                return
            applied = self.remediation_store.apply_notification_cycle(
                scope_id=scope_id, portfolio_id=portfolio_id, retrieval_id=retrieval_id,
                observations=evaluation["observations"], crossings=evaluation["crossings"],
                migrations=evaluation["migrations"], queue_crossings=mode == "active",
            )
            pending = self.remediation_store.list_threshold_crossings(
                scope_id=scope_id, portfolio_id=portfolio_id, delivery_state="pending",
            )
            meta["notification_observation"] = {
                "mode": mode,
                "evaluated": True,
                "packages_evaluated": len(evaluation["observations"]),
                "crossings_detected": len(evaluation["crossings"]),
                "crossings_recorded": len(applied["recorded"]),
                "crossings_suppressed": len(applied["suppressed"]),
                "entitlements_migrated": len(applied["migrated"]),
                "pending_delivery": len(pending),
                "diagnostics": evaluation["diagnostics"][:20],
                "digest_window": digest_window_key(business_today(self.settings["timezone"])),
            }
        except Exception as exc:
            # A notification failure must never take down the dashboard, matching
            # how remediation queue failures degrade.
            self.notification_error = f"{type(exc).__name__}: {exc}"
            meta["notification_observation"] = {
                "mode": mode, "evaluated": False, "reason": "evaluation_failed",
                "error": self.notification_error,
            }

    def list_remediation_workstreams(self, filters: Optional[Mapping[str, str]] = None) -> List[Dict[str, Any]]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        values = dict(filters or {})
        return self.remediation_store.list_workstreams(
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            account_ids=self._owned_account_ids(),
            status=values.get("status"),
            route=values.get("route"),
            priority=values.get("priority"),
            account_id=values.get("account_id"),
        )

    def get_remediation_workstream(self, fingerprint: str) -> Optional[Dict[str, Any]]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.get_workstream(
            fingerprint,
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            account_ids=self._owned_account_ids(),
        )

    def remediation_action(
        self,
        workstream_id: str,
        *,
        action: str,
        expected_version: int,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        action_payload = dict(payload or {})
        if action == "prepare_execution":
            workstream = self.get_remediation_workstream(workstream_id)
            if not workstream:
                raise QueueValidationError("Unknown remediation workstream.")
            # Never trust a browser-supplied plan. Build it from the current,
            # requester-scoped report and selected path on the server.
            action_payload["execution_plan"] = build_execution_workspace(
                workstream,
                self._data,
                salesforce_web_base_url=self.settings.get("salesforce_web_base_url", ""),
                rocketlane_web_base_url=self.settings.get("rocketlane_web_base_url", ""),
                mcp_workspace_url=self.settings.get("mcp_workspace_url", ""),
            )
        return self.remediation_store.action(
            workstream_id,
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            account_ids=self._owned_account_ids(),
            action=action,
            expected_version=expected_version,
            payload=action_payload,
        )

    @staticmethod
    def _reviewed_slack_message(value: Any) -> str:
        message = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
        if "\x00" in message:
            raise QueueValidationError("The Slack message contains an invalid null character.")
        message = "\n".join(line.rstrip() for line in message.split("\n")).strip()
        message = re.sub(r"\n{3,}", "\n\n", message)
        attribution = "— sent via Glean Pi"
        if attribution not in message:
            message = f"{message}\n\n{attribution}" if message else attribution
        if len(message) < len(attribution) + 2 or len(message) > 4000:
            raise QueueValidationError("Review a Slack message between 1 and 4,000 characters before queueing.")
        return message

    # ---------- time-entry exclusions ----------
    def reload(self) -> None:
        """Recompute the report from the stored snapshot after local state changes.

        An exclusion changes evidence, not source data, so this never touches
        Salesforce or Rocketlane. Trend is deliberately not advanced: an exclusion is
        not a new day of data.
        """
        if self.settings.get("mode") != "mcp":
            return
        path = self.settings.get("mcp_snapshot_path")
        if not path or not path.exists():
            return
        if not self.lock.acquire(timeout=10):
            raise QueueError("A refresh is in progress. Try again in a moment.")
        try:
            result = self._load_mcp_report()
            self._observe_source(result)
            write_cache(self.settings["cache_path"], result)
            self._data = result
        except McpSnapshotError as exc:
            raise QueueError(str(exc)) from exc
        finally:
            self.lock.release()


    def _flagged_entries_for_account(self, account_id: str) -> List[Dict[str, Any]]:
        """Every entry on an account that currently carries a data-quality signal."""
        from .evidence import entry_quality_signals
        data = self._data or {}
        account = next(
            (item for item in data.get("accounts", []) if str(item.get("id")) == str(account_id)),
            None,
        )
        if not account:
            raise QueueValidationError("Unknown account.")
        projects = {str(item.get("id")): item for item in account.get("projects", [])}
        flagged: List[Dict[str, Any]] = []
        for entry in account.get("entries", []):
            signals = entry_quality_signals(entry, projects.get(str(entry.get("project_id"))))
            if not signals:
                continue
            flagged.append({
                "entry_id": str(entry.get("id")),
                "entry_date": entry.get("date"),
                "signals": signals,
                "hours": entry.get("hours"),
                "user_name": entry.get("user_name") or entry.get("user_email") or "",
                "project_name": entry.get("project_name") or "",
            })
        flagged.sort(key=lambda item: (str(item.get("entry_date") or ""), item["entry_id"]))
        return flagged

    def preview_time_entry_exclusions(
        self, account_id: str, *, before_date: str = "", entry_ids: Optional[Sequence[str]] = None
    ) -> Dict[str, Any]:
        """Resolve a bulk selection to concrete entry IDs without writing anything."""
        flagged = self._flagged_entries_for_account(account_id)
        already = set(self._time_entry_exclusions())
        candidates = [item for item in flagged if item["entry_id"] not in already]
        if before_date:
            try:
                cutoff = date.fromisoformat(str(before_date))
            except ValueError as exc:
                raise QueueValidationError("Enter a valid cutoff date.") from exc
            candidates = [
                item for item in candidates
                if item.get("entry_date") and date.fromisoformat(str(item["entry_date"])) < cutoff
            ]
        if entry_ids is not None:
            wanted = {str(value) for value in entry_ids}
            candidates = [item for item in candidates if item["entry_id"] in wanted]
        return {
            "account_id": str(account_id),
            "flagged_count": len(flagged),
            "already_excluded": len(already & {item["entry_id"] for item in flagged}),
            "entries": candidates,
            "count": len(candidates),
        }

    def exclude_time_entries(
        self,
        account_id: str,
        *,
        entry_ids: Optional[Sequence[str]] = None,
        before_date: str = "",
        reason: str,
        confirmed: bool,
        workstream_id: str = "",
    ) -> Dict[str, Any]:
        """Accept specific flagged entries as unfixable.

        Bulk-by-date is resolved here into an explicit list, so the stored record is
        always a concrete set of entries the operator could see at the time.
        """
        if confirmed is not True:
            raise QueueValidationError("Confirm the exclusion before applying it.")
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        if not entry_ids and not before_date:
            raise QueueValidationError("Choose entries or a cutoff date to exclude.")
        preview = self.preview_time_entry_exclusions(
            account_id, before_date=before_date, entry_ids=entry_ids
        )
        if not preview["entries"]:
            raise QueueValidationError("No flagged entries match that selection.")
        result = self.remediation_store.exclude_time_entries(
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            account_id=str(account_id),
            entries=preview["entries"],
            reason=reason,
            actor=self._exclusion_actor(),
            workstream_id=workstream_id or None,
        )
        self.reload()
        return {**result, "account_id": str(account_id)}

    def restore_time_entries(
        self, *, entry_ids: Sequence[str], confirmed: bool, workstream_id: str = ""
    ) -> Dict[str, Any]:
        if confirmed is not True:
            raise QueueValidationError("Confirm before restoring excluded entries.")
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        result = self.remediation_store.restore_time_entries(
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            entry_ids=entry_ids,
            actor=self._exclusion_actor(),
            workstream_id=workstream_id or None,
        )
        self.reload()
        return result

    # ---------- Burn-down projection ----------

    def projection_scenario(
        self,
        *,
        account_id: str,
        window: str = PROJECTION_DEFAULT_WINDOW,
        weekly_hours: Optional[float] = None,
        target_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Recompute one account's scenarios from caller-supplied inputs.

        Reads the cached report rather than refreshing: a scenario question is
        about the hours already on the page, and re-pulling the sources on every
        slider movement would be both slow and misleading.
        """
        result = scenario_response(
            self._data or {},
            account_id=str(account_id),
            window=window,
            target_date=target_date,
            capacity_weekly_hours=weekly_hours,
        )
        if result is None:
            raise QueueValidationError(f"No account {account_id!r} in the current report.")
        return result

    def concessions(self) -> List[Dict[str, Any]]:
        """Accounts the operator has decided not to chase. Never fails the page."""
        if not self.remediation_store:
            return []
        try:
            return self.remediation_store.concessions(
                scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            )
        except Exception:
            return []

    def concede_account(self, *, account_id: str, reason: str, actor: Optional[str] = None) -> Dict[str, Any]:
        """Stop planning an account's remaining hours.

        The conceded hours stay in at_risk_hours and every reconciled total. A
        concession is a decision about attention, not an adjustment to the books;
        letting it reduce a reported loss would make this a tool for hiding bad
        news.
        """
        if not self.remediation_store:
            raise QueueValidationError("Concessions require the local remediation database.")
        report = self.data
        account = next(
            (item for item in report.get("accounts") or [] if str(item.get("id")) == str(account_id)),
            None,
        )
        if not account:
            raise QueueValidationError(f"No account '{account_id}' in this report.")
        projection = account.get("projection") or {}
        self.remediation_store.concede_account(
            scope_id=self._active_scope_id(report),
            portfolio_id=self._active_portfolio_id(report),
            account_id=str(account.get("id")),
            account_name=str(account.get("name") or ""),
            reason=reason,
            hours_at_concession=float(account.get("remaining_hours") or 0),
            first_deadline=projection.get("first_deadline"),
            actor=actor,
        )
        return {"concessions": self.concessions()}

    def release_concession(self, *, account_id: str, actor: Optional[str] = None) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueValidationError("Concessions require the local remediation database.")
        self.remediation_store.release_concession(
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            account_id=str(account_id),
            actor=actor,
        )
        return {"concessions": self.concessions()}

    def _reload_after_hours_adjustment(self) -> Dict[str, Any]:
        """Recompute the report from the private snapshot without a source pull.

        This is intentionally MCP-only. The local process has no raw live-source
        payload to replay safely, and an adjustment must never trigger an implicit
        external read. Existing source-trend chips are preserved: a manual
        correction is labeled on the account and should not masquerade as source
        movement.
        """
        if self.settings.get("mode") != "mcp":
            raise QueueValidationError("Outstanding-hours corrections currently require MCP mode.")
        previous = self._data or {}
        result = self._load_mcp_report()
        result.setdefault("meta", {})["refreshed_at"] = (
            previous.get("meta", {}).get("refreshed_at")
            or datetime.now(timezone.utc).isoformat()
        )
        result["meta"]["hours_adjusted_at"] = datetime.now(timezone.utc).isoformat()
        if previous.get("trend") is not None:
            result["trend"] = copy.deepcopy(previous["trend"])
        previous_accounts = {str(row.get("id")): row for row in previous.get("accounts") or []}
        for account in result.get("accounts") or []:
            prior = previous_accounts.get(str(account.get("id")))
            if prior and prior.get("trend") is not None:
                account["trend"] = copy.deepcopy(prior["trend"])
        write_cache(self.settings["cache_path"], result)
        self._data = result
        return self.data

    def set_hours_adjustment(
        self,
        *,
        account_id: str,
        corrected_hours: float,
        reason: str,
        actor: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Correct an overstated outstanding total and recompute locally."""
        if not self.remediation_store:
            raise QueueValidationError("Hours corrections require the local remediation database.")
        report = self.data
        account = next(
            (item for item in report.get("accounts") or [] if str(item.get("id")) == str(account_id)),
            None,
        )
        if not account:
            raise QueueValidationError(f"No account '{account_id}' in this report.")
        observed = float(
            account.get("source_remaining_hours")
            if account.get("source_remaining_hours") is not None
            else float(account.get("remaining_hours") or 0) + float(account.get("hours_adjustment") or 0)
        )
        try:
            corrected = float(corrected_hours)
        except (TypeError, ValueError) as exc:
            raise QueueValidationError("Correct outstanding hours must be a number.") from exc
        # The same dialog edits and clears: entering the displayed source total
        # removes an active correction instead of requiring another permanent row
        # action. A source-equal value with no active correction is simply a no-op.
        if abs(corrected - observed) <= 0.005:
            if float(account.get("hours_adjustment") or 0) <= 0:
                raise QueueValidationError("That is already the source-calculated outstanding total.")
            self.remediation_store.clear_hours_adjustment(
                scope_id=self._active_scope_id(report),
                portfolio_id=self._active_portfolio_id(report),
                account_id=str(account.get("id")),
                actor=actor,
            )
        else:
            self.remediation_store.set_hours_adjustment(
                scope_id=self._active_scope_id(report),
                portfolio_id=self._active_portfolio_id(report),
                account_id=str(account.get("id")),
                account_name=str(account.get("name") or ""),
                corrected_hours=corrected,
                observed_remaining_hours=observed,
                reason=reason,
                actor=actor,
            )
        return self._reload_after_hours_adjustment()

    def clear_hours_adjustment(
        self, *, account_id: str, actor: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Clear a correction and restore the source-calculated balance."""
        if not self.remediation_store:
            raise QueueValidationError("Hours corrections require the local remediation database.")
        self.remediation_store.clear_hours_adjustment(
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            account_id=str(account_id),
            actor=actor,
        )
        return self._reload_after_hours_adjustment()

    def brokering_draft(
        self,
        *,
        account_id: str,
        hours: Optional[float] = None,
        week_start: Optional[str] = None,
        phase: Optional[str] = None,
        recipient: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compose a reviewable ask for delivery capacity on one account.

        Deterministic and read-only. Defaults the hours to the rate the account
        actually needs and the recipient to the most recent contributor who is not
        the requester, so the common case is one click and a read.
        """
        report = self.data
        account = next(
            (item for item in report.get("accounts") or [] if str(item.get("id")) == str(account_id)),
            None,
        )
        if not account:
            raise QueueValidationError(f"No account '{account_id}' in this report.")
        self_email = str(((report.get("delivery") or {}).get("self_email")) or "")
        person = default_recipient(account, self_email)
        if recipient:
            wanted = str(recipient).strip().lower()
            person = next(
                (
                    item for item in ((account.get("delivery") or {}).get("people") or [])
                    if str(item.get("email") or "").lower() == wanted
                    or str(item.get("name") or "").lower() == wanted
                ),
                person,
            )
        asked = hours
        if asked in (None, ""):
            asked = (account.get("projection") or {}).get("required_weekly_hours") or account.get("remaining_hours")
        requester = (report.get("meta") or {}).get("requester") or {}
        draft = compose_ask(
            account,
            hours=float(asked or 0),
            person=person,
            week_start=week_start,
            phase=phase,
            asker_name=str(requester.get("name") or ""),
        )
        draft["queued"] = self.brokering_outbox(report)
        return draft

    def brokering_outbox(self, result: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
        """Queued asks for the accounts in the active report, newest first."""
        if not self.remediation_store:
            return []
        source = result if result is not None else self._data
        try:
            return self.remediation_store.brokering_outbox(
                scope_id=self._active_scope_id(source),
                portfolio_id=self._active_portfolio_id(source),
                account_ids=self._owned_account_ids(source),
            )
        except Exception:
            # A brokering queue is an aid. Losing it must never break the report.
            return []

    def queue_brokering_ask(
        self,
        *,
        account_id: str,
        recipient: str,
        message: str,
        hours: float,
        week_start: Optional[str] = None,
        phase: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Store one reviewed ask. This never sends anything."""
        if not self.remediation_store:
            raise QueueValidationError("Brokering asks require the local remediation database.")
        report = self.data
        account = next(
            (item for item in report.get("accounts") or [] if str(item.get("id")) == str(account_id)),
            None,
        )
        if not account:
            raise QueueValidationError(f"No account '{account_id}' in this report.")
        result = self.remediation_store.queue_brokering_ask(
            scope_id=self._active_scope_id(report),
            portfolio_id=self._active_portfolio_id(report),
            account_id=str(account.get("id")),
            account_name=str(account.get("name") or ""),
            recipient_query=recipient,
            message=message,
            hours=hours,
            week_start=week_start,
            phase=phase,
        )
        result["queued"] = self.brokering_outbox(report)
        return result

    def brokering_transition(self, *, outbox_id: str, action: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """Apply one lifecycle transition to a queued ask.

        Claim-before-send, permalink-only completion, and explicit reconciliation
        of an uncertain result are the same rules the remediation Slack outbox
        uses; a capacity request is no less of an external message.
        """
        if not self.remediation_store:
            raise QueueValidationError("Brokering asks require the local remediation database.")
        store = self.remediation_store
        scope_id = self._active_scope_id()
        portfolio_id = self._active_portfolio_id()
        version = int(payload.get("expected_version") or 0)
        common = {"scope_id": scope_id, "portfolio_id": portfolio_id, "expected_version": version}
        if action == "claim":
            item = store.claim_brokering_ask(outbox_id, **common)
        elif action == "sent":
            item = store.complete_brokering_ask(
                outbox_id,
                recipient_id=str(payload.get("recipient_id") or ""),
                permalink=str(payload.get("permalink") or ""),
                **common,
            )
        elif action == "uncertain":
            item = store.mark_brokering_uncertain(outbox_id, error=str(payload.get("error") or ""), **common)
        elif action == "retry":
            item = store.retry_brokering_ask(
                outbox_id, confirmed_not_delivered=payload.get("confirmed_not_delivered") is True, **common,
            )
        elif action == "cancel":
            item = store.cancel_brokering_ask(outbox_id, **common)
        else:
            raise QueueValidationError(f"Unknown brokering action '{action}'.")
        return {"outbox": item, "queued": self.brokering_outbox()}

    # ---------- Weekly partner/client outreach ----------

    def outreach_outbox(
        self,
        result: Optional[Mapping[str, Any]] = None,
        *,
        channel: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if not self.remediation_store:
            return []
        source = result if result is not None else self._data
        try:
            return self.remediation_store.outreach_outbox(
                scope_id=self._active_scope_id(source),
                portfolio_id=self._active_portfolio_id(source),
                channel=channel,
                status=status,
                account_ids=self._owned_account_ids(source),
            )
        except QueueValidationError:
            raise
        except Exception:
            return []

    def outreach_summary(self, result: Mapping[str, Any]) -> Dict[str, Any]:
        summary = build_outreach(result, self.settings.get("client_contacts") or {})
        queued = self.outreach_outbox(result)
        by_draft: Dict[str, Dict[str, Any]] = {}
        for item in queued:
            prior = by_draft.get(str(item.get("draft_id") or ""))
            if prior is None or str(item.get("queued_at") or "") > str(prior.get("queued_at") or ""):
                by_draft[str(item.get("draft_id") or "")] = item
        for draft in [*(summary.get("slack_drafts") or []), *(summary.get("email_drafts") or [])]:
            draft["outbox"] = by_draft.get(str(draft.get("draft_id") or ""))
            if draft["outbox"]:
                draft["delivery"] = "queued_" + str(draft["outbox"].get("status") or "unknown")
        summary.update({
            "available": bool(self.remediation_store),
            "outbox": queued,
            "commands": {
                "slack": "send pending Hours Recon messages",
                "email": "send pending Hours Recon client emails",
            },
            "sender": "Your connected Slack/Gmail identity via Glean Pi",
        })
        return summary

    def queue_outreach(self, *, draft_id: str) -> Dict[str, Any]:
        """Queue one current, server-built draft. The browser cannot supply text."""
        if not self.remediation_store:
            raise QueueValidationError("Outreach requires the local remediation database.")
        report = self.data
        outreach = report.get("outreach") or {}
        drafts = [*(outreach.get("slack_drafts") or []), *(outreach.get("email_drafts") or [])]
        draft = next((item for item in drafts if str(item.get("draft_id")) == str(draft_id)), None)
        if not draft:
            raise QueueValidationError("That outreach draft is stale. Refresh and review it again.")
        if draft.get("queueable") is not True:
            raise QueueValidationError(str(draft.get("queue_blocked_reason") or "This outreach draft cannot be queued."))
        result = self.remediation_store.queue_outreach(
            scope_id=self._active_scope_id(report),
            portfolio_id=self._active_portfolio_id(report),
            draft=draft,
        )
        result["outreach"] = self.outreach_summary(report)
        return result

    def outreach_transition(self, *, outbox_id: str, action: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueValidationError("Outreach requires the local remediation database.")
        # Preserve the active report as the authorization boundary before looking
        # up the row by opaque ID.
        visible = self.outreach_outbox()
        if not any(str(item.get("id")) == str(outbox_id) for item in visible):
            raise QueueValidationError("Unknown outreach outbox item for this portfolio.")
        store = self.remediation_store
        common = {
            "scope_id": self._active_scope_id(),
            "portfolio_id": self._active_portfolio_id(),
            "expected_version": int(payload.get("expected_version") or 0),
        }
        if action == "claim":
            item = store.claim_outreach(outbox_id, **common)
        elif action == "sent":
            item = store.complete_outreach(
                outbox_id,
                provider_message_id=str(payload.get("provider_message_id") or ""),
                permalink=str(payload.get("permalink") or "") or None,
                **common,
            )
        elif action == "uncertain":
            item = store.mark_outreach_uncertain(
                outbox_id, error=str(payload.get("error") or ""), **common,
            )
        elif action == "retry":
            item = store.retry_outreach(
                outbox_id,
                confirmed_not_delivered=payload.get("confirmed_not_delivered") is True,
                **common,
            )
        elif action == "cancel":
            item = store.cancel_outreach(outbox_id, **common)
        else:
            raise QueueValidationError(f"Unknown outreach action '{action}'.")
        return {"outbox": item, "queued": self.outreach_outbox()}

    def agenda_view(
        self,
        *,
        weekly_hours: Optional[float] = None,
        weeks: int = AGENDA_DEFAULT_WEEKS,
        max_per_account: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Dated weekly plan across the portfolio.

        Read-only. Defaults to the rate that clears every package, so the agenda
        answers what landing everything looks like before any capacity is imposed.
        """
        return build_agenda(
            self.data,
            weekly_hours=weekly_hours,
            weeks=weeks,
            max_per_account=max_per_account,
            # Planning view: a conceded account is deliberately not scheduled.
            # The reconciled totals still count its hours as at risk.
            conceded_account_ids=[row["account_id"] for row in self.concessions()],
        )

    def delivery_view(self, *, account_id: str = "") -> Dict[str, Any]:
        """Delivery mix, pooled or for one account.

        Read-only. It re-reads the entries the reconciler already counted, so it
        cannot move a reported total.
        """
        report = self.data
        if not account_id:
            return {
                "portfolio": report.get("delivery") or {"available": False},
                "accounts": [{
                    "account_id": account.get("id"),
                    "account_name": account.get("name"),
                    **(account.get("delivery") or {"available": False}),
                } for account in report.get("accounts") or []],
            }
        for account in report.get("accounts") or []:
            if str(account.get("id")) == str(account_id):
                return {
                    "account_id": account.get("id"),
                    "account_name": account.get("name"),
                    **(account.get("delivery") or {"available": False}),
                }
        raise QueueValidationError(f"No account '{account_id}' in this report.")

    def catalog_view(self, *, account_id: str = "") -> Dict[str, Any]:
        """Adoption OS shape versus delivered time, pooled or for one account.

        Read-only. It reports against a recommended shape, so it never adjusts
        sold, billed, remaining, or at-risk hours.
        """
        report = self.data
        if not account_id:
            return {
                "portfolio": report.get("catalog") or {"available": False},
                "accounts": [{
                    "account_id": account.get("id"),
                    "account_name": account.get("name"),
                    **(account.get("catalog") or {"available": False}),
                } for account in report.get("accounts") or []],
            }
        for account in report.get("accounts") or []:
            if str(account.get("id")) == str(account_id):
                return {
                    "account_id": account.get("id"),
                    "account_name": account.get("name"),
                    **(account.get("catalog") or {"available": False}),
                }
        raise QueueValidationError(f"No account '{account_id}' in this report.")

    def projection_portfolio(
        self,
        *,
        window: str = PROJECTION_DEFAULT_WINDOW,
        weekly_hours: Optional[float] = None,
        target_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Recompute the pooled portfolio plan from caller-supplied inputs."""
        return portfolio_scenario_response(
            self._data or {},
            window=window,
            target_date=target_date,
            capacity_weekly_hours=weekly_hours,
        )

    # ---------- Plan suggestions ----------

    def planning_brief(
        self,
        *,
        window: str = PROJECTION_DEFAULT_WINDOW,
        weekly_hours: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Deterministic brief for Glean Pi to plan against.

        Contains only reconciled facts. No model output enters the local process
        through this path; suggestions arrive separately and are validated
        against the brief they claim to answer.
        """
        return build_brief(self.data, window=window, capacity_weekly_hours=weekly_hours)

    def record_planning_suggestions(
        self,
        *,
        brief_digest: str,
        sessions: Sequence[Mapping[str, Any]],
        source: str = "glean_pi",
        window: str = PROJECTION_DEFAULT_WINDOW,
        weekly_hours: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Store reviewed-pending suggestions after validating them.

        The submitted digest must match a brief rebuilt from the current report.
        A plan written against stale hours is rejected outright rather than shown
        beside numbers it never saw, and every session must cite a real package
        it cannot overdraw.
        """
        brief = self.planning_brief(window=window, weekly_hours=weekly_hours)
        if str(brief_digest) != brief["digest"]:
            raise QueueValidationError(
                "Planning brief is stale: rebuild the brief and re-plan "
                f"(submitted {brief_digest!r}, current {brief['digest']!r})."
            )
        problems = validate_suggestion(brief, {"sessions": list(sessions)})
        if problems:
            raise QueueValidationError("; ".join(problems))
        names = {item["account_id"]: item["account_name"] for item in brief["accounts"]}
        if not self.remediation_store:
            raise QueueValidationError("Plan suggestions require the local remediation database.")
        enriched = [
            {**dict(session), "account_name": names.get(str(session.get("account_id") or ""), "")}
            for session in sessions
        ]
        result = self.remediation_store.replace_planning_suggestions(
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            brief_digest=brief["digest"],
            brief_as_of=brief["as_of"],
            sessions=enriched,
            source=str(source),
        )
        return {**result, "suggestions": self.plan_suggestions(brief["as_of"])}

    def plan_suggestions(self, as_of: Optional[str] = None) -> List[Dict[str, Any]]:
        """Stored suggestions, each marked stale when the hours have moved on.

        ``as_of`` is supplied by the caller because the cached report has no
        projection attached yet; reading it from there would silently compare
        against an empty string and report every suggestion as current.
        """
        current = str(as_of or "")
        if not self.remediation_store:
            return []
        try:
            rows = self.remediation_store.planning_suggestions(
                scope_id=self._active_scope_id(),
                portfolio_id=self._active_portfolio_id(),
            )
        except Exception:
            # A suggestion panel must never take the dashboard down with it.
            return []
        for row in rows:
            row["stale"] = bool(current) and str(row.get("brief_as_of") or "") != current
        return rows

    def decide_plan_suggestion(self, *, suggestion_id: str, status: str, actor: Optional[str] = None) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueValidationError("Plan suggestions require the local remediation database.")
        result = self.remediation_store.decide_planning_suggestion(
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            suggestion_id=suggestion_id,
            status=status,
            actor=actor or self._exclusion_actor(),
        )
        as_of = str((self._data.get("meta") or {}).get("as_of") or "") if self._data else ""
        return {**result, "suggestions": self.plan_suggestions(as_of)}

    # ---------- Dashboard layout ----------

    def layout_preference(self) -> Dict[str, Any]:
        """Never fail the dashboard over a cosmetic preference."""
        if not self.remediation_store:
            return {"layout": RemediationStore.normalize_layout(None), "customized": False, "updated_at": None}
        try:
            return self.remediation_store.layout_preference(
                scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            )
        except Exception:
            return {"layout": RemediationStore.normalize_layout(None), "customized": False, "updated_at": None}

    def save_layout(self, layout: Mapping[str, Any]) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("Layout preferences are unavailable.")
        return self.remediation_store.save_layout_preference(
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            layout=layout,
            actor=self._exclusion_actor(),
        )

    def reset_layout(self) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("Layout preferences are unavailable.")
        return self.remediation_store.reset_layout_preference(
            scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
        )

    def _exclusion_actor(self) -> str:
        meta = (self._data or {}).get("meta", {})
        requester = meta.get("requester") if isinstance(meta.get("requester"), Mapping) else {}
        return str(
            requester.get("email")
            or self.settings.get("mcp_requester_email")
            or "Hours Recon operator"
        )

    def queue_remediation_slack(
        self,
        workstream_id: str,
        *,
        expected_version: int,
        recipient_query: str,
        reviewed_message: str,
        confirmed: bool,
    ) -> Dict[str, Any]:
        """Persist a reviewed handoff for an authenticated Glean Pi Slack MCP send."""
        if confirmed is not True:
            raise QueueValidationError("Confirm the reviewed Slack message before queueing it for Glean Pi.")
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        workstream = self.get_remediation_workstream(workstream_id)
        if not workstream:
            raise QueueValidationError("Unknown remediation workstream.")
        plan = workstream.get("execution_plan")
        if not isinstance(plan, Mapping) or workstream.get("execution_path_id") != workstream.get("selected_path_id"):
            raise QueueValidationError("Open the selected remediation path and review its current Slack handoff before queueing.")
        message = self._reviewed_slack_message(reviewed_message)
        result = self.remediation_store.queue_slack_message(
            workstream_id,
            scope_id=self._active_scope_id(),
            portfolio_id=self._active_portfolio_id(),
            account_ids=self._owned_account_ids(),
            expected_version=expected_version,
            execution_id=str(plan.get("execution_id") or ""),
            path_id=str(workstream.get("selected_path_id") or ""),
            recipient_query=recipient_query,
            message=message,
        )
        result["slack_message"] = message
        result["next_step"] = "Tell Glean Pi: send pending Hours Recon messages"
        return result

    def queue_remediation_source_action(
        self,
        workstream_id: str,
        *,
        expected_version: int,
        operation_index: int,
        proposed_fields: Mapping[str, Any],
        confirmed: bool,
    ) -> Dict[str, Any]:
        if confirmed is not True:
            raise QueueValidationError("Confirm that you reviewed the proposed fields before queueing the source action.")
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        result = self.remediation_store.queue_source_action(
            workstream_id,
            scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            account_ids=self._owned_account_ids(), expected_version=expected_version,
            operation_index=operation_index, proposed_fields=proposed_fields,
        )
        result["next_step"] = "Tell Glean Pi: execute pending Hours Recon source actions"
        return result

    def list_source_actions(self, status: str = "pending") -> List[Dict[str, Any]]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.list_source_actions(
            scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(), status=status,
            account_ids=self._owned_account_ids(),
        )

    def claim_source_action(self, outbox_id: str, *, expected_version: int) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.claim_source_action(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, account_ids=self._owned_account_ids(),
        )

    def complete_source_action(
        self, outbox_id: str, *, expected_version: int, source_links: List[str], result_summary: str,
    ) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.complete_source_action(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, source_links=source_links, result_summary=result_summary,
            account_ids=self._owned_account_ids(),
        )

    def mark_source_action_uncertain(
        self, outbox_id: str, *, expected_version: int, error: str,
    ) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.mark_source_action_uncertain(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, error=error, account_ids=self._owned_account_ids(),
        )

    def retry_source_action(
        self, outbox_id: str, *, expected_version: int, confirmed_not_applied: bool,
    ) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.retry_source_action(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, confirmed_not_applied=confirmed_not_applied,
            account_ids=self._owned_account_ids(),
        )

    def list_slack_outbox(self, status: str = "pending") -> List[Dict[str, Any]]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.list_slack_outbox(
            scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(), status=status,
            account_ids=self._owned_account_ids(),
        )

    def claim_slack_outbox(self, outbox_id: str, *, expected_version: int) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.claim_slack_outbox(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, account_ids=self._owned_account_ids(),
        )

    def complete_slack_outbox(
        self, outbox_id: str, *, expected_version: int, recipient_id: str, permalink: str,
    ) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.complete_slack_outbox(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, recipient_id=recipient_id, permalink=permalink,
            account_ids=self._owned_account_ids(),
        )

    def mark_slack_outbox_uncertain(
        self, outbox_id: str, *, expected_version: int, error: str,
    ) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.mark_slack_outbox_uncertain(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, error=error, account_ids=self._owned_account_ids(),
        )

    def retry_slack_outbox(
        self, outbox_id: str, *, expected_version: int, confirmed_not_delivered: bool,
    ) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The remediation planner is unavailable.")
        return self.remediation_store.retry_slack_outbox(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, confirmed_not_delivered=confirmed_not_delivered,
            account_ids=self._owned_account_ids(),
        )

    def refresh_after_source_pull(self) -> Dict[str, Any]:
        """Import a snapshot that a source refresh just published.

        The throttle on ``refresh`` exists to stop a person double-clicking a
        button; it must not reject the import that a minutes-long source pull was
        run for. Corrections are applied by the ordinary reconcile path, so the
        published totals here are corrected totals.
        """
        self.last_refresh_attempt = None
        return self.refresh()

    def refresh(self) -> Dict[str, Any]:
        now = monotonic()
        if self.last_refresh_attempt is not None and now - self.last_refresh_attempt < self.MIN_REFRESH_INTERVAL_SECONDS:
            raise RuntimeError("Please wait a few seconds before refreshing again.")
        if not self.lock.acquire(blocking=False):
            raise RuntimeError("A refresh is already in progress.")
        self.last_refresh_attempt = now
        try:
            report_date = business_today(self.settings["timezone"])
            if self.settings["mode"] == "demo":
                result = demo_report(self.settings["packages"], self.settings["account_aliases"], as_of=report_date)
            elif self.settings["mode"] == "mcp":
                result = self._load_mcp_report()
            else:
                salesforce_client = SalesforceClient()
                salesforce_data = salesforce_client.fetch(self.settings["requester_email"], as_of=report_date)
                rocketlane_client = RocketlaneClient()
                projects = rocketlane_client.fetch_projects()
                # Two-phase by design: fetch_projects() returns the whole
                # Rocketlane workspace, so match first and only pull time entries
                # for in-scope projects. reconcile() re-derives the same
                # deterministic map from identical inputs, so no drift results.
                project_map, _ = match_projects(
                    salesforce_data["accounts"],
                    projects,
                    self.settings["account_aliases"],
                    opportunities=salesforce_data.get("opportunities", []),
                )
                entries = rocketlane_client.fetch_time_entries(project_map.keys())
                result = reconcile(
                    salesforce_data,
                    {"projects": projects, "entries": entries},
                    package_config=self.settings["packages"],
                    account_aliases=self.settings["account_aliases"],
                    as_of=report_date,
                    mode="live",
                    governance_mode=self.settings.get("governance_mode", "observe_only"),
                    time_entry_exclusions=self._time_entry_exclusions(),
                    hours_adjustments=self._hours_adjustments(),
                    source_coverage={
                        "complete": False,
                        "accounts": True,
                        "opportunities": False,
                        "projects": True,
                        "time_entries": True,
                        "pagination_complete": True,
                    },
                )
                result["meta"]["source_metadata"] = {"salesforce": salesforce_data.get("metadata", {})}
                result["meta"]["source_retrieval_id"] = f"live-{uuid4().hex}"
                result["meta"]["source_scope_id"] = self.settings.get("remediation_scope_id") or salesforce_data.get("metadata", {}).get("instance_url") or "live-local"
                result["meta"]["source_coverage_complete"] = False
            result["meta"]["refreshed_at"] = datetime.now(timezone.utc).isoformat()
            self._observe_source(result)
            self._record_trend(result)
            if result["meta"]["mode"] in {"live", "mcp"}:
                write_cache(self.settings["cache_path"], result)
            self._data = result
            return self.data
        finally:
            self.lock.release()

    # ------------------------------------------------------------------
    # Threshold notification digests
    # ------------------------------------------------------------------

    def _notification_delivery_status(self) -> Dict[str, Any]:
        return {
            "mode": "glean_gmail_mcp_outbox",
            "available": self.remediation_store is not None,
            "notify_mode": str(self.settings.get("notify_mode", "off")).lower(),
            "sender": self.settings.get("mcp_requester_email") or "the dashboard user",
            "requires_pi_command": True,
            "command": "send pending Hours Recon digests",
            "cadence": "weekly",
            "dry_run": bool(self.settings.get("notify_dry_run")),
        }

    def notification_summary(self, result: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Digest state for the dashboard: what is pending, queued, and sent."""
        source = result if result is not None else self._data
        delivery = self._notification_delivery_status()
        if not self.remediation_store:
            return {"available": False, "delivery": delivery, "pending_crossings": [], "outbox": []}
        try:
            scope_id = self._active_scope_id(source)
            portfolio_id = self._active_portfolio_id(source)
            owned = self._owned_account_ids(source)
            pending = self.remediation_store.list_threshold_crossings(
                scope_id=scope_id, portfolio_id=portfolio_id, delivery_state="pending", account_ids=owned,
            )
            outbox = self.remediation_store.list_email_outbox(
                scope_id=scope_id, portfolio_id=portfolio_id, status=None,
            )
            visible = [
                {key: item.get(key) for key in (
                    "id", "recipient_group_key", "recipients", "digest_window_key", "crossing_count",
                    "subject", "status", "queued_at", "claimed_at", "sent_at",
                    "provider_message_id", "error", "version", "sender_email",
                )}
                for item in outbox
            ]
            return {
                "available": True,
                "delivery": delivery,
                "action_token": self.action_token,
                "digest_window": digest_window_key(business_today(self.settings["timezone"])),
                "pending_crossings": pending,
                "outbox": visible,
                "error": self.notification_error,
            }
        except Exception as exc:
            self.notification_error = f"{type(exc).__name__}: {exc}"
            return {"available": False, "delivery": delivery, "pending_crossings": [], "outbox": [],
                    "error": self.notification_error}

    def assemble_notification_digest(self) -> Dict[str, Any]:
        """Group every pending crossing into one digest per recipient.

        Idempotent per week: the outbox partial unique index rejects a second
        active digest for the same recipient group and week, so re-running this
        is safe. An empty ledger produces nothing rather than an empty email.
        """
        if not self.remediation_store:
            raise QueueError("The notification store is unavailable.")
        mode = str(self.settings.get("notify_mode", "off")).lower()
        if mode != "active":
            raise QueueValidationError(
                f"Digest assembly requires HOURS_RECON_NOTIFY_MODE=active (currently {mode})."
            )
        policy = load_policy(self.settings.get("notification_policy"))
        sender = str(self.settings.get("mcp_requester_email") or "").strip().lower()
        if not sender:
            raise QueueValidationError(
                "HOURS_RECON_MCP_REQUESTER_EMAIL must be set; it is the digest sender identity."
            )
        scope_id = self._active_scope_id()
        portfolio_id = self._active_portfolio_id()
        report_date = business_today(self.settings["timezone"])
        window = digest_window_key(report_date)
        pending = self.remediation_store.list_threshold_crossings(
            scope_id=scope_id, portfolio_id=portfolio_id, delivery_state="pending",
            account_ids=self._owned_account_ids(),
        )
        if not pending:
            return {"window": window, "queued": [], "skipped": [], "reason": "no_pending_crossings"}

        meta = (self._data or {}).get("meta", {}) if isinstance(self._data, Mapping) else {}
        note = source_note_from_meta(meta)
        queued: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        for group in group_for_digest(pending, policy=policy, aiom_email=sender):
            if group["group_key"] == "__unroutable__" or not group["recipients"]:
                skipped.append({"group_key": group["group_key"], "reason": "no_allowlisted_recipient",
                                "crossing_count": len(group["crossings"])})
                continue
            try:
                assert_allowlisted(group["recipients"], policy)
            except ValueError as exc:
                skipped.append({"group_key": group["group_key"], "reason": str(exc)})
                continue
            subject = render_subject(group["crossings"], window)
            body = render_digest(group["crossings"], window_key=window, source_note=note)
            if self.settings.get("notify_dry_run"):
                skipped.append({"group_key": group["group_key"], "reason": "dry_run",
                                "recipients": group["recipients"], "subject": subject,
                                "body_preview": body})
                continue
            try:
                row = self.remediation_store.queue_email_digest(
                    scope_id=scope_id, portfolio_id=portfolio_id,
                    recipient_group_key=group["group_key"], recipients=group["recipients"],
                    digest_window_key=window,
                    crossing_ids=[str(item["id"]) for item in group["crossings"]],
                    subject=subject, body_text=body, sender_email=sender,
                )
            except QueueConflict as exc:
                skipped.append({"group_key": group["group_key"], "reason": str(exc)})
                continue
            queued.append({key: row.get(key) for key in (
                "id", "recipient_group_key", "recipients", "digest_window_key",
                "crossing_count", "subject", "status", "version",
            )})
        return {"window": window, "queued": queued, "skipped": skipped,
                "delivery": "queued_not_sent" if queued else "nothing_queued"}

    def seed_notification_baseline(self) -> Dict[str, Any]:
        """Silent backfill: record current usage as already reported.

        Without this, enabling ``active`` on a portfolio that is already past
        several rungs would deliver a digest full of historical crossings. This
        advances every high-water mark to current usage and cancels any crossing
        still awaiting delivery, so only genuinely new movement is reported.
        """
        if not self.remediation_store:
            raise QueueError("The notification store is unavailable.")
        source = self._data
        if not isinstance(source, Mapping) or not source.get("accounts"):
            raise QueueValidationError("Load a report before seeding the notification baseline.")
        policy = load_policy(self.settings.get("notification_policy"))
        scope_id = self._active_scope_id()
        portfolio_id = self._active_portfolio_id()
        report = copy.deepcopy(dict(source))
        attach_consumption(report)
        meta = report.get("meta", {})
        retrieval_id = str(meta.get("mcp_retrieval_id") or meta.get("source_retrieval_id") or "").strip()
        if not retrieval_id:
            raise QueueValidationError("The loaded report has no retrieval ID to attribute the baseline to.")
        evaluation = detect_thresholds(
            report, self.remediation_store.load_threshold_state(scope_id=scope_id, portfolio_id=portfolio_id),
            policy=policy, coverage_complete=True, freshness=None,
        )
        # Every rung currently reached is recorded as the high-water mark, and no
        # crossing rows are created, so nothing becomes deliverable.
        observations = []
        for observation in evaluation["observations"]:
            reached = 0
            for rung in policy["ladder"]:
                if observation["pct"] is not None and float(observation["pct"]) >= rung:
                    reached = rung
            observations.append({**observation, "reached_threshold": reached, "regressed": False})
        applied = self.remediation_store.apply_notification_cycle(
            scope_id=scope_id, portfolio_id=portfolio_id, retrieval_id=f"baseline:{retrieval_id}",
            observations=observations, crossings=[], migrations=evaluation["migrations"],
            queue_crossings=False,
        )
        cancelled = self.remediation_store.cancel_pending_crossings(
            scope_id=scope_id, portfolio_id=portfolio_id, reason="seeded_baseline",
        )
        seeded = {str(item["package_id"]): item["reached_threshold"] for item in observations}
        self.remediation_store.record_baseline_seeded(
            scope_id=scope_id, portfolio_id=portfolio_id, retrieval_id=retrieval_id,
            seeded_thresholds=seeded, cancelled_crossings=cancelled,
        )
        return {
            "seeded_packages": len(observations),
            "seeded_thresholds": seeded,
            "cancelled_pending_crossings": cancelled,
            "migrated": len(applied["migrated"]),
        }

    def list_notification_outbox(self, status: Optional[str] = "pending") -> List[Dict[str, Any]]:
        if not self.remediation_store:
            raise QueueError("The notification store is unavailable.")
        return self.remediation_store.list_email_outbox(
            scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(), status=status,
        )

    def claim_notification_digest(self, outbox_id: str, *, expected_version: int) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The notification store is unavailable.")
        policy = load_policy(self.settings.get("notification_policy"))
        row = self.remediation_store.claim_email_outbox(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version,
        )
        # Re-check the allowlist at claim time: policy may have changed between
        # queueing and delivery, and this is the last gate before an external send.
        assert_allowlisted(row.get("recipients") or [], policy)
        row["expected_sender"] = str(self.settings.get("mcp_requester_email") or "").strip().lower()
        return row

    def complete_notification_digest(self, outbox_id: str, *, expected_version: int, provider_message_id: str) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The notification store is unavailable.")
        return self.remediation_store.complete_email_outbox(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, provider_message_id=provider_message_id,
        )

    def mark_notification_digest_uncertain(self, outbox_id: str, *, expected_version: int, error: str) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The notification store is unavailable.")
        return self.remediation_store.mark_email_outbox_uncertain(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, error=error,
        )

    def retry_notification_digest(self, outbox_id: str, *, expected_version: int, confirmed_not_delivered: bool) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The notification store is unavailable.")
        return self.remediation_store.retry_email_outbox(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version, confirmed_not_delivered=confirmed_not_delivered,
        )

    def cancel_notification_digest(self, outbox_id: str, *, expected_version: int) -> Dict[str, Any]:
        if not self.remediation_store:
            raise QueueError("The notification store is unavailable.")
        return self.remediation_store.cancel_email_outbox(
            outbox_id, scope_id=self._active_scope_id(), portfolio_id=self._active_portfolio_id(),
            expected_version=expected_version,
        )
