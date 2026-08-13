"""Delivery mix: who actually delivers the hours."""

from __future__ import annotations

import unittest
from datetime import date, timedelta

from hours_recon.delivery import (
    ACTIVE_WINDOW_DAYS,
    account_delivery,
    attach_delivery,
    build_delivery,
    display_name,
)

AS_OF = date(2026, 8, 13)
ME = "nick.figura@glean.com"


def _entry(hours, email, *, days_ago=7, excluded=False, signals=None, minutes=None):
    entry = {
        "id": f"T{days_ago}{email}{hours}", "date": (AS_OF - timedelta(days=days_ago)).isoformat(),
        "user_email": email, "billable": True, "excluded": excluded,
        "quality_signals": list(signals or []),
    }
    if minutes is not None:
        entry["minutes"] = minutes
    else:
        entry["hours"] = hours
    return entry


def _account(entries, *, account_id="001A", name="Acme", billed=None):
    total = sum(float(e.get("hours") or (e.get("minutes") or 0) / 60.0) for e in entries)
    return {"id": account_id, "name": name, "entries": entries,
            "billed_hours": total if billed is None else billed}


def _report(accounts, *, required=None):
    report = {
        "meta": {"as_of": AS_OF.isoformat(), "requester": {"email": ME}},
        "accounts": accounts, "metrics": {},
    }
    if required is not None:
        report["projection"] = {"portfolio": {"required_weekly_hours": required}}
    return report


class DisplayNameTests(unittest.TestCase):
    def test_a_name_is_derived_from_the_email(self):
        # Rocketlane returns user_name: null on every entry in this portfolio.
        self.assertEqual("Nick Figura", display_name(ME))
        self.assertEqual("Awaneendra Tiwari", display_name("awaneendra.tiwari@glean.com"))

    def test_underscores_and_single_names_are_handled(self):
        self.assertEqual("Jane Doe", display_name("jane_doe@x.com"))
        self.assertEqual("Support", display_name("support@x.com"))

    def test_an_empty_email_does_not_crash(self):
        self.assertEqual("Unknown", display_name(""))
        self.assertEqual("Unknown", display_name(None))


class AccountDeliveryTests(unittest.TestCase):
    def test_hours_are_attributed_per_person(self):
        result = account_delivery(
            _account([_entry(3.0, ME), _entry(5.0, "sa@glean.com")]),
            as_of=AS_OF, self_email=ME,
        )
        self.assertEqual(8.0, result["total_hours"])
        self.assertEqual("Sa", result["primary_deliverer"])
        self.assertEqual(3.0, result["self_hours"])
        self.assertEqual(5.0, result["brokered_hours"])
        self.assertEqual(37.5, result["self_share_pct"])

    def test_people_are_ranked_by_hours(self):
        result = account_delivery(
            _account([_entry(1.0, "a@x.com"), _entry(9.0, "b@x.com"), _entry(5.0, "c@x.com")]),
            as_of=AS_OF, self_email=ME,
        )
        self.assertEqual([9.0, 5.0, 1.0], [p["hours"] for p in result["people"]])

    def test_an_account_with_no_aiom_hours_is_flagged(self):
        # The distinguishing signal: an at-risk account nobody on the AIOM side
        # has touched has never been worked, it is not merely behind pace.
        result = account_delivery(_account([_entry(4.0, "sa@glean.com")]), as_of=AS_OF, self_email=ME)
        self.assertTrue(result["no_self_delivery"])

    def test_an_account_with_aiom_hours_is_not_flagged(self):
        result = account_delivery(_account([_entry(0.5, ME)]), as_of=AS_OF, self_email=ME)
        self.assertFalse(result["no_self_delivery"])

    def test_an_untouched_account_is_not_flagged_as_missing_aiom_time(self):
        # No delivery at all is reported as unavailable, not as an AIOM gap.
        result = account_delivery(_account([]), as_of=AS_OF, self_email=ME)
        self.assertFalse(result["available"])
        self.assertFalse(result["no_self_delivery"])

    def test_recency_decides_who_is_active(self):
        result = account_delivery(
            _account([_entry(1.0, "fresh@x.com", days_ago=10),
                      _entry(1.0, "stale@x.com", days_ago=ACTIVE_WINDOW_DAYS + 30)]),
            as_of=AS_OF, self_email=ME,
        )
        by_email = {p["email"]: p for p in result["people"]}
        self.assertTrue(by_email["fresh@x.com"]["active"])
        self.assertFalse(by_email["stale@x.com"]["active"])
        self.assertEqual(10, by_email["fresh@x.com"]["days_since_last"])

    def test_recent_hours_count_only_the_active_window(self):
        result = account_delivery(
            _account([_entry(2.0, "x@x.com", days_ago=5),
                      _entry(3.0, "x@x.com", days_ago=ACTIVE_WINDOW_DAYS + 5)]),
            as_of=AS_OF, self_email=ME,
        )
        person = result["people"][0]
        self.assertEqual(5.0, person["hours"])
        self.assertEqual(2.0, person["recent_hours"])

    def test_a_missing_email_is_grouped_not_dropped(self):
        result = account_delivery(_account([_entry(2.0, None)]), as_of=AS_OF, self_email=ME)
        self.assertEqual(2.0, result["total_hours"])
        self.assertEqual("(unknown)", result["people"][0]["email"])

    def test_email_casing_does_not_split_a_person(self):
        result = account_delivery(
            _account([_entry(1.0, "Nick.Figura@Glean.com"), _entry(2.0, ME)]),
            as_of=AS_OF, self_email=ME,
        )
        self.assertEqual(1, result["distinct_people"])
        self.assertEqual(3.0, result["self_hours"])

    def test_minutes_are_used_when_hours_are_absent(self):
        result = account_delivery(_account([_entry(None, ME, minutes=45.0)]), as_of=AS_OF, self_email=ME)
        self.assertEqual(0.75, result["total_hours"])

    def test_quality_caveats_are_reported_not_filtered(self):
        # Attribution must use the reconciler's basis, so doubtful hours are
        # surfaced rather than silently removed.
        result = account_delivery(
            _account([_entry(2.0, ME, excluded=True), _entry(1.0, ME, signals=["orphan_project"]),
                      _entry(3.0, ME)]),
            as_of=AS_OF, self_email=ME,
        )
        self.assertEqual(6.0, result["total_hours"])
        self.assertEqual(2.0, result["excluded_hours"])
        self.assertEqual(1.0, result["flagged_hours"])


class PortfolioDeliveryTests(unittest.TestCase):
    def _built(self, required=8.0):
        return build_delivery(_report([
            _account([_entry(2.0, ME), _entry(6.0, "sa@glean.com")], account_id="001A", name="A"),
            _account([_entry(2.0, ME), _entry(10.0, "other@glean.com")], account_id="001B", name="B"),
        ], required=required))

    def test_the_mix_is_pooled_across_accounts(self):
        result = self._built()
        self.assertEqual(20.0, result["total_hours"])
        self.assertEqual(4.0, result["self_hours"])
        self.assertEqual(20.0, result["self_share_pct"])
        self.assertEqual(16.0, result["brokered_hours"])
        self.assertEqual(3, result["distinct_people"])

    def test_a_persons_accounts_are_listed(self):
        person = next(p for p in self._built()["people"] if p["email"] == ME)
        self.assertEqual(2, person["account_count"])
        self.assertEqual(["A", "B"], sorted(a["account_name"] for a in person["accounts"]))

    def test_the_requirement_belongs_to_the_currently_assigned_aiom(self):
        result = self._built(required=8.0)
        # The old 1.6h historical-share calculation remains available for audit,
        # but the headline must not turn the other 6.4h into someone else's job.
        self.assertEqual(1.6, result["implied_self_weekly_hours"])
        self.assertIn("assigned AIOM", result["headline"])
        self.assertIn("own the current 8h/week requirement", result["headline"])
        self.assertNotIn("brokering", result["headline"])

    def test_the_historical_mix_is_context_not_future_ownership(self):
        basis = self._built()["implied_basis"]
        self.assertIn("Historical mix only", basis)
        self.assertIn("not future owners", basis)
        self.assertIn("assigned AIOM owns", basis)

    def test_no_requirement_means_no_implied_share(self):
        result = build_delivery(_report([_account([_entry(1.0, ME)])]))
        self.assertIsNone(result["implied_self_weekly_hours"])

    def test_an_empty_portfolio_is_survivable(self):
        result = build_delivery(_report([]))
        self.assertFalse(result["available"])
        self.assertEqual(0.0, result["total_hours"])
        self.assertIn("No delivered hours", result["headline"])

    def test_the_requester_is_taken_from_the_report_when_not_supplied(self):
        self.assertEqual(ME, build_delivery(_report([_account([_entry(1.0, ME)])]))["self_email"])

    def test_an_explicit_self_email_overrides_the_report(self):
        result = build_delivery(_report([_account([_entry(1.0, "someone@glean.com")])]),
                                self_email="someone@glean.com")
        self.assertEqual(1.0, result["self_hours"])


class AttachTests(unittest.TestCase):
    def _report(self):
        return _report([
            _account([_entry(3.0, ME), _entry(1.0, "sa@glean.com")], account_id="001A", name="A"),
            _account([_entry(5.0, "sa@glean.com")], account_id="001B", name="B"),
            _account([], account_id="001C", name="C"),
        ], required=6.0)

    def test_attaching_adds_pooled_and_per_account_views(self):
        report = attach_delivery(self._report())
        self.assertTrue(report["delivery"]["available"])
        self.assertEqual(4.0, report["accounts"][0]["delivery"]["total_hours"])
        self.assertFalse(report["accounts"][2]["delivery"]["available"])

    def test_attaching_counts_accounts_with_no_aiom_time(self):
        report = attach_delivery(self._report())
        self.assertEqual(1, report["metrics"]["delivery_accounts_without_self_hours"])

    def test_attaching_publishes_metrics(self):
        metrics = attach_delivery(self._report())["metrics"]
        self.assertEqual(2, metrics["delivery_distinct_people"])
        self.assertEqual(33.3, metrics["delivery_self_share_pct"])
        self.assertEqual(2.0, metrics["delivery_implied_self_weekly_hours"])

    def test_attribution_reconciles_with_the_reported_billed_hours(self):
        # The invariant that catches a filter or ordering regression: if the
        # panel disagrees with the headline, one of them is lying.
        report = attach_delivery(self._report())
        for account in report["accounts"]:
            delivery = account["delivery"]
            if not delivery["available"]:
                continue
            self.assertAlmostEqual(account["billed_hours"], delivery["total_hours"], places=2,
                                   msg=f"{account['name']} attribution does not match billed hours")
        self.assertAlmostEqual(
            sum(a["billed_hours"] for a in report["accounts"]),
            report["delivery"]["total_hours"], places=2,
        )

    def test_attaching_is_idempotent(self):
        once = attach_delivery(self._report())
        twice = attach_delivery(attach_delivery(self._report()))
        self.assertEqual(once["delivery"], twice["delivery"])
        self.assertEqual(once["metrics"], twice["metrics"])

    def test_attaching_never_touches_reconciled_hours(self):
        report = self._report()
        report["accounts"][0]["remaining_hours"] = 12.0
        report["metrics"]["billed_hours"] = 9.0
        attach_delivery(report)
        self.assertEqual(12.0, report["accounts"][0]["remaining_hours"])
        self.assertEqual(9.0, report["metrics"]["billed_hours"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
