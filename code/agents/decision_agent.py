"""Hybrid Campaign Decision Agent combining deterministic engines, multimodal vision, and LLM reasoning."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from config import PROMPTS_DIR, Settings
from engines.comparison_engine import ComparisonSummary, reconstruct_comparisons
from engines.metric_engine import (
    DeliveryMetrics,
    aggregate_group_metrics,
    build_delivery_metrics,
    parse_per_ad_contribution_from_text,
    parse_worst_case_audit,
)
from engines.optimization_engine import OptimizationResult, optimize_budget
from engines.temporal_engine import (
    filter_by_cutoff,
    filter_deliveries_by_cutoff,
    resolve_ad_limits,
)
from models.providers import LLMProvider, MediaAttachment
from models.schemas import (
    AllocationItem,
    CampaignPlan,
    CaseTrace,
    ComparisonItem,
    CreativeRecommendationItem,
    DecisionMetricItem,
    EvidenceRefItem,
    MarketingRequest,
    ModelCallUsage,
)
from tools.creative_tools import (
    MediaCache,
    extract_video_frames_jpeg,
    get_video_metadata,
    should_inspect_media,
)
from tools.data_store import DataStore


def _format_ms(ms: int) -> str:
    sec = ms / 1000.0
    m = int(sec // 60)
    s = sec - m * 60
    if abs(s - round(s)) < 1e-6:
        return f"{m:02d}:{int(round(s)):02d}"
    return f"{m:02d}:{s:04.1f}"


class CaseEvidenceBundle:
    """All deterministic evidence, metrics, comparisons, and baseline optimization for one request."""

    def __init__(
        self,
        req: MarketingRequest,
        brief: dict[str, str],
        scopes: list[dict[str, Any]],
        deliveries: list[dict[str, Any]],
        delivery_metrics_map: dict[str, DeliveryMetrics],
        decision_metrics: list[DecisionMetricItem],
        active_limits: dict[tuple[str, str], dict[str, Any]],
        future_limits: list[dict[str, Any]],
        comparisons: list[ComparisonSummary],
        optimization: OptimizationResult,
        ads_map: dict[str, dict[str, Any]],
        peer_evidence: list[dict[str, Any]],
        video_segments: list[dict[str, Any]],
        valid_source_ids: set[str],
    ) -> None:
        self.req = req
        self.brief = brief
        self.scopes = scopes
        self.deliveries = deliveries
        self.delivery_metrics_map = delivery_metrics_map
        self.decision_metrics = decision_metrics
        self.active_limits = active_limits
        self.future_limits = future_limits
        self.comparisons = comparisons
        self.optimization = optimization
        self.ads_map = ads_map
        self.peer_evidence = peer_evidence
        self.video_segments = video_segments
        self.valid_source_ids = valid_source_ids


def build_case_evidence(store: DataStore, req: MarketingRequest) -> CaseEvidenceBundle:
    """Retrieve and deterministically process all evidence visible at req.as_of for one request."""
    brief = store.get_campaign_brief(req.campaign_id)
    scopes = store.get_case_scopes(req.case_id)
    scope_ids = [s["scope_id"] for s in scopes]
    scope_elig = {s["scope_id"]: (s["eligible"] == 1) for s in scopes}

    # Client deliveries visible by cutoff
    client_deliveries = filter_deliveries_by_cutoff(store.get_deliveries_for_scopes(scope_ids), req.as_of)

    # Also check for any explicit delivery_id referenced in question text (e.g., peer reference delivery_2159)
    explicit_del_ids = set(re.findall(r"\bdelivery_\d+\b", req.question))
    client_del_ids = {d["delivery_id"] for d in client_deliveries}
    extra_dels = (
        filter_deliveries_by_cutoff(store.get_deliveries_by_ids(sorted(explicit_del_ids - client_del_ids)), req.as_of)
        if explicit_del_ids - client_del_ids
        else []
    )

    # Peer deliveries for the campaign (trigger on peer keywords, explicit delivery_id, OR actual peer brand names in ads.sqlite)
    campaign_ads_all = store.get_campaign_ads(req.campaign_id)
    peer_brands = {
        str(a.get("brand", "")).strip().lower()
        for a in campaign_ads_all
        if a.get("ad_source") == "peer" and a.get("brand")
    }
    q_low = req.question.lower()
    want_peer = (
        any(w in q_low for w in ("peer", "competitor", "benchmark", "borrow", "similar", "past campaign"))
        or any(b and b in q_low for b in peer_brands)
        or bool(extra_dels)
    )
    peer_dels_raw = (
        filter_deliveries_by_cutoff(store.get_peer_deliveries_for_campaign(req.campaign_id), req.as_of)
        if want_peer
        else []
    )
    # Deduplicate deliveries
    all_dels_map: dict[str, dict[str, Any]] = {}
    for d in client_deliveries + extra_dels:
        all_dels_map[d["delivery_id"]] = d
    all_del_ids = list(all_dels_map.keys())
    peer_del_ids = [d["delivery_id"] for d in peer_dels_raw]
    query_del_ids = sorted(set(all_del_ids) | set(peer_del_ids))

    # Reports and limits
    outs = store.get_outcome_reports(query_del_ids)
    secs = store.get_secondary_reports(query_del_ids)
    lims = store.get_ad_limits(scope_ids)
    active_lims, future_lims = resolve_ad_limits(lims, req.as_of)
    q_vals = parse_per_ad_contribution_from_text(req.question)

    outs_by_del: dict[str, list[dict[str, Any]]] = {}
    for o in outs:
        outs_by_del.setdefault(o["delivery_id"], []).append(o)
    secs_by_del: dict[str, list[dict[str, Any]]] = {}
    for s in secs:
        secs_by_del.setdefault(s["delivery_id"], []).append(s)

    # Build DeliveryMetrics for every client delivery
    dm_map: dict[str, DeliveryMetrics] = {}
    elig_by_pair: dict[tuple[str, str], list[DeliveryMetrics]] = {}
    for d in client_deliveries:
        sid, aid = d["scope_id"], d["ad_id"]
        dm = build_delivery_metrics(
            req,
            d,
            scope_elig.get(sid, False),
            outs_by_del.get(d["delivery_id"], []),
            secs_by_del.get(d["delivery_id"], []),
            active_lims.get((sid, aid)),
            q_vals,
        )
        dm_map[d["delivery_id"]] = dm
        if scope_elig.get(sid, False):
            elig_by_pair.setdefault((aid, sid), []).append(dm)

    decision_metrics = [
        aggregate_group_metrics(req, items, aid, sid, q_vals) for (aid, sid), items in sorted(elig_by_pair.items())
    ]

    # Ads metadata (all campaign ads including peer ads)
    campaign_ads = store.get_campaign_ads(req.campaign_id)
    ads_map = {a["ad_id"]: a for a in campaign_ads}
    # Ensure any ad referenced in extra/peer deliveries is loaded
    missing_ad_ids = {d["ad_id"] for d in list(all_dels_map.values()) + peer_dels_raw} - set(ads_map.keys())
    if missing_ad_ids:
        ads_map.update(store.get_ads_by_ids(sorted(missing_ad_ids)))

    # A/B comparisons visible at cutoff
    ab_rows = store.get_ab_tests_for_deliveries(all_del_ids)
    # Load any arm deliveries that weren't in client_deliveries
    ab_extra_ids = {r["delivery_id"] for r in ab_rows if r["reported_on"] <= req.as_of} - set(dm_map.keys())
    if ab_extra_ids:
        ab_extra_dels = filter_deliveries_by_cutoff(store.get_deliveries_by_ids(sorted(ab_extra_ids)), req.as_of)
        ab_extra_outs = store.get_outcome_reports([d["delivery_id"] for d in ab_extra_dels])
        ab_extra_secs = store.get_secondary_reports([d["delivery_id"] for d in ab_extra_dels])
        for o in ab_extra_outs:
            outs_by_del.setdefault(o["delivery_id"], []).append(o)
        for s in ab_extra_secs:
            secs_by_del.setdefault(s["delivery_id"], []).append(s)
        for d in ab_extra_dels:
            sid, aid = d["scope_id"], d["ad_id"]
            dm_map[d["delivery_id"]] = build_delivery_metrics(
                req,
                d,
                scope_elig.get(sid, False),
                outs_by_del.get(d["delivery_id"], []),
                secs_by_del.get(d["delivery_id"], []),
                active_lims.get((sid, aid)),
                q_vals,
            )

    comparisons = reconstruct_comparisons(req, ab_rows, dm_map, ads_map, q_vals)

    # Video segment metrics visible at cutoff
    vsegs_raw = filter_by_cutoff(store.get_video_segment_metrics(all_del_ids), req.as_of, "reported_on")
    video_segments = []
    for v in vsegs_raw:
        starts = int(v["playbacks_at_start"])
        ends = int(v["playbacks_at_end"])
        cta = v["cta_clicks"]
        d_obj = all_dels_map.get(v["delivery_id"], {})
        video_segments.append(
            {
                "segment_report_id": v["segment_report_id"],
                "delivery_id": v["delivery_id"],
                "ad_id": d_obj.get("ad_id"),
                "scope_id": d_obj.get("scope_id"),
                "window": f"{_format_ms(v['segment_start_ms'])}–{_format_ms(v['segment_end_ms'])}",
                "start_s": round(v["segment_start_ms"] / 1000.0, 2),
                "end_s": round(v["segment_end_ms"] / 1000.0, 2),
                "playbacks_at_start": starts,
                "playbacks_at_end": ends,
                "retention_pct": round(100.0 * ends / starts, 2) if starts > 0 else None,
                "cta_clicks": cta,
                "cta_clicks_per_100_starts": round(100.0 * cta / starts, 2) if (cta is not None and starts > 0) else None,
                "reported_on": v["reported_on"],
            }
        )

    # Peer evidence summary (when relevant)
    peer_evidence: list[dict[str, Any]] = []
    if want_peer:
        seen_peer = set()
        for pd in extra_dels + peer_dels_raw:
            pid = pd["delivery_id"]
            if pid in seen_peer:
                continue
            seen_peer.add(pid)
            ad = ads_map.get(pd["ad_id"], {})
            if ad.get("ad_source") != "peer" and pid not in explicit_del_ids:
                continue
            psc = store.get_scope(pd["scope_id"]) or {}
            p_outs = filter_by_cutoff(outs_by_del.get(pid, []), req.as_of, "reported_on")
            p_secs = filter_by_cutoff(secs_by_del.get(pid, []), req.as_of, "reported_on")
            peer_evidence.append(
                {
                    "delivery_id": pid,
                    "ad_id": pd["ad_id"],
                    "brand": ad.get("brand"),
                    "ad_copy": ad.get("ad_copy"),
                    "cta": ad.get("cta"),
                    "media_path": ad.get("media_path"),
                    "scope": {
                        k: psc.get(k)
                        for k in ("scope_id", "country", "region", "audience", "platform", "channel", "language")
                    },
                    "delivery_date": pd["delivery_date"],
                    "impressions": pd["impressions"],
                    "clicks": pd["clicks"],
                    "interactions": pd["interactions"],
                    "spend_usd": pd["spend_usd"],
                    "outcome_reports": [
                        {
                            "report_id": o["report_id"],
                            "event": o["event"],
                            "stage": o["stage"],
                            "count": o["count"],
                            "reported_on": o["reported_on"],
                            "measurement_definition": o["measurement_definition"],
                        }
                        for o in p_outs
                    ],
                    "secondary_reports": [
                        {
                            "report_id": s["report_id"],
                            "metric": s["metric"],
                            "numerator": s["numerator"],
                            "denominator": s["denominator"],
                            "window_days": s["window_days"],
                            "reported_on": s["reported_on"],
                        }
                        for s in p_secs
                    ],
                }
            )

    # Constrained budget optimization
    opt = optimize_budget(req, scopes, decision_metrics, elig_by_pair, active_lims, q_vals)

    valid_source_ids = store.get_all_valid_source_ids_for_case(req)

    return CaseEvidenceBundle(
        req=req,
        brief=brief,
        scopes=scopes,
        deliveries=client_deliveries,
        delivery_metrics_map=dm_map,
        decision_metrics=decision_metrics,
        active_limits=active_lims,
        future_limits=future_lims,
        comparisons=comparisons,
        optimization=opt,
        ads_map=ads_map,
        peer_evidence=peer_evidence,
        video_segments=video_segments,
        valid_source_ids=valid_source_ids,
    )


def build_deterministic_baseline_plan(bundle: CaseEvidenceBundle) -> CampaignPlan:
    """Construct a schema-valid deterministic baseline plan (used for offline testing & reference)."""
    req = bundle.req
    opt = bundle.optimization

    refs: list[EvidenceRefItem] = [
        EvidenceRefItem(
            source_id=req.case_id,
            detail=f"Budget ${req.budget_usd:g}, objective {req.objective}, limit {req.secondary_metric} {req.secondary_operator} {req.secondary_limit_pct:g}% as of {req.as_of}.",
        )
    ]
    seen_refs = {req.case_id}
    for dm in bundle.decision_metrics:
        sid = dm.scope.scope_id
        if sid not in seen_refs:
            refs.append(EvidenceRefItem(source_id=sid, detail="Eligible campaign scope and spend cap."))
            seen_refs.add(sid)
    for d in bundle.deliveries:
        dmm = bundle.delivery_metrics_map.get(d["delivery_id"])
        if not dmm or not dmm.eligible_scope:
            continue
        if dmm.outcome_report_id and dmm.outcome_report_id not in seen_refs:
            refs.append(
                EvidenceRefItem(
                    source_id=dmm.outcome_report_id,
                    detail=f"{dmm.ad_id} in {dmm.scope_id}: {dmm.qualifying_outcomes} qualifying outcomes ({dmm.outcome_status}).",
                )
            )
            seen_refs.add(dmm.outcome_report_id)
        if dmm.secondary_report_id and dmm.secondary_report_id not in seen_refs:
            refs.append(
                EvidenceRefItem(
                    source_id=dmm.secondary_report_id,
                    detail=f"{dmm.ad_id} in {dmm.scope_id}: {req.secondary_metric}={dmm.secondary_value}% ({dmm.secondary_status}).",
                )
            )
            seen_refs.add(dmm.secondary_report_id)
    for lim in bundle.active_limits.values():
        lid = lim["limit_id"]
        if lid not in seen_refs:
            refs.append(EvidenceRefItem(source_id=lid, detail=lim["reason"]))
            seen_refs.add(lid)

    cmps_out: list[ComparisonItem] = []
    for c in bundle.comparisons:
        if c.comparison_id not in seen_refs:
            refs.append(EvidenceRefItem(source_id=c.comparison_id, detail="Completed A/B comparison visible by cutoff."))
            seen_refs.add(c.comparison_id)
        arm_parts = []
        for a in c.arms:
            arm_parts.append(
                f"{a.arm_id} ({','.join(a.ad_ids)}): spend ${a.spend_usd:g}, outcomes={a.qualifying_outcomes}, "
                f"{req.objective}={a.primary_value} ({a.primary_status}), "
                f"{req.secondary_metric}={a.secondary_value}% (meets_limit={a.secondary_meets_limit}, {a.secondary_status})"
            )
        cmps_out.append(
            ComparisonItem(
                status="analyzed",
                comparison_id=c.comparison_id,
                arms=[a.arm_id for a in c.arms],
                varied=[c.arms[0].changed_element],
                held_fixed=[c.arms[0].held_fixed],
                finding="; ".join(arm_parts)
                + (f". Confounding notes: {' '.join(c.confounding_flags)}" if c.confounding_flags else "."),
            )
        )

    if opt.allocations:
        alloc_desc = ", ".join(f"{a.ad_variant_id} in {a.scope.scope_id} (${a.allocation_usd:g})" for a in opt.allocations)
        rationale = f"Allocate {alloc_desc}, leaving ${opt.unallocated_budget_usd:g} unallocated based on confirmed {req.objective} and {req.secondary_metric} {req.secondary_operator} {req.secondary_limit_pct:g}% as of {req.as_of}."
    else:
        rationale = f"Leave all ${opt.unallocated_budget_usd:g} unallocated because no eligible placement meets confirmed {req.objective} and {req.secondary_metric} {req.secondary_operator} {req.secondary_limit_pct:g}% constraints as of {req.as_of}."

    return CampaignPlan(
        case_id=req.case_id,
        allocations=opt.allocations,
        unallocated_budget_usd=opt.unallocated_budget_usd,
        decision_metrics=bundle.decision_metrics,
        creative_recommendations=[],
        comparisons=cmps_out,
        evidence_refs=refs,
        rationale=rationale,
    )


class DecisionAgent:
    """Hybrid LLM + deterministic campaign decision agent with content-hashed multimodal inspection."""

    def __init__(self, settings: Settings, store: DataStore, provider: LLMProvider) -> None:
        self.settings = settings
        self.store = store
        self.provider = provider
        self.media_cache = MediaCache(settings.cache_dir)
        self.decision_prompt = (PROMPTS_DIR / "decision.md").read_text(encoding="utf-8")
        self.creative_prompt = (PROMPTS_DIR / "creative.md").read_text(encoding="utf-8")

    async def inspect_media_asset(
        self,
        media_rel_path: str,
        *,
        case_id: str,
        target_timestamps_s: list[float] | None = None,
    ) -> tuple[dict[str, Any] | None, ModelCallUsage | None]:
        """Inspect a local image or video asset via Vision LLM, backed by SHA-256 disk cache."""
        if not media_rel_path:
            return None, None
        full_path = self.settings.dataset_dir / media_rel_path
        if not full_path.exists():
            return None, None

        extra_key = (
            "ts_" + "_".join(f"{t:.1f}" for t in sorted(set(target_timestamps_s)))
            if target_timestamps_s
            else "default"
        )
        cached = self.media_cache.get(media_rel_path, self.settings.dataset_dir, extra_key=extra_key)
        if cached is not None:
            return cached, ModelCallUsage(
                provider=self.settings.provider,
                model=self.settings.creative_model,
                stage="creative",
                case_id=case_id,
                cached=True,
            )

        suffix = full_path.suffix.lower()
        attachments: list[MediaAttachment] = []
        meta: dict[str, Any] = {}

        if suffix in (".jpg", ".jpeg", ".png", ".webp"):
            mime = "image/jpeg" if suffix in (".jpg", ".jpeg") else f"image/{suffix.lstrip('.')}"
            attachments.append(MediaAttachment(mime_type=mime, data=full_path.read_bytes(), label=f"Ad image: {media_rel_path}"))
            user_prompt = f"Inspect this ad image ({media_rel_path}). Report literal visual details, visible text, item counts, and layout."
        elif suffix == ".mp4":
            meta = get_video_metadata(full_path)
            frames = extract_video_frames_jpeg(full_path, target_timestamps_s=target_timestamps_s, max_frames=6)
            for ts, jpg in frames:
                attachments.append(MediaAttachment(mime_type="image/jpeg", data=jpg, label=f"Frame at t={ts:.2f}s"))
            user_prompt = (
                f"Inspect these timestamped frames extracted from ad video {media_rel_path} "
                f"(duration {meta.get('duration_seconds')}s). Report literal scenes, product demos, UI screens, and exact visible text at each timestamp."
            )
        else:
            return None, None

        analysis, usage = await self.provider.generate_json(
            system_prompt=self.creative_prompt,
            user_prompt=user_prompt,
            model=self.settings.creative_model,
            stage="creative",
            case_id=case_id,
            attachments=attachments,
        )
        if meta:
            analysis["video_metadata"] = meta
        self.media_cache.put(media_rel_path, analysis, self.settings.dataset_dir, extra_key=extra_key)
        return analysis, usage

    async def solve(self, req: MarketingRequest) -> tuple[CampaignPlan, CaseTrace, CaseEvidenceBundle, dict[str, Any]]:
        """Execute full hybrid workflow for a single marketing request."""
        bundle = build_case_evidence(self.store, req)
        trace = CaseTrace(
            case_id=req.case_id,
            campaign_id=req.campaign_id,
            as_of=req.as_of,
            retrieved_sources=sorted(bundle.valid_source_ids),
        )

        # Inspect media assets ONLY when visual/video evidence could affect the decision
        media_analyses: dict[str, Any] = {}
        limit_reasons = [str(l.get("reason", "")) for l in bundle.active_limits.values()]
        if should_inspect_media(req.question, bool(bundle.video_segments), bool(bundle.comparisons), limit_reasons):
            # Collect media paths from ads active in this case (eligible deliveries, A/B arms, video segments, peer ads)
            relevant_ad_ids: set[str] = set()
            for dm in bundle.decision_metrics:
                relevant_ad_ids.add(dm.ad_variant_id)
            for c in bundle.comparisons:
                for a in c.arms:
                    relevant_ad_ids.update(a.ad_ids)
            for p in bundle.peer_evidence:
                if p.get("ad_id"):
                    relevant_ad_ids.add(p["ad_id"])

            # Collect specific segment timestamps per ad
            ts_by_ad: dict[str, list[float]] = {}
            for vs in bundle.video_segments:
                aid = vs.get("ad_id")
                if aid:
                    ts_by_ad.setdefault(aid, []).extend(
                        [vs["start_s"], round((vs["start_s"] + vs["end_s"]) / 2.0, 2), max(0.0, vs["end_s"] - 0.1)]
                    )

            seen_paths: set[str] = set()
            for aid in sorted(relevant_ad_ids):
                ad = bundle.ads_map.get(aid)
                if not ad or not ad.get("media_path"):
                    continue
                mpath = ad["media_path"]
                if mpath in seen_paths:
                    continue
                seen_paths.add(mpath)
                ts_list = sorted(set(ts_by_ad.get(aid, []))) or None
                analysis, usage = await self.inspect_media_asset(
                    mpath, case_id=req.case_id, target_timestamps_s=ts_list
                )
                if usage:
                    trace.llm_calls.append(usage)
                if analysis:
                    media_analyses[mpath] = analysis
                    trace.media_inspected.append(mpath)

        dossier = serialize_case_dossier(bundle, media_analyses)
        trace.deterministic_summary = {
            "mode": bundle.optimization.mode,
            "baseline_allocations": [a.model_dump() for a in bundle.optimization.allocations],
            "baseline_unallocated_usd": bundle.optimization.unallocated_budget_usd,
            "num_decision_metrics": len(bundle.decision_metrics),
            "num_completed_comparisons": len(bundle.comparisons),
        }

        # Route complex cases (visual inspection, A/B comparisons, peer benchmarks, indivisible blocks, test feasibility)
        # to complex_model if configured, else decision_model.
        is_complex = (
            bool(media_analyses)
            or bool(bundle.comparisons)
            or bool(bundle.peer_evidence)
            or bundle.optimization.mode == "indivisible_single_block"
            or "worst-case" in req.question.lower()
            or any(k in req.question.lower() for k in ("per arm", "each arm", "feasible slot", "fee", "start date"))
        )
        chosen_model = self.settings.complex_model if (is_complex and self.settings.complex_model) else self.settings.decision_model

        user_prompt = (
            "Produce the final CampaignPlan JSON for this marketing request based strictly on the verified dossier below.\n\n"
            + json.dumps(dossier, ensure_ascii=False, indent=2)
        )
        raw_plan, usage = await self.provider.generate_json(
            system_prompt=self.decision_prompt,
            user_prompt=user_prompt,
            model=chosen_model,
            stage="decision",
            case_id=req.case_id,
        )
        trace.llm_calls.append(usage)

        plan = parse_plan_from_llm(req.case_id, raw_plan, bundle)
        return plan, trace, bundle, dossier


def serialize_case_dossier(bundle: CaseEvidenceBundle, media_analyses: dict[str, Any]) -> dict[str, Any]:
    """Serialize compact, token-efficient, source-tagged evidence for the LLM Decision Agent."""
    req = bundle.req
    scopes_compact = [
        {
            "scope_id": s["scope_id"],
            "eligible": bool(s["eligible"]),
            "max_spend_usd": s["max_spend_usd"],
            "country": s["country"],
            "region": s["region"],
            "audience": s["audience"],
            "platform": s["platform"],
            "channel": s["channel"],
            "device": s["device"],
            "os": s["os"],
            "language": s["language"],
            "age_band": s["age_band"],
        }
        for s in bundle.scopes
    ]

    deliveries_compact = []
    for d in bundle.deliveries:
        dm = bundle.delivery_metrics_map[d["delivery_id"]]
        entry: dict[str, Any] = {
            "delivery_id": dm.delivery_id,
            "ad_id": dm.ad_id,
            "scope_id": dm.scope_id,
            "eligible_scope": dm.eligible_scope,
            "delivery_date": dm.delivery_date,
            "impressions": dm.impressions,
            "clicks": dm.clicks,
            "interactions": dm.interactions,
            "video_starts": dm.video_starts,
            "spend_usd": dm.spend_usd,
            "qualifying_outcomes": dm.qualifying_outcomes,
            "outcome_status": dm.outcome_status,
            "outcome_report_id": dm.outcome_report_id,
            "outcome_settles_on": dm.outcome_settles_on,
            "outcome_measurement_def": dm.outcome_measurement_def,
            "primary_value": dm.primary_value,
            "primary_status": dm.primary_status,
            "secondary_numerator": dm.secondary_numerator,
            "secondary_denominator": dm.secondary_denominator,
            "secondary_value_pct": dm.secondary_value,
            "secondary_status": dm.secondary_status,
            "secondary_meets_limit": dm.secondary_meets_limit,
            "secondary_report_id": dm.secondary_report_id,
            "secondary_settles_on": dm.secondary_settles_on,
            "secondary_window_days": dm.secondary_window_days,
        }
        if dm.funnel_events:
            entry["funnel_events"] = dm.funnel_events
        if dm.excluded_outcome_reports:
            entry["excluded_incompatible_outcome_reports"] = [
                {
                    "report_id": r["report_id"],
                    "count": r["count"],
                    "reported_on": r["reported_on"],
                    "measurement_definition": r["measurement_definition"],
                }
                for r in dm.excluded_outcome_reports
            ]
        if dm.projected_outcomes is not None:
            entry["projected_outcomes"] = dm.projected_outcomes
            entry["projected_net_value"] = dm.projected_net_value
            entry["reservation_price_usd"] = dm.reservation_price_usd
        deliveries_compact.append(entry)

    # Ads referenced in this case
    used_ad_ids = {d["ad_id"] for d in bundle.deliveries} | {
        a for c in bundle.comparisons for arm in c.arms for a in arm.ad_ids
    }
    ads_compact = [
        {
            "ad_id": a["ad_id"],
            "ad_source": a["ad_source"],
            "brand": a["brand"],
            "ad_copy": a["ad_copy"],
            "cta": a["cta"],
            "media_path": a["media_path"],
            "media_analysis": media_analyses.get(a["media_path"]),
        }
        for aid, a in sorted(bundle.ads_map.items())
        if aid in used_ad_ids
    ]

    comparisons_compact = [
        {
            "comparison_id": c.comparison_id,
            "reported_on": c.reported_on,
            "has_pending_arm": c.has_pending_arm,
            "multi_delivery_arms": c.multi_delivery_arms,
            "confounding_flags": c.confounding_flags,
            "arms": [
                {
                    "arm_id": a.arm_id,
                    "delivery_ids": a.delivery_ids,
                    "ad_ids": a.ad_ids,
                    "scope_ids": a.scope_ids,
                    "delivery_dates": a.delivery_dates,
                    "spend_usd": a.spend_usd,
                    "qualifying_outcomes": a.qualifying_outcomes,
                    "primary_value": a.primary_value,
                    "primary_status": a.primary_status,
                    "secondary_numerator": a.secondary_numerator,
                    "secondary_denominator": a.secondary_denominator,
                    "secondary_value_pct": a.secondary_value,
                    "secondary_status": a.secondary_status,
                    "secondary_meets_limit": a.secondary_meets_limit,
                    "assignment_method": a.assignment_method,
                    "changed_element": a.changed_element,
                    "held_fixed": a.held_fixed,
                    "pending_notes": a.pending_notes,
                    "outcome_report_ids": a.outcome_report_ids,
                    "secondary_report_ids": a.secondary_report_ids,
                }
                for a in c.arms
            ],
        }
        for c in bundle.comparisons
    ]

    has_clearance_rule = any(
        _OVERRIDE_LIMIT_RE.search(str(l.get("reason", ""))) for l in bundle.active_limits.values()
    )
    if has_clearance_rule:
        baseline_block: dict[str, Any] = {
            "mode": bundle.optimization.mode,
            "CLEARANCE_CHECK_REQUIRED": (
                "Active ad_limits contain explicit creative/artwork/framing/CTA/language clearance rules. "
                "The deterministic optimizer does NOT inspect images, videos, copy, or CTAs. "
                "You MUST inspect every candidate's `media_analysis`, `ad_copy`, and `cta` against `active_ad_limits.reason`, "
                "DISQUALIFY any non-compliant ad, and allocate ONLY to compliant cleared candidate(s) within their scope/ad caps."
            ),
            "numeric_qualifying_candidates_before_clearance": [
                {
                    "ad_id": c.ad_id,
                    "scope_id": c.scope_id,
                    "scope_cap_usd": c.scope_cap_usd,
                    "ad_cap_usd": c.ad_cap_usd,
                    "primary_value": c.decision_metric.primary.value,
                    "secondary_value_pct": c.decision_metric.secondary.value,
                }
                for c in bundle.optimization.qualifying_candidates
            ],
            "rejected_eligible_candidates": [
                {"ad_id": r.ad_id, "scope_id": r.scope_id, "reason": r.ineligible_reason}
                for r in bundle.optimization.rejected_candidates
            ],
        }
    else:
        baseline_block = {
            "mode": bundle.optimization.mode,
            "allocations": [a.model_dump() for a in bundle.optimization.allocations],
            "unallocated_budget_usd": bundle.optimization.unallocated_budget_usd,
            "notes": bundle.optimization.notes,
            "rejected_eligible_candidates": [
                {"ad_id": r.ad_id, "scope_id": r.scope_id, "reason": r.ineligible_reason}
                for r in bundle.optimization.rejected_candidates
            ],
        }

    dossier: dict[str, Any] = {
        "request": req.model_dump(),
        "campaign_brief": bundle.brief,
        "scopes": scopes_compact,
        "active_ad_limits": list(bundle.active_limits.values()),
        "future_effective_ad_limits_not_active": bundle.future_limits,
        "deliveries": deliveries_compact,
        "verified_decision_metrics_eligible_scopes": [dm.model_dump() for dm in bundle.decision_metrics],
        "deterministic_baseline_optimization": baseline_block,
        "ads": ads_compact,
        "completed_ab_comparisons": comparisons_compact,
        "video_segment_metrics": bundle.video_segments,
        "peer_evidence": bundle.peer_evidence,
        "worst_case_audit_math": parse_worst_case_audit(req.question, req.secondary_limit_pct, req.secondary_operator),
        "valid_source_ids": sorted(bundle.valid_source_ids),
    }
    return dossier


_OVERRIDE_LIMIT_RE = re.compile(
    r"\b(not approved|does not satisfy|only cleared|signed off only|requires|must explicitly|excluded|trafficking handoff|placement sign-off|artwork|storefront|render|crop)\b",
    re.I,
)
_TEST_PRICE_RE = re.compile(
    r"\b(per arm|each arm|test fee|one-time fee|fee|costs \$\d|test slot|feasible slot|accelerated costs|standard costs|shortfall|\$\d+\s*(?:of media|per-arm|per arm|total))\b",
    re.I,
)


def case_allows_allocation_override(bundle: CaseEvidenceBundle) -> bool:
    """Return True only when active limits or request text contain an explicit non-numeric clearance/worst-case rule."""
    q = bundle.req.question.lower()
    if "worst-case" in q or "unresolved" in q or "adjudicated" in q:
        return True
    for lim in bundle.active_limits.values():
        if _OVERRIDE_LIMIT_RE.search(str(lim.get("reason", ""))):
            return True
    return False


def case_has_explicit_test_pricing(bundle: CaseEvidenceBundle) -> bool:
    combined = bundle.req.question + " " + " ".join(str(l.get("reason", "")) for l in bundle.active_limits.values())
    return bool(_TEST_PRICE_RE.search(combined))


def parse_plan_from_llm(case_id: str, raw: dict[str, Any], bundle: CaseEvidenceBundle) -> CampaignPlan:
    """Validate and coerce raw LLM JSON into a strict CampaignPlan, anchored on verified deterministic math."""
    allow_override = case_allows_allocation_override(bundle)
    if allow_override and isinstance(raw.get("allocations"), list):
        allocs = [AllocationItem.model_validate(a) for a in raw.get("allocations", [])]
        unalloc = round(bundle.req.budget_usd - sum(a.allocation_usd for a in allocs), 2)
        if unalloc < -0.01:
            # Fallback to raw unalloc so evaluator catches & repairs over-budget overrides
            unalloc = float(raw.get("unallocated_budget_usd", bundle.optimization.unallocated_budget_usd))
    else:
        allocs = list(bundle.optimization.allocations)
        unalloc = bundle.optimization.unallocated_budget_usd

    # Always anchor decision_metrics on deterministic verified eligible-scope metrics;
    # only overlay valid projected/override entries if the LLM explicitly supplied them.
    dm_by_key: dict[tuple[str, str], DecisionMetricItem] = {
        (dm.ad_variant_id, dm.scope.scope_id): dm.model_copy(deep=True) for dm in bundle.decision_metrics
    }
    raw_dms = raw.get("decision_metrics")
    if isinstance(raw_dms, list) and raw_dms:
        for item in raw_dms:
            if not isinstance(item, dict):
                continue
            item_copy = dict(item)
            sec = item_copy.get("secondary")
            if isinstance(sec, dict) and sec.get("operator") not in ("<=", ">="):
                sec = dict(sec)
                sec["operator"] = bundle.req.secondary_operator
                item_copy["secondary"] = sec
            try:
                parsed_dm = DecisionMetricItem.model_validate(item_copy)
            except Exception:
                continue
            key = (parsed_dm.ad_variant_id, parsed_dm.scope.scope_id)
            if parsed_dm.primary.status == "projected" or key not in dm_by_key:
                dm_by_key[key] = parsed_dm
    dms = list(dm_by_key.values())

    crs = [CreativeRecommendationItem.model_validate(c) for c in raw.get("creative_recommendations", [])]
    cmps = [ComparisonItem.model_validate(c) for c in raw.get("comparisons", [])]
    has_test_pricing = case_has_explicit_test_pricing(bundle)
    for cmp in cmps:
        if cmp.status == "proposed":
            cmp.comparison_id = None
            if not has_test_pricing:
                cmp.estimated_cost_usd = None
                cmp.available_for_test_usd = None
                cmp.fits_budget = None
            elif cmp.estimated_cost_usd is not None:
                cmp.available_for_test_usd = round(unalloc, 2)
                cmp.fits_budget = (cmp.available_for_test_usd + 1e-6) >= cmp.estimated_cost_usd

    refs = [EvidenceRefItem.model_validate(e) for e in raw.get("evidence_refs", [])]
    rationale = str(raw.get("rationale", "")).strip()

    return CampaignPlan(
        case_id=case_id,
        allocations=allocs,
        unallocated_budget_usd=round(unalloc, 2),
        decision_metrics=dms,
        creative_recommendations=crs,
        comparisons=cmps,
        evidence_refs=refs,
        rationale=rationale,
    )
