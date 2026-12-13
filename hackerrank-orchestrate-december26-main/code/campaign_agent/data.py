"""Read-only retrieval of campaign briefs and challenge evidence."""

from __future__ import annotations

import csv
import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Iterable


REQUEST_COLUMNS = {
    "case_id",
    "campaign_id",
    "question",
    "as_of",
    "decision_deadline",
    "budget_usd",
    "objective",
    "success_event",
    "outcome_value_usd",
    "incentive_cost_usd",
    "secondary_metric",
    "secondary_operator",
    "secondary_limit_pct",
}

DATABASES = {
    "ads": ("ads.sqlite", "ads", {"ad_id", "campaign_id", "ad_copy", "cta", "media_path", "ad_source", "brand"}),
    "scopes": (
        "case_scopes.sqlite",
        "case_scopes",
        {"scope_id", "case_id", "country", "region", "audience", "platform",
         "channel", "eligible", "max_spend_usd"},
    ),
    "deliveries": (
        "delivery_report.sqlite",
        "delivery_report",
        {"delivery_id", "scope_id", "delivery_date", "impressions", "clicks",
         "interactions", "video_starts", "spend_usd", "ad_id"},
    ),
    "outcomes": (
        "outcome_reports.sqlite",
        "outcome_reports",
        {"report_id", "delivery_id", "event", "stage", "count", "reported_on",
         "settles_on", "measurement_definition"},
    ),
    "secondaries": (
        "secondary_reports.sqlite",
        "secondary_reports",
        {"report_id", "delivery_id", "metric", "numerator", "denominator",
         "window_days", "reported_on", "settles_on"},
    ),
    "limits": (
        "ad_limits.sqlite",
        "ad_limits",
        {"limit_id", "scope_id", "ad_id", "max_spend_usd", "remaining_capacity",
         "effective_on", "reported_on", "reason"},
    ),
    "ab_tests": (
        "ab_tests.sqlite",
        "ab_tests",
        {"comparison_id", "arm_id", "delivery_id", "assignment_method", "changed_element", "held_fixed", "reported_on"},
    ),
    "video_segments": (
        "video_segment_metrics.sqlite",
        "video_segment_metrics",
        {"segment_report_id", "delivery_id", "segment_start_ms", "segment_end_ms",
         "playbacks_at_start", "playbacks_at_end", "cta_clicks", "reported_on"},
    ),
}


class DataError(ValueError):
    """Raised when challenge inputs do not match their documented structure."""


@dataclass(frozen=True)
class MarketingRequest:
    case_id: str
    campaign_id: str
    question: str
    as_of: date
    decision_deadline: date
    budget_usd: float
    objective: str
    success_event: str
    outcome_value_usd: float | None
    incentive_cost_usd: float | None
    secondary_metric: str
    secondary_operator: str
    secondary_limit_pct: float | None
    raw: dict[str, str]

    @classmethod
    def from_row(cls, row: dict[str, str]) -> "MarketingRequest":
        def optional_float(name: str) -> float | None:
            value = row.get(name, "").strip()
            return float(value) if value else None

        try:
            return cls(
                case_id=row["case_id"].strip(),
                campaign_id=row["campaign_id"].strip(),
                question=row["question"],
                as_of=date.fromisoformat(row["as_of"]),
                decision_deadline=date.fromisoformat(row["decision_deadline"]),
                budget_usd=float(row["budget_usd"]),
                objective=row["objective"].strip(),
                success_event=row["success_event"].strip(),
                outcome_value_usd=optional_float("outcome_value_usd"),
                incentive_cost_usd=optional_float("incentive_cost_usd"),
                secondary_metric=row["secondary_metric"].strip(),
                secondary_operator=row["secondary_operator"].strip(),
                secondary_limit_pct=optional_float("secondary_limit_pct"),
                raw=dict(row),
            )
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise DataError(f"Invalid request row {row.get('case_id', '<unknown>')}: {exc}") from exc


@dataclass(frozen=True)
class EvidenceBundle:
    request: MarketingRequest
    brief: str
    scopes: list[dict[str, Any]]
    deliveries: list[dict[str, Any]]
    ads: list[dict[str, Any]]
    outcomes: list[dict[str, Any]]
    secondaries: list[dict[str, Any]]
    limits: list[dict[str, Any]]
    ab_tests: list[dict[str, Any]]
    video_segments: list[dict[str, Any]]


def load_requests(path: Path) -> list[MarketingRequest]:
    """Load requests in source order and reject missing columns or duplicate IDs."""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = REQUEST_COLUMNS.difference(reader.fieldnames or [])
        if missing:
            raise DataError(f"Request CSV is missing columns: {', '.join(sorted(missing))}")
        requests = [MarketingRequest.from_row(row) for row in reader]

    seen: set[str] = set()
    for request in requests:
        if not request.case_id:
            raise DataError("Request CSV contains an empty case_id")
        if request.case_id in seen:
            raise DataError(f"Duplicate case_id in request CSV: {request.case_id}")
        if not math.isfinite(request.budget_usd) or request.budget_usd < 0:
            raise DataError(f"Invalid budget for {request.case_id}")
        for field_name in ("outcome_value_usd", "incentive_cost_usd", "secondary_limit_pct"):
            field_value = getattr(request, field_name)
            if field_value is not None and not math.isfinite(field_value):
                raise DataError(f"Non-finite {field_name} for {request.case_id}")
        seen.add(request.case_id)
    return requests


class CampaignData:
    """Read-only database facade for request-specific campaign evidence."""

    def __init__(self, dataset_dir: Path):
        self.dataset_dir = Path(dataset_dir).resolve()
        self._connections: dict[str, sqlite3.Connection] = {}
        self._briefs = self._index_briefs()
        try:
            for key, (filename, table, required_columns) in DATABASES.items():
                db_path = self.dataset_dir / filename
                if not db_path.is_file():
                    raise DataError(f"Required challenge database not found: {db_path}")
                connection = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
                connection.row_factory = sqlite3.Row
                self._connections[key] = connection
                self._validate_table(connection, filename, table, required_columns)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        for connection in self._connections.values():
            connection.close()
        self._connections.clear()

    def __enter__(self) -> "CampaignData":
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self.close()

    def get_brief(self, campaign_id: str) -> str:
        """Return the exact markdown brief for a campaign; never synthesize one."""
        try:
            return self._briefs[campaign_id].read_text(encoding="utf-8")
        except KeyError as exc:
            raise DataError(f"No campaign brief found for {campaign_id}") from exc

    def get_creative_details(self, ad_id: str) -> dict[str, Any]:
        """Return catalog copy and the safe, dataset-relative media asset path."""
        matches = self._select("ads", "ad_id = ?", (ad_id,))
        if not matches:
            raise DataError(f"No creative found for {ad_id}")
        creative = matches[0]
        media_path = creative["media_path"]
        if media_path:
            media_root = (self.dataset_dir / "media").resolve()
            asset_path = (self.dataset_dir / media_path).resolve()
            try:
                asset_path.relative_to(media_root)
            except ValueError as exc:
                raise DataError(f"Creative media path escapes the media directory: {ad_id}") from exc
            creative["media_exists"] = asset_path.is_file()
        else:
            creative["media_exists"] = False
        return creative

    def get_campaign_performance(self, request: MarketingRequest) -> dict[str, Any]:
        """Retrieve cutoff-bounded delivery, outcome, secondary, and limit records."""
        bundle = self.get_evidence(request)
        return {
            "deliveries": bundle.deliveries,
            "outcomes": bundle.outcomes,
            "secondaries": bundle.secondaries,
            "limits": bundle.limits,
        }

    def get_evidence(self, request: MarketingRequest) -> EvidenceBundle:
        case_scopes = self._select("scopes", "case_id = ?", (request.case_id,))
        case_scope_ids = sorted({row["scope_id"] for row in case_scopes})
        campaign_ads = self._select("ads", "campaign_id = ?", (request.campaign_id,))
        peer_ad_ids = sorted(
            {row["ad_id"] for row in campaign_ads if row["ad_source"] == "peer"}
        )
        explicitly_referenced_deliveries = sorted(
            set(re.findall(r"\bdelivery_[A-Za-z0-9_-]+\b", request.question))
        )
        deliveries_by_id = {
            row["delivery_id"]: row
            for row in [
                *self._select_in("deliveries", "scope_id", case_scope_ids),
                *self._select_in("deliveries", "ad_id", peer_ad_ids),
                *self._select_in(
                    "deliveries", "delivery_id", explicitly_referenced_deliveries
                ),
            ]
        }
        deliveries = list(deliveries_by_id.values())
        deliveries = [
            row for row in deliveries if row["delivery_date"] <= request.as_of.isoformat()
        ]
        scope_ids = sorted({row["scope_id"] for row in deliveries})
        scopes_by_id = {
            row["scope_id"]: row
            for row in [
                *case_scopes,
                *self._select_in("scopes", "scope_id", scope_ids),
            ]
        }
        scopes = list(scopes_by_id.values())
        delivery_ids = sorted({row["delivery_id"] for row in deliveries})
        ad_ids = sorted({row["ad_id"] for row in deliveries})

        ads = self._select_in("ads", "ad_id", ad_ids)
        ads_by_id = {row["ad_id"]: row for row in [*ads, *campaign_ads]}
        ads_by_id = {
            ad_id: (
                self.get_creative_details(ad_id)
                if ad.get("media_path")
                else {**ad, "media_exists": False}
            )
            for ad_id, ad in ads_by_id.items()
        }

        outcomes = self._select_in("outcomes", "delivery_id", delivery_ids)
        secondaries = self._select_in("secondaries", "delivery_id", delivery_ids)
        ab_tests = self._select_in("ab_tests", "delivery_id", delivery_ids)
        video_segments = self._select_in("video_segments", "delivery_id", delivery_ids)

        limits = self._select("limits", "reported_on <= ?", (request.as_of.isoformat(),))
        limits = [
            row
            for row in limits
            if (
                row["scope_id"] in scope_ids
                or (
                    row["scope_id"] is None
                    and row["ad_id"] is not None
                    and row["ad_id"] in ads_by_id
                )
            )
            and (row["ad_id"] is None or row["ad_id"] in ads_by_id)
            and (row["effective_on"] is None or row["effective_on"] <= request.as_of.isoformat())
        ]

        cutoff = request.as_of.isoformat()
        outcomes = [row for row in outcomes if row["reported_on"] <= cutoff]
        secondaries = [row for row in secondaries if row["reported_on"] <= cutoff]
        ab_tests = [row for row in ab_tests if row["reported_on"] <= cutoff]
        video_segments = [row for row in video_segments if row["reported_on"] <= cutoff]

        return EvidenceBundle(
            request=request,
            brief=self.get_brief(request.campaign_id),
            scopes=scopes,
            deliveries=deliveries,
            ads=list(ads_by_id.values()),
            outcomes=outcomes,
            secondaries=secondaries,
            limits=limits,
            ab_tests=ab_tests,
            video_segments=video_segments,
        )

    def _index_briefs(self) -> dict[str, Path]:
        directory = self.dataset_dir / "campaign_briefs"
        if not directory.is_dir():
            raise DataError(f"Campaign brief directory not found: {directory}")
        result: dict[str, Path] = {}
        pattern = re.compile(r"^\s*-\s*\*\*Campaign ID\*\*\s+`([^`]+)`\s*$", re.MULTILINE)
        for path in sorted(directory.glob("*.md")):
            match = pattern.search(path.read_text(encoding="utf-8"))
            if match:
                campaign_id = match.group(1)
                if campaign_id in result:
                    raise DataError(f"Duplicate campaign brief for {campaign_id}")
                result[campaign_id] = path
        return result

    @staticmethod
    def _validate_table(
        connection: sqlite3.Connection,
        filename: str,
        table: str,
        required_columns: set[str],
    ) -> None:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if table not in tables:
            raise DataError(f"{filename} does not contain expected table {table!r}")
        columns = {
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({table})")
        }
        missing = required_columns.difference(columns)
        if missing:
            raise DataError(
                f"{filename}.{table} is missing columns: {', '.join(sorted(missing))}"
            )

    def _select(
        self,
        database: str,
        where: str,
        parameters: tuple[Any, ...],
    ) -> list[dict[str, Any]]:
        _, table, _ = DATABASES[database]
        cursor = self._connections[database].execute(
            f"SELECT * FROM {table} WHERE {where}", parameters
        )
        return [dict(row) for row in cursor.fetchall()]

    def _select_in(
        self,
        database: str,
        column: str,
        values: Iterable[str],
    ) -> list[dict[str, Any]]:
        values = tuple(values)
        if not values:
            return []
        placeholders = ", ".join("?" for _ in values)
        return self._select(database, f"{column} IN ({placeholders})", values)
