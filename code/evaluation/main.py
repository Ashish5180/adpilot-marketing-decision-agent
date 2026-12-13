"""CLI entry point to run independent evaluation and generate evaluation.md and usage_report.md."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow running directly via `python3 code/evaluation/main.py`
CODE_DIR = Path(__file__).resolve().parent.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from config import EVAL_DIR, REPO_ROOT, TRACES_DIR  # noqa: E402
from evaluation.evaluator import evaluate_output_csv, write_evaluation_report, write_usage_report  # noqa: E402
from tools.data_store import DataStore  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AdPilot AI independent evaluator.")
    parser.add_argument("--output-csv", type=Path, default=REPO_ROOT / "output.csv")
    parser.add_argument("--requests-csv", type=str, default="marketing_requests.csv")
    parser.add_argument("--traces-dir", type=Path, default=TRACES_DIR)
    parser.add_argument("--eval-md", type=Path, default=EVAL_DIR / "evaluation.md")
    parser.add_argument("--usage-md", type=Path, default=EVAL_DIR / "usage_report.md")
    args = parser.parse_args()

    store = DataStore()
    verdicts, global_errors = evaluate_output_csv(args.output_csv, args.requests_csv, store, traces_dir=args.traces_dir)
    write_evaluation_report(args.eval_md, verdicts, global_errors, dataset_label=args.requests_csv)
    write_usage_report(args.usage_md, args.traces_dir, num_requests=len(verdicts), dataset_label=args.requests_csv)

    passed = sum(1 for v in verdicts if v.passed)
    print(f"Evaluated {len(verdicts)} cases ({args.requests_csv}): {passed}/{len(verdicts)} passed, {len(global_errors)} global errors.")
    print(f"Wrote {args.eval_md} and {args.usage_md}")
    return 0 if (passed == len(verdicts) and not global_errors) else 1


if __name__ == "__main__":
    raise SystemExit(main())
