"""Deterministic A/B comparison reconstruction, arm pooling, and confounding analysis."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from engines.metric_engine import (
    DeliveryMetrics,
    compute_primary_metric,
    evaluate_secondary_limit,
)
from engines.temporal_engine import filter_by_cutoff
from models.schemas import MarketingRequest, MetricStatus


@dataclass
class ArmSummary:
    arm_id: str
    delivery_ids: list[str]
    ad_ids: list[str]
    scope_ids: list[str]
    delivery_dates: list[str]
    spend_usd: float
    qualifying_outcomes: int | None
    primary_value: float | int | None
    primary_unit: str
    primary_status: MetricStatus
    secondary_numerator: int | None
    secondary_denominator: int | None
    secondary_value: float | None
    secondary_status: MetricStatus
    secondary_meets_limit: bool | None
    assignment_method: str
    changed_element: str
    held_fixed: str
    pending_notes: list[str] = field(default_factory=list)
    outcome_report_ids: list[str] = field(default_factory=list)
    secondary_report_ids: list[str] = field(default_factory=list)


@dataclass
class ComparisonSummary:
    comparison_id: str
    reported_on: str
    arms: list[ArmSummary]
    confounding_flags: list[str] = field(default_factory=list)
    has_pending_arm: bool = False
    multi_delivery_arms: bool = False


def reconstruct_comparisons(
    req: MarketingRequest,
    ab_rows: list[dict[str, Any]],
    delivery_metrics_map: dict[str, DeliveryMetrics],
    ads_map: dict[str, dict[str, Any]],
    question_per_ad_values: dict[str, float] | None = None,
) -> list[ComparisonSummary]:
    """Reconstruct all completed A/B comparisons visible on or before req.as_of."""
    visible = filter_by_cutoff(ab_rows, req.as_of, "reported_on")
    if not visible:
        return []

    by_comp: dict[str, list[dict[str, Any]]] = {}
    for row in visible:
        by_comp.setdefault(row["comparison_id"], []).append(row)

    summaries: list[ComparisonSummary] = []
    for comp_id, rows in sorted(by_comp.items()):
        reported_on = max(str(r["reported_on"]) for r in rows)
        by_arm: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_arm.setdefault(r["arm_id"], []).append(r)

        arm_summaries: list[ArmSummary] = []
        multi_del = False
        for arm_id, arows in sorted(by_arm.items()):
            del_ids = [r["delivery_id"] for r in arows]
            if len(del_ids) > 1:
                multi_del = True
            dms = [delivery_metrics_map[did] for did in del_ids if did in delivery_metrics_map]
            ad_ids = sorted({d.ad_id for d in dms})
            scope_ids = sorted({d.scope_id for d in dms})
            dates = sorted({d.delivery_date for d in dms})
            total_spend = round(sum(d.spend_usd for d in dms), 2)

            pending_notes: list[str] = []
            for d in dms:
                if d.outcome_status == "pending":
                    pending_notes.append(f"{d.delivery_id} outcome pending (settles {d.outcome_settles_on})")
                if d.secondary_status == "pending":
                    pending_notes.append(f"{d.delivery_id} secondary pending (settles {d.secondary_settles_on})")

            if dms and all(d.outcome_status == "confirmed" and d.qualifying_outcomes is not None for d in dms):
                total_out: int | None = sum(d.qualifying_outcomes or 0 for d in dms)
                out_status: MetricStatus = "confirmed"
            elif any(d.outcome_status == "pending" for d in dms):
                total_out = None
                out_status = "pending"
            elif any(d.outcome_status == "partial_window" for d in dms):
                total_out = None
                out_status = "partial_window"
            else:
                total_out = None
                out_status = "unavailable"

            if dms and all(
                d.secondary_status == "confirmed"
                and d.secondary_numerator is not None
                and d.secondary_denominator is not None
                for d in dms
            ):
                sec_num: int | None = sum(d.secondary_numerator or 0 for d in dms)
                sec_den: int | None = sum(d.secondary_denominator or 0 for d in dms)
                sec_status: MetricStatus = "confirmed"
            elif any(d.secondary_status == "pending" for d in dms):
                sec_num = None
                sec_den = sum(d.secondary_denominator or 0 for d in dms) or None
                sec_status = "pending"
            else:
                sec_num = None
                sec_den = None
                sec_status = "unavailable"

            sec_val, sec_meets = evaluate_secondary_limit(
                sec_num, sec_den, req.secondary_operator, req.secondary_limit_pct, sec_status
            )

            unit_val = req.outcome_value_usd
            if unit_val is None and question_per_ad_values and len(ad_ids) == 1:
                unit_val = question_per_ad_values.get(ad_ids[0])
            if unit_val is None:
                contribs = [d.signed_contribution_usd for d in dms if d.signed_contribution_usd is not None]
                if contribs:
                    unit_val = contribs[-1]

            prim_val, prim_unit, prim_status = compute_primary_metric(
                req.objective, total_spend, total_out, out_status, unit_val, req.incentive_cost_usd
            )

            arm_summaries.append(
                ArmSummary(
                    arm_id=arm_id,
                    delivery_ids=del_ids,
                    ad_ids=ad_ids,
                    scope_ids=scope_ids,
                    delivery_dates=dates,
                    spend_usd=total_spend,
                    qualifying_outcomes=total_out,
                    primary_value=prim_val,
                    primary_unit=prim_unit,
                    primary_status=prim_status,
                    secondary_numerator=sec_num,
                    secondary_denominator=sec_den,
                    secondary_value=sec_val,
                    secondary_status=sec_status,
                    secondary_meets_limit=sec_meets,
                    assignment_method=arows[0]["assignment_method"],
                    changed_element=arows[0]["changed_element"],
                    held_fixed=arows[0]["held_fixed"],
                    pending_notes=pending_notes,
                    outcome_report_ids=[d.outcome_report_id for d in dms if d.outcome_report_id],
                    secondary_report_ids=[d.secondary_report_id for d in dms if d.secondary_report_id],
                )
            )

        flags = _detect_confounding(arm_summaries, ads_map)
        has_pending = any(
            a.primary_status == "pending" or a.secondary_status == "pending" for a in arm_summaries
        )
        summaries.append(
            ComparisonSummary(
                comparison_id=comp_id,
                reported_on=reported_on,
                arms=arm_summaries,
                confounding_flags=flags,
                has_pending_arm=has_pending,
                multi_delivery_arms=multi_del,
            )
        )

    return summaries


def _detect_confounding(arms: list[ArmSummary], ads_map: dict[str, dict[str, Any]]) -> list[str]:
    """Identify potential confounding signals across arms so causal claims stay disciplined."""
    flags: list[str] = []
    if len(arms) < 2:
        return flags

    a0, a1 = arms[0], arms[1]
    if set(a0.scope_ids) != set(a1.scope_ids):
        flags.append(f"Different scopes across arms ({a0.scope_ids} vs {a1.scope_ids}).")
    if set(a0.delivery_dates) != set(a1.delivery_dates):
        flags.append(f"Different delivery dates across arms ({a0.delivery_dates} vs {a1.delivery_dates}).")
    if abs(a0.spend_usd - a1.spend_usd) > 0.01:
        flags.append(f"Unequal arm spend (${a0.spend_usd:.2f} vs ${a1.spend_usd:.2f}).")

    # Check if assignment method indicates non-random / observational / confounding
    for a in arms:
        am_low = a.assignment_method.lower()
        if any(k in am_low for k in ("not random", "non-random", "observational", "different audience", "shifted", "imbalance")):
            flags.append(f"Assignment note on {a.arm_id}: {a.assignment_method}")
        ce_low = a.changed_element.lower()
        if "both " in ce_low and " and " in ce_low:
            flags.append(f"Multiple creative elements changed ({a.arm_id}): {a.changed_element}")

    # Check creative diffs when each arm maps to a single ad
    if len(a0.ad_ids) == 1 and len(a1.ad_ids) == 1 and a0.ad_ids[0] != a1.ad_ids[0]:
        ad0 = ads_map.get(a0.ad_ids[0], {})
        ad1 = ads_map.get(a1.ad_ids[0], {})
        diffs = []
        if (ad0.get("ad_copy") or "").strip() != (ad1.get("ad_copy") or "").strip():
            diffs.append("copy")
        if (ad0.get("cta") or "").strip() != (ad1.get("cta") or "").strip():
            diffs.append("CTA")
        if (ad0.get("media_path") or "").strip() != (ad1.get("media_path") or "").strip():
            diffs.append("media")
        if len(diffs) >= 2:
            flags.append(f"Multiple ad fields differ between {a0.ad_ids[0]} and {a1.ad_ids[0]}: {', '.join(diffs)}.")

    return flags
