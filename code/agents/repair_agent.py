"""Bounded targeted repair agent driven by independent evaluator failures."""

from __future__ import annotations

import json
from typing import Any

from agents.decision_agent import CaseEvidenceBundle, parse_plan_from_llm
from config import PROMPTS_DIR, Settings
from evaluation.evaluator import EvaluationVerdict, evaluate_plan
from models.providers import LLMProvider
from models.schemas import CampaignPlan, CaseTrace
from tools.data_store import DataStore


class RepairAgent:
    """Runs independent deterministic evaluation and performs bounded targeted repairs on hard failures."""

    def __init__(self, settings: Settings, store: DataStore, provider: LLMProvider) -> None:
        self.settings = settings
        self.store = store
        self.provider = provider
        self.repair_prompt = (PROMPTS_DIR / "repair.md").read_text(encoding="utf-8")

    async def validate_and_repair(
        self,
        plan: CampaignPlan,
        trace: CaseTrace,
        bundle: CaseEvidenceBundle,
        dossier: dict[str, Any],
    ) -> tuple[CampaignPlan, CaseTrace, EvaluationVerdict]:
        """Evaluate plan independently; repair up to settings.max_repair_retries if hard errors exist."""
        verdict = evaluate_plan(plan, bundle.req, self.store, trace=trace)
        if verdict.passed:
            return plan, trace, verdict

        current_plan = plan
        for attempt in range(1, self.settings.max_repair_retries + 1):
            trace.attempts += 1
            trace.repair_actions.append(f"Repair attempt {attempt}: {'; '.join(verdict.errors)}")

            user_prompt = json.dumps(
                {
                    "evaluator_errors": verdict.errors,
                    "evaluator_warnings": verdict.warnings,
                    "previous_plan": current_plan.model_dump(),
                    "verified_dossier": dossier,
                },
                ensure_ascii=False,
                indent=2,
            )
            repaired_raw, usage = await self.provider.generate_json(
                system_prompt=self.repair_prompt,
                user_prompt=user_prompt,
                model=self.settings.decision_model,
                stage="repair",
                case_id=bundle.req.case_id,
            )
            trace.llm_calls.append(usage)
            current_plan = parse_plan_from_llm(bundle.req.case_id, repaired_raw, bundle)
            verdict = evaluate_plan(current_plan, bundle.req, self.store, trace=trace)
            if verdict.passed:
                trace.status = "repaired"
                trace.eval_issues = verdict.warnings
                return current_plan, trace, verdict

        trace.status = "failed"
        trace.eval_issues = verdict.errors + verdict.warnings
        return current_plan, trace, verdict
