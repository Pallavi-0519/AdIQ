# Campaign Budget Agent

## Project overview

This project generates a budget-allocation plan for every scored request in
`dataset/marketing_requests.csv`. For each client campaign, it retrieves the
brief and relevant local evidence, calculates campaign performance, applies
eligibility and spend constraints, and writes the recommendation to the
submission `output.csv`.

The agent is deterministic Python. The challenge files do not specify a model
provider or API, so this implementation makes no model calls and does not
require API credentials.

## Solution approach and architecture

The solution is split into three main parts:

- `campaign_agent/data.py` loads and validates the requests, opens the supplied
  SQLite databases read-only, retrieves request-specific evidence, reads the
  campaign brief, and checks whether catalog media paths resolve safely under
  `dataset/media/`.
- `campaign_agent/metrics.py` groups delivery evidence by ad and eligible
  scope, uses report snapshots available by each request's `as_of` cutoff,
  calculates primary and secondary metrics, and distinguishes confirmed,
  pending, unavailable, and partial-window data.
- `campaign_agent/planner.py` ranks supported placements, applies request,
  scope, ad, capacity, shared-cap, and indivisible-block constraints, leaves
  unsupported budget unallocated, and assembles the rationale and evidence
  references.
- `campaign_agent/creative.py` summarizes supplied A/B tests and video-segment
  engagement and creates proposed tests when supported by the request and
  evidence. Proposed tests do not alter today's rollout allocation.
- `main.py` processes each request once, in source order, and writes the output
  CSV.
- `evaluation/main.py` validates output format and coverage, independently
  recomputes performance metrics, checks allocation constraints and citations,
  and validates creative/comparison records, including proposed-test budgets
  and deadline feasibility.

Allocations are supported only by settled primary results and a confirmed
secondary-limit pass. Missing, pending, zero-denominator, or incomplete evidence
does not get treated as a successful result. Confirmed zero outcome counts stay
zero; a cost-per-outcome result with zero outcomes is undefined. Secondary
rates are calculated from summed numerators and denominators.

For proposed tests, the plan includes `test_duration_days`,
`available_days_before_deadline`, and boolean `fits_deadline`. Where available,
duration uses stated test time, the longer of the qualifying-outcome and
secondary observation windows, and stated reporting delay. If a duration cannot
be established or approval is pending, the agent does not claim the test can
finish by the deadline.

## Input CSV and local media

The default scored input is `dataset/marketing_requests.csv`. The loader uses
Python's `csv.DictReader`, checks the required request fields, rejects missing
or duplicate `case_id` values, and validates budgets and numeric request
constraints. Requests are processed in their original CSV order.

The brief files are read from `dataset/campaign_briefs/`. The agent retrieves
campaign and peer records from the supplied SQLite databases, using delivery
IDs to associate performance records. Records not available by the request's
`as_of` cutoff are excluded from the relevant evidence.

Creative catalog entries provide ad copy, CTA, and media paths. Paths are
resolved under `dataset/media/`; paths that escape that directory are rejected,
and asset presence is recorded. The implementation does not visually inspect
images or video files. It uses structured video-segment metrics when supplied
and does not infer creative content from a filename or asset path.

## Technologies and dependencies

- Python 3.10 or later
- Python standard library only: `csv`, `json`, `sqlite3`, `argparse`,
  `pathlib`, `unittest`, and other built-in modules

There is no `requirements.txt`, package installation, or third-party runtime
dependency. A system Python installation is sufficient.

## Setup and run

Run commands from the repository root, the directory containing `dataset/`,
`code/`, and `problem_statement.md`. Confirm Python is available:

```powershell
python --version
```

No dependency installation is needed. Generate the scored output with:

```powershell
python code/main.py
```

This reads the default dataset directory and writes `output.csv` at the
repository root. It also writes `code/evaluation/usage_report.md` for a full
run; because the solution is deterministic and makes no model calls, the
reported model calls, tokens, and model cost are zero.

Optional path arguments are:

```powershell
python code/main.py --dataset-dir dataset --output output.csv
```

For a different request CSV, pass `--requests <path>`. When `--requests` is
provided, the usage report is not rewritten.

## Tests and evaluation

Run all unit tests from the repository root:

```powershell
python -m unittest discover -s code/tests -t code
```

Run the full evaluator against the generated root `output.csv`:

```powershell
python code/evaluation/main.py
```

The evaluator defaults to:

- requests: `dataset/marketing_requests.csv`
- output: `output.csv`
- report: `code/evaluation/evaluation.md`

On success it prints the pass/fail summary and exits with status zero. If any
check fails, it exits nonzero; inspect `code/evaluation/evaluation.md` for
per-case details. You can override the dataset, output, or report paths with
`--dataset-dir`, `--output`, and `--report`.

To evaluate the supplied worked sample plans instead:

```powershell
python code/evaluation/main.py --requests dataset/sample_marketing_requests.csv --output dataset/sample_output.csv --report code/evaluation/sample_evaluation.md
```

The evaluator checks:

- Exact output header, request coverage, duplicate or unexpected IDs, UTF-8,
  LF-only line endings, and compact single-line JSON arrays of objects.
- Decision-metric records against the retrieved delivery reports, including
  independently recomputed spend, outcome counts, primary metrics, secondary
  rates, status, and limit decisions.
- Pending/unavailable null values, nonnegative integer outcome counts,
  eligibility, request and placement caps, shared caps, indivisible blocks,
  budget reconciliation, and evidence references.
- Creative recommendation structure and citations, completed-comparison data,
  and proposed comparison arms, varied and held-fixed conditions, result-based
  decision rules, explicitly priced test budgets, and deadline fields.

## Output CSV schema and format

`output.csv` contains exactly these eight columns, in this order:

| Column | Contents |
| --- | --- |
| `case_id` | Scored request identifier. |
| `allocations_json` | Array of funded ad/scope allocations and USD amounts. |
| `unallocated_budget_usd` | Budget remaining after rollout allocations. |
| `decision_metrics_json` | Primary and secondary metrics, their evidence status, and the secondary-limit decision. |
| `creative_recommendations_json` | Supported creative changes or tests. |
| `comparisons_json` | Completed comparison findings or proposed test designs. |
| `evidence_refs_json` | Source IDs and the claims each source supports. |
| `rationale` | Brief explanation of the allocation and any unallocated budget. |

Each `_json` cell is compact, single-line JSON containing an array of objects;
empty arrays are written as `[]`, and unavailable values are JSON `null`.
Confirmed zero counts are numeric `0`. The CSV writer uses UTF-8, LF line
endings, compact JSON separators, and two decimal places for
`unallocated_budget_usd`. One row is written per scored request in source order.

## Reproducibility

The implementation has no third-party dependencies and makes no model calls.
Given the same input CSVs, briefs, databases, and media directory, the Python
calculation and output generation are deterministic.
