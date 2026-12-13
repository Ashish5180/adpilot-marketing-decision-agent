"""Strict temporal cutoff enforcement (as_of) and multi-snapshot reconciliation."""

from __future__ import annotations

import re
from typing import Any

# Measurement definitions that represent incompatible rolling/unreconciled dashboard exports
# rather than signed qualifying-outcome reconciliations.
INCOMPATIBLE_DEF_PATTERNS = (
    re.compile(r"operational dashboard export", re.I),
    re.compile(r"rolling \d+-day", re.I),
    re.compile(r"includes repeated household submissions", re.I),
    re.compile(r"old dashboard engagement rate", re.I),
)


def is_incompatible_measurement_def(defn: str | None) -> bool:
    if not defn:
        return False
    return any(p.search(defn) for p in INCOMPATIBLE_DEF_PATTERNS)


def is_partial_window_def(defn: str | None) -> bool:
    if not defn:
        return False
    low = defn.lower()
    return ("only the first" in low and "hours" in low) or "partial window" in low or "incomplete window" in low


def filter_by_cutoff(rows: list[dict[str, Any]], as_of: str, date_col: str = "reported_on") -> list[dict[str, Any]]:
    """Return only records published on or before the request's as_of cutoff."""
    return [r for r in rows if r.get(date_col) and str(r[date_col]) <= as_of]


def filter_deliveries_by_cutoff(deliveries: list[dict[str, Any]], as_of: str) -> list[dict[str, Any]]:
    """Exclude deliveries dated strictly after as_of."""
    return [d for d in deliveries if d.get("delivery_date") and str(d["delivery_date"]) <= as_of]


def resolve_ad_limits(
    limits: list[dict[str, Any]], as_of: str
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[dict[str, Any]]]:
    """Resolve active and future-effective (informational) ad limits visible by as_of.

    Active limits must satisfy BOTH `reported_on <= as_of` AND `effective_on <= as_of`.
    When multiple active limits exist for the same (scope_id, ad_id), the latest by
    `(effective_on, reported_on, limit_id)` supersedes earlier provisional limits.
    """
    visible = filter_by_cutoff(limits, as_of, "reported_on")
    active_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    future_effective: list[dict[str, Any]] = []

    for row in visible:
        if str(row["effective_on"]) <= as_of:
            key = (row["scope_id"], row["ad_id"])
            active_by_pair.setdefault(key, []).append(row)
        else:
            future_effective.append(row)

    resolved: dict[tuple[str, str], dict[str, Any]] = {}
    for key, rows in active_by_pair.items():
        rows.sort(key=lambda r: (str(r["effective_on"]), str(r["reported_on"]), str(r["limit_id"])))
        latest = dict(rows[-1])
        latest["_superseded_limit_ids"] = [r["limit_id"] for r in rows[:-1]]
        resolved[key] = latest

    return resolved, future_effective


def resolve_latest_outcome_snapshot(
    rows: list[dict[str, Any]], as_of: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Select the authoritative outcome snapshot for a (delivery_id, event) pair at as_of.

    Returns (selected_snapshot, all_visible_snapshots).
    Excludes incompatible operational/rolling dashboard exports when a compatible
    reconciliation snapshot exists at or before as_of.
    """
    visible = filter_by_cutoff(rows, as_of, "reported_on")
    if not visible:
        return None, []

    visible.sort(key=lambda r: (str(r["reported_on"]), str(r["report_id"])))
    compatible = [r for r in visible if not is_incompatible_measurement_def(r.get("measurement_definition"))]
    pool = compatible if compatible else visible
    return pool[-1], visible


def resolve_latest_secondary_snapshot(
    rows: list[dict[str, Any]], as_of: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Select the latest secondary metric report published on or before as_of."""
    visible = filter_by_cutoff(rows, as_of, "reported_on")
    if not visible:
        return None, []
    visible.sort(key=lambda r: (str(r["reported_on"]), str(r["report_id"])))
    return visible[-1], visible
