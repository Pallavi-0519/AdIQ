import json
import unittest
from dataclasses import replace
from datetime import date

from campaign_agent.data import EvidenceBundle, MarketingRequest
from campaign_agent.planner import plan_case


class PlannerTests(unittest.TestCase):
    def request(self, budget=60):
        return MarketingRequest(
            case_id="case_1",
            campaign_id="campaign_1",
            question="",
            as_of=date(2026, 1, 10),
            decision_deadline=date(2026, 1, 12),
            budget_usd=budget,
            objective="cost_per_outcome",
            success_event="purchase",
            outcome_value_usd=None,
            incentive_cost_usd=None,
            secondary_metric="return_rate",
            secondary_operator="<=",
            secondary_limit_pct=10,
            raw={},
        )

    def bundle(self, include_secondary=True, eligible=1, scope_cap=40, ad_cap=25):
        return EvidenceBundle(
            request=self.request(),
            brief="# Campaign",
            scopes=[
                {
                    "scope_id": "scope_1",
                    "case_id": "case_1",
                    "region": "North",
                    "country": "US",
                    "audience": "Adults",
                    "eligible": eligible,
                    "max_spend_usd": scope_cap,
                }
            ],
            deliveries=[
                {
                    "delivery_id": "delivery_1",
                    "scope_id": "scope_1",
                    "delivery_date": "2026-01-01",
                    "spend_usd": 20,
                    "ad_id": "ad_1",
                }
            ],
            ads=[
                {
                    "ad_id": "ad_1",
                    "campaign_id": "campaign_1",
                    "ad_source": "campaign",
                    "ad_copy": "Verified offer",
                    "cta": "Learn more",
                    "media_path": "",
                }
            ],
            outcomes=[
                {
                    "report_id": "outcome_1",
                    "delivery_id": "delivery_1",
                    "event": "purchase",
                    "stage": "outcome",
                    "count": 4,
                    "reported_on": "2026-01-09",
                    "settles_on": "2026-01-10",
                }
            ],
            secondaries=(
                [
                    {
                        "report_id": "secondary_1",
                        "delivery_id": "delivery_1",
                        "metric": "return_rate",
                        "numerator": 1,
                        "denominator": 20,
                        "reported_on": "2026-01-09",
                        "settles_on": "2026-01-10",
                    }
                ]
                if include_secondary
                else []
            ),
            limits=[
                {
                    "limit_id": "limit_1",
                    "scope_id": "scope_1",
                    "ad_id": "ad_1",
                    "max_spend_usd": ad_cap,
                    "remaining_capacity": None,
                    "effective_on": "2026-01-01",
                    "reported_on": "2026-01-01",
                    "reason": "Signed placement cap",
                }
            ],
            ab_tests=[],
            video_segments=[],
        )

    def test_plan_respects_ad_cap_and_reconciles_budget(self):
        plan = plan_case(self.bundle())
        self.assertEqual(
            plan["allocations_json"],
            [{"ad_variant_id": "ad_1", "scope": {"scope_id": "scope_1"}, "allocation_usd": 25}],
        )
        self.assertEqual(plan["unallocated_budget_usd"], 35)
        self.assertTrue(plan["decision_metrics_json"][0]["secondary"]["meets_limit"])
        self.assertEqual(plan["decision_metrics_json"][0]["secondary"]["numerator"], 1)
        self.assertEqual(plan["decision_metrics_json"][0]["secondary"]["denominator"], 20)
        for field in (
            "allocations_json",
            "decision_metrics_json",
            "creative_recommendations_json",
            "comparisons_json",
            "evidence_refs_json",
        ):
            json.dumps(plan[field], allow_nan=False)

    def test_null_scope_cap_does_not_override_an_eligible_proven_candidate(self):
        plan = plan_case(self.bundle(scope_cap=None, ad_cap=25))
        self.assertEqual(plan["allocations_json"][0]["allocation_usd"], 25)
        self.assertEqual(plan["unallocated_budget_usd"], 35)

    def test_latest_effective_ad_limit_replaces_older_limit(self):
        bundle = self.bundle(ad_cap=25)
        bundle.limits.append(
            {
                "limit_id": "limit_2",
                "scope_id": "scope_1",
                "ad_id": "ad_1",
                "max_spend_usd": 40,
                "remaining_capacity": None,
                "effective_on": "2026-01-09",
                "reported_on": "2026-01-09",
                "reason": "Updated signed cap",
            }
        )
        plan = plan_case(bundle)
        self.assertEqual(plan["allocations_json"][0]["allocation_usd"], 40)

    def test_complete_block_is_not_partially_allocated_and_reports_projection(self):
        bundle = self.bundle()
        bundle = replace(
            bundle,
            request=replace(
                self.request(budget=60),
                question=(
                    "Book at most one complete block at its signed amount. "
                    "No partial blocks."
                ),
            ),
        )
        plan = plan_case(bundle)
        self.assertEqual(plan["allocations_json"][0]["allocation_usd"], 25)
        self.assertEqual(plan["unallocated_budget_usd"], 35)
        self.assertEqual(
            plan["decision_metrics_json"][0]["projection"]["qualifying_outcomes"],
            5,
        )

    def test_shared_ad_cap_is_applied_once_across_variants(self):
        bundle = self.bundle(ad_cap=40)
        bundle = replace(
            bundle,
            request=replace(
                bundle.request,
                question=(
                    "The shared cap covers ad_1 and ad_2 together. "
                    "The shared cap published and effective on 2026-01-08 was $50. "
                    "The shared cap published and effective on 2026-01-09 is $30."
                ),
            ),
        )
        bundle.deliveries.append(
            {
                "delivery_id": "delivery_2",
                "scope_id": "scope_1",
                "delivery_date": "2026-01-02",
                "spend_usd": 20,
                "ad_id": "ad_2",
            }
        )
        bundle.ads.append(
            {
                "ad_id": "ad_2",
                "campaign_id": "campaign_1",
                "ad_source": "campaign",
                "ad_copy": "Alternate",
                "cta": "Learn more",
                "media_path": "",
            }
        )
        bundle.outcomes.append(
            {
                "report_id": "outcome_2",
                "delivery_id": "delivery_2",
                "event": "purchase",
                "stage": "outcome",
                "count": 4,
                "reported_on": "2026-01-09",
                "settles_on": "2026-01-10",
            }
        )
        bundle.secondaries.append(
            {
                "report_id": "secondary_2",
                "delivery_id": "delivery_2",
                "metric": "return_rate",
                "numerator": 1,
                "denominator": 20,
                "reported_on": "2026-01-09",
                "settles_on": "2026-01-10",
            }
        )
        bundle.limits.append(
            {
                "limit_id": "limit_2",
                "scope_id": "scope_1",
                "ad_id": "ad_2",
                "max_spend_usd": 40,
                "remaining_capacity": None,
                "effective_on": "2026-01-01",
                "reported_on": "2026-01-01",
                "reason": "Variant cap",
            }
        )
        plan = plan_case(bundle)
        self.assertEqual(
            sum(row["allocation_usd"] for row in plan["allocations_json"]),
            30,
        )
        self.assertEqual(plan["unallocated_budget_usd"], 30)

    def test_ineligible_or_unverified_candidate_leaves_budget_unallocated(self):
        ineligible = plan_case(self.bundle(eligible=0))
        missing_secondary = plan_case(self.bundle(include_secondary=False))
        self.assertEqual(ineligible["allocations_json"], [])
        self.assertEqual(ineligible["unallocated_budget_usd"], 60)
        self.assertEqual(missing_secondary["allocations_json"], [])
        self.assertEqual(missing_secondary["unallocated_budget_usd"], 60)

    def test_follow_up_is_proposed_only_when_explicit_zero_outcome_condition_is_met(self):
        question = (
            "Recommend a follow-up creative test for ad_1 only if the current "
            "cohort has a settled count of zero."
        )
        bundle = replace(
            self.bundle(),
            request=replace(self.request(), question=question),
        )
        self.assertEqual(plan_case(bundle)["comparisons_json"], [])

        bundle.outcomes[0]["count"] = 0
        plan = plan_case(bundle)
        self.assertEqual(plan["allocations_json"], [])
        self.assertTrue(plan["comparisons_json"])
        self.assertIn("creative_recommendations_json", plan)
        self.assertTrue(plan["creative_recommendations_json"])

    def test_proposed_test_deadline_uses_only_relevant_test_duration(self):
        question = (
            "Recommend a follow-up creative test. Should the ad show a passing "
            "test result before the demo preview?"
        )
        bundle = replace(
            self.bundle(),
            request=replace(self.request(), question=question),
        )
        [proposal] = plan_case(bundle)["comparisons_json"]
        self.assertIsNone(proposal["test_duration_days"])
        self.assertEqual(proposal["available_days_before_deadline"], 2)
        self.assertFalse(proposal["fits_deadline"])

    def test_outcome_window_and_test_duration_are_compared_to_deadline(self):
        question = (
            "Propose a follow-up test. Run the test for two days, then allow "
            "the first qualifying result within seven days of the ad click."
        )
        bundle = replace(
            self.bundle(),
            request=replace(self.request(), question=question),
        )
        bundle.secondaries[0]["window_days"] = 3
        [proposal] = plan_case(bundle)["comparisons_json"]
        self.assertEqual(proposal["test_duration_days"], 9)
        self.assertEqual(proposal["available_days_before_deadline"], 2)
        self.assertFalse(proposal["fits_deadline"])

    def test_test_fitting_exactly_before_deadline_passes(self):
        question = "Recommend a follow-up test lasting two days."
        bundle = replace(
            self.bundle(),
            request=replace(self.request(), question=question),
        )
        [proposal] = plan_case(bundle)["comparisons_json"]
        self.assertEqual(proposal["test_duration_days"], 2)
        self.assertTrue(proposal["fits_deadline"])

    def test_secondary_measurement_window_is_part_of_test_duration(self):
        question = "Recommend a follow-up creative test."
        bundle = replace(
            self.bundle(),
            request=replace(self.request(), question=question),
        )
        bundle.secondaries[0]["window_days"] = 3
        [proposal] = plan_case(bundle)["comparisons_json"]
        self.assertEqual(proposal["test_duration_days"], 3)
        self.assertEqual(proposal["available_days_before_deadline"], 2)
        self.assertFalse(proposal["fits_deadline"])

    def test_test_awaiting_approval_cannot_be_confirmed_to_fit_deadline(self):
        question = "Recommend a follow-up creative test; it is awaiting approval."
        bundle = replace(
            self.bundle(),
            request=replace(self.request(), question=question),
        )
        bundle.secondaries[0]["window_days"] = 1
        [proposal] = plan_case(bundle)["comparisons_json"]
        self.assertEqual(proposal["test_duration_days"], 1)
        self.assertFalse(proposal["fits_deadline"])

    def test_reversed_order_stress_shows_net_value_impact(self):
        question = "Show the dollar impact if one credited order were reversed."
        bundle = replace(
            self.bundle(),
            request=replace(
                self.request(),
                question=question,
                objective="net_value",
                outcome_value_usd=42,
            ),
        )
        primary = plan_case(bundle)["decision_metrics_json"][0]["primary"]
        self.assertEqual(primary["one_outcome_reversal"]["revised_value"], 106)
        self.assertEqual(primary["one_outcome_reversal"]["change_usd"], -42)

    def test_pending_candidate_rationale_says_when_to_revisit_and_what_must_clear(self):
        question = "The pending variant may be revisited before the deadline."
        bundle = replace(
            self.bundle(include_secondary=False),
            request=replace(self.request(), question=question),
        )
        bundle.secondaries.append(
            {
                "report_id": "secondary_pending",
                "delivery_id": "delivery_1",
                "metric": "return_rate",
                "numerator": None,
                "denominator": None,
                "reported_on": "2026-01-10",
                "settles_on": "2026-01-11",
            }
        )
        rationale = plan_case(bundle)["rationale"]
        self.assertIn("2026-01-11", rationale)
        self.assertIn("<= 10%", rationale)


if __name__ == "__main__":
    unittest.main()
