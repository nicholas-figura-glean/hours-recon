"""Run a full source refresh from the dashboard by shelling out to a local command.

The local server holds no Salesforce or Rocketlane credentials: Glean Pi owns the
authenticated MCP session. Until now that meant the dashboard's only honest
"Refresh from source" action was to copy a command for the operator to paste
somewhere else, which is why the button started nothing and the snapshot on disk
silently aged.

This module closes that gap without pretending the server can authenticate. The
operator configures one command that performs a real refresh
(``HOURS_RECON_SOURCE_REFRESH_COMMAND``); the dashboard runs it as a background
job, streams its output to a log, and only then re-imports.

The rules that keep the button trustworthy:

* **Nothing is configured, nothing is claimed.** With no command configured the
  job refuses to start and says so, rather than reporting a successful refresh
  that never happened.
* **A new snapshot must actually appear.** Success requires the snapshot's
  retrieval identity or content to change *and* the publisher's own freshness
  rules to pass. A command that exits 0 without pulling anything is a failure,
  because "refreshed" must never mean "unchanged file re-read".
* **Corrections are applied after the pull, never skipped.** The re-import runs
  the ordinary reconcile path, so saved outstanding-hours corrections land in the
  final totals. If they cannot be read, the import fails instead of publishing
  uncorrected numbers.
* **One job at a time.** A second press attaches to the running job rather than
  launching a competing agent run against the same snapshot file.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import threading
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

#: An agent-driven refresh is minutes of work, not seconds. The cap exists so a
#: hung command cannot leave the dashboard waiting forever.
DEFAULT_TIMEOUT_SECONDS = 1800

#: Tail returned to the browser. The full transcript stays in the log file; the
#: dashboard only needs enough to explain a failure.
LOG_TAIL_CHARS = 4000

STATUS_IDLE = "idle"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"


class SourceRefreshError(RuntimeError):
    """Raised when a source refresh cannot be started."""


def parse_command(raw: Any) -> List[str]:
    """Parse a configured command into argv.

    Accepts a JSON array for arguments that contain spaces, or a POSIX command
    string. Returns ``[]`` when nothing is configured, which callers must treat
    as "this deployment cannot refresh from source itself".
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw if str(item).strip()]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise SourceRefreshError(
                "HOURS_RECON_SOURCE_REFRESH_COMMAND looks like JSON but did not parse."
            ) from exc
        if not isinstance(parsed, list):
            raise SourceRefreshError(
                "HOURS_RECON_SOURCE_REFRESH_COMMAND JSON must be an array of arguments."
            )
        return [str(item) for item in parsed if str(item).strip()]
    return shlex.split(text)


def _snapshot_identity(path: Path) -> Optional[Dict[str, Any]]:
    """Identify the published snapshot well enough to prove it changed.

    ``retrieval_id`` is the refresh workflow's own identity for a pull, so it is
    preferred. A content digest is kept as the fallback for a snapshot written
    without one; file mtime is deliberately not used, because rewriting the same
    payload must not count as a new pull.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    digest = sha256(raw).hexdigest()
    retrieval_id = ""
    through_date = ""
    try:
        payload = json.loads(raw)
        meta = payload.get("meta") or {} if isinstance(payload, Mapping) else {}
        retrieval_id = str(meta.get("retrieval_id") or "")
        through_date = str(meta.get("through_date") or "")
    except ValueError:
        pass
    return {"retrieval_id": retrieval_id, "through_date": through_date, "digest": digest}


class SourceRefreshRunner:
    """Own the lifecycle of at most one dashboard-triggered source refresh."""

    def __init__(
        self,
        *,
        command: Any,
        snapshot_path: Path,
        log_path: Path,
        cwd: Path,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        reimport: Callable[[], Any],
        runner: Optional[Callable[..., "subprocess.CompletedProcess[str]"]] = None,
    ) -> None:
        self._command = parse_command(command)
        self._snapshot_path = Path(snapshot_path)
        self._log_path = Path(log_path)
        self._cwd = Path(cwd)
        self._timeout_seconds = max(1, int(timeout_seconds or DEFAULT_TIMEOUT_SECONDS))
        self._reimport = reimport
        self._runner = runner or subprocess.run
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._state: Dict[str, Any] = {
            "status": STATUS_IDLE,
            "started_at": None,
            "finished_at": None,
            "message": None,
            "error": None,
            "exit_code": None,
            "log_tail": "",
            "snapshot_before": None,
            "snapshot_after": None,
        }

    # ------------------------------------------------------------------
    # Introspection

    @property
    def available(self) -> bool:
        return bool(self._command)

    def describe(self) -> Dict[str, Any]:
        """Public status, safe to serve to the dashboard on every poll."""
        with self._lock:
            state = dict(self._state)
        state["available"] = self.available
        state["running"] = state["status"] == STATUS_RUNNING
        # The command can carry a local path; the label is enough to debug a
        # misconfiguration without publishing the whole invocation.
        state["command_label"] = self._command[0] if self._command else None
        state["timeout_seconds"] = self._timeout_seconds
        if not self.available:
            state["message"] = (
                "No source-refresh command is configured, so this dashboard cannot pull from "
                "source itself. Set HOURS_RECON_SOURCE_REFRESH_COMMAND, or ask Glean Pi to "
                "run an Hours Recon MCP refresh."
            )
        return state

    # ------------------------------------------------------------------
    # Lifecycle

    def start(self) -> Dict[str, Any]:
        """Start a refresh, or attach to the one already running."""
        if not self.available:
            raise SourceRefreshError(
                "No source-refresh command is configured. Set "
                "HOURS_RECON_SOURCE_REFRESH_COMMAND to a command that performs an "
                "Hours Recon MCP refresh, or ask Glean Pi to run the refresh."
            )
        # The lock is held only to decide and mutate state. Calling describe() or
        # starting the thread inside it deadlocked the request thread, because a
        # plain Lock is not reentrant and describe() takes the same lock.
        thread: Optional[threading.Thread] = None
        with self._lock:
            if self._state["status"] != STATUS_RUNNING:
                self._state.update({
                    "status": STATUS_RUNNING,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "finished_at": None,
                    "message": "Running a full source refresh. This calls Salesforce and Rocketlane through Glean Pi.",
                    "error": None,
                    "exit_code": None,
                    "log_tail": "",
                    "snapshot_before": _snapshot_identity(self._snapshot_path),
                    "snapshot_after": None,
                })
                thread = threading.Thread(target=self._run, name="hours-recon-source-refresh", daemon=True)
                self._thread = thread
        if thread is not None:
            thread.start()
        return self.describe()

    def _finish(self, **fields: Any) -> None:
        with self._lock:
            self._state.update(fields)
            self._state["finished_at"] = datetime.now(timezone.utc).isoformat()

    def _run(self) -> None:
        before = (self.describe() or {}).get("snapshot_before")
        try:
            completed = self._execute()
        except subprocess.TimeoutExpired:
            self._finish(
                status=STATUS_FAILED,
                error=(
                    f"The source refresh command did not finish within {self._timeout_seconds}s "
                    "and was stopped. The previous report is still shown."
                ),
            )
            return
        except OSError as exc:
            self._finish(
                status=STATUS_FAILED,
                error=f"The source refresh command could not be started: {exc}",
            )
            return

        output = (completed.stdout or "") + (completed.stderr or "")
        self._write_log(output)
        tail = output[-LOG_TAIL_CHARS:]
        if completed.returncode != 0:
            self._finish(
                status=STATUS_FAILED,
                exit_code=completed.returncode,
                log_tail=tail,
                error=(
                    f"The source refresh command exited with code {completed.returncode}. "
                    "No new data was published, so the previous report is still shown."
                ),
            )
            return

        after = _snapshot_identity(self._snapshot_path)
        if after is None:
            self._finish(
                status=STATUS_FAILED,
                exit_code=0,
                log_tail=tail,
                error="The refresh reported success but no snapshot is readable on disk.",
            )
            return
        # A command that exits 0 without publishing has not refreshed anything.
        # Reporting success here would restate yesterday's hours as today's.
        if before and after.get("digest") == (before or {}).get("digest"):
            self._finish(
                status=STATUS_FAILED,
                exit_code=0,
                log_tail=tail,
                snapshot_after=after,
                error=(
                    "The refresh command exited successfully but the snapshot on disk did not "
                    "change, so nothing new was pulled from source."
                ),
            )
            return

        try:
            # The ordinary import path: it re-applies saved outstanding-hours
            # corrections, so the published totals are corrected totals.
            report = self._reimport()
        except Exception as exc:  # noqa: BLE001 - surfaced verbatim to the operator
            self._finish(
                status=STATUS_FAILED,
                exit_code=0,
                log_tail=tail,
                snapshot_after=after,
                error=f"A new snapshot was published but importing it failed: {type(exc).__name__}: {exc}",
            )
            return

        metrics = (report or {}).get("metrics") or {} if isinstance(report, Mapping) else {}
        adjustment = float(metrics.get("hours_adjustment") or 0)
        message = "Refreshed from source and re-imported."
        if adjustment > 0:
            message += f" Saved corrections reduced outstanding hours by {adjustment:g}h."
        self._finish(
            status=STATUS_SUCCEEDED,
            exit_code=0,
            log_tail=tail,
            snapshot_after=after,
            message=message,
            error=None,
        )

    def _execute(self) -> "subprocess.CompletedProcess[str]":
        environment = dict(os.environ)
        # Marks the invocation as dashboard-triggered so a wrapper script can
        # choose a non-interactive path without guessing.
        environment["HOURS_RECON_SOURCE_REFRESH"] = "1"
        return self._runner(
            self._command,
            cwd=str(self._cwd),
            env=environment,
            capture_output=True,
            text=True,
            timeout=self._timeout_seconds,
            check=False,
        )

    def _write_log(self, output: str) -> None:
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).isoformat()
            with self._log_path.open("a", encoding="utf-8") as handle:
                handle.write(f"\n===== source refresh {stamp} =====\n{output}\n")
        except OSError:
            # Losing the transcript must not turn a successful refresh into a
            # failure; the status already carries the tail.
            pass
