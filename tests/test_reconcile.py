from __future__ import annotations

import copy
import json
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from hours_recon.inference import infer_packages, infer_text
from hours_recon.matching import (
    account_search_queries,
    leading_name_token,
    match_projects,
    match_projects_with_evidence,
    normalize_name,
)
from hours_recon.reconcile import package_risk, reconcile

PACKAGE_CONFIG = {
    "outcome_tiers": {"starter": 20, "standard": 50, "select": 100, "advanced": 200, "strategic": 300},
    "outcome_list_prices": {"10000": 20, "25000": 50, "50000": 100, "100000": 200, "150000": 300},
    "growth_hours": [20, 50, 100, 300],
    "overrides": {"opportunities": {}, "line_items": {}, "product_names": {}},
}


def sources(opportunities, entries, projects=None):
    sf = {
        "requester": {"id": "U1", "name": "Alex AIOM", "email": "alex@example.com"},
        "accounts": [{"id": "A1", "name": "Acme, Inc."}],
        "opportunities": opportunities,
    }
    rl = {
        "projects": projects or [{"id": "P1", "name": "Acme Project", "customer_name": "Acme"}],
        "entries": entries,
    }
    return sf, rl


class InferenceTests(unittest.TestCase):
    def test_outcome_tier_and_quantity(self):
        opportunity = {
            "id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Acme outcomes",
            "close_date": "2026-01-01", "line_items": [{"id": "L1", "name": "AI Outcomes - Standard", "quantity": 2, "list_price": 25000}],
        }
        packages, exceptions = infer_packages(opportunity, PACKAGE_CONFIG)
        self.assertEqual([], exceptions)
        self.assertEqual(100.0, packages[0]["sold_hours"])
        self.assertEqual("tier_name", packages[0]["inference_source"])

    def test_real_salesforce_product_name_and_unrelated_lines_do_not_double_count(self):
        opportunity = {
            "id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Acme - AI Outcomes Package",
            "close_date": "2026-01-01", "line_items": [
                {"id": "L1", "name": "Acme Glean Enterprise Flex: Glean Universal Model Key + Glean Hosted", "product_code": "Glean-Enterprise-Flex-Glean-Universal-Model-Key-Glean-Hosted", "quantity": 100, "unit_price": 600},
                {"id": "L2", "name": "Acme Premium Support", "product_code": "Premium-Support", "quantity": 100, "unit_price": 60},
                {"id": "L3", "name": "Acme Glean Outcomes Packages: Starter", "product_code": "Glean-Outcomes-Packages-Starter", "quantity": 1, "unit_price": 10000, "list_price": 10000},
            ],
        }
        packages, exceptions = infer_packages(opportunity, PACKAGE_CONFIG)
        self.assertEqual([], exceptions)
        self.assertEqual(1, len(packages))
        self.assertEqual(20.0, packages[0]["sold_hours"])

    def test_normalized_approved_quote_line_is_package_evidence(self):
        opportunity = {
            "id": "006PZ00000Jk36PYAR", "account_id": "A1", "account_name": "Integrate",
            "name": "Integrate - IT", "close_date": "2025-10-17", "line_items": [
                {
                    "id": "0QLPZ0000054xt54AA", "quote_id": "0Q0PZ0000018ABJ0A2",
                    "source": "approved_quote", "name": "Glean Outcomes Packages: Starter",
                    "product_code": "Glean-Outcomes-Packages-Starter", "quantity": 1,
                    "unit_price": 10000, "list_price": 10000,
                },
            ],
        }
        packages, exceptions = infer_packages(opportunity, PACKAGE_CONFIG)
        self.assertEqual([], exceptions)
        self.assertEqual(20.0, packages[0]["sold_hours"])
        self.assertEqual("approved_quote", packages[0]["line_item_source"])
        self.assertEqual("0Q0PZ0000018ABJ0A2", packages[0]["quote_id"])

    def test_opportunity_hint_does_not_multiply_across_unrelated_lines(self):
        opportunity = {
            "id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Acme Growth Package 100 hours",
            "close_date": "2026-01-01", "line_items": [
                {"id": "L1", "name": "Enterprise Subscription", "quantity": 100, "unit_price": 600},
                {"id": "L2", "name": "Premium Support", "quantity": 100, "unit_price": 60},
            ],
        }
        packages, exceptions = infer_packages(opportunity, PACKAGE_CONFIG)
        self.assertEqual([], exceptions)
        self.assertEqual(1, len(packages))
        self.assertEqual(100.0, packages[0]["sold_hours"])
        self.assertEqual("opportunity_explicit_hours", packages[0]["inference_source"])

    def test_explicit_growth_hours_from_opportunity_without_line_items(self):
        opportunity = {
            "id": "O1", "account_id": "A1", "account_name": "Acme",
            "name": "Acme - Growth Package (10 hours)", "close_date": "2026-01-01", "line_items": [],
        }
        packages, exceptions = infer_packages(opportunity, PACKAGE_CONFIG)
        self.assertEqual([], exceptions)
        self.assertEqual(10.0, packages[0]["sold_hours"])
        self.assertEqual("opportunity_explicit_hours", packages[0]["inference_source"])

    def test_custom_is_unresolved_but_explicit_custom_hours_are_valid(self):
        unresolved = {
            "id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Custom Outcomes Package",
            "close_date": "2026-01-01", "line_items": [],
        }
        packages, exceptions = infer_packages(unresolved, PACKAGE_CONFIG)
        self.assertEqual([], packages)
        self.assertEqual("unresolved_package", exceptions[0]["type"])

        explicit = copy.deepcopy(unresolved)
        explicit["name"] = "Custom 300 PS hours (Growth Package)"
        packages, exceptions = infer_packages(explicit, PACKAGE_CONFIG)
        self.assertEqual([], exceptions)
        self.assertEqual(300.0, packages[0]["sold_hours"])

        explicit["line_items"] = [{"id": "L1", "name": "Glean Outcomes Packages: Custom", "quantity": 1}]
        packages, exceptions = infer_packages(explicit, PACKAGE_CONFIG)
        self.assertEqual([], exceptions)
        self.assertEqual(300.0, packages[0]["sold_hours"])
        self.assertEqual("opportunity_explicit_hours", packages[0]["inference_source"])

    def test_hour_unit_product_override_multiplies_quantity(self):
        config = copy.deepcopy(PACKAGE_CONFIG)
        config["overrides"]["product_names"]["Retained Solution Architect Hours"] = 1
        opportunity = {
            "id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Acme renewal",
            "close_date": "2026-01-01", "line_items": [{
                "id": "L1", "name": "Retained Solution Architect Hours", "quantity": 10,
            }],
        }
        packages, exceptions = infer_packages(opportunity, config)
        self.assertEqual([], exceptions)
        self.assertEqual(10.0, packages[0]["sold_hours"])
        self.assertEqual("line_item_override", packages[0]["inference_source"])

    def test_override_precedes_inference(self):
        config = copy.deepcopy(PACKAGE_CONFIG)
        config["overrides"]["opportunities"]["O1"] = 77
        opportunity = {
            "id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Starter Outcomes",
            "close_date": "2026-01-01", "line_items": [],
        }
        packages, _ = infer_packages(opportunity, config)
        self.assertEqual(77.0, packages[0]["sold_hours"])
        self.assertEqual("opportunity_override", packages[0]["inference_source"])

    def test_growth_numeric_ignores_price_and_seat_tokens(self):
        # Regression: bare-number growth matching used to grab price and seat
        # fragments (e.g. the "20" in "$20,000").
        self.assertIsNone(infer_text("Growth Package $20,000 ARR", unit_price=None, list_price=None, config=PACKAGE_CONFIG))
        self.assertIsNone(infer_text("Growth Package - 300 seats", unit_price=None, list_price=None, config=PACKAGE_CONFIG))

    def test_growth_numeric_resolves_with_package_context(self):
        result = infer_text("Growth Package 100", unit_price=None, list_price=None, config=PACKAGE_CONFIG)
        self.assertIsNotNone(result)
        self.assertEqual(Decimal("100"), result[0])
        self.assertEqual("growth_tier", result[3])

    def test_multiple_unresolved_custom_lines_are_not_masked_by_opp_name(self):
        opportunity = {
            "id": "O1", "account_id": "A1", "account_name": "Acme",
            "name": "Custom 300 PS hours (Growth Package)", "close_date": "2026-01-01",
            "line_items": [
                {"id": "L1", "name": "Glean Outcomes Packages: Custom", "quantity": 1},
                {"id": "L2", "name": "Glean Outcomes Packages: Custom", "quantity": 1},
            ],
        }
        packages, exceptions = infer_packages(opportunity, PACKAGE_CONFIG)
        self.assertEqual([], packages)
        self.assertEqual(2, len(exceptions))
        self.assertTrue(all(item["type"] == "unresolved_package" for item in exceptions))


class MatchingTests(unittest.TestCase):
    def test_normalization_and_alias(self):
        self.assertEqual("acme", normalize_name(" Acme, Inc. "))
        accounts = [{"id": "A1", "name": "Orthogonal Networks (DBA Jellyfish)"}]
        projects = [{"id": "P1", "name": "Jellyfish Outcomes", "customer_name": "Jellyfish"}]
        mapping, exceptions = match_projects(accounts, projects, {"aliases": {accounts[0]["name"]: ["Jellyfish"]}})
        self.assertEqual({"P1": "A1"}, mapping)
        self.assertEqual([], exceptions)

    def test_normalization_collision_is_not_auto_matched(self):
        accounts = [{"id": "A1", "name": "Acme Inc."}, {"id": "A2", "name": "Acme LLC"}]
        mapping, exceptions = match_projects(accounts, [{"id": "P1", "customer_name": "Acme"}], {"aliases": {}})
        self.assertEqual({}, mapping)
        self.assertEqual("account_collision", exceptions[0]["type"])

    def test_fuzzy_match_is_suggestion_only(self):
        accounts = [{"id": "A1", "name": "Northstar Analytics"}]
        mapping, exceptions = match_projects(accounts, [{"id": "P1", "customer_name": "North Star Analytic"}], {"aliases": {}})
        self.assertEqual({}, mapping)
        self.assertEqual("unmatched_project", exceptions[0]["type"])
        self.assertEqual("Northstar Analytics", exceptions[0]["suggested_account"])

    def test_duplicate_customer_id_crosswalk_is_blocked(self):
        accounts = [{"id": "A1", "name": "Acme"}, {"id": "A2", "name": "Other"}]
        aliases = {"aliases": {}, "rocketlane_customer_ids": {"A1": ["C1"], "A2": ["C1"]}}
        mapping, exceptions = match_projects(accounts, [{"id": "P1", "customer_id": "C1", "customer_name": "Acme"}], aliases)
        self.assertEqual({}, mapping)
        self.assertEqual("customer_id_collision", exceptions[0]["type"])

    def test_name_keyed_customer_crosswalk_with_duplicate_account_names_is_blocked(self):
        accounts = [{"id": "A1", "name": "Acme"}, {"id": "A2", "name": "Acme"}]
        aliases = {"aliases": {}, "rocketlane_customer_ids": {"Acme": ["C1"]}}
        mapping, exceptions = match_projects(accounts, [{"id": "P1", "customer_id": "C1", "customer_name": "Acme"}], aliases)
        self.assertEqual({}, mapping)
        self.assertEqual("customer_id_collision", exceptions[0]["type"])

    def test_missing_and_conflicting_project_ids_are_blocked(self):
        accounts = [{"id": "A1", "name": "Acme"}, {"id": "A2", "name": "Other"}]
        duplicate = {"id": "P2", "salesforce_account_id": "A1", "customer_name": "Acme"}
        projects = [
            {"name": "Missing", "customer_name": "Acme"},
            {"id": " None ", "name": "Sentinel", "customer_name": "Acme"},
            {"id": "P1", "salesforce_account_id": "A1", "customer_name": "Acme"},
            {"id": "P1", "salesforce_account_id": "A2", "customer_name": "Other"},
            duplicate, dict(duplicate),
        ]
        mapping, exceptions = match_projects(accounts, projects, {"aliases": {}})
        self.assertEqual({}, mapping)
        self.assertEqual({"invalid_project_id", "project_id_collision"}, {item["type"] for item in exceptions})
        self.assertEqual(2, sum(item["type"] == "project_id_collision" for item in exceptions))
        self.assertEqual(2, sum(item["type"] == "invalid_project_id" for item in exceptions))

    def test_explicit_out_of_scope_account_id_blocks_name_fallback(self):
        accounts = [{"id": "A1", "name": "Acme"}]
        project = {"id": "P1", "salesforce_account_id": "A2", "customer_name": "Acme"}
        mapping, exceptions = match_projects(accounts, [project], {"aliases": {}})
        self.assertEqual({}, mapping)
        self.assertEqual("explicit_account_out_of_scope", exceptions[0]["type"])


class IdentifierJoinTests(unittest.TestCase):
    """Identifier joins must beat name matching so aliases stay a fallback."""

    accounts = [{"id": "0014S0000049NRuQAM", "name": "Aderant North America, Inc."}]
    opportunities = [{"id": "006PZ00000N4Jd7YAF", "account_id": "0014S0000049NRuQAM"}]

    def test_opportunity_id_matches_without_alias_or_name_overlap(self):
        # The Rocketlane customer is "Aderant" while Salesforce holds the legal
        # name, so no name tier can join these. The OppID can.
        project = {
            "id": "1036896",
            "name": "Aderant | Standard Package",
            "customer_name": "Aderant",
            "account_name": "Aderant",
            "opportunity_id": "006PZ00000N4Jd7YAF",
        }
        mapping, exceptions, evidence = match_projects_with_evidence(
            self.accounts, [project], {"aliases": {}}, opportunities=self.opportunities
        )
        self.assertEqual({"1036896": "0014S0000049NRuQAM"}, mapping)
        self.assertEqual([], exceptions)
        self.assertEqual("salesforce_opportunity_id", evidence["1036896"]["basis"])

    def test_opportunity_id_wins_over_a_configured_alias(self):
        project = {
            "id": "1036896",
            "customer_name": "Aderant",
            "opportunity_id": "006PZ00000N4Jd7YAF",
        }
        aliases = {"aliases": {"Aderant North America, Inc.": ["Aderant"]}}
        _, _, evidence = match_projects_with_evidence(
            self.accounts, [project], aliases, opportunities=self.opportunities
        )
        self.assertEqual("salesforce_opportunity_id", evidence["1036896"]["basis"])

    def test_account_shaped_value_in_opportunity_field_is_not_joined_as_opportunity(self):
        # Five Below's Rocketlane "OppID" actually holds an Account ID, so the
        # field label alone is not trustworthy; only 006-shaped IDs are joined.
        project = {"id": "P1", "customer_name": "Nothing Alike", "opportunity_id": "0014S000007YbwVQAS"}
        mapping, exceptions, _ = match_projects_with_evidence(
            self.accounts, [project], {"aliases": {}}, opportunities=self.opportunities
        )
        self.assertEqual({}, mapping)
        self.assertEqual("unmatched_project", exceptions[0]["type"])

    def test_out_of_scope_opportunity_id_falls_through_instead_of_blocking(self):
        # The in-scope set is Closed Won through the report date, so a project may
        # legitimately point at an opportunity outside it. Name tiers still apply.
        project = {
            "id": "P1",
            "customer_name": "Aderant North America, Inc.",
            "opportunity_id": "006PZ00000ZZZZZZZZZ",
        }
        mapping, exceptions, evidence = match_projects_with_evidence(
            self.accounts, [project], {"aliases": {}}, opportunities=self.opportunities
        )
        self.assertEqual({"P1": "0014S0000049NRuQAM"}, mapping)
        self.assertEqual([], exceptions)
        self.assertEqual("normalized_customer_name", evidence["P1"]["basis"])

    def test_ambiguous_opportunity_id_is_not_joined(self):
        opportunities = [
            {"id": "006PZ00000N4Jd7YAF", "account_id": "0014S0000049NRuQAM"},
            {"id": "006PZ00000N4Jd7YAF", "account_id": "001OTHERACCOUNT99"},
        ]
        accounts = self.accounts + [{"id": "001OTHERACCOUNT99", "name": "Other"}]
        project = {"id": "P1", "customer_name": "Nothing Alike", "opportunity_id": "006PZ00000N4Jd7YAF"}
        mapping, exceptions, _ = match_projects_with_evidence(
            accounts, [project], {"aliases": {}}, opportunities=opportunities
        )
        self.assertEqual({}, mapping)
        self.assertEqual("unmatched_project", exceptions[0]["type"])

    def test_governed_account_name_field_matches_without_alias(self):
        # No OppID here: the governed "Account Name" custom field carries the
        # exact Salesforce name even though the customer record is short.
        project = {
            "id": "P1",
            "name": "Aderant | Standard Package",
            "customer_name": "Aderant",
            "account_name": "Aderant North America, Inc.",
        }
        mapping, exceptions, evidence = match_projects_with_evidence(
            self.accounts, [project], {"aliases": {}}
        )
        self.assertEqual({"P1": "0014S0000049NRuQAM"}, mapping)
        self.assertEqual([], exceptions)
        self.assertEqual("governed_account_name_field", evidence["P1"]["basis"])

    def test_search_queries_escalate_to_the_leading_token(self):
        self.assertEqual("aderant", leading_name_token("Aderant North America, Inc."))
        self.assertEqual(
            ["Aderant North America, Inc.", "aderant"],
            account_search_queries("Aderant North America, Inc."),
        )
        # A single-token legal name needs no escalation query.
        self.assertEqual(["Vanta, Inc"], account_search_queries("Vanta, Inc"))
        # A genuine rebrand still requires a configured alias.
        self.assertEqual(
            ["Orthogonal Networks (DBA Jellyfish)", "Jellyfish", "orthogonal"],
            account_search_queries("Orthogonal Networks (DBA Jellyfish)", ["Jellyfish"]),
        )


class ReconciliationTests(unittest.TestCase):
    def test_fifo_by_expiration_and_conservation(self):
        opportunities = [
            {"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2025-09-01", "line_items": []},
            {"id": "O2", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 50 hours", "close_date": "2025-12-01", "line_items": []},
        ]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-01-15", "minutes": 30 * 60, "billable": True, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        result = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 1, 20))
        account = result["accounts"][0]
        self.assertEqual([20.0, 10.0], [item["consumed_hours"] for item in account["packages"]])
        self.assertEqual(40.0, account["remaining_hours"])
        self.assertEqual(30.0, account["billed_hours"])
        self.assertEqual(account["billed_hours"], account["consumed_hours"] + account["overage_hours"])

    def test_outstanding_hours_adjustment_reduces_balance_without_rewriting_source_facts(self):
        opportunities = [
            {"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2025-09-01", "line_items": []},
            {"id": "O2", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 50 hours", "close_date": "2025-12-01", "line_items": []},
        ]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-01-15", "minutes": 30 * 60, "billable": True, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        adjustment = {
            "A1": {
                "id": "hours-1", "account_id": "A1", "account_name": "Acme",
                "adjustment_hours": 15, "corrected_hours": 25,
                "observed_remaining_hours": 40,
                "reason": "Historical workshops were delivered but never logged.",
            },
        }
        result = reconcile(
            sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}},
            as_of=date(2026, 1, 20), hours_adjustments=adjustment,
        )
        account = result["accounts"][0]
        self.assertEqual(70.0, account["sold_hours"])
        self.assertEqual(30.0, account["billed_hours"])
        self.assertEqual(30.0, account["consumed_hours"])
        self.assertEqual(45.0, account["effective_consumed_hours"])
        self.assertEqual(40.0, account["source_remaining_hours"])
        self.assertEqual(15.0, account["hours_adjustment"])
        self.assertEqual(25.0, account["remaining_hours"])
        # The earlier package was already exhausted by source entries, so the
        # correction consumes the next active balance without fabricating billed time.
        self.assertEqual([0.0, 15.0], [item["hours_adjustment"] for item in account["packages"]])
        self.assertEqual([20.0, 25.0], [item["effective_consumed_hours"] for item in account["packages"]])
        self.assertEqual([0.0, 40.0], [item["source_remaining_hours"] for item in account["packages"]])
        self.assertEqual(15.0, result["metrics"]["hours_adjustment"])
        self.assertEqual(40.0, result["metrics"]["source_remaining_hours"])

    def test_stale_adjustment_that_exceeds_source_balance_is_visible_not_negative(self):
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2026-01-01", "line_items": []}]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-01-02", "minutes": 5 * 60, "billable": True, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        result = reconcile(
            sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}},
            as_of=date(2026, 1, 3),
            hours_adjustments={"A1": {"adjustment_hours": 30, "reason": "Old correction"}},
        )
        account = result["accounts"][0]
        self.assertEqual(15.0, account["source_remaining_hours"])
        self.assertEqual(0.0, account["remaining_hours"])
        self.assertEqual(15.0, account["hours_adjustment"])
        self.assertEqual(15.0, account["unapplied_hours_adjustment"])
        self.assertTrue(any(
            item["type"] == "hours_adjustment_exceeds_source_remaining"
            for item in result["exceptions"]
        ))

    def test_pre_entitlement_activity_consumes_later_closed_package(self):
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2025-11-11", "line_items": []}]
        entries = [
            {"id": "T1", "project_id": "P1", "date": "2025-11-10", "minutes": 30, "billable": True, "user_email": "alex@example.com"},
            {"id": "T2", "project_id": "P1", "date": "2025-11-12", "minutes": 240, "billable": True, "user_email": "alex@example.com"},
        ]
        sf, rl = sources(opportunities, entries)
        result = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 1, 1))
        account = result["accounts"][0]
        self.assertEqual(4.5, account["billed_hours"])
        self.assertEqual(4.5, account["consumed_hours"])
        self.assertEqual(15.5, account["remaining_hours"])
        self.assertEqual(0.0, account["overage_hours"])
        self.assertEqual(0.5, account["pre_entitlement_hours"])
        self.assertEqual(1, account["pre_entitlement_entry_count"])
        self.assertTrue(account["entries"][0]["pre_entitlement_hours"] > 0)
        self.assertTrue(any(item["type"] == "pre_entitlement_activity" for item in result["exceptions"]))

    def test_entry_after_expiration_becomes_overage(self):
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2025-01-01", "line_items": []}]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-01-02", "minutes": 5 * 60, "billable": True, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        account = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 1, 3))["accounts"][0]
        self.assertEqual(5.0, account["overage_hours"])
        self.assertEqual(20.0, account["expired_unused_hours"])
        self.assertEqual("overage", account["risk"])

    def test_expiration_date_is_inclusive(self):
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2025-01-01", "line_items": []}]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-01-01", "minutes": 5 * 60, "billable": True, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        account = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 1, 1))["accounts"][0]
        self.assertEqual(0.0, account["overage_hours"])
        self.assertEqual(15.0, account["remaining_hours"])

    def test_weekly_account_and_aiom_flags_are_separate(self):
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2026-01-01", "line_items": []}]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-07-21", "minutes": 60, "billable": True, "user_email": "someone@example.com"}]
        sf, rl = sources(opportunities, entries)
        weekly = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 7, 22))["accounts"][0]["weekly"]
        self.assertTrue(weekly["account_active_current"])
        self.assertFalse(weekly["aiom_active_current"])

    def test_aiom_time_matches_rocketlane_identity(self):
        # Salesforce login email differs from the Rocketlane email; attribution
        # must still resolve via the stable Rocketlane user id.
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2026-01-01", "line_items": []}]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-07-21", "minutes": 60, "billable": True, "user_email": "alex.aiom@rocketlane.com", "user_id": "RL9"}]
        sf, rl = sources(opportunities, entries)
        rl["requester"] = {"user_id": "RL9", "email": "alex.aiom@rocketlane.com"}
        weekly = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 7, 22))["accounts"][0]["weekly"]
        self.assertTrue(weekly["aiom_active_current"])

    def test_negative_correction_is_not_weekly_activity(self):
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2026-01-01", "line_items": []}]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-07-21", "minutes": -60, "billable": True, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        weekly = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 7, 22))["accounts"][0]["weekly"]
        self.assertFalse(weekly["account_active_current"])
        self.assertFalse(weekly["aiom_active_current"])

    def test_undated_and_future_entries_are_reported_separately(self):
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2026-01-01", "line_items": []}]
        entries = [
            {"id": "T1", "project_id": "P1", "date": None, "minutes": 60, "billable": True, "user_email": "alex@example.com"},
            {"id": "T2", "project_id": "P1", "date": "2999-01-01", "minutes": 60, "billable": True, "user_email": "alex@example.com"},
        ]
        sf, rl = sources(opportunities, entries)
        result = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 1, 2))
        counts = {item["type"]: item.get("count") for item in result["exceptions"]}
        self.assertEqual(1, counts.get("future_entries_excluded"))
        self.assertEqual(1, counts.get("undated_entries_excluded"))

    def test_non_billable_entries_are_excluded(self):
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2026-01-01", "line_items": []}]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-02-01", "minutes": 600, "billable": False, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        account = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 2, 2))["accounts"][0]
        self.assertEqual(0.0, account["billed_hours"])
        self.assertEqual(20.0, account["remaining_hours"])

    def test_input_order_does_not_change_result(self):
        opportunities = [
            {"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2025-09-01", "line_items": []},
            {"id": "O2", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 50 hours", "close_date": "2025-12-01", "line_items": []},
        ]
        entries = [
            {"id": "T2", "project_id": "P1", "date": "2026-02-01", "minutes": 600, "billable": True, "user_email": "alex@example.com"},
            {"id": "T1", "project_id": "P1", "date": "2026-01-01", "minutes": 1200, "billable": True, "user_email": "alex@example.com"},
        ]
        sf, rl = sources(opportunities, entries)
        first = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 2, 2))["accounts"][0]
        sf2, rl2 = sources(list(reversed(opportunities)), list(reversed(entries)))
        second = reconcile(sf2, rl2, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 2, 2))["accounts"][0]
        self.assertEqual(first["packages"], second["packages"])
        self.assertEqual(first["allocations"], second["allocations"])

    def test_risk_boundaries(self):
        as_of = date(2026, 1, 1)
        self.assertEqual("critical", package_risk(__import__('decimal').Decimal('1'), date(2026, 1, 31), as_of)[0])  # 30
        self.assertEqual("high", package_risk(__import__('decimal').Decimal('1'), date(2026, 2, 1), as_of)[0])       # 31
        self.assertEqual("high", package_risk(__import__('decimal').Decimal('1'), date(2026, 3, 2), as_of)[0])       # 60
        self.assertEqual("medium", package_risk(__import__('decimal').Decimal('1'), date(2026, 3, 3), as_of)[0])     # 61
        self.assertEqual("medium", package_risk(__import__('decimal').Decimal('1'), date(2026, 4, 1), as_of)[0])     # 90
        self.assertEqual("healthy", package_risk(__import__('decimal').Decimal('1'), date(2026, 4, 2), as_of)[0])    # 91
        self.assertEqual("expired", package_risk(__import__('decimal').Decimal('1'), date(2025, 12, 31), as_of)[0])
        self.assertEqual("exhausted", package_risk(__import__('decimal').Decimal('0'), date(2025, 12, 31), as_of)[0])


class ConfigFixtureTests(unittest.TestCase):
    def test_package_config_fixture_matches_repo_config(self):
        root = Path(__file__).resolve().parent.parent
        real = json.loads((root / "config" / "packages.json").read_text())
        self.assertEqual(PACKAGE_CONFIG["outcome_tiers"], real["outcome_tiers"])
        self.assertEqual(PACKAGE_CONFIG["outcome_list_prices"], real["outcome_list_prices"])
        self.assertEqual(PACKAGE_CONFIG["growth_hours"], real["growth_hours"])


class AttentionTests(unittest.TestCase):
    """The short list an AIOM acts on, ordered by what is being lost."""

    def test_expiring_overage_and_expired_rank_above_merely_soon(self):
        opportunities = [
            {"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2026-01-05", "line_items": []},
        ]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-02-01", "minutes": 60, "billable": True, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        # Report late in the entitlement year so the remaining hours expire within 30 days.
        report = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 12, 20))
        kinds = [item["kind"] for item in report["attention"]]
        self.assertIn("expiring_now", kinds)
        first = report["attention"][0]
        self.assertEqual(0, first["severity"])
        self.assertIn("expires", first["headline"])
        self.assertEqual("A1", first["account_id"])
        self.assertEqual(1, report["metrics"]["attention_account_count"])
        self.assertEqual(16, report["metrics"]["soonest_expiration_days"])

    def test_overage_is_reported_as_hours_delivered_beyond_what_was_sold(self):
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2026-01-01", "line_items": []}]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-02-01", "minutes": 25 * 60, "billable": True, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        report = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 3, 1))
        overage = next(item for item in report["attention"] if item["kind"] == "overage")
        self.assertEqual(0, overage["severity"])
        self.assertEqual(5.0, overage["hours"])
        self.assertIn("beyond what was sold", overage["headline"])
        self.assertEqual(1, report["metrics"]["overage_account_count"])

    def test_billing_without_an_entitlement_is_surfaced(self):
        opportunities = []
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-02-01", "minutes": 120, "billable": True, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        report = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 3, 1))
        item = next(item for item in report["attention"] if item["kind"] == "usage_without_entitlement")
        self.assertEqual(1, item["severity"])
        self.assertIn("no recognized entitlement", item["headline"])

    def test_a_healthy_portfolio_produces_no_attention_items(self):
        opportunities = [{"id": "O1", "account_id": "A1", "account_name": "Acme", "name": "Growth Package 20 hours", "close_date": "2026-01-01", "line_items": []}]
        entries = [{"id": "T1", "project_id": "P1", "date": "2026-02-01", "minutes": 60, "billable": True, "user_email": "alex@example.com"}]
        sf, rl = sources(opportunities, entries)
        report = reconcile(sf, rl, package_config=PACKAGE_CONFIG, account_aliases={"aliases": {}}, as_of=date(2026, 3, 1))
        self.assertEqual([], report["attention"])
        self.assertEqual(0, report["metrics"]["at_risk_account_count"])
        self.assertIsNone(report["metrics"]["soonest_expiration_days"])


if __name__ == "__main__":
    unittest.main()
