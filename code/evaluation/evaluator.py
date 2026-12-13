"""Independent deterministic evaluator auditing Evidence, Reasoning, and Decision dimensions."""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from config import MODEL_PRICING_USD_PER_1M, estimate_cost_usd
from engines.metric_engine import (
    aggregate_group_metrics,
    build_delivery_metrics,
    parse_per_ad_contribution_from_text,
    parse_worst_case_audit,
)
from engines.optimization_engine import parse_shared_caps
from engines.temporal_engine import (
    filter_by_cutoff,
    filter_deliveries_by_cutoff,
    resolve_ad_limits,
)
from models.schemas import (
    AllocationItem,
    CampaignPlan,
    CaseTrace,
    ComparisonItem,
    CreativeRecommendationItem,
    DecisionMetricItem,
    EvidenceRefItem,
    MarketingRequest,
)
from tools.data_store import DataStore


_PROPOSED_TEST_ASK_RE = re.compile(
    r"\b(propose (?:a|an|one) |recommend (?:a|an) (?:comparison|test|text-only a/b|follow-up)|"
    r"a/b design|follow-up (?:a/b )?test|draft a controlled test|how would you test|"
    r"specify (?:the comparison|a follow-up)|sketch the two-arm|suggest a controlled next test)\b",
    re.I,
)
_TEST_PRICING_ASK_RE = re.compile(
    r"\b(per arm|each arm|test inventory|feasible slot|one-time fee|costs \$\d)\b",
    re.I,
)
_DEST_CTA_RE = re.compile(r"destination requires ([A-Za-z0-9 '&-]+?)(?:\.|$)", re.I)


@dataclass
class EvaluationVerdict:
    case_id: str
    passed: bool
    evidence_ok: bool
    reasoning_ok: bool
    decision_ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks_summary: dict[str, Any] = field(default_factory=dict)

    @property
    def status_label(self) -> str:
        if not self.passed:
            return "FAIL"
        return "PASS_WITH_WARNINGS" if self.warnings else "PASS"


def evaluate_plan(
    plan: CampaignPlan,
    req: MarketingRequest,
    store: DataStore,
    trace: CaseTrace | None = None,
) -> EvaluationVerdict:
    """Independently verify a CampaignPlan directly against the read-only SQLite databases."""
    ev_errors: list[str] = []
    rs_errors: list[str] = []
    dc_errors: list[str] = []
    warnings: list[str] = []

    # ---- Independent DB retrieval at req.as_of ----
    scopes = store.get_case_scopes(req.case_id)
    scope_map = {s["scope_id"]: s for s in scopes}
    scope_ids = list(scope_map.keys())
    scope_elig = {s["scope_id"]: (s["eligible"] == 1) for s in scopes}

    dels = filter_deliveries_by_cutoff(store.get_deliveries_for_scopes(scope_ids), req.as_of)
    del_ids = [d["delivery_id"] for d in dels]
    outs = store.get_outcome_reports(del_ids)
    secs = store.get_secondary_reports(del_ids)
    lims = store.get_ad_limits(scope_ids)
    active_lims, _ = resolve_ad_limits(lims, req.as_of)
    q_vals = parse_per_ad_contribution_from_text(req.question)
    valid_sources = store.get_all_valid_source_ids_for_case(req)

    # Identify future source IDs (published strictly after as_of) to detect leakage explicitly
    future_sources: set[str] = set()
    for r in outs:
        if r["reported_on"] > req.as_of:
            future_sources.add(r["report_id"])
    for r in secs:
        if r["reported_on"] > req.as_of:
            future_sources.add(r["report_id"])
    for r in lims:
        if r["reported_on"] > req.as_of:
            future_sources.add(r["limit_id"])
    ab_all = store.get_ab_tests_for_deliveries(del_ids)
    visible_ab_ids = {r["comparison_id"] for r in filter_by_cutoff(ab_all, req.as_of, "reported_on")}
    for r in ab_all:
        if r["reported_on"] > req.as_of:
            future_sources.add(r["comparison_id"])

    # ---- 1. EVIDENCE CHECKS ----
    if not plan.evidence_refs:
        ev_errors.append("evidence_refs_json is empty.")
    for ref in plan.evidence_refs:
        sid = ref.source_id.strip()
        if sid in future_sources:
            ev_errors.append(f"Future data leakage: cited {sid} published after as_of={req.as_of}.")
        elif sid not in valid_sources:
            ev_errors.append(f"Invalid or out-of-scope source_id cited: '{sid}'.")

    for cr in plan.creative_recommendations:
        if cr.source_id:
            if cr.source_id in future_sources:
                ev_errors.append(f"Future data leakage in creative_recommendations source_id '{cr.source_id}'.")
            elif cr.source_id not in valid_sources:
                ev_errors.append(f"Invalid creative_recommendations source_id '{cr.source_id}'.")

    # ---- Reconstruct ground-truth eligible metrics independently ----
    outs_by_del: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for o in outs:
        outs_by_del[o["delivery_id"]].append(o)
    secs_by_del: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in secs:
        secs_by_del[s["delivery_id"]].append(s)

    elig_by_pair: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for d in dels:
        sid, aid = d["scope_id"], d["ad_id"]
        if scope_elig.get(sid, False):
            dm = build_delivery_metrics(
                req, d, True, outs_by_del[d["delivery_id"]], secs_by_del[d["delivery_id"]], active_lims.get((sid, aid)), q_vals
            )
            elig_by_pair[(aid, sid)].append(dm)

    expected_dms = {
        (aid, sid): aggregate_group_metrics(req, items, aid, sid, q_vals)
        for (aid, sid), items in elig_by_pair.items()
    }

    # ---- 2. REASONING CHECKS ----
    if not plan.decision_metrics and expected_dms:
        rs_errors.append("decision_metrics_json is empty despite eligible deliveries.")

    reported_dm_map: dict[tuple[str, str], DecisionMetricItem] = {}
    for dm in plan.decision_metrics:
        key = (dm.ad_variant_id, dm.scope.scope_id)
        reported_dm_map[key] = dm
        if dm.scope.scope_id not in scope_map:
            rs_errors.append(f"decision_metrics references unknown scope_id '{dm.scope.scope_id}'.")
            continue
        exp = expected_dms.get(key)
        if exp is None:
            if not scope_elig.get(dm.scope.scope_id, False):
                warnings.append(f"decision_metrics includes ineligible scope {dm.scope.scope_id}.")
            continue
        # Allow projected primary metric when request uses indivisible projection
        if dm.primary.status != "projected":
            if dm.primary.status != exp.primary.status:
                rs_errors.append(
                    f"Primary status mismatch for ({key[0]}, {key[1]}): got '{dm.primary.status}', expected '{exp.primary.status}'."
                )
            elif exp.primary.value is not None and dm.primary.value is not None:
                if abs(float(dm.primary.value) - float(exp.primary.value)) > 0.05:
                    rs_errors.append(
                        f"Primary value mismatch for ({key[0]}, {key[1]}): got {dm.primary.value}, expected {exp.primary.value}."
                    )
        if dm.secondary.status != exp.secondary.status:
            rs_errors.append(
                f"Secondary status mismatch for ({key[0]}, {key[1]}): got '{dm.secondary.status}', expected '{exp.secondary.status}'."
            )
        if dm.secondary.meets_limit != exp.secondary.meets_limit:
            rs_errors.append(
                f"Secondary meets_limit mismatch for ({key[0]}, {key[1]}): got {dm.secondary.meets_limit}, expected {exp.secondary.meets_limit}."
            )
        if exp.secondary.value is not None and dm.secondary.value is not None:
            if abs(float(dm.secondary.value) - float(exp.secondary.value)) > 0.05:
                rs_errors.append(
                    f"Secondary value mismatch for ({key[0]}, {key[1]}): got {dm.secondary.value}, expected {exp.secondary.value}."
                )

    # Check A/B comparisons structure & validity
    analyzed_ids_seen: set[str] = set()
    for cmp in plan.comparisons:
        if len(cmp.arms) < 2:
            rs_errors.append(f"Comparison {cmp.comparison_id or 'proposed'} must list at least 2 arms.")
        if not cmp.varied:
            rs_errors.append(f"Comparison {cmp.comparison_id or 'proposed'} has empty 'varied' list.")
        if not cmp.held_fixed:
            rs_errors.append(f"Comparison {cmp.comparison_id or 'proposed'} has empty 'held_fixed' list.")

        if cmp.status == "analyzed":
            if not cmp.comparison_id:
                rs_errors.append("Analyzed comparison missing comparison_id.")
            elif cmp.comparison_id in future_sources:
                ev_errors.append(f"Future data leakage: analyzed comparison {cmp.comparison_id} reported after {req.as_of}.")
            elif cmp.comparison_id not in valid_sources:
                ev_errors.append(f"Invalid comparison_id '{cmp.comparison_id}' not found in case records.")
            else:
                analyzed_ids_seen.add(cmp.comparison_id)
            if not (cmp.finding and cmp.finding.strip()):
                rs_errors.append(f"Analyzed comparison {cmp.comparison_id} missing 'finding'.")
        elif cmp.status == "proposed":
            if cmp.comparison_id is not None:
                rs_errors.append("Proposed comparison must have comparison_id=null.")
            if not (cmp.decision_rule and cmp.decision_rule.strip()):
                rs_errors.append("Proposed comparison missing 'decision_rule'.")
            if cmp.estimated_cost_usd is not None and cmp.available_for_test_usd is not None:
                if abs(cmp.available_for_test_usd - plan.unallocated_budget_usd) > 0.02:
                    rs_errors.append(
                        f"Proposed test available_for_test_usd ({cmp.available_for_test_usd}) != unallocated_budget_usd ({plan.unallocated_budget_usd})."
                    )
                if cmp.fits_budget is not None:
                    expected_fits = cmp.available_for_test_usd + 1e-6 >= cmp.estimated_cost_usd
                    if cmp.fits_budget != expected_fits:
                        rs_errors.append(
                            f"Proposed test fits_budget={cmp.fits_budget} contradicts available={cmp.available_for_test_usd} vs cost={cmp.estimated_cost_usd}."
                        )

    if visible_ab_ids and not (visible_ab_ids & analyzed_ids_seen):
        warnings.append(f"Visible completed A/B test(s) {sorted(visible_ab_ids)} not included in comparisons_json.")

    proposed_cmps = [c for c in plan.comparisons if c.status == "proposed"]
    if _PROPOSED_TEST_ASK_RE.search(req.question) and not proposed_cmps:
        rs_errors.append("Request explicitly asks to propose/design a follow-up test, but comparisons_json has no status='proposed' entry.")

    combined_lim_text = " ".join(str(l.get("reason", "")) for l in active_lims.values())
    if _TEST_PRICING_ASK_RE.search(req.question + " " + combined_lim_text):
        if not proposed_cmps:
            rs_errors.append("Request/active limits give test pricing or inventory slots, but no status='proposed' comparison was provided.")
        elif all(c.estimated_cost_usd is None for c in proposed_cmps):
            rs_errors.append("Test pricing/inventory was provided, so the proposed comparison must include estimated_cost_usd, available_for_test_usd, and fits_budget.")

    ads_by_id = {a["ad_id"]: a for a in store.get_campaign_ads(req.campaign_id)}

    # ---- 3. DECISION CHECKS ----
    total_alloc = 0.0
    spend_by_scope: dict[str, float] = defaultdict(float)
    spend_by_ad: dict[str, float] = defaultdict(float)
    seen_alloc_pairs: set[tuple[str, str]] = set()

    for a in plan.allocations:
        if a.allocation_usd <= 0:
            dc_errors.append(f"Non-positive allocation ${a.allocation_usd} for ({a.ad_variant_id}, {a.scope.scope_id}).")
            continue
        pair = (a.ad_variant_id, a.scope.scope_id)
        if pair in seen_alloc_pairs:
            dc_errors.append(f"Duplicate allocation entry for ({a.ad_variant_id}, {a.scope.scope_id}).")
        seen_alloc_pairs.add(pair)

        sc = scope_map.get(a.scope.scope_id)
        if sc is None:
            dc_errors.append(f"Allocated unknown scope_id '{a.scope.scope_id}'.")
            continue
        if sc["eligible"] != 1:
            dc_errors.append(f"Allocated to INELIGIBLE scope '{a.scope.scope_id}'.")

        total_alloc += a.allocation_usd
        spend_by_scope[a.scope.scope_id] += a.allocation_usd
        spend_by_ad[a.ad_variant_id] += a.allocation_usd

        # Active ad-level cap check
        lim = active_lims.get((a.scope.scope_id, a.ad_variant_id))
        if lim is not None:
            if lim.get("remaining_capacity") == 0:
                dc_errors.append(f"Allocated to 0-capacity ad ({a.ad_variant_id}, {a.scope.scope_id}) per {lim['limit_id']}.")
            if lim.get("max_spend_usd") is not None and a.allocation_usd > float(lim["max_spend_usd"]) + 0.01:
                dc_errors.append(
                    f"Allocation ${a.allocation_usd} for ({a.ad_variant_id}, {a.scope.scope_id}) exceeds active ad cap ${lim['max_spend_usd']} ({lim['limit_id']})."
                )
            m_cta = _DEST_CTA_RE.search(str(lim.get("reason", "")))
            if m_cta:
                req_cta = m_cta.group(1).strip().lower()
                actual_cta = (ads_by_id.get(a.ad_variant_id, {}).get("cta") or "").strip().lower()
                if actual_cta != req_cta:
                    dc_errors.append(
                        f"Allocated ({a.ad_variant_id}, {a.scope.scope_id}) violates active CTA requirement in {lim['limit_id']}: "
                        f"ad CTA is '{actual_cta or '(none)'}', required '{req_cta}'."
                    )

        # Secondary limit & maturity check on funded pair
        exp = expected_dms.get(pair)
        if exp is None:
            dc_errors.append(f"Funded ({a.ad_variant_id}, {a.scope.scope_id}) has no historical delivery evidence in eligible scope.")
        else:
            if exp.primary.status != "confirmed":
                dc_errors.append(f"Funded ({a.ad_variant_id}, {a.scope.scope_id}) with non-confirmed primary status '{exp.primary.status}'.")
            if exp.secondary.status != "confirmed" or exp.secondary.meets_limit is not True:
                wc = parse_worst_case_audit(req.question, req.secondary_limit_pct, req.secondary_operator)
                if wc is not None and wc["worst_case_meets_limit"] is True and exp.secondary.status == "pending":
                    pass  # Explicitly authorized by worst-case bound <= limit
                else:
                    extra = (
                        f" (worst-case rate {wc['worst_case_rate_pct']}% fails {req.secondary_operator} {req.secondary_limit_pct}%)"
                        if wc is not None and not wc["worst_case_meets_limit"]
                        else ""
                    )
                    dc_errors.append(
                        f"Funded ({a.ad_variant_id}, {a.scope.scope_id}) violates or has unsettled secondary limit "
                        f"({exp.secondary.name}: status={exp.secondary.status}, meets_limit={exp.secondary.meets_limit}){extra}."
                    )

    # Scope spend caps
    for sid, amt in spend_by_scope.items():
        sc = scope_map.get(sid)
        if sc and sc.get("max_spend_usd") is not None and amt > float(sc["max_spend_usd"]) + 0.01:
            dc_errors.append(f"Total spend ${amt:.2f} in scope {sid} exceeds scope max_spend_usd ${sc['max_spend_usd']}.")

    # Shared caps from request text
    for ad_set, cap_usd in parse_shared_caps(req.question, req.as_of):
        sh_total = sum(spend_by_ad[a] for a in ad_set)
        if sh_total > cap_usd + 0.01:
            dc_errors.append(f"Combined spend ${sh_total:.2f} across {sorted(ad_set)} exceeds active shared cap ${cap_usd:.2f}.")

    # Budget reconciliation
    if plan.unallocated_budget_usd < -0.01:
        dc_errors.append(f"Negative unallocated_budget_usd: {plan.unallocated_budget_usd}.")
    reconciled = round(total_alloc + plan.unallocated_budget_usd, 2)
    if abs(reconciled - round(req.budget_usd, 2)) > 0.01:
        dc_errors.append(
            f"Budget reconciliation mismatch: allocations (${total_alloc:.2f}) + unallocated (${plan.unallocated_budget_usd:.2f}) = ${reconciled:.2f} != budget (${req.budget_usd:.2f})."
        )

    if not plan.rationale.strip():
        dc_errors.append("Rationale is empty.")

    all_errors = ev_errors + rs_errors + dc_errors
    return EvaluationVerdict(
        case_id=req.case_id,
        passed=len(all_errors) == 0,
        evidence_ok=len(ev_errors) == 0,
        reasoning_ok=len(rs_errors) == 0,
        decision_ok=len(dc_errors) == 0,
        errors=all_errors,
        warnings=warnings,
        checks_summary={
            "num_allocations": len(plan.allocations),
            "allocated_usd": round(total_alloc, 2),
            "unallocated_usd": round(plan.unallocated_budget_usd, 2),
            "num_decision_metrics": len(plan.decision_metrics),
            "num_comparisons": len(plan.comparisons),
            "num_creative_recs": len(plan.creative_recommendations),
            "num_evidence_refs": len(plan.evidence_refs),
            "media_inspected": len(trace.media_inspected) if trace else 0,
        },
    )


def parse_plan_from_csv_row(row: dict[str, str]) -> CampaignPlan:
    return CampaignPlan(
        case_id=row["case_id"],
        allocations=[AllocationItem.model_validate(x) for x in json.loads(row["allocations_json"])],
        unallocated_budget_usd=float(row["unallocated_budget_usd"]),
        decision_metrics=[DecisionMetricItem.model_validate(x) for x in json.loads(row["decision_metrics_json"])],
        creative_recommendations=[
            CreativeRecommendationItem.model_validate(x) for x in json.loads(row["creative_recommendations_json"])
        ],
        comparisons=[ComparisonItem.model_validate(x) for x in json.loads(row["comparisons_json"])],
        evidence_refs=[EvidenceRefItem.model_validate(x) for x in json.loads(row["evidence_refs_json"])],
        rationale=row["rationale"],
    )


def evaluate_output_csv(
    csv_path: Path,
    requests_filename: str,
    store: DataStore,
    traces_dir: Path | None = None,
) -> tuple[list[EvaluationVerdict], list[str]]:
    """Validate an output CSV end-to-end against every request in requests_filename."""
    expected_header = [
        "case_id",
        "allocations_json",
        "unallocated_budget_usd",
        "decision_metrics_json",
        "creative_recommendations_json",
        "comparisons_json",
        "evidence_refs_json",
        "rationale",
    ]
    global_errors: list[str] = []
    reqs = store.load_requests(requests_filename)
    req_map = {r.case_id: r for r in reqs}

    with csv_path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != expected_header:
            global_errors.append(f"CSV header mismatch: got {reader.fieldnames}, expected {expected_header}.")
        rows = list(reader)

    row_map: dict[str, dict[str, str]] = {}
    for row in rows:
        cid = row.get("case_id", "")
        if cid in row_map:
            global_errors.append(f"Duplicate case_id in output CSV: {cid}.")
        row_map[cid] = row

    missing_ids = [r.case_id for r in reqs if r.case_id not in row_map]
    extra_ids = [cid for cid in row_map if cid not in req_map]
    if missing_ids:
        global_errors.append(f"Missing {len(missing_ids)} case_id(s): {missing_ids[:10]}")
    if extra_ids:
        global_errors.append(f"Unexpected {len(extra_ids)} case_id(s): {extra_ids[:10]}")

    verdicts: list[EvaluationVerdict] = []
    for req in reqs:
        row = row_map.get(req.case_id)
        if row is None:
            verdicts.append(
                EvaluationVerdict(
                    case_id=req.case_id,
                    passed=False,
                    evidence_ok=False,
                    reasoning_ok=False,
                    decision_ok=False,
                    errors=["Missing row in output CSV."],
                )
            )
            continue
        try:
            plan = parse_plan_from_csv_row(row)
        except Exception as exc:
            verdicts.append(
                EvaluationVerdict(
                    case_id=req.case_id,
                    passed=False,
                    evidence_ok=False,
                    reasoning_ok=False,
                    decision_ok=False,
                    errors=[f"Schema/JSON parse failure: {exc}"],
                )
            )
            continue

        trace: CaseTrace | None = None
        if traces_dir:
            tp = traces_dir / f"{req.case_id}.json"
            if tp.exists():
                try:
                    trace = CaseTrace.model_validate_json(tp.read_text(encoding="utf-8"))
                except Exception:
                    trace = None
        verdicts.append(evaluate_plan(plan, req, store, trace=trace))

    return verdicts, global_errors


def write_evaluation_report(
    out_path: Path,
    verdicts: list[EvaluationVerdict],
    global_errors: list[str],
    dataset_label: str,
) -> None:
    """Write official evaluation/evaluation.md with aggregate metrics and one verdict per case_id."""
    total = len(verdicts)
    passed = sum(1 for v in verdicts if v.passed)
    pass_clean = sum(1 for v in verdicts if v.status_label == "PASS")
    pass_warn = sum(1 for v in verdicts if v.status_label == "PASS_WITH_WARNINGS")
    failed = total - passed
    ev_pass = sum(1 for v in verdicts if v.evidence_ok)
    rs_pass = sum(1 for v in verdicts if v.reasoning_ok)
    dc_pass = sum(1 for v in verdicts if v.decision_ok)

    lines = [
        "# AdPilot AI — Independent Evaluation Report",
        "",
        "> **Note:** These are internal independent evaluator verdicts verifying evidence retrieval, temporal cutoffs, metric reconstruction, comparison structure, schema compliance, and hard constraints. They are distinct from official HackerRank leaderboard scores.",
        "",
        "## Summary",
        f"- **Dataset evaluated:** `{dataset_label}`",
        f"- **Total requests evaluated:** {total}",
        f"- **Passed (no hard errors):** {passed} / {total} ({(100.0 * passed / total if total else 0.0):.2f}%)",
        f"  - Clean PASS: {pass_clean}",
        f"  - PASS_WITH_WARNINGS: {pass_warn}",
        f"- **Failed:** {failed}",
        f"- **Evidence dimension pass rate:** {ev_pass} / {total}",
        f"- **Reasoning dimension pass rate:** {rs_pass} / {total}",
        f"- **Decision dimension pass rate:** {dc_pass} / {total}",
        "",
    ]

    if global_errors:
        lines.append("## Global Output Contract Errors")
        for err in global_errors:
            lines.append(f"- {err}")
        lines.append("")

    if failed > 0:
        lines.append("## Failed Cases Summary")
        for v in verdicts:
            if not v.passed:
                lines.append(f"- **{v.case_id}**: {'; '.join(v.errors)}")
        lines.append("")

    lines.extend(
        [
            "## Per-Case Verdicts",
            "",
            "| case_id | Verdict | Evidence | Reasoning | Decision | Details |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for v in verdicts:
        notes = []
        if v.errors:
            notes.append("ERRORS: " + "; ".join(v.errors))
        if v.warnings:
            notes.append("WARN: " + "; ".join(v.warnings))
        if not notes:
            cs = v.checks_summary
            notes.append(
                f"alloc=${cs.get('allocated_usd', 0):g}, unalloc=${cs.get('unallocated_usd', 0):g}, "
                f"metrics={cs.get('num_decision_metrics', 0)}, refs={cs.get('num_evidence_refs', 0)}"
            )
        detail_str = " | ".join(notes).replace("|", "/").replace("\n", " ")
        lines.append(
            f"| {v.case_id} | {v.status_label} | {'PASS' if v.evidence_ok else 'FAIL'} | "
            f"{'PASS' if v.reasoning_ok else 'FAIL'} | {'PASS' if v.decision_ok else 'FAIL'} | {detail_str} |"
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_usage_report(out_path: Path, traces_dir: Path, num_requests: int, dataset_label: str) -> None:
    """Aggregate actual recorded LLM calls, tokens, and estimated costs from scored trace files."""
    by_model: dict[tuple[str, str], dict[str, Any]] = {}
    cached_media_hits = 0
    trace_count = 0

    if traces_dir.exists():
        for tp in sorted(traces_dir.glob("*.json")):
            trace = CaseTrace.model_validate_json(tp.read_text(encoding="utf-8"))
            trace_count += 1
            for call in trace.llm_calls:
                if call.cached:
                    cached_media_hits += 1
                    continue
                key = (call.provider, call.model)
                agg = by_model.setdefault(
                    key,
                    {"provider": call.provider, "model": call.model, "calls": 0, "in_tok": 0, "out_tok": 0, "cost": 0.0, "unknown_cost": False},
                )
                agg["calls"] += 1
                agg["in_tok"] += call.input_tokens
                agg["out_tok"] += call.output_tokens
                c = call.estimated_cost_usd
                if c is None:
                    c = estimate_cost_usd(call.model, call.input_tokens, call.output_tokens)
                if c is None:
                    agg["unknown_cost"] = True
                else:
                    agg["cost"] += c

    total_calls = sum(a["calls"] for a in by_model.values())
    total_in = sum(a["in_tok"] for a in by_model.values())
    total_out = sum(a["out_tok"] for a in by_model.values())
    total_tok = total_in + total_out
    total_cost = sum(a["cost"] for a in by_model.values())
    any_unknown = any(a["unknown_cost"] for a in by_model.values())
    denom = max(1, num_requests)

    lines = [
        "# AdPilot AI — Token Usage and Cost Analysis",
        "",
        f"- **Dataset run:** `{dataset_label}`",
        f"- **Requests in run:** {num_requests} (traces recorded: {trace_count})",
        f"- **Total live model calls:** {total_calls}",
        f"- **Content-addressed media cache hits (0 tokens):** {cached_media_hits}",
        f"- **Total input tokens:** {total_in:,}",
        f"- **Total output tokens:** {total_out:,}",
        f"- **Total tokens:** {total_tok:,}",
        f"- **Average tokens per request:** {total_tok / denom:,.1f}",
        f"- **Estimated total cost (USD):** {'$' + f'{total_cost:.4f}' if not any_unknown else f'${total_cost:.4f} (partial — some model pricing unknown)'}",
        f"- **Estimated cost per request (USD):** ${total_cost / denom:.6f}",
        "",
        "## Per-Model Breakdown",
        "",
        "| Provider | Model | Calls | Input Tokens | Output Tokens | Total Tokens | Estimated Cost (USD) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    if by_model:
        for (_, _), a in sorted(by_model.items()):
            tot = a["in_tok"] + a["out_tok"]
            cost_s = f"${a['cost']:.4f}" if not a["unknown_cost"] else "N/A"
            lines.append(
                f"| {a['provider']} | `{a['model']}` | {a['calls']} | {a['in_tok']:,} | {a['out_tok']:,} | {tot:,} | {cost_s} |"
            )
    else:
        lines.append("| (none) | (no live LLM calls recorded) | 0 | 0 | 0 | 0 | $0.0000 |")

    lines.extend(
        [
            "",
            "## Pricing Assumptions",
            "Per-1M-token USD estimates used when provider responses do not return billed cost directly:",
        ]
    )
    for m, (in_r, out_r) in sorted(MODEL_PRICING_USD_PER_1M.items()):
        lines.append(f"- `{m}`: ${in_r:.2f} / 1M input tokens, ${out_r:.2f} / 1M output tokens")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
