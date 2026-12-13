"""Unit tests for temporal cutoffs, snapshot reconciliation, and deterministic metric reconstruction."""

from __future__ import annotations

from engines.metric_engine import (
    compute_primary_metric,
    evaluate_secondary_limit,
    parse_contribution_from_limit_reason,
    parse_per_ad_contribution_from_text,
    parse_worst_case_audit,
)
from engines.temporal_engine import (
    is_incompatible_measurement_def,
    resolve_ad_limits,
    resolve_latest_outcome_snapshot,
    resolve_latest_secondary_snapshot,
)
from tools.data_store import DataStore


def test_ad_limits_dual_date_gate_and_superseding():
    rows = [
        {"limit_id": "lim_1", "scope_id": "s1", "ad_id": "a1", "max_spend_usd": 150.0, "remaining_capacity": None, "effective_on": "2026-07-09", "reported_on": "2026-07-09", "reason": "Provisional"},
        {"limit_id": "lim_2", "scope_id": "s1", "ad_id": "a1", "max_spend_usd": 0.0, "remaining_capacity": 0, "effective_on": "2026-07-14", "reported_on": "2026-07-14", "reason": "Updated ops approval"},
        {"limit_id": "lim_3", "scope_id": "s1", "ad_id": "a1", "max_spend_usd": 150.0, "remaining_capacity": None, "effective_on": "2026-07-19", "reported_on": "2026-07-15", "reason": "Next release"},
    ]
    active, future = resolve_ad_limits(rows, as_of="2026-07-16")
    assert ("s1", "a1") in active
    assert active[("s1", "a1")]["limit_id"] == "lim_2"
    assert active[("s1", "a1")]["max_spend_usd"] == 0.0
    assert [f["limit_id"] for f in future] == ["lim_3"]


def test_outcome_snapshot_excludes_operational_dashboard_export():
    store = DataStore()
    rows = [r for r in store.get_outcome_reports(["delivery_1061"]) if r["event"] == "confirmed_eligible_kit_request"]
    selected, visible = resolve_latest_outcome_snapshot(rows, as_of="2026-01-31")
    assert selected is not None
    assert selected["report_id"] == "outcome-report_2200"
    assert selected["count"] == 13
    assert any(is_incompatible_measurement_def(r["measurement_definition"]) for r in visible)


def test_secondary_report_reopening_respects_as_of():
    store = DataStore()
    rows = [r for r in store.get_secondary_reports(["delivery_947"]) if r["metric"] == "correct_practice_org_share_of_workflow_starts"]
    # During reopened review window (2026-11-12..2026-11-17), latest is pending
    snap_mid, _ = resolve_latest_secondary_snapshot(rows, as_of="2026-11-15")
    assert snap_mid is not None
    assert snap_mid["numerator"] is None
    assert snap_mid["settles_on"] == "2026-11-18"
    # After settlement (2026-11-18), latest is confirmed
    snap_late, _ = resolve_latest_secondary_snapshot(rows, as_of="2026-11-18")
    assert snap_late is not None
    assert snap_late["numerator"] == 85


def test_exact_secondary_limit_boundaries():
    # Exact floor equality: 47/50 = 94.0% meets >= 94%
    val, meets = evaluate_secondary_limit(47, 50, ">=", 94.0, "confirmed")
    assert val == 94.0 and meets is True
    # Confirmed zero rate passes <= 4%
    val0, meets0 = evaluate_secondary_limit(0, 30, "<=", 4.0, "confirmed")
    assert val0 == 0.0 and meets0 is True
    # Pending returns (None, None)
    valp, meetsp = evaluate_secondary_limit(None, 28, "<=", 10.0, "pending")
    assert valp is None and meetsp is None
    # Zero denominator returns unavailable (None, None)
    valz, meetsz = evaluate_secondary_limit(0, 0, "<=", 10.0, "confirmed")
    assert valz is None and meetsz is None


def test_primary_metric_objectives_and_zero_denominator():
    assert compute_primary_metric("cost_per_outcome", 72.0, 12, "confirmed", None) == (6.0, "USD", "confirmed")
    assert compute_primary_metric("cost_per_outcome", 72.0, 0, "confirmed", None) == (None, "USD", "unavailable")
    assert compute_primary_metric("max_confirmed_outcomes", 64.0, 17, "confirmed", None) == (17, "count", "confirmed")
    assert compute_primary_metric("net_value", 58.0, 19, "confirmed", 26.0, 0.0) == (436.0, "USD", "confirmed")
    assert compute_primary_metric("net_value", 150.0, 20, "confirmed", 10.50, 0.75) == (45.0, "USD", "confirmed")


def test_contribution_parsers():
    q = "The signed contribution terms published and effective on 2026-12-15 are $22 per qualifying unit for ad_09 and $25 for ad_11."
    assert parse_per_ad_contribution_from_text(q) == {"ad_09": 22.0, "ad_11": 25.0}
    reason = "Signed account finance terms for this full $150 booking. Contribution is $10.50 per qualifying order."
    assert parse_contribution_from_limit_reason(reason) == 10.50


def test_worst_case_audit_parser_case_642_and_643():
    store = DataStore()
    scored = {r.case_id: r for r in store.load_requests("marketing_requests.csv")}
    wc642 = parse_worst_case_audit(scored["case_642"].question, 2.0, "<=")
    assert wc642 is not None
    assert wc642["best_case_rate_pct"] == 0.0
    assert wc642["worst_case_rate_pct"] == 2.0
    assert wc642["max_additional_failures_tolerated"] == 2
    assert wc642["worst_case_meets_limit"] is True

    wc643 = parse_worst_case_audit(scored["case_643"].question, 2.0, "<=")
    assert wc643 is not None
    assert wc643["best_case_rate_pct"] == 1.0
    assert wc643["worst_case_rate_pct"] == 3.0
    assert wc643["max_additional_failures_tolerated"] == 1
    assert wc643["worst_case_meets_limit"] is False

