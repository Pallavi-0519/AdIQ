"""Generate one deterministic campaign allocation plan per marketing request."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

from campaign_agent.data import CampaignData, load_requests
from campaign_agent.planner import plan_case


OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]
JSON_COLUMNS = {
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
}


def generate_output(
    dataset_dir: Path,
    output_path: Path,
    request_path: Path | None = None,
) -> int:
    requests = load_requests(request_path or dataset_dir / "marketing_requests.csv")
    plans: list[dict[str, Any]] = []
    with CampaignData(dataset_dir) as data:
        for request in requests:
            bundle = data.get_evidence(request)
            plans.append(plan_case(bundle))

    if len(plans) != len(requests):
        raise RuntimeError(f"Generated {len(plans)} plans for {len(requests)} requests")
    plan_ids = [plan["case_id"] for plan in plans]
    request_ids = [request.case_id for request in requests]
    if plan_ids != request_ids or len(set(plan_ids)) != len(plan_ids):
        raise RuntimeError("Generated plans do not match request IDs exactly once in source order")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for plan in plans:
            record = {}
            for column in OUTPUT_COLUMNS:
                value = plan[column]
                if column in JSON_COLUMNS:
                    value = json.dumps(
                        value,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    )
                elif column == "unallocated_budget_usd":
                    value = f"{float(value):.2f}"
                record[column] = value
            writer.writerow(record)
    if request_path is None:
        _write_usage_report(len(requests))
    return len(plans)


def _write_usage_report(request_count: int) -> None:
    report_path = Path(__file__).resolve().parent / "evaluation" / "usage_report.md"
    average_tokens = 0.0
    average_cost = 0.0
    report_path.write_text(
        "\n".join(
            [
                "# Token usage and cost",
                "",
                f"Requests in this run: {request_count}.",
                "Providers/models used: none (deterministic Python; no model calls).",
                "Model calls: 0.",
                "Input tokens: 0; output tokens: 0; total tokens: 0.",
                f"Average tokens per request: {average_tokens:.2f}.",
                "Estimated total model cost: $0.00.",
                f"Estimated model cost per request: ${average_cost:.4f}.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def main() -> None:
    repository_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, default=repository_root / "dataset")
    parser.add_argument("--output", type=Path, default=repository_root / "output.csv")
    parser.add_argument("--requests", type=Path)
    args = parser.parse_args()
    request_count = generate_output(args.dataset_dir, args.output, args.requests)
    print(f"Wrote {request_count} campaign plans to {args.output}")


if __name__ == "__main__":
    main()