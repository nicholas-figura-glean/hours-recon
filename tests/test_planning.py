"""Planning briefs: deterministic facts out, validated proposals in."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from hours_recon.planning import (
    RECENT_ACTIVITY_DAYS,
    build_brief,
    brief_digest,
    validate_suggestion,
)
from hours_recon.projection import attach_projection
from hours_recon.remediation_store import RemediationStore

AS_OF = date(2026, 8, 13)


def _package(package_id="006A:1", *, sold=40.0, close="2026-01-01", expiration="2026-12-31"):
    return {
        "id": package_id, "opportunity_id": package_id.split(":")[0],
        "line_item_name": "AI Outcomes - Standard", "family": "outcome", "tier": "Standard",
        "sold_hours": sold, "consumed_hours": 0.0, "remaining_hours": sold,
        "close_date": close, "expiration_date": expiration,
    }


def _entries(*pairs):
    return [{
        "id": f"T{index}", "date": (AS_OF - timedelta(days=days)).isoformat(), "hours": hours,
        "category": category, "activity_name": activity, "user_email": "aiom@glean.com",
    } for index, (days, hours, category, activity) in enumerate(pairs)]


def _report(accounts, exceptions=None):
    report = {
        "meta": {"as_of": AS_OF.isoformat(), "requester": {"email": "aiom@glean.com"},
                 "scope_id": "salesforce:org|rocketlane:ws"},
        "accounts": accounts,
        "metrics": {},
        "exceptions": exceptions or [],
    }
    return attach_projection(report)


def _account(packages, entries=None, *, account_id="001A", name="Acme"):
    return {
        "id": account_id, "name": name, "packages": packages, "entries": entries or [],
        "sold_hours": sum(p["sold_hours"] for p in packages),
        "remaining_hours": sum(p["remaining_hours"] for p in packages),
        "expired_unused_hours": 0.0,
        "projects": [{"id": "P1", "name": "Acme | Standard", "status": "In progress",
                      "owner_email": "owner@glean.com", "archived": False}],
    }


class BriefTests(unittest.TestCase):
    def _brief(self, **kwargs):
        report = _report([_account([_package()], _entries(
            (7, 2.0, "AIOM-Agent Building", "Agent session"),
            (14, 1.0, "AIOM-Client Account Meetings", None),
            (21, 1.0, "AIOM-Agent Building", "Second agent session"),
        ))])
        return build_brief(report, **kwargs)

    def test_the_brief_carries_the_package_ids_a_plan_must_cite(self):
        brief = self._brief()
        packages = brief["accounts"][0]["packages"]
        self.assertEqual(["006A:1"], [item["package_id"] for item in packages])
        self.assertEqual(40.0, packages[0]["remaining_hours"])
        self.assertIn("opens_on", packages[0])
        self.assertIn("expires_on", packages[0])

    def test_recent_categories_describe_what_the_account_buys(self):
        activity = self._brief()["accounts"][0]["recent_activity"]
        self.assertEqual(RECENT_ACTIVITY_DAYS, activity["window_days"])
        self.assertEqual(4.0, activity["hours"])
        # Ranked by hours, so the dominant workstream leads.
        self.assertEqual("AIOM-Agent Building", activity["categories"][0]["category"])
        self.assertEqual(2, activity["categories"][0]["entries"])
        # Most recent first: "Agent session" was 7 days ago, the other 21.
        self.assertEqual(["Agent session", "Second agent session"],
                         [item["activity"] for item in activity["recent_activities"]])

    def test_the_digest_is_stable_and_excludes_itself(self):
        brief = self._brief()
        self.assertEqual(brief["digest"], brief_digest(brief))
        again = self._brief()
        self.assertEqual(brief["digest"], again["digest"])

    def test_capacity_changes_the_brief_and_therefore_its_digest(self):
        # "Land everything" and "what do I sacrifice" are different questions, so
        # a plan for one must not validate against the other.
        self.assertNotEqual(self._brief()["digest"], self._brief(capacity_weekly_hours=1.0)["digest"])

    def test_capacity_adds_the_per_account_outcome(self):
        brief = self._brief(capacity_weekly_hours=0.5)
        self.assertEqual("capacity", brief["portfolio"]["triage_basis"])
        self.assertIn(brief["accounts"][0]["at_planned_capacity"]["state"],
                      {"partly_served", "starved", "fully_served"})

    def test_accounts_with_nothing_to_burn_are_left_out(self):
        report = _report([
            _account([_package()], account_id="001A", name="Has Hours"),
            _account([_package("006B:1", sold=0.0)], account_id="001B", name="Spent"),
        ])
        names = [item["account_name"] for item in build_brief(report)["accounts"]]
        self.assertEqual(["Has Hours"], names)

    def test_accounts_are_ordered_by_deadline_urgency(self):
        report = _report([
            _account([_package("006A:1", expiration="2027-06-30")], account_id="001A", name="Later"),
            _account([_package("006B:1", expiration="2026-09-30")], account_id="001B", name="Sooner"),
        ])
        self.assertEqual(["Sooner", "Later"], [item["account_name"] for item in build_brief(report)["accounts"]])

    def test_known_data_problems_travel_with_the_account(self):
        report = _report(
            [_account([_package()], account_id="001A")],
            exceptions=[{"account_id": "001A", "type": "pre_entitlement_activity"}],
        )
        self.assertEqual(["pre_entitlement_activity"], build_brief(report)["accounts"][0]["data_quality_flags"])

    def test_the_brief_states_its_own_constraints(self):
        # The rules are carried with the data so a planner cannot claim it was
        # never told, and the API enforces the same ones.
        self.assertTrue(any("package_id" in line for line in self._brief()["constraints"]))


class SuggestionValidationTests(unittest.TestCase):
    def setUp(self):
        self.brief = build_brief(_report([_account([_package()], _entries(
            (7, 2.0, "AIOM-Agent Building", "Agent session"),
        ))]))
        self.package_id = self.brief["accounts"][0]["packages"][0]["package_id"]
        self.account_id = self.brief["accounts"][0]["account_id"]

    def _session(self, **overrides):
        session = {
            "account_id": self.account_id, "package_id": self.package_id, "hours": 2.0,
            "scheduled_for": "2026-09-08", "summary": "Agent build session",
        }
        session.update(overrides)
        return {"sessions": [session]}

    def test_a_well_formed_session_passes(self):
        self.assertEqual([], validate_suggestion(self.brief, self._session()))

    def test_an_invented_package_is_rejected(self):
        problems = validate_suggestion(self.brief, self._session(package_id="006MADE:UP"))
        self.assertTrue(any("not in the brief" in item for item in problems))

    def test_a_session_cannot_overdraw_its_package(self):
        problems = validate_suggestion(self.brief, self._session(hours=999.0))
        self.assertTrue(any("exceeds" in item for item in problems))

    def test_overdraw_is_detected_across_several_sessions(self):
        # Each session is individually plausible; together they exceed the package.
        payload = {"sessions": [
            {**self._session()["sessions"][0], "hours": 30.0},
            {**self._session()["sessions"][0], "hours": 30.0},
        ]}
        problems = validate_suggestion(self.brief, payload)
        self.assertTrue(any("exceeds" in item for item in problems))

    def test_a_session_after_expiration_is_rejected(self):
        problems = validate_suggestion(self.brief, self._session(scheduled_for="2027-06-01"))
        self.assertTrue(any("after the package expires" in item for item in problems))

    def test_a_session_before_the_package_opens_is_rejected(self):
        problems = validate_suggestion(self.brief, self._session(scheduled_for="2025-06-01"))
        self.assertTrue(any("before the package opens" in item for item in problems))

    def test_a_session_must_say_what_it_is(self):
        self.assertTrue(any("summary is required" in item
                            for item in validate_suggestion(self.brief, self._session(summary="   "))))

    def test_a_mismatched_account_is_rejected(self):
        problems = validate_suggestion(self.brief, self._session(account_id="001OTHER"))
        self.assertTrue(any("does not own package" in item for item in problems))

    def test_an_empty_plan_is_rejected(self):
        self.assertEqual(["suggestion contains no sessions"], validate_suggestion(self.brief, {"sessions": []}))


class SuggestionStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = RemediationStore(Path(self.directory.name) / "queue.sqlite3")
        self.scope = {"scope_id": "scope", "portfolio_id": "portfolio"}
        self.session = {
            "account_id": "001A", "account_name": "Acme", "package_id": "006A:1", "hours": 2.0,
            "scheduled_for": "2026-09-08", "summary": "Agent build session",
            "rationale": "They asked on the Aug 4 call", "citations": ["https://example.com/call"],
        }

    def _store(self, sessions, digest="digest001"):
        return self.store.replace_planning_suggestions(
            brief_digest=digest, brief_as_of="2026-08-13", sessions=sessions, source="glean_pi", **self.scope,
        )

    def test_suggestions_round_trip_with_their_citations(self):
        self._store([self.session])
        rows = self.store.planning_suggestions(**self.scope)
        self.assertEqual(1, len(rows))
        self.assertEqual("proposed", rows[0]["status"])
        self.assertEqual(["https://example.com/call"], rows[0]["citations"])

    def test_a_new_run_replaces_undecided_proposals(self):
        self._store([self.session])
        self._store([{**self.session, "summary": "Replaced session"}])
        rows = self.store.planning_suggestions(**self.scope)
        self.assertEqual(["Replaced session"], [row["summary"] for row in rows])

    def test_a_new_run_never_revokes_a_decision(self):
        self._store([self.session])
        first = self.store.planning_suggestions(**self.scope)[0]
        self.store.decide_planning_suggestion(suggestion_id=first["id"], status="accepted", actor="nick", **self.scope)
        self._store([{**self.session, "summary": "Something else"}])
        statuses = {row["summary"]: row["status"] for row in self.store.planning_suggestions(**self.scope)}
        self.assertEqual("accepted", statuses["Agent build session"])
        self.assertEqual("proposed", statuses["Something else"])

    def test_re_proposing_a_decided_session_does_not_ask_again(self):
        # Re-running the planner on unchanged hours must not resurrect a question
        # the operator already answered.
        self._store([self.session])
        first = self.store.planning_suggestions(**self.scope)[0]
        self.store.decide_planning_suggestion(suggestion_id=first["id"], status="dismissed", actor="nick", **self.scope)
        result = self._store([self.session])
        self.assertEqual(0, result["stored"])
        self.assertEqual(1, result["skipped_already_decided"])
        self.assertEqual(["dismissed"], [row["status"] for row in self.store.planning_suggestions(**self.scope)])

    def test_replanning_the_same_brief_twice_does_not_collide(self):
        # Deterministic IDs derived from the digest alone failed the whole batch
        # the second time a brief was planned.
        self._store([self.session])
        first = self.store.planning_suggestions(**self.scope)[0]
        self.store.decide_planning_suggestion(suggestion_id=first["id"], status="accepted", actor="nick", **self.scope)
        self._store([{**self.session, "hours": 3.0}])
        self.assertEqual(2, len(self.store.planning_suggestions(**self.scope)))

    def test_an_unknown_status_is_refused(self):
        self._store([self.session])
        row = self.store.planning_suggestions(**self.scope)[0]
        with self.assertRaises(Exception):
            self.store.decide_planning_suggestion(suggestion_id=row["id"], status="booked", actor="nick", **self.scope)

    def test_another_scope_cannot_see_or_decide_these_suggestions(self):
        self._store([self.session])
        row = self.store.planning_suggestions(**self.scope)[0]
        other = {"scope_id": "other", "portfolio_id": "portfolio"}
        self.assertEqual([], self.store.planning_suggestions(**other))
        with self.assertRaises(Exception):
            self.store.decide_planning_suggestion(suggestion_id=row["id"], status="accepted", actor="x", **other)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
