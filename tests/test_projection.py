"""Burn-down projection: observed pace, required pace, and scenario outcomes."""

from __future__ import annotations

import unittest
from datetime import date, timedelta

from hours_recon.projection import (
    IMPLAUSIBLE_WEEKLY_HOURS,
    attach_projection,
    burnable_packages,
    deadline_cliffs,
    observed_weekly_rates,
    portfolio_packages,
    portfolio_scenario_response,
    project_account,
    project_portfolio,
    required_weekly_hours,
    scenario_response,
    simulate,
)

AS_OF = date(2026, 8, 13)


def _package(package_id="006A:1", *, sold=100.0, remaining=None, close="2026-01-01",
             expiration="2027-01-01", line_item_name="AI Outcomes - Standard"):
    remaining_hours = sold if remaining is None else remaining
    return {
        "id": package_id,
        "opportunity_id": package_id.split(":")[0],
        "line_item_name": line_item_name,
        "family": "outcome",
        "tier": "Standard",
        "sold_hours": sold,
        "consumed_hours": round(sold - remaining_hours, 2),
        "remaining_hours": remaining_hours,
        "close_date": close,
        "expiration_date": expiration,
    }


def _entries(*pairs):
    """Time entries as (days_before_as_of, hours) pairs."""
    return [
        {"id": f"T{index}", "date": (AS_OF - timedelta(days=days)).isoformat(), "hours": hours}
        for index, (days, hours) in enumerate(pairs)
    ]


def _account(packages, entries=None, *, account_id="001A", name="Acme", expired_unused=0.0):
    remaining = sum(float(item["remaining_hours"]) for item in packages)
    return {
        "id": account_id,
        "name": name,
        "packages": packages,
        "entries": entries or [],
        "sold_hours": sum(float(item["sold_hours"]) for item in packages),
        "remaining_hours": remaining,
        "expired_unused_hours": expired_unused,
    }


def _report(accounts, as_of=AS_OF):
    return {"meta": {"as_of": as_of.isoformat()}, "accounts": accounts, "metrics": {}}


def _scenario(projection, scenario_id):
    return next(item for item in projection["scenarios"] if item["id"] == scenario_id)


class ObservedPaceTests(unittest.TestCase):
    def test_rate_is_hours_per_week_over_the_window(self):
        # 8 hours a week for the whole 8-week window.
        entries = _entries(*[(day, 8.0) for day in range(0, 56, 7)])
        self.assertEqual(8.0, observed_weekly_rates(entries, AS_OF)["8w"])

    def test_short_window_reacts_faster_than_long_window(self):
        entries = _entries((60, 40.0), (3, 4.0))
        rates = observed_weekly_rates(entries, AS_OF)
        self.assertLess(rates["4w"], rates["13w"])

    def test_window_is_clipped_to_the_first_entry(self):
        # A month-old account delivering 10h/week must not report 5h/week just
        # because the 8-week window contains weeks that predate it.
        entries = _entries(*[(day, 10.0) for day in range(0, 28, 7)])
        self.assertEqual(10.0, observed_weekly_rates(entries, AS_OF)["8w"])

    def test_negative_corrections_do_not_slow_the_observed_pace(self):
        positive = _entries((7, 10.0), (14, 10.0), (21, 10.0))
        with_credit = positive + _entries((10, -8.0))
        self.assertEqual(
            observed_weekly_rates(positive, AS_OF)["8w"],
            observed_weekly_rates(with_credit, AS_OF)["8w"],
        )

    def test_too_little_history_reports_no_rate_instead_of_a_guess(self):
        self.assertIsNone(observed_weekly_rates(_entries((1, 12.0)), AS_OF)["8w"])

    def test_future_and_undated_entries_are_ignored(self):
        entries = _entries(*[(day, 6.0) for day in range(0, 56, 7)])
        baseline = observed_weekly_rates(entries, AS_OF)["8w"]
        polluted = entries + [
            {"id": "F1", "date": (AS_OF + timedelta(days=5)).isoformat(), "hours": 99.0},
            {"id": "U1", "date": None, "hours": 99.0},
        ]
        self.assertEqual(baseline, observed_weekly_rates(polluted, AS_OF)["8w"])

    def test_minutes_are_accepted_like_the_reconciler(self):
        entries = [
            {"id": f"T{index}", "date": (AS_OF - timedelta(days=day)).isoformat(), "minutes": 300}
            for index, day in enumerate(range(0, 28, 7))
        ]
        self.assertEqual(5.0, observed_weekly_rates(entries, AS_OF)["4w"])


class BurnableCapacityTests(unittest.TestCase):
    def test_expired_packages_are_excluded_because_the_loss_is_final(self):
        account = _account([_package(close="2025-01-01", expiration="2026-01-01")])
        self.assertEqual([], burnable_packages(account, AS_OF))

    def test_exhausted_packages_are_excluded(self):
        self.assertEqual([], burnable_packages(_account([_package(remaining=0.0)]), AS_OF))

    def test_future_entitlement_is_included_but_starts_at_its_close_date(self):
        account = _account([_package(close="2026-10-01", expiration="2027-10-01")])
        packages = burnable_packages(account, AS_OF)
        self.assertEqual(1, len(packages))
        self.assertTrue(packages[0]["starts_later"])
        self.assertEqual(date(2026, 10, 1), packages[0]["start"])

    def test_packages_are_ordered_by_expiration_like_the_allocator(self):
        packages = burnable_packages(_account([
            _package("006A:late", expiration="2027-06-01"),
            _package("006A:early", expiration="2026-09-01"),
        ]), AS_OF)
        self.assertEqual(["006A:early", "006A:late"], [item["id"] for item in packages])


class SimulationTests(unittest.TestCase):
    def test_burn_draws_from_the_soonest_expiring_package_first(self):
        packages = burnable_packages(_account([
            _package("006A:early", sold=10.0, expiration="2026-09-10"),
            _package("006A:late", sold=10.0, expiration="2027-06-01"),
        ]), AS_OF)
        # 3h/week to 10 September clears the 10h expiring then, but is not
        # enough to clear both packages. The remainder therefore belongs only
        # to the later entitlement rather than appearing as an early loss.
        result = simulate(packages, AS_OF, 3.0, date(2026, 9, 10))
        self.assertEqual(0.0, result["expiring_unused_hours"])
        self.assertGreater(result["unburned_hours"], 0.0)

    def test_hours_left_on_an_expiring_package_are_reported_as_lost(self):
        packages = burnable_packages(_account([_package(sold=100.0, expiration="2026-09-10")]), AS_OF)
        result = simulate(packages, AS_OF, 5.0, date(2026, 9, 10))
        self.assertGreater(result["expiring_unused_hours"], 0.0)
        self.assertEqual(0.0, result["unburned_hours"])
        self.assertEqual("2026-09-10", result["first_loss"]["expiration_date"])

    def test_hours_beyond_the_horizon_are_unburned_not_lost(self):
        packages = burnable_packages(_account([_package(sold=100.0, expiration="2027-06-01")]), AS_OF)
        result = simulate(packages, AS_OF, 1.0, date(2026, 10, 1))
        self.assertEqual(0.0, result["expiring_unused_hours"])
        self.assertGreater(result["unburned_hours"], 0.0)

    def test_zero_rate_loses_everything_that_expires_in_the_horizon(self):
        packages = burnable_packages(_account([_package(sold=40.0, expiration="2026-09-10")]), AS_OF)
        result = simulate(packages, AS_OF, 0.0, date(2026, 9, 10))
        self.assertEqual(40.0, result["expiring_unused_hours"])
        self.assertFalse(result["lands_at_zero"])

    def test_schedule_starts_at_today_ends_at_the_horizon_and_never_rises(self):
        packages = burnable_packages(_account([_package(sold=40.0, expiration="2026-11-01")]), AS_OF)
        schedule = simulate(packages, AS_OF, 4.0, date(2026, 11, 1))["schedule"]
        self.assertEqual(AS_OF.isoformat(), schedule[0]["date"])
        self.assertEqual("2026-11-01", schedule[-1]["date"])
        self.assertEqual(40.0, schedule[0]["remaining_hours"])
        values = [point["remaining_hours"] for point in schedule]
        self.assertEqual(values, sorted(values, reverse=True))


class RequiredPaceTests(unittest.TestCase):
    def test_required_rate_is_remaining_over_weeks_for_one_package(self):
        packages = burnable_packages(_account([_package(sold=52.0, expiration="2027-02-14")]), AS_OF)
        rate, binding = required_weekly_hours(packages, AS_OF)
        weeks = ((date(2027, 2, 14) - AS_OF).days + 1) / 7.0
        self.assertAlmostEqual(52.0 / weeks, rate, places=2)
        self.assertEqual("2027-02-14", binding["expiration_date"])

    def test_the_binding_deadline_is_not_always_the_nearest_one(self):
        # 1h expiring in a month is trivial; 200h expiring in six months is not,
        # so the later deadline is the one that sets the rate.
        packages = burnable_packages(_account([
            _package("006A:near", sold=1.0, expiration="2026-09-13"),
            _package("006A:far", sold=200.0, expiration="2027-02-13"),
        ]), AS_OF)
        rate, binding = required_weekly_hours(packages, AS_OF)
        self.assertEqual("2027-02-13", binding["expiration_date"])
        self.assertEqual(201.0, binding["hours_due_by_then"])
        self.assertGreater(rate, 7.0)

    def test_the_required_rate_actually_lands_at_zero(self):
        # The guarantee that makes the number worth printing: simulating the
        # rounded rate must clear every package, never leave a stray tenth.
        cases = [
            [_package(sold=17.0, expiration="2026-11-30")],
            [_package("006A:1", sold=3.0, expiration="2026-09-01"),
             _package("006A:2", sold=91.0, expiration="2027-01-15")],
            [_package("006A:1", sold=40.0, expiration="2026-10-05"),
             _package("006A:2", sold=8.0, expiration="2026-10-06")],
        ]
        for packages in cases:
            burnable = burnable_packages(_account(packages), AS_OF)
            rate, _ = required_weekly_hours(burnable, AS_OF)
            horizon = max(item["end"] for item in burnable)
            with self.subTest(packages=[item["id"] for item in burnable]):
                self.assertTrue(simulate(burnable, AS_OF, rate, horizon)["lands_at_zero"])

    def test_a_later_starting_package_raises_the_required_rate(self):
        # A flat rate from today cannot touch entitlement that has not started,
        # so the closed-form bound is infeasible and must be corrected upward.
        packages = burnable_packages(_account([
            _package("006A:future", sold=60.0, close="2026-11-01", expiration="2027-01-31"),
        ]), AS_OF)
        rate, _ = required_weekly_hours(packages, AS_OF)
        naive = 60.0 / (((date(2027, 1, 31) - AS_OF).days + 1) / 7.0)
        self.assertGreater(rate, naive)
        self.assertTrue(simulate(packages, AS_OF, rate, date(2027, 1, 31))["lands_at_zero"])

    def test_no_burnable_packages_has_no_required_rate(self):
        self.assertEqual((None, None), required_weekly_hours([], AS_OF))


class AccountProjectionTests(unittest.TestCase):
    def test_on_pace_when_the_current_rate_loses_nothing(self):
        account = _account(
            [_package(sold=40.0, expiration="2027-01-31")],
            _entries(*[(day, 10.0) for day in range(0, 56, 7)]),
        )
        projection = project_account(account, AS_OF)
        self.assertEqual("on_pace", projection["verdict"])
        self.assertEqual(0.0, _scenario(projection, "status_quo")["expiring_unused_hours"])
        self.assertLess(projection["required_weekly_hours"], projection["observed_weekly_hours"])

    def test_behind_quantifies_the_hours_the_current_pace_loses(self):
        account = _account(
            [_package(sold=120.0, expiration="2026-10-12")],
            _entries(*[(day, 2.0) for day in range(0, 56, 7)]),
        )
        projection = project_account(account, AS_OF)
        self.assertEqual("behind", projection["verdict"])
        self.assertGreater(_scenario(projection, "status_quo")["expiring_unused_hours"], 100.0)
        self.assertIn("you lose", projection["headline"])
        self.assertGreater(projection["lift_ratio"], 1.0)

    def test_an_impossible_required_rate_is_labelled_unreachable(self):
        account = _account(
            [_package(sold=400.0, expiration="2026-09-13")],
            _entries(*[(day, 2.0) for day in range(0, 56, 7)]),
        )
        projection = project_account(account, AS_OF)
        self.assertEqual("unreachable", projection["verdict"])
        self.assertGreater(projection["required_weekly_hours"], IMPLAUSIBLE_WEEKLY_HOURS)

    def test_no_recent_delivery_is_no_signal_not_behind(self):
        # An account with no pace has nothing to extrapolate. Reporting it as
        # "behind by 100%" would be a fabricated measurement.
        projection = project_account(_account([_package(sold=50.0)], []), AS_OF)
        self.assertEqual("no_signal", projection["verdict"])
        self.assertIsNone(projection["observed_weekly_hours"])
        self.assertIsNone(projection["lift_ratio"])
        self.assertIsNotNone(projection["required_weekly_hours"])
        self.assertEqual([], [item for item in projection["scenarios"] if item["id"] == "status_quo"])

    def test_nothing_to_burn_when_every_package_is_spent(self):
        projection = project_account(_account([_package(remaining=0.0)]), AS_OF)
        self.assertEqual("nothing_to_burn", projection["verdict"])
        self.assertEqual([], projection["scenarios"])
        self.assertIsNone(projection["required_weekly_hours"])

    def test_capacity_scenario_names_the_first_package_that_loses_hours(self):
        account = _account([
            _package("006A:early", sold=60.0, expiration="2026-09-30"),
            _package("006A:late", sold=20.0, expiration="2027-03-31"),
        ], _entries(*[(day, 5.0) for day in range(0, 56, 7)]))
        capped = _scenario(project_account(account, AS_OF, capacity_weekly_hours=2.0), "capacity")
        self.assertEqual("006A:early", capped["first_loss"]["package_id"])
        self.assertEqual("2026-09-30", capped["first_loss"]["expiration_date"])

    def test_target_date_scenario_reports_what_that_date_cannot_absorb(self):
        account = _account([
            _package("006A:now", sold=10.0, close="2026-01-01", expiration="2027-01-01"),
            _package("006A:future", sold=10.0, close="2026-12-01", expiration="2027-12-01"),
        ], _entries(*[(day, 5.0) for day in range(0, 56, 7)]))
        run = _scenario(project_account(account, AS_OF, target_date=date(2026, 10, 1)), "hit_target_date")
        self.assertEqual("2026-10-01", run["target_date"])
        # The package that opens in December cannot be delivered by October, and
        # that is stated rather than counted as a loss.
        self.assertIn("only becomes available later", run["detail"])
        self.assertEqual(0.0, run["expiring_unused_hours"])

    def test_an_unknown_window_falls_back_to_the_default(self):
        account = _account([_package()], _entries((7, 5.0), (14, 5.0), (21, 5.0)))
        self.assertEqual("8w", project_account(account, AS_OF, window="nonsense")["observed_window"])


class ReportAttachmentTests(unittest.TestCase):
    def _behind_report(self):
        return _report([
            _account([_package("006A:1", sold=120.0, expiration="2026-10-12")],
                     _entries(*[(day, 2.0) for day in range(0, 56, 7)]),
                     account_id="001A", name="Behind Co"),
            _account([_package("006B:1", sold=20.0, expiration="2027-06-30")],
                     _entries(*[(day, 10.0) for day in range(0, 56, 7)]),
                     account_id="001B", name="Fine Co"),
        ])

    def test_portfolio_totals_lead_with_the_hours_the_current_pace_loses(self):
        report = attach_projection(self._behind_report())
        self.assertGreater(report["metrics"]["projection_status_quo_loss_hours"], 100.0)
        self.assertEqual(1, report["metrics"]["projection_accounts_behind"])
        self.assertEqual(140.0, report["metrics"]["projection_burnable_hours"])

    def test_accounts_behind_are_ranked_by_hours_at_stake(self):
        behind = attach_projection(self._behind_report())["projection"]["accounts_behind"]
        self.assertEqual(["Behind Co"], [item["account_name"] for item in behind])
        self.assertEqual("behind", behind[0]["verdict"])

    def test_attachment_is_idempotent(self):
        report = attach_projection(self._behind_report())
        first = (
            dict(report["projection"]),
            dict(report["metrics"]),
            dict(report["accounts"][0]["projection"]),
        )
        attach_projection(report)
        self.assertEqual(first[0], report["projection"])
        self.assertEqual(first[1], report["metrics"])
        self.assertEqual(first[2], report["accounts"][0]["projection"])

    def test_reported_hours_are_never_touched(self):
        report = self._behind_report()
        snapshot = lambda: [
            {key: value for key, value in account.items() if key.endswith("_hours")}
            for account in report["accounts"]
        ]
        before = snapshot()
        attach_projection(report)
        self.assertEqual(before, snapshot())

    def test_projection_is_anchored_to_the_report_as_of_not_today(self):
        report = attach_projection(self._behind_report())
        self.assertEqual(AS_OF.isoformat(), report["projection"]["as_of"])
        self.assertEqual(AS_OF.isoformat(), report["accounts"][0]["projection"]["as_of"])

    def test_a_report_with_no_accounts_still_produces_totals(self):
        report = attach_projection(_report([]))
        self.assertEqual(0.0, report["metrics"]["projection_status_quo_loss_hours"])
        self.assertEqual([], report["projection"]["accounts_behind"])


class ScenarioResponseTests(unittest.TestCase):
    def test_scenario_uses_the_caller_inputs(self):
        report = _report([_account([_package(sold=60.0, expiration="2026-11-30")],
                                   _entries(*[(day, 5.0) for day in range(0, 56, 7)]))])
        result = scenario_response(report, account_id="001A", capacity_weekly_hours=1.0,
                                   target_date=date(2026, 10, 1))
        ids = {item["id"] for item in result["projection"]["scenarios"]}
        self.assertEqual({"status_quo", "land_at_zero", "capacity", "hit_target_date"}, ids)
        self.assertEqual("Acme", result["account_name"])

    def test_unknown_account_returns_none_for_the_caller_to_reject(self):
        self.assertIsNone(scenario_response(_report([]), account_id="nope"))


class PortfolioPlanTests(unittest.TestCase):
    """A portfolio has one shared calendar, not one calendar per client."""

    def _two_clients(self):
        # 20h due in ~5 weeks, then 100h due in ~26 weeks.
        return _report([
            _account([_package("006A:1", sold=20.0, expiration="2026-09-16")],
                     _entries(*[(day, 4.0) for day in range(0, 56, 7)]),
                     account_id="001A", name="Early Co"),
            _account([_package("006B:1", sold=100.0, expiration="2027-02-13")],
                     _entries(*[(day, 4.0) for day in range(0, 56, 7)]),
                     account_id="001B", name="Late Co"),
        ])

    def test_pooled_requirement_is_lower_than_the_sum_of_account_rates(self):
        # Summing per-account rates assumes two people working in parallel. One
        # person's week is freed by the early deadline, so the real requirement
        # is lower, and reporting the sum overstates the work.
        report = attach_projection(self._two_clients())
        portfolio = report["projection"]["portfolio"]
        self.assertLess(portfolio["required_weekly_hours"], portfolio["independent_required_weekly_hours"])

    def test_the_pooled_required_rate_actually_clears_every_client(self):
        report = attach_projection(self._two_clients())
        portfolio = report["projection"]["portfolio"]
        pooled = portfolio_packages(report["accounts"], AS_OF)
        horizon = max(item["end"] for item in pooled)
        run = simulate(pooled, AS_OF, portfolio["required_weekly_hours"], horizon)
        self.assertTrue(run["lands_at_zero"])

    def test_packages_from_different_accounts_never_share_a_balance(self):
        # Both accounts carry the same opportunity-derived package ID; a naive
        # pool would merge them and silently halve the portfolio.
        report = _report([
            _account([_package("006SAME:1", sold=10.0)], account_id="001A", name="A"),
            _account([_package("006SAME:1", sold=10.0)], account_id="001B", name="B"),
        ])
        pooled = portfolio_packages(report["accounts"], AS_OF)
        self.assertEqual(2, len(pooled))
        self.assertEqual(2, len({item["id"] for item in pooled}))
        self.assertEqual(20.0, sum(item["remaining_hours"] for item in pooled))

    def test_reordering_the_same_effort_reduces_the_loss(self):
        # Identical total pace, spent earliest-deadline-first, must never lose
        # more than eight accounts each burning their own pace in isolation.
        report = attach_projection(self._two_clients())
        reallocation = report["projection"]["portfolio"]["reallocation"]
        self.assertTrue(reallocation["available"])
        self.assertLessEqual(reallocation["pooled_loss_hours"], reallocation["independent_loss_hours"])
        self.assertGreaterEqual(reallocation["savings_hours"], 0.0)

    def test_accounts_without_a_pace_are_excluded_from_the_savings_comparison(self):
        # A no-signal account has no rate to contribute and no measured loss to
        # compare against, so crediting the pool with its hours would be fiction.
        report = attach_projection(_report([
            _account([_package("006A:1", sold=20.0)], _entries(*[(day, 4.0) for day in range(0, 56, 7)]),
                     account_id="001A", name="Active Co"),
            _account([_package("006B:1", sold=50.0)], [], account_id="001B", name="Silent Co"),
        ]))
        portfolio = report["projection"]["portfolio"]
        self.assertEqual(1, portfolio["reallocation"]["accounts_compared"])
        self.assertEqual(1, portfolio["accounts_without_pace"])
        self.assertEqual(1, portfolio["accounts_with_pace"])

    def test_cliffs_accumulate_and_expose_the_binding_deadline(self):
        report = attach_projection(self._two_clients())
        portfolio = report["projection"]["portfolio"]
        cliffs = portfolio["cliffs"]
        self.assertEqual(["2026-09-16", "2027-02-13"], [item["expiration_date"] for item in cliffs])
        self.assertEqual([20.0, 120.0], [item["cumulative_hours"] for item in cliffs])
        hardest = max(cliffs, key=lambda item: item["required_weekly_hours_to_here"])
        self.assertEqual(portfolio["binding_deadline"]["expiration_date"], hardest["expiration_date"])

    def test_triage_names_who_starves_at_a_constrained_capacity(self):
        report = attach_projection(self._two_clients())
        portfolio = project_portfolio(report, AS_OF, capacity_weekly_hours=1.0)
        self.assertEqual("capacity", portfolio["triage_basis"])
        states = {row["account_name"]: row["state"] for row in portfolio["triage"]}
        self.assertIn(states["Early Co"], {"partly_served", "starved"})
        # Worst loss first: the triage list is a queue, not a directory.
        losses = [row["expiring_unused_hours"] for row in portfolio["triage"]]
        self.assertEqual(losses, sorted(losses, reverse=True))

    def test_every_hour_is_attributed_to_exactly_one_outcome(self):
        report = attach_projection(self._two_clients())
        for scenario in report["projection"]["portfolio"]["scenarios"]:
            with self.subTest(scenario=scenario["id"]):
                for row in scenario["by_package"]:
                    parts = row["delivered_hours"] + row["expiring_unused_hours"] + row["unburned_hours"]
                    self.assertAlmostEqual(row["starting_hours"], parts, places=2)

    def test_completion_outlook_is_volume_eta_and_keeps_expiry_loss_visible(self):
        report = attach_projection(self._two_clients())
        outlook = report["projection"]["completion_outlook"]
        status_quo = _scenario(report["projection"]["portfolio"], "status_quo")
        self.assertEqual("2026-11-25", outlook["expected_completion_date"])
        self.assertEqual(15.0, outlook["weeks_to_clear"])
        self.assertEqual(status_quo["expiring_unused_hours"], outlook["hours_expiring_before_completion"])
        self.assertFalse(outlook["misses_final_deadline"])

    def test_completion_outlook_does_not_invent_an_eta_without_observed_pace(self):
        report = attach_projection(_report([
            _account([_package(sold=10.0)], [], account_id="001A", name="Silent Co"),
        ]))
        outlook = report["projection"]["completion_outlook"]
        self.assertEqual("no_observed_pace", outlook["reason"])
        self.assertIsNone(outlook["expected_completion_date"])
        self.assertIsNone(outlook["weeks_to_clear"])

    def test_portfolio_metrics_sit_beside_the_per_account_totals(self):
        report = attach_projection(self._two_clients())
        metrics = report["metrics"]
        self.assertEqual(
            report["projection"]["portfolio"]["required_weekly_hours"],
            metrics["projection_portfolio_required_weekly_hours"],
        )
        # The summed figure is retained: a reader who adds the account column
        # must be able to find their own number.
        self.assertEqual(
            report["projection"]["portfolio"]["independent_required_weekly_hours"],
            metrics["projection_required_weekly_hours"],
        )
        self.assertEqual(
            report["projection"]["completion_outlook"]["expected_completion_date"],
            metrics["projection_completion_date"],
        )

    def test_an_empty_portfolio_degrades_to_nothing_to_burn(self):
        portfolio = project_portfolio(_report([]), AS_OF)
        self.assertEqual("nothing_to_burn", portfolio["verdict"])
        self.assertIsNone(portfolio["required_weekly_hours"])
        self.assertEqual([], portfolio["cliffs"])

    def test_portfolio_scenario_response_accepts_caller_inputs(self):
        result = portfolio_scenario_response(self._two_clients(), capacity_weekly_hours=2.0,
                                             target_date=date(2026, 10, 1))
        ids = {item["id"] for item in result["portfolio"]["scenarios"]}
        self.assertEqual({"status_quo", "land_at_zero", "capacity", "hit_target_date"}, ids)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
