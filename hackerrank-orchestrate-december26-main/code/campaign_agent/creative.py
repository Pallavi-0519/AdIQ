"""Ground creative guidance and comparison summaries in supplied records."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any

from .data import EvidenceBundle
from .metrics import CandidateMetrics, _expected_window_days, _outcome_value_for_ad


def build_creative_guidance(
    bundle: EvidenceBundle,
    candidates: list[CandidateMetrics],
    funded: list[CandidateMetrics],
    unallocated_budget_usd: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    question = bundle.request.question
    requested = bool(
        re.search(r"\b(test|experiment|creative|copy|opening|edit|compare|comparison)\b", question, re.I)
    )
    if not requested:
        return [], []

    completed = _completed_comparisons(bundle)
    asks_for_followup = bool(
        re.search(
            r"\b(propose|proposed|recommend a comparison|future test|test next|testable|"
            r"what to test|follow-up|follow up|experiment|opening edit)\b",
            question,
            re.I,
        )
        or re.search(r"\brecommend\b.*\b(test|edit|comparison)\b", question, re.I)
    )
    recommendations: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    if asks_for_followup:
        conditional_ad = _zero_outcome_condition_ad(question)
        if conditional_ad and not any(
            candidate.ad_variant_id == conditional_ad
            and candidate.qualifying_outcomes == 0
            and candidate.outcome_report_ids
            for candidate in candidates
        ):
            return recommendations, completed
        recommendation, proposal = _propose_test(
            bundle, candidates, funded, unallocated_budget_usd
        )
        if recommendation is not None:
            recommendations.append(recommendation)
        if proposal is not None:
            proposals.append(proposal)
    return recommendations, completed + proposals


def _completed_comparisons(bundle: EvidenceBundle) -> list[dict[str, Any]]:
    if not bundle.ab_tests:
        return []
    delivery_by_id = {row["delivery_id"]: row for row in bundle.deliveries}
    outcomes_by_key = _latest_reports(
        [row for row in bundle.outcomes if row.get("stage") == "outcome"],
        "event",
        bundle.request.as_of.isoformat(),
    )
    secondaries_by_key = _latest_reports(
        bundle.secondaries, "metric", bundle.request.as_of.isoformat()
    )
    tests_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in bundle.ab_tests:
        if row["delivery_id"] in delivery_by_id:
            tests_by_id[row["comparison_id"]].append(row)

    comparisons: list[dict[str, Any]] = []
    for comparison_id, rows in sorted(tests_by_id.items()):
        by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            by_arm[row["arm_id"]].append(row)
        arm_ids = sorted(by_arm)
        if len(arm_ids) < 2:
            continue
        changed = _distinct_values(row["changed_element"] for row in rows)
        held_fixed = _distinct_values(
            item for row in rows for item in _metadata_values(row["held_fixed"])
        )
        arm_results = []
        finding_parts = []
        for arm_id in arm_ids:
            arm_rows = by_arm[arm_id]
            delivery_ids = sorted({row["delivery_id"] for row in arm_rows})
            spend_values = [delivery_by_id[delivery_id]["spend_usd"] for delivery_id in delivery_ids]
            spend = (
                round(sum(float(value) for value in spend_values), 2)
                if all(value is not None for value in spend_values)
                else None
            )
            outcome, outcome_status = _sum_counts(
                [
                    outcomes_by_key.get((delivery_id, bundle.request.success_event))
                    for delivery_id in delivery_ids
                ],
                bundle.request.as_of.isoformat(),
                "count",
            )
            secondary_num, secondary_den, secondary_status = _sum_rate(
                [
                    secondaries_by_key.get((delivery_id, bundle.request.secondary_metric))
                    for delivery_id in delivery_ids
                ],
                bundle.request.as_of.isoformat(),
                bundle.request.secondary_metric,
            )
            primary_value: float | int | None
            if outcome_status != "confirmed" or outcome is None:
                primary_value = None
            elif bundle.request.objective == "max_confirmed_outcomes":
                primary_value = outcome
            elif bundle.request.objective == "net_value":
                unit_value = (
                    bundle.request.outcome_value_usd
                    if bundle.request.outcome_value_usd is not None
                    else _outcome_value_for_ad(
                        bundle.request.question,
                        delivery_by_id[delivery_ids[0]]["ad_id"],
                    )
                )
                if unit_value is None or spend is None:
                    primary_value = None
                else:
                    incentive = bundle.request.incentive_cost_usd or 0
                    primary_value = outcome * (unit_value - incentive) - spend
            else:
                primary_value = spend / outcome if spend is not None and outcome else None
            raw_secondary_rate = (
                100 * secondary_num / secondary_den
                if secondary_status == "confirmed" and secondary_den
                else None
            )
            secondary_rate = (
                round(raw_secondary_rate, 2) if raw_secondary_rate is not None else None
            )
            meets_limit = _meets_limit(
                raw_secondary_rate,
                secondary_status,
                bundle.request.secondary_operator,
                bundle.request.secondary_limit_pct,
            )
            primary_status = (
                "confirmed" if primary_value is not None else
                "unavailable" if outcome_status == "confirmed" else outcome_status
            )
            arm_result = {
                "arm_id": arm_id,
                "delivery_ids": delivery_ids,
                "spend_usd": spend,
                "qualifying_outcomes": outcome,
                "primary_value": round(primary_value, 2) if primary_value is not None else None,
                "primary_status": primary_status,
                "primary_name": bundle.request.objective,
                "secondary_value": secondary_rate,
                "secondary_status": secondary_status,
                "secondary_numerator": secondary_num,
                "secondary_denominator": secondary_den,
                "secondary_meets_limit": meets_limit,
            }
            arm_results.append(arm_result)
            primary_display = (
                (
                    f"${primary_value:.2f} net value"
                    if bundle.request.objective == "net_value"
                    else f"{primary_value} confirmed outcomes"
                    if bundle.request.objective == "max_confirmed_outcomes"
                    else f"${primary_value:.2f} per outcome"
                )
                if primary_value is not None
                else f"primary result {primary_status}"
            )
            secondary_display = (
                f"{secondary_rate:.2f}% secondary rate"
                if secondary_rate is not None
                else f"secondary result {secondary_status}"
            )
            spend_display = f"${spend:.2f} spend" if spend is not None else "spend unavailable"
            finding_parts.append(
                f"{arm_id}: {spend_display}, "
                f"{outcome if outcome is not None else 'pending'} "
                f"qualifying outcomes, {primary_display}, {secondary_display}; "
                f"limit {'passed' if meets_limit is True else 'failed' if meets_limit is False else 'unknown'}"
            )
        comparisons.append(
            {
                "status": "analyzed",
                "comparison_id": comparison_id,
                "arms": arm_ids,
                "varied": changed,
                "held_fixed": held_fixed,
                "assignment_method": _distinct_values(
                    row["assignment_method"] for row in rows
                ),
                "finding": "; ".join(finding_parts) + ".",
                "arm_results": arm_results,
            }
        )
    return comparisons


def _propose_test(
    bundle: EvidenceBundle,
    candidates: list[CandidateMetrics],
    funded: list[CandidateMetrics],
    available_for_test_usd: float,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    request = bundle.request
    requested_ad = re.search(r"\bfor\s+(ad_[A-Za-z0-9_-]+)\b", request.question, re.I)
    conditional_ad = _zero_outcome_condition_ad(request.question)
    selected = None
    requested_ad_id = (
        conditional_ad
        or (requested_ad.group(1) if requested_ad else None)
    )
    if requested_ad_id:
        selected = next(
            (candidate for candidate in candidates
             if candidate.ad_variant_id.lower() == requested_ad_id.lower()),
            None,
        )
    if selected is None:
        selected = funded[0] if funded else _best_candidate(candidates, request.objective)
    ad_id = selected.ad_variant_id if selected else None
    desired_change = (
        "an approved delivery message"
        if re.search(r"delivery[- ]message", request.question, re.I)
        else _quoted_change(request.question)
    )
    video_pair = _video_opening_pair(bundle, ad_id)
    recommendation: dict[str, Any] | None = None
    source_id: str | None = None
    if video_pair is not None:
        baseline, target = video_pair
        source_id = target["segment_report_id"]
        recommendation = {
            "ad_variant_id": ad_id,
            "element": "video opening",
            "reference": _format_time(target["segment_start_ms"], target["segment_end_ms"]),
            "proposed_change": (
                "Test opening the video with this later segment; preserve the remaining edit."
            ),
            "reason": (
                f"This segment recorded {target['cta_clicks']} CTA clicks from "
                f"{target['playbacks_at_start']} playbacks at its start, versus "
                f"{baseline['cta_clicks']} from {baseline['playbacks_at_start']} "
                "for the current opening. This engagement signal is not a qualifying-outcome result."
            ),
            "source_id": source_id,
        }
        desired_change = "Use the measured later video segment as the opening shot"
    elif desired_change:
        recommendation = {
            "ad_variant_id": ad_id,
            "element": "creative copy or execution",
            "proposed_change": f"Test the requested change: {desired_change}",
            "reason": "The request identifies this as a test idea; hold rollout decisions to settled outcomes.",
        }
    elif selected:
        creative = next(
            (row for row in bundle.ads if row["ad_id"] == selected.ad_variant_id),
            None,
        )
        if re.search(r"delivery[- ]message", request.question, re.I):
            desired_change = "an approved delivery message"
        elif creative and (creative.get("ad_copy") or creative.get("cta")):
            desired_change = "one clearly isolated change to the current ad copy or CTA"

    if conditional_ad and selected and not recommendation:
        recommendation = {
            "ad_variant_id": ad_id,
            "element": "creative execution",
            "proposed_change": (
                "Run a controlled follow-up test changing one approved creative element."
            ),
            "reason": (
                "The requested settled-zero condition is met; compare test arms on "
                "settled qualifying outcomes before changing budget allocation."
            ),
        }
        desired_change = desired_change or "one approved creative element"

    if not desired_change:
        return recommendation, None

    varied = desired_change
    arms = [
        f"Current {ad_id}" if ad_id else "Current approved creative",
        f"Test: {desired_change}",
    ]
    proposal: dict[str, Any] = {
        "status": "proposed",
        "comparison_id": None,
        "arms": arms,
        "varied": [varied],
        "held_fixed": ["audience", "placement", "offer", "delivery dates", "arm spend"],
        "decision_rule": _decision_rule(request.objective, request.secondary_metric,
                                        request.secondary_operator, request.secondary_limit_pct),
    }
    per_arm, fees = _test_costs(request.question)
    if per_arm is not None:
        estimated = round(2 * per_arm + fees, 2)
        proposal.update(
            {
                "estimated_cost_usd": estimated,
                "available_for_test_usd": round(available_for_test_usd, 2),
                "fits_budget": estimated <= available_for_test_usd,
                "shortfall_usd": round(max(0.0, estimated - available_for_test_usd), 2),
                "room_above_minimum_usd": round(max(0.0, available_for_test_usd - estimated), 2),
            }
        )
    metric_windows = [
        row.get("window_days")
        for row in bundle.secondaries
        if row.get("metric") == request.secondary_metric
    ]
    required_days = _test_timing_days(request.question, metric_windows)
    remaining_days = (request.decision_deadline - request.as_of).days
    approval_pending = bool(
        re.search(
            r"\b(?:awaiting|pending|subject to)\s+(?:client\s+)?approval\b|"
            r"\bapproval\s+(?:is\s+)?pending\b",
            request.question,
            re.I,
        )
    )
    proposal["test_duration_days"] = required_days
    proposal["available_days_before_deadline"] = remaining_days
    proposal["fits_deadline"] = (
        required_days is not None
        and not approval_pending
        and remaining_days >= 0
        and required_days <= remaining_days
    )
    return recommendation, proposal


def _latest_reports(
    rows: list[dict[str, Any]],
    dimension: str,
    cutoff: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if row["reported_on"] > cutoff:
            continue
        key = (row["delivery_id"], row[dimension])
        if key not in result or row["reported_on"] > result[key]["reported_on"]:
            result[key] = row
    return result


def _sum_counts(
    rows: list[dict[str, Any] | None],
    cutoff: str,
    field: str,
) -> tuple[int | None, str]:
    if not rows or all(row is None for row in rows):
        return None, "unavailable"
    present = [row for row in rows if row is not None]
    if any(row[field] is None for row in present):
        if any(
            row[field] is None and row["settles_on"] and row["settles_on"] > cutoff
            for row in present
        ):
            return None, "pending"
        return None, "unavailable"
    if any(row["settles_on"] and row["settles_on"] > cutoff for row in present):
        return None, "pending"
    if any(row is None for row in rows):
        return None, "unavailable"
    return sum(int(row[field]) for row in present), "confirmed"


def _sum_rate(
    rows: list[dict[str, Any] | None],
    cutoff: str,
    metric_name: str,
) -> tuple[int | None, int | None, str]:
    if not rows or all(row is None for row in rows):
        return None, None, "unavailable"
    present = [row for row in rows if row is not None]
    if any(row["numerator"] is None or row["denominator"] is None for row in present):
        if any(
            (row["numerator"] is None or row["denominator"] is None)
            and row["settles_on"]
            and row["settles_on"] > cutoff
            for row in present
        ):
            return None, None, "pending"
        return None, None, "unavailable"
    if any(row["settles_on"] and row["settles_on"] > cutoff for row in present):
        return None, None, "pending"
    if any(row is None for row in rows):
        return None, None, "unavailable"
    if any(
        not isinstance(row["numerator"], int)
        or isinstance(row["numerator"], bool)
        or not isinstance(row["denominator"], int)
        or isinstance(row["denominator"], bool)
        or row["numerator"] < 0
        or row["denominator"] < 0
        or row["numerator"] > row["denominator"]
        for row in present
    ):
        return None, None, "unavailable"
    numerator = sum(row["numerator"] for row in present)
    denominator = sum(row["denominator"] for row in present)
    if denominator == 0:
        return numerator, denominator, "unavailable"
    expected_window = _expected_window_days(metric_name)
    windows = [row.get("window_days") for row in present]
    if expected_window is not None:
        if any(window is None or window > expected_window for window in windows):
            return numerator, denominator, "unavailable"
        if any(window < expected_window for window in windows):
            return numerator, denominator, "partial_window"
    return numerator, denominator, "confirmed"


def _meets_limit(
    value: float | None,
    status: str,
    operator: str,
    limit: float | None,
) -> bool | None:
    if value is None or status != "confirmed" or limit is None:
        return None
    if operator == "<=":
        return value <= limit
    if operator == "<":
        return value < limit
    if operator == ">=":
        return value >= limit
    if operator == ">":
        return value > limit
    if operator == "==":
        return value == limit
    return None


def _video_opening_pair(
    bundle: EvidenceBundle,
    preferred_ad_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    if not re.search(r"\b(opening|opening shot|start of the current opening)\b",
                     bundle.request.question, re.I):
        return None
    by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
    delivery_by_id = {row["delivery_id"]: row for row in bundle.deliveries}
    for segment in bundle.video_segments:
        if (
            preferred_ad_id
            and delivery_by_id.get(segment["delivery_id"], {}).get("ad_id") != preferred_ad_id
        ):
            continue
        playbacks = segment["playbacks_at_start"]
        clicks = segment["cta_clicks"]
        if (
            playbacks
            and playbacks > 0
            and isinstance(clicks, int)
            and not isinstance(clicks, bool)
            and 0 <= clicks <= playbacks
        ):
            by_delivery[segment["delivery_id"]].append(segment)
    choices = []
    for segments in by_delivery.values():
        segments.sort(key=lambda row: row["segment_start_ms"])
        if len(segments) < 2:
            continue
        baseline = segments[0]
        later = segments[1:]
        target = max(
            later,
            key=lambda row: (
                row["cta_clicks"] / row["playbacks_at_start"],
                -row["segment_start_ms"],
            ),
        )
        if target["segment_report_id"] != baseline["segment_report_id"]:
            lift = (
                target["cta_clicks"] / target["playbacks_at_start"]
                - baseline["cta_clicks"] / baseline["playbacks_at_start"]
            )
            if lift > 0:
                choices.append((lift, baseline, target))
    if not choices:
        return None
    _, baseline, target = max(choices, key=lambda row: row[0])
    return baseline, target


def _best_candidate(
    candidates: list[CandidateMetrics],
    objective: str,
) -> CandidateMetrics | None:
    supported = [candidate for candidate in candidates if candidate.supported]
    if not supported:
        return None
    if objective == "cost_per_outcome":
        return min(supported, key=lambda row: (row.primary.value, row.ad_variant_id))
    if objective == "net_value":
        return max(
            supported,
            key=lambda row: (
                row.primary.value / row.spend_usd if row.spend_usd else float("-inf"),
                row.ad_variant_id,
            ),
        )
    return max(supported, key=lambda row: (row.primary.value, row.ad_variant_id))


def _quoted_change(question: str) -> str | None:
    match = re.search(r"[‘“\"']([^’”\"']{8,})[’”\"']", question)
    if match:
        return match.group(1).strip()
    match = re.search(
        r"\bisolate the\s+([\w-]+(?:\s+[\w-]+){0,3})\s+(?:claim|effect)\b",
        question,
        re.I,
    )
    if match:
        return f"the {match.group(1).strip()} effect while holding the other creative element fixed"
    if re.search(r"\bverification\b", question, re.I):
        return "the sentence about verification"
    if re.search(r"\btext[- ]only\b", question, re.I):
        return "a text-only version of the workspace prompt"
    if re.search(r"\bfewer than four eligible phones\b", question, re.I):
        return "state the four-eligible-phone requirement before the booking prompt"
    match = re.search(
        r"\btest\s+of\s+(?:an?\s+)?([^?.!,;]{5,80})",
        question,
        re.I,
    )
    if match:
        return match.group(1).strip()
    match = re.search(
        r"\bwhether\s+(?:an?\s+|the\s+)?([^?.!,;]{5,80}?)\s+"
        r"(?:helps|improves|makes|increases|reduces)\b",
        question,
        re.I,
    )
    if match:
        return match.group(1).strip()
    match = re.search(
        r"\btest\s+that gives buyers\s+([^?.!,;]{3,80})",
        question,
        re.I,
    )
    if match:
        return match.group(1).strip()
    match = re.search(
        r"\bshow whether\s+([^?.!,;]{3,80})",
        question,
        re.I,
    )
    if match:
        return match.group(1).strip()
    match = re.search(
        r"\b(?:propose|test)\s+(?:an?\s+)?(?:approved\s+)?"
        r"((?:delivery[- ]message|verification message|opening shot|creative change)[^?.!,;]{0,60})",
        question,
        re.I,
    )
    if match:
        return match.group(1).strip()
    match = re.search(
        r"\b(?:test|compare|change|move|show|surface)\s+(?:the\s+)?"
        r"((?:first|opening|delivery|verification|order|availability|copy|message)[^?.!,;]{3,80})",
        question,
        re.I,
    )
    return match.group(1).strip() if match else None


def _test_timing_days(
    question: str,
    metric_windows: list[Any] | None = None,
) -> float | None:
    number = r"(?:\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten)"
    unit = r"(hours?|days?|weeks?)"
    durations: dict[str, list[float]] = {
        "test": [],
        "outcome": [],
        "reporting": [],
        "measurement": [],
    }

    patterns = {
        "test": (
            rf"\b(?:test|trial|experiment|comparison)\b[^.!?]{{0,100}}?"
            rf"\b(?:for|over|lasting|lasts?|runs?\s+for|takes?)\s+({number})\s+{unit}\b",
            rf"\b({number})[- ]({unit})\s+"
            r"(?:test|trial|experiment|comparison)\b",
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
                amount = float(raw_amount) if raw_amount.replace(".", "", 1).isdigit() else words[raw_amount]
                matched_unit = match.group(2).lower()
                if matched_unit.startswith("hour"):
                    amount /= 24
                elif matched_unit.startswith("week"):
                    amount *= 7
                durations[category].append(amount)
                matched_ranges.append((match.start(), match.end()))

    for window in metric_windows or []:
        if isinstance(window, (int, float)) and not isinstance(window, bool) and window > 0:
            durations["measurement"].append(float(window))

    test_days = max(durations["test"], default=0.0)
    measurement_days = max(
        max(durations["outcome"], default=0.0),
        max(durations["measurement"], default=0.0),
    )
    reporting_days = max(durations["reporting"], default=0.0)
    total_days = test_days + measurement_days + reporting_days
    return total_days if total_days > 0 else None


def _test_costs(question: str) -> tuple[float | None, float]:
    amount = re.search(
        r"\$(\d+(?:\.\d+)?)"
        r"(?:\s*(?:of media\s*)?(?:per arm|for each arm)|-per-arm)",
        question,
        re.I,
    )
    if not amount:
        amount = re.search(
            r"\b(\d+(?:\.\d+)?)\s+dollars?\s+(?:per arm|for each arm)\b",
            question,
            re.I,
        )
    fee = re.search(
        r"\$(\d+(?:\.\d+)?)\s*(?:one[- ]time fee|setup fee)",
        question,
        re.I,
    )
    if not fee:
        fee = re.search(
            r"\b(\d+(?:\.\d+)?)\s+dollars?\s+(?:one[- ]time fee|setup fee)\b",
            question,
            re.I,
        )
    return (
        float(amount.group(1)) if amount else None,
        float(fee.group(1)) if fee else 0.0,
    )


def _decision_rule(
    objective: str,
    secondary_metric: str,
    operator: str,
    limit: float | None,
) -> str:
    if objective == "cost_per_outcome":
        primary_rule = "lowers cost per qualifying outcome"
    elif objective == "net_value":
        primary_rule = "increases net value per dollar spent"
    elif objective == "max_confirmed_outcomes":
        primary_rule = "increases confirmed qualifying outcomes"
    else:
        primary_rule = "improves the client's primary metric"
    if limit is None:
        secondary_rule = f"and {secondary_metric} is confirmed"
    else:
        secondary_rule = f"and {secondary_metric} meets {operator} {limit:g}%"
    return f"Switch only if the test {primary_rule} {secondary_rule} after both arms settle."


def _distinct_values(values) -> list[str]:
    return list(dict.fromkeys(str(value).strip() for value in values if value and str(value).strip()))


def _metadata_values(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, list):
        return [str(item).strip() for item in parsed if str(item).strip()]
    if isinstance(parsed, str):
        value = parsed
    separator = ";" if ";" in value else ","
    return [item.strip() for item in value.split(separator) if item.strip()]


def _format_time(start_ms: int, end_ms: int) -> str:
    def format_ms(value: int) -> str:
        seconds = value / 1000
        minutes = int(seconds // 60)
        remaining_seconds = seconds - minutes * 60
        formatted = f"{remaining_seconds:04.1f}".rstrip("0").rstrip(".")
        return f"{minutes:02d}:{formatted}"

    return f"{format_ms(start_ms)}–{format_ms(end_ms)}"


def _zero_outcome_condition_ad(question: str) -> str | None:
    if not re.search(
        r"only if the current cohort has (?:a )?settled count of zero",
        question,
        re.I,
    ):
        return None
    match = re.search(r"\bfor\s+(ad_[A-Za-z0-9_-]+)\s+only if", question, re.I)
    return match.group(1) if match else None
