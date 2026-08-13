"""Weekly agenda: which client gets which hours, on which week."""

from __future__ import annotations

import unittest
from datetime import date, timedelta

from hours_recon.agenda import DEFAULT_WEEKS, MAX_WEEKS, build_agenda
from hours_recon.projection import portfolio_packages, simulate

AS_OF = date(2026, 8, 13)  # a Thursday, so partial-week handling is exercised


def _package(pid, sold, remaining, close, expiration):
    return {"id": pid, "opportunity_id": pid, "line_item_name": "AI Outcomes - Standard",
            "family": "outcome", "tier": "Standard", "sold_hours": sold,
            "consumed_hours": sold - remaining, "remaining_hours": remaining,
            "close_date": close, "expiration_date": expiration}


def _account(packages, *, account_id="001A", name="Acme", owner="owner@glean.com", entries=None):
    return {"id": account_id, "name": name, "owner_email": owner, "packages": packages,
            "entries": entries or []}


def _report(accounts):
    return {"meta": {"as_of": AS_OF.isoformat()}, "accounts": accounts, "metrics": {}}


class BasicsTests(unittest.TestCase):
    def _agenda(self, **kwargs):
        report = _report([_account([_package("006A:1", 20, 10.0, "2026-01-01", "2026-10-31")])])
        return build_agenda(report, **kwargs)

    def test_weeks_are_dated_monday_to_sunday(self):
        week = self._agenda()["weeks"][0]
        self.assertEqual("2026-08-10", week["week_start"])
        self.assertEqual("2026-08-16", week["week_end"])

    def test_the_default_capacity_clears_every_package(self):
        agenda = self._agenda()
        self.assertEqual("required", agenda["capacity_basis"])
        self.assertEqual(0.0, agenda["lost_hours_total"])
        self.assertIn("nothing expires unused", agenda["headline"])

    def test_a_supplied_capacity_is_labelled_and_used(self):
        agenda = self._agenda(weekly_hours=1.0)
        self.assertEqual("supplied", agenda["capacity_basis"])
        self.assertEqual(1.0, agenda["weekly_hours"])

    def test_the_first_partial_week_is_prorated(self):
        # as_of is a Thursday, so only four days of that week remain. Granting a
        # full week would silently manufacture capacity.
        week = self._agenda(weekly_hours=7.0)["weeks"][0]
        self.assertAlmostEqual(4.0, week["planned_hours"], places=2)

    def test_sessions_carry_the_expiry_they_are_racing(self):
        session = self._agenda()["weeks"][0]["sessions"][0]
        self.assertEqual("2026-10-31", session["expires_on"])
        self.assertEqual("Acme", session["account_name"])

    def test_weeks_shown_is_capped_but_the_total_is_reported(self):
        report = _report([_account([_package("006A:1", 200, 200.0, "2026-01-01", "2027-12-31")])])
        agenda = build_agenda(report, weekly_hours=1.0, weeks=3)
        self.assertEqual(3, agenda["weeks_shown"])
        self.assertGreater(agenda["weeks_total"], 3)

    def test_the_week_count_is_bounded(self):
        report = _report([_account([_package("006A:1", 300, 300.0, "2026-01-01", "2030-12-31")])])
        agenda = build_agenda(report, weekly_hours=0.5, weeks=10_000)
        self.assertLessEqual(agenda["weeks_shown"], MAX_WEEKS)

    def test_totals_cover_every_week_not_only_the_visible_ones(self):
        # A headline that measured loss inside the shown window alone would claim
        # nothing expires while a cliff sat one week past the cut-off.
        report = _report([_account([_package("006A:1", 50, 50.0, "2026-01-01", "2026-11-30")])])
        agenda = build_agenda(report, weekly_hours=1.0, weeks=2)
        self.assertEqual(2, agenda["weeks_shown"])
        self.assertEqual(0.0, agenda["lost_hours_shown"])
        self.assertGreater(agenda["lost_hours_total"], 0)
        self.assertIn("expire unused overall", agenda["headline"])


class OrderingTests(unittest.TestCase):
    def test_the_earliest_deadline_is_served_first(self):
        report = _report([
            _account([_package("006A:1", 20, 10.0, "2026-01-01", "2027-06-30")], account_id="001A", name="Later"),
            _account([_package("006B:1", 20, 10.0, "2026-01-01", "2026-09-30")], account_id="001B", name="Sooner"),
        ])
        first = build_agenda(report, weekly_hours=2.0)["weeks"][0]["sessions"]
        self.assertEqual("Sooner", first[0]["account_name"])

    def test_a_package_that_has_not_opened_yet_is_not_scheduled(self):
        # Its window opens at the close date, so no week before then should carry
        # hours the customer does not yet have.
        report = _report([_account([_package("006A:1", 20, 10.0, "2026-12-01", "2027-11-30")])])
        agenda = build_agenda(report, weekly_hours=2.0, weeks=4)
        self.assertTrue(agenda["available"])
        self.assertEqual("2026-11-30", agenda["weeks"][0]["week_start"])
        for week in agenda["weeks"]:
            self.assertGreaterEqual(week["week_end"], "2026-12-01")

    def test_a_loss_is_booked_in_the_week_the_package_dies(self):
        report = _report([_account([_package("006A:1", 20, 20.0, "2026-01-01", "2026-08-31")])])
        agenda = build_agenda(report, weekly_hours=1.0, weeks=6)
        cliff = [week for week in agenda["weeks"] if week["is_cliff"]]
        self.assertEqual(1, len(cliff))
        self.assertEqual("2026-08-31", cliff[0]["losses"][0]["expired_on"])
        self.assertEqual("2026-08-31", cliff[0]["week_start"])


class ConsistencyTests(unittest.TestCase):
    """The agenda must never contradict the projection panel."""

    def _report(self):
        return _report([
            _account([_package("006A:1", 50, 43.0, "2025-11-01", "2026-10-31")], account_id="001A", name="A"),
            _account([_package("006B:1", 20, 8.5, "2025-10-28", "2026-10-28")], account_id="001B", name="B"),
            _account([_package("006C:1", 20, 15.5, "2025-11-11", "2026-11-11")], account_id="001C", name="C"),
            _account([_package("006D:1", 50, 41.0, "2025-12-31", "2026-12-31")], account_id="001D", name="D"),
        ])

    def test_total_loss_matches_the_simulator_at_every_capacity(self):
        # The agenda buckets by week but must burn day by day like simulate(),
        # or the two panels report different losses for the same capacity.
        report = self._report()
        packages = portfolio_packages(report["accounts"], AS_OF)
        horizon = max(item["end"] for item in packages)
        for capacity in (0.5, 1.0, 2.62, 4.0, 8.0, 20.0):
            agenda = build_agenda(report, weekly_hours=capacity, weeks=MAX_WEEKS)
            expected = simulate(packages, AS_OF, capacity, horizon)["expiring_unused_hours"]
            self.assertAlmostEqual(expected, agenda["lost_hours_total"], places=2,
                                   msg=f"loss diverges at {capacity}h/week")

    def test_total_delivery_matches_the_simulator(self):
        report = self._report()
        packages = portfolio_packages(report["accounts"], AS_OF)
        horizon = max(item["end"] for item in packages)
        agenda = build_agenda(report, weekly_hours=4.0, weeks=MAX_WEEKS)
        expected = simulate(packages, AS_OF, 4.0, horizon)["delivered_hours"]
        self.assertAlmostEqual(expected, agenda["planned_hours_total"], places=2)

    def test_planned_and_lost_never_exceed_the_hours_that_existed(self):
        report = self._report()
        starting = sum(p["remaining_hours"] for a in report["accounts"] for p in a["packages"])
        agenda = build_agenda(report, weekly_hours=3.0, weeks=MAX_WEEKS)
        accounted = agenda["planned_hours_total"] + agenda["lost_hours_total"]
        self.assertLessEqual(accounted, starting + 0.01)


class PerAccountCapTests(unittest.TestCase):
    def _report(self):
        return _report([
            _account([_package("006A:1", 50, 40.0, "2025-11-01", "2026-10-31")], account_id="001A", name="A"),
            _account([_package("006B:1", 50, 40.0, "2025-11-01", "2026-11-30")], account_id="001B", name="B"),
        ])

    def test_uncapped_lets_one_client_absorb_a_whole_week(self):
        # Mathematically optimal, operationally a fiction. It stays the default
        # only because it is what keeps the agenda equal to the projection panel.
        agenda = build_agenda(self._report(), weekly_hours=7.0, weeks=2)
        self.assertEqual(1, agenda["weeks"][1]["account_count"])
        self.assertGreater(agenda["single_account_weeks"], 0)

    def test_a_cap_spreads_the_week_across_clients(self):
        agenda = build_agenda(self._report(), weekly_hours=7.0, weeks=2, max_per_account=3.0)
        self.assertEqual(2, agenda["weeks"][1]["account_count"])
        self.assertEqual(0, agenda["single_account_weeks"])
        for week in agenda["weeks"]:
            for session in week["sessions"]:
                self.assertLessEqual(session["hours"], 3.0 + 0.01)

    def test_a_cap_is_reported_so_the_divergence_is_visible(self):
        agenda = build_agenda(self._report(), weekly_hours=7.0, max_per_account=2.0)
        self.assertEqual(2.0, agenda["max_per_account_weekly"])
        self.assertIsNone(build_agenda(self._report(), weekly_hours=7.0)["max_per_account_weekly"])

    def test_a_cap_can_only_increase_loss(self):
        # Displacing hours cannot save more than it costs.
        base = build_agenda(self._report(), weekly_hours=7.0, weeks=MAX_WEEKS)
        capped = build_agenda(self._report(), weekly_hours=7.0, weeks=MAX_WEEKS, max_per_account=1.0)
        self.assertGreaterEqual(capped["lost_hours_total"], base["lost_hours_total"])


class ContextTests(unittest.TestCase):
    def test_sessions_carry_the_activity_and_the_people(self):
        # Hours alone do not say what to book or who to ask, so the agenda joins
        # the catalog phase and the delivery history onto every row.
        account = _account([_package("006A:1", 20, 10.0, "2026-01-01", "2026-10-31")])
        account["catalog"] = {"available": True, "plan": {"sessions": [
            {"phase_id": "prep_strategy_planning", "phase": "Preparation, Strategy & Planning",
             "hours": 3.0, "activities": ["Adoption Strategy Session"]},
        ]}}
        account["delivery"] = {"available": True, "no_self_delivery": True,
                               "people": [{"name": "Ken Cavanagh", "active": True},
                                          {"name": "Priya Singh", "active": False}]}
        session = build_agenda(_report([account]))["weeks"][0]["sessions"][0]
        self.assertEqual("Preparation, Strategy & Planning", session["next_phase"])
        self.assertEqual(["Adoption Strategy Session"], session["next_activities"])
        self.assertEqual(["Ken Cavanagh"], session["active_deliverers"])
        self.assertTrue(session["no_self_delivery"])
        self.assertEqual("owner@glean.com", session["owner_email"])

    def test_missing_context_is_tolerated(self):
        session = build_agenda(_report([
            _account([_package("006A:1", 20, 10.0, "2026-01-01", "2026-10-31")]),
        ]))["weeks"][0]["sessions"][0]
        self.assertIsNone(session["next_phase"])
        self.assertEqual([], session["active_deliverers"])


class EdgeCaseTests(unittest.TestCase):
    def test_nothing_burnable_is_reported_not_crashed(self):
        agenda = build_agenda(_report([_account([])]))
        self.assertFalse(agenda["available"])
        self.assertEqual("no_burnable_packages", agenda["reason"])

    def test_an_empty_portfolio_is_survivable(self):
        self.assertFalse(build_agenda(_report([]))["available"])

    def test_zero_capacity_is_refused_rather_than_looping(self):
        report = _report([_account([_package("006A:1", 20, 10.0, "2026-01-01", "2026-10-31")])])
        agenda = build_agenda(report, weekly_hours=0.0)
        self.assertFalse(agenda["available"])
        self.assertEqual("no_capacity", agenda["reason"])

    def test_an_already_expired_package_is_not_scheduled(self):
        report = _report([_account([_package("006A:1", 20, 10.0, "2025-01-01", "2026-01-01")])])
        self.assertFalse(build_agenda(report)["available"])

    def test_the_default_week_count_is_used_when_none_is_given(self):
        report = _report([_account([_package("006A:1", 200, 200.0, "2026-01-01", "2027-12-31")])])
        self.assertEqual(DEFAULT_WEEKS, build_agenda(report, weekly_hours=1.0)["weeks_shown"])

    def test_the_agenda_does_not_mutate_the_report(self):
        report = _report([_account([_package("006A:1", 20, 10.0, "2026-01-01", "2026-10-31")])])
        before = report["accounts"][0]["packages"][0]["remaining_hours"]
        build_agenda(report)
        self.assertEqual(before, report["accounts"][0]["packages"][0]["remaining_hours"])
        self.assertNotIn("agenda", report)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
