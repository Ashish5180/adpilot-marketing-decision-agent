"""End-to-end evaluator verification against all 37 worked samples, negative checks, and mocked repair loop."""

from __future__ import annotations

import asyncio
import csv
import json
from pathlib import Path
from typing import Any

from agents.decision_agent import (
    build_case_evidence,
    build_deterministic_baseline_plan,
    parse_plan_from_llm,
    serialize_case_dossier,
)
from agents.repair_agent import RepairAgent
from config import Settings
from evaluation.evaluator import evaluate_output_csv, evaluate_plan
from models.schemas import AllocationItem, CaseTrace, ComparisonItem, EvidenceRefItem, ModelCallUsage, ScopeRef
from tools.data_store import DataStore


def test_all_37_official_sample_outputs_pass_evaluator():
    """Zero false positives: every worked plan in dataset/sample_output.csv must pass our independent evaluator."""
    store = DataStore()
    verdicts, global_errors = evaluate_output_csv(
        store.dataset_dir / "sample_output.csv",
        "sample_marketing_requests.csv",
        store,
    )
    assert global_errors == []
    assert len(verdicts) == 37
    failed = [(v.case_id, v.errors) for v in verdicts if not v.passed]
    assert failed == [], f"Unexpected failures on worked sample outputs: {failed}"


def test_all_37_deterministic_baselines_match_samples_and_pass_evaluator():
    """Deterministic engines must exactly reproduce allocations, unallocated budget, and decision metrics on all 37 samples."""
    store = DataStore()
    samples = store.load_requests("sample_marketing_requests.csv")
    with (store.dataset_dir / "sample_output.csv").open(newline="", encoding="utf-8") as f:
        expected = {r["case_id"]: r for r in csv.DictReader(f)}

    for req in samples:
        bundle = build_case_evidence(store, req)
        plan = build_deterministic_baseline_plan(bundle)
        verdict = evaluate_plan(plan, req, store)
        # Deterministic baseline does not synthesize LLM-proposed follow-up tests,
        # so check evidence + decision dimensions unconditionally.
        assert verdict.evidence_ok and verdict.decision_ok, f"Baseline failed on {req.case_id}: {verdict.errors}"

        exp = expected[req.case_id]
        exp_allocs = sorted(
            (a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2))
            for a in json.loads(exp["allocations_json"])
        )
        got_allocs = sorted(
            (a.ad_variant_id, a.scope.scope_id, round(float(a.allocation_usd), 2)) for a in plan.allocations
        )
        assert got_allocs == exp_allocs, f"Allocation mismatch on {req.case_id}"
        assert abs(plan.unallocated_budget_usd - float(exp["unallocated_budget_usd"])) < 1e-6


def test_evaluator_catches_leakage_hallucinations_and_constraint_violations():
    store = DataStore()
    req = next(r for r in store.load_requests("sample_marketing_requests.csv") if r.case_id == "case_01")
    bundle = build_case_evidence(store, req)
    good = build_deterministic_baseline_plan(bundle)
    good.comparisons.append(
        ComparisonItem(
            status="proposed",
            comparison_id=None,
            arms=["current opening", "phone shot first"],
            varied=["opening scene"],
            held_fixed=["Seattle audience", "copy", "CTA", "offer", "placement"],
            decision_rule="Switch if CPO improves and 7-day uninstall rate stays <= 10%.",
        )
    )
    assert evaluate_plan(good, req, store).passed

    # 1. Hallucinated source_id
    bad_ref = good.model_copy(deep=True)
    bad_ref.evidence_refs.append(EvidenceRefItem(source_id="outcome-report_999999", detail="fabricated"))
    v1 = evaluate_plan(bad_ref, req, store)
    assert not v1.passed and not v1.evidence_ok

    # 2. Future data leakage (secondary-report_05 is reported 2026-06-08 > as_of 2026-06-05)
    bad_leak = good.model_copy(deep=True)
    bad_leak.evidence_refs.append(EvidenceRefItem(source_id="secondary-report_05", detail="leaked future report"))
    v2 = evaluate_plan(bad_leak, req, store)
    assert not v2.passed and any("Future data leakage" in e for e in v2.errors)

    # 3. Budget reconciliation mismatch
    bad_budget = good.model_copy(deep=True)
    bad_budget.unallocated_budget_usd += 10.0
    v3 = evaluate_plan(bad_budget, req, store)
    assert not v3.passed and not v3.decision_ok

    # 4. Funding an ad that fails the secondary limit (ad_13 in scope_110 has 12% > 10%)
    bad_sec = good.model_copy(deep=True)
    bad_sec.allocations = [AllocationItem(ad_variant_id="ad_13", scope=ScopeRef(scope_id="scope_110"), allocation_usd=50.0)]
    bad_sec.unallocated_budget_usd = 130.0
    v4 = evaluate_plan(bad_sec, req, store)
    assert not v4.passed and not v4.decision_ok


class _MockRepairProvider:
    """Fake async provider that returns the corrected plan when asked to repair."""

    def __init__(self, fixed_payload: dict[str, Any]) -> None:
        self.fixed_payload = fixed_payload
        self.calls = 0

    async def generate_json(self, **kwargs: Any) -> tuple[dict[str, Any], ModelCallUsage]:
        self.calls += 1
        return self.fixed_payload, ModelCallUsage(
            provider="mock", model="mock-1", stage=kwargs.get("stage", "repair"), input_tokens=100, output_tokens=50
        )


def test_bounded_repair_loop_fixes_invalid_draft():
    store = DataStore()
    req = next(r for r in store.load_requests("sample_marketing_requests.csv") if r.case_id == "case_01")
    bundle = build_case_evidence(store, req)
    good = build_deterministic_baseline_plan(bundle)
    good.comparisons.append(
        ComparisonItem(
            status="proposed",
            comparison_id=None,
            arms=["current opening", "phone shot first"],
            varied=["opening scene"],
            held_fixed=["Seattle audience", "copy", "CTA", "offer", "placement"],
            decision_rule="Switch if CPO improves and 7-day uninstall rate stays <= 10%.",
        )
    )
    broken = good.model_copy(deep=True)
    broken.unallocated_budget_usd = 999.0  # trigger budget mismatch

    trace = CaseTrace(case_id=req.case_id, campaign_id=req.campaign_id, as_of=req.as_of)
    dossier = serialize_case_dossier(bundle, {})
    mock_provider = _MockRepairProvider(good.model_dump())
    repair = RepairAgent(Settings(), store, mock_provider)  # type: ignore[arg-type]

    repaired, out_trace, verdict = asyncio.run(repair.validate_and_repair(broken, trace, bundle, dossier))
    assert verdict.passed
    assert out_trace.status == "repaired"
    assert out_trace.attempts == 2
    assert mock_provider.calls == 1
    assert repaired.unallocated_budget_usd == good.unallocated_budget_usd


def test_parse_plan_from_llm_resists_corrupted_operator_tokens():
    """Regression test for LLM token glitches when echoing decision_metrics (case_13/case_24)."""
    store = DataStore()
    req = next(r for r in store.load_requests("sample_marketing_requests.csv") if r.case_id == "case_13")
    bundle = build_case_evidence(store, req)
    corrupted = {
        "allocations": [],
        "unallocated_budget_usd": req.budget_usd,
        "decision_metrics": [
            {
                "ad_variant_id": bundle.decision_metrics[0].ad_variant_id,
                "scope": {"scope_id": bundle.decision_metrics[0].scope.scope_id},
                "primary": {"name": req.objective, "value": 9.0, "unit": "USD", "status": "confirmed"},
                "secondary": {
                    "name": req.secondary_metric,
                    "value": 5.0,
                    "unit": "percent",
                    "status": "confirmed",
                    "operator": "िन्<=",
                    "limit": req.secondary_limit_pct,
                    "meets_limit": True,
                },
            }
        ],
        "creative_recommendations": [],
        "comparisons": [],
        "evidence_refs": [{"source_id": req.case_id, "detail": "request"}],
        "rationale": "Hold spend pending settled results.",
    }
    plan = parse_plan_from_llm(req.case_id, corrupted, bundle)
    assert len(plan.decision_metrics) == len(bundle.decision_metrics)
    assert all(dm.secondary.operator == req.secondary_operator for dm in plan.decision_metrics)

