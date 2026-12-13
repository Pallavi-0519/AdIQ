import csv
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

from campaign_agent.data import CampaignData, DataError, MarketingRequest, load_requests


DATABASE_SCHEMAS = {
    "ads.sqlite": """
        CREATE TABLE ads (
            ad_id TEXT, campaign_id TEXT, ad_copy TEXT, cta TEXT, media_path TEXT,
            ad_source TEXT, brand TEXT
        )
    """,
    "case_scopes.sqlite": """
        CREATE TABLE case_scopes (
            scope_id TEXT, case_id TEXT, country TEXT, region TEXT, audience TEXT,
            platform TEXT, channel TEXT, eligible INTEGER, max_spend_usd REAL
        )
    """,
    "delivery_report.sqlite": """
        CREATE TABLE delivery_report (
            delivery_id TEXT, scope_id TEXT, delivery_date TEXT, impressions INTEGER,
            clicks INTEGER, interactions INTEGER, video_starts INTEGER, spend_usd REAL,
            ad_id TEXT
        )
    """,
    "outcome_reports.sqlite": """
        CREATE TABLE outcome_reports (
            report_id TEXT, delivery_id TEXT, event TEXT, stage TEXT, count INTEGER,
            reported_on TEXT, settles_on TEXT, measurement_definition TEXT
        )
    """,
    "secondary_reports.sqlite": """
        CREATE TABLE secondary_reports (
            report_id TEXT, delivery_id TEXT, metric TEXT, numerator INTEGER,
            denominator INTEGER, window_days INTEGER, reported_on TEXT, settles_on TEXT
        )
    """,
    "ad_limits.sqlite": """
        CREATE TABLE ad_limits (
            limit_id TEXT, scope_id TEXT, ad_id TEXT, max_spend_usd REAL,
            remaining_capacity REAL, effective_on TEXT, reported_on TEXT, reason TEXT
        )
    """,
    "ab_tests.sqlite": """
        CREATE TABLE ab_tests (
            comparison_id TEXT, arm_id TEXT, delivery_id TEXT, assignment_method TEXT,
            changed_element TEXT, held_fixed TEXT, reported_on TEXT
        )
    """,
    "video_segment_metrics.sqlite": """
        CREATE TABLE video_segment_metrics (
            segment_report_id TEXT, delivery_id TEXT, segment_start_ms INTEGER,
            segment_end_ms INTEGER, playbacks_at_start INTEGER, playbacks_at_end INTEGER,
            cta_clicks INTEGER, reported_on TEXT
        )
    """,
}


class CampaignDataTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.dataset_dir = Path(self.temporary_directory.name)
        (self.dataset_dir / "campaign_briefs").mkdir()
        (self.dataset_dir / "campaign_briefs" / "client.md").write_text(
            "# Client\n- **Campaign ID** `campaign_1`\n", encoding="utf-8"
        )
        (self.dataset_dir / "media").mkdir()
        for filename, schema in DATABASE_SCHEMAS.items():
            connection = sqlite3.connect(self.dataset_dir / filename)
            connection.executescript(schema)
            connection.close()

    def tearDown(self):
        self.temporary_directory.cleanup()

    @staticmethod
    def request(as_of="2026-01-02"):
        return MarketingRequest(
            case_id="case_1",
            campaign_id="campaign_1",
            question="",
            as_of=date.fromisoformat(as_of),
            decision_deadline=date(2026, 1, 5),
            budget_usd=100,
            objective="cost_per_outcome",
            success_event="purchase",
            outcome_value_usd=None,
            incentive_cost_usd=None,
            secondary_metric="return_rate",
            secondary_operator="<=",
            secondary_limit_pct=10,
            raw={},
        )

    def insert(self, filename, sql, values):
        connection = sqlite3.connect(self.dataset_dir / filename)
        connection.execute(sql, values)
        connection.commit()
        connection.close()

    def test_request_evidence_is_joined_and_cut_off_by_report_and_delivery_date(self):
        self.insert("case_scopes.sqlite", "INSERT INTO case_scopes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("scope_1", "case_1", "US", "North", "Adults", "mobile", "social", 1, 80))
        self.insert("delivery_report.sqlite", "INSERT INTO delivery_report VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("delivery_1", "scope_1", "2026-01-01", 100, 10, 5, 0, 20, "ad_1"))
        self.insert("delivery_report.sqlite", "INSERT INTO delivery_report VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("delivery_future", "scope_1", "2026-01-03", 100, 10, 5, 0, 15, "ad_1"))
        self.insert("ads.sqlite", "INSERT INTO ads VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("ad_1", "campaign_1", "Copy", "Shop now", "", "campaign", "Brand"))
        self.insert("outcome_reports.sqlite", "INSERT INTO outcome_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("outcome_1", "delivery_1", "purchase", "outcome", 4, "2026-01-02", "2026-01-02", "receipt"))
        self.insert("outcome_reports.sqlite", "INSERT INTO outcome_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("outcome_future", "delivery_1", "purchase", "outcome", 9, "2026-01-03", "2026-01-03", "receipt"))

        with CampaignData(self.dataset_dir) as data:
            bundle = data.get_evidence(self.request())
            self.assertEqual([row["delivery_id"] for row in bundle.deliveries], ["delivery_1"])
            self.assertEqual([row["report_id"] for row in bundle.outcomes], ["outcome_1"])
            self.assertEqual(bundle.ads[0]["ad_id"], "ad_1")
            self.assertIn("campaign_1", bundle.brief)
            with self.assertRaises(sqlite3.OperationalError):
                data._connections["ads"].execute(
                    "INSERT INTO ads VALUES ('bad', 'campaign_1', '', '', '', 'campaign', 'Brand')"
                )

    def test_missing_database_table_is_reported_at_startup(self):
        connection = sqlite3.connect(self.dataset_dir / "ads.sqlite")
        connection.execute("DROP TABLE ads")
        connection.close()
        with self.assertRaisesRegex(DataError, "does not contain expected table"):
            CampaignData(self.dataset_dir)

    def test_peer_delivery_is_retrieved_for_context_but_its_scope_is_not_eligible(self):
        self.insert("case_scopes.sqlite", "INSERT INTO case_scopes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("scope_client", "case_1", "US", "North", "Adults", "mobile", "social", 1, 80))
        self.insert("case_scopes.sqlite", "INSERT INTO case_scopes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("scope_peer", None, "US", "South", "Adults", "mobile", "social", None, None))
        self.insert("ads.sqlite", "INSERT INTO ads VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("ad_peer", "campaign_1", "Peer offer", "Shop now", "", "peer", "Peer"))
        self.insert("delivery_report.sqlite", "INSERT INTO delivery_report VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("delivery_peer", "scope_peer", "2026-01-01", 100, 10, 5, 0, 10, "ad_peer"))
        with CampaignData(self.dataset_dir) as data:
            bundle = data.get_evidence(self.request())
        self.assertIn("delivery_peer", {row["delivery_id"] for row in bundle.deliveries})
        peer_scope = next(row for row in bundle.scopes if row["scope_id"] == "scope_peer")
        self.assertIsNone(peer_scope["eligible"])

    def test_creative_lookup_returns_catalog_content_and_safe_asset_availability(self):
        (self.dataset_dir / "media" / "creative.jpg").write_bytes(b"synthetic asset")
        self.insert("ads.sqlite", "INSERT INTO ads VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("ad_1", "campaign_1", "Copy", "Shop now", "media/creative.jpg", "campaign", "Brand"))
        with CampaignData(self.dataset_dir) as data:
            creative = data.get_creative_details("ad_1")
        self.assertEqual(creative["ad_copy"], "Copy")
        self.assertEqual(creative["cta"], "Shop now")
        self.assertTrue(creative["media_exists"])

    def test_csv_loader_rejects_duplicate_case_ids(self):
        path = self.dataset_dir / "requests.csv"
        fields = [
            "case_id", "campaign_id", "question", "as_of", "decision_deadline",
            "budget_usd", "objective", "success_event", "outcome_value_usd",
            "incentive_cost_usd", "secondary_metric", "secondary_operator",
            "secondary_limit_pct",
        ]
        row = {
            "case_id": "case_1",
            "campaign_id": "campaign_1",
            "question": "",
            "as_of": "2026-01-01",
            "decision_deadline": "2026-01-02",
            "budget_usd": "10",
            "objective": "cost_per_outcome",
            "success_event": "purchase",
            "outcome_value_usd": "",
            "incentive_cost_usd": "",
            "secondary_metric": "return_rate",
            "secondary_operator": "<=",
            "secondary_limit_pct": "10",
        }
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerow(row)
            writer.writerow(row)
        with self.assertRaisesRegex(DataError, "Duplicate case_id"):
            load_requests(path)


if __name__ == "__main__":
    unittest.main()
