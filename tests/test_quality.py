"""Summary-level data-quality metrics stay aligned with remediation policy."""

from __future__ import annotations

import unittest

from hours_recon.quality import summarize_data_quality


class DataQualitySummaryTests(unittest.TestCase):
    def _report(self):
        return {
            "meta": {
                "as_of": "2026-08-13",
                "freshness": {"state": "current", "is_current": True},
            },
            "governance": {
                "overall_tier": "T3",
                "minimum_governed_tier": "T2",
                "account_tier_counts": {"T1": 1, "T2": 1, "T3": 1, "T4": 0},
                "coverage_capped_account_count": 1,
                "metrics": {"remaining_hours": {"governed": 75, "provisional": 25}},
            },
            "exceptions": [{"type": "unmatched_project"}],
            "remediation_queue": {
                "available": True,
                "workstreams": [
                    {
                        "fingerprint": "urgent",
                        "status": "open",
                        "priority": "P1",
                        "due_on": "2026-08-20",
                        "active_instance_count": 2,
                        "instances": [{"account_id": "A"}, {"account_id": "B"}],
                        "source_action_outbox": [{"status": "pending"}],
                    },
                    {
                        "fingerprint": "p0-later",
                        "status": "acknowledged",
                        "priority": "P0",
                        "due_on": "2026-09-30",
                        "active_instance_count": 1,
                        "instances": [{"account_id": "A"}],
                        "source_action_outbox": [{"status": "completed"}],
                    },
                    {
                        "fingerprint": "done",
                        "status": "governed",
                        "priority": "P1",
                        "due_on": "2026-08-13",
                        "active_instance_count": 0,
                        "instances": [{"account_id": "C"}],
                        "source_action_outbox": [],
                    },
                ],
            },
        }

    def test_summarizes_trust_backlog_and_due_this_week(self):
        result = summarize_data_quality(self._report())
        self.assertEqual(75.0, result["trusted_remaining_pct"])
        self.assertEqual(2, result["open_workstream_count"])
        self.assertEqual(3, result["open_instance_count"])
        self.assertEqual(2, result["affected_account_count"])
        self.assertEqual(2, result["due_this_week_count"])
        self.assertEqual(["urgent", "p0-later"], result["due_this_week_workstream_ids"])
        self.assertEqual(1, result["pending_source_action_count"])
        self.assertEqual(1, result["matching_exception_count"])
        self.assertTrue(result["freshness_current"])

    def test_resolved_workstreams_never_count_as_due(self):
        report = self._report()
        report["remediation_queue"]["workstreams"] = [
            {
                "fingerprint": "waived",
                "status": "waived",
                "priority": "P0",
                "due_on": "2026-08-13",
                "instances": [{"account_id": "A"}],
            }
        ]
        result = summarize_data_quality(report)
        self.assertEqual(0, result["open_workstream_count"])
        self.assertEqual(0, result["due_this_week_count"])

    def test_zero_classified_hours_has_no_trust_percentage(self):
        report = self._report()
        report["governance"]["metrics"]["remaining_hours"] = {"governed": 0, "provisional": 0}
        self.assertIsNone(summarize_data_quality(report)["trusted_remaining_pct"])


if __name__ == "__main__":
    unittest.main()
