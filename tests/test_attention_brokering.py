"""Attention differentiation and the brokering outbox."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from hours_recon.attention import enrich_attention
from hours_recon.brokering import compose_ask, default_recipient
from hours_recon.remediation_store import (
    QueueConflict,
    QueueValidationError,
    RemediationStore,
)

SCOPE = "salesforce:test|rocketlane:test"
PORTFOLIO = "nick.figura@glean.com"


def _account(**overrides):
    account = {
        "id": "001AAA",
        "name": "Golden Gate",
        "remaining_hours": 43.0,
        "at_risk_hours": 43.0,
        "sold_hours": 50.0,
        "billed_hours": 7.0,
        "overage_hours": 0.0,
        "expired_unused_hours": 0.0,
        "weekly": {"account_active_current": False, "aiom_active_current": False},
        "projection": {
            "required_weekly_hours": 3.77,
            "observed_weekly_hours": 0.31,
            "observed_window": "8w",
            "lift_ratio": 12.16,
            "verdict": "behind",
            "first_deadline": "2026-10-31",
        },
        "delivery": {
            "available": True,
            "no_self_delivery": True,
            "primary_deliverer": "Priya Singh",
            "people": [
                {
                    "email": "priya.singh@glean.com", "name": "Priya Singh", "hours": 4.5,
                    "active": False, "last_delivered_on": "2026-05-22", "days_since_last": 83,
                },
                {
                    "email": "ken.cavanagh@glean.com", "name": "Ken Cavanagh", "hours": 2.5,
                    "active": True, "last_delivered_on": "2026-08-06", "days_since_last": 7,
                },
            ],
        },
        "catalog": {
            "available": True,
            "plan": {"sessions": [
                {"phase": "Preparation, Strategy & Planning", "hours": 3.0, "covers_gap": True,
                 "activities": ["Client kick-off", "Adoption Strategy Session"]},
            ]},
        },
    }
    account.update(overrides)
    return account


def _report(*accounts, self_email="nick.figura@glean.com"):
    return {
        "accounts": list(accounts),
        "delivery": {"self_email": self_email},
        "metrics": {},
        "attention": [
            {
                "account_id": account["id"], "account_name": account["name"], "kind": "expiring_soon",
                "severity": 2, "hours": account["at_risk_hours"], "days": 79,
                "headline": f"{account['at_risk_hours']:g}h expires in 79 days",
                "action": "Schedule the remaining hours or start a renewal conversation.",
            }
            for account in accounts
        ],
    }


class AttentionEnrichmentTest(unittest.TestCase):
    def test_rows_for_different_problems_do_not_share_one_sentence(self):
        behind = _account()
        never_worked = _account(
            id="001BBB", name="GEM Investments", at_risk_hours=15.5, remaining_hours=15.5,
            projection={
                "required_weekly_hours": 1.2, "observed_weekly_hours": 0.0, "observed_window": "8w",
                "lift_ratio": None, "verdict": "no_signal", "first_deadline": "2026-11-11",
            },
        )
        report = _report(behind, never_worked)
        enrich_attention(report)
        actions = [item["action"] for item in report["attention"]]
        self.assertNotEqual(actions[0], actions[1])
        self.assertIn("3.77h/wk", actions[0])
        self.assertIn("nothing has been logged", actions[1].lower())
        self.assertIn("you own the remaining burn", actions[1].lower())

    def test_historical_contributors_are_never_treated_as_future_owners(self):
        report = _report(_account())
        enrich_attention(report)
        item = report["attention"][0]
        self.assertIsNone(item["broker"])
        self.assertIn("You own the remaining burn now", item["action"])
        self.assertNotIn("Ken Cavanagh", item["action"])
        self.assertNotIn("Priya Singh", item["action"])
        self.assertNotIn("broker", item["action"].lower())
        self.assertNotIn("ask", item["action"].lower())

    def test_recent_delivery_by_someone_else_does_not_change_current_ownership(self):
        account = _account()
        account["delivery"]["people"].append({
            "email": "nick.figura@glean.com", "name": "Nick Figura", "hours": 30.0,
            "active": True, "last_delivered_on": "2026-08-10", "days_since_last": 3,
        })
        report = _report(account)
        enrich_attention(report)
        item = report["attention"][0]
        self.assertIsNone(item["broker"])
        self.assertIn("You own the remaining burn now", item["action"])

    def test_scheduling_signals_stay_off_non_scheduling_rows(self):
        report = _report(_account())
        report["attention"].append({
            "account_id": "001AAA", "account_name": "Golden Gate", "kind": "overage",
            "severity": 0, "hours": 1.0, "days": None, "headline": "1h delivered beyond what was sold",
            "action": "Confirm the overage and decide whether to bill, absorb, or expand.",
        })
        enrich_attention(report)
        overage = report["attention"][-1]
        self.assertEqual(overage["signals"], [])
        self.assertIsNone(overage["broker"])
        self.assertFalse(overage["can_concede"])
        self.assertIn("overage", overage["action"])

    def test_conceded_account_is_labelled_and_not_offered_for_concession(self):
        report = _report(_account(conceded=True))
        enrich_attention(report)
        item = report["attention"][0]
        self.assertFalse(item["can_concede"])
        self.assertIn("Not being chased", item["action"])
        self.assertIn({"label": "not being chased", "tone": "info"}, item["signals"])

    def test_enrichment_never_touches_reported_hours(self):
        report = _report(_account())
        before = {key: dict(account) for key, account in enumerate(report["accounts"])}
        enrich_attention(report)
        for index, account in enumerate(report["accounts"]):
            for field in ("sold_hours", "billed_hours", "remaining_hours", "at_risk_hours", "overage_hours"):
                self.assertEqual(account[field], before[index][field])

    def test_enrichment_is_idempotent(self):
        report = _report(_account())
        enrich_attention(report)
        first = [dict(item) for item in report["attention"]]
        enrich_attention(report)
        self.assertEqual(first, report["attention"])

    def test_focus_metrics_exclude_spent_and_conceded_accounts(self):
        spent = _account(id="001CCC", name="Chicago", remaining_hours=0.0, at_risk_hours=0.0)
        conceded = _account(id="001DDD", name="Conceded", conceded=True)
        touched = _account(id="001EEE", name="Touched")
        touched["weekly"] = {"account_active_current": True, "aiom_active_current": False}
        report = _report(_account(), spent, conceded, touched)
        enrich_attention(report)
        metrics = report["metrics"]
        # Golden Gate and Touched are in the plan; spent has nothing to burn and
        # conceded is deliberately not being chased.
        self.assertEqual(metrics["weekly_focus_accounts"], 2)
        self.assertEqual(metrics["weekly_focus_touched"], 1)
        self.assertEqual(metrics["weekly_focus_self_touched"], 0)


class BrokeringDraftTest(unittest.TestCase):
    def test_draft_states_hours_deadline_rate_and_phase(self):
        account = _account()
        draft = compose_ask(
            account, hours=7.3, person=default_recipient(account, "nick.figura@glean.com"),
            week_start="2026-09-07", asker_name="Nick Figura",
        )
        self.assertEqual(draft["recipient"], "ken.cavanagh@glean.com")
        self.assertIn("7.3h", draft["message"])
        self.assertIn("Oct 31, 2026", draft["message"])
        self.assertIn("3.77h/week", draft["message"])
        self.assertIn("Preparation, Strategy & Planning", draft["message"])
        self.assertIn("Sep 7, 2026", draft["message"])
        # Queueing is a separate, explicit step.
        self.assertEqual(draft["delivery"], "draft_not_queued")

    def test_draft_is_deterministic(self):
        account = _account()
        person = default_recipient(account)
        first = compose_ask(account, hours=4.0, person=person, week_start="2026-09-07")
        second = compose_ask(account, hours=4.0, person=person, week_start="2026-09-07")
        self.assertEqual(first, second)

    def test_no_deliverer_still_produces_a_usable_ask(self):
        account = _account()
        account["delivery"] = {"available": True, "no_self_delivery": True, "people": []}
        draft = compose_ask(account, hours=2.0, person=default_recipient(account))
        self.assertEqual(draft["recipient"], "")
        self.assertIn("Hi there", draft["message"])


class BrokeringOutboxTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = RemediationStore(Path(self.directory.name) / "remediation.sqlite3")

    def tearDown(self):
        self.directory.cleanup()

    def _queue(self, **overrides):
        payload = {
            "scope_id": SCOPE, "portfolio_id": PORTFOLIO, "account_id": "001AAA",
            "account_name": "Golden Gate", "recipient_query": "ken.cavanagh@glean.com",
            "message": "Hi Ken - can you take 7.3h?", "hours": 7.3, "week_start": "2026-09-07",
            "phase": "Preparation, Strategy & Planning",
        }
        payload.update(overrides)
        return self.store.queue_brokering_ask(**payload)

    def test_queueing_never_reports_a_send(self):
        result = self._queue()
        self.assertEqual(result["delivery"], "queued_not_sent")
        self.assertEqual(result["outbox"]["status"], "pending")
        self.assertIsNone(result["outbox"]["sent_at"])
        self.assertIsNone(result["outbox"]["permalink"])

    def test_identical_ask_is_idempotent(self):
        first = self._queue()
        second = self._queue()
        self.assertEqual(first["outbox"]["id"], second["outbox"]["id"])
        self.assertEqual(second["delivery"], "already_pending")
        self.assertEqual(len(self.store.brokering_outbox(scope_id=SCOPE, portfolio_id=PORTFOLIO)), 1)

    def test_edited_ask_supersedes_the_pending_one(self):
        first = self._queue()
        second = self._queue(message="Hi Ken - can you take 7.3h, revised?")
        rows = {row["id"]: row for row in self.store.brokering_outbox(scope_id=SCOPE, portfolio_id=PORTFOLIO)}
        self.assertEqual(rows[first["outbox"]["id"]]["status"], "cancelled")
        self.assertEqual(rows[second["outbox"]["id"]]["status"], "pending")
        # A cancelled row keeps no message body.
        self.assertEqual(rows[first["outbox"]["id"]]["message_text"], "")

    def test_claim_precedes_send_so_a_crash_cannot_duplicate(self):
        queued = self._queue()["outbox"]
        claimed = self.store.claim_brokering_ask(
            queued["id"], scope_id=SCOPE, portfolio_id=PORTFOLIO, expected_version=queued["version"],
        )
        self.assertEqual(claimed["status"], "sending")
        self.assertIsNotNone(claimed["claimed_at"])
        with self.assertRaises(QueueValidationError):
            self.store.claim_brokering_ask(
                queued["id"], scope_id=SCOPE, portfolio_id=PORTFOLIO, expected_version=claimed["version"],
            )

    def test_sent_requires_a_real_slack_permalink(self):
        queued = self._queue()["outbox"]
        claimed = self.store.claim_brokering_ask(
            queued["id"], scope_id=SCOPE, portfolio_id=PORTFOLIO, expected_version=queued["version"],
        )
        for bad in ("", "https://example.com/x", "http://glean.slack.com/archives/C1/p1700000000000100"):
            with self.assertRaises(QueueValidationError):
                self.store.complete_brokering_ask(
                    queued["id"], scope_id=SCOPE, portfolio_id=PORTFOLIO,
                    expected_version=claimed["version"], recipient_id="U123ABC", permalink=bad,
                )
        sent = self.store.complete_brokering_ask(
            queued["id"], scope_id=SCOPE, portfolio_id=PORTFOLIO, expected_version=claimed["version"],
            recipient_id="U123ABC",
            permalink="https://glean.slack.com/archives/C0123ABC/p1700000000000100",
        )
        self.assertEqual(sent["status"], "sent")
        # The reviewed body is not retained after delivery.
        self.assertEqual(sent["message_text"], "")

    def test_uncertain_delivery_blocks_a_silent_duplicate(self):
        queued = self._queue()["outbox"]
        claimed = self.store.claim_brokering_ask(
            queued["id"], scope_id=SCOPE, portfolio_id=PORTFOLIO, expected_version=queued["version"],
        )
        flagged = self.store.mark_brokering_uncertain(
            queued["id"], scope_id=SCOPE, portfolio_id=PORTFOLIO,
            expected_version=claimed["version"], error="Tool timed out",
        )
        self.assertEqual(flagged["status"], "needs_review")
        with self.assertRaises(QueueConflict):
            self._queue(message="Hi Ken - trying again?")
        with self.assertRaises(QueueValidationError):
            self.store.retry_brokering_ask(
                queued["id"], scope_id=SCOPE, portfolio_id=PORTFOLIO,
                expected_version=flagged["version"], confirmed_not_delivered=False,
            )
        retried = self.store.retry_brokering_ask(
            queued["id"], scope_id=SCOPE, portfolio_id=PORTFOLIO,
            expected_version=flagged["version"], confirmed_not_delivered=True,
        )
        self.assertEqual(retried["status"], "pending")

    def test_stale_version_is_rejected(self):
        queued = self._queue()["outbox"]
        with self.assertRaises(QueueConflict):
            self.store.claim_brokering_ask(
                queued["id"], scope_id=SCOPE, portfolio_id=PORTFOLIO, expected_version=99,
            )

    def test_another_requesters_queue_is_not_visible(self):
        self._queue()
        self.assertEqual(
            self.store.brokering_outbox(scope_id=SCOPE, portfolio_id="someone.else@glean.com"), [],
        )

    def test_account_boundary_filters_the_queue(self):
        self._queue()
        self.assertEqual(
            self.store.brokering_outbox(scope_id=SCOPE, portfolio_id=PORTFOLIO, account_ids=["001ZZZ"]), [],
        )
        self.assertEqual(
            len(self.store.brokering_outbox(scope_id=SCOPE, portfolio_id=PORTFOLIO, account_ids=["001AAA"])), 1,
        )

    def test_validation_rejects_empty_and_oversized_input(self):
        with self.assertRaises(QueueValidationError):
            self._queue(recipient_query="")
        with self.assertRaises(QueueValidationError):
            self._queue(message="")
        with self.assertRaises(QueueValidationError):
            self._queue(message="x" * 4001)
        with self.assertRaises(QueueValidationError):
            self._queue(hours=0)
        with self.assertRaises(QueueValidationError):
            self._queue(hours=200)
        with self.assertRaises(QueueValidationError):
            self._queue(week_start="not-a-date")
        with self.assertRaises(QueueValidationError):
            self._queue(account_id="")


if __name__ == "__main__":
    unittest.main()
