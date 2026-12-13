"""Unified async LLM and Vision provider with dynamic multi-key pooling, failover, and token/cost tracking."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from config import Settings, estimate_cost_usd
from models.schemas import ModelCallUsage


@dataclass
class MediaAttachment:
    mime_type: str  # e.g. "image/jpeg"
    data: bytes
    label: str = ""


@dataclass
class KeySlot:
    """Runtime health and pacing state for one API key (key value is never logged)."""

    index: int  # 1-based display label: key#1, key#2, ...
    api_key: str
    client: Any = None
    next_rpm_ts: float = 0.0
    cooldown_until: float = 0.0
    disabled: bool = False
    disabled_reason: str = ""
    active_requests: int = 0
    total_calls: int = 0
    total_429s: int = 0
    total_errors: int = 0

    @property
    def label(self) -> str:
        return f"key#{self.index}"

    def ready_at(self, now: float) -> float:
        return max(now, self.next_rpm_ts, self.cooldown_until)


class DynamicKeyPool:
    """Real-time async scheduler across N API keys with per-key RPM pacing, 429 cooldowns, and daily failover."""

    def __init__(self, api_keys: tuple[str, ...], rpm_per_key: int = 0) -> None:
        if not api_keys:
            raise RuntimeError("No API keys configured for DynamicKeyPool.")
        self.slots: list[KeySlot] = [KeySlot(index=i + 1, api_key=k) for i, k in enumerate(api_keys)]
        self.rpm_per_key = max(0, rpm_per_key)
        self._lock = asyncio.Lock()

    @property
    def healthy_count(self) -> int:
        return sum(1 for s in self.slots if not s.disabled)

    async def acquire(self) -> KeySlot:
        """Select the earliest-ready healthy key, reserve its RPM slot, and wait only if necessary."""
        while True:
            wait_s = 0.0
            chosen: KeySlot | None = None
            async with self._lock:
                healthy = [s for s in self.slots if not s.disabled]
                if not healthy:
                    reasons = "; ".join(f"{s.label}: {s.disabled_reason}" for s in self.slots)
                    raise RuntimeError(f"All {len(self.slots)} API key(s) are exhausted or disabled ({reasons}).")
                now = time.monotonic()
                # Pick key ready soonest; tie-break by fewest active in-flight calls, then fewest total calls
                healthy.sort(key=lambda s: (round(s.ready_at(now), 2), s.active_requests, s.total_calls))
                best = healthy[0]
                ready = best.ready_at(now)
                if ready <= now + 0.005:
                    best.active_requests += 1
                    best.total_calls += 1
                    if self.rpm_per_key > 0:
                        best.next_rpm_ts = now + (60.0 / float(self.rpm_per_key))
                    chosen = best
                else:
                    wait_s = min(ready - now, 5.0)
            if chosen is not None:
                return chosen
            await asyncio.sleep(wait_s)

    async def release(self, slot: KeySlot) -> None:
        async with self._lock:
            slot.active_requests = max(0, slot.active_requests - 1)

    async def report_rate_limit(self, slot: KeySlot, err_msg: str) -> tuple[bool, float]:
        """Record a 429 on this key. Returns (is_daily_exhausted, cooldown_seconds)."""
        low = err_msg.lower()
        is_daily = any(tok in low for tok in ("perday", "per_day", "daily", "requestsperday"))
        delay_m = re.search(
            r"(?:retry|try again) in (\d+(?:\.\d+)?)\s*(ms|s)|retryDelay['\"]?:\s*['\"]?(\d+(?:\.\d+)?)s",
            err_msg,
            re.I,
        )
        if delay_m:
            if delay_m.group(3):
                srv_delay = float(delay_m.group(3))
            else:
                val = float(delay_m.group(1))
                srv_delay = (val / 1000.0) if delay_m.group(2).lower() == "ms" else val
        else:
            srv_delay = 5.0
        cooldown = min(65.0, max(1.0, srv_delay + 0.5))

        async with self._lock:
            slot.total_429s += 1
            if is_daily:
                slot.disabled = True
                slot.disabled_reason = "daily quota exhausted (429 RPD)"
                rem = sum(1 for s in self.slots if not s.disabled)
                print(f"[KeyPool] {slot.label} hit daily quota — {rem}/{len(self.slots)} healthy key(s) left.", flush=True)
            else:
                slot.cooldown_until = max(slot.cooldown_until, time.monotonic() + cooldown)
                rem_ready = sum(
                    1 for s in self.slots if not s.disabled and s.cooldown_until <= time.monotonic()
                )
                print(
                    f"[KeyPool] {slot.label} hit RPM 429 (cooldown {cooldown:.1f}s) — {rem_ready}/{len(self.slots)} key(s) immediately ready.",
                    flush=True,
                )
        return is_daily, cooldown

    async def report_auth_failure(self, slot: KeySlot, reason: str) -> None:
        async with self._lock:
            slot.total_errors += 1
            slot.disabled = True
            slot.disabled_reason = reason
            rem = sum(1 for s in self.slots if not s.disabled)
            print(f"[KeyPool] {slot.label} disabled ({reason}) — {rem}/{len(self.slots)} healthy key(s) left.", flush=True)

    async def report_transient_error(self, slot: KeySlot) -> None:
        async with self._lock:
            slot.total_errors += 1

    def stats_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "key": s.label,
                "calls": s.total_calls,
                "rate_limits_429": s.total_429s,
                "errors": s.total_errors,
                "disabled": s.disabled,
                "disabled_reason": s.disabled_reason or None,
            }
            for s in self.slots
        ]


class LLMProvider:
    """Async multi-provider LLM client with dynamic multi-key rotation, failover, and exact token/cost tracking."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._http_client: httpx.AsyncClient | None = None
        keys = settings.active_api_keys()
        if not keys:
            raise RuntimeError(f"No API keys configured for provider '{settings.provider}'.")
        self._api_keys = keys
        self._pools_by_model: dict[str, DynamicKeyPool] = {}
        # Default pool reference for primary decision_model
        self.key_pool = self._get_pool(settings.decision_model)

    def _get_pool(self, model: str) -> DynamicKeyPool:
        pool = self._pools_by_model.get(model)
        if pool is None:
            pool = DynamicKeyPool(self._api_keys, rpm_per_key=self.settings.rpm_limit)
            self._pools_by_model[model] = pool
        return pool

    def _candidate_models(self, primary_model: str) -> list[str]:
        chain = [primary_model]
        for m in self.settings.model_fallbacks:
            if m and m not in chain:
                chain.append(m)
        return chain

    def all_pool_stats(self) -> dict[str, list[dict[str, Any]]]:
        return {m: p.stats_summary() for m, p in self._pools_by_model.items()}

    def _get_genai_client(self, slot: KeySlot) -> Any:
        if slot.client is None:
            from google import genai

            slot.client = genai.Client(api_key=slot.api_key)
        return slot.client

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self.settings.timeout_seconds)
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        stage: str,
        case_id: str | None = None,
        attachments: list[MediaAttachment] | None = None,
        temperature: float = 0.0,
        max_attempts: int = 8,
    ) -> tuple[dict[str, Any], ModelCallUsage]:
        """Call the configured LLM across the dynamic key pool with real-time failover & model cascade."""
        last_err: Exception | None = None
        models_to_try = self._candidate_models(model)

        for active_model in models_to_try:
            pool = self._get_pool(active_model)
            if pool.healthy_count == 0:
                continue
            attempts = max(max_attempts, len(pool.slots) * 2 + 2)
            for attempt in range(1, attempts + 1):
                if pool.healthy_count == 0:
                    break
                try:
                    slot = await pool.acquire()
                except RuntimeError as pool_err:
                    last_err = pool_err
                    break
                t0 = time.perf_counter()
                try:
                    if self.settings.provider == "gemini":
                        raw_text, in_tok, out_tok = await self._call_gemini(
                            slot=slot,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            model=active_model,
                            attachments=attachments,
                            temperature=temperature,
                        )
                    elif self.settings.provider == "openai":
                        raw_text, in_tok, out_tok = await self._call_openai(
                            slot=slot,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            model=active_model,
                            attachments=attachments,
                            temperature=temperature,
                        )
                    else:
                        raise ValueError(f"Unsupported ADPILOT_PROVIDER: {self.settings.provider}")

                    parsed = extract_json_object(raw_text)
                    latency_ms = int((time.perf_counter() - t0) * 1000)
                    usage = ModelCallUsage(
                        provider=self.settings.provider,
                        model=active_model,
                        stage=stage,
                        case_id=case_id,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        estimated_cost_usd=estimate_cost_usd(active_model, in_tok, out_tok),
                        latency_ms=latency_ms,
                    )
                    return parsed, usage
                except Exception as exc:
                    last_err = exc
                    err_s = str(exc)
                    if "429" in err_s or "RESOURCE_EXHAUSTED" in err_s or "rate limit" in err_s.lower():
                        await pool.report_rate_limit(slot, err_s)
                        if pool.healthy_count == 0:
                            print(f"[KeyPool] All keys exhausted for {active_model}; cascading to next fallback model if configured.", flush=True)
                            break
                        continue
                    if "404" in err_s and "NOT_FOUND" in err_s:
                        await pool.report_auth_failure(slot, f"model {active_model} not found")
                        break
                    if "API_KEY_INVALID" in err_s or "401" in err_s or ("403" in err_s and "API key" in err_s):
                        await pool.report_auth_failure(slot, "invalid or unauthorized API key")
                        if pool.healthy_count == 0:
                            break
                        continue
                    await pool.report_transient_error(slot)
                    if attempt >= attempts:
                        break
                    backoff = min(15.0, (2.0 ** min(attempt - 1, 3)) * 1.0)
                    await asyncio.sleep(backoff)
                finally:
                    await pool.release(slot)

        raise RuntimeError(f"LLM call failed across {models_to_try} ({stage}, {case_id}): {last_err}") from last_err

    async def _call_gemini(
        self,
        *,
        slot: KeySlot,
        system_prompt: str,
        user_prompt: str,
        model: str,
        attachments: list[MediaAttachment] | None,
        temperature: float,
    ) -> tuple[str, int, int]:
        from google.genai import types

        client = self._get_genai_client(slot)
        contents: list[Any] = [user_prompt]
        if attachments:
            for att in attachments:
                if att.label:
                    contents.append(att.label)
                contents.append(types.Part.from_bytes(data=att.data, mime_type=att.mime_type))

        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=temperature,
            response_mime_type="application/json",
        )
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(model=model, contents=contents, config=config),
            timeout=self.settings.timeout_seconds,
        )
        text = resp.text or ""
        usage_meta = getattr(resp, "usage_metadata", None)
        in_tok = int(getattr(usage_meta, "prompt_token_count", 0) or 0)
        out_tok = int(getattr(usage_meta, "candidates_token_count", 0) or 0)
        return text, in_tok, out_tok

    async def _call_openai(
        self,
        *,
        slot: KeySlot,
        system_prompt: str,
        user_prompt: str,
        model: str,
        attachments: list[MediaAttachment] | None,
        temperature: float,
    ) -> tuple[str, int, int]:
        user_content: Any
        if attachments:
            parts: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
            for att in attachments:
                if att.label:
                    parts.append({"type": "text", "text": att.label})
                b64 = base64.b64encode(att.data).decode("ascii")
                parts.append({"type": "image_url", "image_url": {"url": f"data:{att.mime_type};base64,{b64}"}})
            user_content = parts
        else:
            user_content = user_prompt

        payload = {
            "model": model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        headers = {
            "Authorization": f"Bearer {slot.api_key}",
            "Content-Type": "application/json",
        }
        client = self._get_http_client()
        resp = await client.post(f"{self.settings.openai_base_url}/chat/completions", json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        text = data["choices"][0]["message"]["content"] or ""
        u = data.get("usage", {})
        in_tok = int(u.get("prompt_tokens", 0) or 0)
        out_tok = int(u.get("completion_tokens", 0) or 0)
        return text, in_tok, out_tok


def extract_json_object(raw: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating fenced code blocks."""
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end > start:
        obj = json.loads(s[start : end + 1])
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"Model output did not contain a valid JSON object: {raw[:200]}")
