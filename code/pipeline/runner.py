"""Checkpointed, resumable, bounded-concurrency batch runner with per-case traces and exact CSV output."""

from __future__ import annotations

import asyncio
import csv
import json
from pathlib import Path
from typing import Any

from agents.decision_agent import DecisionAgent
from agents.repair_agent import RepairAgent
from config import Settings
from evaluation.evaluator import evaluate_output_csv, write_evaluation_report, write_usage_report
from models.providers import LLMProvider
from models.schemas import CampaignPlan, CaseTrace, MarketingRequest
from tools.data_store import DataStore

CSV_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def load_checkpoint(checkpoint_path: Path) -> dict[str, dict[str, Any]]:
    """Load already-completed case_id -> CSV row mappings from JSONL checkpoint."""
    completed: dict[str, dict[str, Any]] = {}
    if not checkpoint_path.exists():
        return completed
    with checkpoint_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                if "case_id" in rec and "csv_row" in rec:
                    completed[rec["case_id"]] = rec["csv_row"]
            except json.JSONDecodeError:
                continue
    return completed


def append_checkpoint(checkpoint_path: Path, case_id: str, csv_row: dict[str, Any]) -> None:
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint_path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"case_id": case_id, "csv_row": csv_row}, ensure_ascii=False) + "\n")


def write_output_csv(output_path: Path, requests: list[MarketingRequest], rows_by_id: dict[str, dict[str, Any]]) -> None:
    """Write UTF-8, LF-terminated output.csv preserving exact request order and header."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="\n") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for req in requests:
            row = rows_by_id.get(req.case_id)
            if row is not None:
                writer.writerow(row)


async def run_batch(
    *,
    settings: Settings,
    requests_filename: str,
    output_csv: Path,
    traces_dir: Path,
    checkpoint_path: Path,
    eval_md: Path | None = None,
    usage_md: Path | None = None,
    limit: int | None = None,
    case_ids: list[str] | None = None,
    resume: bool = True,
) -> dict[str, Any]:
    """Run the full hybrid AdPilot AI pipeline over a request CSV with checkpointing & independent evaluation."""
    if not settings.has_api_key():
        raise RuntimeError(
            f"Missing API key for provider '{settings.provider}'. "
            "Set GEMINI_API_KEY (or OPENAI_API_KEY with ADPILOT_PROVIDER=openai) in environment or code/.env."
        )

    store = DataStore(settings.dataset_dir)
    all_requests = store.load_requests(requests_filename)
    if case_ids:
        wanted = set(case_ids)
        requests = [r for r in all_requests if r.case_id in wanted]
    elif limit is not None:
        requests = all_requests[:limit]
    else:
        requests = all_requests

    traces_dir.mkdir(parents=True, exist_ok=True)
    completed = load_checkpoint(checkpoint_path) if resume else {}
    pending = [r for r in requests if r.case_id not in completed]

    provider = LLMProvider(settings)
    n_keys = len(provider.key_pool.slots)
    rpm_info = f"{settings.rpm_limit} RPM/key ({settings.rpm_limit * n_keys} RPM total)" if settings.rpm_limit > 0 else "unlimited RPM"
    print(
        f"[AdPilot] Starting {requests_filename}: {len(pending)} pending / {len(requests)} total | "
        f"provider={settings.provider} | keys={n_keys} | pacing={rpm_info} | concurrency={settings.concurrency} | "
        f"model={settings.decision_model}" + (f" (complex={settings.complex_model})" if settings.complex_model else ""),
        flush=True,
    )
    decision_agent = DecisionAgent(settings, store, provider)
    repair_agent = RepairAgent(settings, store, provider)
    sem = asyncio.Semaphore(max(1, settings.concurrency))
    lock = asyncio.Lock()

    failures: list[tuple[str, str]] = []
    done_count = len(requests) - len(pending)

    async def _process_one(req: MarketingRequest) -> None:
        nonlocal done_count
        async with sem:
            try:
                plan, trace, bundle, dossier = await decision_agent.solve(req)
                plan, trace, verdict = await repair_agent.validate_and_repair(plan, trace, bundle, dossier)
                csv_row = plan.to_csv_row()
                trace_path = traces_dir / f"{req.case_id}.json"
                trace_path.write_text(trace.model_dump_json(indent=2), encoding="utf-8")
                async with lock:
                    completed[req.case_id] = csv_row
                    append_checkpoint(checkpoint_path, req.case_id, csv_row)
                    done_count += 1
                    print(
                        f"[{done_count}/{len(requests)}] {req.case_id}: {verdict.status_label} "
                        f"(attempts={trace.attempts}, allocs={len(plan.allocations)}, unalloc=${plan.unallocated_budget_usd:g})",
                        flush=True,
                    )
            except Exception as exc:
                err_trace = CaseTrace(
                    case_id=req.case_id,
                    campaign_id=req.campaign_id,
                    as_of=req.as_of,
                    status="failed",
                    error=str(exc),
                )
                (traces_dir / f"{req.case_id}.json").write_text(err_trace.model_dump_json(indent=2), encoding="utf-8")
                async with lock:
                    failures.append((req.case_id, str(exc)))
                    done_count += 1
                    print(f"[{done_count}/{len(requests)}] {req.case_id}: ERROR {exc}", flush=True)

    try:
        await asyncio.gather(*(_process_one(r) for r in pending))
    finally:
        await provider.aclose()

    write_output_csv(output_csv, requests, completed)

    summary: dict[str, Any] = {
        "total": len(requests),
        "completed": sum(1 for r in requests if r.case_id in completed),
        "failed_calls": len(failures),
        "failures": failures,
        "key_pool_stats": provider.all_pool_stats(),
        "output_csv": str(output_csv),
    }

    if eval_md and usage_md and len(requests) == len(all_requests) and not failures:
        verdicts, global_errors = evaluate_output_csv(output_csv, requests_filename, store, traces_dir=traces_dir)
        write_evaluation_report(eval_md, verdicts, global_errors, dataset_label=requests_filename)
        write_usage_report(usage_md, traces_dir, num_requests=len(verdicts), dataset_label=requests_filename)
        summary["eval_passed"] = sum(1 for v in verdicts if v.passed)
        summary["eval_total"] = len(verdicts)
        summary["global_errors"] = global_errors

    return summary
