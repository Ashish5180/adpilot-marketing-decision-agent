"""Unit tests for DynamicKeyPool multi-key rotation, 429 cooldown routing, and daily/auth failover."""

from __future__ import annotations

import asyncio

from config import _collect_api_keys
from models.providers import DynamicKeyPool


def test_collect_api_keys_deduplicates_plural_single_and_numbered(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEYS", "k1, k2\nk3")
    monkeypatch.setenv("GEMINI_API_KEY", "k2")
    monkeypatch.setenv("GEMINI_API_KEY_1", "k4")
    monkeypatch.setenv("GEMINI_API_KEY_2", "k1")
    keys = _collect_api_keys("GEMINI_API_KEYS", "GEMINI_API_KEY", "GEMINI_API_KEY_")
    assert keys == ("k1", "k2", "k3", "k4")


def test_dynamic_key_pool_load_balances_and_fails_over():
    async def _run():
        pool = DynamicKeyPool(("k1", "k2", "k3"), rpm_per_key=0)

        # Round-robin / least-used acquisition
        s1 = await pool.acquire()
        s2 = await pool.acquire()
        s3 = await pool.acquire()
        assert {s1.label, s2.label, s3.label} == {"key#1", "key#2", "key#3"}
        await pool.release(s1)
        await pool.release(s2)
        await pool.release(s3)

        # Rate-limit key#1 with 30s cooldown -> next acquire must route immediately to key#2 or key#3
        is_daily, cd = await pool.report_rate_limit(s1, "429 RESOURCE_EXHAUSTED Please retry in 30s")
        assert not is_daily and cd >= 30.0
        nxt = await pool.acquire()
        assert nxt.label != s1.label
        await pool.release(nxt)

        # Daily quota exhaustion disables key#2 permanently -> only key#3 and key#1 remain
        is_daily2, _ = await pool.report_rate_limit(s2, "429 GenerateRequestsPerDayPerProjectPerModel-FreeTier")
        assert is_daily2
        assert pool.healthy_count == 2

        # Auth failure disables key#3 -> only key#1 remains
        await pool.report_auth_failure(s3, "API_KEY_INVALID")
        assert pool.healthy_count == 1
        stats = pool.stats_summary()
        assert len(stats) == 3
        assert stats[1]["disabled"] is True
        assert stats[2]["disabled"] is True

    asyncio.run(_run())
