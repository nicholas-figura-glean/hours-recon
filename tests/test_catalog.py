"""Adoption OS catalog: what the remaining hours are supposed to buy."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from hours_recon.catalog import (
    analyze_account,
    attach_catalog,
    load_catalog,
    select_template,
)

ROOT = Path(__file__).resolve().parent.parent
CATALOG = load_catalog()


def _entry(hours, category, *, billable=True, excluded=False):
    return {"id": "T1", "date": "2026-08-01", "hours": hours, "category": category,
            "billable": billable, "excluded": excluded}


def _account(sold, remaining, entries=None, *, account_id="001A", name="Acme", packages=None):
    return {
        "id": account_id, "name": name, "entries": entries or [],
        "packages": packages if packages is not None else [
            {"id": "006A:1", "sold_hours": sold, "remaining_hours": remaining},
        ],
    }


class ConfigTests(unittest.TestCase):
    def test_the_shipped_catalog_loads_and_validates(self):
        self.assertTrue(CATALOG)
        self.assertEqual([20, 50, 100, 200], [t["package_hours"] for t in CATALOG["templates"]])

    def test_published_allocations_total_their_package_size(self):
        # A template whose parts do not sum to the package is a transcription
        # error, and would quietly mis-state every gap computed from it.
        for template in CATALOG["templates"]:
            total = sum(template["allocations"].values())
            if template["package_hours"] == 20:
                # The source slide prints "<1 hr" for the first phase; the other
                # printed lines already total 20. Documented in the config.
                self.assertAlmostEqual(20.5, total, places=2)
                continue
            self.assertAlmostEqual(float(template["package_hours"]), total, places=2,
                                   msg=f"{template['package_hours']}h template does not sum")

    def test_every_template_allocates_sa_work_nothing(self):
        # SA technical work consumes package hours but is not AIOM motion.
        for template in CATALOG["templates"]:
            self.assertEqual(0.0, template["allocations"]["sa_technical"])

    def test_the_catalog_records_where_its_numbers_came_from(self):
        provenance = CATALOG["provenance"]
        self.assertIn("presentation", provenance["hour_allocations"]["url"])
        self.assertEqual("local judgement", provenance["category_phase_map"]["source"])

    def test_a_catalog_with_an_unknown_phase_is_rejected(self):
        broken = json.loads(json.dumps(CATALOG))
        broken["templates"][0]["allocations"]["invented_phase"] = 5.0
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_catalog(path)

    def test_a_mapping_to_an_unknown_phase_is_rejected(self):
        broken = json.loads(json.dumps(CATALOG))
        broken["category_phase_map"]["AIOM-Whatever"] = "not_a_phase"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_catalog(path)


class TemplateSelectionTests(unittest.TestCase):
    def test_published_sizes_are_used_verbatim(self):
        for hours in (20, 50, 100, 200):
            template = select_template(CATALOG, hours)
            self.assertEqual("published", template["basis"])
            self.assertEqual(1.0, template["scale_factor"])

    def test_an_unpublished_size_is_scaled_and_flagged(self):
        # Strategic is 300 hours and the deck stops at 200, so the shape is
        # scaled rather than invented - and says so.
        template = select_template(CATALOG, 300)
        self.assertEqual("scaled", template["basis"])
        self.assertEqual(200.0, template["scaled_from_package_hours"])
        self.assertEqual(1.5, template["scale_factor"])
        self.assertAlmostEqual(115.5, template["allocations"]["expand_stickiness"], places=2)

    def test_selection_keys_off_hours_not_a_tier_label(self):
        # A real package carried the tier string "2E+1 hours" from a mangled
        # spreadsheet export. Sold hours are trustworthy; tier text is not.
        self.assertEqual(20, select_template(CATALOG, 20)["package_hours"])

    def test_no_hours_means_no_template(self):
        self.assertIsNone(select_template(CATALOG, 0))
        self.assertIsNone(select_template(CATALOG, -5))


class AnalysisTests(unittest.TestCase):
    def test_delivered_time_lands_in_its_mapped_phase(self):
        account = _account(50, 40, [
            _entry(2.0, "AIOM-Account Planning"),
            _entry(3.0, "AIOM-Agent Building"),
            _entry(4.0, "AIOM-Client Account Meetings"),
        ])
        phases = {row["phase_id"]: row for row in analyze_account(account, catalog=CATALOG)["phases"]}
        self.assertEqual(2.0, phases["prep_strategy_planning"]["delivered_hours"])
        self.assertEqual(3.0, phases["awareness_readiness"]["delivered_hours"])
        self.assertEqual(4.0, phases["meetings_ad_hoc"]["delivered_hours"])

    def test_gaps_and_overspend_are_reported_separately(self):
        # 8 hours of meetings against a 4-hour budget is an overspend, not a
        # negative gap; conflating them hides where the time actually went.
        account = _account(50, 20, [_entry(8.0, "AIOM-Client Account Meetings")])
        row = next(r for r in analyze_account(account, catalog=CATALOG)["phases"]
                   if r["phase_id"] == "meetings_ad_hoc")
        self.assertEqual(0.0, row["gap_hours"])
        self.assertEqual(4.0, row["overspend_hours"])

    def test_sa_work_is_reported_outside_the_template(self):
        account = _account(50, 20, [_entry(6.0, "SA-Technical Escalation (Billable)")])
        result = analyze_account(account, catalog=CATALOG)
        self.assertEqual(6.0, result["off_template_hours"])
        self.assertEqual(["SA Technical Work"], [p["phase"] for p in result["off_template_phases"]])
        # It must not be credited to any AIOM phase.
        self.assertEqual(0.0, result["delivered_in_template_hours"])

    def test_attribution_uses_the_same_basis_as_the_reported_hours(self):
        # `excluded` is a governance annotation that does not reduce billed_hours,
        # and it is attached later in the pipeline than this module runs. Filtering
        # on it made the phase totals disagree with the headline by the excluded
        # amount, which is exactly the bug this pins.
        account = _account(50, 20, [
            _entry(5.0, "AIOM-Agent Building", excluded=True),
            _entry(5.0, "AIOM-Agent Building", billable=False),
            _entry(2.0, "AIOM-Agent Building"),
        ])
        result = analyze_account(account, catalog=CATALOG)
        row = next(r for r in result["phases"] if r["phase_id"] == "awareness_readiness")
        self.assertEqual(12.0, row["delivered_hours"])
        # The doubtful portion is reported rather than silently dropped.
        self.assertEqual(5.0, result["excluded_hours"])

    def test_delivered_plus_unmapped_equals_the_entry_total(self):
        # The conservation check that catches a mapping or filter regression:
        # every counted hour must land in a phase or be reported as unmapped.
        account = _account(50, 20, [
            _entry(2.0, "AIOM-Agent Building"),
            _entry(3.0, "SA-Technical Escalation (Billable)"),
            _entry(1.5, "Totally unknown category"),
            _entry(1.0, "AIOM-Client Account Meetings", excluded=True),
        ])
        result = analyze_account(account, catalog=CATALOG)
        attributed = sum(r["delivered_hours"] for r in result["phases"]) + result["unmapped_hours"]
        self.assertAlmostEqual(7.5, attributed, places=2)

    def test_an_unmapped_category_is_reported_not_hidden(self):
        account = _account(50, 20, [_entry(3.5, "Some brand new category")])
        result = analyze_account(account, catalog=CATALOG)
        self.assertEqual(3.5, result["unmapped_hours"])
        self.assertEqual("Some brand new category", result["unmapped_categories"][0]["category"])
        # And it is not silently credited to a phase.
        self.assertEqual(0.0, sum(r["delivered_hours"] for r in result["phases"]))

    def test_remaining_hours_fill_the_earliest_unserved_phase_first(self):
        # Adoption OS is sequential: workshops before a success plan is theatre.
        account = _account(50, 10, [])
        plan = analyze_account(account, catalog=CATALOG)["plan"]
        self.assertEqual("prep_strategy_planning", plan["sessions"][0]["phase_id"])
        self.assertEqual("awareness_readiness", plan["sessions"][1]["phase_id"])
        self.assertEqual(10.0, plan["planned_hours"])

    def test_the_plan_never_exceeds_the_remaining_hours(self):
        account = _account(200, 12, [])
        plan = analyze_account(account, catalog=CATALOG)["plan"]
        self.assertEqual(12.0, plan["planned_hours"])
        self.assertEqual(0.0, plan["surplus_hours"])
        self.assertGreater(plan["unfunded_gap_hours"], 0)

    def test_hours_beyond_the_recommended_shape_are_surplus(self):
        # A fully-served account with hours left should not have them padded
        # onto the last phase as if more were recommended. The 20h shape is used
        # because it recommends nothing for Scale & Sustain, so it can be met.
        entries = [
            _entry(0.5, "AIOM-Account Planning"),
            _entry(8.0, "AIOM-Agent Building"),
            _entry(10.0, "zDEP - AIOM-End-user Support/Enablement via Slack Channel"),
            _entry(2.0, "AIOM-Client Account Meetings"),
        ]
        plan = analyze_account(_account(20, 5, entries), catalog=CATALOG)["plan"]
        self.assertEqual([], plan["sessions"])
        self.assertEqual(5.0, plan["surplus_hours"])
        self.assertEqual(0.0, plan["template_gap_hours"])

    def test_minutes_are_used_when_hours_are_absent(self):
        account = _account(50, 20, [{"id": "T9", "date": "2026-08-01", "minutes": 90.0,
                                    "category": "AIOM-Agent Building", "billable": True}])
        row = next(r for r in analyze_account(account, catalog=CATALOG)["phases"]
                   if r["phase_id"] == "awareness_readiness")
        self.assertEqual(1.5, row["delivered_hours"])

    def test_no_current_category_maps_to_scale_and_sustain(self):
        # Documenting a real limitation rather than pretending coverage: none of
        # the Rocketlane categories in use describe COE workshops, incentives,
        # onsites, or celebrations, so that phase can only ever show a gap.
        # If such work is logged under a training or meeting category it will be
        # attributed there instead, and this test should be updated deliberately.
        self.assertNotIn("scale_sustain", set(CATALOG["category_phase_map"].values()))

    def test_a_phase_already_met_is_not_offered_again(self):
        account = _account(50, 40, [_entry(3.0, "AIOM-Account Planning")])
        plan = analyze_account(account, catalog=CATALOG)["plan"]
        self.assertNotIn("prep_strategy_planning", [s["phase_id"] for s in plan["sessions"]])

    def test_the_plan_carries_the_named_activities(self):
        account = _account(50, 40, [])
        session = analyze_account(account, catalog=CATALOG)["plan"]["sessions"][0]
        self.assertIn("Adoption Strategy Session", session["activities"])

    def test_an_account_with_no_packages_reports_why(self):
        result = analyze_account(_account(0, 0, packages=[]), catalog=CATALOG)
        self.assertFalse(result["available"])
        self.assertEqual("no_package_hours", result["reason"])

    def test_a_multi_package_account_is_flagged(self):
        account = _account(0, 0, packages=[
            {"id": "006A:1", "sold_hours": 20, "remaining_hours": 10},
            {"id": "006A:2", "sold_hours": 50, "remaining_hours": 50},
        ])
        result = analyze_account(account, catalog=CATALOG)
        self.assertEqual(70.0, result["sold_hours"])
        self.assertTrue(result["template"]["multi_package"])
        self.assertEqual("scaled", result["template"]["basis"])

    def test_a_spent_account_says_there_is_nothing_to_spend(self):
        result = analyze_account(_account(20, 0, [_entry(20.0, "AIOM-Agent Building")]), catalog=CATALOG)
        self.assertEqual([], result["plan"]["sessions"])
        self.assertIn("No hours left", result["headline"])


class AttachTests(unittest.TestCase):
    def _report(self):
        return {
            "meta": {"as_of": "2026-08-13"},
            "accounts": [
                _account(50, 40, [_entry(3.0, "AIOM-Client Account Meetings")], account_id="001A", name="A"),
                _account(20, 10, [_entry(1.0, "SA-Technical Escalation (Billable)")], account_id="001B", name="B"),
                _account(0, 0, packages=[], account_id="001C", name="C"),
            ],
            "metrics": {},
        }

    def test_attaching_adds_per_account_and_pooled_views(self):
        report = attach_catalog(self._report())
        self.assertTrue(report["accounts"][0]["catalog"]["available"])
        self.assertFalse(report["accounts"][2]["catalog"]["available"])
        self.assertEqual(2, report["catalog"]["accounts_analyzed"])

    def test_pooled_phase_totals_are_the_sum_of_the_accounts(self):
        report = attach_catalog(self._report())
        pooled = {row["phase_id"]: row for row in report["catalog"]["phases"]}
        self.assertEqual(3.0, pooled["meetings_ad_hoc"]["delivered_hours"])
        self.assertEqual(1.0, pooled["sa_technical"]["delivered_hours"])
        # 4h (50h template) + 2h (20h template)
        self.assertEqual(6.0, pooled["meetings_ad_hoc"]["recommended_hours"])

    def test_attaching_is_idempotent(self):
        once = attach_catalog(self._report())
        twice = attach_catalog(attach_catalog(self._report()))
        self.assertEqual(once["catalog"], twice["catalog"])
        self.assertEqual(once["metrics"], twice["metrics"])

    def test_attaching_publishes_metrics(self):
        metrics = attach_catalog(self._report())["metrics"]
        self.assertIn("catalog_template_gap_hours", metrics)
        self.assertEqual(1.0, metrics["catalog_off_template_hours"])

    def test_attaching_never_touches_reconciled_hours(self):
        # The catalog is advisory. If it can move a reported total, it is a bug.
        report = self._report()
        report["accounts"][0]["remaining_hours"] = 40.0
        report["accounts"][0]["sold_hours"] = 50.0
        report["metrics"]["remaining_hours"] = 50.0
        attach_catalog(report)
        self.assertEqual(40.0, report["accounts"][0]["remaining_hours"])
        self.assertEqual(50.0, report["accounts"][0]["sold_hours"])
        self.assertEqual(50.0, report["metrics"]["remaining_hours"])

    def test_an_empty_report_is_survivable(self):
        report = attach_catalog({"accounts": [], "metrics": {}})
        self.assertFalse(report["catalog"]["available"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class MixGuardrailTests(unittest.TestCase):
    """The guardrail on the burn-down: hours landed is not hours well spent."""

    def test_the_split_separates_programme_overhead_and_outside_work(self):
        account = _account(50, 20, [
            _entry(6.0, "AIOM-Agent Building"),
            _entry(4.0, "AIOM-Client Account Meetings"),
            _entry(3.0, "SA-Technical Escalation (Billable)"),
        ])
        mix = analyze_account(account, catalog=CATALOG)["mix"]
        self.assertEqual(13.0, mix["attributed_hours"])
        self.assertEqual(6.0, mix["programme_hours"])
        self.assertEqual(4.0, mix["overhead_hours"])
        self.assertEqual(3.0, mix["external_hours"])

    def test_overhead_is_judged_against_the_templates_own_budget(self):
        # Not against an opinion: the scoping deck allocates 4 of a 50-hour
        # package to meetings and ad hoc support.
        account = _account(50, 20, [_entry(10.0, "AIOM-Client Account Meetings")])
        mix = analyze_account(account, catalog=CATALOG)["mix"]
        self.assertEqual(100.0, mix["overhead_share_pct"])
        self.assertEqual(8.0, mix["recommended_overhead_share_pct"])
        self.assertTrue(mix["over_budget"])
        self.assertEqual(12.5, mix["overhead_ratio"])

    def test_spending_inside_the_budget_is_not_flagged(self):
        account = _account(50, 20, [
            _entry(20.0, "AIOM-Agent Building"),
            _entry(1.0, "AIOM-Client Account Meetings"),
        ])
        mix = analyze_account(account, catalog=CATALOG)["mix"]
        self.assertFalse(mix["over_budget"])

    def test_no_delivery_yields_no_ratio_rather_than_a_divide_by_zero(self):
        mix = analyze_account(_account(50, 50, []), catalog=CATALOG)["mix"]
        self.assertEqual(0.0, mix["attributed_hours"])
        self.assertIsNone(mix["overhead_ratio"])
        self.assertFalse(mix["over_budget"])

    def test_the_split_covers_every_attributed_hour(self):
        account = _account(50, 20, [
            _entry(2.0, "AIOM-Account Planning"),
            _entry(3.0, "AIOM-Agent Advisory"),
            _entry(4.0, "AIOM-Client Account Meetings"),
            _entry(5.0, "SA-Custom Connector Development (Billable)"),
        ])
        mix = analyze_account(account, catalog=CATALOG)["mix"]
        self.assertAlmostEqual(
            mix["attributed_hours"],
            mix["programme_hours"] + mix["overhead_hours"] + mix["external_hours"], places=2,
        )

    def test_the_pooled_split_is_attached_with_metrics(self):
        report = attach_catalog({
            "meta": {"as_of": "2026-08-13"},
            "accounts": [
                _account(50, 20, [_entry(4.0, "AIOM-Client Account Meetings")], account_id="001A", name="A"),
                _account(20, 10, [_entry(6.0, "AIOM-Agent Building")], account_id="001B", name="B"),
            ],
            "metrics": {},
        })
        self.assertEqual(4.0, report["catalog"]["mix"]["overhead_hours"])
        self.assertEqual(6.0, report["catalog"]["mix"]["programme_hours"])
        self.assertIn("catalog_overhead_share_pct", report["metrics"])
        self.assertIn("catalog_recommended_overhead_share_pct", report["metrics"])
