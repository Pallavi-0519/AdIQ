"""Constraint-first, deterministic budget planning."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from .creative import build_creative_guidance
from .data import EvidenceBundle, MarketingRequest
from .metrics import (
    CandidateMetrics,
    MetricValue,
    _outcome_value_for_ad,
    analyze_candidates,
    unresolved_cohort_details,
)


MIN_OUTCOMES_PATTERN = re.compile(
    r"\bat least\s+(\d+)\s+confirmed outcomes?\b", re.IGNORECASE
)
SHARED_CAP_ADS_PATTERN = re.compile(
    r"shared cap covers\s+(ad_[A-Za-z0-9_-]+)\s+and\s+(ad_[A-Za-z0-9_-]+)\s+together",
    re.IGNORECASE,
)
SHARED_CAP_VALUE_PATTERN = re.compile(
    r"shared cap published and effective on\s+(\d{4}-\d{2}-\d{2})"
    r"\s+(?:was|is)\s+\$(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
COMPLETE_BLOCK_PATTERN = re.compile(
    r"at most one complete block\b.{0,160}\bno partial blocks\b",
    re.IGNORECASE,
)


def plan_case(bundle: EvidenceBundle) -> dict[str, Any]:
    request = bundle.request
    candidates = analyze_candidates(bundle)
    scopes_by_id = {scope["scope_id"]: scope for scope in bundle.scopes}
    ads_by_id = {ad["ad_id"]: ad for ad in bundle.ads}
    minimum_outcomes = _minimum_confirmed_outcomes(request.question)

    candidates_by_scope: dict[str, list[tuple[CandidateMetrics, float]]] = defaultdict(list)
    for candidate in candidates:
        if not candidate.supported:
            continue
        if minimum_outcomes is not None and (
            candidate.qualifying_outcomes is None
            or candidate.qualifying_outcomes < minimum_outcomes
        ):
            continue
        cap = _candidate_spend_cap(candidate, scopes_by_id, bundle.limits)
        if cap > 0:
            candidates_by_scope[candidate.scope_id].append((candidate, cap))

    scope_options = [
        (candidate, cap, scopes_by_id[scope_id])
        for scope_id, options in candidates_by_scope.items()
        for candidate, cap in options
    ]
    scope_options.sort(key=lambda item: _candidate_rank(item[0], request.objective))
    remaining = round(request.budget_usd, 2)
    allocations: list[dict[str, Any]] = []
    funded: list[CandidateMetrics] = []
    shared_cap = _shared_cap_constraint(request.question, request.as_of.isoformat())
    shared_remaining = shared_cap[1] if shared_cap else None
    block_projection: dict[tuple[str, str], int] = {}
    scope_remaining = {
        scope_id: (
            max(0.0, _number(scope.get("max_spend_usd")))
            if _number(scope.get("max_spend_usd")) is not None
            else request.budget_usd
        )
        for scope_id, scope in scopes_by_id.items()
    }
    if COMPLETE_BLOCK_PATTERN.search(request.question):
        chosen = _choose_complete_block(scope_options, bundle.limits, remaining)
        if chosen is not None:
            candidate, amount, scope = chosen
            allocations.append(
                {
                    "ad_variant_id": candidate.ad_variant_id,
                    "scope": {"scope_id": candidate.scope_id},
                    "allocation_usd": amount,
                }
            )
            funded.append(candidate)
            remaining = round(remaining - amount, 2)
            block_projection[(candidate.ad_variant_id, candidate.scope_id)] = int(
                amount / candidate.spend_usd * candidate.qualifying_outcomes
            )
            scope_remaining[candidate.scope_id] = round(
                scope_remaining[candidate.scope_id] - amount, 2
            )
    else:
        for candidate, cap, scope in scope_options:
            if remaining <= 0:
                break
            candidate_shared_cap = (
                shared_remaining
                if shared_cap and candidate.ad_variant_id in shared_cap[0]
                else None
            )
            applicable_caps = [remaining, cap, scope_remaining[candidate.scope_id]]
            if candidate_shared_cap is not None:
                applicable_caps.append(candidate_shared_cap)
            amount = round(min(applicable_caps), 2)
            if amount <= 0:
                continue
            allocations.append(
                {
                    "ad_variant_id": candidate.ad_variant_id,
                    "scope": {"scope_id": candidate.scope_id},
                    "allocation_usd": amount,
                }
            )
            funded.append(candidate)
            remaining = round(remaining - amount, 2)
            scope_remaining[candidate.scope_id] = round(
                scope_remaining[candidate.scope_id] - amount, 2
            )
            if candidate_shared_cap is not None:
                shared_remaining = round(shared_remaining - amount, 2)

    decision_metrics = []
    for candidate in sorted(candidates, key=lambda row: (row.scope_id, row.ad_variant_id)):
        metric_row = _candidate_metric_json(candidate, request)
        projection = block_projection.get((candidate.ad_variant_id, candidate.scope_id))
        if projection is not None:
            metric_row["projection"] = {
                "qualifying_outcomes": projection,
                "status": "projected",
                "method": "floor(block_budget / historical_spend * confirmed_outcomes)",
            }
        decision_metrics.append(metric_row)
    refs = _evidence_references(bundle, candidates, ads_by_id)
    creative_recommendations, comparisons = build_creative_guidance(
        bundle, candidates, funded, remaining
    )
    rationale = _rationale(
        request.budget_usd, remaining, funded, scopes_by_id, block_projection
    )
    pending_note = _pending_follow_up(bundle, candidates)
    if pending_note:
        rationale += " " + pending_note
    return {
        "case_id": request.case_id,
        "allocations_json": allocations,
        "unallocated_budget_usd": remaining,
        "decision_metrics_json": decision_metrics,
        "creative_recommendations_json": creative_recommendations,
        "comparisons_json": comparisons,
        "evidence_refs_json": refs,
        "rationale": rationale,
    }


def _candidate_spend_cap(
    candidate: CandidateMetrics,
    scopes_by_id: dict[str, dict[str, Any]],
    limits: list[dict[str, Any]],
) -> float:
    scope = scopes_by_id[candidate.scope_id]
    scope_cap = _number(scope["max_spend_usd"])
    if scope_cap is not None and scope_cap <= 0:
        return 0

    caps = [scope_cap] if scope_cap is not None else []
    for limit in _latest_ad_limits(limits).get(
        (candidate.scope_id, candidate.ad_variant_id), []
    ):
        max_spend = _number(limit["max_spend_usd"])
        if max_spend is not None:
            caps.append(max(0.0, max_spend))

        capacity = _number(limit["remaining_capacity"])
        if capacity is not None:
            if (
                candidate.spend_usd is None
                or candidate.qualifying_outcomes is None
                or candidate.qualifying_outcomes <= 0
            ):
                return 0
            historical_cost = candidate.spend_usd / candidate.qualifying_outcomes
            caps.append(max(0.0, capacity * historical_cost))
    return min(caps) if caps else float("inf")


def _latest_ad_limits(
    limits: list[dict[str, Any]],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    latest: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for limit in limits:
        key = (limit["scope_id"], limit["ad_id"])
        limit_date = (limit["effective_on"], limit["reported_on"])
        current = latest.get(key, [])
        current_date = (
            (current[0]["effective_on"], current[0]["reported_on"])
            if current
            else None
        )
        if current_date is None or limit_date > current_date:
            latest[key] = [limit]
        elif limit_date == current_date:
            current.append(limit)
    return latest


def _shared_cap_constraint(
    question: str,
    as_of: str,
) -> tuple[set[str], float] | None:
    ad_match = SHARED_CAP_ADS_PATTERN.search(question)
    if not ad_match:
        return None
    dated_caps = [
        (effective_on, float(amount))
        for effective_on, amount in SHARED_CAP_VALUE_PATTERN.findall(question)
        if effective_on <= as_of
    ]
    if not dated_caps:
        return None
    _, amount = max(dated_caps, key=lambda item: item[0])
    return {ad_match.group(1), ad_match.group(2)}, amount


def _choose_complete_block(
    scope_options: list[tuple[CandidateMetrics, float, dict[str, Any]]],
    limits: list[dict[str, Any]],
    budget: float,
) -> tuple[CandidateMetrics, float, dict[str, Any]] | None:
    active_limits = _latest_ad_limits(limits)
    eligible = []
    for candidate, cap, scope in scope_options:
        if (
            candidate.spend_usd is None
            or candidate.spend_usd <= 0
            or candidate.qualifying_outcomes is None
        ):
            continue
        active = active_limits.get((candidate.scope_id, candidate.ad_variant_id), [])
        block_values = [
            value for value in (_number(limit.get("max_spend_usd")) for limit in active)
            if value is not None
        ]
        amount = min(block_values) if block_values else None
        scope_cap = _number(scope.get("max_spend_usd"))
        if (
            amount is None
            or amount <= 0
            or amount > budget
            or amount > cap
            or (scope_cap is not None and amount > scope_cap)
        ):
            continue
        projection = int(amount / candidate.spend_usd * candidate.qualifying_outcomes)
        eligible.append((projection, candidate, amount, scope))
    if not eligible:
        return None
    _, candidate, amount, scope = max(
        eligible,
        key=lambda item: (item[0], -item[2], item[1].ad_variant_id),
    )
    return candidate, round(amount, 2), scope


def _candidate_rank(candidate: CandidateMetrics, objective: str) -> tuple[Any, ...]:
    value = candidate.primary.value
    if objective == "cost_per_outcome":
        return (value if value is not None else float("inf"), candidate.ad_variant_id)
    if objective == "net_value":
        efficiency = (
            float(value) / candidate.spend_usd
            if value is not None and candidate.spend_usd > 0
            else float("-inf")
        )
        return (-efficiency, candidate.ad_variant_id)
    if objective == "max_confirmed_outcomes":
        return (
            -(candidate.qualifying_outcomes or 0),
            candidate.spend_usd / max(candidate.qualifying_outcomes or 1, 1),
            candidate.ad_variant_id,
        )
    return (candidate.ad_variant_id,)


def _candidate_metric_json(
    candidate: CandidateMetrics,
    request: MarketingRequest,
) -> dict[str, Any]:
    return {
        "ad_variant_id": candidate.ad_variant_id,
        "scope": {"scope_id": candidate.scope_id},
        "spend_usd": candidate.spend_usd,
        "qualifying_outcomes": candidate.qualifying_outcomes,
        "primary": _primary_metric_json(candidate, request),
        "secondary": _secondary_metric_json(candidate, request.question),
    }


def _primary_metric_json(
    candidate: CandidateMetrics,
    request: MarketingRequest,
) -> dict[str, Any]:
    primary = _metric_json(candidate.primary)
    if not re.search(r"\b(reversed|one credited order)\b", request.question, re.I):
        return primary
    outcomes = candidate.qualifying_outcomes
    spend = candidate.spend_usd
    if (
        candidate.primary.status != "confirmed"
        or outcomes is None
        or outcomes <= 0
        or spend is None
    ):
        return primary
    revised_outcomes = outcomes - 1
    if candidate.primary.name == "net_value":
        unit_value = (
            request.outcome_value_usd
            if request.outcome_value_usd is not None
            else _outcome_value_for_ad(request.question, candidate.ad_variant_id)
        )
        if unit_value is None:
            return primary
        incentive = request.incentive_cost_usd or 0
        revised_value = revised_outcomes * (unit_value - incentive) - spend
        current_value = outcomes * (unit_value - incentive) - spend
        primary["one_outcome_reversal"] = {
            "revised_value": round(revised_value, 2),
            "change_usd": round(revised_value - current_value, 2),
            "unit": "USD",
        }
    elif candidate.primary.name == "max_confirmed_outcomes":
        primary["one_outcome_reversal"] = {
            "revised_value": revised_outcomes,
            "change": -1,
            "unit": "count",
        }
    elif candidate.primary.name == "cost_per_outcome" and revised_outcomes > 0:
        primary["one_outcome_reversal"] = {
            "revised_value": round(spend / revised_outcomes, 2),
            "change": round(spend / revised_outcomes - spend / outcomes, 2),
            "unit": "USD",
        }
    return primary


def _secondary_metric_json(
    candidate: CandidateMetrics,
    question: str,
) -> dict[str, Any]:
    secondary = {
        **_metric_json(candidate.secondary),
        "numerator": candidate.secondary.numerator,
        "denominator": candidate.secondary.denominator,
        "operator": candidate.secondary_operator,
        "limit": candidate.secondary_limit,
        "meets_limit": candidate.meets_limit,
    }
    value = candidate.secondary.value
    limit = candidate.secondary_limit
    if value is not None and limit is not None and candidate.secondary.status == "confirmed":
        if candidate.secondary_operator in ("<=", "<"):
            secondary["limit_cushion_percentage_points"] = round(limit - value, 2)
        elif candidate.secondary_operator in (">=", ">"):
            secondary["limit_cushion_percentage_points"] = round(value - limit, 2)

    numerator = candidate.secondary.numerator
    denominator = candidate.secondary.denominator
    if (
        re.search(r"\b(largest number|maximum number|how many).{0,80}\b(tolerate|within|under)\b", question, re.I)
        and numerator is not None
        and denominator
        and limit is not None
        and candidate.secondary.status == "confirmed"
    ):
        allowed = _largest_allowed_numerator(
            candidate.secondary_operator, limit, denominator
        )
        secondary["largest_numerator_within_limit"] = allowed
        secondary["additional_events_tolerated"] = allowed - numerator

    if (
        numerator is not None
        and denominator
        and re.search(
            r"\b(one additional|one more|second|one of the currently verified|"
            r"one credited order were reversed)\b",
            question,
            re.I,
        )
        and candidate.secondary.status == "confirmed"
    ):
        decrease = bool(
            re.search(
                r"\bone of the (?:currently )?(?:verified|successful|approved|published)"
                r"[^.]{0,80}\bfailed\b",
                question,
                re.I,
            )
        )
        stress_numerator = max(0, numerator - 1) if decrease else numerator + 1
        stress_possible = numerator > 0 if decrease else numerator < denominator
        stress_value = (
            round(100 * stress_numerator / denominator, 2)
            if stress_possible
            else None
        )
        secondary["stress_test"] = {
            "scenario": (
                "one fewer successful outcome"
                if decrease
                else "one additional adverse event"
            ),
            "possible_with_fixed_cohort": stress_possible,
            "numerator": stress_numerator,
            "denominator": denominator,
            "value": stress_value,
            "unit": "percent",
            "meets_limit": _rate_meets_limit(
                100 * stress_numerator / denominator,
                candidate.secondary_operator,
                limit,
            ) if limit is not None and stress_possible else None,
        }

    unresolved = unresolved_cohort_details(question)
    if unresolved and numerator is not None and candidate.secondary.status == "confirmed":
        total, adjudicated, unresolved_count = unresolved
        if denominator == adjudicated and total == adjudicated + unresolved_count:
            lower = 100 * numerator / total
            upper = 100 * (numerator + unresolved_count) / total
            if candidate.secondary_operator in ("<=", "<"):
                best, worst = lower, upper
            else:
                best, worst = upper, lower
            tolerated = (
                _largest_allowed_numerator(candidate.secondary_operator, limit, total) - numerator
                if limit is not None and candidate.secondary_operator in ("<=", "<")
                else None
            )
            secondary["uncertainty_bounds"] = {
                "best_case_rate_pct": round(best, 2),
                "worst_case_rate_pct": round(worst, 2),
                "lower_bound_rate_pct": round(lower, 2),
                "upper_bound_rate_pct": round(upper, 2),
                "unresolved_count": unresolved_count,
                "additional_events_tolerated": tolerated,
                "worst_case_meets_limit": _rate_meets_limit(
                    worst, candidate.secondary_operator, limit
                ) if limit is not None else None,
            }
    return secondary


def _metric_json(metric: MetricValue) -> dict[str, Any]:
    return {
        "name": metric.name,
        "value": metric.value,
        "unit": metric.unit,
        "status": metric.status,
    }


def _evidence_references(
    bundle: EvidenceBundle,
    candidates: list[CandidateMetrics],
    ads_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, str]]:
    references: dict[str, str] = {
        bundle.request.case_id: (
            f"Request budget ${bundle.request.budget_usd:.2f}; evidence cutoff "
            f"{bundle.request.as_of.isoformat()}; decision deadline "
            f"{bundle.request.decision_deadline.isoformat()}."
        ),
        bundle.request.campaign_id: _brief_evidence_detail(bundle.brief),
    }
    relevant_outcome_ids = {
        row["report_id"]
        for row in bundle.outcomes
        if row["event"] == bundle.request.success_event
        and row.get("stage") == "outcome"
    }
    relevant_secondary_ids = {
        row["report_id"]
        for row in bundle.secondaries
        if row["metric"] == bundle.request.secondary_metric
    }
    scope_names = {
        row["scope_id"]: ", ".join(
            str(row[key])
            for key in (
                "country",
                "region",
                "audience",
                "platform",
                "channel",
                "device",
                "os",
                "language",
                "age_band",
            )
            if row.get(key)
        )
        for row in bundle.scopes
    }
    for scope in bundle.scopes:
        detail = f"Placement eligibility is {scope.get('eligible')!r}; "
        detail += f"spend cap is {scope.get('max_spend_usd')!r}."
        if scope_names.get(scope["scope_id"]):
            detail += f" Market/audience: {scope_names[scope['scope_id']]}."
        references[scope["scope_id"]] = detail

    for delivery in bundle.deliveries:
        spend = delivery["spend_usd"]
        market = scope_names.get(delivery["scope_id"], delivery["scope_id"])
        if spend is None:
            detail = f"{delivery['ad_id']} ran in {market} on {delivery['delivery_date']}; spend is unavailable."
        else:
            detail = (
                f"{delivery['ad_id']} ran in {market} on {delivery['delivery_date']}; "
                f"observed spend ${float(spend):.2f}."
            )
        if delivery.get("impressions") is not None and delivery.get("clicks") is not None:
            detail += (
                f" {delivery['impressions']} impressions and {delivery['clicks']} clicks."
            )
        if delivery.get("interactions") is not None:
            detail += f" {delivery['interactions']} interactions."
        if delivery.get("video_starts") is not None:
            detail += f" {delivery['video_starts']} video starts."
        references[delivery["delivery_id"]] = detail
    for report in bundle.outcomes:
        if report["report_id"] in relevant_outcome_ids:
            count = report["count"]
            cutoff = bundle.request.as_of.isoformat()
            if count is None:
                status = (
                    "pending"
                    if report["settles_on"] and report["settles_on"] > cutoff
                    else "unavailable"
                )
            else:
                status = (
                    "pending"
                    if report["settles_on"] and report["settles_on"] > cutoff
                    else "confirmed"
                )
            references[report["report_id"]] = (
                f"{report['stage']} {report['event']} report for "
                f"{report['delivery_id']}: {count!r} ({status}), reported {report['reported_on']}, "
                f"settles {report['settles_on']}; definition: "
                f"{report.get('measurement_definition') or 'not supplied'}."
            )
    for report in bundle.secondaries:
        if report["report_id"] in relevant_secondary_ids:
            has_counts = (
                report["numerator"] is not None
                and report["denominator"] is not None
            )
            cutoff = bundle.request.as_of.isoformat()
            if not has_counts:
                status = (
                    "pending"
                    if report["settles_on"] and report["settles_on"] > cutoff
                    else "unavailable"
                )
            else:
                status = (
                    "pending"
                    if report["settles_on"] and report["settles_on"] > cutoff
                    else "confirmed"
                )
            references[report["report_id"]] = (
                f"{report['metric']} for {report['delivery_id']}: "
                f"{report['numerator']}/{report['denominator']} ({status}), reported "
                f"{report['reported_on']}, settles {report['settles_on']}, "
                f"observation window {report.get('window_days', 'not supplied')} days."
            )
    for limit in bundle.limits:
        references[limit["limit_id"]] = (
            f"Ad/scope limit effective {limit['effective_on']} and reported "
            f"{limit['reported_on']}: max spend ${limit['max_spend_usd']!r}, "
            f"remaining capacity {limit['remaining_capacity']!r}; {limit['reason']}."
        )
    for ad_id, ad in ads_by_id.items():
        details = []
        if ad.get("ad_copy"):
            details.append(f"Copy: {ad['ad_copy']}")
        if ad.get("cta"):
            details.append(f"CTA: {ad['cta']}")
        if ad.get("media_path"):
            availability = "present" if ad.get("media_exists") else "missing"
            details.append(f"Media asset ({availability}): {ad['media_path']}")
        references[ad_id] = "; ".join(details) or "Ad catalog record."
    for segment in bundle.video_segments:
        references[segment["segment_report_id"]] = (
            f"Video segment report for {segment['delivery_id']}, "
            f"{segment['segment_start_ms']}–{segment['segment_end_ms']} ms; "
            f"{segment['cta_clicks']!r} CTA clicks from "
            f"{segment['playbacks_at_start']} starting playbacks."
        )
    for test in bundle.ab_tests:
        references[test["comparison_id"]] = (
            f"Completed comparison; arm {test['arm_id']} maps to "
            f"{test['delivery_id']}, changed {test['changed_element']}, held "
            f"fixed {test['held_fixed']}, assignment {test['assignment_method']}, "
            f"reported {test['reported_on']}."
        )
    return [
        {"source_id": source_id, "detail": detail}
        for source_id, detail in sorted(references.items())
    ]


def _brief_evidence_detail(brief: str) -> str:
    labels = ("Primary metric", "Qualifying outcome", "Decision deadline")
    facts = []
    for label in labels:
        match = re.search(
            rf"(?m)^\s*-\s*\*\*{re.escape(label)}\*\*\s+(.+)$",
            brief,
        )
        if match:
            facts.append(f"{label}: {match.group(1).strip()}")
    return "; ".join(facts) if facts else "Campaign brief retrieved for client context."


def _pending_follow_up(bundle: EvidenceBundle, candidates: list[CandidateMetrics]) -> str:
    if not re.search(r"\b(pending|revisit|arrive|tomorrow)\b", bundle.request.question, re.I):
        return ""
    notes = []
    outcome_by_id = {row["report_id"]: row for row in bundle.outcomes}
    secondary_by_id = {row["report_id"]: row for row in bundle.secondaries}
    scopes = {row["scope_id"]: row for row in bundle.scopes}
    pending_candidates = [
        candidate
        for candidate in candidates
        if candidate.primary.status == "pending" or candidate.secondary.status == "pending"
    ]
    for candidate in sorted(
        pending_candidates,
        key=lambda row: _candidate_rank(row, bundle.request.objective),
    ):
        details = []
        settles_dates = []
        if candidate.primary.status == "pending":
            reports = [
                outcome_by_id[report_id]
                for report_id in candidate.outcome_report_ids
                if report_id in outcome_by_id
            ]
            settles = [row["settles_on"] for row in reports if row.get("settles_on")]
            settles_dates.extend(settles)
            details.append("the qualifying-outcome report is pending")
        if candidate.secondary.status == "pending":
            reports = [
                secondary_by_id[report_id]
                for report_id in candidate.secondary_report_ids
                if report_id in secondary_by_id
            ]
            settles = [row["settles_on"] for row in reports if row.get("settles_on")]
            settles_dates.extend(settles)
            details.append(f"{candidate.secondary.name} is pending")
        scope = scopes[candidate.scope_id]
        market = scope.get("region") or scope.get("country") or candidate.scope_id
        due = max(settles_dates) if settles_dates else None
        if due:
            details = [f"{detail} until {due}" for detail in details]
        timing = ""
        if due:
            timing = (
                " by the decision deadline"
                if due <= bundle.request.decision_deadline.isoformat()
                else " after the decision deadline"
            )
        if candidate.secondary.status == "pending":
            requirement = (
                f"then require {candidate.secondary_operator} "
                f"{candidate.secondary_limit:g}%"
                if candidate.secondary_limit is not None
                else "then verify the secondary limit"
            )
        else:
            requirement = "then verify the confirmed primary result and secondary limit"
        notes.append(
            f"Revisit {candidate.ad_variant_id} in {market} when "
            f"{' and '.join(details)}{timing}; {requirement} before committing."
        )
        if len(notes) == 2:
            break
    return " ".join(notes)


def _rationale(
    budget: float,
    unallocated: float,
    funded: list[CandidateMetrics],
    scopes_by_id: dict[str, dict[str, Any]],
    block_projection: dict[tuple[str, str], int],
) -> str:
    if not funded:
        return (
            "No spend is committed: the available records do not establish an eligible "
            "placement with settled primary evidence and a confirmed secondary-limit pass. "
            f"Keep the full ${budget:.2f} unallocated."
        )
    chosen = []
    for candidate in funded:
        scope = scopes_by_id[candidate.scope_id]
        label = scope.get("region") or scope.get("country") or candidate.scope_id
        outcome_text = (
            f"{block_projection[(candidate.ad_variant_id, candidate.scope_id)]} "
            "projected outcomes"
            if (candidate.ad_variant_id, candidate.scope_id) in block_projection
            else f"{candidate.primary.name} {candidate.primary.value:g}"
        )
        chosen.append(
            f"{candidate.ad_variant_id} in {label} at {outcome_text} "
            f"({candidate.secondary.name} {candidate.secondary.value:g}% "
            f"{candidate.secondary_operator} {candidate.secondary_limit:g}%)"
        )
    summary = "Fund " + "; ".join(chosen) + "."
    if unallocated > 0:
        summary += (
            f" Leave ${unallocated:.2f} of the ${budget:.2f} budget unallocated "
            "because eligible spend caps or supported evidence do not justify more."
        )
    else:
        summary += " The supported plan uses the full available budget."
    return summary


def _minimum_confirmed_outcomes(question: str) -> int | None:
    match = MIN_OUTCOMES_PATTERN.search(question)
    return int(match.group(1)) if match else None


def _largest_allowed_numerator(operator: str, limit: float, denominator: int) -> int:
    threshold = limit * denominator / 100
    if operator == "<=":
        return int(threshold // 1)
    if operator == "<":
        return max(0, int(threshold // 1) if threshold % 1 else int(threshold) - 1)
    if operator == ">=":
        return int(threshold) if threshold % 1 == 0 else int(threshold) + 1
    if operator == ">":
        return int(threshold) + 1
    if operator == "==":
        return int(threshold) if threshold % 1 == 0 else -1
    return -1


def _rate_meets_limit(value: float, operator: str, limit: float) -> bool | None:
    return {
        "<=": value <= limit,
        "<": value < limit,
        ">=": value >= limit,
        ">": value > limit,
        "==": value == limit,
    }.get(operator)


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None
