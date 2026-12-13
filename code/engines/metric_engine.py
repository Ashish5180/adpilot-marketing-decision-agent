"""Deterministic metric reconstruction engine for primary, secondary, and funnel metrics."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from engines.temporal_engine import (
    is_incompatible_measurement_def,
    is_partial_window_def,
    resolve_latest_outcome_snapshot,
    resolve_latest_secondary_snapshot,
)
from models.schemas import (
    DecisionMetricItem,
    MarketingRequest,
    MetricStatus,
    PrimaryMetricOut,
    ScopeRef,
    SecondaryMetricOut,
)


_WORD_NUMS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}


def _to_int(tok: str) -> int | None:
    t = tok.strip().lower()
    if t.isdigit():
        return int(t)
    return _WORD_NUMS.get(t)


def parse_worst_case_audit(question: str, limit_pct: float, operator: str) -> dict[str, Any] | None:
    """Parse explicit fixed-denominator unresolved-cohort worst-case audit bounds from request text."""
    if "worst-case" not in question.lower() or "unresolved" not in question.lower():
        return None
    m_den = re.search(r"denominator\s+stays\s+(\d+)|fixed\s+(\d+)-", question, re.I)
    m_unres = re.search(r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:are\s+)?unresolved\b", question, re.I)
    m_adj = re.search(r"records?\s+(\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten)\s+[a-z_-]+\s+among", question, re.I)
    if not (m_den and m_unres and m_adj):
        return None
    denom = int(m_den.group(1) or m_den.group(2))
    unres = _to_int(m_unres.group(1))
    adj = _to_int(m_adj.group(1))
    if denom <= 0 or unres is None or adj is None:
        return None
    best_pct = round(100.0 * adj / denom, 2)
    worst_num = adj + unres
    worst_pct = round(100.0 * worst_num / denom, 2)
    max_total_allowed = math.floor(limit_pct * denom / 100.0 + 1e-9)
    max_additional_tolerated = max(0, max_total_allowed - adj)
    worst_passes = (worst_num * 1_000_000 <= round(limit_pct * 10_000) * denom) if operator == "<=" else (
        worst_num * 1_000_000 >= round(limit_pct * 10_000) * denom
    )
    return {
        "fixed_denominator": denom,
        "adjudicated_failures": adj,
        "unresolved_count": unres,
        "best_case_rate_pct": best_pct,
        "worst_case_rate_pct": worst_pct,
        "limit_pct": limit_pct,
        "max_additional_failures_tolerated": max_additional_tolerated,
        "worst_case_meets_limit": worst_passes,
    }


def parse_per_ad_contribution_from_text(text: str) -> dict[str, float]:
    """Extract signed per-ad contribution amounts from question text (e.g., '$22 per qualifying unit for ad_09 and $25 for ad_11')."""
    found: dict[str, float] = {}
    # Pattern: $22 (optional words up to 6) for ad_09
    for m in re.finditer(r"\$(\d+(?:\.\d+)?)\s+(?:[a-zA-Z0-9_-]+\s+){0,5}for\s+(ad_\d+)\b", text, re.I):
        found[m.group(2)] = float(m.group(1))
    # Pattern: ad_09 ... $22
    for m in re.finditer(r"\b(ad_\d+)\b[^$.\n]{0,40}\$(\d+(?:\.\d+)?)", text, re.I):
        if m.group(1) not in found:
            found[m.group(1)] = float(m.group(2))
    return found


def parse_contribution_from_limit_reason(reason: str) -> float | None:
    """Extract per-order contribution from signed finance terms in ad_limits.reason."""
    m = re.search(r"contribution\s+(?:is\s+)?\$(\d+(?:\.\d+)?)", reason, re.I)
    return float(m.group(1)) if m else None


def is_indivisible_limit_reason(reason: str) -> bool:
    low = reason.lower()
    return (
        "indivisible booking" in low
        or "no partial placement" in low
        or "for this full $" in low
        or "full-budget" in low
    )


def evaluate_secondary_limit(
    numerator: int | None,
    denominator: int | None,
    operator: str,
    limit_pct: float,
    status: MetricStatus,
) -> tuple[float | None, bool | None]:
    """Compute secondary rate percentage and exact limit compliance without float boundary errors."""
    if status != "confirmed" or numerator is None or denominator is None or denominator <= 0:
        return None, None
    value = round(100.0 * numerator / denominator, 2)
    # Exact check: 100 * numerator <= limit_pct * denominator (avoid rounding 93.999 vs 94)
    # Multiply by 10000 to preserve up to 2 decimal places in limit_pct exactly.
    lhs = numerator * 1_000_000
    rhs = round(limit_pct * 10_000) * denominator
    if operator == "<=":
        meets = lhs <= rhs
    elif operator == ">=":
        meets = lhs >= rhs
    else:
        meets = None
    return value, meets


@dataclass
class DeliveryMetrics:
    delivery_id: str
    ad_id: str
    scope_id: str
    delivery_date: str
    eligible_scope: bool
    impressions: int
    clicks: int
    interactions: int | None
    video_starts: int | None
    spend_usd: float
    qualifying_outcomes: int | None
    outcome_status: MetricStatus
    outcome_report_id: str | None = None
    outcome_settles_on: str | None = None
    outcome_measurement_def: str | None = None
    excluded_outcome_reports: list[dict[str, Any]] = field(default_factory=list)
    funnel_events: dict[str, dict[str, Any]] = field(default_factory=dict)
    secondary_numerator: int | None = None
    secondary_denominator: int | None = None
    secondary_value: float | None = None
    secondary_status: MetricStatus = "unavailable"
    secondary_meets_limit: bool | None = None
    secondary_report_id: str | None = None
    secondary_settles_on: str | None = None
    secondary_window_days: int | None = None
    primary_value: float | int | None = None
    primary_unit: str = "USD"
    primary_status: MetricStatus = "unavailable"
    # Optional projection fields for indivisible full-budget reservations
    projected_outcomes: int | None = None
    projected_net_value: float | None = None
    signed_contribution_usd: float | None = None
    reservation_price_usd: float | None = None


def compute_primary_metric(
    objective: str,
    spend_usd: float,
    qualifying_outcomes: int | None,
    outcome_status: MetricStatus,
    outcome_value_usd: float | None,
    incentive_cost_usd: float = 0.0,
) -> tuple[float | int | None, str, MetricStatus]:
    """Compute primary metric (value, unit, status) from exact underlying counts and spend."""
    if objective == "cost_per_outcome":
        if outcome_status != "confirmed":
            return None, "USD", outcome_status
        if qualifying_outcomes is None or qualifying_outcomes <= 0:
            return None, "USD", "unavailable"
        return round(spend_usd / qualifying_outcomes, 2), "USD", "confirmed"

    if objective == "max_confirmed_outcomes":
        if outcome_status != "confirmed":
            return None, "count", outcome_status
        return qualifying_outcomes, "count", "confirmed"

    if objective == "net_value":
        if outcome_status != "confirmed":
            return None, "USD", outcome_status
        if qualifying_outcomes is None or outcome_value_usd is None:
            return None, "USD", "unavailable"
        unit_net = outcome_value_usd - incentive_cost_usd
        val = round(qualifying_outcomes * unit_net - spend_usd, 2)
        return val, "USD", "confirmed"

    return None, "USD", "unavailable"


def build_delivery_metrics(
    req: MarketingRequest,
    delivery: dict[str, Any],
    eligible_scope: bool,
    outcome_rows: list[dict[str, Any]],
    secondary_rows: list[dict[str, Any]],
    active_limit: dict[str, Any] | None = None,
    question_per_ad_values: dict[str, float] | None = None,
) -> DeliveryMetrics:
    """Reconstruct exact metrics for a single delivery at req.as_of."""
    did = delivery["delivery_id"]
    ad_id = delivery["ad_id"]
    scope_id = delivery["scope_id"]
    spend_usd = float(delivery["spend_usd"])

    # Partition outcome rows by event
    by_event: dict[str, list[dict[str, Any]]] = {}
    for r in outcome_rows:
        by_event.setdefault(r["event"], []).append(r)

    # Funnel events (visible at cutoff)
    funnel_events: dict[str, dict[str, Any]] = {}
    for ev, ev_rows in by_event.items():
        if ev == req.success_event:
            continue
        snap, _ = resolve_latest_outcome_snapshot(ev_rows, req.as_of)
        if snap is not None:
            funnel_events[ev] = {
                "report_id": snap["report_id"],
                "stage": snap["stage"],
                "count": snap["count"],
                "reported_on": snap["reported_on"],
                "settles_on": snap["settles_on"],
                "measurement_definition": snap["measurement_definition"],
            }

    # Qualifying outcome for req.success_event
    q_rows = by_event.get(req.success_event, [])
    selected_out, visible_outs = resolve_latest_outcome_snapshot(q_rows, req.as_of)
    excluded_outs = [
        r
        for r in visible_outs
        if is_incompatible_measurement_def(r.get("measurement_definition"))
        and (selected_out is None or r["report_id"] != selected_out["report_id"])
    ]

    qualifying_outcomes: int | None = None
    outcome_status: MetricStatus = "unavailable"
    outcome_report_id: str | None = None
    outcome_settles_on: str | None = None
    outcome_defn: str | None = None

    if selected_out is not None:
        outcome_report_id = selected_out["report_id"]
        outcome_settles_on = selected_out["settles_on"]
        outcome_defn = selected_out["measurement_definition"]
        if selected_out["count"] is not None:
            if is_incompatible_measurement_def(outcome_defn):
                outcome_status = "unavailable"
            elif is_partial_window_def(outcome_defn):
                qualifying_outcomes = int(selected_out["count"])
                outcome_status = "partial_window"
            else:
                qualifying_outcomes = int(selected_out["count"])
                outcome_status = "confirmed"
        elif selected_out["settles_on"] is not None:
            outcome_status = "pending"
        else:
            outcome_status = "unavailable"

    # Secondary metric for req.secondary_metric
    sec_matching = [r for r in secondary_rows if r["metric"] == req.secondary_metric]
    selected_sec, _ = resolve_latest_secondary_snapshot(sec_matching, req.as_of)

    sec_num: int | None = None
    sec_den: int | None = None
    sec_status: MetricStatus = "unavailable"
    sec_report_id: str | None = None
    sec_settles_on: str | None = None
    sec_window_days: int | None = None

    if selected_sec is not None:
        sec_report_id = selected_sec["report_id"]
        sec_settles_on = selected_sec["settles_on"]
        sec_window_days = selected_sec["window_days"]
        sec_den = selected_sec["denominator"]
        if selected_sec["numerator"] is not None and sec_den is not None and sec_den > 0:
            sec_num = int(selected_sec["numerator"])
            sec_status = "confirmed"
        elif selected_sec["settles_on"] is not None:
            sec_status = "pending"
        else:
            sec_status = "unavailable"

    sec_val, sec_meets = evaluate_secondary_limit(
        sec_num, sec_den, req.secondary_operator, req.secondary_limit_pct, sec_status
    )

    # Determine per-unit value for net_value objective
    unit_val = req.outcome_value_usd
    if unit_val is None and question_per_ad_values and ad_id in question_per_ad_values:
        unit_val = question_per_ad_values[ad_id]
    signed_contrib = None
    if active_limit and active_limit.get("reason"):
        signed_contrib = parse_contribution_from_limit_reason(active_limit["reason"])
        if unit_val is None and signed_contrib is not None:
            unit_val = signed_contrib

    prim_val, prim_unit, prim_status = compute_primary_metric(
        req.objective,
        spend_usd,
        qualifying_outcomes,
        outcome_status,
        unit_val,
        req.incentive_cost_usd,
    )

    dm = DeliveryMetrics(
        delivery_id=did,
        ad_id=ad_id,
        scope_id=scope_id,
        delivery_date=delivery["delivery_date"],
        eligible_scope=eligible_scope,
        impressions=int(delivery["impressions"]),
        clicks=int(delivery["clicks"]),
        interactions=int(delivery["interactions"]) if delivery["interactions"] is not None else None,
        video_starts=int(delivery["video_starts"]) if delivery["video_starts"] is not None else None,
        spend_usd=spend_usd,
        qualifying_outcomes=qualifying_outcomes,
        outcome_status=outcome_status,
        outcome_report_id=outcome_report_id,
        outcome_settles_on=outcome_settles_on,
        outcome_measurement_def=outcome_defn,
        excluded_outcome_reports=excluded_outs,
        funnel_events=funnel_events,
        secondary_numerator=sec_num,
        secondary_denominator=sec_den,
        secondary_value=sec_val,
        secondary_status=sec_status,
        secondary_meets_limit=sec_meets,
        secondary_report_id=sec_report_id,
        secondary_settles_on=sec_settles_on,
        secondary_window_days=sec_window_days,
        primary_value=prim_val,
        primary_unit=prim_unit,
        primary_status=prim_status,
        signed_contribution_usd=signed_contrib,
    )

    # Check indivisible / full-budget reservation projection
    if active_limit and is_indivisible_limit_reason(active_limit.get("reason", "")) and active_limit.get("max_spend_usd"):
        res_price = float(active_limit["max_spend_usd"])
        dm.reservation_price_usd = res_price
        if outcome_status == "confirmed" and qualifying_outcomes is not None and spend_usd > 0:
            proj_out = math.floor(res_price * qualifying_outcomes / spend_usd)
            dm.projected_outcomes = proj_out
            if req.objective == "net_value" and unit_val is not None:
                dm.projected_net_value = round(proj_out * (unit_val - req.incentive_cost_usd) - res_price, 2)

    return dm


def aggregate_group_metrics(
    req: MarketingRequest,
    items: list[DeliveryMetrics],
    ad_id: str,
    scope_id: str,
    question_per_ad_values: dict[str, float] | None = None,
) -> DecisionMetricItem:
    """Aggregate one or more deliveries for the same (ad_id, scope_id) using exact numerators/denominators."""
    if len(items) == 1:
        it = items[0]
        return DecisionMetricItem(
            ad_variant_id=ad_id,
            scope=ScopeRef(scope_id=scope_id),
            spend_usd=round(it.spend_usd, 2),
            qualifying_outcomes=it.qualifying_outcomes,
            primary=PrimaryMetricOut(
                name=req.objective,
                value=it.primary_value,
                unit=it.primary_unit,
                status=it.primary_status,
            ),
            secondary=SecondaryMetricOut(
                name=req.secondary_metric,
                value=it.secondary_value,
                unit="percent",
                status=it.secondary_status,
                operator=req.secondary_operator,
                limit=req.secondary_limit_pct,
                meets_limit=it.secondary_meets_limit,
                numerator=it.secondary_numerator,
                denominator=it.secondary_denominator,
            ),
        )

    total_spend = round(sum(it.spend_usd for it in items), 2)
    out_statuses = {it.outcome_status for it in items}
    if all(it.outcome_status == "confirmed" and it.qualifying_outcomes is not None for it in items):
        total_out: int | None = sum(it.qualifying_outcomes or 0 for it in items)
        out_status: MetricStatus = "confirmed"
    elif "pending" in out_statuses:
        total_out = None
        out_status = "pending"
    elif "partial_window" in out_statuses:
        total_out = None
        out_status = "partial_window"
    else:
        total_out = None
        out_status = "unavailable"

    sec_statuses = {it.secondary_status for it in items}
    if all(
        it.secondary_status == "confirmed" and it.secondary_numerator is not None and it.secondary_denominator is not None
        for it in items
    ):
        total_num: int | None = sum(it.secondary_numerator or 0 for it in items)
        total_den: int | None = sum(it.secondary_denominator or 0 for it in items)
        sec_status: MetricStatus = "confirmed"
    elif "pending" in sec_statuses:
        total_num = None
        total_den = sum(it.secondary_denominator or 0 for it in items) or None
        sec_status = "pending"
    else:
        total_num = None
        total_den = None
        sec_status = "unavailable"

    sec_val, sec_meets = evaluate_secondary_limit(
        total_num, total_den, req.secondary_operator, req.secondary_limit_pct, sec_status
    )

    unit_val = req.outcome_value_usd
    if unit_val is None and question_per_ad_values and ad_id in question_per_ad_values:
        unit_val = question_per_ad_values[ad_id]
    if unit_val is None:
        contribs = [it.signed_contribution_usd for it in items if it.signed_contribution_usd is not None]
        if contribs:
            unit_val = contribs[-1]

    prim_val, prim_unit, prim_status = compute_primary_metric(
        req.objective, total_spend, total_out, out_status, unit_val, req.incentive_cost_usd
    )

    return DecisionMetricItem(
        ad_variant_id=ad_id,
        scope=ScopeRef(scope_id=scope_id),
        spend_usd=total_spend,
        qualifying_outcomes=total_out,
        primary=PrimaryMetricOut(name=req.objective, value=prim_val, unit=prim_unit, status=prim_status),
        secondary=SecondaryMetricOut(
            name=req.secondary_metric,
            value=sec_val,
            unit="percent",
            status=sec_status,
            operator=req.secondary_operator,
            limit=req.secondary_limit_pct,
            meets_limit=sec_meets,
            numerator=total_num,
            denominator=total_den,
        ),
    )
