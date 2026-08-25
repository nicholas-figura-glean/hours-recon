"""Private SQLite persistence for remediation workstreams and account instances."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from .evidence import TIER_RANK
from .remediation import METRIC_FIELDS, PRIORITY_RANK, build_workstreams, format_slack_followup

SCHEMA_VERSION = 10
ACTIVE_WORKSTREAM_STATUSES = {"open", "acknowledged", "in_progress", "pending_validation", "snoozed"}

# Rocketlane-independent notification vocabulary. Crossing rows are the durable
# ledger; the outbox is only a delivery attempt over them.
CROSSING_DELIVERY_STATES = {"pending", "queued", "sent", "cancelled"}
EMAIL_OUTBOX_STATUSES = {"pending", "sending", "sent", "needs_review", "cancelled"}

# Brokering asks share the Slack outbox lifecycle: queued locally, claimed before
# the external call, and only ever 'sent' against a real permalink.
BROKERING_STATUSES = {"pending", "sending", "sent", "needs_review", "cancelled"}
BROKERING_ACTIVE = {"pending", "sending", "needs_review"}
OUTREACH_STATUSES = {"pending", "sending", "sent", "needs_review", "cancelled"}
OUTREACH_CHANNELS = {"slack", "email"}


class QueueError(RuntimeError):
    pass


class QueueConflict(QueueError):
    pass


class QueueValidationError(QueueError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _loads(value: Any, fallback: Any) -> Any:
    if value in (None, ""):
        return fallback
    try:
        return json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return fallback


def _tier_meets(current: Any, target: Any) -> bool:
    return TIER_RANK.get(str(current), 99) <= TIER_RANK.get(str(target), 0)


class RemediationStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = DELETE")
        return connection

    def _initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)
        connection = self._connect()
        try:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version not in {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, SCHEMA_VERSION}:
                raise QueueError(f"Unsupported remediation database schema version {version}.")
            if version == 1:
                # The workstream planner intentionally starts clean: v1 cases had no
                # workstream grouping or path semantics, so pretending to
                # migrate their workflow state would create misleading data.
                connection.executescript(
                    """
                    DROP TABLE IF EXISTS observations;
                    DROP TABLE IF EXISTS events;
                    DROP TABLE IF EXISTS gaps;
                    DROP TABLE IF EXISTS cases;
                    DROP TABLE IF EXISTS queue_runs;
                    PRAGMA user_version = 0;
                    """
                )
                connection.commit()
                version = 0
            if version == 0:
                connection.executescript(
                    """
                    CREATE TABLE planner_runs (
                        scope_id TEXT NOT NULL,
                        portfolio_id TEXT NOT NULL,
                        retrieval_id TEXT NOT NULL,
                        observed_at TEXT NOT NULL,
                        report_as_of TEXT NOT NULL,
                        coverage_complete INTEGER NOT NULL,
                        report_digest TEXT,
                        workstream_count INTEGER NOT NULL,
                        instance_count INTEGER NOT NULL,
                        PRIMARY KEY(scope_id, portfolio_id, retrieval_id)
                    );

                    CREATE TABLE workstreams (
                        fingerprint TEXT PRIMARY KEY,
                        scope_id TEXT NOT NULL,
                        portfolio_id TEXT NOT NULL,
                        policy_version TEXT NOT NULL,
                        family TEXT NOT NULL,
                        group_key TEXT NOT NULL,
                        title TEXT NOT NULL,
                        dimensions_json TEXT NOT NULL,
                        reason_codes_json TEXT NOT NULL,
                        status TEXT NOT NULL,
                        priority TEXT,
                        route TEXT NOT NULL,
                        primary_owner TEXT,
                        required_partners_json TEXT NOT NULL,
                        minimum_target_tier TEXT NOT NULL,
                        due_on TEXT,
                        paths_json TEXT NOT NULL,
                        recommended_path_id TEXT NOT NULL,
                        recommendation_reason TEXT NOT NULL,
                        selected_path_id TEXT NOT NULL,
                        selected_target_tier TEXT NOT NULL,
                        selected_path_json TEXT NOT NULL,
                        assignee TEXT,
                        slack_recipient TEXT,
                        slack_prepared_at TEXT,
                        slack_copied_at TEXT,
                        slack_recipient_id TEXT,
                        slack_channel_id TEXT,
                        slack_message_ts TEXT,
                        slack_permalink TEXT,
                        slack_sent_at TEXT,
                        slack_sent_path_id TEXT,
                        slack_outbox_id TEXT,
                        slack_client_msg_id TEXT,
                        slack_message_sha256 TEXT,
                        execution_plan_json TEXT,
                        execution_path_id TEXT,
                        execution_prepared_at TEXT,
                        mcp_request_copied_at TEXT,
                        impact_json TEXT NOT NULL,
                        affected_instance_count INTEGER NOT NULL DEFAULT 0,
                        active_instance_count INTEGER NOT NULL DEFAULT 0,
                        first_seen TEXT NOT NULL,
                        last_seen TEXT NOT NULL,
                        last_retrieval_id TEXT NOT NULL,
                        regression_count INTEGER NOT NULL DEFAULT 0,
                        waiver_reason TEXT,
                        waiver_expires_on TEXT,
                        waiver_approved_by TEXT,
                        snoozed_until TEXT,
                        version INTEGER NOT NULL DEFAULT 1,
                        UNIQUE(scope_id, portfolio_id, family, group_key)
                    );

                    CREATE TABLE instances (
                        fingerprint TEXT PRIMARY KEY,
                        workstream_fingerprint TEXT NOT NULL REFERENCES workstreams(fingerprint) ON DELETE CASCADE,
                        scope_id TEXT NOT NULL,
                        portfolio_id TEXT NOT NULL,
                        account_id TEXT NOT NULL,
                        account_name TEXT,
                        dimension TEXT NOT NULL,
                        current_tier TEXT NOT NULL,
                        last_governed_tier TEXT,
                        reason_code TEXT,
                        summary TEXT,
                        governance_status TEXT NOT NULL,
                        priority TEXT NOT NULL,
                        minimum_target_tier TEXT NOT NULL,
                        due_on TEXT,
                        first_seen TEXT NOT NULL,
                        last_seen TEXT NOT NULL,
                        last_retrieval_id TEXT NOT NULL,
                        evidence_hash TEXT NOT NULL,
                        evidence_json TEXT NOT NULL,
                        regression_count INTEGER NOT NULL DEFAULT 0,
                        version INTEGER NOT NULL DEFAULT 1,
                        UNIQUE(scope_id, portfolio_id, account_id, dimension)
                    );

                    CREATE TABLE slack_outbox (
                        id TEXT PRIMARY KEY,
                        workstream_fingerprint TEXT NOT NULL REFERENCES workstreams(fingerprint) ON DELETE CASCADE,
                        scope_id TEXT NOT NULL,
                        portfolio_id TEXT NOT NULL,
                        execution_id TEXT NOT NULL,
                        path_id TEXT NOT NULL,
                        recipient_query TEXT NOT NULL,
                        recipient_id TEXT,
                        message_text TEXT NOT NULL,
                        message_sha256 TEXT NOT NULL,
                        status TEXT NOT NULL,
                        queued_at TEXT NOT NULL,
                        claimed_at TEXT,
                        sent_at TEXT,
                        permalink TEXT,
                        error TEXT,
                        version INTEGER NOT NULL DEFAULT 1
                    );

                    CREATE TABLE observations (
                        scope_id TEXT NOT NULL,
                        portfolio_id TEXT NOT NULL,
                        retrieval_id TEXT NOT NULL,
                        instance_fingerprint TEXT NOT NULL REFERENCES instances(fingerprint) ON DELETE CASCADE,
                        workstream_fingerprint TEXT NOT NULL REFERENCES workstreams(fingerprint) ON DELETE CASCADE,
                        observed_at TEXT NOT NULL,
                        evidence_hash TEXT NOT NULL,
                        evidence_json TEXT NOT NULL,
                        PRIMARY KEY(scope_id, portfolio_id, retrieval_id, instance_fingerprint),
                        FOREIGN KEY(scope_id, portfolio_id, retrieval_id)
                            REFERENCES planner_runs(scope_id, portfolio_id, retrieval_id) ON DELETE CASCADE
                    );

                    CREATE TABLE events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        workstream_fingerprint TEXT NOT NULL REFERENCES workstreams(fingerprint) ON DELETE CASCADE,
                        instance_fingerprint TEXT REFERENCES instances(fingerprint) ON DELETE CASCADE,
                        event_type TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    );

                    CREATE INDEX idx_workstreams_scope_portfolio_status
                        ON workstreams(scope_id, portfolio_id, status);
                    CREATE INDEX idx_workstreams_route_priority
                        ON workstreams(scope_id, portfolio_id, route, priority, status);
                    CREATE INDEX idx_instances_workstream_status
                        ON instances(workstream_fingerprint, governance_status);
                    CREATE INDEX idx_instances_owner
                        ON instances(scope_id, portfolio_id, account_id);
                    CREATE INDEX idx_events_workstream
                        ON events(workstream_fingerprint, id);
                    CREATE INDEX idx_slack_outbox_scope_status
                        ON slack_outbox(scope_id, portfolio_id, status, queued_at);
                    CREATE UNIQUE INDEX idx_slack_outbox_recipient_active
                        ON slack_outbox(workstream_fingerprint, recipient_query COLLATE NOCASE)
                        WHERE status IN ('pending', 'sending', 'needs_review');
                    PRAGMA user_version = 3;
                    """
                )
                connection.commit()
                version = SCHEMA_VERSION
            workstream_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(workstreams)").fetchall()}
            for column in (
                "slack_copied_at", "slack_recipient_id", "slack_channel_id", "slack_message_ts",
                "slack_permalink", "slack_sent_at", "slack_sent_path_id", "slack_outbox_id", "slack_client_msg_id",
                "slack_message_sha256", "execution_plan_json", "execution_path_id",
                "execution_prepared_at", "mcp_request_copied_at",
            ):
                if version in {2, 4, 5, 6, 7, 8, 9, SCHEMA_VERSION} and column not in workstream_columns:
                    connection.execute(f"ALTER TABLE workstreams ADD COLUMN {column} TEXT")
            instance_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(instances)").fetchall()}
            if version in {2, 4, 5, 6, 7, 8, 9, SCHEMA_VERSION} and "last_governed_tier" not in instance_columns:
                connection.execute("ALTER TABLE instances ADD COLUMN last_governed_tier TEXT")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS slack_outbox (
                    id TEXT PRIMARY KEY,
                    workstream_fingerprint TEXT NOT NULL REFERENCES workstreams(fingerprint) ON DELETE CASCADE,
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    execution_id TEXT NOT NULL,
                    path_id TEXT NOT NULL,
                    recipient_query TEXT NOT NULL,
                    recipient_id TEXT,
                    message_text TEXT NOT NULL,
                    message_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    queued_at TEXT NOT NULL,
                    claimed_at TEXT,
                    sent_at TEXT,
                    permalink TEXT,
                    error TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS idx_slack_outbox_scope_status
                    ON slack_outbox(scope_id, portfolio_id, status, queued_at);
                DROP INDEX IF EXISTS idx_slack_outbox_one_active;
                CREATE UNIQUE INDEX IF NOT EXISTS idx_slack_outbox_recipient_active
                    ON slack_outbox(workstream_fingerprint, recipient_query COLLATE NOCASE)
                    WHERE status IN ('pending', 'sending', 'needs_review');
                CREATE TABLE IF NOT EXISTS source_action_outbox (
                    id TEXT PRIMARY KEY,
                    workstream_fingerprint TEXT NOT NULL REFERENCES workstreams(fingerprint) ON DELETE CASCADE,
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    execution_id TEXT NOT NULL,
                    path_id TEXT NOT NULL,
                    operation_index INTEGER NOT NULL,
                    system TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    object_name TEXT NOT NULL,
                    record_ids_json TEXT NOT NULL,
                    proposed_fields_json TEXT NOT NULL,
                    preflight_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    queued_at TEXT NOT NULL,
                    claimed_at TEXT,
                    completed_at TEXT,
                    source_links_json TEXT,
                    result_summary TEXT,
                    error TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS idx_source_action_outbox_scope_status
                    ON source_action_outbox(scope_id, portfolio_id, status, queued_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_source_action_outbox_active_operation
                    ON source_action_outbox(workstream_fingerprint, operation_index)
                    WHERE status IN ('pending', 'executing', 'needs_review');
                -- Time entries the operator has accepted as unfixable. These suppress
                -- data-quality flagging only; they never change billed hours. signals_json
                -- records what was wrong at exclusion time so a NEW problem can re-flag.
                CREATE TABLE IF NOT EXISTS time_entry_exclusions (
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    entry_id TEXT NOT NULL,
                    entry_date TEXT,
                    signals_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    excluded_by TEXT NOT NULL,
                    excluded_at TEXT NOT NULL,
                    restored_at TEXT,
                    restored_by TEXT,
                    version INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (scope_id, portfolio_id, entry_id)
                );
                CREATE INDEX IF NOT EXISTS idx_time_entry_exclusions_active
                    ON time_entry_exclusions(scope_id, portfolio_id, account_id)
                    WHERE restored_at IS NULL;
                CREATE TABLE IF NOT EXISTS layout_preferences (
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    layout_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    PRIMARY KEY (scope_id, portfolio_id)
                );
                -- Threshold notification state. Three tables, deliberately separate:
                --
                --   threshold_state      monotonic high-water mark per package entitlement.
                --                        Answers "has this rung ever been reported".
                --   threshold_crossings  durable ledger of detected crossings. A weekly
                --                        digest delivers days after detection, so the
                --                        crossing must outlive the detection run; marking
                --                        the high-water mark without this row would lose
                --                        the notification if delivery later failed.
                --   email_outbox         one delivery attempt per recipient per week.
                --
                -- Notification events use their own table because events.workstream_fingerprint
                -- is NOT NULL and references workstreams; threshold crossings are not
                -- workstream-scoped, so reusing that table would require a fake parent row.
                CREATE TABLE IF NOT EXISTS threshold_state (
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    package_id TEXT NOT NULL,
                    entitlement_key TEXT NOT NULL,
                    economic_key TEXT NOT NULL,
                    high_water_threshold INTEGER NOT NULL DEFAULT 0,
                    high_water_pct REAL NOT NULL DEFAULT 0,
                    last_pct REAL,
                    last_consumed_hours REAL,
                    last_sold_hours REAL,
                    regression_count INTEGER NOT NULL DEFAULT 0,
                    last_retrieval_id TEXT,
                    last_evaluated_at TEXT NOT NULL,
                    PRIMARY KEY (scope_id, portfolio_id, account_id, package_id, entitlement_key)
                );
                CREATE INDEX IF NOT EXISTS idx_threshold_state_economic
                    ON threshold_state(scope_id, portfolio_id, account_id, economic_key);
                CREATE TABLE IF NOT EXISTS threshold_crossings (
                    id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    account_name TEXT NOT NULL,
                    account_owner_email TEXT,
                    package_id TEXT NOT NULL,
                    package_label TEXT NOT NULL,
                    entitlement_key TEXT NOT NULL,
                    threshold INTEGER NOT NULL,
                    pct REAL NOT NULL,
                    consumed_hours REAL NOT NULL,
                    sold_hours REAL NOT NULL,
                    remaining_hours REAL NOT NULL,
                    expiration_date TEXT,
                    days_to_expiration INTEGER,
                    overage_hours REAL NOT NULL DEFAULT 0,
                    unapproved_hours REAL NOT NULL DEFAULT 0,
                    entitlement_changed INTEGER NOT NULL DEFAULT 0,
                    skipped_rungs_json TEXT NOT NULL DEFAULT '[]',
                    detected_at TEXT NOT NULL,
                    detected_retrieval_id TEXT NOT NULL,
                    delivery_state TEXT NOT NULL,
                    outbox_id TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                );
                -- One rung per entitlement, ever. Enforced by the database rather
                -- than by logic, so a re-detection can never duplicate a crossing.
                CREATE UNIQUE INDEX IF NOT EXISTS idx_crossing_unique
                    ON threshold_crossings(scope_id, portfolio_id, account_id,
                                           package_id, entitlement_key, threshold);
                CREATE INDEX IF NOT EXISTS idx_crossing_delivery
                    ON threshold_crossings(scope_id, portfolio_id, delivery_state, detected_at);
                CREATE TABLE IF NOT EXISTS email_outbox (
                    id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    recipient_group_key TEXT NOT NULL,
                    recipients_json TEXT NOT NULL,
                    digest_window_key TEXT NOT NULL,
                    crossing_ids_json TEXT NOT NULL,
                    crossing_count INTEGER NOT NULL,
                    subject TEXT NOT NULL,
                    body_text TEXT NOT NULL,
                    body_sha256 TEXT NOT NULL,
                    sender_email TEXT NOT NULL,
                    status TEXT NOT NULL,
                    queued_at TEXT NOT NULL,
                    claimed_at TEXT,
                    sent_at TEXT,
                    provider_message_id TEXT,
                    error TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_email_outbox_active_digest
                    ON email_outbox(scope_id, portfolio_id, recipient_group_key, digest_window_key)
                    WHERE status IN ('pending', 'sending', 'needs_review');
                CREATE INDEX IF NOT EXISTS idx_email_outbox_status
                    ON email_outbox(scope_id, portfolio_id, status, queued_at);
                CREATE TABLE IF NOT EXISTS notification_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_notification_events_scope
                    ON notification_events(scope_id, portfolio_id, created_at);
                -- Plan suggestions proposed by Glean Pi from a planning brief.
                -- brief_digest binds a suggestion to the hours it answered, so a
                -- plan built against last week's data reads as stale instead of
                -- quietly wrong. Nothing here is ever sent or written to a source.
                CREATE TABLE IF NOT EXISTS planning_suggestions (
                    id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    brief_digest TEXT NOT NULL,
                    brief_as_of TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    account_name TEXT NOT NULL,
                    package_id TEXT NOT NULL,
                    hours REAL NOT NULL,
                    scheduled_for TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    citations_json TEXT NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    decided_by TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS idx_planning_suggestions_scope
                    ON planning_suggestions(scope_id, portfolio_id, status, scheduled_for);
                -- Conceded accounts: hours the operator has decided not to chase.
                -- Deliberately a planning decision only. The conceded hours stay in
                -- at_risk_hours and every reconciled total, because letting a
                -- concession reduce a reported loss would turn this dashboard into
                -- a way to make bad news disappear. Planning views exclude them;
                -- accounting views never do.
                CREATE TABLE IF NOT EXISTS concessions (
                    id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    account_name TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    hours_at_concession REAL NOT NULL,
                    first_deadline TEXT,
                    created_at TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    released_at TEXT,
                    released_by TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                );
                -- One active concession per account per scope. A released one keeps
                -- its row so the decision history survives.
                CREATE UNIQUE INDEX IF NOT EXISTS idx_concessions_active
                    ON concessions(scope_id, portfolio_id, account_id)
                    WHERE released_at IS NULL;
                -- Outstanding-hours corrections. Unlike a concession, this DOES
                -- reduce reported remaining and at-risk hours, because it asserts
                -- a different fact: the hours were already delivered and the
                -- source record is wrong, usually because time was never logged.
                -- A concession says "I will not chase these hours" and must never
                -- shrink a reported loss; a correction says "these hours do not
                -- exist" and must, or the dashboard reports work as outstanding
                -- forever. The guardrails that keep the distinction honest:
                -- sold_hours and billed_hours are never touched and stay source
                -- truth, a reason is mandatory, the observed source value is
                -- captured at entry time, and cleared rows are retained.
                CREATE TABLE IF NOT EXISTS hours_adjustments (
                    id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    account_name TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    -- Stored as a delta, never as a target. A pinned target would
                    -- silently swallow genuine later delivery and newly sold
                    -- packages; a delta keeps tracking the source as it moves.
                    adjustment_hours REAL NOT NULL,
                    corrected_hours REAL NOT NULL,
                    observed_remaining_hours REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    cleared_at TEXT,
                    cleared_by TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                );
                -- One active correction per account per scope. A cleared one keeps
                -- its row so the decision history survives.
                CREATE UNIQUE INDEX IF NOT EXISTS idx_hours_adjustments_active
                    ON hours_adjustments(scope_id, portfolio_id, account_id)
                    WHERE cleared_at IS NULL;
                -- Brokering asks: "can you take Nh on this client in week W?".
                -- Separate from slack_outbox because that table is bound to a
                -- remediation workstream by foreign key, and a request for
                -- delivery capacity is not a data-quality defect. The lifecycle is
                -- deliberately identical: queued locally, claimed before the
                -- external call, and marked sent only against a real permalink.
                CREATE TABLE IF NOT EXISTS brokering_outbox (
                    id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    account_name TEXT NOT NULL,
                    week_start TEXT,
                    hours REAL NOT NULL,
                    phase TEXT,
                    recipient_query TEXT NOT NULL,
                    recipient_id TEXT,
                    message_text TEXT NOT NULL,
                    message_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    queued_at TEXT NOT NULL,
                    claimed_at TEXT,
                    sent_at TEXT,
                    permalink TEXT,
                    error TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS idx_brokering_outbox_scope_status
                    ON brokering_outbox(scope_id, portfolio_id, status, queued_at);
                -- One live ask per person per client per week. Asking the same
                -- person twice for the same week is the failure mode here.
                CREATE UNIQUE INDEX IF NOT EXISTS idx_brokering_outbox_active
                    ON brokering_outbox(
                        scope_id, portfolio_id, account_id, week_start,
                        recipient_query COLLATE NOCASE
                    )
                    WHERE status IN ('pending', 'sending', 'needs_review');
                -- Weekly partner and client outreach. Both channels use one
                -- lifecycle, but delivery remains channel-specific in Glean Pi.
                CREATE TABLE IF NOT EXISTS outreach_outbox (
                    id TEXT PRIMARY KEY,
                    draft_id TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    portfolio_id TEXT NOT NULL,
                    channel TEXT NOT NULL CHECK(channel IN ('slack','email')),
                    kind TEXT NOT NULL,
                    recipient_query TEXT NOT NULL,
                    recipients_json TEXT NOT NULL,
                    recipient_name TEXT NOT NULL,
                    subject TEXT,
                    body_text TEXT NOT NULL,
                    body_sha256 TEXT NOT NULL,
                    account_ids_json TEXT NOT NULL,
                    basis_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    queued_at TEXT NOT NULL,
                    claimed_at TEXT,
                    sent_at TEXT,
                    provider_message_id TEXT,
                    permalink TEXT,
                    error TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS idx_outreach_outbox_scope_status
                    ON outreach_outbox(scope_id, portfolio_id, channel, status, queued_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_outreach_outbox_active_draft
                    ON outreach_outbox(scope_id, portfolio_id, draft_id)
                    WHERE status IN ('pending', 'sending', 'needs_review');
                PRAGMA user_version = 10;
                """
            )
            connection.commit()
        finally:
            connection.close()
        os.chmod(self.path, 0o600)

    @staticmethod
    def _event(
        connection: sqlite3.Connection,
        *,
        workstream_id: str,
        instance_id: Optional[str],
        event_type: str,
        actor: str,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> None:
        connection.execute(
            """INSERT INTO events(workstream_fingerprint, instance_fingerprint, event_type, actor, created_at, payload_json)
               VALUES(?,?,?,?,?,?)""",
            (workstream_id, instance_id, event_type, actor, _utc_now(), _json(dict(payload or {}))),
        )

    @staticmethod
    def _current_tiers(report: Mapping[str, Any]) -> Dict[Tuple[str, str], str]:
        result: Dict[Tuple[str, str], str] = {}
        for account in report.get("accounts", []):
            account_id = str(account.get("id") or "")
            dimensions = (account.get("governance") or {}).get("dimensions") or {}
            for dimension, evidence in dimensions.items():
                if account_id and isinstance(evidence, Mapping) and evidence.get("tier"):
                    result[(account_id, str(dimension))] = str(evidence["tier"])
        return result

    def observe(
        self,
        report: Mapping[str, Any],
        *,
        retrieval_id: str,
        scope_id: str,
        coverage_complete: bool,
        report_digest: Optional[str] = None,
        portfolio_id: str = "local-default",
    ) -> Dict[str, Any]:
        if not retrieval_id:
            raise QueueValidationError("A source retrieval ID is required.")
        if not scope_id or not portfolio_id:
            raise QueueValidationError("Scope and portfolio identities are required.")
        coverage_complete = coverage_complete is True
        workstreams = build_workstreams(report, scope_id=scope_id, portfolio_id=portfolio_id)
        instances = [item for workstream in workstreams for item in workstream.get("instances", [])]
        account_ids = {str(item.get("id")) for item in report.get("accounts", []) if item.get("id")}
        current_tiers = self._current_tiers(report)
        observed_at = _utc_now()
        report_as_of = str(report.get("meta", {}).get("as_of") or "")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing_run = connection.execute(
                """SELECT retrieval_id FROM planner_runs
                   WHERE scope_id=? AND portfolio_id=? AND retrieval_id=?""",
                (scope_id, portfolio_id, retrieval_id),
            ).fetchone()
            if existing_run:
                connection.rollback()
                return {
                    "new_source_observation": False,
                    "revalidation_performed": False,
                    "reason": "same_retrieval_id",
                    "retrieval_id": retrieval_id,
                }

            connection.execute(
                """INSERT INTO planner_runs(
                       scope_id, portfolio_id, retrieval_id, observed_at, report_as_of,
                       coverage_complete, report_digest, workstream_count, instance_count
                   ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    scope_id, portfolio_id, retrieval_id, observed_at, report_as_of,
                    int(coverage_complete), report_digest, len(workstreams), len(instances),
                ),
            )
            seen_instance_ids: Set[str] = set()
            touched_workstream_ids: Set[str] = set()

            for candidate in workstreams:
                workstream_id = str(candidate["fingerprint"])
                touched_workstream_ids.add(workstream_id)
                existing = connection.execute(
                    "SELECT * FROM workstreams WHERE fingerprint=?", (workstream_id,)
                ).fetchone()
                candidate_paths = list(candidate.get("paths") or [])
                recommended_id = str(candidate["recommended_path_id"])
                recommended_path = next(item for item in candidate_paths if str(item.get("id")) == recommended_id)
                if existing:
                    selected_id = str(existing["selected_path_id"] or "")
                    valid_selected = next((item for item in candidate_paths if str(item.get("id")) == selected_id), None)
                    if valid_selected is None:
                        selected_id = recommended_id
                        selected_path = recommended_path
                        selected_target = str(recommended_path["target_tier"])
                        self._event(
                            connection, workstream_id=workstream_id, instance_id=None,
                            event_type="selected_path_replaced_by_policy", actor="system",
                            payload={"retrieval_id": retrieval_id, "selected_path_id": selected_id},
                        )
                    else:
                        # Keep the original selected snapshot for auditability;
                        # current alternatives remain in paths_json.
                        selected_path = _loads(existing["selected_path_json"], valid_selected)
                        selected_target = str(existing["selected_target_tier"] or valid_selected["target_tier"])
                    old_due = str(existing["due_on"] or "")
                    candidate_due = str(candidate.get("due_on") or "")
                    due_on = min(old_due, candidate_due) if old_due and candidate_due else old_due or candidate_due or None
                    status = str(existing["status"])
                    event_type = "workstream_updated"
                    if status == "pending_validation" and coverage_complete:
                        status = "in_progress"
                        event_type = "validation_failed"
                    elif status == "pending_validation":
                        event_type = "incomplete_retrieval_preserved_validation"
                    connection.execute(
                        """UPDATE slack_outbox SET status='cancelled', message_text='',
                           error='Superseded by a new source observation', version=version+1
                           WHERE workstream_fingerprint=? AND status='pending'""",
                        (workstream_id,),
                    )
                    connection.execute(
                        """UPDATE source_action_outbox SET status='cancelled',
                           error='Superseded by a new source observation', version=version+1
                           WHERE workstream_fingerprint=? AND status='pending'""",
                        (workstream_id,),
                    )
                    connection.execute(
                        """UPDATE workstreams SET policy_version=?, title=?, dimensions_json=?, reason_codes_json=?,
                           status=?, priority=?, route=?, primary_owner=?, required_partners_json=?, minimum_target_tier=?,
                           due_on=?, paths_json=?, recommended_path_id=?, recommendation_reason=?, selected_path_id=?,
                           selected_target_tier=?, selected_path_json=?, impact_json=?, affected_instance_count=?,
                           last_seen=?, last_retrieval_id=?, execution_plan_json=NULL, execution_path_id=NULL,
                           execution_prepared_at=NULL, mcp_request_copied_at=NULL, slack_prepared_at=NULL,
                           slack_copied_at=NULL, slack_recipient_id=NULL, slack_channel_id=NULL,
                           slack_message_ts=NULL, slack_permalink=NULL, slack_sent_at=NULL,
                           slack_sent_path_id=NULL, slack_outbox_id=NULL, slack_client_msg_id=NULL, slack_message_sha256=NULL,
                           version=version+1 WHERE fingerprint=?""",
                        (
                            candidate["policy_version"], candidate["title"], _json(candidate["dimensions"]),
                            _json(candidate["reason_codes"]), status, candidate["priority"], candidate["route"],
                            candidate["primary_owner"], _json(candidate["required_partners"]),
                            candidate["minimum_target_tier"], due_on, _json(candidate_paths), recommended_id,
                            candidate["recommendation_reason"], selected_id, selected_target, _json(selected_path),
                            _json(candidate["impact"]), len(candidate.get("instances", [])), observed_at,
                            retrieval_id, workstream_id,
                        ),
                    )
                    self._event(
                        connection, workstream_id=workstream_id, instance_id=None,
                        event_type=event_type, actor="system", payload={"retrieval_id": retrieval_id},
                    )
                else:
                    connection.execute(
                        """INSERT INTO workstreams(
                               fingerprint, scope_id, portfolio_id, policy_version, family, group_key, title,
                               dimensions_json, reason_codes_json, status, priority, route, primary_owner,
                               required_partners_json, minimum_target_tier, due_on, paths_json,
                               recommended_path_id, recommendation_reason, selected_path_id,
                               selected_target_tier, selected_path_json, impact_json, affected_instance_count,
                               active_instance_count, first_seen, last_seen, last_retrieval_id
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            workstream_id, scope_id, portfolio_id, candidate["policy_version"], candidate["family"],
                            candidate["group_key"], candidate["title"], _json(candidate["dimensions"]),
                            _json(candidate["reason_codes"]), "open", candidate["priority"], candidate["route"],
                            candidate["primary_owner"], _json(candidate["required_partners"]),
                            candidate["minimum_target_tier"], candidate["due_on"], _json(candidate_paths),
                            recommended_id, candidate["recommendation_reason"], recommended_id,
                            recommended_path["target_tier"], _json(recommended_path), _json(candidate["impact"]),
                            len(candidate.get("instances", [])), len(candidate.get("instances", [])),
                            observed_at, observed_at, retrieval_id,
                        ),
                    )
                    self._event(
                        connection, workstream_id=workstream_id, instance_id=None,
                        event_type="workstream_created", actor="system",
                        payload={"retrieval_id": retrieval_id, "recommended_path_id": recommended_id},
                    )

                for item in candidate.get("instances", []):
                    instance_id = str(item["fingerprint"])
                    seen_instance_ids.add(instance_id)
                    previous = connection.execute(
                        "SELECT * FROM instances WHERE fingerprint=?", (instance_id,)
                    ).fetchone()
                    governance_status = "open"
                    regression_count = 0
                    event_type = "instance_detected"
                    if previous:
                        old_workstream_id = str(previous["workstream_fingerprint"])
                        touched_workstream_ids.add(old_workstream_id)
                        governance_status = str(previous["governance_status"])
                        regression_count = int(previous["regression_count"])
                        if governance_status == "governed":
                            if coverage_complete:
                                governance_status = "open"
                                regression_count += 1
                                event_type = "instance_regressed"
                            else:
                                event_type = "incomplete_retrieval_preserved_governed"
                        else:
                            event_type = "instance_updated"
                        old_due = str(previous["due_on"] or "")
                        candidate_due = str(item.get("due_on") or "")
                        due_on = min(old_due, candidate_due) if old_due and candidate_due else old_due or candidate_due or None
                        connection.execute(
                            """UPDATE instances SET workstream_fingerprint=?, account_name=?, current_tier=?, reason_code=?,
                               summary=?, governance_status=?, priority=?, minimum_target_tier=?, due_on=?, last_seen=?,
                               last_retrieval_id=?, evidence_hash=?, evidence_json=?, regression_count=?, version=version+1
                               WHERE fingerprint=?""",
                            (
                                workstream_id, item.get("account_name"), item["current_tier"], item["reason_code"],
                                item.get("summary"), governance_status, item["priority"], item["minimum_target_tier"],
                                due_on, observed_at, retrieval_id, item["evidence_hash"], _json(item["evidence"]),
                                regression_count, instance_id,
                            ),
                        )
                        if old_workstream_id != workstream_id:
                            event_type = "instance_regrouped"
                    else:
                        connection.execute(
                            """INSERT INTO instances(
                                   fingerprint, workstream_fingerprint, scope_id, portfolio_id, account_id, account_name,
                                   dimension, current_tier, reason_code, summary, governance_status, priority,
                                   minimum_target_tier, due_on, first_seen, last_seen, last_retrieval_id,
                                   evidence_hash, evidence_json
                               ) VALUES(?,?,?,?,?,?,?,?,?,?,'open',?,?,?,?,?,?,?,?)""",
                            (
                                instance_id, workstream_id, scope_id, portfolio_id, item["account_id"],
                                item.get("account_name"), item["dimension"], item["current_tier"], item["reason_code"],
                                item.get("summary"), item["priority"], item["minimum_target_tier"], item["due_on"],
                                observed_at, observed_at, retrieval_id, item["evidence_hash"], _json(item["evidence"]),
                            ),
                        )
                    connection.execute(
                        """INSERT INTO observations(
                               scope_id, portfolio_id, retrieval_id, instance_fingerprint, workstream_fingerprint,
                               observed_at, evidence_hash, evidence_json
                           ) VALUES(?,?,?,?,?,?,?,?)""",
                        (
                            scope_id, portfolio_id, retrieval_id, instance_id, workstream_id, observed_at,
                            item["evidence_hash"], _json(item["evidence"]),
                        ),
                    )
                    self._event(
                        connection, workstream_id=workstream_id, instance_id=instance_id,
                        event_type=event_type, actor="system",
                        payload={"retrieval_id": retrieval_id, "tier": item["current_tier"], "reason_code": item["reason_code"]},
                    )

            if coverage_complete and account_ids:
                placeholders = ",".join("?" for _ in account_ids)
                existing_instances = connection.execute(
                    f"""SELECT * FROM instances WHERE scope_id=? AND portfolio_id=?
                        AND account_id IN ({placeholders})""",
                    (scope_id, portfolio_id, *sorted(account_ids)),
                ).fetchall()
                for row in existing_instances:
                    instance_id = str(row["fingerprint"])
                    if instance_id in seen_instance_ids:
                        continue
                    current_tier = current_tiers.get((str(row["account_id"]), str(row["dimension"])))
                    if not current_tier or not _tier_meets(current_tier, row["minimum_target_tier"]):
                        continue
                    touched_workstream_ids.add(str(row["workstream_fingerprint"]))
                    if row["governance_status"] != "governed" or str(row["current_tier"]) != current_tier:
                        connection.execute(
                            """UPDATE instances SET governance_status='governed', current_tier=?, last_governed_tier=?,
                               last_seen=?, last_retrieval_id=?, version=version+1 WHERE fingerprint=?""",
                            (current_tier, current_tier, observed_at, retrieval_id, instance_id),
                        )
                        self._event(
                            connection, workstream_id=str(row["workstream_fingerprint"]), instance_id=instance_id,
                            event_type="instance_governed_by_revalidation", actor="system",
                            payload={"retrieval_id": retrieval_id, "tier": current_tier},
                        )

            for workstream_id in touched_workstream_ids:
                self._recompute_workstream(connection, workstream_id, coverage_complete=coverage_complete)
            connection.commit()
            os.chmod(self.path, 0o600)
            return {
                "new_source_observation": True,
                "revalidation_performed": coverage_complete,
                "reason": "new_complete_retrieval" if coverage_complete else "new_incomplete_retrieval",
                "retrieval_id": retrieval_id,
                "workstream_count": len(workstreams),
                "instance_count": len(instances),
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _recompute_workstream(
        self,
        connection: sqlite3.Connection,
        workstream_id: str,
        *,
        coverage_complete: bool = False,
    ) -> None:
        workstream = connection.execute(
            "SELECT * FROM workstreams WHERE fingerprint=?", (workstream_id,)
        ).fetchone()
        if not workstream:
            return
        rows = connection.execute(
            "SELECT * FROM instances WHERE workstream_fingerprint=?", (workstream_id,)
        ).fetchall()
        active = [row for row in rows if row["governance_status"] == "open"]
        current_status = str(workstream["status"])
        if not active:
            status = "governed"
            priority = None
            due_on = None
            connection.execute(
                """UPDATE slack_outbox SET status='cancelled', message_text='',
                   error='Workstream governed by source revalidation', version=version+1
                   WHERE workstream_fingerprint=? AND status='pending'""",
                (workstream_id,),
            )
        else:
            if current_status == "governed" and coverage_complete:
                status = "open"
                connection.execute(
                    "UPDATE workstreams SET regression_count=regression_count+1 WHERE fingerprint=?",
                    (workstream_id,),
                )
                self._event(
                    connection, workstream_id=workstream_id, instance_id=None,
                    event_type="workstream_reopened", actor="system",
                )
            elif current_status in ACTIVE_WORKSTREAM_STATUSES | {"waived"}:
                status = current_status
            else:
                status = "open"
            strongest = min(active, key=lambda row: (PRIORITY_RANK.get(str(row["priority"]), 99), str(row["dimension"])))
            priority = strongest["priority"]
            due_values = sorted(str(row["due_on"]) for row in active if row["due_on"])
            due_on = due_values[0] if due_values else None
        connection.execute(
            """UPDATE workstreams SET status=?, priority=?, due_on=?, affected_instance_count=?,
               active_instance_count=?, version=version+1 WHERE fingerprint=?""",
            (status, priority, due_on, len(rows), len(active), workstream_id),
        )

    def _expire_temporary_states(
        self,
        connection: sqlite3.Connection,
        *,
        scope_id: str,
        portfolio_id: str,
    ) -> None:
        today = date.today().isoformat()
        rows = connection.execute(
            """SELECT fingerprint, status FROM workstreams
               WHERE scope_id=? AND portfolio_id=? AND (
                    (status='waived' AND waiver_expires_on IS NOT NULL AND waiver_expires_on < ?)
                 OR (status='snoozed' AND snoozed_until IS NOT NULL AND snoozed_until < ?)
               )""",
            (scope_id, portfolio_id, today, today),
        ).fetchall()
        for row in rows:
            event_type = "waiver_expired" if row["status"] == "waived" else "snooze_expired"
            connection.execute(
                """UPDATE workstreams SET status='open', waiver_reason=NULL, waiver_expires_on=NULL,
                   waiver_approved_by=NULL, snoozed_until=NULL, version=version+1 WHERE fingerprint=?""",
                (row["fingerprint"],),
            )
            self._event(
                connection, workstream_id=str(row["fingerprint"]), instance_id=None,
                event_type=event_type, actor="system",
            )
            self._recompute_workstream(connection, str(row["fingerprint"]))

    @staticmethod
    def _row_to_instance(row: sqlite3.Row, selected_target_tier: str) -> Dict[str, Any]:
        result = dict(row)
        result["evidence"] = _loads(result.pop("evidence_json", "{}"), {})
        last_governed = result.get("last_governed_tier")
        validation_tier = last_governed if result.get("governance_status") == "governed" and last_governed else result.get("current_tier")
        result["validation_tier"] = validation_tier
        result["unverified_observed_tier"] = (
            result.get("current_tier")
            if result.get("governance_status") == "governed" and last_governed and result.get("current_tier") != last_governed
            else None
        )
        result["minimum_target_met"] = _tier_meets(validation_tier, result.get("minimum_target_tier"))
        result["selected_target_tier"] = selected_target_tier
        result["selected_target_met"] = _tier_meets(validation_tier, selected_target_tier)
        return result

    @staticmethod
    def _visible_impact(instances: Sequence[Mapping[str, Any]]) -> Dict[str, float]:
        by_account: Dict[str, Mapping[str, Any]] = {}
        for item in instances:
            evidence = item.get("evidence") or {}
            by_account.setdefault(str(item.get("account_id")), evidence.get("metric_impact") or {})
        return {
            field: round(sum(float(metrics.get(field, 0) or 0) for metrics in by_account.values()), 2)
            for field in METRIC_FIELDS
        }

    def _serialize_workstream(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        account_ids: Optional[Iterable[str]] = None,
        account_id: Optional[str] = None,
        include_events: bool = False,
    ) -> Optional[Dict[str, Any]]:
        clauses = ["workstream_fingerprint=?"]
        values: List[Any] = [row["fingerprint"]]
        if account_ids is not None:
            owned = sorted({str(value) for value in account_ids})
            if not owned:
                return None
            clauses.append("account_id IN (" + ",".join("?" for _ in owned) + ")")
            values.extend(owned)
        if account_id:
            clauses.append("account_id=?")
            values.append(account_id)
        instance_rows = connection.execute(
            "SELECT * FROM instances WHERE " + " AND ".join(clauses) +
            " ORDER BY account_name, dimension",
            values,
        ).fetchall()
        if not instance_rows:
            return None
        result = dict(row)
        for field, fallback in (
            ("dimensions_json", []), ("reason_codes_json", []), ("required_partners_json", []),
            ("paths_json", []), ("selected_path_json", {}), ("impact_json", {}),
            ("execution_plan_json", None),
        ):
            result[field.removesuffix("_json")] = _loads(result.pop(field, None), fallback)
        target = str(result.get("selected_target_tier") or "T2")
        instances = [self._row_to_instance(item, target) for item in instance_rows]
        result["instances"] = instances
        result["affected_account_count"] = len({str(item["account_id"]) for item in instances})
        result["affected_instance_count"] = len(instances)
        result["active_instance_count"] = sum(1 for item in instances if item["governance_status"] == "open")
        result["impact"] = self._visible_impact(instances)
        result["dimensions"] = sorted({str(item["dimension"]) for item in instances})
        result["reason_codes"] = sorted({str(item.get("reason_code") or "") for item in instances})
        result["minimum_target_met"] = all(bool(item["minimum_target_met"]) for item in instances)
        result["selected_target_met"] = all(bool(item["selected_target_met"]) for item in instances)
        outbox_rows = connection.execute(
            """SELECT id, recipient_query, status, queued_at, claimed_at, sent_at, permalink, error, version
               FROM slack_outbox WHERE workstream_fingerprint=? ORDER BY queued_at DESC, id DESC""",
            (row["fingerprint"],),
        ).fetchall()
        result["slack_outboxes"] = [dict(item) for item in outbox_rows]
        result["slack_outbox"] = result["slack_outboxes"][0] if result["slack_outboxes"] else None
        source_rows = connection.execute(
            """SELECT * FROM source_action_outbox WHERE workstream_fingerprint=?
               ORDER BY queued_at DESC, id DESC""",
            (row["fingerprint"],),
        ).fetchall()
        result["source_action_outbox"] = [self._serialize_source_action(item) for item in source_rows]
        if include_events:
            event_rows = connection.execute(
                """SELECT event_type, actor, created_at, payload_json, instance_fingerprint
                   FROM events WHERE workstream_fingerprint=? ORDER BY id DESC LIMIT 200""",
                (row["fingerprint"],),
            ).fetchall()
            result["events"] = [
                {
                    "event_type": event["event_type"],
                    "actor": event["actor"],
                    "created_at": event["created_at"],
                    "instance_fingerprint": event["instance_fingerprint"],
                    "payload": _loads(event["payload_json"], {}),
                }
                for event in event_rows
            ]
        return result

    def list_workstreams(
        self,
        *,
        scope_id: str,
        portfolio_id: str = "local-default",
        status: Optional[str] = None,
        route: Optional[str] = None,
        priority: Optional[str] = None,
        account_id: Optional[str] = None,
        account_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        clauses = ["scope_id=?", "portfolio_id=?"]
        values: List[Any] = [scope_id, portfolio_id]
        if status:
            clauses.append("status=?")
            values.append(status)
        if route:
            clauses.append("route=?")
            values.append(route)
        if priority:
            clauses.append("priority=?")
            values.append(priority)
        visible_accounts: Optional[List[str]] = None
        if account_ids is not None:
            visible_accounts = sorted({str(value) for value in account_ids})
            if visible_accounts:
                clauses.append(
                    "EXISTS (SELECT 1 FROM instances vi WHERE vi.workstream_fingerprint=workstreams.fingerprint "
                    "AND vi.account_id IN (" + ",".join("?" for _ in visible_accounts) + "))"
                )
                values.extend(visible_accounts)
            else:
                clauses.append("1=0")
        if account_id:
            clauses.append(
                "EXISTS (SELECT 1 FROM instances ai WHERE ai.workstream_fingerprint=workstreams.fingerprint AND ai.account_id=?)"
            )
            values.append(account_id)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._expire_temporary_states(connection, scope_id=scope_id, portfolio_id=portfolio_id)
            connection.commit()
            rows = connection.execute(
                "SELECT * FROM workstreams WHERE " + " AND ".join(clauses) +
                " ORDER BY CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 ELSE 9 END, due_on, title",
                values,
            ).fetchall()
            result = []
            for row in rows:
                item = self._serialize_workstream(
                    connection, row, account_ids=visible_accounts, account_id=account_id,
                )
                if item:
                    result.append(item)
            return result
        finally:
            connection.close()

    def get_workstream(
        self,
        fingerprint: str,
        *,
        scope_id: str,
        portfolio_id: str = "local-default",
        account_ids: Optional[Iterable[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM workstreams WHERE fingerprint=? AND scope_id=? AND portfolio_id=?",
                (fingerprint, scope_id, portfolio_id),
            ).fetchone()
            if not row:
                return None
            return self._serialize_workstream(connection, row, account_ids=account_ids, include_events=True)
        finally:
            connection.close()

    def summary(
        self,
        *,
        scope_id: str,
        portfolio_id: str = "local-default",
        account_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        workstreams = self.list_workstreams(
            scope_id=scope_id, portfolio_id=portfolio_id, account_ids=account_ids,
        )
        active = [item for item in workstreams if item["status"] in ACTIVE_WORKSTREAM_STATUSES]
        active_instances = [
            instance for workstream in active for instance in workstream["instances"]
            if instance["governance_status"] == "open"
        ]
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": "observe_only",
            "scope_id": scope_id,
            "portfolio_id": portfolio_id,
            "workstream_count": len(workstreams),
            "active_workstream_count": len(active),
            "active_instance_count": len(active_instances),
            "governed_instance_count": sum(
                1 for workstream in workstreams for instance in workstream["instances"]
                if instance["governance_status"] == "governed"
            ),
            "p0_workstream_count": sum(1 for item in active if item["priority"] == "P0"),
            "p1_workstream_count": sum(1 for item in active if item["priority"] == "P1"),
            "p2_workstream_count": sum(1 for item in active if item["priority"] == "P2"),
            "workstreams": workstreams,
        }

    def latest_run(self, *, scope_id: str, portfolio_id: str = "local-default") -> Optional[Dict[str, Any]]:
        connection = self._connect()
        try:
            row = connection.execute(
                """SELECT * FROM planner_runs WHERE scope_id=? AND portfolio_id=?
                   ORDER BY observed_at DESC LIMIT 1""",
                (scope_id, portfolio_id),
            ).fetchone()
            return dict(row) if row else None
        finally:
            connection.close()

    def health(self, *, scope_id: str, portfolio_id: str = "local-default") -> Dict[str, Any]:
        connection = self._connect()
        try:
            connection.execute("SELECT 1").fetchone()
            return {
                "available": True,
                "schema_version": int(connection.execute("PRAGMA user_version").fetchone()[0]),
                "latest_run": self.latest_run(scope_id=scope_id, portfolio_id=portfolio_id),
            }
        finally:
            connection.close()

    # ---------- time-entry exclusions ----------
    # Exclusions are deliberately keyed on (scope, portfolio, entry_id) and never on
    # evidence_hash: evidence_hash embeds report_as_of and so rotates every day, which
    # would silently drop every exclusion on the next refresh.

    MAX_EXCLUSION_REASON = 400

    def active_time_entry_exclusions(
        self, *, scope_id: str, portfolio_id: str
    ) -> Dict[str, Dict[str, Any]]:
        """Return active exclusions keyed by entry ID."""
        connection = self._connect()
        try:
            rows = connection.execute(
                """SELECT entry_id, account_id, entry_date, signals_json, reason, excluded_by, excluded_at
                   FROM time_entry_exclusions
                   WHERE scope_id=? AND portfolio_id=? AND restored_at IS NULL""",
                (str(scope_id), str(portfolio_id)),
            ).fetchall()
        finally:
            connection.close()
        result: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            try:
                signals = sorted({str(item) for item in json.loads(row["signals_json"])})
            except (TypeError, ValueError):
                signals = []
            result[str(row["entry_id"])] = {
                "entry_id": str(row["entry_id"]),
                "account_id": str(row["account_id"]),
                "entry_date": row["entry_date"],
                "signals": signals,
                "reason": row["reason"],
                "excluded_by": row["excluded_by"],
                "excluded_at": row["excluded_at"],
            }
        return result

    def list_time_entry_exclusions(
        self, *, scope_id: str, portfolio_id: str, include_restored: bool = False
    ) -> List[Dict[str, Any]]:
        connection = self._connect()
        try:
            clause = "" if include_restored else " AND restored_at IS NULL"
            rows = connection.execute(
                f"""SELECT * FROM time_entry_exclusions
                    WHERE scope_id=? AND portfolio_id=?{clause}
                    ORDER BY account_id, entry_date DESC, entry_id""",
                (str(scope_id), str(portfolio_id)),
            ).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]

    def time_entry_exclusion_revision(self, *, scope_id: str, portfolio_id: str) -> str:
        """A value that changes on every exclusion mutation and never repeats.

        Row version only ever increments, and restored rows are retained, so toggling
        an exclusion off and on again yields a fresh revision. Hashing only the active
        set would collide when the operator restores everything, and the planner would
        dedupe away the regression.
        """
        connection = self._connect()
        try:
            rows = connection.execute(
                """SELECT entry_id, version, restored_at FROM time_entry_exclusions
                   WHERE scope_id=? AND portfolio_id=? ORDER BY entry_id""",
                (str(scope_id), str(portfolio_id)),
            ).fetchall()
        finally:
            connection.close()
        if not rows:
            return ""
        material = "|".join(
            f"{row['entry_id']}:{int(row['version'])}:{0 if row['restored_at'] else 1}" for row in rows
        )
        return sha256(material.encode("utf-8")).hexdigest()[:16]

    # ---------- Dashboard layout ----------

    #: Only these keys are stored, and only these values. A layout preference is
    #: cosmetic, so it must never become a channel for arbitrary persisted content.
    LAYOUT_SLOTS = {
        "summary_sections": {"outlook", "quality_summary", "overview"},
        "planner_sections": {"worklist", "outreach", "projection", "notifications"},
        "quality_sections": {"quality"},
        "hero": {"remaining", "overage", "expired"},
        "overview_panels": {"risk", "weekly"},
    }

    @classmethod
    def normalize_layout(cls, layout: Optional[Mapping[str, Any]]) -> Dict[str, List[str]]:
        """Coerce a client-supplied layout into a known-good permutation.

        Unknown keys are dropped, unknown or duplicated slots are dropped, and any
        slot the client omitted is appended in its canonical order. The result is
        always a complete permutation, so a stale or hand-edited preference can
        never hide a section of the dashboard.
        """
        supplied = dict(layout or {})
        # Layouts saved before the three-tab shell used one cross-page section
        # order. Split that order by destination tab so existing preferences are
        # preserved without allowing a tile to cross tab boundaries.
        legacy = supplied.get("sections")
        if isinstance(legacy, (list, tuple)):
            for group, allowed in (
                ("summary_sections", cls.LAYOUT_SLOTS["summary_sections"]),
                ("planner_sections", cls.LAYOUT_SLOTS["planner_sections"]),
                ("quality_sections", cls.LAYOUT_SLOTS["quality_sections"]),
            ):
                supplied.setdefault(group, [str(item) for item in legacy if str(item) in allowed])
        normalized: Dict[str, List[str]] = {}
        for group, allowed in cls.LAYOUT_SLOTS.items():
            raw = supplied.get(group)
            order: List[str] = []
            if isinstance(raw, (list, tuple)):
                for item in raw:
                    name = str(item)
                    if name in allowed and name not in order:
                        order.append(name)
            for name in cls._canonical_layout()[group]:
                if name not in order:
                    order.append(name)
            normalized[group] = order
        return normalized

    @classmethod
    def _canonical_layout(cls) -> Dict[str, List[str]]:
        return {
            "summary_sections": ["outlook", "quality_summary", "overview"],
            "planner_sections": ["worklist", "outreach", "projection", "notifications"],
            "quality_sections": ["quality"],
            "hero": ["remaining", "overage", "expired"],
            "overview_panels": ["risk", "weekly"],
        }

    def layout_preference(self, *, scope_id: str, portfolio_id: str) -> Dict[str, Any]:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT layout_json, updated_at FROM layout_preferences WHERE scope_id=? AND portfolio_id=?",
                (str(scope_id), str(portfolio_id)),
            ).fetchone()
        finally:
            connection.close()
        if not row:
            return {"layout": self.normalize_layout(None), "customized": False, "updated_at": None}
        try:
            stored = json.loads(row["layout_json"])
        except (TypeError, ValueError):
            return {"layout": self.normalize_layout(None), "customized": False, "updated_at": None}
        return {
            "layout": self.normalize_layout(stored),
            "customized": True,
            "updated_at": row["updated_at"],
        }

    def save_layout_preference(
        self, *, scope_id: str, portfolio_id: str, layout: Mapping[str, Any], actor: str,
    ) -> Dict[str, Any]:
        normalized = self.normalize_layout(layout)
        now = _utc_now()
        connection = self._connect()
        try:
            connection.execute(
                """INSERT INTO layout_preferences (scope_id, portfolio_id, layout_json, updated_at, updated_by)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(scope_id, portfolio_id) DO UPDATE SET
                       layout_json=excluded.layout_json,
                       updated_at=excluded.updated_at,
                       updated_by=excluded.updated_by""",
                (str(scope_id), str(portfolio_id), json.dumps(normalized, sort_keys=True), now, str(actor or "unknown")),
            )
            connection.commit()
        finally:
            connection.close()
        return {"layout": normalized, "customized": True, "updated_at": now}

    def reset_layout_preference(self, *, scope_id: str, portfolio_id: str) -> Dict[str, Any]:
        connection = self._connect()
        try:
            connection.execute(
                "DELETE FROM layout_preferences WHERE scope_id=? AND portfolio_id=?",
                (str(scope_id), str(portfolio_id)),
            )
            connection.commit()
        finally:
            connection.close()
        return {"layout": self.normalize_layout(None), "customized": False, "updated_at": None}

    # ---------- Plan suggestions ----------

    PLANNING_STATUSES = ("proposed", "accepted", "dismissed")

    def replace_planning_suggestions(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        brief_digest: str,
        brief_as_of: str,
        sessions: Sequence[Mapping[str, Any]],
        source: str,
    ) -> Dict[str, Any]:
        """Replace the undecided proposals for this scope with a new plan.

        Only ``proposed`` rows are cleared. An accepted or dismissed session is a
        decision the operator already made, and a fresh planning run must not
        silently revoke it — nor re-ask it, so a session identical to one already
        decided is skipped rather than re-proposed.

        Row IDs carry a per-run token. Deriving them from the brief digest alone
        collided with retained decisions the moment the same brief was planned
        twice, which failed the whole batch.
        """
        now = _utc_now()
        run = sha256(f"{brief_digest}|{now}".encode("utf-8")).hexdigest()[:6]
        connection = self._connect()
        stored = 0
        skipped = 0
        try:
            with connection:
                decided = {
                    (
                        str(row["account_id"]), str(row["package_id"]),
                        round(float(row["hours"] or 0), 2), str(row["scheduled_for"]), str(row["summary"]),
                    )
                    for row in connection.execute(
                        """
                        SELECT account_id, package_id, hours, scheduled_for, summary
                        FROM planning_suggestions
                        WHERE scope_id=? AND portfolio_id=? AND status<>'proposed'
                        """,
                        (str(scope_id), str(portfolio_id)),
                    ).fetchall()
                }
                connection.execute(
                    "DELETE FROM planning_suggestions WHERE scope_id=? AND portfolio_id=? AND status='proposed'",
                    (str(scope_id), str(portfolio_id)),
                )
                for index, session in enumerate(sessions):
                    key = (
                        str(session.get("account_id") or ""),
                        str(session.get("package_id") or ""),
                        round(float(session.get("hours") or 0), 2),
                        str(session.get("scheduled_for") or ""),
                        str(session.get("summary") or ""),
                    )
                    if key in decided:
                        skipped += 1
                        continue
                    connection.execute(
                        """
                        INSERT INTO planning_suggestions (
                            id, scope_id, portfolio_id, brief_digest, brief_as_of, account_id,
                            account_name, package_id, hours, scheduled_for, summary, rationale,
                            citations_json, source, status, created_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'proposed',?)
                        """,
                        (
                            f"plan-{brief_digest[:8]}-{run}-{index:03d}",
                            str(scope_id),
                            str(portfolio_id),
                            str(brief_digest),
                            str(brief_as_of),
                            str(session.get("account_id") or ""),
                            str(session.get("account_name") or ""),
                            str(session.get("package_id") or ""),
                            float(session.get("hours") or 0),
                            str(session.get("scheduled_for") or ""),
                            str(session.get("summary") or ""),
                            str(session.get("rationale") or ""),
                            json.dumps(list(session.get("citations") or [])),
                            str(source),
                            now,
                        ),
                    )
                    stored += 1
        finally:
            connection.close()
        return {
            "stored": stored,
            "skipped_already_decided": skipped,
            "brief_digest": str(brief_digest),
        }

    # ---------- Concessions ----------

    def concessions(self, *, scope_id: str, portfolio_id: str, include_released: bool = False) -> List[Dict[str, Any]]:
        """Accounts the operator has decided not to chase."""
        clause = "" if include_released else " AND released_at IS NULL"
        connection = self._connect()
        try:
            rows = connection.execute(
                f"""
                SELECT * FROM concessions
                WHERE scope_id=? AND portfolio_id=?{clause}
                ORDER BY created_at DESC
                """,
                (str(scope_id), str(portfolio_id)),
            ).fetchall()
        finally:
            connection.close()
        return [{
            "id": row["id"],
            "account_id": row["account_id"],
            "account_name": row["account_name"],
            "reason": row["reason"],
            "hours_at_concession": row["hours_at_concession"],
            "first_deadline": row["first_deadline"],
            "created_at": row["created_at"],
            "created_by": row["created_by"],
            "released_at": row["released_at"],
            "released_by": row["released_by"],
            "active": row["released_at"] is None,
        } for row in rows]

    def concede_account(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        account_id: str,
        account_name: str,
        reason: str,
        hours_at_concession: float,
        first_deadline: Optional[str] = None,
        actor: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record a decision to stop chasing an account's remaining hours.

        A reason is mandatory. A concession without one is indistinguishable from
        forgetting about the account, which is the behaviour this exists to
        replace.
        """
        text = str(reason or "").strip()
        if not text:
            raise QueueValidationError("A concession needs a reason.")
        if len(text) > 500:
            raise QueueValidationError("Concession reason is too long (max 500 characters).")
        if not str(account_id or "").strip():
            raise QueueValidationError("A concession needs an account.")
        now = _utc_now()
        connection = self._connect()
        try:
            with connection:
                existing = connection.execute(
                    """
                    SELECT id FROM concessions
                    WHERE scope_id=? AND portfolio_id=? AND account_id=? AND released_at IS NULL
                    """,
                    (str(scope_id), str(portfolio_id), str(account_id)),
                ).fetchone()
                if existing:
                    raise QueueValidationError(f"Account '{account_id}' is already conceded.")
                identifier = f"concede-{sha256(f'{scope_id}|{portfolio_id}|{account_id}|{now}'.encode('utf-8')).hexdigest()[:12]}"
                connection.execute(
                    """
                    INSERT INTO concessions (
                        id, scope_id, portfolio_id, account_id, account_name, reason,
                        hours_at_concession, first_deadline, created_at, created_by
                    ) VALUES (?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        identifier, str(scope_id), str(portfolio_id), str(account_id),
                        str(account_name or ""), text, float(hours_at_concession or 0),
                        str(first_deadline) if first_deadline else None, now,
                        str(actor or "hours_recon"),
                    ),
                )
                # No entry in the workstream event log: that table is keyed by
                # workstream fingerprint and a concession is not a workstream.
                # This table is its own audit trail — who conceded, when, why,
                # and released rows are retained rather than deleted.
        finally:
            connection.close()
        return {"conceded": True, "account_id": str(account_id), "reason": text}

    def release_concession(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        account_id: str,
        actor: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Put a conceded account back into the plan."""
        now = _utc_now()
        connection = self._connect()
        try:
            with connection:
                cursor = connection.execute(
                    """
                    UPDATE concessions SET released_at=?, released_by=?, version=version+1
                    WHERE scope_id=? AND portfolio_id=? AND account_id=? AND released_at IS NULL
                    """,
                    (now, str(actor or "hours_recon"), str(scope_id), str(portfolio_id), str(account_id)),
                )
                if not cursor.rowcount:
                    raise QueueValidationError(f"Account '{account_id}' is not conceded.")
        finally:
            connection.close()
        return {"conceded": False, "account_id": str(account_id)}

    # ------------------------------------------------------------------
    # Outstanding-hours corrections

    def active_hours_adjustments(
        self, *, scope_id: str, portfolio_id: str,
    ) -> Dict[str, Dict[str, Any]]:
        """Active source corrections keyed by account ID.

        ``adjustment_hours`` is always positive: it is the amount already
        delivered but absent from the source logs, so it reduces outstanding
        package balances. Source sold and billed totals remain unchanged.
        """
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT * FROM hours_adjustments
                WHERE scope_id=? AND portfolio_id=? AND cleared_at IS NULL
                ORDER BY created_at DESC
                """,
                (str(scope_id), str(portfolio_id)),
            ).fetchall()
        finally:
            connection.close()
        return {
            str(row["account_id"]): {
                "id": row["id"],
                "account_id": row["account_id"],
                "account_name": row["account_name"],
                "reason": row["reason"],
                "adjustment_hours": float(row["adjustment_hours"]),
                "corrected_hours": float(row["corrected_hours"]),
                "observed_remaining_hours": float(row["observed_remaining_hours"]),
                "created_at": row["created_at"],
                "created_by": row["created_by"],
            }
            for row in rows
        }

    def set_hours_adjustment(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        account_id: str,
        account_name: str,
        corrected_hours: float,
        observed_remaining_hours: float,
        reason: str,
        actor: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Correct an overstated outstanding-hours total.

        The operator enters a natural target (``corrected_hours``), while the
        store persists its delta from the current unadjusted source balance. A
        delta keeps subsequent real time entries and newly sold packages visible;
        pinning the target would silently swallow both.
        """
        account = str(account_id or "").strip()
        if not account:
            raise QueueValidationError("An hours correction needs an account.")
        text = str(reason or "").strip()
        if not text:
            raise QueueValidationError("An hours correction needs a reason.")
        if len(text) > 500:
            raise QueueValidationError("Hours correction reason is too long (max 500 characters).")
        try:
            corrected = float(corrected_hours)
            observed = float(observed_remaining_hours)
        except (TypeError, ValueError) as exc:
            raise QueueValidationError("Correct outstanding hours must be a number.") from exc
        if corrected < 0:
            raise QueueValidationError("Correct outstanding hours cannot be negative.")
        if observed < 0:
            raise QueueValidationError("Source outstanding hours cannot be negative.")
        if corrected >= observed:
            raise QueueValidationError(
                "The corrected total must be lower than the source outstanding hours. "
                "This control only removes overstated hours."
            )
        adjustment = observed - corrected
        now = _utc_now()
        identifier = f"hours-{sha256(f'{scope_id}|{portfolio_id}|{account}|{now}'.encode('utf-8')).hexdigest()[:12]}"
        connection = self._connect()
        try:
            with connection:
                # Editing creates a new audit row instead of mutating history.
                connection.execute(
                    """
                    UPDATE hours_adjustments
                    SET cleared_at=?, cleared_by=?, version=version+1
                    WHERE scope_id=? AND portfolio_id=? AND account_id=? AND cleared_at IS NULL
                    """,
                    (now, str(actor or "hours_recon"), str(scope_id), str(portfolio_id), account),
                )
                connection.execute(
                    """
                    INSERT INTO hours_adjustments (
                        id, scope_id, portfolio_id, account_id, account_name, reason,
                        adjustment_hours, corrected_hours, observed_remaining_hours,
                        created_at, created_by
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        identifier, str(scope_id), str(portfolio_id), account,
                        str(account_name or ""), text, adjustment, corrected, observed,
                        now, str(actor or "hours_recon"),
                    ),
                )
        finally:
            connection.close()
        return {
            "adjusted": True,
            "account_id": account,
            "adjustment_hours": adjustment,
            "corrected_hours": corrected,
            "reason": text,
        }

    def clear_hours_adjustment(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        account_id: str,
        actor: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Restore the source-calculated outstanding total."""
        now = _utc_now()
        connection = self._connect()
        try:
            with connection:
                cursor = connection.execute(
                    """
                    UPDATE hours_adjustments
                    SET cleared_at=?, cleared_by=?, version=version+1
                    WHERE scope_id=? AND portfolio_id=? AND account_id=? AND cleared_at IS NULL
                    """,
                    (
                        now, str(actor or "hours_recon"), str(scope_id),
                        str(portfolio_id), str(account_id),
                    ),
                )
                if not cursor.rowcount:
                    raise QueueValidationError(f"Account '{account_id}' has no active hours correction.")
        finally:
            connection.close()
        return {"adjusted": False, "account_id": str(account_id)}

    # ------------------------------------------------------------------
    # Brokering asks
    #
    # The burn-down states a weekly requirement as if one calendar had to satisfy
    # it, while attribution shows most hours are delivered by other people. The
    # dashboard therefore has to be able to *ask*, not only to report. These rows
    # are reviewed locally and sent by Glean Pi through the user's own Slack
    # identity, exactly like the remediation handoffs.
    # ------------------------------------------------------------------

    def brokering_outbox(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        status: Optional[str] = None,
        account_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM brokering_outbox WHERE scope_id=? AND portfolio_id=?"
        values: List[Any] = [str(scope_id), str(portfolio_id)]
        if status:
            if status not in BROKERING_STATUSES:
                raise QueueValidationError(f"Unknown brokering status '{status}'.")
            query += " AND status=?"
            values.append(status)
        # The active report's account IDs remain the read boundary, so a stale row
        # for an account no longer in the portfolio is never served.
        if account_ids is not None:
            owned = sorted({str(value) for value in account_ids})
            if not owned:
                query += " AND 1=0"
            else:
                query += " AND account_id IN (" + ",".join("?" for _ in owned) + ")"
                values.extend(owned)
        query += " ORDER BY queued_at DESC, id DESC"
        connection = self._connect()
        try:
            rows = connection.execute(query, values).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]

    def queue_brokering_ask(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        account_id: str,
        account_name: str,
        recipient_query: str,
        message: str,
        hours: float,
        week_start: Optional[str] = None,
        phase: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Store one reviewed capacity request. Never sends it."""
        recipient = str(recipient_query or "").strip()
        reviewed = str(message or "").strip()
        if not str(account_id or "").strip():
            raise QueueValidationError("A brokering ask needs an account.")
        if not recipient or len(recipient) > 200:
            raise QueueValidationError("Enter a Slack user, email, @handle, channel, or Slack ID.")
        if not reviewed or len(reviewed) > 4000:
            raise QueueValidationError("Review a message between 1 and 4,000 characters before queueing.")
        try:
            asked_hours = round(float(hours or 0), 2)
        except (TypeError, ValueError):
            raise QueueValidationError("Brokering hours must be a number.")
        if asked_hours <= 0 or asked_hours > 168:
            raise QueueValidationError("Brokering hours must be between 0 and 168.")
        week = str(week_start or "").strip()[:10] or None
        if week:
            try:
                date.fromisoformat(week)
            except ValueError:
                raise QueueValidationError("Brokering week must be an ISO date.")
        digest = sha256(reviewed.encode("utf-8")).hexdigest()
        outbox_id = "hrb1_" + sha256(
            f"{scope_id}\n{portfolio_id}\n{account_id}\n{week or ''}\n{recipient.casefold()}\n{digest}".encode("utf-8")
        ).hexdigest()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            same = connection.execute("SELECT * FROM brokering_outbox WHERE id=?", (outbox_id,)).fetchone()
            if same and str(same["status"]) in BROKERING_ACTIVE | {"sent"}:
                connection.commit()
                return {"outbox": dict(same), "delivery": "already_" + str(same["status"])}
            active = connection.execute(
                """SELECT * FROM brokering_outbox
                   WHERE scope_id=? AND portfolio_id=? AND account_id=?
                     AND COALESCE(week_start,'')=COALESCE(?,'')
                     AND recipient_query=? COLLATE NOCASE
                     AND status IN ('pending','sending','needs_review')
                   ORDER BY queued_at DESC LIMIT 1""",
                (str(scope_id), str(portfolio_id), str(account_id), week, recipient),
            ).fetchone()
            if active and str(active["status"]) in {"sending", "needs_review"}:
                raise QueueConflict(
                    "An earlier ask to this person for this week is still unresolved. "
                    "Reconcile it before queueing another."
                )
            if active:
                # Superseding a pending ask is the expected edit path: the same
                # request with a better sentence, not a second request.
                connection.execute(
                    "UPDATE brokering_outbox SET status='cancelled', message_text='', version=version+1 WHERE id=?",
                    (active["id"],),
                )
            queued_at = _utc_now()
            if same:
                connection.execute(
                    """UPDATE brokering_outbox SET account_name=?, week_start=?, hours=?, phase=?,
                       recipient_query=?, recipient_id=NULL, message_text=?, message_sha256=?,
                       status='pending', queued_at=?, claimed_at=NULL, sent_at=NULL, permalink=NULL,
                       error=NULL, version=version+1 WHERE id=?""",
                    (
                        str(account_name or account_id), week, asked_hours, str(phase or "") or None,
                        recipient, reviewed, digest, queued_at, outbox_id,
                    ),
                )
            else:
                connection.execute(
                    """INSERT INTO brokering_outbox(
                           id, scope_id, portfolio_id, account_id, account_name, week_start, hours, phase,
                           recipient_query, message_text, message_sha256, status, queued_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,'pending',?)""",
                    (
                        outbox_id, str(scope_id), str(portfolio_id), str(account_id),
                        str(account_name or account_id), week, asked_hours, str(phase or "") or None,
                        recipient, reviewed, digest, queued_at,
                    ),
                )
            connection.commit()
            row = connection.execute("SELECT * FROM brokering_outbox WHERE id=?", (outbox_id,)).fetchone()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {"outbox": dict(row), "delivery": "queued_not_sent"}

    def _brokering_transition(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        allowed_from: Set[str],
        assignments: str,
        values: Sequence[Any],
    ) -> Dict[str, Any]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM brokering_outbox WHERE id=? AND scope_id=? AND portfolio_id=?",
                (str(outbox_id), str(scope_id), str(portfolio_id)),
            ).fetchone()
            if not row:
                raise QueueValidationError("Unknown brokering outbox item.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict("The brokering ask changed; list pending asks again.")
            if str(row["status"]) not in allowed_from:
                raise QueueValidationError(f"Cannot do that to a {row['status']} brokering ask.")
            connection.execute(
                f"UPDATE brokering_outbox SET {assignments}, version=version+1 WHERE id=?",
                (*values, str(outbox_id)),
            )
            connection.commit()
            updated = connection.execute(
                "SELECT * FROM brokering_outbox WHERE id=?", (str(outbox_id),)
            ).fetchone()
            return dict(updated)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def claim_brokering_ask(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
    ) -> Dict[str, Any]:
        """Move to ``sending`` before the external call, so a crash cannot duplicate."""
        return self._brokering_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"pending"}, assignments="status='sending', claimed_at=?", values=(_utc_now(),),
        )

    def complete_brokering_ask(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        recipient_id: str,
        permalink: str,
    ) -> Dict[str, Any]:
        """Mark sent only against a real Slack permalink, and clear the body."""
        resolved = str(recipient_id or "").strip().upper()
        link = str(permalink or "").strip()
        parsed = urlsplit(link)
        if not re.fullmatch(r"[A-Z][A-Z0-9]{2,}", resolved):
            raise QueueValidationError("Slack MCP returned an invalid recipient ID.")
        if parsed.scheme != "https" or not (parsed.hostname or "").lower().endswith(".slack.com"):
            raise QueueValidationError("Slack MCP returned an invalid message permalink.")
        return self._brokering_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"sending", "needs_review"},
            assignments="status='sent', recipient_id=?, message_text='', sent_at=?, permalink=?, error=NULL",
            values=(resolved, _utc_now(), link),
        )

    def mark_brokering_uncertain(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int, error: str,
    ) -> Dict[str, Any]:
        reason = str(error or "").strip()[:500]
        if not reason:
            raise QueueValidationError("Describe why the ask needs review.")
        return self._brokering_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"sending"}, assignments="status='needs_review', error=?", values=(reason,),
        )

    def retry_brokering_ask(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        confirmed_not_delivered: bool,
    ) -> Dict[str, Any]:
        if confirmed_not_delivered is not True:
            raise QueueValidationError(
                "Confirm that Slack was checked and the ask was not delivered before retrying."
            )
        return self._brokering_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"needs_review"},
            assignments="status='pending', claimed_at=NULL, error=NULL", values=(),
        )

    def cancel_brokering_ask(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
    ) -> Dict[str, Any]:
        return self._brokering_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"pending"}, assignments="status='cancelled', message_text=''", values=(),
        )

    # ------------------------------------------------------------------
    # Weekly staff/client outreach
    # ------------------------------------------------------------------

    @staticmethod
    def _outreach_dict(row: sqlite3.Row) -> Dict[str, Any]:
        result = dict(row)
        result["recipients"] = _loads(result.pop("recipients_json", "[]"), [])
        result["account_ids"] = _loads(result.pop("account_ids_json", "[]"), [])
        result["basis"] = _loads(result.pop("basis_json", "{}"), {})
        return result

    def outreach_outbox(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        channel: Optional[str] = None,
        status: Optional[str] = None,
        account_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        if channel and channel not in OUTREACH_CHANNELS:
            raise QueueValidationError(f"Unknown outreach channel '{channel}'.")
        if status and status not in OUTREACH_STATUSES:
            raise QueueValidationError(f"Unknown outreach status '{status}'.")
        query = "SELECT * FROM outreach_outbox WHERE scope_id=? AND portfolio_id=?"
        values: List[Any] = [str(scope_id), str(portfolio_id)]
        if channel:
            query += " AND channel=?"
            values.append(channel)
        if status:
            query += " AND status=?"
            values.append(status)
        query += " ORDER BY queued_at DESC, id DESC"
        connection = self._connect()
        try:
            rows = connection.execute(query, values).fetchall()
        finally:
            connection.close()
        owned = {str(value) for value in account_ids} if account_ids is not None else None
        result = []
        for row in rows:
            decoded = self._outreach_dict(row)
            row_accounts = {str(value) for value in decoded.get("account_ids") or []}
            if owned is not None and (not row_accounts or not row_accounts.issubset(owned)):
                continue
            result.append(decoded)
        return result

    def queue_outreach(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        draft: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """Store one server-built, reviewed outreach draft. Never sends it."""
        draft_id = str(draft.get("draft_id") or "").strip()
        channel = str(draft.get("channel") or "").strip().lower()
        kind = str(draft.get("kind") or "").strip()
        body = str(draft.get("body") or "").strip()
        subject = str(draft.get("subject") or "").strip() or None
        recipients = sorted({str(value or "").strip().lower() for value in draft.get("recipients") or [] if str(value or "").strip()})
        recipient_query = str(draft.get("recipient") or (recipients[0] if recipients else "")).strip().lower()
        account_ids = sorted({str(value or "").strip() for value in draft.get("account_ids") or [] if str(value or "").strip()})
        if not draft_id or len(draft_id) > 100:
            raise QueueValidationError("Outreach draft has no valid ID.")
        if channel not in OUTREACH_CHANNELS:
            raise QueueValidationError("Outreach channel must be Slack or email.")
        if not re.fullmatch(r"[a-z][a-z0-9_]{2,80}", kind):
            raise QueueValidationError("Outreach kind is invalid.")
        if not body or len(body) > (4000 if channel == "slack" else 20_000):
            raise QueueValidationError("Outreach body is empty or too long for its channel.")
        if "— sent via Glean Pi" not in body:
            raise QueueValidationError("Outreach is missing Glean Pi attribution.")
        if not recipient_query or not recipients or len(recipients) > 20:
            raise QueueValidationError("Outreach needs one or more reviewed recipients.")
        if channel == "slack" and len(recipients) != 1:
            raise QueueValidationError("Slack outreach supports exactly one recipient per digest.")
        if channel == "email" and (not subject or len(subject) > 250):
            raise QueueValidationError("Client email needs a subject under 250 characters.")
        if not account_ids:
            raise QueueValidationError("Outreach must be bound to at least one account.")
        basis = dict(draft.get("basis") or {})
        basis_json = _json(basis)
        if len(basis_json) > 100_000:
            raise QueueValidationError("Outreach evidence is too large to queue safely.")
        digest = sha256(body.encode("utf-8")).hexdigest()
        outbox_id = "hro1_" + sha256(
            f"{scope_id}\n{portfolio_id}\n{draft_id}\n{digest}".encode("utf-8")
        ).hexdigest()
        now = _utc_now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            same = connection.execute("SELECT * FROM outreach_outbox WHERE id=?", (outbox_id,)).fetchone()
            if same and str(same["status"]) in OUTREACH_STATUSES - {"cancelled"}:
                connection.commit()
                return {"outbox": self._outreach_dict(same), "delivery": "already_" + str(same["status"])}
            active = connection.execute(
                """SELECT * FROM outreach_outbox
                   WHERE scope_id=? AND portfolio_id=? AND draft_id=?
                     AND status IN ('pending','sending','needs_review')
                   ORDER BY queued_at DESC LIMIT 1""",
                (str(scope_id), str(portfolio_id), draft_id),
            ).fetchone()
            if active:
                raise QueueConflict("This outreach draft is already queued or needs review.")
            values = (
                draft_id, str(scope_id), str(portfolio_id), channel, kind,
                recipient_query, _json(recipients), str(draft.get("recipient_name") or ""),
                subject, body, digest, _json(account_ids), basis_json, now,
            )
            if same:
                connection.execute(
                    """UPDATE outreach_outbox SET channel=?, kind=?, recipient_query=?, recipients_json=?,
                       recipient_name=?, subject=?, body_text=?, body_sha256=?, account_ids_json=?, basis_json=?,
                       status='pending', queued_at=?, claimed_at=NULL, sent_at=NULL,
                       provider_message_id=NULL, permalink=NULL, error=NULL, version=version+1 WHERE id=?""",
                    (
                        channel, kind, recipient_query, _json(recipients), str(draft.get("recipient_name") or ""),
                        subject, body, digest, _json(account_ids), basis_json, now, outbox_id,
                    ),
                )
            else:
                connection.execute(
                    """INSERT INTO outreach_outbox(
                           id, draft_id, scope_id, portfolio_id, channel, kind, recipient_query,
                           recipients_json, recipient_name, subject, body_text, body_sha256,
                           account_ids_json, basis_json, status, queued_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)""",
                    (outbox_id, *values),
                )
            connection.commit()
            row = connection.execute("SELECT * FROM outreach_outbox WHERE id=?", (outbox_id,)).fetchone()
            return {"outbox": self._outreach_dict(row), "delivery": "queued_not_sent"}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _outreach_transition(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        allowed_from: Set[str],
        assignments: str,
        values: Sequence[Any],
    ) -> Dict[str, Any]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM outreach_outbox WHERE id=? AND scope_id=? AND portfolio_id=?",
                (str(outbox_id), str(scope_id), str(portfolio_id)),
            ).fetchone()
            if not row:
                raise QueueValidationError("Unknown outreach outbox item.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict("The outreach item changed; list the outbox again.")
            if str(row["status"]) not in allowed_from:
                raise QueueValidationError(f"Cannot do that to {row['status']} outreach.")
            connection.execute(
                f"UPDATE outreach_outbox SET {assignments}, version=version+1 WHERE id=?",
                (*values, str(outbox_id)),
            )
            connection.commit()
            updated = connection.execute(
                "SELECT * FROM outreach_outbox WHERE id=?", (str(outbox_id),)
            ).fetchone()
            return self._outreach_dict(updated)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def claim_outreach(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
    ) -> Dict[str, Any]:
        return self._outreach_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"pending"}, assignments="status='sending', claimed_at=?", values=(_utc_now(),),
        )

    def complete_outreach(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        provider_message_id: str,
        permalink: Optional[str] = None,
    ) -> Dict[str, Any]:
        rows = self.outreach_outbox(scope_id=scope_id, portfolio_id=portfolio_id)
        row = next((item for item in rows if item["id"] == str(outbox_id)), None)
        if not row:
            raise QueueValidationError("Unknown outreach outbox item.")
        provider_id = str(provider_message_id or "").strip()
        link = str(permalink or "").strip() or None
        if not provider_id or len(provider_id) > 500:
            raise QueueValidationError("Delivery returned no valid provider message ID.")
        if row["channel"] == "slack":
            parsed = urlsplit(link or "")
            if not re.fullmatch(r"[A-Z][A-Z0-9]{2,}", provider_id.upper()):
                raise QueueValidationError("Slack returned an invalid recipient ID.")
            if parsed.scheme != "https" or not (parsed.hostname or "").lower().endswith(".slack.com"):
                raise QueueValidationError("Slack returned an invalid message permalink.")
            provider_id = provider_id.upper()
        elif link:
            parsed = urlsplit(link)
            if parsed.scheme != "https" or not parsed.hostname:
                raise QueueValidationError("Email delivery returned an invalid permalink.")
        return self._outreach_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"sending", "needs_review"},
            assignments="status='sent', provider_message_id=?, body_text='', sent_at=?, permalink=?, error=NULL",
            values=(provider_id, _utc_now(), link),
        )

    def mark_outreach_uncertain(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int, error: str,
    ) -> Dict[str, Any]:
        reason = str(error or "").strip()[:500]
        if not reason:
            raise QueueValidationError("Describe why outreach delivery needs review.")
        return self._outreach_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"sending"}, assignments="status='needs_review', error=?", values=(reason,),
        )

    def retry_outreach(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        confirmed_not_delivered: bool,
    ) -> Dict[str, Any]:
        if confirmed_not_delivered is not True:
            raise QueueValidationError("Confirm the message was not delivered before retrying outreach.")
        return self._outreach_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"needs_review"}, assignments="status='pending', claimed_at=NULL, error=NULL", values=(),
        )

    def cancel_outreach(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
    ) -> Dict[str, Any]:
        return self._outreach_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"pending"}, assignments="status='cancelled', body_text=''", values=(),
        )

    def planning_suggestions(self, *, scope_id: str, portfolio_id: str) -> List[Dict[str, Any]]:
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT * FROM planning_suggestions
                WHERE scope_id=? AND portfolio_id=?
                ORDER BY scheduled_for, account_name, id
                """,
                (str(scope_id), str(portfolio_id)),
            ).fetchall()
        finally:
            connection.close()
        results: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["citations"] = json.loads(item.pop("citations_json") or "[]")
            except (TypeError, ValueError):
                item["citations"] = []
            results.append(item)
        return results

    def decide_planning_suggestion(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        suggestion_id: str,
        status: str,
        actor: str,
    ) -> Dict[str, Any]:
        if status not in self.PLANNING_STATUSES:
            raise QueueValidationError(f"Unknown plan status {status!r}.")
        now = _utc_now()
        connection = self._connect()
        try:
            with connection:
                cursor = connection.execute(
                    """
                    UPDATE planning_suggestions
                    SET status=?, decided_at=?, decided_by=?, version=version+1
                    WHERE id=? AND scope_id=? AND portfolio_id=?
                    """,
                    (status, now, str(actor), str(suggestion_id), str(scope_id), str(portfolio_id)),
                )
                if not cursor.rowcount:
                    raise QueueValidationError(f"No plan suggestion {suggestion_id!r} in this scope.")
        finally:
            connection.close()
        return {"id": str(suggestion_id), "status": status, "decided_at": now}

    def exclude_time_entries(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        account_id: str,
        entries: Sequence[Mapping[str, Any]],
        reason: str,
        actor: str,
        workstream_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record an explicit, reviewed exclusion for each entry.

        Bulk selection is resolved to concrete entry IDs by the caller, so nothing is
        ever suppressed by a standing rule that could catch entries the operator has
        never seen.
        """
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise QueueValidationError("Enter a reason before excluding time entries.")
        if len(clean_reason) > self.MAX_EXCLUSION_REASON:
            raise QueueValidationError(
                f"Keep the exclusion reason under {self.MAX_EXCLUSION_REASON} characters."
            )
        clean_actor = str(actor or "").strip() or "Hours Recon operator"
        if not str(account_id or "").strip():
            raise QueueValidationError("An account is required to exclude time entries.")
        prepared: List[Dict[str, Any]] = []
        seen: set = set()
        for entry in entries or []:
            entry_id = str(entry.get("entry_id") or entry.get("id") or "").strip()
            if not entry_id or entry_id in seen:
                continue
            seen.add(entry_id)
            signals = sorted({str(item) for item in (entry.get("signals") or []) if str(item).strip()})
            prepared.append({
                "entry_id": entry_id,
                "entry_date": str(entry.get("entry_date") or entry.get("date") or "") or None,
                "signals": signals,
            })
        if not prepared:
            raise QueueValidationError("Select at least one time entry to exclude.")
        now = _utc_now()
        connection = self._connect()
        try:
            with connection:
                for item in prepared:
                    connection.execute(
                        """INSERT INTO time_entry_exclusions(
                               scope_id, portfolio_id, account_id, entry_id, entry_date,
                               signals_json, reason, excluded_by, excluded_at, restored_at, restored_by, version)
                           VALUES(?,?,?,?,?,?,?,?,?,NULL,NULL,1)
                           ON CONFLICT(scope_id, portfolio_id, entry_id) DO UPDATE SET
                               account_id=excluded.account_id,
                               entry_date=excluded.entry_date,
                               signals_json=excluded.signals_json,
                               reason=excluded.reason,
                               excluded_by=excluded.excluded_by,
                               excluded_at=excluded.excluded_at,
                               restored_at=NULL,
                               restored_by=NULL,
                               version=time_entry_exclusions.version+1""",
                        (
                            str(scope_id), str(portfolio_id), str(account_id), item["entry_id"],
                            item["entry_date"], _json(item["signals"]), clean_reason, clean_actor, now,
                        ),
                    )
                self._exclusion_event(
                    connection,
                    workstream_id=workstream_id,
                    event_type="time_entries_excluded",
                    actor=clean_actor,
                    payload={
                        "account_id": str(account_id),
                        "entry_ids": [item["entry_id"] for item in prepared],
                        "reason": clean_reason,
                    },
                )
        finally:
            connection.close()
        return {"excluded": len(prepared), "entry_ids": [item["entry_id"] for item in prepared]}

    def restore_time_entries(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        entry_ids: Sequence[str],
        actor: str,
        workstream_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        wanted = [str(item).strip() for item in (entry_ids or []) if str(item).strip()]
        if not wanted:
            raise QueueValidationError("Select at least one excluded entry to restore.")
        clean_actor = str(actor or "").strip() or "Hours Recon operator"
        now = _utc_now()
        connection = self._connect()
        try:
            with connection:
                placeholders = ",".join("?" for _ in wanted)
                cursor = connection.execute(
                    f"""UPDATE time_entry_exclusions
                        SET restored_at=?, restored_by=?, version=version+1
                        WHERE scope_id=? AND portfolio_id=? AND restored_at IS NULL
                          AND entry_id IN ({placeholders})""",
                    (now, clean_actor, str(scope_id), str(portfolio_id), *wanted),
                )
                restored = int(cursor.rowcount or 0)
                if restored:
                    self._exclusion_event(
                        connection,
                        workstream_id=workstream_id,
                        event_type="time_entries_restored",
                        actor=clean_actor,
                        payload={"entry_ids": wanted},
                    )
        finally:
            connection.close()
        return {"restored": restored, "entry_ids": wanted}

    def _exclusion_event(
        self,
        connection: sqlite3.Connection,
        *,
        workstream_id: Optional[str],
        event_type: str,
        actor: str,
        payload: Mapping[str, Any],
    ) -> None:
        """Best-effort audit row.

        events.workstream_fingerprint is a NOT NULL foreign key, so an exclusion made
        outside a live workstream context is still recorded on the exclusion row itself
        rather than failing the write.
        """
        if not workstream_id:
            return
        exists = connection.execute(
            "SELECT 1 FROM workstreams WHERE fingerprint=?", (str(workstream_id),)
        ).fetchone()
        if not exists:
            return
        self._event(
            connection, workstream_id=str(workstream_id), instance_id=None,
            event_type=event_type, actor=actor, payload=payload,
        )

    @staticmethod
    def _validate_future_date(value: Any, label: str) -> str:
        raw = str(value or "")
        try:
            parsed = date.fromisoformat(raw)
        except ValueError as exc:
            raise QueueValidationError(f"A valid {label} date is required.") from exc
        if parsed <= date.today():
            raise QueueValidationError(f"{label.capitalize()} date must be in the future.")
        return raw

    @staticmethod
    def _serialize_outbox(row: sqlite3.Row) -> Dict[str, Any]:
        return dict(row)

    @staticmethod
    def _select_outbox(
        connection: sqlite3.Connection,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        account_ids: Optional[Iterable[str]],
    ) -> Optional[sqlite3.Row]:
        query = "SELECT * FROM slack_outbox WHERE id=? AND scope_id=? AND portfolio_id=?"
        values: List[Any] = [outbox_id, scope_id, portfolio_id]
        if account_ids is not None:
            owned = sorted({str(value) for value in account_ids})
            if not owned:
                query += " AND 1=0"
            else:
                query += (
                    " AND EXISTS (SELECT 1 FROM instances oi WHERE "
                    "oi.workstream_fingerprint=slack_outbox.workstream_fingerprint AND oi.account_id IN ("
                    + ",".join("?" for _ in owned) + "))"
                )
                values.extend(owned)
        return connection.execute(query, values).fetchone()

    def list_slack_outbox(
        self,
        *,
        scope_id: str,
        portfolio_id: str = "local-default",
        status: Optional[str] = "pending",
        account_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        allowed = {"pending", "sending", "needs_review", "sent", "cancelled"}
        if status and status not in allowed:
            raise QueueValidationError("Select a valid Slack outbox status.")
        connection = self._connect()
        try:
            query = "SELECT * FROM slack_outbox WHERE scope_id=? AND portfolio_id=?"
            values: List[Any] = [scope_id, portfolio_id]
            if status:
                query += " AND status=?"
                values.append(status)
            if account_ids is not None:
                owned = sorted({str(value) for value in account_ids})
                if not owned:
                    query += " AND 1=0"
                else:
                    query += (
                        " AND EXISTS (SELECT 1 FROM instances oi WHERE "
                        "oi.workstream_fingerprint=slack_outbox.workstream_fingerprint AND oi.account_id IN ("
                        + ",".join("?" for _ in owned) + "))"
                    )
                    values.extend(owned)
            query += " ORDER BY queued_at, id"
            return [self._serialize_outbox(row) for row in connection.execute(query, values).fetchall()]
        finally:
            connection.close()

    def queue_slack_message(
        self,
        workstream_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        account_ids: Optional[Iterable[str]],
        expected_version: int,
        execution_id: str,
        path_id: str,
        recipient_query: str,
        message: str,
    ) -> Dict[str, Any]:
        recipient = str(recipient_query or "").strip()
        reviewed_message = str(message or "").strip()
        if not recipient or len(recipient) > 200:
            raise QueueValidationError("Enter a Slack user, email, @handle, channel, or Slack ID.")
        if not reviewed_message or len(reviewed_message) > 4000:
            raise QueueValidationError("Review a Slack message between 1 and 4,000 characters before queueing.")
        message_digest = sha256(reviewed_message.encode("utf-8")).hexdigest()
        outbox_id = "hro1_" + sha256(
            f"{workstream_id}\n{execution_id}\n{path_id}\n{recipient.casefold()}\n{message_digest}".encode("utf-8")
        ).hexdigest()
        owned = sorted({str(value) for value in account_ids}) if account_ids is not None else None
        connection = self._connect()
        outbox: Optional[Dict[str, Any]] = None
        idempotent = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            query = "SELECT * FROM workstreams WHERE fingerprint=? AND scope_id=? AND portfolio_id=?"
            params: List[Any] = [workstream_id, scope_id, portfolio_id]
            if owned is not None:
                if owned:
                    query += (
                        " AND EXISTS (SELECT 1 FROM instances oi WHERE oi.workstream_fingerprint=workstreams.fingerprint "
                        "AND oi.account_id IN (" + ",".join("?" for _ in owned) + "))"
                    )
                    params.extend(owned)
                else:
                    query += " AND 1=0"
            workstream = connection.execute(query, params).fetchone()
            if not workstream:
                raise QueueValidationError("Unknown remediation workstream.")
            existing_same = connection.execute("SELECT * FROM slack_outbox WHERE id=?", (outbox_id,)).fetchone()
            if existing_same and str(existing_same["status"]) in {"pending", "sending", "needs_review", "sent"}:
                outbox = self._serialize_outbox(existing_same)
                idempotent = True
                connection.commit()
            else:
                if int(workstream["version"]) != int(expected_version):
                    raise QueueConflict("The remediation workstream changed; reload before queueing the Slack message.")
                stored_plan = _loads(workstream["execution_plan_json"], {})
                if (
                    not stored_plan
                    or str(workstream["execution_path_id"] or "") != path_id
                    or str(stored_plan.get("execution_id") or "") != execution_id
                ):
                    raise QueueValidationError("Open the selected remediation path and review its current Slack handoff before queueing.")
                uncertain = connection.execute(
                    """SELECT id FROM slack_outbox WHERE workstream_fingerprint=?
                       AND status='needs_review' ORDER BY queued_at DESC LIMIT 1""",
                    (workstream_id,),
                ).fetchone()
                if uncertain:
                    raise QueueConflict(
                        "The existing Slack MCP delivery must be reconciled before another message can be queued."
                    )
                active = connection.execute(
                    """SELECT * FROM slack_outbox WHERE workstream_fingerprint=?
                       AND recipient_query=? COLLATE NOCASE
                       AND status IN ('pending','sending') ORDER BY queued_at DESC LIMIT 1""",
                    (workstream_id, recipient),
                ).fetchone()
                if active and str(active["status"]) in {"sending", "needs_review"}:
                    raise QueueConflict(
                        "The existing Slack MCP delivery must be reconciled before another message can be queued."
                    )
                if active:
                    connection.execute(
                        "UPDATE slack_outbox SET status='cancelled', message_text='', version=version+1 WHERE id=?",
                        (active["id"],),
                    )
                    self._event(
                        connection, workstream_id=workstream_id, instance_id=None,
                        event_type="slack_mcp_queue_superseded", actor="local_dashboard",
                        payload={"outbox_id": str(active["id"])},
                    )
                queued_at = _utc_now()
                if existing_same:
                    connection.execute(
                        """UPDATE slack_outbox SET execution_id=?, path_id=?, recipient_query=?, recipient_id=NULL,
                           message_text=?, message_sha256=?, status='pending', queued_at=?, claimed_at=NULL,
                           sent_at=NULL, permalink=NULL, error=NULL, version=version+1 WHERE id=?""",
                        (execution_id, path_id, recipient, reviewed_message, message_digest, queued_at, outbox_id),
                    )
                else:
                    connection.execute(
                        """INSERT INTO slack_outbox(
                               id, workstream_fingerprint, scope_id, portfolio_id, execution_id, path_id,
                               recipient_query, message_text, message_sha256, status, queued_at
                           ) VALUES(?,?,?,?,?,?,?,?,?,'pending',?)""",
                        (
                            outbox_id, workstream_id, scope_id, portfolio_id, execution_id, path_id,
                            recipient, reviewed_message, message_digest, queued_at,
                        ),
                    )
                connection.execute(
                    """UPDATE workstreams SET assignee=?, slack_recipient=?, slack_prepared_at=?,
                       slack_copied_at=NULL, version=version+1 WHERE fingerprint=?""",
                    (recipient, recipient, queued_at, workstream_id),
                )
                self._event(
                    connection, workstream_id=workstream_id, instance_id=None,
                    event_type="slack_mcp_queued", actor="local_dashboard",
                    payload={
                        "outbox_id": outbox_id, "recipient": recipient, "path_id": path_id,
                        "message_sha256": message_digest, "delivery": "queued_not_sent",
                    },
                )
                connection.commit()
                outbox = self._serialize_outbox(
                    connection.execute("SELECT * FROM slack_outbox WHERE id=?", (outbox_id,)).fetchone()
                )
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        workstream_result = self.get_workstream(
            workstream_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=owned,
        )
        if not workstream_result or not outbox:
            raise QueueError("The queued Slack MCP handoff is unavailable.")
        return {
            "workstream": workstream_result,
            "outbox": outbox,
            "delivery": "already_" + str(outbox["status"]) if idempotent else "queued_not_sent",
        }

    def claim_slack_outbox(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        account_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_outbox(
                connection, outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=account_ids,
            )
            if not row:
                raise QueueValidationError("Unknown Slack outbox item.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict("The Slack outbox item changed; list pending messages again.")
            if str(row["status"]) != "pending":
                raise QueueValidationError(f"Cannot claim a {row['status']} Slack outbox item.")
            claimed_at = _utc_now()
            connection.execute(
                "UPDATE slack_outbox SET status='sending', claimed_at=?, version=version+1 WHERE id=?",
                (claimed_at, outbox_id),
            )
            self._event(
                connection, workstream_id=str(row["workstream_fingerprint"]), instance_id=None,
                event_type="slack_mcp_claimed", actor="glean_pi",
                payload={"outbox_id": outbox_id, "delivery": "sending_not_confirmed"},
            )
            connection.commit()
            updated = connection.execute("SELECT * FROM slack_outbox WHERE id=?", (outbox_id,)).fetchone()
            return self._serialize_outbox(updated)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def complete_slack_outbox(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        recipient_id: str,
        permalink: str,
        account_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        resolved_recipient = str(recipient_id or "").strip().upper()
        message_link = str(permalink or "").strip()
        parsed = urlsplit(message_link)
        if not re.fullmatch(r"[A-Z][A-Z0-9]{2,}", resolved_recipient):
            raise QueueValidationError("Slack MCP returned an invalid recipient ID.")
        if parsed.scheme != "https" or not (parsed.hostname or "").lower().endswith(".slack.com"):
            raise QueueValidationError("Slack MCP returned an invalid message permalink.")
        archive_match = re.search(r"/archives/([A-Z0-9]+)/p(\d{10})(\d{6})", parsed.path)
        channel_id = archive_match.group(1) if archive_match else None
        message_ts = f"{archive_match.group(2)}.{archive_match.group(3)}" if archive_match else None
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_outbox(
                connection, outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=account_ids,
            )
            if not row:
                raise QueueValidationError("Unknown Slack outbox item.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict("The Slack outbox item changed; do not record delivery twice.")
            if str(row["status"]) not in {"sending", "needs_review"}:
                raise QueueValidationError(f"Cannot complete a {row['status']} Slack outbox item.")
            sent_at = _utc_now()
            connection.execute(
                """UPDATE slack_outbox SET status='sent', recipient_id=?, message_text='', sent_at=?, permalink=?,
                   error=NULL, version=version+1 WHERE id=?""",
                (resolved_recipient, sent_at, message_link, outbox_id),
            )
            connection.execute(
                """UPDATE workstreams SET slack_recipient_id=?, slack_channel_id=?, slack_message_ts=?,
                   slack_permalink=?, slack_sent_at=?, slack_sent_path_id=?, slack_outbox_id=?,
                   slack_message_sha256=?, version=version+1 WHERE fingerprint=?""",
                (
                    resolved_recipient, channel_id, message_ts, message_link, sent_at, row["path_id"],
                    outbox_id, row["message_sha256"], row["workstream_fingerprint"],
                ),
            )
            self._event(
                connection, workstream_id=str(row["workstream_fingerprint"]), instance_id=None,
                event_type="slack_mcp_sent", actor="glean_pi_slack_mcp",
                payload={
                    "outbox_id": outbox_id, "recipient": row["recipient_query"],
                    "recipient_id": resolved_recipient, "permalink": message_link,
                    "message_sha256": row["message_sha256"], "path_id": row["path_id"],
                    "delivery": "sent",
                },
            )
            connection.commit()
            updated = connection.execute("SELECT * FROM slack_outbox WHERE id=?", (outbox_id,)).fetchone()
            return self._serialize_outbox(updated)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def mark_slack_outbox_uncertain(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        error: str,
        account_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        reason = str(error or "").strip()[:500]
        if not reason:
            raise QueueValidationError("Describe why Slack MCP delivery needs review.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_outbox(
                connection, outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=account_ids,
            )
            if not row:
                raise QueueValidationError("Unknown Slack outbox item.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict("The Slack outbox item changed; list it again before updating.")
            if str(row["status"]) != "sending":
                raise QueueValidationError(f"Cannot flag a {row['status']} Slack outbox item for review.")
            connection.execute(
                "UPDATE slack_outbox SET status='needs_review', error=?, version=version+1 WHERE id=?",
                (reason, outbox_id),
            )
            connection.execute(
                "UPDATE workstreams SET version=version+1 WHERE fingerprint=?",
                (row["workstream_fingerprint"],),
            )
            self._event(
                connection, workstream_id=str(row["workstream_fingerprint"]), instance_id=None,
                event_type="slack_mcp_delivery_uncertain", actor="glean_pi_slack_mcp",
                payload={"outbox_id": outbox_id, "error": reason, "delivery": "needs_review"},
            )
            connection.commit()
            updated = connection.execute("SELECT * FROM slack_outbox WHERE id=?", (outbox_id,)).fetchone()
            return self._serialize_outbox(updated)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def retry_slack_outbox(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        confirmed_not_delivered: bool,
        account_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        if confirmed_not_delivered is not True:
            raise QueueValidationError("Confirm that Slack was checked and the message was not delivered before retrying.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_outbox(
                connection, outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=account_ids,
            )
            if not row:
                raise QueueValidationError("Unknown Slack outbox item.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict("The Slack outbox item changed; list it again before retrying.")
            if str(row["status"]) != "needs_review":
                raise QueueValidationError(f"Cannot retry a {row['status']} Slack outbox item.")
            connection.execute(
                """UPDATE slack_outbox SET status='pending', claimed_at=NULL, error=NULL,
                   version=version+1 WHERE id=?""",
                (outbox_id,),
            )
            connection.execute(
                "UPDATE workstreams SET version=version+1 WHERE fingerprint=?",
                (row["workstream_fingerprint"],),
            )
            self._event(
                connection, workstream_id=str(row["workstream_fingerprint"]), instance_id=None,
                event_type="slack_mcp_retry_authorized", actor="glean_pi_slack_mcp",
                payload={"outbox_id": outbox_id, "delivery": "pending_retry"},
            )
            connection.commit()
            updated = connection.execute("SELECT * FROM slack_outbox WHERE id=?", (outbox_id,)).fetchone()
            return self._serialize_outbox(updated)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _contains_placeholder(value: Any) -> bool:
        if isinstance(value, Mapping):
            return any(RemediationStore._contains_placeholder(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(RemediationStore._contains_placeholder(item) for item in value)
        return isinstance(value, str) and bool(re.search(r"<[^>]+>", value))

    @staticmethod
    def _serialize_source_action(row: sqlite3.Row) -> Dict[str, Any]:
        result = dict(row)
        for field, fallback in (
            ("record_ids_json", []), ("proposed_fields_json", {}),
            ("preflight_json", []), ("source_links_json", []),
        ):
            result[field.removesuffix("_json")] = _loads(result.pop(field, None), fallback)
        return result

    @staticmethod
    def _select_source_action(
        connection: sqlite3.Connection,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        account_ids: Optional[Iterable[str]],
    ) -> Optional[sqlite3.Row]:
        query = "SELECT * FROM source_action_outbox WHERE id=? AND scope_id=? AND portfolio_id=?"
        values: List[Any] = [outbox_id, scope_id, portfolio_id]
        if account_ids is not None:
            owned = sorted({str(value) for value in account_ids})
            if not owned:
                query += " AND 1=0"
            else:
                query += (
                    " AND EXISTS (SELECT 1 FROM instances oi WHERE "
                    "oi.workstream_fingerprint=source_action_outbox.workstream_fingerprint AND oi.account_id IN ("
                    + ",".join("?" for _ in owned) + "))"
                )
                values.extend(owned)
        return connection.execute(query, values).fetchone()

    def list_source_actions(
        self,
        *,
        scope_id: str,
        portfolio_id: str = "local-default",
        status: Optional[str] = "pending",
        account_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        allowed = {"pending", "executing", "needs_review", "completed", "cancelled"}
        if status and status not in allowed:
            raise QueueValidationError("Select a valid source-action outbox status.")
        connection = self._connect()
        try:
            query = "SELECT * FROM source_action_outbox WHERE scope_id=? AND portfolio_id=?"
            values: List[Any] = [scope_id, portfolio_id]
            if status:
                query += " AND status=?"
                values.append(status)
            if account_ids is not None:
                owned = sorted({str(value) for value in account_ids})
                if not owned:
                    query += " AND 1=0"
                else:
                    query += (
                        " AND EXISTS (SELECT 1 FROM instances oi WHERE "
                        "oi.workstream_fingerprint=source_action_outbox.workstream_fingerprint AND oi.account_id IN ("
                        + ",".join("?" for _ in owned) + "))"
                    )
                    values.extend(owned)
            query += " ORDER BY queued_at, id"
            return [self._serialize_source_action(row) for row in connection.execute(query, values).fetchall()]
        finally:
            connection.close()

    def queue_source_action(
        self,
        workstream_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        account_ids: Optional[Iterable[str]],
        expected_version: int,
        operation_index: int,
        proposed_fields: Mapping[str, Any],
    ) -> Dict[str, Any]:
        supported_tools = {"update_project", "update_time_entry", "update_salesforce_opportunity", "SALESFORCE_UPDATE_ACCOUNT"}
        if operation_index < 0:
            raise QueueValidationError("Select a valid proposed source action.")
        reviewed_fields = dict(proposed_fields or {})
        if not reviewed_fields or self._contains_placeholder(reviewed_fields):
            raise QueueValidationError("Replace every placeholder with a concrete reviewed value before queueing the source action.")
        if len(_json(reviewed_fields).encode("utf-8")) > 50_000:
            raise QueueValidationError("The reviewed source fields are too large.")
        owned = sorted({str(value) for value in account_ids}) if account_ids is not None else None
        connection = self._connect()
        outbox: Optional[Dict[str, Any]] = None
        idempotent = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            query = "SELECT * FROM workstreams WHERE fingerprint=? AND scope_id=? AND portfolio_id=?"
            params: List[Any] = [workstream_id, scope_id, portfolio_id]
            if owned is not None:
                if owned:
                    query += (
                        " AND EXISTS (SELECT 1 FROM instances oi WHERE oi.workstream_fingerprint=workstreams.fingerprint "
                        "AND oi.account_id IN (" + ",".join("?" for _ in owned) + "))"
                    )
                    params.extend(owned)
                else:
                    query += " AND 1=0"
            workstream = connection.execute(query, params).fetchone()
            if not workstream:
                raise QueueValidationError("Unknown remediation workstream.")
            if int(workstream["version"]) != int(expected_version):
                raise QueueConflict("The remediation workstream changed; reload before queueing source actions.")
            plan = _loads(workstream["execution_plan_json"], {})
            operations = list(plan.get("operations") or []) if isinstance(plan, Mapping) else []
            if str(workstream["execution_path_id"] or "") != str(workstream["selected_path_id"] or "") or operation_index >= len(operations):
                raise QueueValidationError("Open and review the current selected source-action plan before queueing it.")
            operation = operations[operation_index]
            tool = str(operation.get("tool") or "")
            if tool not in supported_tools:
                raise QueueValidationError("This proposed action does not have a supported authenticated write tool.")
            template_fields = operation.get("proposed_fields")
            if not isinstance(template_fields, Mapping) or set(reviewed_fields) != set(template_fields):
                raise QueueValidationError("Reviewed source field names must exactly match the server-generated action.")
            record_ids = sorted({str(value) for value in operation.get("record_ids", []) if value})
            if not record_ids:
                raise QueueValidationError("The proposed source action has no target record IDs.")
            action_identity = {
                "execution_id": plan.get("execution_id"), "operation_index": operation_index,
                "tool": tool, "record_ids": record_ids, "proposed_fields": reviewed_fields,
            }
            outbox_id = "hsa1_" + sha256(_json(action_identity).encode("utf-8")).hexdigest()
            existing = connection.execute("SELECT * FROM source_action_outbox WHERE id=?", (outbox_id,)).fetchone()
            if existing and str(existing["status"]) in {"pending", "executing", "needs_review", "completed"}:
                outbox = self._serialize_source_action(existing)
                idempotent = True
                connection.commit()
            else:
                uncertain = connection.execute(
                    """SELECT id FROM source_action_outbox WHERE workstream_fingerprint=?
                       AND operation_index=? AND status IN ('executing','needs_review') LIMIT 1""",
                    (workstream_id, operation_index),
                ).fetchone()
                if uncertain:
                    raise QueueConflict("Reconcile the existing source write before queueing this action again.")
                connection.execute(
                    """UPDATE source_action_outbox SET status='cancelled',
                       error='Superseded by a newly reviewed source action', version=version+1
                       WHERE workstream_fingerprint=? AND operation_index=? AND status='pending'""",
                    (workstream_id, operation_index),
                )
                queued_at = _utc_now()
                values = (
                    outbox_id, workstream_id, scope_id, portfolio_id, str(plan.get("execution_id") or ""),
                    str(workstream["selected_path_id"] or ""), operation_index,
                    str(operation.get("system") or ""), tool, str(operation.get("object") or ""),
                    _json(record_ids), _json(reviewed_fields), _json(operation.get("preflight") or []), queued_at,
                )
                if existing:
                    connection.execute(
                        """UPDATE source_action_outbox SET workstream_fingerprint=?, scope_id=?, portfolio_id=?,
                           execution_id=?, path_id=?, operation_index=?, system=?, tool=?, object_name=?,
                           record_ids_json=?, proposed_fields_json=?, preflight_json=?, status='pending', queued_at=?,
                           claimed_at=NULL, completed_at=NULL, source_links_json=NULL, result_summary=NULL, error=NULL,
                           version=version+1 WHERE id=?""",
                        values[1:] + (outbox_id,),
                    )
                else:
                    connection.execute(
                        """INSERT INTO source_action_outbox(
                               id, workstream_fingerprint, scope_id, portfolio_id, execution_id, path_id,
                               operation_index, system, tool, object_name, record_ids_json, proposed_fields_json,
                               preflight_json, status, queued_at
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)""",
                        values,
                    )
                connection.execute("UPDATE workstreams SET version=version+1 WHERE fingerprint=?", (workstream_id,))
                self._event(
                    connection, workstream_id=workstream_id, instance_id=None,
                    event_type="source_action_queued", actor="local_dashboard",
                    payload={"outbox_id": outbox_id, "operation_index": operation_index, "tool": tool, "record_ids": record_ids},
                )
                connection.commit()
                outbox = self._serialize_source_action(
                    connection.execute("SELECT * FROM source_action_outbox WHERE id=?", (outbox_id,)).fetchone()
                )
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        workstream_result = self.get_workstream(
            workstream_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=owned,
        )
        if not workstream_result or not outbox:
            raise QueueError("The queued source action is unavailable.")
        return {"workstream": workstream_result, "outbox": outbox, "execution": "already_" + outbox["status"] if idempotent else "queued_not_executed"}

    def claim_source_action(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
        account_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_source_action(connection, outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=account_ids)
            if not row:
                raise QueueValidationError("Unknown source-action outbox item.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict("The source action changed; list pending actions again.")
            if str(row["status"]) != "pending":
                raise QueueValidationError(f"Cannot claim a {row['status']} source action.")
            connection.execute(
                "UPDATE source_action_outbox SET status='executing', claimed_at=?, version=version+1 WHERE id=?",
                (_utc_now(), outbox_id),
            )
            self._event(connection, workstream_id=str(row["workstream_fingerprint"]), instance_id=None,
                        event_type="source_action_claimed", actor="glean_pi", payload={"outbox_id": outbox_id})
            connection.commit()
            return self._serialize_source_action(connection.execute("SELECT * FROM source_action_outbox WHERE id=?", (outbox_id,)).fetchone())
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def complete_source_action(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
        source_links: Sequence[str], result_summary: str, account_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        links = sorted({str(value).strip() for value in source_links if str(value).strip()})
        allowed_host_suffixes = (".salesforce.com", ".force.com", ".rocketlane.com")
        if not links or any(
            urlsplit(value).scheme != "https"
            or not any((urlsplit(value).hostname or "").lower().endswith(suffix) for suffix in allowed_host_suffixes)
            for value in links
        ):
            raise QueueValidationError("Record at least one trusted Salesforce or Rocketlane HTTPS source link after the post-write read.")
        summary = str(result_summary or "").strip()[:1000]
        if not summary:
            raise QueueValidationError("Record the observed post-write result.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_source_action(connection, outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=account_ids)
            if not row:
                raise QueueValidationError("Unknown source-action outbox item.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict("The source action changed; do not record completion twice.")
            if str(row["status"]) not in {"executing", "needs_review"}:
                raise QueueValidationError(f"Cannot complete a {row['status']} source action.")
            completed_at = _utc_now()
            connection.execute(
                """UPDATE source_action_outbox SET status='completed', completed_at=?, source_links_json=?,
                   result_summary=?, error=NULL, version=version+1 WHERE id=?""",
                (completed_at, _json(links), summary, outbox_id),
            )
            connection.execute("UPDATE workstreams SET version=version+1 WHERE fingerprint=?", (row["workstream_fingerprint"],))
            self._event(connection, workstream_id=str(row["workstream_fingerprint"]), instance_id=None,
                        event_type="source_action_completed", actor="glean_pi_mcp",
                        payload={"outbox_id": outbox_id, "source_links": links, "result": summary})
            connection.commit()
            return self._serialize_source_action(connection.execute("SELECT * FROM source_action_outbox WHERE id=?", (outbox_id,)).fetchone())
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def mark_source_action_uncertain(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
        error: str, account_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        reason = str(error or "").strip()[:500]
        if not reason:
            raise QueueValidationError("Describe why the source write needs review.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_source_action(connection, outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=account_ids)
            if not row or int(row["version"]) != int(expected_version):
                raise QueueConflict("The source action changed; list it again before updating.")
            if str(row["status"]) != "executing":
                raise QueueValidationError(f"Cannot flag a {row['status']} source action for review.")
            connection.execute("UPDATE source_action_outbox SET status='needs_review', error=?, version=version+1 WHERE id=?", (reason, outbox_id))
            connection.execute("UPDATE workstreams SET version=version+1 WHERE fingerprint=?", (row["workstream_fingerprint"],))
            self._event(connection, workstream_id=str(row["workstream_fingerprint"]), instance_id=None,
                        event_type="source_action_uncertain", actor="glean_pi_mcp", payload={"outbox_id": outbox_id, "error": reason})
            connection.commit()
            return self._serialize_source_action(connection.execute("SELECT * FROM source_action_outbox WHERE id=?", (outbox_id,)).fetchone())
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def retry_source_action(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
        confirmed_not_applied: bool, account_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        if confirmed_not_applied is not True:
            raise QueueValidationError("Confirm a fresh read proved the source values were not applied before retrying.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_source_action(connection, outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=account_ids)
            if not row:
                raise QueueValidationError("Unknown source-action outbox item.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict("The source action changed; list it again before retrying.")
            if str(row["status"]) != "needs_review":
                raise QueueValidationError(f"Cannot retry a {row['status']} source action.")
            connection.execute(
                "UPDATE source_action_outbox SET status='pending', claimed_at=NULL, error=NULL, version=version+1 WHERE id=?",
                (outbox_id,),
            )
            connection.execute("UPDATE workstreams SET version=version+1 WHERE fingerprint=?", (row["workstream_fingerprint"],))
            self._event(connection, workstream_id=str(row["workstream_fingerprint"]), instance_id=None,
                        event_type="source_action_retry_authorized", actor="glean_pi_mcp",
                        payload={"outbox_id": outbox_id, "fresh_read_confirmed_not_applied": True})
            connection.commit()
            return self._serialize_source_action(connection.execute("SELECT * FROM source_action_outbox WHERE id=?", (outbox_id,)).fetchone())
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def action(
        self,
        workstream_id: str,
        *,
        scope_id: str,
        action: str,
        expected_version: int,
        actor: str = "local_dashboard",
        payload: Optional[Mapping[str, Any]] = None,
        account_ids: Optional[Iterable[str]] = None,
        portfolio_id: str = "local-default",
    ) -> Dict[str, Any]:
        data = dict(payload or {})
        owned = sorted({str(value) for value in account_ids}) if account_ids is not None else None
        connection = self._connect()
        slack_recipient: Optional[str] = None
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._expire_temporary_states(connection, scope_id=scope_id, portfolio_id=portfolio_id)
            query = "SELECT * FROM workstreams WHERE fingerprint=? AND scope_id=? AND portfolio_id=?"
            params: List[Any] = [workstream_id, scope_id, portfolio_id]
            if owned is not None:
                if owned:
                    query += (
                        " AND EXISTS (SELECT 1 FROM instances oi WHERE oi.workstream_fingerprint=workstreams.fingerprint "
                        "AND oi.account_id IN (" + ",".join("?" for _ in owned) + "))"
                    )
                    params.extend(owned)
                else:
                    query += " AND 1=0"
            row = connection.execute(query, params).fetchone()
            if not row:
                raise QueueValidationError("Unknown remediation workstream.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict("The remediation workstream changed; reload before applying this action.")

            current = str(row["status"])
            new_status = current
            updates: Dict[str, Any] = {}
            event_payload: Dict[str, Any] = {}
            if action == "acknowledge":
                if current not in {"open", "snoozed"}:
                    raise QueueValidationError(f"Cannot acknowledge a {current} workstream.")
                new_status = "acknowledged"
            elif action in {"start", "resume"}:
                if current not in {"open", "acknowledged", "snoozed", "pending_validation"}:
                    raise QueueValidationError(f"Cannot start a {current} workstream.")
                new_status = "in_progress"
                updates["snoozed_until"] = None
            elif action == "ready_for_validation":
                if current not in {"acknowledged", "in_progress"}:
                    raise QueueValidationError(f"Cannot validate a {current} workstream.")
                new_status = "pending_validation"
            elif action == "select_path":
                path_id = str(data.get("path_id") or "").strip()
                paths = _loads(row["paths_json"], [])
                selected = next((item for item in paths if str(item.get("id")) == path_id), None)
                if not selected:
                    raise QueueValidationError("Select a valid remediation path.")
                connection.execute(
                    """UPDATE slack_outbox SET status='cancelled', message_text='',
                       error='Superseded by a selected-path change', version=version+1
                       WHERE workstream_fingerprint=? AND status='pending'""",
                    (workstream_id,),
                )
                connection.execute(
                    """UPDATE source_action_outbox SET status='cancelled',
                       error='Superseded by a selected-path change', version=version+1
                       WHERE workstream_fingerprint=? AND status='pending'""",
                    (workstream_id,),
                )
                updates.update({
                    "selected_path_id": path_id,
                    "selected_target_tier": selected["target_tier"],
                    "selected_path_json": _json(selected),
                    "execution_plan_json": None,
                    "execution_path_id": None,
                    "execution_prepared_at": None,
                    "mcp_request_copied_at": None,
                    "slack_prepared_at": None,
                    "slack_copied_at": None,
                    "slack_recipient_id": None,
                    "slack_channel_id": None,
                    "slack_message_ts": None,
                    "slack_permalink": None,
                    "slack_sent_at": None,
                    "slack_sent_path_id": None,
                    "slack_outbox_id": None,
                    "slack_client_msg_id": None,
                    "slack_message_sha256": None,
                })
                event_payload = {"path_id": path_id, "target_tier": selected["target_tier"], "execution_plan_invalidated": True}
            elif action == "prepare_execution":
                plan = data.get("execution_plan")
                if not isinstance(plan, Mapping):
                    raise QueueValidationError("A server-generated execution plan is required.")
                selected_path = plan.get("selected_path")
                plan_path_id = str(selected_path.get("id") if isinstance(selected_path, Mapping) else "")
                if str(plan.get("workstream_id") or "") != workstream_id or plan_path_id != str(row["selected_path_id"]):
                    raise QueueValidationError("The execution plan does not match the selected workstream path.")
                if plan.get("source_write_performed") is not False:
                    raise QueueValidationError("Execution preparation cannot claim that a source write occurred.")
                serialized_plan = _json(plan)
                if len(serialized_plan.encode("utf-8")) > 500_000:
                    raise QueueValidationError("The execution plan is too large.")
                updates.update({
                    "execution_plan_json": serialized_plan,
                    "execution_path_id": plan_path_id,
                    "execution_prepared_at": _utc_now(),
                    "mcp_request_copied_at": None,
                    "slack_prepared_at": None,
                    "slack_copied_at": None,
                })
                event_payload = {
                    "execution_id": str(plan.get("execution_id") or ""),
                    "path_id": plan_path_id,
                    "execution_mode": str(plan.get("execution_mode") or ""),
                    "delivery": "prepared_not_executed",
                }
            elif action == "record_mcp_request_copy":
                if not row["execution_prepared_at"] or not row["execution_plan_json"]:
                    raise QueueValidationError("Prepare MCP next steps before recording a copy.")
                updates["mcp_request_copied_at"] = _utc_now()
                event_payload = {
                    "execution_path_id": row["execution_path_id"],
                    "delivery": "copied_not_executed",
                }
            elif action == "prepare_slack":
                slack_recipient = str(data.get("recipient") or "").strip()
                if not slack_recipient or len(slack_recipient) > 200:
                    raise QueueValidationError("A valid Slack recipient or team label is required.")
                updates.update({
                    "assignee": slack_recipient,
                    "slack_recipient": slack_recipient,
                    "slack_prepared_at": _utc_now(),
                    "slack_copied_at": None,
                })
                event_payload = {"recipient": slack_recipient, "delivery": "prepared_not_sent"}
            elif action == "record_slack_copy":
                if not row["slack_prepared_at"]:
                    raise QueueValidationError("Prepare a Slack follow-up before recording a copy.")
                updates["slack_copied_at"] = _utc_now()
                event_payload = {"recipient": row["slack_recipient"], "delivery": "copied_not_sent"}
            elif action == "snooze":
                if current not in ACTIVE_WORKSTREAM_STATUSES:
                    raise QueueValidationError(f"Cannot snooze a {current} workstream.")
                until = self._validate_future_date(data.get("until"), "snooze")
                new_status = "snoozed"
                updates["snoozed_until"] = until
                event_payload = {"until": until}
            elif action == "waive":
                if current not in ACTIVE_WORKSTREAM_STATUSES:
                    raise QueueValidationError(f"Cannot waive a {current} workstream.")
                reason = str(data.get("reason") or "").strip()
                approved_by = str(data.get("approved_by") or "").strip()
                expires_on = self._validate_future_date(data.get("expires_on"), "waiver expiration")
                if not reason or len(reason) > 1000 or not approved_by or len(approved_by) > 200:
                    raise QueueValidationError("Waivers require a reason, approver, and future expiration date.")
                new_status = "waived"
                updates.update({
                    "waiver_reason": reason,
                    "waiver_expires_on": expires_on,
                    "waiver_approved_by": approved_by,
                })
                event_payload = {"reason": reason, "expires_on": expires_on, "approved_by": approved_by}
            else:
                raise QueueValidationError("Unsupported remediation action.")

            assignments = ["status=?", "version=version+1"]
            values: List[Any] = [new_status]
            for column, value in updates.items():
                assignments.append(f"{column}=?")
                values.append(value)
            values.append(workstream_id)
            connection.execute(
                f"UPDATE workstreams SET {', '.join(assignments)} WHERE fingerprint=?", values,
            )
            self._event(
                connection, workstream_id=workstream_id, instance_id=None,
                event_type=f"action_{action}", actor=actor, payload=event_payload,
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        workstream = self.get_workstream(
            workstream_id, scope_id=scope_id, portfolio_id=portfolio_id, account_ids=owned,
        )
        if not workstream:
            raise QueueError("The updated remediation workstream is unavailable.")
        result: Dict[str, Any] = {"workstream": workstream}
        if slack_recipient is not None:
            result["slack_message"] = format_slack_followup(workstream, slack_recipient)
            result["delivery"] = "prepared_not_sent"
        elif action == "record_slack_copy":
            result["delivery"] = "copied_not_sent"
        elif action == "prepare_execution":
            result["execution_workspace"] = workstream.get("execution_plan")
            result["execution"] = "prepared_not_executed"
        elif action == "record_mcp_request_copy":
            result["execution"] = "copied_not_executed"
        return result

    # ------------------------------------------------------------------
    # Threshold notifications
    #
    # Persistence only. Every decision about *whether* a rung has been crossed
    # lives in hours_recon.notifications as a pure function; this section stores
    # the outcome and enforces the once-ever guarantees at the database level.
    # ------------------------------------------------------------------

    @staticmethod
    def _notification_event(
        connection: sqlite3.Connection,
        *,
        scope_id: str,
        portfolio_id: str,
        event_type: str,
        actor: str,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> None:
        connection.execute(
            """INSERT INTO notification_events(scope_id, portfolio_id, event_type, actor, created_at, payload_json)
               VALUES(?,?,?,?,?,?)""",
            (scope_id, portfolio_id, event_type, actor, _utc_now(), _json(dict(payload or {}))),
        )

    def load_threshold_state(self, *, scope_id: str, portfolio_id: str) -> List[Dict[str, Any]]:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM threshold_state WHERE scope_id=? AND portfolio_id=?",
                (scope_id, portfolio_id),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()

    def apply_notification_cycle(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        retrieval_id: str,
        observations: Sequence[Mapping[str, Any]],
        crossings: Sequence[Mapping[str, Any]],
        migrations: Sequence[Mapping[str, Any]] = (),
        queue_crossings: bool = True,
    ) -> Dict[str, Any]:
        """Persist one evaluation atomically.

        Ordering inside the transaction is load bearing. The crossing ledger row
        is written *before* the high-water mark advances, and both happen in the
        same transaction, so a crash leaves neither: the crossing is simply
        re-detected on the next refresh. Advancing the mark first would strand
        the notification permanently once delivery is deferred to a weekly digest.

        ``queue_crossings`` is False in observe_only mode, which records the
        high-water marks and the observation trail without creating deliverable
        crossings. That is what makes the silent backfill possible.
        """
        if not retrieval_id:
            raise QueueValidationError("A source retrieval ID is required.")
        if not scope_id or not portfolio_id:
            raise QueueValidationError("A scope and portfolio are required.")
        now = _utc_now()
        recorded: List[Dict[str, Any]] = []
        suppressed: List[Dict[str, Any]] = []
        migrated: List[Dict[str, Any]] = []
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            # 1. Carry high-water marks across a rotated package ID before any
            #    rung is evaluated against them.
            for migration in migrations:
                moved = connection.execute(
                    """UPDATE threshold_state
                          SET package_id=?, entitlement_key=?, last_evaluated_at=?
                        WHERE scope_id=? AND portfolio_id=? AND account_id=?
                          AND package_id=? AND entitlement_key=?""",
                    (
                        str(migration["to_package_id"]), str(migration["to_entitlement_key"]), now,
                        scope_id, portfolio_id, str(migration["account_id"]),
                        str(migration["from_package_id"]), str(migration["from_entitlement_key"]),
                    ),
                ).rowcount
                if moved:
                    migrated.append(dict(migration))
                    self._notification_event(
                        connection, scope_id=scope_id, portfolio_id=portfolio_id,
                        event_type="entitlement_key_migrated", actor="hours_recon",
                        payload=dict(migration),
                    )

            # 2. Ledger rows first. The unique index is the once-ever guarantee.
            for crossing in crossings:
                crossing_id = "hnc1_" + sha256(
                    "\n".join([
                        scope_id, portfolio_id, str(crossing["account_id"]),
                        str(crossing["package_id"]), str(crossing["entitlement_key"]),
                        str(int(crossing["threshold"])),
                    ]).encode("utf-8")
                ).hexdigest()
                if not queue_crossings:
                    suppressed.append({"crossing": dict(crossing), "reason": "observe_only"})
                    continue
                try:
                    connection.execute(
                        """INSERT INTO threshold_crossings(
                               id, scope_id, portfolio_id, account_id, account_name, account_owner_email,
                               package_id, package_label, entitlement_key, threshold, pct,
                               consumed_hours, sold_hours, remaining_hours, expiration_date,
                               days_to_expiration, overage_hours, unapproved_hours, entitlement_changed,
                               skipped_rungs_json, detected_at, detected_retrieval_id, delivery_state,
                               outbox_id, version)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,1)""",
                        (
                            crossing_id, scope_id, portfolio_id, str(crossing["account_id"]),
                            str(crossing["account_name"]), str(crossing.get("account_owner_email") or ""),
                            str(crossing["package_id"]), str(crossing["package_label"]),
                            str(crossing["entitlement_key"]), int(crossing["threshold"]),
                            float(crossing["pct"]), float(crossing["consumed_hours"]),
                            float(crossing["sold_hours"]), float(crossing["remaining_hours"]),
                            crossing.get("expiration_date"), crossing.get("days_to_expiration"),
                            float(crossing.get("overage_hours") or 0.0),
                            float(crossing.get("unapproved_hours") or 0.0),
                            1 if crossing.get("entitlement_changed") else 0,
                            _json(list(crossing.get("skipped_rungs") or [])),
                            now, retrieval_id, "pending",
                        ),
                    )
                except sqlite3.IntegrityError:
                    suppressed.append({"crossing": dict(crossing), "reason": "crossing_exists"})
                    continue
                recorded.append({"id": crossing_id, **dict(crossing)})
                self._notification_event(
                    connection, scope_id=scope_id, portfolio_id=portfolio_id,
                    event_type="threshold_detected", actor="hours_recon",
                    payload={"crossing_id": crossing_id, "account_id": crossing["account_id"],
                             "package_id": crossing["package_id"], "threshold": crossing["threshold"],
                             "pct": crossing["pct"], "retrieval_id": retrieval_id},
                )

            # 3. High-water marks and last-seen values, in the same transaction.
            for observation in observations:
                key = (
                    scope_id, portfolio_id, str(observation["account_id"]),
                    str(observation["package_id"]), str(observation["entitlement_key"]),
                )
                existing = connection.execute(
                    """SELECT high_water_threshold, high_water_pct, regression_count
                         FROM threshold_state
                        WHERE scope_id=? AND portfolio_id=? AND account_id=?
                          AND package_id=? AND entitlement_key=?""",
                    key,
                ).fetchone()
                pct = observation.get("pct")
                pct_value = float(pct) if pct is not None else None
                reached = int(observation.get("reached_threshold") or 0)
                if existing is None:
                    connection.execute(
                        """INSERT INTO threshold_state(
                               scope_id, portfolio_id, account_id, package_id, entitlement_key,
                               economic_key, high_water_threshold, high_water_pct, last_pct,
                               last_consumed_hours, last_sold_hours, regression_count,
                               last_retrieval_id, last_evaluated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        key + (
                            str(observation["economic_key"]), reached, pct_value or 0.0, pct_value,
                            observation.get("consumed_hours"), observation.get("sold_hours"),
                            1 if observation.get("regressed") else 0, retrieval_id, now,
                        ),
                    )
                else:
                    connection.execute(
                        """UPDATE threshold_state
                              SET economic_key=?,
                                  high_water_threshold=MAX(high_water_threshold, ?),
                                  high_water_pct=MAX(high_water_pct, ?),
                                  last_pct=?, last_consumed_hours=?, last_sold_hours=?,
                                  regression_count=regression_count + ?,
                                  last_retrieval_id=?, last_evaluated_at=?
                            WHERE scope_id=? AND portfolio_id=? AND account_id=?
                              AND package_id=? AND entitlement_key=?""",
                        (
                            str(observation["economic_key"]), reached, pct_value or 0.0,
                            pct_value, observation.get("consumed_hours"), observation.get("sold_hours"),
                            1 if observation.get("regressed") else 0, retrieval_id, now,
                        ) + key,
                    )
                if observation.get("regressed"):
                    self._notification_event(
                        connection, scope_id=scope_id, portfolio_id=portfolio_id,
                        event_type="usage_regressed", actor="hours_recon",
                        payload={"account_id": observation["account_id"],
                                 "package_id": observation["package_id"],
                                 "pct": pct_value, "retrieval_id": retrieval_id},
                    )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {
            "recorded": recorded,
            "suppressed": suppressed,
            "migrated": migrated,
            "retrieval_id": retrieval_id,
        }

    def list_threshold_crossings(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        delivery_state: Optional[str] = None,
        account_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        if delivery_state and delivery_state not in CROSSING_DELIVERY_STATES:
            raise QueueValidationError("Select a valid crossing delivery state.")
        connection = self._connect()
        try:
            query = "SELECT * FROM threshold_crossings WHERE scope_id=? AND portfolio_id=?"
            values: List[Any] = [scope_id, portfolio_id]
            if delivery_state:
                query += " AND delivery_state=?"
                values.append(delivery_state)
            if account_ids is not None:
                owned = sorted({str(value) for value in account_ids})
                if not owned:
                    query += " AND 1=0"
                else:
                    query += " AND account_id IN (" + ",".join("?" for _ in owned) + ")"
                    values.extend(owned)
            query += " ORDER BY account_name, package_label, threshold"
            rows = connection.execute(query, values).fetchall()
            return [self._serialize_crossing(row) for row in rows]
        finally:
            connection.close()

    @staticmethod
    def _serialize_crossing(row: sqlite3.Row) -> Dict[str, Any]:
        item = dict(row)
        item["entitlement_changed"] = bool(item.get("entitlement_changed"))
        item["skipped_rungs"] = _loads(item.pop("skipped_rungs_json", "[]"), [])
        return item

    @staticmethod
    def _serialize_email(row: sqlite3.Row) -> Dict[str, Any]:
        item = dict(row)
        item["recipients"] = _loads(item.pop("recipients_json", "[]"), [])
        item["crossing_ids"] = _loads(item.pop("crossing_ids_json", "[]"), [])
        return item

    def queue_email_digest(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        recipient_group_key: str,
        recipients: Sequence[str],
        digest_window_key: str,
        crossing_ids: Sequence[str],
        subject: str,
        body_text: str,
        sender_email: str,
    ) -> Dict[str, Any]:
        addresses = [str(value).strip().lower() for value in recipients if str(value).strip()]
        if not addresses:
            raise QueueValidationError("A digest needs at least one recipient.")
        ids = [str(value) for value in crossing_ids if str(value)]
        if not ids:
            raise QueueValidationError("A digest needs at least one crossing.")
        body = str(body_text or "")
        if not body.strip():
            raise QueueValidationError("A digest needs a rendered body.")
        if not str(sender_email or "").strip():
            raise QueueValidationError("A digest needs a sender identity.")
        body_digest = sha256(body.encode("utf-8")).hexdigest()
        outbox_id = "hne1_" + sha256(
            "\n".join([scope_id, portfolio_id, recipient_group_key, digest_window_key, body_digest]).encode("utf-8")
        ).hexdigest()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """INSERT INTO email_outbox(
                           id, scope_id, portfolio_id, recipient_group_key, recipients_json,
                           digest_window_key, crossing_ids_json, crossing_count, subject,
                           body_text, body_sha256, sender_email, status, queued_at, version)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,1)""",
                    (
                        outbox_id, scope_id, portfolio_id, recipient_group_key, _json(addresses),
                        digest_window_key, _json(ids), len(ids), str(subject),
                        body, body_digest, str(sender_email).strip().lower(), _utc_now(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                connection.rollback()
                raise QueueConflict(
                    "A digest for this recipient and week is already awaiting delivery."
                ) from exc
            placeholders = ",".join("?" for _ in ids)
            # A crossing leaves the pending ledger as soon as *any* digest carries
            # it. The same crossing is normally routed to two recipients (the
            # account owner and the AIOM), and both digests list it, but only the
            # first claims it here. That is what stops the next assembly from
            # reporting it again, and it means outbox_id records the first digest
            # that carried the crossing rather than every one that mentions it.
            connection.execute(
                f"""UPDATE threshold_crossings
                       SET delivery_state='queued', outbox_id=?, version=version+1
                     WHERE scope_id=? AND portfolio_id=? AND delivery_state='pending'
                       AND id IN ({placeholders})""",
                [outbox_id, scope_id, portfolio_id] + ids,
            )
            self._notification_event(
                connection, scope_id=scope_id, portfolio_id=portfolio_id,
                event_type="digest_queued", actor="hours_recon",
                payload={"outbox_id": outbox_id, "recipients": addresses,
                         "window": digest_window_key, "crossing_count": len(ids)},
            )
            connection.commit()
            row = connection.execute("SELECT * FROM email_outbox WHERE id=?", (outbox_id,)).fetchone()
            return self._serialize_email(row)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def list_email_outbox(
        self, *, scope_id: str, portfolio_id: str, status: Optional[str] = "pending",
    ) -> List[Dict[str, Any]]:
        if status and status not in EMAIL_OUTBOX_STATUSES:
            raise QueueValidationError("Select a valid email outbox status.")
        connection = self._connect()
        try:
            query = "SELECT * FROM email_outbox WHERE scope_id=? AND portfolio_id=?"
            values: List[Any] = [scope_id, portfolio_id]
            if status:
                query += " AND status=?"
                values.append(status)
            query += " ORDER BY queued_at, id"
            return [self._serialize_email(row) for row in connection.execute(query, values).fetchall()]
        finally:
            connection.close()

    def _email_transition(
        self,
        outbox_id: str,
        *,
        scope_id: str,
        portfolio_id: str,
        expected_version: int,
        allowed_from: Set[str],
        assignments: str,
        values: Sequence[Any],
        event_type: str,
        event_payload: Mapping[str, Any],
        conflict_message: str,
    ) -> Dict[str, Any]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM email_outbox WHERE id=? AND scope_id=? AND portfolio_id=?",
                (outbox_id, scope_id, portfolio_id),
            ).fetchone()
            if not row:
                raise QueueValidationError("Unknown email outbox item.")
            if int(row["version"]) != int(expected_version):
                raise QueueConflict(conflict_message)
            if str(row["status"]) not in allowed_from:
                raise QueueValidationError(f"Cannot {event_type.replace('digest_', '')} a {row['status']} digest.")
            connection.execute(
                f"UPDATE email_outbox SET {assignments}, version=version+1 WHERE id=?",
                list(values) + [outbox_id],
            )
            self._notification_event(
                connection, scope_id=scope_id, portfolio_id=portfolio_id,
                event_type=event_type, actor="glean_pi",
                payload={"outbox_id": outbox_id, **dict(event_payload)},
            )
            connection.commit()
            updated = connection.execute("SELECT * FROM email_outbox WHERE id=?", (outbox_id,)).fetchone()
            return self._serialize_email(updated)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def claim_email_outbox(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
    ) -> Dict[str, Any]:
        return self._email_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"pending"}, assignments="status='sending', claimed_at=?", values=[_utc_now()],
            event_type="digest_claimed", event_payload={"delivery": "sending_not_confirmed"},
            conflict_message="The digest changed; list pending digests again.",
        )

    def complete_email_outbox(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
        provider_message_id: str,
    ) -> Dict[str, Any]:
        message_id = str(provider_message_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._@<>+=/-]{4,512}", message_id):
            raise QueueValidationError("A real provider message ID is required to record delivery.")
        result = self._email_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"sending", "needs_review"},
            assignments="status='sent', sent_at=?, provider_message_id=?, error=NULL",
            values=[_utc_now(), message_id],
            event_type="digest_sent", event_payload={"provider_message_id": message_id},
            conflict_message="The digest changed; do not record delivery twice.",
        )
        connection = self._connect()
        try:
            ids = [str(value) for value in result.get("crossing_ids") or []]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                connection.execute(
                    f"""UPDATE threshold_crossings SET delivery_state='sent', version=version+1
                         WHERE scope_id=? AND portfolio_id=? AND outbox_id=? AND id IN ({placeholders})""",
                    [scope_id, portfolio_id, outbox_id] + ids,
                )
                connection.commit()
        finally:
            connection.close()
        return result

    def mark_email_outbox_uncertain(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int, error: str,
    ) -> Dict[str, Any]:
        detail = str(error or "").strip()[:500] or "Delivery result was uncertain."
        return self._email_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"sending"}, assignments="status='needs_review', error=?", values=[detail],
            event_type="digest_uncertain", event_payload={"error": detail},
            conflict_message="The digest changed; review it before retrying.",
        )

    def retry_email_outbox(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
        confirmed_not_delivered: bool,
    ) -> Dict[str, Any]:
        if not confirmed_not_delivered:
            raise QueueValidationError(
                "Confirm the digest was not delivered before retrying; otherwise recipients receive it twice."
            )
        return self._email_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"needs_review"}, assignments="status='pending', claimed_at=NULL, error=NULL", values=[],
            event_type="digest_retry_armed", event_payload={"confirmed_not_delivered": True},
            conflict_message="The digest changed; list it again before retrying.",
        )

    def cancel_email_outbox(
        self, outbox_id: str, *, scope_id: str, portfolio_id: str, expected_version: int,
    ) -> Dict[str, Any]:
        result = self._email_transition(
            outbox_id, scope_id=scope_id, portfolio_id=portfolio_id, expected_version=expected_version,
            allowed_from={"pending", "needs_review"},
            assignments="status='cancelled', error=NULL", values=[],
            event_type="digest_cancelled", event_payload={},
            conflict_message="The digest changed; list it again before cancelling.",
        )
        # Cancelling a delivery attempt returns its crossings to the pending
        # ledger so the next digest still reports them. The crossing is the
        # durable fact; the email was only an attempt to deliver it.
        connection = self._connect()
        try:
            connection.execute(
                """UPDATE threshold_crossings SET delivery_state='pending', outbox_id=NULL, version=version+1
                     WHERE scope_id=? AND portfolio_id=? AND outbox_id=? AND delivery_state='queued'""",
                (scope_id, portfolio_id, outbox_id),
            )
            connection.commit()
        finally:
            connection.close()
        return result

    def notification_events(
        self, *, scope_id: str, portfolio_id: str, limit: int = 100,
    ) -> List[Dict[str, Any]]:
        connection = self._connect()
        try:
            rows = connection.execute(
                """SELECT * FROM notification_events WHERE scope_id=? AND portfolio_id=?
                   ORDER BY id DESC LIMIT ?""",
                (scope_id, portfolio_id, max(1, min(int(limit), 1000))),
            ).fetchall()
            return [{**dict(row), "payload": _loads(row["payload_json"], {})} for row in rows]
        finally:
            connection.close()

    def cancel_pending_crossings(self, *, scope_id: str, portfolio_id: str, reason: str) -> int:
        """Retire crossings that are still awaiting delivery.

        Used by the silent backfill so seeding a baseline cannot leave historical
        crossings queued for the first real digest.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cancelled = connection.execute(
                """UPDATE threshold_crossings SET delivery_state='cancelled', version=version+1
                     WHERE scope_id=? AND portfolio_id=? AND delivery_state='pending'""",
                (scope_id, portfolio_id),
            ).rowcount
            if cancelled:
                self._notification_event(
                    connection, scope_id=scope_id, portfolio_id=portfolio_id,
                    event_type="crossings_cancelled", actor="hours_recon",
                    payload={"count": cancelled, "reason": str(reason)},
                )
            connection.commit()
            return int(cancelled or 0)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def record_baseline_seeded(
        self,
        *,
        scope_id: str,
        portfolio_id: str,
        retrieval_id: str,
        seeded_thresholds: Mapping[str, Any],
        cancelled_crossings: int,
    ) -> None:
        """Audit the silent backfill that suppressed already-breached rungs.

        Seeding writes high-water marks without creating a crossing, so without
        this row a later reader finds a package pinned at 50% with no crossing
        and no explanation, and cannot tell a deliberate baseline apart from a
        notification that was silently lost. This is the only record that the
        suppression was intentional.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._notification_event(
                connection, scope_id=scope_id, portfolio_id=portfolio_id,
                event_type="baseline_seeded", actor="hours_recon",
                payload={
                    "retrieval_id": str(retrieval_id),
                    "package_count": len(seeded_thresholds),
                    "seeded_thresholds": {str(key): value for key, value in seeded_thresholds.items()},
                    "suppressed_rungs": sorted(
                        {int(value) for value in seeded_thresholds.values() if value},
                    ),
                    "cancelled_pending_crossings": int(cancelled_crossings),
                },
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
