"""Evidence-based metric reconstruction for one case and its delivery cohorts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from math import isfinite
from typing import Any

from .data import EvidenceBundle


STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}
AD_UNIT_VALUE_PATTERN = re.compile(
    r"\$(\d+(?:\.\d+)?)"
    r"(?:\s+per\s+(?:qualifying\s+)?(?:unit|outcome|order))?"
    r"\s+for\s+(ad_[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
UNRESOLVED_COHORT_PATTERN = re.compile(
    r"fixed\s+(\d+)[-\w]*\s+cohort.{0,30}?"
    r"((?:\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten))"
    r"\s+have been adjudicated and\s+"
    r"((?:\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten))"
    r"\s+are unresolved",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MetricValue:
    name: str
    value: float | int | None
    unit: str
    status: str
    numerator: int | None = None
    denominator: int | None = None


@dataclass(frozen=True)
class CandidateMetrics:
    ad_variant_id: str
    scope_id: str
    spend_usd: float | None
    qualifying_outcomes: int | None
    primary: MetricValue
    secondary: MetricValue
    secondary_operator: str
    secondary_limit: float | None
    meets_limit: bool | None
    outcome_report_ids: tuple[str, ...]
    secondary_report_ids: tuple[str, ...]
    delivery_ids: tuple[str, ...]

    @property
    def supported(self) -> bool:
        return (
            self.primary.status == "confirmed"
            and self.secondary.status == "confirmed"
            and self.meets_limit is True
            and self.primary.value is not None
            and self.primary.value > 0
            and self.spend_usd is not None
        )


def analyze_candidates(bundle: EvidenceBundle) -> list[CandidateMetrics]:
    """Calculate primary and secondary measures by ad and scope.

    A value is confirmed only when every delivery in that candidate cohort has
    a usable report and the report has settled by the request cutoff. Missing
    records are never interpreted as zero.
    """
    request = bundle.request
    scopes_by_id = {scope["scope_id"]: scope for scope in bundle.scopes}
    ads_by_id = {ad["ad_id"]: ad for ad in bundle.ads}
    deliveries_by_candidate: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for delivery in bundle.deliveries:
        scope_id = delivery["scope_id"]
        scope = scopes_by_id.get(scope_id)
        ad = ads_by_id.get(delivery["ad_id"])
        if (
            scope is None
            or scope["eligible"] != 1
            or ad is None
            or ad["ad_source"] != "campaign"
            or ad["campaign_id"] != request.campaign_id
        ):
            continue
        key = (delivery["ad_id"], scope_id)
        deliveries_by_candidate.setdefault(key, []).append(delivery)

    latest_outcomes = _latest_by_delivery(
        [row for row in bundle.outcomes if row.get("stage") == "outcome"],
        ("delivery_id", "event"),
        request.as_of.isoformat(),
    )
    latest_secondaries = _latest_by_delivery(
        bundle.secondaries, ("delivery_id", "metric"), request.as_of.isoformat()
    )

    candidates: list[CandidateMetrics] = []
    for (ad_id, scope_id), deliveries in sorted(deliveries_by_candidate.items()):
        delivery_ids = tuple(sorted(row["delivery_id"] for row in deliveries))
        spend_values = [row["spend_usd"] for row in deliveries]
        valid_spend = all(
            value is not None
            and _is_number(value)
            and isfinite(float(value))
            and float(value) >= 0
            for value in spend_values
        )
        spend_usd = (
            round(sum(float(value) for value in spend_values), 2)
            if valid_spend
            else None
        )
        outcome_rows = [
            latest_outcomes.get((delivery_id, request.success_event))
            for delivery_id in delivery_ids
        ]
        qualifying_outcomes, outcome_status = _sum_report_counts(
            outcome_rows, request.as_of.isoformat(), "count"
        )
        primary = _primary_metric(
            request.objective,
            spend_usd,
            qualifying_outcomes,
            outcome_status,
            _outcome_value_for_ad(request.raw.get("question", ""), ad_id)
            if request.outcome_value_usd is None
            else request.outcome_value_usd,
            request.incentive_cost_usd,
        )

        secondary_rows = [
            latest_secondaries.get((delivery_id, request.secondary_metric))
            for delivery_id in delivery_ids
        ]
        secondary = _rate_metric(
            request.secondary_metric,
            secondary_rows,
            request.as_of.isoformat(),
        )
        comparison_value = (
            100 * secondary.numerator / secondary.denominator
            if secondary.status == "confirmed"
            and secondary.numerator is not None
            and secondary.denominator
            else secondary.value
        )
        unresolved = unresolved_cohort_details(request.question)
        if (
            unresolved is not None
            and secondary.status == "confirmed"
            and secondary.numerator is not None
            and secondary.denominator is not None
        ):
            total, adjudicated, unresolved_count = unresolved
            if (
                secondary.denominator == adjudicated
                and total == adjudicated + unresolved_count
                and re.search(r"\bworst[- ]case\b", request.question, re.I)
            ):
                if request.secondary_operator in ("<=", "<"):
                    comparison_value = 100 * (
                        secondary.numerator + unresolved_count
                    ) / total
                elif request.secondary_operator in (">=", ">"):
                    comparison_value = 100 * secondary.numerator / total
                else:
                    comparison_value = None
        meets_limit = _meets_limit(
            comparison_value,
            secondary.status,
            request.secondary_operator,
            request.secondary_limit_pct,
        )
        candidates.append(
            CandidateMetrics(
                ad_variant_id=ad_id,
                scope_id=scope_id,
                spend_usd=spend_usd,
                qualifying_outcomes=qualifying_outcomes,
                primary=primary,
                secondary=secondary,
                secondary_operator=request.secondary_operator,
                secondary_limit=request.secondary_limit_pct,
                meets_limit=meets_limit,
                outcome_report_ids=tuple(
                    row["report_id"] for row in outcome_rows if row is not None
                ),
                secondary_report_ids=tuple(
                    row["report_id"] for row in secondary_rows if row is not None
                ),
                delivery_ids=delivery_ids,
            )
        )
    return candidates


def _latest_by_delivery(
    reports: list[dict[str, Any]],
    key_columns: tuple[str, str],
    cutoff: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for report in reports:
        if report["reported_on"] > cutoff:
            continue
        key = tuple(report[column] for column in key_columns)
        current = latest.get(key)
        if current is None or report["reported_on"] > current["reported_on"]:
            latest[key] = report
    return latest


def _sum_report_counts(
    reports: list[dict[str, Any] | None],
    cutoff: str,
    count_column: str,
) -> tuple[int | None, str]:
    if not reports or all(report is None for report in reports):
        return None, "unavailable"
    concrete = [report for report in reports if report is not None]
    if any(report[count_column] is None for report in concrete):
        if any(
            report[count_column] is None
            and report["settles_on"] is not None
            and report["settles_on"] > cutoff
            for report in concrete
        ):
            return None, "pending"
        return None, "unavailable"
    if any(
        report["settles_on"] is not None and report["settles_on"] > cutoff
        for report in concrete
    ):
        return None, "pending"
    if any(report is None for report in reports):
        return None, "unavailable"
    counts = [report[count_column] for report in concrete]
    if any(not _is_nonnegative_integer(value) for value in counts):
        return None, "unavailable"
    return sum(int(value) for value in counts), "confirmed"


def _primary_metric(
    objective: str,
    spend_usd: float | None,
    outcomes: int | None,
    status: str,
    outcome_value_usd: float | None,
    incentive_cost_usd: float | None,
) -> MetricValue:
    if objective == "cost_per_outcome":
        value = (
            spend_usd / outcomes
            if spend_usd is not None and status == "confirmed" and outcomes
            else None
        )
        metric_status = "confirmed" if value is not None else (
            "unavailable" if status == "confirmed" or spend_usd is None else status
        )
        return MetricValue("cost_per_outcome", _round(value), "USD", metric_status, outcomes, None)

    if objective == "max_confirmed_outcomes":
        return MetricValue(
            "max_confirmed_outcomes",
            outcomes if status == "confirmed" else None,
            "count",
            status,
            outcomes,
            None,
        )

    if objective == "net_value":
        if (
            status != "confirmed"
            or outcomes is None
            or outcome_value_usd is None
            or spend_usd is None
        ):
            return MetricValue(
                "net_value",
                None,
                "USD",
                status if status != "confirmed" else "unavailable",
            )
        net_value = outcomes * (outcome_value_usd - (incentive_cost_usd or 0)) - spend_usd
        return MetricValue("net_value", _round(net_value), "USD", "confirmed", outcomes, None)

    return MetricValue(objective, None, "unknown", "unavailable")


def _rate_metric(
    name: str,
    reports: list[dict[str, Any] | None],
    cutoff: str,
) -> MetricValue:
    if not reports or all(report is None for report in reports):
        return MetricValue(name, None, "percent", "unavailable")
    concrete = [report for report in reports if report is not None]
    if any(report["numerator"] is None or report["denominator"] is None for report in concrete):
        if any(
            (report["numerator"] is None or report["denominator"] is None)
            and report["settles_on"] is not None
            and report["settles_on"] > cutoff
            for report in concrete
        ):
            return MetricValue(name, None, "percent", "pending")
        return MetricValue(name, None, "percent", "unavailable")
    if any(
        report["settles_on"] is not None and report["settles_on"] > cutoff
        for report in concrete
    ):
        return MetricValue(name, None, "percent", "pending")
    if any(report is None for report in reports):
        return MetricValue(name, None, "percent", "unavailable")

    numerators = [report["numerator"] for report in concrete]
    denominators = [report["denominator"] for report in concrete]
    if not all(_is_nonnegative_integer(value) for value in numerators + denominators):
        return MetricValue(name, None, "percent", "unavailable")
    numerator = sum(int(value) for value in numerators)
    denominator = sum(int(value) for value in denominators)
    if denominator == 0:
        return MetricValue(name, None, "percent", "unavailable", numerator, denominator)
    if numerator > denominator:
        return MetricValue(name, None, "percent", "unavailable", numerator, denominator)
    expected_window = _expected_window_days(name)
    windows = [report.get("window_days") for report in concrete]
    if expected_window is not None:
        if any(window is None or window > expected_window for window in windows):
            return MetricValue(name, None, "percent", "unavailable", numerator, denominator)
        if any(window < expected_window for window in windows):
            return MetricValue(
                name,
                round(100 * numerator / denominator, 2),
                "percent",
                "partial_window",
                numerator,
                denominator,
            )
    return MetricValue(
        name,
        round(100 * numerator / denominator, 2),
        "percent",
        "confirmed",
        numerator,
        denominator,
    )


def _meets_limit(
    value: float | int | None,
    status: str,
    operator: str,
    limit: float | None,
) -> bool | None:
    if status != "confirmed" or value is None or limit is None:
        return None
    comparisons = {
        "<=": lambda left, right: left <= right,
        "<": lambda left, right: left < right,
        ">=": lambda left, right: left >= right,
        ">": lambda left, right: left > right,
        "==": lambda left, right: left == right,
    }
    comparison = comparisons.get(operator)
    return comparison(value, limit) if comparison else None


def _is_nonnegative_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _round(value: float | None) -> float | None:
    return round(value, 2) if value is not None and isfinite(value) else value


def _outcome_value_for_ad(question: str, ad_id: str) -> float | None:
    for value, identified_ad in AD_UNIT_VALUE_PATTERN.findall(question):
        if identified_ad.lower() == ad_id.lower():
            return float(value)
    return None


def unresolved_cohort_details(question: str) -> tuple[int, int, int] | None:
    match = UNRESOLVED_COHORT_PATTERN.search(question)
    if match is None:
        return None
    words = {
        "zero": 0,
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "six": 6,
        "seven": 7,
        "eight": 8,
        "nine": 9,
        "ten": 10,
    }
    return tuple(
        int(value) if value.isdigit() else words[value.lower()]
        for value in match.groups()
    )


def _expected_window_days(metric_name: str) -> int | None:
    words = {
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "six": 6,
        "seven": 7,
        "eight": 8,
        "nine": 9,
        "ten": 10,
    }
    match = re.search(
        r"(?:^|_)(\d+|one|two|three|four|five|six|seven|eight|nine|ten)_day(?:_|$)",
        metric_name,
        re.I,
    )
    if not match:
        return None
    value = match.group(1).lower()
    return int(value) if value.isdigit() else words[value]
