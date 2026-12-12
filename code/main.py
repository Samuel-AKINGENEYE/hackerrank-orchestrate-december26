"""Generate output.csv for every request in dataset/marketing_requests.csv.

Usage (from the repository root):
    python3 code/main.py                       # scored run -> ./output.csv
    python3 code/main.py --sample              # sample run -> code/evaluation/sample_output_generated.csv
    python3 code/main.py --requests F --output O --traces T

The agent is deterministic: it makes no model or network calls, so the same
inputs always give byte-identical output.
"""

import argparse
import csv
import json
import sys
import time
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CODE_DIR.parent
sys.path.insert(0, str(CODE_DIR))

from agent.evidence import EvidenceStore  # noqa: E402
from agent.planner import Planner  # noqa: E402

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd",
          "decision_metrics_json", "creative_recommendations_json",
          "comparisons_json", "evidence_refs_json", "rationale"]


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def read_requests(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def run(requests_path, output_path, traces_path, dataset_dir=None):
    started = time.time()
    store = EvidenceStore(dataset_dir)
    planner = Planner(store)
    requests = read_requests(requests_path)
    rows, traces = [], []
    for request in requests:
        row, trace = planner.plan(request)
        rows.append(row)
        traces.append(trace)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(HEADER)
        for row in rows:
            writer.writerow([
                row["case_id"],
                compact(row["allocations_json"]),
                row["unallocated_budget_usd"],
                compact(row["decision_metrics_json"]),
                compact(row["creative_recommendations_json"]),
                compact(row["comparisons_json"]),
                compact(row["evidence_refs_json"]),
                row["rationale"],
            ])
    if traces_path:
        traces_path.parent.mkdir(parents=True, exist_ok=True)
        with open(traces_path, "w", encoding="utf-8", newline="\n") as handle:
            for trace in traces:
                handle.write(compact(trace) + "\n")
    elapsed = time.time() - started
    return {"requests": len(requests), "seconds": round(elapsed, 2),
            "output": str(output_path), "traces": str(traces_path) if traces_path else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sample", action="store_true",
                        help="run the 37 sample requests instead of the scored file")
    parser.add_argument("--requests")
    parser.add_argument("--output")
    parser.add_argument("--traces")
    parser.add_argument("--dataset")
    args = parser.parse_args(argv)
    dataset = Path(args.dataset) if args.dataset else REPO_ROOT / "dataset"
    if args.sample:
        requests = Path(args.requests or dataset / "sample_marketing_requests.csv")
        output = Path(args.output or CODE_DIR / "evaluation" / "sample_output_generated.csv")
        traces = Path(args.traces or CODE_DIR / "traces" / "sample_agent_traces.jsonl")
    else:
        requests = Path(args.requests or dataset / "marketing_requests.csv")
        output = Path(args.output or REPO_ROOT / "output.csv")
        traces = Path(args.traces or CODE_DIR / "traces" / "agent_traces.jsonl")
    summary = run(requests, output, traces, dataset)
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
