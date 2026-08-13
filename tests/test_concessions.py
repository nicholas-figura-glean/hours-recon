"""Concessions: hours the operator has decided not to chase.

The load-bearing rule under test is that conceding changes where attention goes
and nothing else. A concession that moved a reported total would make this a tool
for hiding bad news.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from hours_recon.agenda import build_agenda
from hours_recon.remediation_store import QueueValidationError, RemediationStore

AS_OF = date(2026, 8, 13)
SCOPE = {"scope_id": "salesforce:org|rocketlane:ws", "portfolio_id": "portfolio"}


def _store():
    directory = tempfile.TemporaryDirectory()
    return RemediationStore(Path(directory.name) / "queue.sqlite3"), directory


def _package(pid, remaining, close, expiration):
    return {"id": pid, "opportunity_id": pid, "line_item_name": "AI Outcomes - Standard",
            "family": "outcome", "tier": "Standard", "sold_hours": 50.0,
            "consumed_hours": 50.0 - remaining, "remaining_hours": remaining,
            "close_date": close, "expiration_date": expiration}


def _report():
    return {
        "meta": {"as_of": AS_OF.isoformat()},
        "accounts": [
            {"id": "001A", "name": "Hopeless", "remaining_hours": 43.0, "entries": [],
             "packages": [_package("006A:1", 43.0, "2025-11-01", "2026-10-31")]},
            {"id": "001B", "name": "Savable", "remaining_hours": 8.5, "entries": [],
             "packages": [_package("006B:1", 8.5, "2025-10-28", "2026-10-28")]},
        ],
        "metrics": {},
    }


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store, self._dir = _store()
        self.addCleanup(self._dir.cleanup)

    def _concede(self, account_id="001A", reason="12x lift needed; moving to a renewal conversation", hours=43.0):
        return self.store.concede_account(
            account_id=account_id, account_name="Hopeless", reason=reason,
            hours_at_concession=hours, first_deadline="2026-10-31", actor="nick", **SCOPE,
        )

    def test_a_concession_records_who_why_and_how_much(self):
        self._concede()
        row = self.store.concessions(**SCOPE)[0]
        self.assertEqual("001A", row["account_id"])
        self.assertEqual(43.0, row["hours_at_concession"])
        self.assertEqual("nick", row["created_by"])
        self.assertEqual("2026-10-31", row["first_deadline"])
        self.assertTrue(row["active"])

    def test_a_reason_is_mandatory(self):
        # A concession without a reason is indistinguishable from forgetting about
        # the account, which is the behaviour this replaces.
        for bad in ("", "   ", None):
            with self.assertRaises(QueueValidationError):
                self._concede(reason=bad)

    def test_an_absurd_reason_is_refused(self):
        with self.assertRaises(QueueValidationError):
            self._concede(reason="z" * 501)

    def test_an_account_is_required(self):
        with self.assertRaises(QueueValidationError):
            self._concede(account_id="")

    def test_an_account_cannot_be_conceded_twice(self):
        self._concede()
        with self.assertRaises(QueueValidationError):
            self._concede(reason="again")

    def test_releasing_puts_the_account_back_in_the_plan(self):
        self._concede()
        self.store.release_concession(account_id="001A", actor="nick", **SCOPE)
        self.assertEqual([], self.store.concessions(**SCOPE))

    def test_releasing_keeps_the_decision_history(self):
        self._concede()
        self.store.release_concession(account_id="001A", actor="nick", **SCOPE)
        history = self.store.concessions(include_released=True, **SCOPE)
        self.assertEqual(1, len(history))
        self.assertFalse(history[0]["active"])
        self.assertEqual("nick", history[0]["released_by"])
        self.assertIsNotNone(history[0]["released_at"])

    def test_releasing_something_not_conceded_is_refused(self):
        with self.assertRaises(QueueValidationError):
            self.store.release_concession(account_id="001A", **SCOPE)

    def test_an_account_can_be_conceded_again_after_release(self):
        self._concede()
        self.store.release_concession(account_id="001A", **SCOPE)
        self._concede(reason="conceded again after a second look")
        self.assertEqual(1, len(self.store.concessions(**SCOPE)))
        self.assertEqual(2, len(self.store.concessions(include_released=True, **SCOPE)))

    def test_another_scope_cannot_see_or_release_it(self):
        self._concede()
        other = {"scope_id": "other", "portfolio_id": "portfolio"}
        self.assertEqual([], self.store.concessions(**other))
        with self.assertRaises(QueueValidationError):
            self.store.release_concession(account_id="001A", **other)


class AgendaExclusionTests(unittest.TestCase):
    def test_a_conceded_account_is_not_scheduled(self):
        agenda = build_agenda(_report(), weekly_hours=2.0, weeks=12, conceded_account_ids=["001A"])
        scheduled = {row["account_name"] for week in agenda["weeks"] for row in week["sessions"]}
        self.assertNotIn("Hopeless", scheduled)
        self.assertIn("Savable", scheduled)

    def test_conceded_hours_are_reported_beside_the_loss(self):
        # Excluding an account makes the loss figure look better. The conceded
        # total is always stated so that improvement cannot be banked silently.
        plain = build_agenda(_report(), weekly_hours=2.0, weeks=60)
        conceded = build_agenda(_report(), weekly_hours=2.0, weeks=60, conceded_account_ids=["001A"])
        self.assertEqual(43.0, conceded["conceded_hours"])
        self.assertLess(conceded["lost_hours_total"], plain["lost_hours_total"])

    def test_every_hour_is_accounted_for_as_delivered_lost_or_conceded(self):
        # The real conservation law. Loss falling is not loss vanishing: capacity
        # freed by a concession is redirected, so the remaining accounts receive
        # more. What must never change is the total.
        starting = sum(p["remaining_hours"] for a in _report()["accounts"] for p in a["packages"])
        for conceded_ids in ([], ["001A"], ["001B"]):
            agenda = build_agenda(_report(), weekly_hours=2.0, weeks=60, conceded_account_ids=conceded_ids)
            accounted = (
                agenda["planned_hours_total"] + agenda["lost_hours_total"] + agenda["conceded_hours"]
            )
            self.assertAlmostEqual(starting, accounted, places=2,
                                   msg=f"hours unaccounted for with {conceded_ids} conceded")

    def test_the_headline_names_the_conceded_hours(self):
        agenda = build_agenda(_report(), weekly_hours=2.0, weeks=60, conceded_account_ids=["001A"])
        self.assertIn("43h conceded", agenda["headline"])

    def test_conceding_everything_is_reported_as_such(self):
        agenda = build_agenda(_report(), weekly_hours=2.0, conceded_account_ids=["001A", "001B"])
        self.assertFalse(agenda["available"])
        self.assertEqual("all_conceded", agenda["reason"])
        self.assertEqual(51.5, agenda["conceded_hours"])

    def test_the_required_rate_drops_to_what_is_left(self):
        # Conceding is how an unreachable portfolio becomes a reachable one, so
        # the remaining requirement must reflect only what is still being chased.
        plain = build_agenda(_report(), weeks=60)
        conceded = build_agenda(_report(), weeks=60, conceded_account_ids=["001A"])
        self.assertLess(conceded["required_weekly_hours"], plain["required_weekly_hours"])

    def test_conceding_never_changes_the_reconciled_hours(self):
        # The boundary this whole feature rests on.
        report = _report()
        build_agenda(report, weekly_hours=2.0, conceded_account_ids=["001A"])
        account = report["accounts"][0]
        self.assertEqual(43.0, account["remaining_hours"])
        self.assertEqual(43.0, account["packages"][0]["remaining_hours"])

    def test_an_unknown_conceded_id_is_harmless(self):
        agenda = build_agenda(_report(), weekly_hours=2.0, conceded_account_ids=["001-does-not-exist"])
        self.assertTrue(agenda["available"])
        self.assertEqual(0.0, agenda["conceded_hours"])


class MigrationTests(unittest.TestCase):
    def test_an_existing_database_gains_the_table_without_losing_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            first = RemediationStore(path)
            first.concede_account(account_id="001A", account_name="A", reason="test reason",
                                  hours_at_concession=1.0, **SCOPE)
            # Re-opening runs _initialize again; it must be idempotent.
            second = RemediationStore(path)
            self.assertEqual(1, len(second.concessions(**SCOPE)))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
