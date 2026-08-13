"""The dashboard-triggered source refresh.

The button used to copy a command and start nothing, so the snapshot on disk aged
while the dashboard looked healthy. These tests pin the two properties that make
the new button safe to trust: it never reports a refresh that did not happen, and
a successful refresh republishes through the ordinary import path so saved hours
corrections are in the final totals.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hours_recon.source_refresh import (
    SourceRefreshError,
    SourceRefreshRunner,
    parse_command,
)


class CommandParsingTests(unittest.TestCase):
    def test_nothing_configured_is_not_a_command(self):
        for value in (None, "", "   "):
            self.assertEqual([], parse_command(value))

    def test_a_posix_string_is_split(self):
        self.assertEqual(["refresh.sh", "--full"], parse_command("refresh.sh --full"))

    def test_quoted_arguments_survive(self):
        self.assertEqual(
            ["/bin/run", "Run Hours Recon MCP refresh"],
            parse_command('/bin/run "Run Hours Recon MCP refresh"'),
        )

    def test_a_json_array_is_accepted_for_awkward_arguments(self):
        self.assertEqual(
            ["pi", "-p", "Run Hours Recon MCP refresh"],
            parse_command('["pi", "-p", "Run Hours Recon MCP refresh"]'),
        )

    def test_broken_json_is_rejected_rather_than_shell_split(self):
        with self.assertRaises(SourceRefreshError):
            parse_command('["pi", "-p"')


class SourceRefreshRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.snapshot = self.root / "mcp_snapshot.json"
        self._write_snapshot("retrieval-1")
        self.imports = 0

    def _write_snapshot(self, retrieval_id):
        self.snapshot.write_text(json.dumps({
            "schema_version": 1,
            "meta": {"retrieval_id": retrieval_id, "through_date": "2026-08-13"},
        }))

    def _runner(self, *, command="refresh.sh", result=None, publishes=None, reimport=None, timeout=30):
        def fake_run(argv, **kwargs):
            if publishes:
                self._write_snapshot(publishes)
            if isinstance(result, BaseException):
                raise result
            return result or subprocess.CompletedProcess(argv, 0, "pulled\n", "")

        def default_reimport():
            self.imports += 1
            return {"metrics": {"hours_adjustment": 4.0}}

        return SourceRefreshRunner(
            command=command,
            snapshot_path=self.snapshot,
            log_path=self.root / "source_refresh.log",
            cwd=self.root,
            timeout_seconds=timeout,
            reimport=reimport or default_reimport,
            runner=fake_run,
        )

    @staticmethod
    def _finished(runner):
        thread = runner._thread
        if thread:
            thread.join(timeout=10)
        return runner.describe()

    def test_without_a_configured_command_the_button_refuses_instead_of_pretending(self):
        runner = self._runner(command="")
        self.assertFalse(runner.available)
        status = runner.describe()
        self.assertIn("HOURS_RECON_SOURCE_REFRESH_COMMAND", status["message"])
        with self.assertRaises(SourceRefreshError):
            runner.start()
        self.assertEqual(0, self.imports)

    def test_a_successful_pull_reimports_and_reports_the_applied_correction(self):
        runner = self._runner(publishes="retrieval-2")
        runner.start()
        status = self._finished(runner)
        self.assertEqual("succeeded", status["status"])
        self.assertEqual(1, self.imports, "a successful refresh must re-import the new snapshot")
        self.assertIn("4h", status["message"])
        self.assertEqual("retrieval-2", status["snapshot_after"]["retrieval_id"])

    def test_an_unchanged_snapshot_is_a_failure_not_a_refresh(self):
        # Exit code 0 with nothing published would otherwise restate stale hours
        # as if they had just been verified against source.
        runner = self._runner(publishes=None)
        runner.start()
        status = self._finished(runner)
        self.assertEqual("failed", status["status"])
        self.assertIn("did not change", status["error"])
        self.assertEqual(0, self.imports)

    def test_a_failing_command_never_reimports(self):
        runner = self._runner(
            publishes="retrieval-2",
            result=subprocess.CompletedProcess(["refresh.sh"], 3, "", "boom"),
        )
        runner.start()
        status = self._finished(runner)
        self.assertEqual("failed", status["status"])
        self.assertEqual(3, status["exit_code"])
        self.assertEqual(0, self.imports)

    def test_a_hung_command_times_out_and_says_so(self):
        runner = self._runner(result=subprocess.TimeoutExpired("refresh.sh", 1), timeout=1)
        runner.start()
        status = self._finished(runner)
        self.assertEqual("failed", status["status"])
        self.assertIn("did not finish", status["error"])
        self.assertEqual(0, self.imports)

    def test_a_missing_command_is_reported_rather_than_crashing_the_server(self):
        runner = self._runner(result=OSError("No such file or directory"))
        runner.start()
        status = self._finished(runner)
        self.assertEqual("failed", status["status"])
        self.assertIn("could not be started", status["error"])

    def test_an_import_failure_is_surfaced_and_not_reported_as_success(self):
        def broken_import():
            self.imports += 1
            raise RuntimeError("corrections could not be read")

        runner = self._runner(publishes="retrieval-2", reimport=broken_import)
        runner.start()
        status = self._finished(runner)
        self.assertEqual("failed", status["status"])
        self.assertIn("importing it failed", status["error"])
        self.assertIn("corrections could not be read", status["error"])

    def test_the_transcript_is_kept_for_debugging(self):
        runner = self._runner(publishes="retrieval-2")
        runner.start()
        self._finished(runner)
        log = (self.root / "source_refresh.log").read_text()
        self.assertIn("pulled", log)

    def test_a_second_press_attaches_to_the_running_job(self):
        started = {"count": 0}

        def slow_run(argv, **kwargs):
            started["count"] += 1
            self._write_snapshot("retrieval-2")
            return subprocess.CompletedProcess(argv, 0, "", "")

        runner = SourceRefreshRunner(
            command="refresh.sh",
            snapshot_path=self.snapshot,
            log_path=self.root / "source_refresh.log",
            cwd=self.root,
            reimport=lambda: {"metrics": {}},
            runner=slow_run,
        )
        runner._state["status"] = "running"
        attached = runner.start()
        self.assertTrue(attached["running"])
        self.assertEqual(0, started["count"], "a second press must not launch a competing pull")


class RefreshRequestScriptTests(unittest.TestCase):
    """The command wired to the button: request, wait, and never fake success.

    The dashboard treats exit 0 as \"a new snapshot was published\", so this script
    is only allowed to exit 0 when the snapshot's identity has actually changed.
    """

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.snapshot = self.root / "mcp_snapshot.json"
        self.request = self.root / "source_refresh_request.json"

    def _write(self, retrieval_id):
        self.snapshot.write_text(json.dumps({
            "meta": {"retrieval_id": retrieval_id, "through_date": "2026-08-13"},
        }))

    @property
    def _script(self):
        import importlib.util

        path = Path(__file__).resolve().parent.parent / "scripts" / "hours_recon_request_refresh.py"
        spec = importlib.util.spec_from_file_location("hours_recon_request_refresh", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_a_request_is_recorded_for_the_authenticated_side_to_pick_up(self):
        script = self._script
        self._write("retrieval-1")
        baseline = script.snapshot_identity(self.snapshot)
        request = script.write_request(self.request, requested_by="nick@example.com", baseline=baseline)
        stored = json.loads(self.request.read_text())
        self.assertEqual("pending", stored["status"])
        self.assertEqual("nick@example.com", stored["requested_by"])
        self.assertEqual("retrieval-1", stored["baseline"]["retrieval_id"])
        self.assertTrue(request["id"].startswith("srr_"))

    def test_a_republished_identical_snapshot_is_not_a_refresh(self):
        script = self._script
        self._write("retrieval-1")
        baseline = script.snapshot_identity(self.snapshot)
        self._write("retrieval-1")
        self.assertFalse(script.changed(baseline, script.snapshot_identity(self.snapshot)))

    def test_a_new_retrieval_id_counts_as_a_refresh(self):
        script = self._script
        self._write("retrieval-1")
        baseline = script.snapshot_identity(self.snapshot)
        self._write("retrieval-2")
        self.assertTrue(script.changed(baseline, script.snapshot_identity(self.snapshot)))

    def test_waiting_without_a_publication_fails_rather_than_reporting_success(self):
        script = self._script
        self._write("retrieval-1")
        environment = {
            "HOURS_RECON_MCP_SNAPSHOT_PATH": str(self.snapshot),
            "HOURS_RECON_SOURCE_REFRESH_WAIT_SECONDS": "1",
        }
        with patch.dict(os.environ, environment, clear=False), \
                patch.object(script, "POLL_SECONDS", 0.1), \
                patch.object(script, "settings", return_value={
                    "mcp_snapshot_path": self.snapshot, "mcp_requester_email": "nick@example.com",
                }):
            self.assertEqual(1, script.main())
        self.assertEqual("pending", json.loads(self.request.read_text())["status"])

    def test_a_publication_during_the_wait_completes_the_request(self):
        script = self._script
        self._write("retrieval-1")
        publications = {"count": 0}
        original = script.snapshot_identity

        def publish_on_second_look(path):
            publications["count"] += 1
            if publications["count"] == 3:
                self._write("retrieval-2")
            return original(path)

        with patch.object(script, "POLL_SECONDS", 0.05), \
                patch.object(script, "snapshot_identity", side_effect=publish_on_second_look), \
                patch.object(script, "settings", return_value={
                    "mcp_snapshot_path": self.snapshot, "mcp_requester_email": "nick@example.com",
                }), \
                patch.dict(os.environ, {"HOURS_RECON_SOURCE_REFRESH_WAIT_SECONDS": "10"}, clear=False):
            self.assertEqual(0, script.main())
        stored = json.loads(self.request.read_text())
        self.assertEqual("completed", stored["status"])
        self.assertEqual("retrieval-2", stored["published"]["retrieval_id"])
