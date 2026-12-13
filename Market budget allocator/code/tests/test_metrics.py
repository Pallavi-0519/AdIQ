import unittest
from datetime import date

from campaign_agent.data import EvidenceBundle, MarketingRequest
from campaign_agent.metrics import analyze_candidates


class CandidateMetricsTests(unittest.TestCase):
    def request(self, **overrides):
        values = {
            "case_id": "case_1",
            "campaign_id": "campaign_1",
            "question": "",
            "as_of": date(2026, 1, 10),
            "decision_deadline": date(2026, 1, 12),
            "budget_usd": 100,
            "objective": "cost_per_outcome",
            "success_event": "purchase",
            "outcome_value_usd": None,
            "incentive_cost_usd": None,
            "secondary_metric": "return_rate",
            "secondary_operator": "<=",
            "secondary_limit_pct": 10,
            "raw": {},
        }
        values.update(overrides)
        return MarketingRequest(**values)

    def bundle(self, outcomes, secondaries, request=None):
        return EvidenceBundle(
            request=request or self.request(),
            brief="",
            scopes=[{"scope_id": "scope_1", "eligible": 1}],
            deliveries=[
                {"delivery_id": "delivery_1", "scope_id": "scope_1", "ad_id": "ad_1", "spend_usd": 20},
                {"delivery_id": "delivery_2", "scope_id": "scope_1", "ad_id": "ad_1", "spend_usd": 30},
            ],
            ads=[
                {
                    "ad_id": "ad_1",
                    "campaign_id": "campaign_1",
                    "ad_source": "campaign",
                }
            ],
            outcomes=outcomes,
            secondaries=secondaries,
            limits=[],
            ab_tests=[],
            video_segments=[],
        )

    @staticmethod
    def outcome(report_id, delivery_id, count, settles_on="2026-01-10"):
        return {
            "report_id": report_id,
            "delivery_id": delivery_id,
            "event": "purchase",
            "stage": "outcome",
            "count": count,
            "reported_on": "2026-01-09",
            "settles_on": settles_on,
        }

    @staticmethod
    def secondary(
        report_id,
        delivery_id,
        numerator,
        denominator,
        settles_on="2026-01-10",
        window_days=None,
        metric="return_rate",
    ):
        row = {
            "report_id": report_id,
            "delivery_id": delivery_id,
            "metric": metric,
            "numerator": numerator,
            "denominator": denominator,
            "reported_on": "2026-01-09",
            "settles_on": settles_on,
        }
        if window_days is not None:
            row["window_days"] = window_days
        return row

    def test_pools_counts_and_enforces_inclusive_limit(self):
        bundle = self.bundle(
            [self.outcome("out_1", "delivery_1", 4), self.outcome("out_2", "delivery_2", 6)],
            [
                self.secondary("sec_1", "delivery_1", 1, 10),
                self.secondary("sec_2", "delivery_2", 1, 10),
            ],
        )
        [candidate] = analyze_candidates(bundle)
        self.assertEqual(candidate.qualifying_outcomes, 10)
        self.assertEqual(candidate.primary.value, 5)
        self.assertEqual(candidate.secondary.value, 10)
        self.assertTrue(candidate.meets_limit)
        self.assertTrue(candidate.supported)

    def test_pending_report_is_not_coerced_to_zero_or_approved(self):
        bundle = self.bundle(
            [self.outcome("out_1", "delivery_1", None, "2026-01-11")],
            [self.secondary("sec_1", "delivery_1", None, None, "2026-01-11")],
        )
        [candidate] = analyze_candidates(bundle)
        self.assertIsNone(candidate.qualifying_outcomes)
        self.assertEqual(candidate.primary.status, "pending")
        self.assertEqual(candidate.secondary.status, "pending")
        self.assertIsNone(candidate.meets_limit)
        self.assertFalse(candidate.supported)

    def test_missing_delivery_report_is_unavailable_not_zero(self):
        bundle = self.bundle(
            [self.outcome("out_1", "delivery_1", 4)],
            [self.secondary("sec_1", "delivery_1", 1, 10)],
        )
        [candidate] = analyze_candidates(bundle)
        self.assertIsNone(candidate.qualifying_outcomes)
        self.assertEqual(candidate.primary.status, "unavailable")
        self.assertEqual(candidate.secondary.status, "unavailable")

    def test_funnel_stage_is_not_counted_as_a_qualifying_outcome(self):
        bundle = self.bundle(
            [
                self.outcome("out_1", "delivery_1", 4),
                {
                    **self.outcome("funnel_1", "delivery_1", 900, "2026-01-10"),
                    "stage": "funnel",
                },
                self.outcome("out_2", "delivery_2", 6),
            ],
            [
                self.secondary("sec_1", "delivery_1", 1, 10),
                self.secondary("sec_2", "delivery_2", 1, 10),
            ],
        )
        [candidate] = analyze_candidates(bundle)
        self.assertEqual(candidate.qualifying_outcomes, 10)

    def test_confirmed_zero_outcomes_have_undefined_cost(self):
        bundle = self.bundle(
            [self.outcome("out_1", "delivery_1", 0), self.outcome("out_2", "delivery_2", 0)],
            [
                self.secondary("sec_1", "delivery_1", 0, 0),
                self.secondary("sec_2", "delivery_2", 0, 0),
            ],
        )
        [candidate] = analyze_candidates(bundle)
        self.assertEqual(candidate.qualifying_outcomes, 0)
        self.assertEqual(candidate.primary.status, "unavailable")
        self.assertIsNone(candidate.primary.value)
        self.assertEqual(candidate.secondary.status, "unavailable")
        self.assertIsNone(candidate.meets_limit)

    def test_rounding_does_not_turn_a_failed_boundary_into_a_pass(self):
        request = self.request(
            secondary_operator=">=",
            secondary_limit_pct=99.01,
        )
        bundle = self.bundle(
            [self.outcome("out_1", "delivery_1", 4), self.outcome("out_2", "delivery_2", 6)],
            [
                self.secondary("sec_1", "delivery_1", 0, 1),
                self.secondary("sec_2", "delivery_2", 100, 100),
            ],
            request=request,
        )
        [candidate] = analyze_candidates(bundle)
        self.assertEqual(candidate.secondary.value, 99.01)
        self.assertFalse(candidate.meets_limit)

    def test_per_ad_contribution_explicitly_given_in_request_is_used(self):
        request = self.request(
            objective="net_value",
            raw={"question": "Signed contribution: $22 per qualifying unit for ad_1."},
        )
        bundle = self.bundle(
            [self.outcome("out_1", "delivery_1", 4), self.outcome("out_2", "delivery_2", 6)],
            [
                self.secondary("sec_1", "delivery_1", 1, 10),
                self.secondary("sec_2", "delivery_2", 1, 10),
            ],
            request=request,
        )
        [candidate] = analyze_candidates(bundle)
        self.assertEqual(candidate.primary.value, 170)

    def test_unresolved_cohort_uses_adverse_worst_case_for_constraint(self):
        request = self.request(
            question=(
                "The audit covers a fixed 100-checkout cohort: 98 have been adjudicated "
                "and two are unresolved. Require the worst-case rate at or below 2%."
            ),
            secondary_limit_pct=2,
        )
        base = self.bundle(
            [self.outcome("out_1", "delivery_1", 4)],
            [self.secondary("sec_1", "delivery_1", 1, 98)],
            request=request,
        )
        bundle = EvidenceBundle(
            request=base.request,
            brief=base.brief,
            scopes=base.scopes,
            deliveries=base.deliveries[:1],
            ads=base.ads,
            outcomes=base.outcomes,
            secondaries=base.secondaries,
            limits=base.limits,
            ab_tests=base.ab_tests,
            video_segments=base.video_segments,
        )
        [candidate] = analyze_candidates(bundle)
        self.assertEqual(candidate.secondary.value, 1.02)
        self.assertFalse(candidate.meets_limit)
        self.assertFalse(candidate.supported)

    def test_short_observation_window_is_partial_and_cannot_pass_limit(self):
        request = self.request(
            secondary_metric="seven_day_uninstall_rate",
            secondary_limit_pct=20,
        )
        bundle = self.bundle(
            [self.outcome("out_1", "delivery_1", 4), self.outcome("out_2", "delivery_2", 6)],
            [
                self.secondary(
                    "sec_1", "delivery_1", 1, 10, window_days=3,
                    metric="seven_day_uninstall_rate",
                ),
                self.secondary(
                    "sec_2", "delivery_2", 1, 10, window_days=3,
                    metric="seven_day_uninstall_rate",
                ),
            ],
            request=request,
        )
        [candidate] = analyze_candidates(bundle)
        self.assertEqual(candidate.secondary.value, 10)
        self.assertEqual(candidate.secondary.status, "partial_window")
        self.assertIsNone(candidate.meets_limit)
        self.assertFalse(candidate.supported)


if __name__ == "__main__":
    unittest.main()
