"""Unit tests for constrained optimization, shared caps, indivisible blocks, A/B comparisons, and media tools."""

from __future__ import annotations

from pathlib import Path

from agents.decision_agent import build_case_evidence
from engines.optimization_engine import parse_shared_caps
from tools.creative_tools import MediaCache, extract_video_frames_jpeg, get_video_metadata
from tools.data_store import DataStore


def test_shared_cap_temporal_parsing_and_enforcement():
    q = (
        "The shared cap covers ad_135 and ad_136 together. "
        "The shared cap published and effective on 2026-09-29 was $133. "
        "The shared cap published and effective on 2026-10-05 is $110."
    )
    caps_after = parse_shared_caps(q, "2026-10-06")
    assert caps_after == [({"ad_135", "ad_136"}, 110.0)]
    caps_before = parse_shared_caps(q, "2026-10-01")
    assert caps_before == [({"ad_135", "ad_136"}, 133.0)]

    # Verify enforcement on actual scored case_82
    store = DataStore()
    req82 = next(r for r in store.load_requests("marketing_requests.csv") if r.case_id == "case_82")
    bundle = build_case_evidence(store, req82)
    total_alloc = sum(a.allocation_usd for a in bundle.optimization.allocations)
    assert total_alloc <= 110.0 + 1e-6
    assert abs(total_alloc + bundle.optimization.unallocated_budget_usd - req82.budget_usd) < 1e-6


def test_indivisible_single_block_optimization():
    store = DataStore()
    scored = {r.case_id: r for r in store.load_requests("marketing_requests.csv")}
    for cid in ("case_63", "case_145", "case_245"):
        bundle = build_case_evidence(store, scored[cid])
        assert bundle.optimization.mode == "indivisible_single_block"
        assert len(bundle.optimization.allocations) <= 1
        total = sum(a.allocation_usd for a in bundle.optimization.allocations) + bundle.optimization.unallocated_budget_usd
        assert abs(total - scored[cid].budget_usd) < 1e-6


def test_ab_comparison_reconstruction_and_confounding():
    store = DataStore()
    samples = {r.case_id: r for r in store.load_requests("sample_marketing_requests.csv")}

    # case_01: Starbucks Boston clean video vs text test
    b1 = build_case_evidence(store, samples["case_01"])
    assert len(b1.comparisons) == 1
    c1 = b1.comparisons[0]
    assert c1.comparison_id == "ab-test_01"
    assert len(c1.arms) == 2
    arm_by_id = {a.arm_id: a for a in c1.arms}
    assert arm_by_id["arm_01"].primary_value == 6.0
    assert arm_by_id["arm_01"].secondary_meets_limit is False
    assert arm_by_id["arm_02"].primary_value == 9.0
    assert arm_by_id["arm_02"].secondary_meets_limit is True

    # case_32: CHAGEE confounded test (both flavor and cup composition changed)
    b32 = build_case_evidence(store, samples["case_32"])
    assert len(b32.comparisons) == 1
    assert b32.comparisons[0].confounding_flags


def test_pyav_video_extraction_and_content_hash_cache(tmp_path: Path):
    store = DataStore()
    vids = sorted((store.dataset_dir / "media").rglob("*.mp4"))
    assert vids
    vid = vids[0]
    meta = get_video_metadata(vid)
    assert meta["duration_seconds"] > 0
    frames = extract_video_frames_jpeg(vid, [0.0, 2.0])
    assert len(frames) >= 1
    assert all(len(b) > 500 for _, b in frames)

    rel = str(vid.relative_to(store.dataset_dir))
    cache = MediaCache(tmp_path)
    assert cache.get(rel, store.dataset_dir) is None
    cache.put(rel, {"summary": "test frame"}, store.dataset_dir)
    hit = cache.get(rel, store.dataset_dir)
    assert hit is not None and hit["summary"] == "test frame"
