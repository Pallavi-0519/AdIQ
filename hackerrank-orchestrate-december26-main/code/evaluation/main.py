"""Validate a generated CSV against request, evidence, and constraint rules."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign_agent.data import CampaignData, DataError, load_requests
from campaign_agent.metrics import (
    AD_UNIT_VALUE_PATTERN,
    STATUSES,
    analyze_candidates,
    unresolved_cohort_details,
)
from campaign_agent.planner import (
    COMPLETE_BLOCK_PATTERN,
    _candidate_spend_cap,
    _latest_ad_limits,
    _minimum_confirmed_outcomes,
    _shared_cap_constraint,
)
from main import JSON_COLUMNS, OUTPUT_COLUMNS


def evaluate(
    dataset_dir: Path,
    output_path: Path,
    report_path: Path,
    request_path: Path | None = None,
) -> tuple[int, int]:
    requests = load_requests(request_path or dataset_dir / "marketing_requests.csv")
    format_issues = _check_output_format(output_path)
    try:
        rows = _load_output(output_path)
    except (OSError, csv.Error, DataError) as exc:
        report_path.write_text(f"# Evaluation\n\nFAIL — Could not read output: {exc}\n", encoding="utf-8")
        return 0, len(requests)

    if format_issues:
        format_verdict = ("<file-format>", False, format_issues)
    else:
        format_verdict = None

    by_id: dict[str, dict[str, str]] = {}
    duplicate_ids: set[str] = set()
    for row in rows:
        case_id = row.get("case_id", "")
        if case_id in by_id:
            duplicate_ids.add(case_id)
        by_id[case_id] = row

    verdicts: list[tuple[str, bool, list[str]]] = []
    with CampaignData(dataset_dir) as data:
        for request in requests:
            issues: list[str] = []
            if request.case_id in duplicate_ids:
                issues.append("duplicate output row")
            row = by_id.get(request.case_id)
            if row is None:
                verdicts.append((request.case_id, False, ["missing output row"]))
                continue
            bundle = data.get_evidence(request)
            parsed, parse_issues = _parse_json_columns(row)
            issues.extend(parse_issues)
            if parsed is not None:
                try:
                    unallocated = float(row["unallocated_budget_usd"])
                except (KeyError, ValueError):
                    unallocated = None
                issues.extend(_check_budget_and_constraints(bundle, parsed, unallocated))
                issues.extend(_check_metric_records(bundle, parsed))
                issues.extend(_check_evidence_references(bundle, parsed))
                issues.extend(_check_creative_and_comparison_semantics(bundle, parsed))
                issues.extend(_check_pending_and_zero_types(bundle, parsed))
            if not row.get("rationale", "").strip():
                issues.append("empty rationale")
            if issues:
                verdicts.append((request.case_id, False, issues))
            else:
                verdicts.append(
                    (
                        request.case_id,
                        True,
                        [_case_pass_detail(bundle, parsed, unallocated)],
                    )
                )

    request_ids = {request.case_id for request in requests}
    extra_ids = set(by_id).difference(request_ids)
    missing_ids = request_ids.difference(by_id)
    if extra_ids:
        verdicts.append(("<extra-rows>", False, [f"unexpected case IDs: {', '.join(sorted(extra_ids))}"]))
    if missing_ids:
        # Per-request missing verdicts are already included; this records the coverage summary.
        pass
    header_issue = _header_issue(output_path)
    if header_issue:
        verdicts.append(("<header>", False, [header_issue]))
    if format_verdict:
        verdicts.append(format_verdict)

    passed = sum(1 for _, ok, _ in verdicts if ok)
    failed = len(verdicts) - passed
    lines = [
        "# Evaluation",
        "",
        f"Requests: {len(requests)}; output rows: {len(rows)}; passed: {passed}; failed: {failed}.",
        "",
    ]
    for case_id, ok, issues in verdicts:
        status = "PASS" if ok else "FAIL"
        detail = "; ".join(issues)
        lines.append(f"- `{case_id}` — **{status}**: {detail}")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return passed, failed


def _load_output(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != OUTPUT_COLUMNS:
            raise DataError(
                f"Output columns differ from contract: expected {OUTPUT_COLUMNS!r}, "
                f"got {reader.fieldnames!r}"
            )
        return list(reader)


def _header_issue(path: Path) -> str | None:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle)
            actual = next(reader, [])
    except OSError as exc:
        return f"unable to reopen output header: {exc}"
    return None if actual == OUTPUT_COLUMNS else "header/order does not match output contract"


def _parse_json_columns(row: dict[str, str]) -> tuple[dict[str, list[Any]] | None, list[str]]:
    parsed: dict[str, list[Any]] = {}
    issues: list[str] = []
    for column in JSON_COLUMNS:
        try:
            value = json.loads(
                row[column],
                parse_constant=lambda value: (_raise_invalid_constant(value)),
            )
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            issues.append(f"{column} is invalid JSON ({exc})")
            continue
        if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
            issues.append(f"{column} must be a JSON array of objects")
        else:
            parsed[column] = value
    for allocation in parsed.get("allocations_json", []):
        if (
            not isinstance(allocation.get("ad_variant_id"), str)
            or not isinstance(allocation.get("scope"), dict)
            or not isinstance(allocation["scope"].get("scope_id"), str)
            or not isinstance(allocation.get("allocation_usd"), (int, float))
            or isinstance(allocation.get("allocation_usd"), bool)
        ):
            issues.append("allocation objects require ad_variant_id, scope.scope_id, and allocation_usd")
            break
    for metric in parsed.get("decision_metrics_json", []):
        if (
            not isinstance(metric.get("ad_variant_id"), str)
            or not isinstance(metric.get("scope"), dict)
            or not isinstance(metric["scope"].get("scope_id"), str)
            or not isinstance(metric.get("primary"), dict)
            or not isinstance(metric.get("secondary"), dict)
        ):
            issues.append("decision metric objects have an invalid shape")
            break
    for reference in parsed.get("evidence_refs_json", []):
        if not isinstance(reference.get("source_id"), str) or not isinstance(reference.get("detail"), str):
            issues.append("evidence references require string source_id and detail fields")
            break
    if issues:
        return None, issues
    try:
        unallocated = float(row["unallocated_budget_usd"])
        if not math.isfinite(unallocated) or unallocated < 0:
            issues.append("unallocated budget must be finite and nonnegative")
    except (ValueError, TypeError):
        issues.append("unallocated budget is not numeric")
    return parsed, issues


def _check_output_format(path: Path) -> list[str]:
    issues: list[str] = []
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return [f"unable to read output bytes: {exc}"]
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        issues.append(f"output is not valid UTF-8: {exc}")
        return issues
    if b"\r" in raw:
        issues.append("output contains CR line endings")
    if b"\n" not in raw:
        issues.append("output does not contain LF line endings")

    try:
        text = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        for line_number, row in enumerate(reader, start=2):
            if not row:
                continue
            for column in JSON_COLUMNS:
                value = row.get(column)
                if value is None:
                    issues.append(f"line {line_number}: missing {column}")
                    continue
                if "\r" in value or "\n" in value:
                    issues.append(f"line {line_number}: {column} is not single-line")
                    continue
                try:
                    parsed = json.loads(
                        value,
                        parse_constant=lambda item: _raise_invalid_constant(item),
                    )
                    canonical = json.dumps(
                        parsed,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    )
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    issues.append(f"line {line_number}: {column} is not valid compact JSON ({exc})")
                    continue
                if value != canonical:
                    issues.append(
                        f"line {line_number}: {column} is not compact, canonical single-line JSON"
                    )
    except (csv.Error, UnicodeDecodeError) as exc:
        issues.append(f"unable to inspect output JSON formatting: {exc}")
    return issues


def _check_budget_and_constraints(
    bundle,
    parsed: dict[str, list[Any]],
    unallocated: float | None,
) -> list[str]:
    issues: list[str] = []
    request = bundle.request
    allocations = parsed["allocations_json"]
    spent = 0.0
    spend_by_scope: dict[str, float] = defaultdict(float)
    spend_by_ad_scope: dict[tuple[str, str], float] = defaultdict(float)
    candidate_metrics = {
        (candidate.ad_variant_id, candidate.scope_id): candidate
        for candidate in analyze_candidates(bundle)
    }
    scopes = {scope["scope_id"]: scope for scope in bundle.scopes}
    limits = bundle.limits
    minimum_outcomes = _minimum_confirmed_outcomes(request.question)

    for allocation in allocations:
        ad_id = allocation.get("ad_variant_id")
        scope_id = (allocation.get("scope") or {}).get("scope_id")
        amount = allocation.get("allocation_usd")
        if not isinstance(amount, (int, float)) or isinstance(amount, bool) or not math.isfinite(amount) or amount <= 0:
            issues.append(f"invalid allocation amount for {ad_id}/{scope_id}")
            continue
        spent += amount
        spend_by_scope[scope_id] += amount
        spend_by_ad_scope[(ad_id, scope_id)] += amount
        scope = scopes.get(scope_id)
        if scope is None or scope.get("eligible") != 1:
            issues.append(f"allocation uses missing or ineligible scope {scope_id}")
            continue
        candidate = candidate_metrics.get((ad_id, scope_id))
        if candidate is None or not candidate.supported:
            issues.append(f"allocation lacks confirmed primary/secondary support for {ad_id}/{scope_id}")
            continue
        if minimum_outcomes is not None and (
            candidate.qualifying_outcomes is None
            or candidate.qualifying_outcomes < minimum_outcomes
        ):
            issues.append(f"allocation does not meet the minimum outcome requirement for {ad_id}/{scope_id}")
        cap = _candidate_spend_cap(candidate, scopes, limits)
        if amount > cap + 0.01:
            issues.append(f"allocation exceeds ad/scope cap for {ad_id}/{scope_id}")

    for scope_id, amount in spend_by_scope.items():
        scope = scopes.get(scope_id)
        if scope and scope.get("max_spend_usd") is not None and amount > float(scope["max_spend_usd"]) + 0.01:
            issues.append(f"allocations exceed scope cap for {scope_id}")
    for (ad_id, scope_id), amount in spend_by_ad_scope.items():
        candidate = candidate_metrics.get((ad_id, scope_id))
        if candidate is not None:
            cap = _candidate_spend_cap(candidate, scopes, limits)
            if amount > cap + 0.01:
                issues.append(f"combined allocations exceed ad/scope cap for {ad_id}/{scope_id}")

    shared_cap = _shared_cap_constraint(request.question, request.as_of.isoformat())
    if shared_cap:
        shared_ads, shared_amount = shared_cap
        shared_spend = sum(
            amount for (ad_id, _), amount in spend_by_ad_scope.items()
            if ad_id in shared_ads
        )
        if shared_spend > shared_amount + 0.01:
            issues.append("allocations exceed the request's shared ad cap")

    if unallocated is None:
        issues.append("unallocated budget is not numeric")
    elif abs(spent + unallocated - request.budget_usd) > 0.01:
        issues.append(
            f"budget does not reconcile: ${spent:.2f} + ${unallocated:.2f} "
            f"!= ${request.budget_usd:.2f}"
        )
    if spent > request.budget_usd + 0.01:
        issues.append("allocations exceed request budget")
    if COMPLETE_BLOCK_PATTERN.search(request.question):
        if len(allocations) > 1:
            issues.append("complete-block request has more than one allocation")
        elif allocations:
            allocation = allocations[0]
            key = (
                (allocation.get("scope") or {}).get("scope_id"),
                allocation.get("ad_variant_id"),
            )
            latest_limits = _latest_ad_limits(limits).get(key, [])
            block_amounts = [
                float(limit["max_spend_usd"])
                for limit in latest_limits
                if limit.get("max_spend_usd") is not None
            ]
            block_amount = (
                min(block_amounts) if block_amounts else None
            )
            if block_amount is None or not _same_metric(block_amount, allocation.get("allocation_usd")):
                issues.append("allocation is not one full signed block")
    return issues


def _check_metric_records(bundle, parsed: dict[str, list[Any]]) -> list[str]:
    issues: list[str] = []
    expected = {
        (row.ad_variant_id, row.scope_id): row
        for row in analyze_candidates(bundle)
    }
    actual_rows = parsed["decision_metrics_json"]
    actual = {}
    for item in actual_rows:
        scope_id = (item.get("scope") or {}).get("scope_id")
        key = (item.get("ad_variant_id"), scope_id)
        if key in actual:
            issues.append(f"duplicate decision metric for {key}")
        actual[key] = item
        for metric in (item.get("primary", {}), item.get("secondary", {})):
            if metric.get("status") not in STATUSES:
                issues.append(f"invalid metric status for {key}")
            if metric.get("status") in {"pending", "unavailable"} and metric.get("value") is not None:
                issues.append(f"{metric.get('status')} metric has unsupported value for {key}")
    if set(expected) != set(actual):
        issues.append("decision metric candidates do not match eligible delivered ad/scope pairs")
        return issues

    issues.extend(_check_metrics_against_reports(bundle, actual))
    for key, candidate in expected.items():
        row = actual[key]
        if not _same_metric(candidate.primary.value, row.get("primary", {}).get("value")):
            issues.append(f"primary metric calculation differs for {key}")
        if candidate.primary.status != row.get("primary", {}).get("status"):
            issues.append(f"primary metric status differs for {key}")
        if not _same_metric(candidate.secondary.value, row.get("secondary", {}).get("value")):
            issues.append(f"secondary metric calculation differs for {key}")
        if candidate.secondary.status != row.get("secondary", {}).get("status"):
            issues.append(f"secondary metric status differs for {key}")
        if (
            "qualifying_outcomes" in row
            and candidate.qualifying_outcomes != row.get("qualifying_outcomes")
        ):
            issues.append(f"qualifying outcome count differs for {key}")
        if (
            "numerator" in row.get("secondary", {})
            and not _same_metric(candidate.secondary.numerator, row["secondary"]["numerator"])
        ):
            issues.append(f"secondary numerator differs for {key}")
        if (
            "denominator" in row.get("secondary", {})
            and not _same_metric(candidate.secondary.denominator, row["secondary"]["denominator"])
        ):
            issues.append(f"secondary denominator differs for {key}")
        if candidate.meets_limit != row.get("secondary", {}).get("meets_limit"):
            issues.append(f"secondary limit decision differs for {key}")
        if candidate.secondary_operator != row.get("secondary", {}).get("operator"):
            issues.append(f"secondary operator differs for {key}")
        if not _same_metric(candidate.secondary_limit, row.get("secondary", {}).get("limit")):
            issues.append(f"secondary limit differs for {key}")
    return issues


def _check_metrics_against_reports(bundle, actual: dict) -> list[str]:
    """Recalculate report totals independently of the planner's metric helper."""
    request = bundle.request
    scopes = {row["scope_id"]: row for row in bundle.scopes}
    ads = {row["ad_id"]: row for row in bundle.ads}
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for delivery in bundle.deliveries:
        scope = scopes.get(delivery["scope_id"])
        ad = ads.get(delivery["ad_id"])
        if (
            scope is not None
            and scope.get("eligible") == 1
            and ad is not None
            and ad.get("ad_source") == "campaign"
            and ad.get("campaign_id") == request.campaign_id
        ):
            grouped[(delivery["ad_id"], delivery["scope_id"])].append(delivery)

    outcome_by_delivery = _latest_report_map(
        [
            row for row in bundle.outcomes
            if row.get("stage") == "outcome" and row.get("event") == request.success_event
        ]
    )
    secondary_by_delivery = _latest_report_map(
        [
            row for row in bundle.secondaries
            if row.get("metric") == request.secondary_metric
        ]
    )
    issues = []
    for key, deliveries in grouped.items():
        ids = [row["delivery_id"] for row in deliveries]
        spend_values = [row.get("spend_usd") for row in deliveries]
        spend = (
            round(sum(float(value) for value in spend_values), 2)
            if all(_valid_number(value) and float(value) >= 0 for value in spend_values)
            else None
        )
        outcome_rows = [outcome_by_delivery.get(delivery_id) for delivery_id in ids]
        count, count_status = _independent_counts(outcome_rows, request.as_of.isoformat(), "count")
        primary_value, primary_status = _independent_primary(
            request.objective,
            spend,
            count,
            count_status,
            request.outcome_value_usd
            if request.outcome_value_usd is not None
            else _unit_value_for_ad(request.question, key[0]),
            request.incentive_cost_usd,
        )
        secondary_rows = [secondary_by_delivery.get(delivery_id) for delivery_id in ids]
        numerator, denominator, secondary_status = _independent_rate(
            secondary_rows,
            request.as_of.isoformat(),
            request.secondary_metric,
        )
        rate = (
            round(100 * numerator / denominator, 2)
            if numerator is not None and denominator
            else None
        )
        comparison_rate = (
            100 * numerator / denominator
            if numerator is not None and denominator
            else None
        )
        unresolved = unresolved_cohort_details(request.question)
        if (
            unresolved is not None
            and comparison_rate is not None
            and re.search(r"\bworst[- ]case\b", request.question, re.I)
        ):
            total, adjudicated, unresolved_count = unresolved
            if denominator == adjudicated and total == adjudicated + unresolved_count:
                if request.secondary_operator in ("<=", "<"):
                    comparison_rate = 100 * (numerator + unresolved_count) / total
                elif request.secondary_operator in (">=", ">"):
                    comparison_rate = 100 * numerator / total
                else:
                    comparison_rate = None
        meets = _independent_limit(
            comparison_rate,
            secondary_status,
            request.secondary_operator,
            request.secondary_limit_pct,
        )

        row = actual[key]
        if "spend_usd" in row and not _same_metric(spend, row.get("spend_usd")):
            issues.append(f"independent spend total differs for {key}")
        if "qualifying_outcomes" in row and count != row.get("qualifying_outcomes"):
            issues.append(f"independent outcome total differs for {key}")
        primary = row.get("primary", {})
        if not _same_metric(primary_value, primary.get("value")):
            issues.append(f"independent primary calculation differs for {key}")
        if primary_status != primary.get("status"):
            issues.append(f"independent primary status differs for {key}")
        secondary = row.get("secondary", {})
        if not _same_metric(rate, secondary.get("value")):
            issues.append(f"independent secondary calculation differs for {key}")
        if secondary_status != secondary.get("status"):
            issues.append(f"independent secondary status differs for {key}")
        if (
            ("numerator" in secondary and numerator != secondary.get("numerator"))
            or ("denominator" in secondary and denominator != secondary.get("denominator"))
        ):
            issues.append(f"independent secondary counts differ for {key}")
        if meets != secondary.get("meets_limit"):
            issues.append(f"independent secondary limit decision differs for {key}")
    return issues


def _latest_report_map(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    latest = {}
    for row in rows:
        delivery_id = row["delivery_id"]
        current = latest.get(delivery_id)
        if current is None or row["reported_on"] > current["reported_on"]:
            latest[delivery_id] = row
    return latest


def _independent_counts(
    rows: list[dict[str, Any] | None],
    cutoff: str,
    field: str,
) -> tuple[int | None, str]:
    if not rows or all(row is None for row in rows):
        return None, "unavailable"
    present = [row for row in rows if row is not None]
    if any(row[field] is None for row in present):
        status = (
            "pending"
            if any(row[field] is None and row["settles_on"] and row["settles_on"] > cutoff for row in present)
            else "unavailable"
        )
        return None, status
    if any(row["settles_on"] and row["settles_on"] > cutoff for row in present):
        return None, "pending"
    if len(present) != len(rows) or any(
        not isinstance(row[field], int) or isinstance(row[field], bool) or row[field] < 0
        for row in present
    ):
        return None, "unavailable"
    return sum(row[field] for row in present), "confirmed"


def _independent_rate(
    rows: list[dict[str, Any] | None],
    cutoff: str,
    metric_name: str,
) -> tuple[int | None, int | None, str]:
    if not rows or all(row is None for row in rows):
        return None, None, "unavailable"
    present = [row for row in rows if row is not None]
    if any(row["numerator"] is None or row["denominator"] is None for row in present):
        status = (
            "pending"
            if any(
                (row["numerator"] is None or row["denominator"] is None)
                and row["settles_on"]
                and row["settles_on"] > cutoff
                for row in present
            )
            else "unavailable"
        )
        return None, None, status
    if any(row["settles_on"] and row["settles_on"] > cutoff for row in present):
        return None, None, "pending"
    if len(present) != len(rows):
        return None, None, "unavailable"
    values = [value for row in present for value in (row["numerator"], row["denominator"])]
    if any(
        not isinstance(value, int) or isinstance(value, bool) or value < 0
        for value in values
    ) or any(row["numerator"] > row["denominator"] for row in present):
        return None, None, "unavailable"
    numerator = sum(row["numerator"] for row in present)
    denominator = sum(row["denominator"] for row in present)
    if denominator == 0:
        return numerator, denominator, "unavailable"
    expected_window = _independent_window_days(metric_name)
    if expected_window is not None:
        windows = [row.get("window_days") for row in present]
        if any(window is None or window > expected_window for window in windows):
            return numerator, denominator, "unavailable"
        if any(window < expected_window for window in windows):
            return numerator, denominator, "partial_window"
    return numerator, denominator, "confirmed"


def _independent_window_days(metric_name: str) -> int | None:
    words = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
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


def _independent_primary(
    objective: str,
    spend: float | None,
    outcomes: int | None,
    outcome_status: str,
    unit_value: float | None,
    incentive: float | None,
) -> tuple[float | int | None, str]:
    if objective == "max_confirmed_outcomes":
        return outcomes, outcome_status
    if objective == "cost_per_outcome":
        if outcome_status != "confirmed":
            return None, outcome_status
        if outcomes is None or outcomes == 0 or spend is None:
            return None, "unavailable"
        return round(spend / outcomes, 2), "confirmed"
    if objective == "net_value":
        if outcome_status != "confirmed":
            return None, outcome_status
        if outcomes is None or spend is None or unit_value is None:
            return None, "unavailable"
        return round(outcomes * (unit_value - (incentive or 0)) - spend, 2), "confirmed"
    return None, "unavailable"


def _unit_value_for_ad(question: str, ad_id: str) -> float | None:
    for amount, referenced_ad in AD_UNIT_VALUE_PATTERN.findall(question):
        if referenced_ad.lower() == ad_id.lower():
            return float(amount)
    return None


def _independent_limit(value, status, operator, limit):
    if value is None or status != "confirmed" or limit is None:
        return None
    return {
        "<=": value <= limit,
        "<": value < limit,
        ">=": value >= limit,
        ">": value > limit,
        "==": value == limit,
    }.get(operator)


def _valid_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _check_evidence_references(bundle, parsed: dict[str, list[Any]]) -> list[str]:
    known_ids = {
        bundle.request.case_id,
        bundle.request.campaign_id,
        *(row["scope_id"] for row in bundle.scopes),
        *(row["delivery_id"] for row in bundle.deliveries),
        *(row["ad_id"] for row in bundle.ads),
        *(row["report_id"] for row in bundle.outcomes),
        *(row["report_id"] for row in bundle.secondaries),
        *(row["limit_id"] for row in bundle.limits),
        *(row["segment_report_id"] for row in bundle.video_segments),
        *(row["comparison_id"] for row in bundle.ab_tests),
    }
    refs = parsed["evidence_refs_json"]
    referenced = {ref.get("source_id") for ref in refs}
    invalid = referenced.difference(known_ids)
    if invalid:
        return [f"unknown evidence source IDs: {', '.join(sorted(map(str, invalid)))}"]
    if not refs:
        return ["evidence references are empty"]
    return []


def _check_creative_and_comparison_semantics(
    bundle,
    parsed: dict[str, list[Any]],
) -> list[str]:
    issues: list[str] = []
    known_ad_ids = {row["ad_id"] for row in bundle.ads}
    known_ids = {
        getattr(bundle.request, "case_id", None),
        getattr(bundle.request, "campaign_id", None),
        *(row["scope_id"] for row in bundle.scopes),
        *(row["delivery_id"] for row in bundle.deliveries),
        *(row["ad_id"] for row in bundle.ads),
        *(row["report_id"] for row in bundle.outcomes),
        *(row["report_id"] for row in bundle.secondaries),
        *(row["limit_id"] for row in bundle.limits),
        *(row["segment_report_id"] for row in bundle.video_segments),
        *(row["comparison_id"] for row in bundle.ab_tests),
    }.difference({None})

    for index, recommendation in enumerate(parsed["creative_recommendations_json"]):
        label = f"creative recommendation {index + 1}"
        if not isinstance(recommendation, dict):
            issues.append(f"{label} is not an object")
            continue
        ad_id = recommendation.get("ad_variant_id")
        if ad_id is not None and (not isinstance(ad_id, str) or ad_id not in known_ad_ids):
            issues.append(f"{label} has an unknown or invalid ad_variant_id")
        for field in ("element", "proposed_change"):
            if not isinstance(recommendation.get(field), str) or not recommendation[field].strip():
                issues.append(f"{label} requires a non-empty {field}")
        if "source_id" in recommendation:
            source_id = recommendation["source_id"]
            if not isinstance(source_id, str) or source_id not in known_ids:
                issues.append(f"{label} has an unknown or invalid source_id")
        if "reference" in recommendation and (
            not isinstance(recommendation["reference"], str)
            or not recommendation["reference"].strip()
        ):
            issues.append(f"{label} reference must be a non-empty string")
        if "reference" in recommendation and "source_id" not in recommendation:
            issues.append(f"{label} with a reference requires source_id")

    for index, comparison in enumerate(parsed["comparisons_json"]):
        label = f"comparison {index + 1}"
        if not isinstance(comparison, dict):
            issues.append(f"{label} is not an object")
            continue
        status = comparison.get("status")
        if status not in {"analyzed", "proposed"}:
            issues.append(f"{label} has invalid status")
        for field in ("arms", "varied", "held_fixed"):
            value = comparison.get(field)
            if (
                not isinstance(value, list)
                or not value
                or any(not isinstance(item, str) or not item.strip() for item in value)
            ):
                issues.append(f"{label} requires non-empty string lists for {field}")
        if status == "analyzed":
            if not isinstance(comparison.get("comparison_id"), str):
                issues.append(f"{label} analyzed comparison requires a comparison_id")
            elif comparison["comparison_id"] not in known_ids:
                issues.append(f"{label} references unknown comparison_id")
            if not isinstance(comparison.get("finding"), str) or not comparison["finding"].strip():
                issues.append(f"{label} analyzed comparison requires a finding")
            arm_results = comparison.get("arm_results")
            if arm_results is not None:
                if not isinstance(arm_results, list):
                    issues.append(f"{label} arm_results must be a list")
                else:
                    for arm in arm_results:
                        if not isinstance(arm, dict):
                            issues.append(f"{label} contains an invalid arm result")
                            continue
                        for field in ("arm_id", "delivery_ids", "primary_status", "secondary_status"):
                            if field not in arm:
                                issues.append(f"{label} arm result requires {field}")
        elif status == "proposed":
            if comparison.get("comparison_id") is not None:
                issues.append(f"{label} proposed comparison must use null comparison_id")
            rule = comparison.get("decision_rule")
            if not isinstance(rule, str) or not rule.strip():
                issues.append(f"{label} proposed comparison requires decision_rule")
            else:
                if not re.search(r"\b(switch|change|rollout|adopt|fund)\b", rule, re.I):
                    issues.append(f"{label} decision_rule does not state a switch or rollout result")
                if not re.search(r"\b(primary|cost|outcome|value|return|rate|limit|confirmed)\b", rule, re.I):
                    issues.append(f"{label} decision_rule does not state a result-based primary or secondary criterion")
                if not re.search(r"\b(settle|after both arms|both arms|confirmed|reported)\b", rule, re.I):
                    issues.append(f"{label} decision_rule does not address report settlement")

            question = bundle.request.question
            if _test_cost_is_explicit(question):
                estimated = comparison.get("estimated_cost_usd")
                available = comparison.get("available_for_test_usd")
                fits = comparison.get("fits_budget")
                if not _valid_number(estimated) or not _valid_number(available):
                    issues.append(f"{label} explicit test prices require estimated_cost_usd and available_for_test_usd")
                else:
                    if estimated < 0 or available < 0:
                        issues.append(f"{label} test budget fields must be nonnegative")
                    per_arm, fees = _explicit_test_costs(question)
                    if per_arm is not None:
                        expected = round(2 * per_arm + fees, 2)
                        if not _same_metric(expected, estimated):
                            issues.append(f"{label} estimated test cost differs from two arms plus fees")
                    if isinstance(fits, bool):
                        expected_fits = estimated <= available
                        if fits != expected_fits:
                            issues.append(f"{label} fits_budget differs from the estimated cost and available budget")
                    else:
                        issues.append(f"{label} fits_budget must be boolean")

            metric_windows = [
                report.get("window_days")
                for report in bundle.secondaries
                if report.get("metric") == bundle.request.secondary_metric
            ]
            expected_duration = _audit_test_duration_days(question, metric_windows)
            available_days = (
                bundle.request.decision_deadline - bundle.request.as_of
            ).days
            expected_fit = (
                expected_duration is not None
                and not _audit_approval_pending(question)
                and available_days >= 0
                and expected_duration <= available_days
            )
            reported_duration = comparison.get("test_duration_days")
            if "test_duration_days" not in comparison:
                issues.append(f"{label} must report test_duration_days, or null when unspecified")
            if expected_duration is None:
                if reported_duration is not None:
                    issues.append(f"{label} has an unsupported test_duration_days")
            elif (
                not _valid_number(reported_duration)
                or isinstance(reported_duration, bool)
                or not _same_metric(expected_duration, reported_duration)
            ):
                issues.append(f"{label} test_duration_days differs from the request timing")
            reported_available_days = comparison.get("available_days_before_deadline")
            if (
                not isinstance(reported_available_days, int)
                or isinstance(reported_available_days, bool)
                or reported_available_days != available_days
            ):
                issues.append(f"{label} available_days_before_deadline differs from request dates")
            if not isinstance(comparison.get("fits_deadline"), bool):
                issues.append(f"{label} fits_deadline must be boolean")
            elif comparison["fits_deadline"] != expected_fit:
                issues.append(f"{label} fits_deadline does not match test duration and request deadline")
    return issues


def _check_pending_and_zero_types(
    bundle,
    parsed: dict[str, list[Any]],
) -> list[str]:
    issues: list[str] = []
    for metric in parsed["decision_metrics_json"]:
        ad_id = metric.get("ad_variant_id")
        scope_id = (metric.get("scope") or {}).get("scope_id")
        label = f"{ad_id}/{scope_id}"
        for metric_name in ("primary", "secondary"):
            part = metric.get(metric_name)
            if not isinstance(part, dict):
                continue
            status = part.get("status")
            value = part.get("value")
            if status in {"pending", "unavailable"} and value is not None:
                issues.append(f"{metric_name} {status} value must be null for {label}")
        if "qualifying_outcomes" in metric:
            count = metric["qualifying_outcomes"]
            if count is not None and (
                not isinstance(count, int)
                or isinstance(count, bool)
                or count < 0
            ):
                issues.append(f"qualifying_outcomes must be null or a nonnegative integer for {label}")
    return issues


def _case_pass_detail(bundle, parsed: dict[str, list[Any]], unallocated: float | None) -> str:
    allocations = parsed["allocations_json"]
    funded_count = len(allocations)
    scope_count = len({(row.get("scope") or {}).get("scope_id") for row in allocations})
    return (
        f"retrieved {len(bundle.deliveries)} deliveries across {scope_count} eligible allocated scope(s); "
        f"recomputed {len(parsed['decision_metrics_json'])} candidate metrics from "
        f"{len(bundle.outcomes)} outcome and {len(bundle.secondaries)} secondary records; "
        f"funded {funded_count} placement(s), reconciled unallocated budget "
        f"${unallocated:.2f}, and checked eligibility and spend limits"
    )


def _test_cost_is_explicit(question: str) -> bool:
    return bool(re.search(
        r"\$[\d]+(?:\.\d+)?"
        r"(?:\s*(?:of media\s*)?(?:per arm|for each arm)|-per-arm)",
        question,
        re.I,
    ) or re.search(r"\b\d+(?:\.\d+)?\s+dollars?\s+(?:per arm|for each arm)\b", question, re.I))


def _explicit_test_costs(question: str) -> tuple[float | None, float]:
    match = re.search(
        r"\$[\d]+(?:\.\d+)?"
        r"(?:\s*(?:of media\s*)?(?:per arm|for each arm)|-per-arm)",
        question,
        re.I,
    )
    if not match:
        match = re.search(
            r"\b([\d]+(?:\.\d+)?)\s+dollars?\s+(?:per arm|for each arm)\b",
            question,
            re.I,
        )
        per_arm = float(match.group(1)) if match else None
    else:
        per_arm = float(re.search(r"[\d]+(?:\.\d+)?", match.group(0)).group(0))
    fee_match = re.search(
        r"\$([\d]+(?:\.\d+)?)\s*(?:one[- ]time fee|setup fee)",
        question,
        re.I,
    )
    if not fee_match:
        fee_match = re.search(
            r"\b([\d]+(?:\.\d+)?)\s+dollars?\s+(?:one[- ]time fee|setup fee)\b",
            question,
            re.I,
        )
    return per_arm, float(fee_match.group(1)) if fee_match else 0.0


def _audit_test_duration_days(
    question: str,
    metric_windows: list[Any] | None = None,
) -> float | None:
    number = r"(?:\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten)"
    unit = r"(hours?|days?|weeks?)"
    patterns = {
        "test": (
            rf"\b(?:test|trial|experiment|comparison)\b[^.!?]{{0,100}}?"
            rf"\b(?:for|over|lasting|lasts?|runs?\s+for|takes?)\s+({number})\s+{unit}\b",
            rf"\b({number})[- ]({unit})\s+(?:test|trial|experiment|comparison)\b",
        ),
        "outcome": (
            rf"\bwithin\s+({number})\s+{unit}\s+of\s+"
            r"(?:the\s+)?(?:ad\s+)?(?:click|install|delivery|exposure|impression)\b",
        ),
        "reporting": (
            rf"\b(?:result|results|report(?:ing)?|settlement|review|verification)\b"
            rf"[^.!?]{{0,80}}?\b(?:takes?|requires?|needs?|within|in)\s+"
            rf"({number})\s+{unit}\b",
            rf"\bsettles?\s+(?:in|within)\s+({number})\s+{unit}\b",
        ),
    }
    words = {
        "one": 1.0,
        "two": 2.0,
        "three": 3.0,
        "four": 4.0,
        "five": 5.0,
        "six": 6.0,
        "seven": 7.0,
        "eight": 8.0,
        "nine": 9.0,
        "ten": 10.0,
    }
    category_durations: dict[str, list[float]] = {
        "test": [],
        "outcome": [],
        "reporting": [],
    }
    matched_ranges: list[tuple[int, int]] = []
    for category, category_patterns in patterns.items():
        for pattern in category_patterns:
            for match in re.finditer(pattern, question, re.I):
                if any(
                    match.start() < end and start < match.end()
                    for start, end in matched_ranges
                ):
                    continue
                raw_amount = match.group(1).lower()
                amount = (
                    float(raw_amount)
                    if raw_amount.replace(".", "", 1).isdigit()
                    else words[raw_amount]
                )
                matched_unit = match.group(2).lower()
                if matched_unit.startswith("hour"):
                    amount /= 24
                elif matched_unit.startswith("week"):
                    amount *= 7
                category_durations[category].append(amount)
                matched_ranges.append((match.start(), match.end()))
    observed_windows: list[float] = []
    for window in metric_windows or []:
        if isinstance(window, (int, float)) and not isinstance(window, bool) and window > 0:
            observed_windows.append(float(window))
    test_days = max(category_durations["test"], default=0.0)
    measurement_days = max(
        max(category_durations["outcome"], default=0.0),
        max(observed_windows, default=0.0),
    )
    reporting_days = max(category_durations["reporting"], default=0.0)
    total_days = test_days + measurement_days + reporting_days
    return total_days if total_days > 0 else None


def _audit_approval_pending(question: str) -> bool:
    return bool(re.search(
        r"\b(?:awaiting|pending|subject to)\s+(?:client\s+)?approval\b|"
        r"\bapproval\s+(?:is\s+)?pending\b",
        question,
        re.I,
    ))


def _same_metric(expected: Any, actual: Any) -> bool:
    if expected is None or actual is None:
        return expected is actual
    try:
        return math.isclose(float(expected), float(actual), rel_tol=0, abs_tol=0.01)
    except (TypeError, ValueError):
        return False


def _raise_invalid_constant(value: str):
    raise ValueError(f"non-standard JSON constant: {value}")


def main() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, default=repository_root / "dataset")
    parser.add_argument("--output", type=Path, default=repository_root / "output.csv")
    parser.add_argument("--requests", type=Path)
    parser.add_argument(
        "--report",
        type=Path,
        default=Path(__file__).resolve().parent / "evaluation.md",
    )
    args = parser.parse_args()

    passed, failed = evaluate(args.dataset_dir, args.output, args.report, args.requests)
    if failed:
        raise SystemExit(1)
    print(f"Evaluated output: {passed} passed, {failed} failed. Report: {args.report}")


if __name__ == "__main__":
    main()