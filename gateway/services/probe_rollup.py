"""
probe_rollup.py — aggregate 402/probe telemetry without per-event DB writes.

Issuing a 402 writes nothing per event: nearly all 402s are crawler and
scanner probes that never pay, and per-event rows were pure write churn.
This module keeps the market signal those rows carried.

Every 402 issuance is counted in an in-memory Counter keyed
(utc_day, tool_name, user_agent, kind) and flushed as one batch insert into
`payment_logs_daily_rollup` every ROLLUP_FLUSH_INTERVAL_SECONDS — one write
per window regardless of probe volume, one row per live key per window.
Rows are additive events: consumers SUM(n) GROUP BY day/tool/user_agent, so
no server-side upsert is needed. New crawlers, UA changes and volume trends
stay visible in the rollup.

kind (stored in the rollup's `state` column, disjoint from payment_logs
lifecycle states):
  probe_get — GET discovery probe (crawlers validating our 402s)
  free_402  — POST 402 on a $0 tool (no pending row is written for these)
  paid_402  — POST 402 on a priced tool (pending row still written; counted
              here too so rollup totals are complete — dedupe by kind when
              joining against payment_logs)

Durability: counts held in memory are lost on a crash mid-window (≤ one
flush interval of telemetry). Acceptable for market telemetry; payments are
not tracked here.
"""

import asyncio
import hashlib
import hmac
import logging
from collections import Counter
from datetime import datetime, timezone
from typing import Optional

import httpx

from gateway.config import settings
from gateway.services import supabase as sb

logger = logging.getLogger(__name__)

# Loop tick. provider_map still flushes every tick so verified_route
# discoveries land within minutes; the rollup itself flushes less often.
FLUSH_INTERVAL_SECONDS = 300

# Rows are additive events, so every flush appends one row per live
# (day, tool, UA, kind) key — about 100 keys per window. Six hours bounds
# that to four rows per key per day; a crash loses at most six hours of
# probe telemetry, and payments are never tracked here.
ROLLUP_FLUSH_INTERVAL_SECONDS = 6 * 3600

# Bound memory: (day × tool × UA × kind) keys. 5k keys ≈ a very hostile UA
# rotation; beyond that, new keys collapse into the '(overflow)' UA bucket
# so totals stay accurate even under a UA-randomizing scanner.
_MAX_KEYS = 5000
_OVERFLOW_UA = "(overflow)"

_counts: Counter = Counter()

# x402-guard fetches of /scores.json, keyed (utc_day, user_agent, caller).
# Flushed into the same table as tool "scores.json", state "guard_fetch",
# with the caller tag in `network`: distinct tags = active installs.
GUARD_TOOL = "scores.json"
GUARD_KIND = "guard_fetch"
_guard_counts: Counter = Counter()


def caller_tag(ip: Optional[str]) -> str:
    """Keyed hash of the caller IP — stable per install, never the raw IP."""
    key = (settings.FLAGSHIP_INGEST_SECRET or "agentpay").encode()
    return hmac.new(key, (ip or "unknown").encode(), hashlib.sha256).hexdigest()[:12]


def record_guard_fetch(user_agent: Optional[str], ip: Optional[str]) -> None:
    """Count one guard fetch. Synchronous, in-memory, never raises."""
    try:
        day = datetime.now(timezone.utc).date().isoformat()
        key = (day, (user_agent or "(none)")[:160], caller_tag(ip))
        if key not in _guard_counts and len(_guard_counts) >= _MAX_KEYS:
            key = (day, _OVERFLOW_UA, "")
        _guard_counts[key] += 1
    except Exception:  # pragma: no cover — telemetry must never break a read
        pass


def record_402(tool_name: str, user_agent: Optional[str], kind: str) -> None:
    """Count one 402 issuance. Synchronous, in-memory, never raises."""
    try:
        day = datetime.now(timezone.utc).date().isoformat()
        ua = (user_agent or "(none)")[:160]
        key = (day, tool_name, ua, kind)
        if key not in _counts and len(_counts) >= _MAX_KEYS:
            key = (day, tool_name, _OVERFLOW_UA, kind)
        _counts[key] += 1
    except Exception:  # pragma: no cover — telemetry must never break a 402
        pass


async def flush() -> int:
    """Flush accumulated counts as ONE batch INSERT. Returns rows written.

    On failure the snapshot is merged back so the next flush retries —
    counts are never silently dropped (until process exit)."""
    if not (_counts or _guard_counts) or not sb.sb_enabled():
        return 0
    snapshot = dict(_counts)
    _counts.clear()
    guard_snapshot = dict(_guard_counts)
    _guard_counts.clear()
    rows = [
        {"day": day, "tool_name": tool, "user_agent": ua, "state": kind,
         "network": "", "n": n}
        for (day, tool, ua, kind), n in snapshot.items()
    ] + [
        {"day": day, "tool_name": GUARD_TOOL, "user_agent": ua,
         "state": GUARD_KIND, "network": caller, "n": n}
        for (day, ua, caller), n in guard_snapshot.items()
    ]
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs_daily_rollup",
                headers={**sb.sb_headers(), "Prefer": "return=minimal"},
                json=rows,
            )
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"HTTP {resp.status_code} {resp.text[:200]}")
        return len(rows)
    except Exception as e:
        logger.warning(
            f"probe rollup flush failed ({e}) — re-queuing {len(rows)} keys"
        )
        for key, n in snapshot.items():
            _counts[key] += n
        for key, n in guard_snapshot.items():
            _guard_counts[key] += n
        return 0


def _rollup_due(last_flush: float, now: float) -> bool:
    """Pure: has ROLLUP_FLUSH_INTERVAL_SECONDS elapsed since the last
    rollup flush? (Failed flushes re-queue and retry on the next due tick.)"""
    return now - last_flush >= ROLLUP_FLUSH_INTERVAL_SECONDS


async def flush_loop() -> None:
    """Background flusher — register in main.py's lifespan.

    Ticks every FLUSH_INTERVAL_SECONDS; the rollup INSERT runs only when
    ROLLUP_FLUSH_INTERVAL_SECONDS has elapsed, provider_map every tick."""
    import time as _time
    last_rollup_flush = _time.monotonic()
    while True:
        await asyncio.sleep(FLUSH_INTERVAL_SECONDS)
        now = _time.monotonic()
        if _rollup_due(last_rollup_flush, now):
            last_rollup_flush = now
            try:
                n = await flush()
                if n:
                    logger.info(f"[ROLLUP] flushed {n} probe-count rows")
            except Exception as e:  # pragma: no cover
                logger.error(f"probe rollup loop error: {e}")
        # Provider rows discovered by verified_route since the last window:
        # same batch vehicle, same one-write-per-window rule.
        try:
            from gateway.services import provider_map
            await provider_map.flush()
        except Exception as e:  # pragma: no cover
            logger.error(f"provider_map flush error: {e}")
        try:
            from gateway.services import route_picks
            await route_picks.flush()
        except Exception as e:  # pragma: no cover
            logger.error(f"route_picks flush error: {e}")
