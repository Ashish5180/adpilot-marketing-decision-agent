# AdPilot AI — Solution README

AdPilot AI is a hybrid agentic marketing decision system built for the HackerRank Orchestrate December 2026 challenge (*Are the Campaigns Working?*).

## Architecture

AdPilot AI combines deterministic analytical verification with LLM reasoning and multimodal creative inspection:

1. **Read-Only Evidence Store (`tools/data_store.py`)**: Parameterized SQLite queries across all 8 databases (`ads`, `case_scopes`, `delivery_report`, `outcome_reports`, `secondary_reports`, `ad_limits`, `ab_tests`, `video_segment_metrics`) plus all 30 markdown campaign briefs.
2. **Temporal & Snapshot Engine (`engines/temporal_engine.py`)**: Strictly enforces each request's `as_of` cutoff across deliveries, reports, A/B comparisons, video segments, and dual-date `ad_limits` (`reported_on <= as_of` and `effective_on <= as_of`). Excludes incompatible rolling/operational dashboard snapshots when signed reconciliations exist, and resolves multi-snapshot updates/reopenings cleanly.
3. **Deterministic Metric Engine (`engines/metric_engine.py`)**: Reconstructs `cost_per_outcome`, `net_value` (including request-level `outcome_value_usd`, `incentive_cost_usd`, and per-ad signed contribution terms), and `max_confirmed_outcomes` from exact underlying counts and spend. Computes exact integer cross-multiplied secondary limit checks (`<=` and `>=`), parses explicit fixed-denominator worst-case unresolved-cohort audit bounds, and distinguishes `confirmed`, `pending`, `unavailable`, `partial_window`, and `projected` states.
4. **A/B Comparison Engine (`engines/comparison_engine.py`)**: Reconstructs completed comparisons visible at `as_of`, pools multi-delivery arms from exact numerators/denominators, and flags confounding signals (multiple changed creative elements, unequal arm spend/dates/scopes, or non-random assignment).
5. **Constrained Budget Optimizer (`engines/optimization_engine.py`)**: Allocates budget in objective-efficiency order subject to scope eligibility, scope spend caps, active per-ad caps/capacity, temporal cross-ad shared caps, worst-case audit clearances, and indivisible full-block rules while leaving unsupported budget unallocated.
6. **Multimodal Creative Inspector (`tools/creative_tools.py`)**: Uses PyAV (`av`) to extract timestamped JPEG keyframes from local MP4 videos (no external `ffmpeg` binary required) and inspects images/frames via Vision LLM, backed by a SHA-256 content-addressed disk cache to eliminate redundant media calls across the 500 scored requests.
7. **Hybrid Decision & Bounded Repair Agents (`agents/decision_agent.py`, `agents/repair_agent.py`)**: Synthesizes grounded recommendations, creative briefs, comparison findings, test feasibility estimates, and concise rationales from compact evidence dossiers. Withholds unscreened numeric baseline allocations when explicit creative/artwork/CTA/language clearance rules exist so the model evaluates `media_analysis`, `ad_copy`, and `cta` directly without anchoring bias. Any draft plan with evaluator errors enters a bounded targeted repair loop (up to `ADPILOT_MAX_RETRIES`, default 2).
8. **Dynamic Multi-Key Provider (`models/providers.py`)**: Supports OpenAI-compatible HTTP endpoints (used for the final 500-request submission run) and Google Gemini (`google-genai`) with multi-key load balancing, per-key RPM pacing, automatic 429 cooldown routing, and model fallback cascades.
9. **Independent Evaluator (`evaluation/evaluator.py`)**: Independently re-queries the SQLite databases to audit Evidence (source ID validity, zero future-data leakage), Reasoning (exact primary/secondary math, comparison completeness, proposed test & test-cost completeness), and Decision (budget reconciliation, scope eligibility, scope/ad/shared caps, CTA clearance, secondary compliance). Emits `evaluation/evaluation.md` and `evaluation/usage_report.md`.

## Setup

Requires Python 3.11+ (verified on Python 3.14).

```bash
# Install dependencies (from repository root)
uv pip install -e "code/[dev]"
# or with pip:
python3 -m pip install -e "code/[dev]"
```

Configure credentials in `code/.env` (copy from `code/.env.example`) or export them in your shell. Never commit `.env` or include API keys in archives.

```bash
# Final submitted run configuration (OpenAI gpt-4.1-mini)
export ADPILOT_PROVIDER=openai
export OPENAI_API_KEY="your-openai-api-key"
export OPENAI_BASE_URL="https://api.openai.com/v1"
export ADPILOT_DECISION_MODEL=gpt-4.1-mini
export ADPILOT_CREATIVE_MODEL=gpt-4.1-mini
export ADPILOT_EVAL_MODEL=gpt-4.1-mini
export ADPILOT_CONCURRENCY=12
export ADPILOT_RPM_PER_KEY=0

# Alternative: Google Gemini (supports comma-separated multi-key pool)
# export ADPILOT_PROVIDER=gemini
# export GEMINI_API_KEYS="key1,key2,key3"
# export ADPILOT_DECISION_MODEL=gemini-3.5-flash
# export ADPILOT_MODEL_FALLBACKS=gemini-3.5-flash-lite
```

## Reproduction Commands

Run from the repository root (with the supplied `dataset/` folder intact):

```bash
# 1. Run unit, temporal, metric, optimization, key-pool, and 37-sample evaluator tests (no API key required)
PYTHONPATH=code python3 -m pytest code/tests/ -v

# 2. Reproduce the full 500-request scored run -> output.csv, code/traces/, evaluation/evaluation.md, evaluation/usage_report.md
python3 code/main.py --no-resume --concurrency 12

# 3. Re-run the independent evaluator & usage report on an existing output.csv
python3 code/evaluation/main.py
```

## Comparisons, Evaluation, Costs, and Nondeterminism

- **How comparisons are used:** Completed A/B tests visible on or before `as_of` are deterministically reconstructed across all deliveries per arm, checked for confounding (multi-element changes, scope/date/spend differences), and surfaced in `comparisons_json` with `status: "analyzed"`. When more evidence is needed or requested, the agent designs an isolated single-variable follow-up (`status: "proposed"`) with explicit `held_fixed` controls, `decision_rule`, and budget/deadline feasibility checks without deducting proposed test spend from rollout allocations.
- **How the evaluator reviews decisions:** `evaluation/evaluator.py` independently queries the raw SQLite databases at `as_of`, checks every cited `source_id` against valid and future-published IDs, verifies primary/secondary calculations and statuses, validates comparison structure, proposed-test and test-cost completeness, CTA clearances, budget reconciliation, and every scope/ad/shared cap.
- **Model costs & nondeterminism:** Deterministic evidence retrieval, temporal cutoffs, metric reconstruction, and baseline optimization are 100% deterministic. The submitted 500-request run used OpenAI `gpt-4.1-mini` at `temperature=0.0` (695 live calls, 99 SHA-256 media cache hits, 3,975,223 tokens, estimated total cost \$2.1241; full breakdown in `evaluation/usage_report.md`). Minor prose variations in rationales or creative descriptions can occur across repeated LLM runs or model updates.
