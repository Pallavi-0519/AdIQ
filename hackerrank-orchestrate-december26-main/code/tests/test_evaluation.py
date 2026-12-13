import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from evaluation.main import (
    _check_creative_and_comparison_semantics,
    _check_output_format,
    _check_pending_and_zero_types,
    _parse_json_columns,
    _audit_test_duration_days,
    _independent_counts,
    _independent_primary,
    _independent_rate,
)


class IndependentEvaluationTests(unittest.TestCase):
    def test_confirmed_zero_is_not_missing(self):
        report = {"count": 0, "settles_on": "2026-01-02"}
        self.assertEqual(
            _independent_counts([report], "2026-01-02", "count"),
            (0, "confirmed"),
        )
        self.assertEqual(
            _independent_counts([None], "2026-01-02", "count"),
            (None, "unavailable"),
        )

    def test_partial_window_rate_keeps_counts_but_is_not_confirmed(self):
        report = {
            "numerator": 1,
            "denominator": 20,
            "window_days": 3,
            "settles_on": "2026-01-02",
        }
        self.assertEqual(
            _independent_rate(
                [report], "2026-01-02", "seven_day_uninstall_rate"
            ),
            (1, 20, "partial_window"),
        )

    def test_primary_metrics_are_recomputed_from_report_totals(self):
        self.assertEqual(
            _independent_primary(
                "cost_per_outcome", 50, 10, "confirmed", None, None
            ),
            (5, "confirmed"),
        )
        self.assertEqual(
            _independent_primary("net_value", 50, 10, "confirmed", 22, 2),
            (150, "confirmed"),
        )

    def test_output_format_rejects_invalid_utf8(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output.csv"
            path.write_bytes(b"case_id\xff")
            issues = _check_output_format(path)
            self.assertTrue(any("not valid UTF-8" in issue for issue in issues))

    def test_output_format_rejects_crlf_and_noncompact_json(self):
        header = (
            "case_id,allocations_json,unallocated_budget_usd,"
            "decision_metrics_json,creative_recommendations_json,"
            "comparisons_json,evidence_refs_json,rationale\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output.csv"
            path.write_bytes(
                (header + 'case_1,"[]",0.00,"[]","[]","[]","[]","ok"\r\n').encode("utf-8")
            )
            issues = _check_output_format(path)
            self.assertTrue(any("CR line endings" in issue for issue in issues))

            path.write_text(
                header + 'case_1,"[ ]",0.00,"[]","[]","[]","[]","ok"\n',
                encoding="utf-8",
                newline="\n",
            )
            issues = _check_output_format(path)
            self.assertTrue(any("not compact" in issue for issue in issues))

    def test_pending_and_confirmed_zero_types(self):
        parsed = {
            "decision_metrics_json": [
                {
                    "ad_variant_id": "ad_1",
                    "scope": {"scope_id": "scope_1"},
                    "qualifying_outcomes": 0,
                    "primary": {"status": "unavailable", "value": None},
                    "secondary": {"status": "pending", "value": None},
                },
                {
                    "ad_variant_id": "ad_2",
                    "scope": {"scope_id": "scope_2"},
                    "qualifying_outcomes": True,
                    "primary": {"status": "confirmed", "value": 1},
                    "secondary": {"status": "confirmed", "value": 2},
                },
            ],
        }
        bundle = SimpleNamespace(
            outcomes=[],
            secondaries=[],
            request=SimpleNamespace(
                question="",
                objective="cost_per_outcome",
                secondary_metric="return_rate",
            ),
        )
        issues = _check_pending_and_zero_types(bundle, parsed)
        self.assertTrue(
            any("qualifying_outcomes" in issue for issue in issues)
        )

        parsed["decision_metrics_json"][1]["qualifying_outcomes"] = 0
        parsed["decision_metrics_json"][1]["primary"]["status"] = "unavailable"
        parsed["decision_metrics_json"][1]["primary"]["value"] = 1
        issues = _check_pending_and_zero_types(bundle, parsed)
        self.assertTrue(any("unavailable value must be null" in issue for issue in issues))

    def test_semantic_validation_accepts_complete_proposed_test(self):
        bundle = SimpleNamespace(
            request=SimpleNamespace(
                case_id="case_test",
                campaign_id="campaign_test",
                question=(
                    "Test a new opening for 3 days at $25 per arm with a "
                    "$10 one-time fee and report before the deadline."
                ),
                as_of=date(2026, 1, 1),
                decision_deadline=date(2026, 1, 4),
                objective="cost_per_outcome",
                secondary_metric="return_rate",
            ),
            ads=[{"ad_id": "ad_1"}],
            scopes=[],
            deliveries=[],
            outcomes=[],
            secondaries=[],
            limits=[],
            video_segments=[],
            ab_tests=[],
        )
        parsed = {
            "creative_recommendations_json": [
                {
                    "ad_variant_id": "ad_1",
                    "element": "video opening",
                    "proposed_change": "Open with the later segment",
                    "reference": "00:03–00:04",
                    "source_id": "ad_1",
                }
            ],
            "comparisons_json": [
                {
                    "status": "proposed",
                    "comparison_id": None,
                    "arms": ["Current", "Test"],
                    "varied": ["opening segment"],
                    "held_fixed": ["audience", "placement", "offer", "delivery dates", "arm spend"],
                    "decision_rule": (
                        "Switch only if the test lowers cost per qualifying outcome "
                        "and return_rate meets <= 10% after both arms settle."
                    ),
                    "estimated_cost_usd": 60,
                    "available_for_test_usd": 100,
                    "fits_budget": True,
                    "test_duration_days": 3,
                    "available_days_before_deadline": 3,
                    "fits_deadline": True,
                }
            ],
        }
        issues = _check_creative_and_comparison_semantics(bundle, parsed)
        self.assertEqual(issues, [])

    def test_audit_duration_ignores_creative_ordering_and_counts_followup_periods(self):
        self.assertIsNone(
            _audit_test_duration_days(
                "Should the ad show a passing test result before the demo preview?"
            )
        )
        self.assertEqual(
            _audit_test_duration_days(
                "Run the test for two days, then allow the first result "
                "within seven days of the ad click."
            ),
            9,
        )

    def test_json_validation_rejects_boolean_allocation_values(self):
        row = {
            "allocations_json": '[{"ad_variant_id":"ad_1","scope":{"scope_id":"scope_1"},"allocation_usd":true}]',
            "unallocated_budget_usd": "10",
            "decision_metrics_json": "[]",
            "creative_recommendations_json": "[]",
            "comparisons_json": "[]",
            "evidence_refs_json": "[]",
        }
        parsed, issues = _parse_json_columns(row)
        self.assertIsNone(parsed)
        self.assertTrue(any("allocation objects require" in issue for issue in issues))

    def test_semantic_validation_rejects_invalid_creative_and_comparisons(self):
        bundle = SimpleNamespace(
            request=SimpleNamespace(
                case_id="case_test",
                campaign_id="campaign_test",
                question=(
                    "At $25 per arm with a $10 one-time fee, test a new opening "
                    "within 3 days and before the deadline."
                ),
                as_of=date(2026, 1, 1),
                decision_deadline=date(2026, 1, 4),
                objective="cost_per_outcome",
                secondary_metric="return_rate",
            ),
            ads=[{"ad_id": "ad_1"}],
            scopes=[],
            deliveries=[],
            outcomes=[],
            secondaries=[],
            limits=[],
            video_segments=[],
            ab_tests=[],
        )
        parsed = {
            "creative_recommendations_json": [
                {"ad_variant_id": "ad_unknown", "element": "", "proposed_change": ""}
            ],
            "comparisons_json": [
                {
                    "status": "proposed",
                    "comparison_id": None,
                    "arms": ["Current", "Test"],
                    "varied": ["opening"],
                    "held_fixed": ["audience"],
                    "decision_rule": "Choose the best-looking edit.",
                    "test_duration_days": None,
                    "available_days_before_deadline": 3,
                    "fits_deadline": False,
                }
            ],
        }
        issues = _check_creative_and_comparison_semantics(bundle, parsed)
        self.assertTrue(any("unknown or invalid ad_variant_id" in issue for issue in issues))
        self.assertTrue(any("non-empty element" in issue for issue in issues))
        self.assertTrue(any("estimated test cost" in issue.lower() or "test prices" in issue for issue in issues))
        self.assertTrue(any("switch or rollout" in issue for issue in issues))


if __name__ == "__main__":
    unittest.main()
