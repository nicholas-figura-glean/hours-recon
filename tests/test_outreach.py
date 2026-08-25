"""Deterministic weekly partner and client outreach drafts."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from hours_recon.outreach import build_outreach
from hours_recon.remediation_store import QueueConflict, QueueValidationError, RemediationStore


def _account(account_id="A1", name="Acme", *, owner_email="ae@glean.com", owner_name="Alex AE",
             project_owner_email="aism@glean.com", project_owner_name="Sam AISM"):
    return {
        "id": account_id,
        "name": name,
        "owner_email": owner_email,
        "owner_name": owner_name,
        "remaining_hours": 20,
        "at_risk_hours": 12,
        "projection": {
            "verdict": "behind",
            "first_deadline": "2026-10-01",
            "required_weekly_hours": 3.5,
            "observed_weekly_hours": 1.0,
        },
        "projects": [{
            "id": f"P-{account_id}",
            "owner_email": project_owner_email,
            "owner_name": project_owner_name,
        }],
        "remediation": {
            "workstreams": [{"title": "Fix package mapping", "status": "open"}],
        },
        "catalog": {
            "plan": {"sessions": [{
                "phase": "Build Awareness & Readiness",
                "activities": ["Prompting workshop", "Client sync"],
            }]},
        },
    }


def _report(accounts=None):
    return {
        "meta": {
            "as_of": "2026-08-13",
            "requester": {"name": "Nick Figura", "email": "nick@glean.com"},
        },
        "accounts": accounts or [_account()],
    }


class OutreachDraftTests(unittest.TestCase):
    def test_groups_one_slack_digest_per_person_across_accounts(self):
        report = _report([
            _account("A1", "Acme"),
            _account("A2", "Beta"),
        ])
        outreach = build_outreach(report, {})
        self.assertEqual(2, len(outreach["slack_drafts"]))
        ae = next(item for item in outreach["slack_drafts"] if item["recipient"] == "ae@glean.com")
        self.assertEqual(["AE"], ae["roles"])
        self.assertEqual(["A1", "A2"], sorted(ae["account_ids"]))
        self.assertIn("weekly Hours Recon follow-up for 2 accounts", ae["body"])
        self.assertIn("Nothing is booked or changed", ae["body"])
        self.assertTrue(ae["body"].endswith("— sent via Glean Pi"))

    def test_same_person_in_both_roles_gets_one_digest(self):
        report = _report([_account(project_owner_email="ae@glean.com", project_owner_name="Alex AE")])
        drafts = build_outreach(report, {})["slack_drafts"]
        self.assertEqual(1, len(drafts))
        self.assertEqual(["AE", "AISM"], drafts[0]["roles"])

    def test_staff_slack_requires_an_internal_directory_identity(self):
        report = _report([_account(owner_email="owner@client.example", project_owner_email="")])
        draft = build_outreach(report, {})["slack_drafts"][0]
        self.assertFalse(draft["queueable"])
        self.assertIn("@glean.com", draft["queue_blocked_reason"])

    def test_external_email_is_drafted_but_not_queueable_by_default(self):
        outreach = build_outreach(_report(), {"schema_version": 1, "external_email_enabled": False, "accounts": {}})
        draft = outreach["email_drafts"][0]
        self.assertEqual("client_sync_request", draft["kind"])
        self.assertEqual([], draft["recipients"])
        self.assertFalse(draft["queueable"])
        self.assertIn("Add a client contact", draft["queue_blocked_reason"])
        self.assertTrue(draft["body"].endswith("— sent via Glean Pi"))

    def test_external_email_requires_both_flag_and_valid_contact(self):
        config = {
            "external_email_enabled": True,
            "accounts": {
                "A1": {"contacts": [{"name": "Casey Client", "email": "casey@acme.example", "role": "Sponsor"}]},
            },
        }
        draft = build_outreach(_report(), config)["email_drafts"][0]
        self.assertTrue(draft["queueable"])
        self.assertEqual(["casey@acme.example"], draft["recipients"])
        self.assertIn("Hi Casey", draft["body"])
        self.assertIn("Prompting workshop", draft["body"])

    def test_followup_email_only_uses_explicitly_configured_outstanding_items(self):
        config = {
            "external_email_enabled": True,
            "accounts": {
                "A1": {
                    "contacts": [{"name": "Casey", "email": "casey@acme.example"}],
                    "outstanding_items": [
                        {"item": "Confirm the champion list", "due_on": "2026-08-20"},
                        "Share workshop availability",
                    ],
                },
            },
        }
        drafts = build_outreach(_report(), config)["email_drafts"]
        followup = next(item for item in drafts if item["kind"] == "client_outstanding_followup")
        self.assertIn("Confirm the champion list", followup["body"])
        self.assertIn("Aug 20, 2026", followup["body"])
        self.assertIn("Share workshop availability", followup["body"])
        self.assertNotIn("Fix package mapping", followup["body"])

    def test_on_pace_account_without_source_items_does_not_generate_outreach(self):
        account = _account()
        account["at_risk_hours"] = 0
        account["projection"]["verdict"] = "on_pace"
        account["remediation"] = None
        outreach = build_outreach(_report([account]), {})
        self.assertEqual([], outreach["slack_drafts"])
        self.assertEqual([], outreach["email_drafts"])


class OutreachOutboxTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = RemediationStore(Path(self.temporary.name) / "queue.sqlite3")
        self.scope = {"scope_id": "tenant", "portfolio_id": "nick@glean.com"}
        self.draft = {
            "draft_id": "draft-1",
            "channel": "email",
            "kind": "client_sync_request",
            "recipient": "casey@acme.example",
            "recipients": ["casey@acme.example"],
            "recipient_name": "Casey",
            "subject": "Working session for Acme",
            "body": "Hi Casey\n\nLet's meet.\n\n— sent via Glean Pi",
            "account_ids": ["A1"],
            "basis": {"as_of": "2026-08-13"},
        }

    def tearDown(self):
        self.temporary.cleanup()

    def test_queue_is_idempotent_and_bound_to_active_accounts(self):
        first = self.store.queue_outreach(draft=self.draft, **self.scope)
        second = self.store.queue_outreach(draft=self.draft, **self.scope)
        self.assertEqual("queued_not_sent", first["delivery"])
        self.assertEqual("already_pending", second["delivery"])
        self.assertEqual(1, len(self.store.outreach_outbox(account_ids=["A1"], **self.scope)))
        self.assertEqual([], self.store.outreach_outbox(account_ids=["A2"], **self.scope))

    def test_claim_before_send_and_provider_id_only_completion(self):
        queued = self.store.queue_outreach(draft=self.draft, **self.scope)["outbox"]
        claimed = self.store.claim_outreach(queued["id"], expected_version=1, **self.scope)
        self.assertEqual("sending", claimed["status"])
        with self.assertRaises(QueueValidationError):
            self.store.complete_outreach(
                queued["id"], expected_version=2, provider_message_id="", **self.scope,
            )
        sent = self.store.complete_outreach(
            queued["id"], expected_version=2, provider_message_id="gmail-message-123", **self.scope,
        )
        self.assertEqual("sent", sent["status"])
        self.assertEqual("", sent["body_text"])

    def test_uncertain_delivery_requires_confirmation_before_retry(self):
        queued = self.store.queue_outreach(draft=self.draft, **self.scope)["outbox"]
        self.store.claim_outreach(queued["id"], expected_version=1, **self.scope)
        uncertain = self.store.mark_outreach_uncertain(
            queued["id"], expected_version=2, error="Gmail timed out", **self.scope,
        )
        with self.assertRaises(QueueValidationError):
            self.store.retry_outreach(
                queued["id"], expected_version=uncertain["version"], confirmed_not_delivered=False, **self.scope,
            )
        retried = self.store.retry_outreach(
            queued["id"], expected_version=uncertain["version"], confirmed_not_delivered=True, **self.scope,
        )
        self.assertEqual("pending", retried["status"])

    def test_slack_completion_requires_a_real_permalink(self):
        draft = {
            **self.draft,
            "draft_id": "slack-1",
            "channel": "slack",
            "kind": "staff_weekly_digest",
            "recipient": "ae@glean.com",
            "recipients": ["ae@glean.com"],
            "subject": None,
        }
        queued = self.store.queue_outreach(draft=draft, **self.scope)["outbox"]
        self.store.claim_outreach(queued["id"], expected_version=1, **self.scope)
        with self.assertRaises(QueueValidationError):
            self.store.complete_outreach(
                queued["id"], expected_version=2, provider_message_id="U123ABC", permalink="https://example.com/x", **self.scope,
            )
        sent = self.store.complete_outreach(
            queued["id"], expected_version=2, provider_message_id="U123ABC",
            permalink="https://glean.slack.com/archives/D123/p123", **self.scope,
        )
        self.assertEqual("sent", sent["status"])

    def test_a_different_body_cannot_supersede_an_unresolved_draft(self):
        self.store.queue_outreach(draft=self.draft, **self.scope)
        with self.assertRaises(QueueConflict):
            self.store.queue_outreach(draft={**self.draft, "body": self.draft["body"] + "\nChanged"}, **self.scope)


if __name__ == "__main__":
    unittest.main()
