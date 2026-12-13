"""Constrained budget allocation optimizer enforcing eligibility, caps, secondary limits, and objectives."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from engines.metric_engine import (
    DeliveryMetrics,
    is_indivisible_limit_reason,
    parse_contribution_from_limit_reason,
    parse_worst_case_audit,
)
from models.schemas import AllocationItem, DecisionMetricItem, MarketingRequest, ScopeRef


@dataclass
class CandidateOption:
    ad_id: str
    scope_id: str
    decision_metric: DecisionMetricItem
    efficiency_score: float  # higher is better
    ad_cap_usd: float | None
    scope_cap_usd: float
    remaining_capacity: int | None
    indivisible: bool
    indivisible_price_usd: float | None
    projected_outcomes: int | None
    projected_net_value: float | None
    active_limit_id: str | None = None
    active_limit_reason: str | None = None
    ineligible_reason: str | None = None


@dataclass
class OptimizationResult:
    allocations: list[AllocationItem]
    unallocated_budget_usd: float
    mode: str  # "standard" or "indivisible_single_block"
    qualifying_candidates: list[CandidateOption] = field(default_factory=list)
    rejected_candidates: list[CandidateOption] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def parse_shared_caps(question: str, as_of: str) -> list[tuple[set[str], float]]:
    """Extract active cross-ad shared spend caps from request text, respecting as_of."""
    m_ads = re.search(r"shared\s+(?:cap|ceiling)\s+covers\s+([^\.]+)", question, re.I)
    if not m_ads:
        return []
    ad_set = set(re.findall(r"\bad_\d+\b", m_ads.group(1)))
    if not ad_set:
        return []
    dated_caps: list[tuple[str, float]] = []
    for m in re.finditer(
        r"shared\s+(?:cap|ceiling)[^$.]*?(\d{4}-\d{2}-\d{2})[^$.]*?\$(\d+(?:\.\d+)?)",
        question,
        re.I,
    ):
        eff_date, amount = m.group(1), float(m.group(2))
        if eff_date <= as_of:
            dated_caps.append((eff_date, amount))
    if not dated_caps:
        # Fallback if undated shared cap
        m_plain = re.search(r"shared\s+(?:cap|ceiling)[^$.]*?\$(\d+(?:\.\d+)?)", question, re.I)
        if m_plain:
            return [(ad_set, float(m_plain.group(1)))]
        return []
    dated_caps.sort(key=lambda x: x[0])
    return [(ad_set, dated_caps[-1][1])]


def is_indivisible_request(req: MarketingRequest, active_limits: dict[tuple[str, str], dict[str, Any]]) -> bool:
    q = req.question.lower()
    if any(
        phrase in q
        for phrase in (
            "full-budget alternatives",
            "no partial blocks",
            "no partial placement",
            "book at most one complete block",
            "use at most one and leave the budget unallocated",
            "indivisible booking",
        )
    ):
        return True
    if active_limits and all(is_indivisible_limit_reason(l.get("reason", "")) for l in active_limits.values()):
        return True
    return False


def optimize_budget(
    req: MarketingRequest,
    scopes: list[dict[str, Any]],
    decision_metrics: list[DecisionMetricItem],
    deliveries_by_pair: dict[tuple[str, str], list[DeliveryMetrics]],
    active_limits: dict[tuple[str, str], dict[str, Any]],
    question_per_ad_values: dict[str, float] | None = None,
) -> OptimizationResult:
    """Compute exact, constraint-respecting optimal budget allocation."""
    scope_map = {s["scope_id"]: s for s in scopes}
    indivisible_mode = is_indivisible_request(req, active_limits)
    worst_case_audit = parse_worst_case_audit(req.question, req.secondary_limit_pct, req.secondary_operator)

    qualifying: list[CandidateOption] = []
    rejected: list[CandidateOption] = []
    notes: list[str] = []

    if req.budget_usd <= 0:
        return OptimizationResult(
            allocations=[],
            unallocated_budget_usd=0.0,
            mode="zero_budget",
            notes=["Request budget is $0; no rollout allocation made."],
        )

    for dm in decision_metrics:
        sid = dm.scope.scope_id
        aid = dm.ad_variant_id
        sc = scope_map.get(sid)
        if not sc or sc.get("eligible") != 1:
            rejected.append(
                CandidateOption(
                    ad_id=aid,
                    scope_id=sid,
                    decision_metric=dm,
                    efficiency_score=float("-inf"),
                    ad_cap_usd=0.0,
                    scope_cap_usd=0.0,
                    remaining_capacity=0,
                    indivisible=False,
                    indivisible_price_usd=None,
                    projected_outcomes=None,
                    projected_net_value=None,
                    ineligible_reason="Scope is ineligible.",
                )
            )
            continue

        scope_cap = float(sc["max_spend_usd"]) if sc.get("max_spend_usd") is not None else req.budget_usd
        lim = active_limits.get((sid, aid))
        ad_cap: float | None = None
        rem_cap: int | None = None
        lim_id: str | None = None
        lim_reason: str | None = None
        is_indiv_lim = False

        if lim is not None:
            lim_id = lim["limit_id"]
            lim_reason = lim["reason"]
            if lim.get("max_spend_usd") is not None:
                ad_cap = float(lim["max_spend_usd"])
            rem_cap = lim.get("remaining_capacity")
            if rem_cap == 0:
                ad_cap = 0.0
            is_indiv_lim = is_indivisible_limit_reason(lim_reason or "")

        # Check hard eligibility / cap / maturity / secondary limit
        reason: str | None = None
        if scope_cap <= 0:
            reason = f"Scope {sid} has zero spend cap."
        elif ad_cap is not None and ad_cap <= 0:
            reason = f"Active ad limit {lim_id} sets cap to $0 ({lim_reason})."
        elif dm.primary.status != "confirmed" or dm.primary.value is None:
            reason = f"Primary metric is {dm.primary.status} (not confirmed at cutoff)."
        elif dm.secondary.status != "confirmed" or dm.secondary.meets_limit is not True:
            if (
                worst_case_audit is not None
                and worst_case_audit["worst_case_meets_limit"] is True
                and dm.secondary.status == "pending"
            ):
                notes.append(
                    f"Pending secondary on ({aid}, {sid}) cleared by explicit worst-case bound "
                    f"({worst_case_audit['worst_case_rate_pct']}% {req.secondary_operator} {req.secondary_limit_pct}%)."
                )
            else:
                reason = f"Secondary metric {dm.secondary.name} is {dm.secondary.status} (meets_limit={dm.secondary.meets_limit})."

        # Compute projections and efficiency score
        spend = dm.spend_usd or 0.0
        outcomes = dm.qualifying_outcomes or 0
        indiv_price = ad_cap if (indivisible_mode and is_indiv_lim and ad_cap is not None) else (
            min(req.budget_usd, scope_cap, ad_cap) if (indivisible_mode and ad_cap is not None) else None
        )
        proj_out: int | None = None
        proj_nv: float | None = None

        unit_val = req.outcome_value_usd
        if unit_val is None and question_per_ad_values and aid in question_per_ad_values:
            unit_val = question_per_ad_values[aid]
        if unit_val is None and lim_reason:
            unit_val = parse_contribution_from_limit_reason(lim_reason)

        if indivisible_mode and indiv_price is not None and reason is None:
            if indiv_price > req.budget_usd + 1e-9:
                reason = f"Indivisible block price ${indiv_price:.2f} exceeds budget ${req.budget_usd:.2f}."
            elif indiv_price > scope_cap + 1e-9:
                reason = f"Indivisible block price ${indiv_price:.2f} exceeds scope cap ${scope_cap:.2f}."
            elif spend > 0:
                proj_out = math.floor(indiv_price * outcomes / spend)
                if req.objective == "net_value":
                    if unit_val is None:
                        reason = "Missing signed per-unit contribution value for net_value projection."
                    else:
                        proj_nv = round(proj_out * (unit_val - req.incentive_cost_usd) - indiv_price, 2)
                        if proj_nv <= 0:
                            reason = f"Projected net value (${proj_nv:.2f}) is not positive."
                elif req.objective == "max_confirmed_outcomes" and proj_out <= 0:
                    reason = "Projected qualifying outcomes is 0."

        eff = float("-inf")
        if reason is None:
            if req.objective == "cost_per_outcome":
                if outcomes <= 0 or float(dm.primary.value) <= 0:  # type: ignore[arg-type]
                    reason = "Zero qualifying outcomes."
                else:
                    # Higher outcomes per dollar == lower cost per outcome
                    eff = outcomes / spend if spend > 0 else 1.0 / float(dm.primary.value)  # type: ignore[arg-type]
            elif req.objective == "net_value":
                if indivisible_mode and proj_nv is not None:
                    eff = proj_nv
                else:
                    nv = float(dm.primary.value)  # type: ignore[arg-type]
                    if nv <= 0:
                        reason = f"Historical net value (${nv:.2f}) is not positive."
                    else:
                        eff = nv / spend if spend > 0 else nv
            elif req.objective == "max_confirmed_outcomes":
                if indivisible_mode and proj_out is not None:
                    eff = float(proj_out)
                else:
                    if outcomes <= 0:
                        reason = "Zero qualifying outcomes."
                    else:
                        eff = outcomes / spend if spend > 0 else float(outcomes)

        cand = CandidateOption(
            ad_id=aid,
            scope_id=sid,
            decision_metric=dm,
            efficiency_score=eff,
            ad_cap_usd=ad_cap,
            scope_cap_usd=scope_cap,
            remaining_capacity=rem_cap,
            indivisible=indivisible_mode and is_indiv_lim,
            indivisible_price_usd=indiv_price,
            projected_outcomes=proj_out,
            projected_net_value=proj_nv,
            active_limit_id=lim_id,
            active_limit_reason=lim_reason,
            ineligible_reason=reason,
        )
        if reason is None:
            qualifying.append(cand)
        else:
            rejected.append(cand)

    # Deterministic tie-breaking: highest efficiency, then highest total primary (or lowest CPO), then ad_id, scope_id
    def _sort_key(c: CandidateOption) -> tuple[float, float, str, str]:
        sec_tie = (
            -(c.indivisible_price_usd or 0.0)
            if indivisible_mode
            else float(c.decision_metric.qualifying_outcomes or 0)
        )
        return (-round(c.efficiency_score, 8), -sec_tie, c.scope_id, c.ad_id)

    qualifying.sort(key=_sort_key)

    allocations: list[AllocationItem] = []
    if indivisible_mode:
        if qualifying:
            best = qualifying[0]
            price = best.indivisible_price_usd if best.indivisible_price_usd is not None else min(req.budget_usd, best.scope_cap_usd)
            price = round(price, 2)
            allocations.append(
                AllocationItem(
                    ad_variant_id=best.ad_id,
                    scope=ScopeRef(scope_id=best.scope_id),
                    allocation_usd=_clean_num(price),
                )
            )
            notes.append(
                f"Indivisible full-block mode: selected {best.ad_id} in {best.scope_id} at ${_clean_num(price)} "
                f"(proj_outcomes={best.projected_outcomes}, proj_net_value={best.projected_net_value})."
            )
        else:
            notes.append("Indivisible full-block mode: no eligible positive-value block available; leaving budget unallocated.")
        unalloc = round(req.budget_usd - sum(a.allocation_usd for a in allocations), 2)
        return OptimizationResult(
            allocations=allocations,
            unallocated_budget_usd=_clean_num(unalloc),
            mode="indivisible_single_block",
            qualifying_candidates=qualifying,
            rejected_candidates=rejected,
            notes=notes,
        )

    # Standard divisible greedy allocation respecting budget, per-scope cap, per-ad cap, and shared caps
    remaining_budget = round(req.budget_usd, 2)
    remaining_scope_cap: dict[str, float] = {
        s["scope_id"]: round(float(s["max_spend_usd"]) if s.get("max_spend_usd") is not None else req.budget_usd, 2)
        for s in scopes
        if s.get("eligible") == 1
    }
    shared_caps = parse_shared_caps(req.question, req.as_of)
    remaining_shared: list[list[Any]] = [[ad_set, round(cap_usd, 2)] for ad_set, cap_usd in shared_caps]
    for ad_set, cap_usd in shared_caps:
        notes.append(f"Active shared cap of ${_clean_num(cap_usd)} across {sorted(ad_set)} at {req.as_of}.")

    for cand in qualifying:
        if remaining_budget <= 1e-9:
            break
        s_rem = remaining_scope_cap.get(cand.scope_id, 0.0)
        if s_rem <= 1e-9:
            continue
        cap = min(remaining_budget, s_rem)
        if cand.ad_cap_usd is not None:
            cap = min(cap, cand.ad_cap_usd)
        for ad_set, sh_rem in remaining_shared:
            if cand.ad_id in ad_set:
                cap = min(cap, sh_rem)
        cap = round(cap, 2)
        if cap <= 1e-9:
            continue
        allocations.append(
            AllocationItem(
                ad_variant_id=cand.ad_id,
                scope=ScopeRef(scope_id=cand.scope_id),
                allocation_usd=_clean_num(cap),
            )
        )
        remaining_budget = round(remaining_budget - cap, 2)
        remaining_scope_cap[cand.scope_id] = round(s_rem - cap, 2)
        for pair in remaining_shared:
            if cand.ad_id in pair[0]:
                pair[1] = round(pair[1] - cap, 2)

    unalloc = round(req.budget_usd - sum(a.allocation_usd for a in allocations), 2)
    return OptimizationResult(
        allocations=allocations,
        unallocated_budget_usd=_clean_num(unalloc),
        mode="standard",
        qualifying_candidates=qualifying,
        rejected_candidates=rejected,
        notes=notes,
    )


def _clean_num(val: float) -> float:
    r = round(val, 2)
    return float(int(r)) if r == int(r) else r
