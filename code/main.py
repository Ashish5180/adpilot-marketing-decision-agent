"""AdPilot AI CLI entry point (reproduces output.csv, traces, evaluation.md, and usage_report.md)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from config import CACHE_DIR, EVAL_DIR, REPO_ROOT, TRACES_DIR, Settings  # noqa: E402
from pipeline.runner import run_batch  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AdPilot AI marketing budget decision agent.")
    parser.add_argument(
        "--dataset",
        choices=("scored", "sample"),
        default="scored",
        help="Run on the 500 scored requests (default) or 37 sample requests.",
    )
    parser.add_argument("--output", type=Path, default=None, help="Output CSV path (default: output.csv at repo root for scored).")
    parser.add_argument("--limit", type=int, default=None, help="Optional max number of requests to process.")
    parser.add_argument("--cases", nargs="*", default=None, help="Optional specific case_ids to run.")
    parser.add_argument("--no-resume", action="store_true", help="Ignore existing JSONL checkpoint and rerun from scratch.")
    parser.add_argument("--concurrency", type=int, default=None, help="Override async concurrency.")
    parser.add_argument("--rpm", type=int, default=None, help="Override requests-per-minute pacing limit (0 = unlimited).")
    args = parser.parse_args()

    settings = Settings()
    overrides = {}
    if args.concurrency is not None:
        overrides["concurrency"] = args.concurrency
    if args.rpm is not None:
        overrides["rpm_limit"] = args.rpm
    if overrides:
        settings = Settings(**{**settings.__dict__, **overrides})

    if args.dataset == "sample":
        req_file = "sample_marketing_requests.csv"
        out_csv = args.output or (CODE_DIR / "sample_predictions.csv")
        traces_dir = TRACES_DIR / "sample"
        ckpt = CACHE_DIR / "checkpoint_sample.jsonl"
        eval_md = EVAL_DIR / "sample_evaluation.md"
        usage_md = EVAL_DIR / "sample_usage_report.md"
    else:
        req_file = "marketing_requests.csv"
        out_csv = args.output or (REPO_ROOT / "output.csv")
        traces_dir = TRACES_DIR
        ckpt = CACHE_DIR / "checkpoint_scored.jsonl"
        eval_md = EVAL_DIR / "evaluation.md"
        usage_md = EVAL_DIR / "usage_report.md"

    summary = asyncio.run(
        run_batch(
            settings=settings,
            requests_filename=req_file,
            output_csv=out_csv,
            traces_dir=traces_dir,
            checkpoint_path=ckpt,
            eval_md=eval_md,
            usage_md=usage_md,
            limit=args.limit,
            case_ids=args.cases,
            resume=not args.no_resume,
        )
    )
    print(json.dumps(summary, indent=2))
    return 0 if summary["failed_calls"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
