#!/usr/bin/env python3
"""Hours Recon local web application."""

from __future__ import annotations

import argparse
import json
import mimetypes
import re
import secrets
import socket
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import parse_qs, unquote, urlparse

from hours_recon.config import ROOT, settings
from hours_recon.remediation_store import QueueConflict, QueueError, QueueValidationError
from hours_recon.service import ReconciliationService
from hours_recon.source_refresh import SourceRefreshError

STATIC_ROOT = ROOT / "static"

#: Anything a scenario slider can send that is not a plausible weekly workload.
#: Rejected rather than clamped, so a typo does not silently become a plan.
MAX_SCENARIO_WEEKLY_HOURS = 168.0


def _optional_hours(value: Any) -> Any:
    if value in (None, ""):
        return None
    hours = float(value)
    if hours < 0 or hours > MAX_SCENARIO_WEEKLY_HOURS:
        raise ValueError(f"weekly_hours must be between 0 and {MAX_SCENARIO_WEEKLY_HOURS:g}.")
    return hours


def _optional_iso_date(value: Any) -> Any:
    if value in (None, ""):
        return None
    return date.fromisoformat(str(value)[:10])


class HoursReconHandler(BaseHTTPRequestHandler):
    server_version = "HoursRecon/0.1"

    @property
    def service(self) -> ReconciliationService:
        return self.server.service  # type: ignore[attr-defined]

    def _request_host_allowed(self) -> bool:
        host = self.headers.get("Host", "").lower()
        port = self.server.server_port
        return host in {"localhost", f"localhost:{port}", "127.0.0.1", f"127.0.0.1:{port}", "[::1]", f"[::1]:{port}"}

    def _origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        parsed = urlparse(origin)
        port = parsed.port or 80
        return parsed.scheme == "http" and (parsed.hostname or "").lower() in {"localhost", "127.0.0.1", "::1"} and port == self.server.server_port

    def _reject_invalid_host(self) -> bool:
        if self._request_host_allowed():
            return False
        self._json(421, {"error": "Invalid local Host header."})
        return True

    def do_GET(self) -> None:
        if self._reject_invalid_host():
            return
        path = urlparse(self.path).path
        if path == "/api/data":
            self._json(200, self.service.data)
            return
        if path == "/api/status":
            self._json(200, self.service.status())
            return
        if path == "/api/source-refresh":
            # Polled while a refresh runs. Read-only status, so no action token.
            self._json(200, self.service.source_refresh.describe())
            return
        if path == "/api/projection/scenario":
            # A pure computation over the report already served by /api/data:
            # no writes, no source calls, so it stays a GET with no action token.
            query = parse_qs(urlparse(self.path).query)
            try:
                self._json(200, self.service.projection_scenario(
                    account_id=str((query.get("account_id") or [""])[0]),
                    window=str((query.get("window") or ["8w"])[0]),
                    weekly_hours=_optional_hours((query.get("weekly_hours") or [None])[0]),
                    target_date=_optional_iso_date((query.get("target_date") or [None])[0]),
                ))
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if path == "/api/projection/portfolio":
            # Pooled plan across every account; same read-only computation as
            # /api/projection/scenario, one shared weekly capacity.
            query = parse_qs(urlparse(self.path).query)
            try:
                self._json(200, self.service.projection_portfolio(
                    window=str((query.get("window") or ["8w"])[0]),
                    weekly_hours=_optional_hours((query.get("weekly_hours") or [None])[0]),
                    target_date=_optional_iso_date((query.get("target_date") or [None])[0]),
                ))
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if path == "/api/brokering/draft":
            # Read-only composition over the report already in memory: no writes,
            # no source calls, and nothing is queued by looking at a draft.
            query = parse_qs(urlparse(self.path).query)
            try:
                self._json(200, self.service.brokering_draft(
                    account_id=str((query.get("account_id") or [""])[0]),
                    hours=_optional_hours((query.get("hours") or [None])[0]),
                    week_start=(query.get("week_start") or [None])[0],
                    phase=(query.get("phase") or [None])[0],
                    recipient=(query.get("recipient") or [None])[0],
                ))
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if path == "/api/brokering/outbox":
            query = parse_qs(urlparse(self.path).query)
            status = str((query.get("status") or [""])[0]) or None
            try:
                items = self.service.brokering_outbox()
                if status:
                    items = [item for item in items if str(item.get("status")) == status]
                self._json(200, {"items": items, "count": len(items)})
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if path == "/api/agenda":
            # Dated weekly plan. max_per_account caps what one client absorbs in
            # a week; uncapped reproduces the projection panel exactly.
            query = parse_qs(urlparse(self.path).query)
            try:
                self._json(200, self.service.agenda_view(
                    weekly_hours=_optional_hours((query.get("weekly_hours") or [None])[0]),
                    weeks=int((query.get("weeks") or ["8"])[0]),
                    max_per_account=_optional_hours((query.get("max_per_account") or [None])[0]),
                ))
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if path == "/api/delivery":
            # Delivery mix from logged time: shares are historical, not
            # commitments, and the endpoint changes nothing.
            query = parse_qs(urlparse(self.path).query)
            try:
                self._json(200, self.service.delivery_view(
                    account_id=str((query.get("account_id") or [""])[0]),
                ))
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if path == "/api/catalog":
            # What the remaining hours are supposed to buy, per account and pooled.
            # Read-only: it reports gaps against the published Adoption OS shape.
            query = parse_qs(urlparse(self.path).query)
            try:
                self._json(200, self.service.catalog_view(
                    account_id=str((query.get("account_id") or [""])[0]),
                ))
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if path == "/api/planning/brief":
            # Deterministic facts only. Reading the brief cannot change anything,
            # so it needs no action token; proposing a plan back does.
            query = parse_qs(urlparse(self.path).query)
            try:
                self._json(200, self.service.planning_brief(
                    window=str((query.get("window") or ["8w"])[0]),
                    weekly_hours=_optional_hours((query.get("weekly_hours") or [None])[0]),
                ))
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if path == "/api/remediation/source/outbox":
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            query = parse_qs(urlparse(self.path).query)
            status = str((query.get("status") or ["pending"])[0])
            try:
                self._json(200, {"outbox": self.service.list_source_actions(status)})
            except QueueValidationError as exc:
                self._json(400, {"error": str(exc)})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        if path == "/api/remediation/slack/outbox":
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            query = parse_qs(urlparse(self.path).query)
            status = str((query.get("status") or ["pending"])[0])
            try:
                self._json(200, {"outbox": self.service.list_slack_outbox(status)})
            except QueueValidationError as exc:
                self._json(400, {"error": str(exc)})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        if path == "/api/outreach/outbox":
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            query = parse_qs(urlparse(self.path).query)
            channel = str((query.get("channel") or [""])[0]) or None
            status = str((query.get("status") or ["pending"])[0])
            try:
                self._json(200, {"outbox": self.service.outreach_outbox(channel=channel, status=status)})
            except QueueValidationError as exc:
                self._json(400, {"error": str(exc)})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        if path == "/api/notifications/outbox":
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            query = parse_qs(urlparse(self.path).query)
            status = str((query.get("status") or ["pending"])[0])
            try:
                self._json(200, {"outbox": self.service.list_notification_outbox(status)})
            except QueueValidationError as exc:
                self._json(400, {"error": str(exc)})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        if path == "/api/remediation/workstreams":
            query = parse_qs(urlparse(self.path).query)
            allowed = {key: values[0] for key, values in query.items() if key in {"status", "route", "priority", "account_id"} and values}
            try:
                self._json(200, {"workstreams": self.service.list_remediation_workstreams(allowed)})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        if path.startswith("/api/remediation/workstreams/"):
            fingerprint = unquote(path.rsplit("/", 1)[-1])
            if not re.fullmatch(r"hrw2_[a-f0-9]{64}", fingerprint):
                self._json(400, {"error": "Invalid remediation workstream ID."})
                return
            try:
                workstream = self.service.get_remediation_workstream(fingerprint)
                self._json(200, {"workstream": workstream}) if workstream else self._json(404, {"error": "Remediation workstream not found."})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        self._static(path)

    def do_HEAD(self) -> None:
        if self._reject_invalid_host():
            return
        path = urlparse(self.path).path
        if path in {"/api/data", "/api/status"}:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self._security_headers()
            self.end_headers()
            return
        relative = "index.html" if path in {"", "/"} else unquote(path.lstrip("/"))
        candidate = (STATIC_ROOT / relative).resolve()
        if candidate.is_file() and (STATIC_ROOT.resolve() in candidate.parents or candidate == STATIC_ROOT.resolve()):
            content_type = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", content_type + ("; charset=utf-8" if content_type.startswith("text/") else ""))
            self.send_header("Content-Length", str(candidate.stat().st_size))
            self.send_header("Cache-Control", "no-store")
            self._security_headers()
            self.end_headers()
        else:
            self.send_response(404)
            self._security_headers()
            self.end_headers()

    def do_POST(self) -> None:
        if self._reject_invalid_host():
            return
        if not self._origin_allowed():
            self._json(403, {"error": "Cross-origin mutation requests are not allowed."})
            return
        path = urlparse(self.path).path
        if path == "/api/refresh":
            try:
                result = self.service.refresh()
                self._json(200, result)
            except Exception as exc:  # Keep last successful cache visible to the UI.
                error_id = secrets.token_hex(4)
                print(f"Refresh error [{error_id}] {type(exc).__name__}: {exc}")
                self._json(500, {
                    "error": f"Refresh failed (reference {error_id}). Check the server log for details.",
                    "preserved_last_success": True,
                })
            return
        if path == "/api/source-refresh":
            # Starts a real source pull through a configured local command, then
            # imports it with saved hours corrections applied. Mutating and
            # externally visible, so it requires the action token.
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            try:
                self._json(202, self.service.source_refresh.start())
            except SourceRefreshError as exc:
                self._json(400, {"error": str(exc), "status": self.service.source_refresh.describe()})
            return
        source_queue_match = re.fullmatch(r"/api/remediation/workstreams/(hrw2_[a-f0-9]{64})/source/queue", path)
        hours_adjustment_match = re.fullmatch(
            r"/api/hours-adjustments/([^/]+)/(set|clear)", path,
        )
        if hours_adjustment_match:
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            account_id, action = hours_adjustment_match.groups()
            try:
                if action == "set":
                    body = self._read_json_body()
                    result = self.service.set_hours_adjustment(
                        account_id=account_id,
                        corrected_hours=(body or {}).get("corrected_hours"),
                        reason=str((body or {}).get("reason") or ""),
                        actor=self.service.settings.get("requester_email") or "dashboard",
                    )
                else:
                    result = self.service.clear_hours_adjustment(
                        account_id=account_id,
                        actor=self.service.settings.get("requester_email") or "dashboard",
                    )
                self._json(200, result)
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        if path.startswith("/api/concessions/") and path.endswith(("/concede", "/release")):
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            parts = [piece for piece in path.split("/") if piece]
            account_id = parts[2] if len(parts) > 3 else ""
            action = parts[-1]
            try:
                if action == "concede":
                    # Only concede carries a body. Reading one for release raised
                    # "body is missing" outside the handler and crashed the request
                    # instead of answering it.
                    body = self._read_json_body()
                    result = self.service.concede_account(
                        account_id=account_id,
                        reason=str((body or {}).get("reason") or ""),
                        actor=self.service.settings.get("requester_email") or "dashboard",
                    )
                else:
                    result = self.service.release_concession(
                        account_id=account_id,
                        actor=self.service.settings.get("requester_email") or "dashboard",
                    )
                self._json(200, result)
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        brokering_match = re.fullmatch(
            r"/api/brokering/outbox/(hrb1_[a-f0-9]{64})/(claim|sent|uncertain|retry|cancel)", path,
        )
        if path == "/api/brokering/queue" or brokering_match:
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            try:
                body = self._read_json_body() or {}
                if brokering_match:
                    result = self.service.brokering_transition(
                        outbox_id=brokering_match.group(1),
                        action=brokering_match.group(2),
                        payload=body,
                    )
                else:
                    result = self.service.queue_brokering_ask(
                        account_id=str(body.get("account_id") or ""),
                        recipient=str(body.get("recipient") or ""),
                        message=str(body.get("message") or ""),
                        hours=_optional_hours(body.get("hours")) or 0,
                        week_start=body.get("week_start"),
                        phase=body.get("phase"),
                    )
                self._json(200, result)
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            except QueueConflict as exc:
                self._json(409, {"error": str(exc)})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        outreach_match = re.fullmatch(
            r"/api/outreach/outbox/(hro1_[a-f0-9]{64})/(claim|sent|uncertain|retry|cancel)", path,
        )
        if path == "/api/outreach/queue" or outreach_match:
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            try:
                body = self._read_json_body() or {}
                if outreach_match:
                    result = self.service.outreach_transition(
                        outbox_id=outreach_match.group(1),
                        action=outreach_match.group(2),
                        payload=body,
                    )
                else:
                    result = self.service.queue_outreach(draft_id=str(body.get("draft_id") or ""))
                self._json(200, result)
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            except QueueConflict as exc:
                self._json(409, {"error": str(exc)})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        if path == "/api/planning/suggestions":
            # Model-authored input crossing into the local process. It is
            # token-guarded, size-capped, and validated against a freshly rebuilt
            # brief before a single row is stored.
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            try:
                body = self._read_json_body(131072)
                sessions = body.get("sessions")
                if not isinstance(sessions, list):
                    raise QueueValidationError("sessions must be a list.")
                if len(sessions) > 200:
                    raise QueueValidationError("sessions must contain at most 200 entries.")
                self._json(200, self.service.record_planning_suggestions(
                    brief_digest=str(body.get("brief_digest") or ""),
                    sessions=sessions,
                    source=str(body.get("source") or "glean_pi"),
                    window=str(body.get("window") or "8w"),
                    weekly_hours=_optional_hours(body.get("weekly_hours")),
                ))
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        plan_decision_match = re.fullmatch(r"/api/planning/suggestions/([A-Za-z0-9\-]{1,64})/(accept|dismiss)", path)
        if plan_decision_match:
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            try:
                self._json(200, self.service.decide_plan_suggestion(
                    suggestion_id=plan_decision_match.group(1),
                    status="accepted" if plan_decision_match.group(2) == "accept" else "dismissed",
                ))
            except (QueueValidationError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        source_outbox_match = re.fullmatch(r"/api/remediation/source/outbox/(hsa1_[a-f0-9]{64})/(claim|completed|uncertain|retry)", path)
        slack_queue_match = re.fullmatch(r"/api/remediation/workstreams/(hrw2_[a-f0-9]{64})/slack/queue", path)
        outbox_match = re.fullmatch(r"/api/remediation/slack/outbox/(hro1_[a-f0-9]{64})/(claim|sent|uncertain|retry)", path)
        if source_queue_match or source_outbox_match or slack_queue_match or outbox_match:
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            try:
                body = self._read_json_body(65536 if source_queue_match else 16384)
                if source_queue_match:
                    proposed_fields = body.get("proposed_fields")
                    if not isinstance(proposed_fields, dict):
                        raise QueueValidationError("Reviewed proposed_fields must be a JSON object.")
                    result = self.service.queue_remediation_source_action(
                        source_queue_match.group(1), expected_version=int(body.get("expected_version")),
                        operation_index=int(body.get("operation_index")), proposed_fields=proposed_fields,
                        confirmed=body.get("confirmed") is True,
                    )
                elif source_outbox_match:
                    outbox_id, operation = source_outbox_match.groups()
                    expected_version = int(body.get("expected_version"))
                    if operation == "claim":
                        result = self.service.claim_source_action(outbox_id, expected_version=expected_version)
                    elif operation == "completed":
                        links = body.get("source_links")
                        if not isinstance(links, list):
                            raise QueueValidationError("source_links must be a JSON array.")
                        result = self.service.complete_source_action(
                            outbox_id, expected_version=expected_version,
                            source_links=[str(value) for value in links],
                            result_summary=str(body.get("result_summary") or ""),
                        )
                    elif operation == "uncertain":
                        result = self.service.mark_source_action_uncertain(
                            outbox_id, expected_version=expected_version, error=str(body.get("error") or ""),
                        )
                    else:
                        result = self.service.retry_source_action(
                            outbox_id, expected_version=expected_version,
                            confirmed_not_applied=body.get("confirmed_not_applied") is True,
                        )
                elif slack_queue_match:
                    result = self.service.queue_remediation_slack(
                        slack_queue_match.group(1),
                        expected_version=int(body.get("expected_version")),
                        recipient_query=str(body.get("recipient") or ""),
                        reviewed_message=str(body.get("message") or ""),
                        confirmed=body.get("confirmed") is True,
                    )
                else:
                    outbox_id, operation = outbox_match.groups()
                    expected_version = int(body.get("expected_version"))
                    if operation == "claim":
                        result = self.service.claim_slack_outbox(outbox_id, expected_version=expected_version)
                    elif operation == "sent":
                        result = self.service.complete_slack_outbox(
                            outbox_id, expected_version=expected_version,
                            recipient_id=str(body.get("recipient_id") or ""),
                            permalink=str(body.get("permalink") or ""),
                        )
                    elif operation == "uncertain":
                        result = self.service.mark_slack_outbox_uncertain(
                            outbox_id, expected_version=expected_version,
                            error=str(body.get("error") or ""),
                        )
                    else:
                        result = self.service.retry_slack_outbox(
                            outbox_id, expected_version=expected_version,
                            confirmed_not_delivered=body.get("confirmed_not_delivered") is True,
                        )
                self._json(200, result)
            except QueueConflict as exc:
                self._json(409, {"error": str(exc)})
            except (QueueValidationError, ValueError, TypeError, KeyError) as exc:
                self._json(400, {"error": str(exc) or "Invalid remediation outbox request."})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        notify_match = re.fullmatch(
            r"/api/notifications/outbox/(hne1_[a-f0-9]{64})/(claim|sent|uncertain|retry|cancel)", path
        )
        notify_admin_match = re.fullmatch(r"/api/notifications/(assemble|seed-baseline)", path)
        if notify_match or notify_admin_match:
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            try:
                if notify_admin_match:
                    if notify_admin_match.group(1) == "assemble":
                        result = self.service.assemble_notification_digest()
                    else:
                        body = self._read_json_body(4096)
                        if body.get("confirmed") is not True:
                            raise QueueValidationError(
                                "Seeding the baseline suppresses every currently breached rung; confirm explicitly."
                            )
                        result = self.service.seed_notification_baseline()
                else:
                    outbox_id, operation = notify_match.groups()
                    body = self._read_json_body(4096)
                    expected_version = int(body.get("expected_version"))
                    if operation == "claim":
                        result = self.service.claim_notification_digest(outbox_id, expected_version=expected_version)
                    elif operation == "sent":
                        result = self.service.complete_notification_digest(
                            outbox_id, expected_version=expected_version,
                            provider_message_id=str(body.get("provider_message_id") or ""),
                        )
                    elif operation == "uncertain":
                        result = self.service.mark_notification_digest_uncertain(
                            outbox_id, expected_version=expected_version,
                            error=str(body.get("error") or ""),
                        )
                    elif operation == "retry":
                        result = self.service.retry_notification_digest(
                            outbox_id, expected_version=expected_version,
                            confirmed_not_delivered=body.get("confirmed_not_delivered") is True,
                        )
                    else:
                        result = self.service.cancel_notification_digest(
                            outbox_id, expected_version=expected_version,
                        )
                self._json(200, result)
            except QueueConflict as exc:
                self._json(409, {"error": str(exc)})
            except (QueueValidationError, ValueError, TypeError, KeyError) as exc:
                self._json(400, {"error": str(exc) or "Invalid notification request."})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        layout_match = re.fullmatch(r"/api/layout/(save|reset)", path)
        if layout_match:
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            try:
                if layout_match.group(1) == "reset":
                    result = self.service.reset_layout()
                else:
                    body = self._read_json_body(8192)
                    layout = body.get("layout")
                    if not isinstance(layout, dict):
                        raise QueueValidationError("Layout must be a JSON object.")
                    result = self.service.save_layout(layout)
                self._json(200, result)
            except (QueueValidationError, ValueError, TypeError, KeyError) as exc:
                self._json(400, {"error": str(exc) or "Invalid layout request."})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        exclusion_match = re.fullmatch(r"/api/remediation/time-exclusions/(preview|apply|restore)", path)
        if exclusion_match:
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            try:
                body = self._read_json_body(65536)
                operation = exclusion_match.group(1)
                raw_ids = body.get("entry_ids")
                entry_ids = [str(value) for value in raw_ids] if isinstance(raw_ids, list) else None
                if operation == "preview":
                    result = self.service.preview_time_entry_exclusions(
                        str(body.get("account_id") or ""),
                        before_date=str(body.get("before_date") or ""),
                        entry_ids=entry_ids,
                    )
                elif operation == "apply":
                    result = self.service.exclude_time_entries(
                        str(body.get("account_id") or ""),
                        entry_ids=entry_ids,
                        before_date=str(body.get("before_date") or ""),
                        reason=str(body.get("reason") or ""),
                        confirmed=body.get("confirmed") is True,
                        workstream_id=str(body.get("workstream_id") or ""),
                    )
                else:
                    result = self.service.restore_time_entries(
                        entry_ids=entry_ids or [],
                        confirmed=body.get("confirmed") is True,
                        workstream_id=str(body.get("workstream_id") or ""),
                    )
                self._json(200, result)
            except QueueConflict as exc:
                self._json(409, {"error": str(exc)})
            except (QueueValidationError, ValueError, TypeError, KeyError) as exc:
                self._json(400, {"error": str(exc) or "Invalid exclusion request."})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        match = re.fullmatch(r"/api/remediation/workstreams/(hrw2_[a-f0-9]{64})/actions", path)
        if match:
            if not secrets.compare_digest(self.headers.get("X-Hours-Recon-Action-Token", ""), self.service.action_token):
                self._json(403, {"error": "Invalid remediation action token."})
                return
            try:
                body = self._read_json_body()
                action = str(body.pop("action", ""))
                expected_version = int(body.pop("expected_version"))
                result = self.service.remediation_action(
                    match.group(1), action=action, expected_version=expected_version, payload=body,
                )
                self._json(200, result)
            except QueueConflict as exc:
                self._json(409, {"error": str(exc)})
            except (QueueValidationError, ValueError, TypeError, KeyError) as exc:
                self._json(400, {"error": str(exc) or "Invalid remediation action."})
            except QueueError as exc:
                self._json(503, {"error": str(exc)})
            return
        self._json(404, {"error": "Not found"})

    def _read_json_body(self, maximum_bytes: int = 16384) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise QueueValidationError("Invalid Content-Length header.") from exc
        if length <= 0 or length > maximum_bytes:
            raise QueueValidationError("JSON request body is missing or too large.")
        previous_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(5)
            raw = self.rfile.read(length)
        except socket.timeout as exc:
            raise QueueValidationError("Timed out reading JSON request body.") from exc
        finally:
            self.connection.settimeout(previous_timeout)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise QueueValidationError("Malformed JSON request body.") from exc
        if not isinstance(body, dict):
            raise QueueValidationError("JSON request body must be an object.")
        return body

    def _static(self, request_path: str) -> None:
        relative = "index.html" if request_path in {"", "/"} else unquote(request_path.lstrip("/"))
        candidate = (STATIC_ROOT / relative).resolve()
        if STATIC_ROOT.resolve() not in candidate.parents and candidate != STATIC_ROOT.resolve():
            self._json(403, {"error": "Forbidden"})
            return
        if not candidate.is_file():
            self._json(404, {"error": "Not found"})
            return
        payload = candidate.read_bytes()
        content_type = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type + ("; charset=utf-8" if content_type.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        self.wfile.write(payload)

    def _json(self, status: int, data: Dict[str, Any]) -> None:
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        self.wfile.write(payload)

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
        self.send_header("Referrer-Policy", "no-referrer")

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[{self.log_date_time_string()}] {fmt % args}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the AIOM Hours Recon dashboard.")
    parser.add_argument("--host", help="Bind host (default from HOURS_RECON_HOST)")
    parser.add_argument("--port", type=int, help="Bind port (default from HOURS_RECON_PORT)")
    parser.add_argument("--demo", action="store_true", help="Force demo data; no credentials required")
    args = parser.parse_args()

    app_settings = settings()
    if args.demo:
        app_settings["mode"] = "demo"
    host = args.host or app_settings["host"]
    if host.lower() not in {"127.0.0.1", "localhost"}:
        parser.error("Hours Recon only binds to loopback (127.0.0.1 or localhost) because the local API has no remote authentication.")
    port = args.port or app_settings["port"]
    service = ReconciliationService(app_settings)
    server = ThreadingHTTPServer((host, port), HoursReconHandler)
    server.service = service  # type: ignore[attr-defined]
    print(f"Hours Recon is running at http://{host}:{port}")
    print(f"Configured mode: {app_settings['mode']} · displayed mode: {service.data['meta']['mode']}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Hours Recon.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
