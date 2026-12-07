"""
route_picks.py — hold the pick of each paid verified_route call until the next
batch flush, so the prober can pay the providers buyers were actually sent to.

Same vehicle as provider_map: nothing is written from the request; the rollup
loop inserts what is held. Bounded, and a pick is kept without its payer.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from gateway.services import supabase as sb

logger = logging.getLogger(__name__)

_MAX_PENDING = 500
_PICK_FIELDS = ("name", "pay_to", "price_usd", "network", "input_spec", "output_keys")
_pending: list[dict] = []


def remember(need: str, rec: dict | None) -> bool:
    """Hold one recommendation. Never raises."""
    try:
        if not rec or not rec.get("url") or len(_pending) >= _MAX_PENDING:
            return False
        pick = {k: rec[k] for k in _PICK_FIELDS if rec.get(k) is not None}
        accepts = (rec.get("ready_to_pay") or {}).get("accepts")
        if accepts:
            pick["accepts"] = accepts
        _pending.append({
            "created_at": datetime.now(timezone.utc).isoformat(),
            "need": (need or "")[:200], "url": rec["url"], "pick": pick,
        })
        return True
    except Exception:  # pragma: no cover — telemetry must never break a paid call
        return False


def pending() -> list[dict]:
    return list(_pending)


async def flush() -> int:
    """One insert of everything held; on failure the rows are put back."""
    if not _pending or not sb.sb_enabled():
        return 0
    snapshot = list(_pending)
    _pending.clear()
    if not await sb.insert_route_picks(snapshot):
        _pending[:0] = snapshot[:_MAX_PENDING]
        return 0
    logger.info(f"[ROUTE_PICKS] flushed {len(snapshot)} pick(s)")
    return len(snapshot)


async def recent(days: int = 7) -> list[dict]:
    """Stored and held picks from the last `days`, newest first, one per URL."""
    rows = pending()[::-1] + await sb.fetch_route_picks(days)
    seen, out = set(), []
    for r in rows:
        if r.get("url") and r["url"] not in seen:
            seen.add(r["url"])
            out.append({"url": r["url"], "need": r.get("need") or "",
                        "created_at": r.get("created_at"), **(r.get("pick") or {})})
    return out
