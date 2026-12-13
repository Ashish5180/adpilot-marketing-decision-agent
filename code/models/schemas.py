"""Pydantic v2 models matching the official HackerRank Orchestrate output contract and internal evidence."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MetricStatus = Literal["confirmed", "pending", "unavailable", "partial_window", "projected"]
SecondaryOperator = Literal["<=", ">="]
ObjectiveType = Literal["cost_per_outcome", "net_value", "max_confirmed_outcomes"]


# ---- Input Request Model ----


class MarketingRequest(BaseModel):
    case_id: str
    campaign_id: str
    question: str
    as_of: str  # YYYY-MM-DD
    decision_deadline: str  # YYYY-MM-DD
    budget_usd: float
    objective: ObjectiveType
    success_event: str
    outcome_value_usd: float | None = None
    incentive_cost_usd: float = 0.0
    secondary_metric: str
    secondary_operator: SecondaryOperator
    secondary_limit_pct: float


# ---- Official Output Contract Models (dataset/output_json.md) ----


class ScopeRef(BaseModel):
    scope_id: str


class AllocationItem(BaseModel):
    ad_variant_id: str
    scope: ScopeRef
    allocation_usd: float


class PrimaryMetricOut(BaseModel):
    name: str
    value: float | int | None
    unit: str
    status: MetricStatus


class SecondaryMetricOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    value: float | None
    unit: str = "percent"
    status: MetricStatus
    operator: SecondaryOperator
    limit: float
    meets_limit: bool | None
    numerator: int | None = None
    denominator: int | None = None


class DecisionMetricItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    ad_variant_id: str
    scope: ScopeRef
    spend_usd: float | None = None
    qualifying_outcomes: int | None = None
    primary: PrimaryMetricOut
    secondary: SecondaryMetricOut


class CreativeRecommendationItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    ad_variant_id: str | None = None
    element: str
    proposed_change: str
    reference: str | None = None
    reason: str | None = None
    source_id: str | None = None


class ComparisonItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: Literal["analyzed", "proposed"]
    comparison_id: str | None = None
    arms: list[str]
    varied: list[str]
    held_fixed: list[str]
    finding: str | None = None
    decision_rule: str | None = None
    estimated_cost_usd: float | None = None
    available_for_test_usd: float | None = None
    fits_budget: bool | None = None
    fits_deadline: bool | None = None


class EvidenceRefItem(BaseModel):
    source_id: str
    detail: str


class CampaignPlan(BaseModel):
    """Complete structured output corresponding to one row of output.csv."""

    case_id: str
    allocations: list[AllocationItem] = Field(default_factory=list)
    unallocated_budget_usd: float
    decision_metrics: list[DecisionMetricItem] = Field(default_factory=list)
    creative_recommendations: list[CreativeRecommendationItem] = Field(default_factory=list)
    comparisons: list[ComparisonItem] = Field(default_factory=list)
    evidence_refs: list[EvidenceRefItem] = Field(default_factory=list)
    rationale: str

    def to_csv_row(self) -> dict[str, Any]:
        import json

        def _dump_list(items: list[BaseModel]) -> str:
            payload = [i.model_dump(exclude_none=False) for i in items]
            # Strip purely optional None keys on CreativeRecommendation / Comparison / Secondary
            cleaned = []
            for d in payload:
                cleaned.append(_prune_optional_nones(d))
            return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))

        unalloc = round(self.unallocated_budget_usd, 2)
        unalloc_str = str(int(unalloc)) if unalloc == int(unalloc) else f"{unalloc:.2f}"
        return {
            "case_id": self.case_id,
            "allocations_json": json.dumps(
                [a.model_dump() for a in self.allocations], ensure_ascii=False, separators=(",", ":")
            ),
            "unallocated_budget_usd": unalloc_str,
            "decision_metrics_json": _dump_list(self.decision_metrics),
            "creative_recommendations_json": _dump_list(self.creative_recommendations),
            "comparisons_json": _dump_list(self.comparisons),
            "evidence_refs_json": json.dumps(
                [e.model_dump() for e in self.evidence_refs], ensure_ascii=False, separators=(",", ":")
            ),
            "rationale": " ".join(self.rationale.split()),
        }


def _prune_optional_nones(obj: dict[str, Any]) -> dict[str, Any]:
    """Keep required nullable keys (`value`, `meets_limit`, `comparison_id`, `ad_variant_id`), drop unset optional fields."""
    always_keep = {"value", "meets_limit", "comparison_id", "ad_variant_id", "qualifying_outcomes"}
    out: dict[str, Any] = {}
    for k, v in obj.items():
        if isinstance(v, dict):
            out[k] = _prune_optional_nones(v)
        elif v is None and k not in always_keep:
            continue
        else:
            out[k] = v
    return out


# ---- Usage & Trace Models ----


class ModelCallUsage(BaseModel):
    provider: str
    model: str
    stage: str  # "creative", "decision", "repair", "eval"
    case_id: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float | None = None
    latency_ms: int = 0
    cached: bool = False


class CaseTrace(BaseModel):
    case_id: str
    campaign_id: str
    as_of: str
    status: Literal["ok", "repaired", "failed"] = "ok"
    attempts: int = 1
    retrieved_sources: list[str] = Field(default_factory=list)
    media_inspected: list[str] = Field(default_factory=list)
    deterministic_summary: dict[str, Any] = Field(default_factory=dict)
    llm_calls: list[ModelCallUsage] = Field(default_factory=list)
    eval_issues: list[str] = Field(default_factory=list)
    repair_actions: list[str] = Field(default_factory=list)
    error: str | None = None
