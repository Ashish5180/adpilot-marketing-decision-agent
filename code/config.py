"""Runtime configuration for AdPilot AI with multi-key pool support."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
CODE_DIR = Path(__file__).resolve().parent
DATASET_DIR = REPO_ROOT / "dataset"
MEDIA_DIR = DATASET_DIR / "media"
BRIEFS_DIR = DATASET_DIR / "campaign_briefs"
PROMPTS_DIR = CODE_DIR / "prompts"
TRACES_DIR = CODE_DIR / "traces"
CACHE_DIR = CODE_DIR / ".cache"
EVAL_DIR = CODE_DIR / "evaluation"

# Load local .env if present (never committed or packaged)
load_dotenv(CODE_DIR / ".env")
load_dotenv(REPO_ROOT / ".env")

# Published per-1M-token USD pricing estimates (input_per_1m, output_per_1m).
# Clearly documented as estimates in usage_report.md.
MODEL_PRICING_USD_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.0-flash": (0.10, 0.40),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
}


def _collect_api_keys(plural_var: str, single_var: str, prefix: str) -> tuple[str, ...]:
    """Collect deduplicated API keys from plural CSV/newline env var, single var, and numbered vars."""
    keys: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        for part in re.split(r"[,;\n]+", raw):
            val = part.strip()
            if val and val not in seen:
                seen.add(val)
                keys.append(val)

    _add(os.getenv(plural_var, ""))
    _add(os.getenv(single_var, ""))

    # Also support numbered keys like GEMINI_API_KEY_1, GEMINI_API_KEY_2, ...
    numbered: list[tuple[int, str]] = []
    pat = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    for env_name, env_val in os.environ.items():
        m = pat.match(env_name)
        if m and env_val.strip():
            numbered.append((int(m.group(1)), env_val))
    for _, env_val in sorted(numbered, key=lambda x: x[0]):
        _add(env_val)

    return tuple(keys)


@dataclass(frozen=True)
class Settings:
    provider: str = field(default_factory=lambda: os.getenv("ADPILOT_PROVIDER", "gemini").strip().lower())
    gemini_api_keys: tuple[str, ...] = field(
        default_factory=lambda: _collect_api_keys("GEMINI_API_KEYS", "GEMINI_API_KEY", "GEMINI_API_KEY_")
    )
    openai_api_keys: tuple[str, ...] = field(
        default_factory=lambda: _collect_api_keys("OPENAI_API_KEYS", "OPENAI_API_KEY", "OPENAI_API_KEY_")
    )
    openai_base_url: str = field(
        default_factory=lambda: os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
    )
    decision_model: str = field(default_factory=lambda: os.getenv("ADPILOT_DECISION_MODEL", "gemini-2.5-flash").strip())
    complex_model: str = field(default_factory=lambda: os.getenv("ADPILOT_COMPLEX_MODEL", "").strip())
    creative_model: str = field(default_factory=lambda: os.getenv("ADPILOT_CREATIVE_MODEL", "gemini-2.5-flash").strip())
    eval_model: str = field(default_factory=lambda: os.getenv("ADPILOT_EVAL_MODEL", "gemini-2.5-flash").strip())
    model_fallbacks: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            m.strip() for m in re.split(r"[,;\n]+", os.getenv("ADPILOT_MODEL_FALLBACKS", "")) if m.strip()
        )
    )
    concurrency: int = field(default_factory=lambda: int(os.getenv("ADPILOT_CONCURRENCY", "8")))
    rpm_limit: int = field(
        default_factory=lambda: int(os.getenv("ADPILOT_RPM_PER_KEY", os.getenv("ADPILOT_RPM_LIMIT", "0")))
    )
    max_repair_retries: int = field(default_factory=lambda: int(os.getenv("ADPILOT_MAX_RETRIES", "2")))
    timeout_seconds: float = field(default_factory=lambda: float(os.getenv("ADPILOT_TIMEOUT_SECONDS", "90")))
    dataset_dir: Path = DATASET_DIR
    traces_dir: Path = TRACES_DIR
    cache_dir: Path = CACHE_DIR
    eval_dir: Path = EVAL_DIR

    @property
    def gemini_api_key(self) -> str:
        return self.gemini_api_keys[0] if self.gemini_api_keys else ""

    @property
    def openai_api_key(self) -> str:
        return self.openai_api_keys[0] if self.openai_api_keys else ""

    def active_api_keys(self) -> tuple[str, ...]:
        if self.provider == "gemini":
            return self.gemini_api_keys
        if self.provider == "openai":
            return self.openai_api_keys
        return ()

    def has_api_key(self) -> bool:
        return len(self.active_api_keys()) > 0


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float | None:
    """Return estimated USD cost for a model call, or None if pricing is unknown."""
    key = model.lower()
    short = key.split("/")[-1]
    pricing = MODEL_PRICING_USD_PER_1M.get(short)
    if pricing is None:
        for k, v in MODEL_PRICING_USD_PER_1M.items():
            if short.startswith(k):
                pricing = v
                break
    if pricing is None:
        return None
    in_rate, out_rate = pricing
    return (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0
