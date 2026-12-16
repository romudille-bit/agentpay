"""
services/supabase.py — Supabase REST helpers.

Wraps the Supabase REST API in raw httpx — works with the sb_secret_ key
format that the supabase-py SDK can't handle.

This is the home of the gateway's persisted state. Functions are grouped:

    Replay protection
        record_payment_id, is_payment_id_consumed
        record_tx_hash,    is_tx_hash_consumed
    Pending challenges
    Faucet IP cooldown
    payment_logs lifecycle
    Refund worker
    Flagship runs, ledger verification, prober tables, tool registry

Supabase is the primary store for replay protection and payment_logs;
pending challenges and the faucet cooldown are mirrored here alongside
the in-memory structures that remain primary for them.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from gateway.config import settings

logger = logging.getLogger(__name__)


# Standard timeouts. Reads are short (we want to fail fast and let in-memory
# take over); writes are slightly longer (they're fire-and-forget anyway, but
# we want to give Supabase a fair shot).
_READ_TIMEOUT  = 3.0
_WRITE_TIMEOUT = 5.0
# Delay before the single retry of the pending-challenge mirror write; short
# enough that the fire-and-forget task stays well inside the 120s challenge TTL.
_CHALLENGE_RETRY_DELAY = 0.5


def sb_headers() -> dict:
    """Headers for Supabase REST API calls."""
    return {
        "apikey":        settings.SUPABASE_KEY,
        "Authorization": f"Bearer {settings.SUPABASE_KEY}",
        "Content-Type":  "application/json",
        "Prefer":        "return=minimal",
    }


def sb_enabled() -> bool:
    return bool(settings.SUPABASE_URL and settings.SUPABASE_KEY)


# payment_logs is written in two steps rather than as a single insert at the
# end of a call:
#   1. insert_pending_payment_log() at 402-issue time → state='pending' row
#   2. update_payment_log_state() at each lifecycle transition (verified,
#      split_done, payment_done, rejected, abandoned, refund_pending)
# See routes/tools.py:call_tool for the integration site.


# ─────────────────────────────────────────────────────────────────────────────
# Replay protection
# ─────────────────────────────────────────────────────────────────────────────
#
# Two tables, both insert-only:
#   replay_payment_ids — UUID side. PK is payment_id alone.
#   replay_tx_hashes   — hash side. Composite PK on (tx_hash, network) so
#                        a Stellar testnet hash can't collide with a Base
#                        mainnet hash.
#
# Behaviour conventions for this group (fail closed):
#   record_*()  — tri-state:
#                   True  — newly recorded (payment may proceed)
#                   False — row already exists (HTTP 409 → replay, reject)
#                   None  — infra error (network, 5xx, broken table/RLS).
#                 Supabase is the primary replay store: the in-memory sets
#                 are wiped on every restart, so proceeding on an
#                 infrastructure error would make a pre-restart payment
#                 replayable during any Supabase outage. Callers treat None
#                 as "consume not confirmed" and reject without accusing
#                 replay (the client may retry the same proof).
#   is_*_consumed() — pre-checks only: True if row exists, False otherwise
#                 (including on error, logged). They are advisory — the
#                 authoritative, fail-closed gate is the record_*() insert
#                 (PK/composite-PK 409), which every consume path awaits.


# Sustained-failure escalation. A single blip is a warning; a broken table or
# RLS misconfiguration is silent loss of replay protection and is logged at
# critical. The counter is shared by both record_* helpers and resets on any
# success.
_replay_store_consecutive_failures = 0
_REPLAY_STORE_ALERT_THRESHOLD = 3


def _replay_store_failed(what: str, detail: str) -> None:
    global _replay_store_consecutive_failures
    _replay_store_consecutive_failures += 1
    n = _replay_store_consecutive_failures
    logger.error(f"{what} Supabase failure ({detail}) — consume NOT confirmed")
    if n >= _REPLAY_STORE_ALERT_THRESHOLD:
        logger.critical(
            f"[ALERT] durable replay store failing ({n} consecutive failures) — "
            f"paid consumes are being rejected fail-closed; check Supabase "
            f"availability / replay_* table RLS"
        )


def _replay_store_ok() -> None:
    global _replay_store_consecutive_failures
    _replay_store_consecutive_failures = 0


async def record_payment_id(payment_id: str) -> bool | None:
    """Insert payment_id into replay_payment_ids.

    Returns:
        True  — newly recorded
        False — already consumed (HTTP 409 conflict) → replay, reject
        None  — infra error: consume not confirmed (fail closed).
                Callers must reject without fulfilling, with a retryable
                reason (not a replay accusation).
        (sb disabled → True: single-process in-memory dedupe is authoritative)
    """
    if not sb_enabled():
        return True
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.post(
                f"{settings.SUPABASE_URL}/rest/v1/replay_payment_ids",
                headers=sb_headers(),
                json={"payment_id": payment_id},
            )
        if resp.status_code == 409:
            _replay_store_ok()
            return False  # already consumed
        if resp.status_code not in (200, 201):
            _replay_store_failed(
                "record_payment_id",
                f"HTTP {resp.status_code} body={resp.text[:200]} payment_id={payment_id}",
            )
            return None
        _replay_store_ok()
        return True
    except Exception as e:
        _replay_store_failed("record_payment_id", f"payment_id={payment_id}: {e}")
        return None


async def unrecord_tx_hash(tx_hash: str, network: str) -> bool:
    """Best-effort compensating DELETE for a half-consumed proof:
    record_tx_hash landed but the paired record_payment_id could not be
    confirmed, so verify_and_fulfill is rolling the consume back to keep the
    client's proof retryable.

    Returns True when the row is gone. On failure logs at critical with the
    identifiers — until the row is removed, this proof will false-positive
    as a replay on retry and needs manual reconciliation.
    """
    if not sb_enabled():
        return True
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.delete(
                f"{settings.SUPABASE_URL}/rest/v1/replay_tx_hashes",
                headers=sb_headers(),
                params={"tx_hash": f"eq.{tx_hash}", "network": f"eq.{network}"},
            )
        if resp.status_code in (200, 204):
            return True
        logger.critical(
            f"[ALERT] unrecord_tx_hash failed: HTTP {resp.status_code} "
            f"tx_hash={tx_hash[:16]}... network={network} — half-consumed proof "
            f"will reject as replay until this row is deleted manually"
        )
        return False
    except Exception as e:
        logger.critical(
            f"[ALERT] unrecord_tx_hash failed: {e} tx_hash={tx_hash[:16]}... "
            f"network={network} — half-consumed proof will reject as replay "
            f"until this row is deleted manually"
        )
        return False


async def is_payment_id_consumed(payment_id: str) -> bool:
    """Returns True if payment_id is already in replay_payment_ids.

    Advisory pre-check; the record_* insert is the authoritative gate.
    """
    if not sb_enabled():
        return False
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/replay_payment_ids",
                headers=sb_headers(),
                params={"payment_id": f"eq.{payment_id}", "select": "payment_id"},
            )
        if resp.status_code != 200:
            logger.error(
                f"is_payment_id_consumed Supabase error: HTTP {resp.status_code}"
            )
            return False
        return len(resp.json()) > 0
    except Exception as e:
        logger.error(f"is_payment_id_consumed failure (payment_id={payment_id}): {e}")
        return False


async def record_tx_hash(tx_hash: str, network: str) -> bool | None:
    """Insert (tx_hash, network) into replay_tx_hashes.

    network is one of 'stellar-mainnet', 'stellar-testnet', 'base-mainnet',
    'base-sepolia', 'stacks-mainnet', 'stacks-testnet'. Composite PK means the same hash can
    exist across networks (extremely unlikely, but defensive).

    Returns:
        True  — newly recorded
        False — already consumed (HTTP 409 conflict) → replay, reject
        None  — infra error: consume not confirmed (fail closed).
                Callers must reject without fulfilling, with a retryable
                reason (not a replay accusation).
        (sb disabled → True: single-process in-memory dedupe is authoritative)
    """
    if not sb_enabled():
        return True
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.post(
                f"{settings.SUPABASE_URL}/rest/v1/replay_tx_hashes",
                headers=sb_headers(),
                json={"tx_hash": tx_hash, "network": network},
            )
        if resp.status_code == 409:
            _replay_store_ok()
            return False
        if resp.status_code not in (200, 201):
            _replay_store_failed(
                "record_tx_hash",
                f"HTTP {resp.status_code} body={resp.text[:200]} "
                f"tx_hash={tx_hash[:16]}... network={network}",
            )
            return None
        _replay_store_ok()
        return True
    except Exception as e:
        _replay_store_failed(
            "record_tx_hash", f"tx_hash={tx_hash[:16]}..., network={network}: {e}"
        )
        return None


async def is_tx_hash_consumed(tx_hash: str, network: str) -> bool:
    """Returns True if (tx_hash, network) is already in replay_tx_hashes.

    Advisory pre-check; the record_* insert is the authoritative gate.
    """
    if not sb_enabled():
        return False
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/replay_tx_hashes",
                headers=sb_headers(),
                params={
                    "tx_hash": f"eq.{tx_hash}",
                    "network": f"eq.{network}",
                    "select": "tx_hash",
                },
            )
        if resp.status_code != 200:
            logger.error(
                f"is_tx_hash_consumed Supabase error: HTTP {resp.status_code}"
            )
            return False
        return len(resp.json()) > 0
    except Exception as e:
        logger.error(
            f"is_tx_hash_consumed failure "
            f"(tx_hash={tx_hash[:16]}..., network={network}): {e}"
        )
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Pending challenges
# ─────────────────────────────────────────────────────────────────────────────
#
# Mirrors the in-memory _pending_challenges dict in gateway/x402.py. The
# dataclass PaymentChallenge stores expires_at as a Unix float; the table
# stores it as timestamptz. _to_iso() handles the conversion.
#
# Behaviour conventions:
#   store_pending_challenge() — INSERT new row. On error, log + swallow
#       (the in-memory dict is primary).
#   get_pending_challenge() — SELECT WHERE expires_at > now(). Returns
#       None if not found, expired, or on error.
#   delete_pending_challenge() — DELETE by payment_id. Idempotent (no-op
#       on missing row).
#   cleanup_expired_challenges() — DELETE rows where expires_at < now() -
#       interval '1 hour'. Returns count of deleted rows.


def _unix_to_iso(unix_ts: float) -> str:
    """Convert Unix float timestamp → ISO 8601 with timezone for Postgres."""
    return datetime.fromtimestamp(unix_ts, tz=timezone.utc).isoformat()


async def store_pending_challenge(
    payment_id: str,
    tool_name: str,
    amount_usdc: str,
    gateway_address: str,
    developer_address: str,
    expires_at: float,
    request_data: dict,
    stacks_sats: Optional[int] = None,
    stacks_rate: Optional[str] = None,
    stacks_ustx: Optional[int] = None,
    stx_usd_rate: Optional[str] = None,
) -> None:
    """INSERT into pending_challenges. Fire-and-forget, with one retry.

    Single-attempt writes occasionally time out. The in-memory dict in
    gateway/x402.py stays primary, so a lost mirror only matters if the
    worker restarts inside the challenge TTL; one cheap retry covers most
    of those cases, and the final-failure log is a warning that states the
    actual blast radius.
    """
    if not sb_enabled():
        return
    body = {
        "payment_id":        payment_id,
        "tool_name":         tool_name,
        "amount_usdc":       amount_usdc,
        "gateway_address":   gateway_address,
        # Pass NULL (not empty string) so the column is genuinely
        # null in the DB for AgentPay-owned tools.
        "developer_address": developer_address or None,
        "request_data":      request_data,
        "expires_at":        _unix_to_iso(expires_at),
    }
    # Only sent when a Stacks quote exists (migration
    # db/migrations/pending_challenges_stacks_quote.sql adds the columns).
    if stacks_sats is not None:
        body["stacks_sats"] = int(stacks_sats)
        body["stacks_rate"] = stacks_rate
    if stacks_ustx is not None:   # pending_challenges_stx_quote.sql
        body["stacks_ustx"] = int(stacks_ustx)
        body["stx_usd_rate"] = stx_usd_rate
    last_err = ""
    for attempt in (1, 2):
        try:
            async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
                resp = await client.post(
                    f"{settings.SUPABASE_URL}/rest/v1/pending_challenges",
                    headers=sb_headers(),
                    json=body,
                )
            if resp.status_code in (200, 201):
                if attempt > 1:
                    logger.info(
                        f"store_pending_challenge succeeded on retry "
                        f"(payment_id={payment_id})"
                    )
                return
            if resp.status_code == 409:
                # Duplicate key: the first attempt actually landed and only
                # its response was lost. The mirror exists — success.
                return
            last_err = (
                f"HTTP {resp.status_code} body={resp.text[:200]}"
            )
        except Exception as e:
            last_err = repr(e)
        if attempt == 1:
            await asyncio.sleep(_CHALLENGE_RETRY_DELAY)
    logger.warning(
        f"store_pending_challenge failed after 2 attempts "
        f"(payment_id={payment_id}): {last_err} — challenge remains "
        f"settleable in-memory on this worker; durable mirror lost "
        f"(matters only across a worker restart within the challenge TTL)"
    )


async def get_pending_challenge(payment_id: str) -> Optional[dict]:
    """SELECT a non-expired challenge by payment_id.

    Returns the row as a dict, or None if not found / expired / on error.
    """
    if not sb_enabled():
        return None
    try:
        # ISO 8601 of "now" for the expires_at filter
        now_iso = datetime.now(tz=timezone.utc).isoformat()
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/pending_challenges",
                headers=sb_headers(),
                params={
                    "payment_id":  f"eq.{payment_id}",
                    "expires_at":  f"gt.{now_iso}",
                    "select":      "*",
                },
            )
        if resp.status_code != 200:
            logger.error(
                f"get_pending_challenge Supabase error: HTTP {resp.status_code}"
            )
            return None
        rows = resp.json()
        return rows[0] if rows else None
    except Exception as e:
        logger.error(f"get_pending_challenge failure (payment_id={payment_id}): {e}")
        return None


async def delete_pending_challenge(payment_id: str) -> None:
    """DELETE a challenge row by payment_id. Idempotent."""
    if not sb_enabled():
        return
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.delete(
                f"{settings.SUPABASE_URL}/rest/v1/pending_challenges",
                headers=sb_headers(),
                params={"payment_id": f"eq.{payment_id}"},
            )
        if resp.status_code not in (200, 204):
            logger.error(
                f"delete_pending_challenge error: HTTP {resp.status_code}"
            )
    except Exception as e:
        logger.error(
            f"delete_pending_challenge failure (payment_id={payment_id}): {e}"
        )


def _count_from_content_range(resp) -> int:
    """Parse the affected-row count from a PostgREST Content-Range header
    (e.g. '*/1234' or '0-19/1234') on a count=exact request — so a sweep
    doesn't have to echo (and JSON-decode) every affected row just to count
    them. Returns 0 when the header is absent/unparseable."""
    cr = resp.headers.get("content-range") or resp.headers.get("Content-Range")
    if not cr or "/" not in cr:
        return 0
    total = cr.rsplit("/", 1)[-1].strip()
    try:
        return int(total)
    except ValueError:
        return 0


async def cleanup_expired_challenges() -> int:
    """DELETE rows where expires_at < now() - interval '1 hour'.

    Returns the number of rows deleted (or 0 on error / Supabase disabled).
    """
    if not sb_enabled():
        return 0
    try:
        # 1 hour ago in ISO 8601
        from datetime import timedelta
        cutoff = (datetime.now(tz=timezone.utc) - timedelta(hours=1)).isoformat()
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.delete(
                f"{settings.SUPABASE_URL}/rest/v1/pending_challenges",
                # Count via the Content-Range header (count=exact) with
                # return=minimal — no body echo, so a big backlog after downtime
                # can't return tens of thousands of rows just to be counted.
                headers={**sb_headers(),
                         "Prefer": "return=minimal,count=exact"},
                params={"expires_at": f"lt.{cutoff}"},
            )
        if resp.status_code not in (200, 204):
            logger.error(
                f"cleanup_expired_challenges error: HTTP {resp.status_code}"
            )
            return 0
        return _count_from_content_range(resp)
    except Exception as e:
        logger.error(f"cleanup_expired_challenges failure: {e}")
        return 0


# ─────────────────────────────────────────────────────────────────────────────
# Faucet IP cooldown
# ─────────────────────────────────────────────────────────────────────────────
#
# Replaces the in-memory _FAUCET_IP_LOG dict in routes/faucet.py. Two
# functions:
#
#   faucet_ip_seen_recently() — read with a cooldown filter. Returns True
#       if the IP requested a faucet wallet within the cooldown window;
#       enforces the per-IP rate limit.
#   record_faucet_ip() — UPSERT. Either inserts a new row or updates
#       last_used to now() if the IP exists. Uses Postgres ON CONFLICT
#       via the Supabase upsert preference.
#
# The faucet only runs on testnet, so this table only ever sees testnet
# traffic. The IP column type is `inet` — Supabase accepts plain strings.


async def faucet_ip_seen_recently(ip: str, cooldown_seconds: int) -> bool:
    """Returns True if `ip` requested a faucet wallet within the last
    `cooldown_seconds`. False if not, or on Supabase error.
    """
    if not sb_enabled():
        return False
    try:
        from datetime import timedelta
        cutoff = (
            datetime.now(tz=timezone.utc) - timedelta(seconds=cooldown_seconds)
        ).isoformat()
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/faucet_ip_log",
                headers=sb_headers(),
                params={
                    "ip":         f"eq.{ip}",
                    "last_used":  f"gt.{cutoff}",
                    "select":     "ip",
                },
            )
        if resp.status_code != 200:
            logger.error(
                f"faucet_ip_seen_recently Supabase error: HTTP {resp.status_code}"
            )
            return False
        return len(resp.json()) > 0
    except Exception as e:
        logger.error(f"faucet_ip_seen_recently failure (ip={ip}): {e}")
        return False


async def record_faucet_ip(ip: str) -> None:
    """UPSERT — insert (ip, now()) or update last_used = now() if row exists.

    Supabase REST upsert: POST with `Prefer: resolution=merge-duplicates`
    handles the ON CONFLICT path natively.
    """
    if not sb_enabled():
        return
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.post(
                f"{settings.SUPABASE_URL}/rest/v1/faucet_ip_log",
                # merge-duplicates triggers Postgres ON CONFLICT (ip) DO UPDATE
                headers={
                    **sb_headers(),
                    "Prefer": "return=minimal,resolution=merge-duplicates",
                },
                json={
                    "ip":        ip,
                    "last_used": datetime.now(tz=timezone.utc).isoformat(),
                },
            )
        if resp.status_code not in (200, 201, 204):
            logger.error(
                f"record_faucet_ip Supabase error: HTTP {resp.status_code} "
                f"body={resp.text[:200]} (ip={ip})"
            )
    except Exception as e:
        logger.error(f"record_faucet_ip failure (ip={ip}): {e}")


# ─────────────────────────────────────────────────────────────────────────────
# payment_logs lifecycle
# ─────────────────────────────────────────────────────────────────────────────
#
# Insert + update primitives for the payment_logs state machine; the route
# handler in routes/tools.py drives the transitions.
#
#   insert_pending_payment_log() — INSERT row with state='pending'. Returns
#       the newly inserted id (used by callers to locate the row for
#       subsequent state updates).
#   update_payment_log_state() — UPDATE state + arbitrary fields by
#       payment_id. The set_updated_at_payment_logs trigger handles
#       updated_at automatically.
#
# State machine:
#   pending → verified → split_done → payment_done       (happy path)
#   pending → abandoned                                   (TTL expired)
#   pending → rejected                                    (replay/forged)
#   verified → refund_pending → refund_done|refund_failed (refund worker)


async def insert_pending_payment_log(
    payment_id: str,
    tool_name: str,
    network: str,
    amount_usdc: str,
    *,
    state: str = "pending",
    agent_address: Optional[str] = None,
    tx_hash: Optional[str] = None,
    developer_address: Optional[str] = None,
    gateway_fee_usdc: Optional[str] = None,
    client_ip: Optional[str] = None,
    user_agent: Optional[str] = None,
    parameters: Optional[dict] = None,
    error_reason: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Optional[int]:
    """INSERT a new payment_logs row.

    Required: payment_id, tool_name, network, amount_usdc.
    All other fields are optional at insert time.

    `state` defaults to 'pending' — the normal pre-402 case for Stellar
    where agent_address and tx_hash aren't known yet. Also used
    state='payment_done' to insert a complete row in one round trip for
    the Base success path, where the original UUID-keyed pending row is
    stranded (x402-v2 doesn't carry payment_id back through
    PAYMENT-SIGNATURE) and we have to write a second row keyed on
    tx_hash anyway.

    Returns the newly-inserted id (for the caller to remember and use in
    subsequent updates), or None on error / Supabase disabled. Error
    path doesn't raise so callers can decide whether to fail-closed
    or continue — routes/tools.py's pre-402 hook fails closed with 503.
    """
    if not sb_enabled():
        return None
    payload = {
        "payment_id":   payment_id,
        "tool_name":    tool_name,
        "network":      network,
        "amount_usdc":  amount_usdc,
        "state":        state,
        # Legacy `status` column kept populated for backward compat.
        # Mirrors the state machine values so analytics queries on the
        # old column still surface useful data.
        "status":       state,
    }
    # Only include optional fields if non-None. Avoids overwriting Supabase
    # column defaults with explicit nulls.
    for key, val in {
        "agent_address":     agent_address,
        "tx_hash":           tx_hash,
        "developer_address": developer_address,
        "gateway_fee_usdc":  gateway_fee_usdc,
        "client_ip":         client_ip,
        "user_agent":        user_agent,
        # Rejected attempts are inserted complete (no pending row exists
        # to PATCH), so the reason rides the insert.
        "error_reason":      error_reason,
        "session_id":        session_id,
    }.items():
        if val is not None:
            payload[key] = val
    # Buyer-observability: the request params of the paid call (which symbols
    # pre_trade_check screens, which needs verified_route vets). Private table;
    # every public read (/ledger, /scores.json own_tools) uses an explicit
    # column select, so this column cannot leak. Size-capped so a caller
    # can't bloat rows: oversized params are recorded as a marker, not dropped
    # silently. Migration: db/migrations/payment_logs_parameters.sql — until
    # it is applied, the 400-retry below degrades to the old shape.
    if parameters is not None:
        try:
            blob = json.dumps(parameters, default=str)
            payload["parameters"] = (parameters if len(blob) <= 2048
                                     else {"_truncated": True, "_bytes": len(blob)})
        except (TypeError, ValueError):
            payload["parameters"] = {"_unserializable": True}

    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.post(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                # return=representation gives us back the inserted row so
                # we can grab the auto-generated id.
                headers={**sb_headers(), "Prefer": "return=representation"},
                json=payload,
            )
            if (resp.status_code == 400 and "parameters" in payload
                    and "parameters" in resp.text):
                # Migration not applied yet — a missing column degrades to the
                # pre-observability shape rather than blocking the row (the
                # pre-402 caller fails closed on None, so a schema gap must
                # not turn into refused challenges).
                logger.warning("insert_pending_payment_log: parameters column "
                               "missing (apply payment_logs_parameters.sql) — "
                               "retrying without it")
                payload.pop("parameters")
                resp = await client.post(
                    f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                    headers={**sb_headers(), "Prefer": "return=representation"},
                    json=payload,
                )
        if resp.status_code not in (200, 201):
            logger.error(
                f"insert_pending_payment_log error: HTTP {resp.status_code} "
                f"body={resp.text[:200]} (payment_id={payment_id})"
            )
            return None
        rows = resp.json()
        if not rows:
            logger.error(
                f"insert_pending_payment_log: empty response for {payment_id}"
            )
            return None
        return rows[0].get("id")
    except Exception as e:
        logger.error(
            f"insert_pending_payment_log failure (payment_id={payment_id}): {e}"
        )
        return None


async def get_payment_log(payment_id: str, columns: str = "payment_id,state,tx_hash,tool_name,network,amount_usdc,agent_address,error_reason") -> Optional[dict]:
    """SELECT one payment_logs row by payment_id (newest if several).
    None when disabled, missing, or on error."""
    if not sb_enabled():
        return None
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers=sb_headers(),
                params={"payment_id": f"eq.{payment_id}", "select": columns,
                        "order": "id.desc", "limit": "1"},
            )
        if resp.status_code != 200:
            logger.error(f"get_payment_log Supabase error: HTTP {resp.status_code}")
            return None
        rows = resp.json()
        return rows[0] if rows else None
    except Exception as e:
        logger.error(f"get_payment_log failure (payment_id={payment_id}): {e}")
        return None


async def update_payment_log_state(
    payment_id: str,
    state: str,
    *,
    expected_state: Optional[str | tuple[str, ...] | list[str]] = None,
    clear_fields: Optional[list[str]] = None,
    **fields,
) -> Optional[int]:
    """UPDATE payment_logs SET state = $1, [**fields] WHERE payment_id = $2.

    The set_updated_at_payment_logs trigger handles updated_at automatically.
    Common fields callers will pass:
        agent_address, tx_hash    — when the payment header arrives
        gateway_fee_usdc          — when the split fires
        refund_tx_hash            — when refund settles
        error_reason              — on failures
        client_ip, user_agent     — populate late if they weren't at insert time

    expected_state: optional WHERE filter — a single state or a
    tuple/list of acceptable states. When provided, the PATCH only
    lands if the row's current state matches. This guards against the
    race where a fire-and-forget intermediate PATCH (e.g. 'verified')
    arrives after the awaited terminal PATCH ('payment_done') and
    overwrites it. With expected_state='pending' on the 'verified'
    PATCH, the racing-late case becomes a silent no-op (WHERE doesn't
    match) instead of corrupting the row. The 'rejected' PATCH is keyed
    on a header-supplied payment id, so it passes ('pending', 'verified')
    — otherwise anyone replaying a known pid with a garbage tx_hash could
    flip a terminal payment_done row to rejected with attacker-chosen
    error_reason, corrupting the conversion KPIs.

    clear_fields: columns to explicitly set to SQL NULL. The **fields path
    skips None so a caller can't accidentally null a column, but sometimes
    clearing is the intent — e.g. a refund that failed several times then
    succeeded must drop its stale error_reason. Listing a column here
    writes JSON null for it. `fields` wins if a name appears in both.

    Idempotent — calling with the same (payment_id, state) twice is safe.

    Returns the number of rows the PATCH matched. Unpaid 402s do not
    pre-insert a pending row, so a rejection PATCH can legitimately match
    nothing — the caller then inserts a complete 'rejected' row instead.
    None = Supabase disabled or the write errored (unknown outcome —
    callers should not insert on None, or a transient blip could produce
    duplicate rows).
    """
    if not sb_enabled():
        return None
    payload = {"state": state}
    for key in (clear_fields or []):
        payload[key] = None            # explicit JSON null → SQL NULL
    for key, val in fields.items():
        # Skip None values so the caller can't accidentally null a column
        # by passing field=None (use clear_fields for intentional nulling).
        if val is not None:
            payload[key] = val

    params = {"payment_id": f"eq.{payment_id}"}
    if expected_state is not None:
        if isinstance(expected_state, (tuple, list, set)):
            params["state"] = f"in.({','.join(expected_state)})"
        else:
            params["state"] = f"eq.{expected_state}"

    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.patch(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                # return=representation so we can report how many rows the
                # PATCH matched (0 is a meaningful answer — see docstring).
                headers={**sb_headers(), "Prefer": "return=representation"},
                params=params,
                json=payload,
            )
        if resp.status_code not in (200, 204):
            logger.error(
                f"update_payment_log_state error: HTTP {resp.status_code} "
                f"body={resp.text[:200]} (payment_id={payment_id}, state={state})"
            )
            return None
        if resp.status_code == 204:
            return None  # representation not honored — matched count unknown
        try:
            return len(resp.json())
        except Exception:
            return None
    except Exception as e:
        logger.error(
            f"update_payment_log_state failure "
            f"(payment_id={payment_id}, state={state}): {e}"
        )
        return None


async def mark_split_failed(payment_id: str, reason: str) -> None:
    """Durably flag a payment whose revenue split could not be settled.

    split_payment() runs concurrently with (and usually finishes after) the
    route's terminal 'payment_done' PATCH, so this must not touch the `state`
    column — clobbering 'payment_done' would corrupt the funnel analytics and
    could be re-read as a non-terminal row. Instead it stamps `error_reason`
    only, leaving `state` untouched. A permanently-failed split is then
    reconcilable with:

        SELECT payment_id, developer_address, amount_usdc
          FROM payment_logs
         WHERE error_reason LIKE 'split_failed:%';

    No expected_state guard (unlike the refund helpers) precisely because we
    want this to land on whatever terminal state the row already holds. The
    error_reason column is otherwise unused on the happy path (it's only set
    on the tool-failure/refund branches, which are mutually exclusive with a
    successful paid call that owes a split). Best-effort: a failure to record
    the marker is logged but never raised — the caller is already in a
    degraded path.
    """
    if not sb_enabled():
        return
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.patch(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers=sb_headers(),
                params={"payment_id": f"eq.{payment_id}"},
                json={"error_reason": f"split_failed: {reason}"[:300]},
            )
        if resp.status_code not in (200, 204):
            logger.error(
                f"mark_split_failed error: HTTP {resp.status_code} "
                f"body={resp.text[:200]} (payment_id={payment_id})"
            )
    except Exception as e:
        logger.error(f"mark_split_failed failure (payment_id={payment_id}): {e}")


# Abandoned-pending sweep window. A pending payment_logs row is considered
# abandoned if it's been sitting in `pending` for longer than this without
# ever transitioning to `verified`.
#
# 5 min is chosen to be 2.5× the 2-min payment_challenge TTL, so a slow
# agent that pays right at the TTL boundary doesn't get its row swept
# before verify completes.
_ABANDONED_AFTER_SECONDS = 5 * 60


def _pgrst_filter_safe(value: str) -> bool:
    """True if `value` is safe to drop into a PostgREST `eq.` filter
    verbatim — i.e. contains no PostgREST-reserved characters (comma, parens,
    or a double quote). Values that fail this are dropped by callers rather
    than risking a malformed filter."""
    return not any(c in value for c in ',()"')


async def correlate_pending_challenge(
    tool_name: str,
    client_ip: Optional[str],
    user_agent: Optional[str],
    tx_hash: str,
) -> Optional[str]:
    """Best-effort: link a Base/free-v2 settle back to the 402 that prompted it.

    x402-v2 does not echo the gateway's UUID back through PAYMENT-SIGNATURE,
    so a Base settle is keyed on tx_hash and writes a second row; the
    original UUID-keyed pending row is never touched and the sweep marks it
    'abandoned'. Without correlation every success mints a phantom
    abandonment, and `conversion = payment_done / (payment_done + abandoned)`
    is systematically wrong with the error scaling with success (at a true
    50% conversion the query reports 33%).

    Correlation is heuristic and best-effort. There is no shared key, so
    the most recent still-pending row is matched on (tool_name, client_ip,
    user_agent) inside the sweep window. Caveats:
      * client_ip is a weak discriminator — the hosting edge puts most
        traffic behind CGNAT addresses. It is kept as a weak filter, not
        an identity.
      * UA is not unique either: many distinct clients share bare 'node'.
      * So under concurrency this can attribute a settle to the wrong
        client's challenge. That is acceptable only because this column is
        analytics, never money: nothing about verification, replay, or the
        split reads it.

    Failure degrades to the uncorrelated behaviour (row → 'abandoned' via
    the sweep), so this is safe to run fire-and-forget off the hot path.

    Returns the correlated payment_id, or None if nothing matched.
    """
    if not sb_enabled():
        return None
    try:
        from datetime import timedelta
        since = (
            datetime.now(tz=timezone.utc) - timedelta(seconds=_ABANDONED_AFTER_SECONDS)
        ).isoformat()
        params = {
            "select":     "payment_id",
            "state":      "eq.pending",
            "tool_name":  f"eq.{tool_name}",
            "created_at": f"gte.{since}",
            "order":      "created_at.desc",
            "limit":      "1",
        }
        # Weak filters — only applied when present, so a UA-less client still
        # correlates on (tool_name, window) rather than not at all.
        # The User-Agent is client-controlled and goes into a PostgREST `eq.`
        # filter. `eq.` treats the value literally, but a UA containing
        # PostgREST-reserved chars (,()") is dropped defensively — correlation
        # then degrades to (tool_name, window), which this function already
        # tolerates, rather than risking a malformed filter.
        if client_ip and _pgrst_filter_safe(client_ip):
            params["client_ip"] = f"eq.{client_ip}"
        if user_agent and _pgrst_filter_safe(user_agent):
            params["user_agent"] = f"eq.{user_agent}"

        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers=sb_headers(),
                params=params,
            )
            if resp.status_code != 200:
                logger.warning(
                    f"correlate_pending_challenge lookup: HTTP {resp.status_code} "
                    f"body={resp.text[:120]}"
                )
                return None
            rows = resp.json() or []
            if not rows:
                return None
            pid = rows[0].get("payment_id")
            if not pid:
                return None

            # 'superseded' — the challenge was answered; the outcome lives on
            # the tx-keyed row. Deliberately not 'payment_done': that would
            # double-count successes in the very query this exists to fix.
            # Deliberately not a DELETE either: the row's created_at is the
            # 402-issue time, so keeping it gives time-to-pay for free.
            patch = await client.patch(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers=sb_headers(),
                params={"payment_id": f"eq.{pid}", "state": "eq.pending"},
                json={"state": "superseded", "tx_hash": tx_hash},
            )
            if patch.status_code not in (200, 204):
                logger.warning(
                    f"correlate_pending_challenge patch: HTTP {patch.status_code} "
                    f"body={patch.text[:120]} (payment_id={pid})"
                )
                return None
            logger.info(
                f"[FUNNEL] correlated 402 {str(pid)[:8]}… → settle {str(tx_hash)[:14]}… "
                f"tool={tool_name}"
            )
            return pid
    except Exception as e:
        # Never let analytics break a paid call that already settled on-chain.
        logger.warning(f"correlate_pending_challenge failure (tool={tool_name}): {e}")
        return None


async def sweep_abandoned_pending() -> int:
    """Transition stale pending payment_logs rows to state='abandoned'.

    PATCH payment_logs SET state='abandoned' WHERE state='pending'
    AND created_at < now() - interval '5 minutes'.

    Returns the count of rows transitioned, or 0 on error / Supabase
    disabled. Called from the periodic _abandoned_sweep_loop task in
    main.py:lifespan.

    Unlike cleanup_expired_challenges (which DELETEs from the transient
    pending_challenges lookup table), this PATCHes payment_logs in
    place — the abandoned row stays as a permanent analytics record.
    The conversion-by-tool query relies on counting abandoned vs.
    payment_done rows per tool.

    'abandoned' means a 402 was issued and nothing came back — not "tried
    and failed". A client that answers with a bad payload is 'rejected'
    with an error_reason; a client whose answer settled on Base is
    'superseded' via correlate_pending_challenge. Abandonment is silence,
    not failure.

    Because a Base settle is keyed on tx_hash (x402-v2 doesn't echo the
    UUID), the conversion query excludes 'superseded' from the denominator,
    or it would double-count every success as an abandonment too:

        conversion = payment_done / (payment_done + abandoned)
          -- 'superseded' rows are answered challenges and are excluded.
    """
    if not sb_enabled():
        return 0
    try:
        from datetime import timedelta
        cutoff = (
            datetime.now(tz=timezone.utc) - timedelta(seconds=_ABANDONED_AFTER_SECONDS)
        ).isoformat()
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.patch(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                # Count via Content-Range (count=exact) + return=minimal — a
                # backlog of tens of thousands of stale rows after downtime is
                # counted from a header, not echoed back as a giant JSON body.
                headers={**sb_headers(),
                         "Prefer": "return=minimal,count=exact"},
                params={
                    "state":      "eq.pending",
                    "created_at": f"lt.{cutoff}",
                },
                json={"state": "abandoned"},
            )
        if resp.status_code not in (200, 204):
            logger.error(
                f"sweep_abandoned_pending error: HTTP {resp.status_code} "
                f"body={resp.text[:200]}"
            )
            return 0
        return _count_from_content_range(resp)
    except Exception as e:
        logger.error(f"sweep_abandoned_pending failure: {e}")
        return 0


# ─────────────────────────────────────────────────────────────────────────────
# Refund worker
# ─────────────────────────────────────────────────────────────────────────────
#
# When a paid tool call fails post-verify, routes/tools.py:call_tool sets
# payment_logs.state='refund_pending'. This group exposes the ORM that the
# background _refund_worker_loop in main.py:lifespan uses to drive each
# row through the rest of the lifecycle:
#
#   refund_pending ──send_refund OK──→ refund_done           (terminal happy)
#                  ──send_refund fails (1..4 attempts)──→ refund_pending
#                  ──send_refund fails (5th attempt)────→ refund_failed (terminal)
#
# Retry count is persisted in the refund_attempts column.
# Cap is 5 attempts; at 60s/attempt that's ~5 min of retry window per row.
#
# Behaviour conventions:
#   claim_refund_pending() — read, returns the actual rows so the worker
#       has all fields needed for send_refund (agent_address, amount_usdc,
#       network, payment_id). Filtered to refund_attempts < cap so the
#       failed-out rows don't get re-tried.
#   increment_refund_attempt() — write, atomic increment of the counter
#       using Postgres-side arithmetic via PostgREST.
#   mark_refund_done() — write, terminal state transition with the refund
#       tx_hash. State-guarded against double-write.
#   mark_refund_failed() — write, terminal state for retry exhaustion.
#       Accepts both 'refund_pending' and 'refund_failed' as expected
#       state so a retry of the terminal write is a no-op rather than
#       a 0-row update that the caller can't distinguish from a bug.

_REFUND_ATTEMPT_CAP = 5


async def claim_refund_pending(limit: int = 20) -> list[dict]:
    """SELECT rows in state='refund_pending' with attempts < cap.

    Returns up to `limit` rows ordered by created_at ASC (oldest first)
    so each pass of the worker makes monotonic progress. Empty list on
    Supabase error / disabled — the worker treats that as "nothing to
    do this tick" and waits for the next sweep.

    No locking. Multi-pod deploys would re-claim the same rows; the
    gateway runs single-pod, and a double-send is a survivable duplicate
    transfer (the agent receives twice — manual reconciliation, but no
    funds lost).
    """
    if not sb_enabled():
        return []
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers=sb_headers(),
                params={
                    "select":          "id,payment_id,agent_address,amount_usdc,network,tool_name,refund_attempts",
                    "state":           "eq.refund_pending",
                    "refund_attempts": f"lt.{_REFUND_ATTEMPT_CAP}",
                    "order":           "created_at.asc",
                    "limit":           str(limit),
                },
            )
        if resp.status_code != 200:
            logger.error(
                f"claim_refund_pending error: HTTP {resp.status_code} "
                f"body={resp.text[:200]}"
            )
            return []
        return resp.json()
    except Exception as e:
        logger.error(f"claim_refund_pending failure: {e}")
        return []


async def sweep_cap_exhausted_refunds() -> int:
    """Terminal-state rows sitting in state='refund_pending' with
    refund_attempts >= cap. They fall outside claim_refund_pending's
    `refund_attempts < cap` filter, so without this sweep they stay pending
    forever, invisible to the worker and to failure analytics. Reachable
    two ways: a worker crash between increment and mark_*, or repeated
    blips that burn attempts without a send.

    PATCHes them to refund_failed with error_reason='cap_exhausted_no_send'.
    Returns the number of rows transitioned (0 on error/disabled).
    """
    if not sb_enabled():
        return 0
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.patch(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers={**sb_headers(), "Prefer": "return=representation"},
                params={
                    "state":           "eq.refund_pending",
                    "refund_attempts": f"gte.{_REFUND_ATTEMPT_CAP}",
                },
                json={"state": "refund_failed",
                      "error_reason": "cap_exhausted_no_send"},
            )
        if resp.status_code != 200:
            logger.error(
                f"sweep_cap_exhausted_refunds error: HTTP {resp.status_code} "
                f"body={resp.text[:200]}"
            )
            return 0
        n = len(resp.json())
        if n:
            logger.warning(
                f"sweep_cap_exhausted_refunds: {n} rows → refund_failed "
                f"(cap reached without a completed send)"
            )
        return n
    except Exception as e:
        logger.error(f"sweep_cap_exhausted_refunds failure: {e}")
        return 0


async def increment_refund_attempt(payment_id: str) -> int | None:
    """PATCH refund_attempts = refund_attempts + 1 (read-modify-write).

    PostgREST doesn't expose SQL-side arithmetic in a PATCH body, so this
    is a read-modify-write: the single-worker invariant means the
    increment is effectively serial. Scaling to multiple workers would
    call for an `inc_refund_attempt` Postgres function exposed via /rpc.

    Called before the on-chain send so a worker crash mid-attempt still
    counts against the cap — bias towards "don't retry forever" over
    "don't waste an attempt".

    Returns:
        int  — the new attempt count, confirmed written.
        None — the increment could not be confirmed (read failed, row
               missing, or write failed). Callers must not send a refund
               on None: defaulting a failed read to current=0 would let a
               single read blip reset refund_attempts and carry the
               worker past the attempt cap — and every attempt is a real
               USDC send.
    """
    if not sb_enabled():
        return None
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            # Read current count — a failed or empty read is a hard stop,
            # never "assume 0".
            r = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers=sb_headers(),
                params={
                    "payment_id": f"eq.{payment_id}",
                    "select":     "refund_attempts",
                },
            )
            if r.status_code != 200 or not r.json():
                logger.error(
                    f"increment_refund_attempt read failed: HTTP {r.status_code} "
                    f"rows={len(r.json()) if r.status_code == 200 else 'n/a'} "
                    f"(payment_id={payment_id}) — attempt NOT authorized"
                )
                return None
            current = int(r.json()[0].get("refund_attempts", 0) or 0)
            resp = await client.patch(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers=sb_headers(),
                params={"payment_id": f"eq.{payment_id}"},
                json={"refund_attempts": current + 1},
            )
        if resp.status_code not in (200, 204):
            logger.error(
                f"increment_refund_attempt write failed: HTTP {resp.status_code} "
                f"body={resp.text[:200]} (payment_id={payment_id}) — attempt NOT authorized"
            )
            return None
        return current + 1
    except Exception as e:
        logger.error(
            f"increment_refund_attempt failure (payment_id={payment_id}): {e} "
            f"— attempt NOT authorized"
        )
        return None


async def claim_refund_sending(payment_id: str) -> bool:
    """Two-phase claim: refund_pending → refund_sending, confirmed.

    The USDC send is authorized only by a confirmed claim: with the row in
    'refund_sending', claim_refund_pending can never re-claim it blind, so a
    send whose terminal PATCH later fails cannot be silently re-sent. Stale
    'refund_sending' rows are resolved by the worker's stale sweep via the
    on-chain memo idempotency check.

    Returns True only when exactly this transition landed (1 row). False on
    any error, or when the row was not in refund_pending — the caller must
    not send on False.
    """
    if not sb_enabled():
        return False
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.patch(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers={**sb_headers(), "Prefer": "return=representation"},
                params={
                    "payment_id": f"eq.{payment_id}",
                    "state":      "eq.refund_pending",
                },
                json={"state": "refund_sending"},
            )
        if resp.status_code != 200:
            logger.error(
                f"claim_refund_sending error: HTTP {resp.status_code} "
                f"body={resp.text[:200]} (payment_id={payment_id})"
            )
            return False
        return len(resp.json()) == 1
    except Exception as e:
        logger.error(f"claim_refund_sending failure (payment_id={payment_id}): {e}")
        return False


async def release_refund_sending(payment_id: str) -> None:
    """After a failed send, put the row back in the retry pool
    (refund_sending → refund_pending; the attempt was already counted).
    Best-effort — if this PATCH fails the row stays in refund_sending and
    the stale sweep resolves it via the on-chain check."""
    await update_payment_log_state(
        payment_id,
        "refund_pending",
        expected_state="refund_sending",
    )


async def list_refund_sending() -> list[dict]:
    """Stale sweep input: every row currently in 'refund_sending'.
    The worker resolves each via the on-chain memo idempotency check —
    at sweep start, any such row is from a crashed/blipped earlier sweep
    (this sweep's claims happen after)."""
    if not sb_enabled():
        return []
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers=sb_headers(),
                params={
                    "state":  "eq.refund_sending",
                    "select": "payment_id,agent_address,amount_usdc,network,refund_attempts",
                },
            )
        if resp.status_code != 200:
            logger.error(f"list_refund_sending error: HTTP {resp.status_code}")
            return []
        return resp.json()
    except Exception as e:
        logger.error(f"list_refund_sending failure: {e}")
        return []


async def mark_refund_done(payment_id: str, refund_tx_hash: str) -> None:
    """Terminal happy-path transition. PATCH state='refund_done',
    refund_tx_hash=$1, guarded to the in-flight states so it doesn't
    overwrite a refund_failed (which would happen if a stale worker
    comes back after the cap was already exhausted).

    The row is in 'refund_sending' when a send just completed (two-phase
    claim); 'refund_pending' is kept in the guard for rows written before
    the two-phase claim existed.

    Clears error_reason (JSON null) — a refund that failed a few times
    then succeeded must not keep a stale failure reason on the
    now-successful row.
    """
    if not sb_enabled():
        return
    payload = {"state": "refund_done", "refund_tx_hash": refund_tx_hash,
               "error_reason": None}
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.patch(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers=sb_headers(),
                params={
                    "payment_id": f"eq.{payment_id}",
                    "state":      "in.(refund_sending,refund_pending)",
                },
                json=payload,
            )
        if resp.status_code not in (200, 204):
            logger.error(
                f"mark_refund_done error: HTTP {resp.status_code} "
                f"body={resp.text[:200]} (payment_id={payment_id})"
            )
    except Exception as e:
        logger.error(f"mark_refund_done failure (payment_id={payment_id}): {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Flagship runs (public ledger reasoning)
# ─────────────────────────────────────────────────────────────────────────────
#
# The flagship analyst agent POSTs a full run summary after each daily run
# (POST /v1/flagship/run). It is stored here so /ledger can render why each call
# happened — the plan estimate, regime read, per-verdict factor breakdown, and
# the spending receipt — not just the on-chain payment_logs rows. One row per run.
#
# Table: flagship_runs (see db/migrate.py FLAGSHIP_RUNS_DDL). JSONB columns hold
# the structured plan/verdicts/receipt/free_intel; run_at is the agent's run
# timestamp (used to merge with the payment_logs-grouped runs on the ledger).
#
# Behaviour: best-effort. A missing table or Supabase blip logs + returns
# False/[] so the ingest endpoint stays a no-op rather than failing the agent.


async def insert_flagship_run(run: dict) -> bool:
    """INSERT one flagship run summary, idempotent on run_at. Returns True on
    success.

    `run` is the agent's posted payload; only known columns are forwarded.

    run_at is the idempotency key. The analyst cron posts once per run, but a
    retried or duplicated POST would otherwise insert a second row and the
    same run would appear twice on /ledger and double-count headline totals.
    The insert is skipped when a row for this run_at already exists
    (first-write-wins), so a retry of the same run is a no-op on the totals
    and returns success.

    Check-then-skip is chosen over delete-then-insert: a delete that
    succeeds before a failing insert would lose an already-stored run,
    whereas check-then-skip has no data-loss window. It keys on the run_at
    column and needs no UNIQUE constraint (a Postgres UNIQUE(run_at) plus
    native upsert would be the tidier long-term form, and would also let a
    corrected re-post replace). Rows with no run_at skip the existence check
    (they can't be idempotency-keyed) and insert as before.
    """
    if not sb_enabled():
        return False
    run_at = run.get("run_at_iso") or run.get("run_at")
    payload = {
        "run_at":     run_at,
        "wallet":     run.get("wallet"),
        "max_spend":  run.get("max_spend"),
        "objective":  run.get("objective") or {},
        "plan":       run.get("plan") or {},
        "regime":     run.get("regime") or "",
        "context":    run.get("context") or "",
        "verdicts":   run.get("verdicts") or {},
        "skipped":    run.get("skipped") or {},
        "findings":   run.get("findings") or {},
        "receipt":    run.get("receipt") or {},
        "free_intel": run.get("free_intel") or {},
        "note":       run.get("note") or "",
    }
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            if run_at:
                # Idempotency guard: if this run_at is already stored, treat the
                # (re-)post as a successful no-op instead of inserting a dup.
                exist = await client.get(
                    f"{settings.SUPABASE_URL}/rest/v1/flagship_runs",
                    headers={**sb_headers(), "Accept": "application/json"},
                    params={"run_at": f"eq.{run_at}", "select": "run_at", "limit": "1"},
                )
                if exist.status_code == 200 and exist.json():
                    logger.info(
                        f"insert_flagship_run: run_at={run_at!r} already stored "
                        f"— idempotent no-op"
                    )
                    return True
                # A failed existence check is non-fatal: fall through and insert
                # (worst case is a possible duplicate, never a lost or blocked
                # run).
            resp = await client.post(
                f"{settings.SUPABASE_URL}/rest/v1/flagship_runs",
                headers=sb_headers(),
                json=payload,
            )
        if resp.status_code not in (200, 201, 204):
            logger.error(
                f"insert_flagship_run error: HTTP {resp.status_code} "
                f"body={resp.text[:200]}"
            )
            return False
        return True
    except Exception as e:
        logger.error(f"insert_flagship_run failure: {e}")
        return False


async def fetch_flagship_runs(limit: int = 200) -> list[dict]:
    """SELECT flagship run summaries, newest first. [] on error/disabled/missing."""
    if not sb_enabled():
        return []
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/flagship_runs",
                headers={**sb_headers(), "Accept": "application/json"},
                params={
                    "select": "run_at,wallet,max_spend,objective,plan,regime,context,"
                              "verdicts,skipped,findings,receipt,free_intel,note",
                    "order":  "run_at.desc",
                    "limit":  str(limit),
                },
            )
        if resp.status_code != 200:
            # 404 = table not created yet; degrade silently to no reasoning.
            if resp.status_code != 404:
                logger.error(f"fetch_flagship_runs error: HTTP {resp.status_code}")
            return []
        return resp.json()
    except Exception as e:
        logger.error(f"fetch_flagship_runs failure: {e}")
        return []


# ─────────────────────────────────────────────────────────────────────────────
# Ledger chain verification — ledger_leg_verifications
# ─────────────────────────────────────────────────────────────────────────────

_LEG_VERIFICATION_COLUMNS = (
    "run_at", "leg_index", "tx_hash", "to_addr", "amount_usdc",
    "wallet", "network", "method", "verified_at",
)


async def fetch_leg_verifications(limit: int = 5000) -> dict[tuple[str, int], dict]:
    """All cached chain-verification rows, keyed on (run_key(run_at),
    leg_index) — the key the verifier and the ledger view both use. {} when
    disabled / table missing / error (the ledger then renders the legs as
    agent_attested)."""
    if not sb_enabled():
        return {}
    from gateway.services.leg_verifier import run_key
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/ledger_leg_verifications",
                headers={**sb_headers(), "Accept": "application/json"},
                params={"select": ",".join(_LEG_VERIFICATION_COLUMNS),
                        "order": "run_at.desc", "limit": str(limit)},
            )
        if resp.status_code != 200:
            if resp.status_code != 404:      # 404 = migration not applied yet
                logger.error(f"fetch_leg_verifications error: HTTP {resp.status_code}")
            return {}
        return {(run_key(r.get("run_at")), int(r.get("leg_index"))): r
                for r in resp.json()}
    except Exception as e:
        logger.error(f"fetch_leg_verifications failure: {e}")
        return {}


async def upsert_leg_verifications(rows: list[dict]) -> bool:
    """UPSERT verification rows on (run_at, leg_index). True on success."""
    if not sb_enabled() or not rows:
        return False
    payload = [{k: r.get(k) for k in _LEG_VERIFICATION_COLUMNS} for r in rows]
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.post(
                f"{settings.SUPABASE_URL}/rest/v1/ledger_leg_verifications",
                headers={**sb_headers(),
                         "Prefer": "resolution=merge-duplicates,return=minimal"},
                params={"on_conflict": "run_at,leg_index"},
                json=payload,
            )
        if resp.status_code not in (200, 201, 204):
            logger.error(f"upsert_leg_verifications error: HTTP {resp.status_code} "
                         f"body={resp.text[:200]}")
            return False
        return True
    except Exception as e:
        logger.error(f"upsert_leg_verifications failure: {e}")
        return False


async def fetch_payto_hints(limit: int = 5000) -> dict[str, str]:
    """{resource_url_lower: pay_to_lower} from the newest service_probes rows
    that carry a payTo — lets the verifier match a receipt leg (tool = URL)
    to the seller's address, not just the amount."""
    if not sb_enabled():
        return {}
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/service_probes",
                headers={**sb_headers(), "Accept": "application/json"},
                params={"select": "resource_url,pay_to", "pay_to": "not.is.null",
                        "order": "probed_at.desc", "limit": str(limit)},
            )
        if resp.status_code != 200:
            return {}
        hints: dict[str, str] = {}
        for r in resp.json():
            u, p = str(r.get("resource_url") or "").lower(), str(r.get("pay_to") or "").lower()
            if u and p and u not in hints:       # newest wins (rows are desc)
                hints[u] = p
        return hints
    except Exception as e:
        logger.error(f"fetch_payto_hints failure: {e}")
        return {}


# ─────────────────────────────────────────────────────────────────────────────
# Active Prober — service_probes / service_scores
# ─────────────────────────────────────────────────────────────────────────────
#
# Tables: db/migrations/service_probes.sql. Raw probes are private (evidence
# for negative flags: tx hash + error snapshot); scores are public-read.
# Written by the gateway on POST /v1/prober/run (the prober itself is a
# credential-free HTTP customer, same pattern as the flagship ingest).
#
# Behaviour: best-effort. A missing table or Supabase blip logs + returns
# False/[] so a prober ingest never hard-fails over storage.

# ── provider_map (entity) + provider_depth (on-chain payer shape) ────────────
# Both are batch tables (db/migrations/provider_map.sql). provider_depth is
# written by tools/payer_depth.py (weekly, from a laptop; keyless x402scan
# source) and only read here — cached in-process because it changes weekly
# and verified_route/discovery would otherwise hit PostgREST per request.
# provider_map is upserted by the prober ingest (once per sweep) and by the
# rollup flush (verified_route discoveries held in memory) — merged in Python
# first, because PostgREST's merge-duplicates overwrites jsonb/array columns.

_DEPTH_TTL_SECONDS = 600
_depth_cache: dict = {"at": 0.0, "rows": None}

_DEPTH_COLUMNS = ("pay_to", "network", "window_days", "payers", "legs", "usd",
                  "returning_payers", "retention", "effective_payers",
                  "payer_quality", "prober_share", "first_leg_at", "last_leg_at",
                  "source", "updated_at")
# Present only when the x402scan-source addenda have been applied.
_DEPTH_COLUMNS_OPTIONAL = ("sampled", "total_legs_30d", "total_payers_30d")

_MAP_COLUMNS = ("pay_to", "network", "host", "display_name", "resource_urls",
                "categories", "sources", "first_seen", "last_seen", "listings",
                "evidence", "claimed_by", "claim_proof")


def _depth_cache_clear() -> None:
    _depth_cache["at"], _depth_cache["rows"] = 0.0, None


async def fetch_provider_depth(force: bool = False) -> dict[str, dict]:
    """{pay_to: provider_depth row} for Base (eip155:8453), cached 10 min.
    {} when disabled / table missing / error → decide() falls back to the
    unweighted formula for every listing (never punish absence of data)."""
    if not sb_enabled():
        return {}
    import time as _time
    now = _time.monotonic()
    if not force and _depth_cache["rows"] is not None and now - _depth_cache["at"] < _DEPTH_TTL_SECONDS:
        return _depth_cache["rows"]
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            async def _get(cols):
                return await client.get(
                    f"{settings.SUPABASE_URL}/rest/v1/provider_depth",
                    headers={**sb_headers(), "Accept": "application/json"},
                    params={"select": ",".join(cols), "network": "eq.eip155:8453",
                            "limit": "5000"},
                )
            resp = await _get(_DEPTH_COLUMNS + _DEPTH_COLUMNS_OPTIONAL)
            if resp.status_code == 400 and any(c in resp.text for c in _DEPTH_COLUMNS_OPTIONAL):
                resp = await _get(_DEPTH_COLUMNS)
        if resp.status_code != 200:
            if resp.status_code != 404:      # 404 = migration not applied yet
                logger.error(f"fetch_provider_depth error: HTTP {resp.status_code}")
            return _depth_cache["rows"] or {}
        rows = {str(r.get("pay_to") or "").lower(): r for r in resp.json() if r.get("pay_to")}
        _depth_cache["at"], _depth_cache["rows"] = now, rows
        return rows
    except Exception as e:
        logger.error(f"fetch_provider_depth failure: {e}")
        return _depth_cache["rows"] or {}


async def upsert_provider_depth(rows: list[dict]) -> int:
    """UPSERT depth rows on (pay_to, network) — the gateway's own weekly
    refresh (services/depth_refresh.py) writes here; tools/payer_depth.py
    writes the same shape from a laptop. Falls back to the pre-addenda column
    set if the provenance migration block isn't applied. Returns rows written."""
    rows = [r for r in (rows or []) if r.get("pay_to")]
    if not rows or not sb_enabled():
        return 0

    def _payload(drop: tuple = ()) -> list[dict]:
        return [{k: v for k, v in r.items() if k not in drop} for r in rows]

    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            async def _post(drop=()):
                return await client.post(
                    f"{settings.SUPABASE_URL}/rest/v1/provider_depth",
                    headers={**sb_headers(),
                             "Prefer": "resolution=merge-duplicates,return=minimal"},
                    params={"on_conflict": "pay_to,network"},
                    json=_payload(drop),
                )
            resp = await _post()
            if resp.status_code == 400 and any(c in resp.text for c in _DEPTH_COLUMNS_OPTIONAL):
                resp = await _post(drop=_DEPTH_COLUMNS_OPTIONAL)
        if resp.status_code not in (200, 201, 204):
            logger.error(f"upsert_provider_depth error: HTTP {resp.status_code} "
                         f"body={resp.text[:200]}")
            return 0
        return len(rows)
    except Exception as e:
        logger.error(f"upsert_provider_depth failure: {e}")
        return 0


async def insert_route_picks(rows: list[dict]) -> bool:
    """INSERT held verified_route picks. False on error or a missing table."""
    if not rows or not sb_enabled():
        return False
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.post(f"{settings.SUPABASE_URL}/rest/v1/route_picks",
                                     headers=sb_headers(), json=rows)
        if resp.status_code not in (200, 201, 204):
            logger.error(f"insert_route_picks error: HTTP {resp.status_code}")
            return False
        return True
    except Exception as e:
        logger.error(f"insert_route_picks failure: {e}")
        return False


async def fetch_route_picks(days: int = 7, limit: int = 500) -> list[dict]:
    """Picks stored in the last `days`, newest first. [] on error or a missing table."""
    if not sb_enabled():
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/route_picks",
                headers={**sb_headers(), "Accept": "application/json"},
                params={"select": "created_at,need,url,pick", "created_at": f"gte.{since}",
                        "order": "created_at.desc", "limit": str(limit)},
            )
        if resp.status_code != 200:
            if resp.status_code != 404:
                logger.error(f"fetch_route_picks error: HTTP {resp.status_code}")
            return []
        return [r for r in resp.json() if isinstance(r, dict)]
    except Exception as e:
        logger.error(f"fetch_route_picks failure: {e}")
        return []


async def fetch_provider_map(limit: int = 5000) -> dict[tuple[str, str], dict]:
    """{(pay_to, network): provider_map row}. {} on error/missing."""
    if not sb_enabled():
        return {}
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/provider_map",
                headers={**sb_headers(), "Accept": "application/json"},
                params={"select": ",".join(_MAP_COLUMNS), "limit": str(limit)},
            )
        if resp.status_code != 200:
            if resp.status_code != 404:
                logger.error(f"fetch_provider_map error: HTTP {resp.status_code}")
            return {}
        return {(str(r.get("pay_to") or "").lower(), str(r.get("network") or "")): r
                for r in resp.json() if r.get("pay_to")}
    except Exception as e:
        logger.error(f"fetch_provider_map failure: {e}")
        return {}


def merge_provider_rows(existing: Optional[dict], new: dict, now_iso: str) -> dict:
    """Pure merge of a new sweep-derived row into the stored one: URLs and
    sources union, categories counts add, first_seen preserved, last_seen =
    now, evidence = newest values with flags union, claim columns untouched."""
    if not existing:
        return {**new, "first_seen": now_iso, "last_seen": now_iso,
                "resource_urls": list(new.get("resource_urls") or []),
                "categories": dict(new.get("categories") or {}),
                "sources": list(new.get("sources") or []),
                "evidence": dict(new.get("evidence") or {})}
    urls = list(existing.get("resource_urls") or [])
    for u in new.get("resource_urls") or []:
        if u not in urls and len(urls) < 40:
            urls.append(u)
    cats = dict(existing.get("categories") or {})
    for k, v in (new.get("categories") or {}).items():
        cats[k] = int(cats.get(k, 0)) + int(v or 0)
    sources = list(existing.get("sources") or [])
    for src in new.get("sources") or []:
        if src not in sources:
            sources.append(src)
    ev = dict(existing.get("evidence") or {})
    nev = new.get("evidence") or {}
    flags = list(ev.get("flags") or [])
    for f in nev.get("flags") or []:
        if f not in flags:
            flags.append(f)
    ev.update({k: v for k, v in nev.items() if k != "flags" and v is not None})
    ev["flags"] = flags
    return {
        "pay_to": existing["pay_to"], "network": existing["network"],
        "host": new.get("host") or existing.get("host"),
        "display_name": existing.get("display_name") or new.get("display_name"),
        "resource_urls": urls, "categories": cats, "sources": sources,
        "first_seen": existing.get("first_seen") or now_iso, "last_seen": now_iso,
        "listings": len(urls), "evidence": ev,
        "claimed_by": existing.get("claimed_by"), "claim_proof": existing.get("claim_proof"),
    }


async def upsert_provider_map(rows: list[dict]) -> int:
    """Merge sweep-derived provider rows into provider_map: read the stored
    rows for these keys, merge in Python (see merge_provider_rows), one upsert.
    Returns rows written (0 on failure/disabled). Batch-only by design."""
    rows = [r for r in (rows or []) if isinstance(r, dict) and r.get("pay_to") and r.get("network")]
    if not rows or not sb_enabled():
        return 0
    now = datetime.now(timezone.utc).isoformat()
    existing = await fetch_provider_map()
    payload = []
    for r in rows:
        key = (str(r["pay_to"]).lower(), str(r["network"]))
        payload.append(merge_provider_rows(existing.get(key), {**r, "pay_to": key[0]}, now))
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.post(
                f"{settings.SUPABASE_URL}/rest/v1/provider_map",
                headers={**sb_headers(),
                         "Prefer": "resolution=merge-duplicates,return=minimal"},
                params={"on_conflict": "pay_to,network"},
                json=payload,
            )
        if resp.status_code not in (200, 201, 204):
            if resp.status_code != 404:
                logger.error(f"upsert_provider_map error: HTTP {resp.status_code} "
                             f"body={resp.text[:200]}")
            else:
                logger.warning("upsert_provider_map: provider_map.sql not applied yet")
            return 0
        return len(payload)
    except Exception as e:
        logger.error(f"upsert_provider_map failure: {e}")
        return 0


# Columns forwarded to service_probes — anything else in a posted row is
# dropped (the runner also carries name/skipped fields the table doesn't).
# Probe-row columns deployable ahead of the hand-applied SQL migration (same
# rationale as _SCORE_COLUMNS_OPTIONAL below):
#   skipped      — unscoreable row kept as raw evidence; score() excludes it
#                  from every metric
#   outcome      — why: settled | payment_rejected | unreachable |
#                  settle_failed | unsupported_chain | unfilled_path_template |
#                  cap_reached | unpaid_200 | unsettled_200 (bad 200 body,
#                  no proof of settlement)
#   param_source — advertised | advertised_empty | need_guess | none — makes a
#                  rejection attributable to our request vs the seller's spec
_PROBE_COLUMNS_OPTIONAL = ("skipped", "outcome", "param_source")

_PROBE_COLUMNS = (
    "probed_at", "resource_url", "name", "need", "pay_to", "network", "price_usdc",
    "probe_type", "alive", "x402_wellformed", "price_matches", "mpp_option",
    "usdg_option",
    "settle_ok", "http_ok", "latency_ms", "response_nonempty", "schema_ok",
    "tx_hash", "error",
    *_PROBE_COLUMNS_OPTIONAL,
)

# The gateway deploys from git; service_probes.sql is applied by hand in the
# Supabase SQL editor, so there is always a window where the code knows a
# column the table doesn't. PostgREST answers an unknown column with a 400 for
# the whole request — which would blank /scores.json and freeze every score
# row until someone noticed. So these are listed separately and dropped on a
# 400, degrading to the older shape instead of to nothing.
_SCORE_COLUMNS_OPTIONAL = ("confidence", "no_delivery_probes",
                           # probes where the payment did not settle — never
                           # delivery evidence, published as its own count
                           "settle_failures")

_SCORE_COLUMNS = (
    "resource_url", "name", "need", "network", "window_days", "paid_probes", "delivery_rate",
    "delivery_factor", "latency_p50_ms", "last_ok_at", "last_fail_at", "flags",
    "mpp_option", "usdg_option", "price_usdc",
    *_SCORE_COLUMNS_OPTIONAL,
)


def _without_optional(cols, optional=None) -> tuple:
    optional = optional if optional is not None else _SCORE_COLUMNS_OPTIONAL
    return tuple(c for c in cols if c not in optional)


async def insert_service_probes(rows: list[dict]) -> bool:
    """Bulk-INSERT raw probe rows (including skipped/unscoreable evidence
    rows). Returns True on success.

    Pre-migration fallback: if the table lacks the optional columns, retry
    with the legacy column set and drop skipped rows — a skipped row stored
    without its `skipped` flag would be indistinguishable from a real failed
    probe and poison every future window rescore."""
    if not rows:
        return True          # nothing to write = vacuous success
    if not sb_enabled():
        return False

    def _payload(cols, keep_skipped: bool) -> list[dict]:
        return [{k: r.get(k) for k in cols} for r in rows
                if r.get("resource_url") and (keep_skipped or not r.get("skipped"))]

    if not _payload(_PROBE_COLUMNS, keep_skipped=True):
        return False
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            async def _post(cols, keep_skipped):
                body = _payload(cols, keep_skipped)
                if not body:
                    return None
                return await client.post(
                    f"{settings.SUPABASE_URL}/rest/v1/service_probes",
                    headers=sb_headers(),
                    json=body,
                )
            resp = await _post(_PROBE_COLUMNS, keep_skipped=True)
            if resp is not None and resp.status_code == 400 and any(
                    c in resp.text for c in _PROBE_COLUMNS_OPTIONAL):
                logger.warning("insert_service_probes: service_probes.sql not "
                               "applied (missing %s) — storing scoreable rows "
                               "only, without them",
                               ", ".join(_PROBE_COLUMNS_OPTIONAL))
                resp = await _post(
                    _without_optional(_PROBE_COLUMNS, _PROBE_COLUMNS_OPTIONAL),
                    keep_skipped=False)
        if resp is None:
            return True      # only skipped rows and no columns to hold them
        if resp.status_code not in (200, 201, 204):
            logger.error(f"insert_service_probes error: HTTP {resp.status_code} "
                         f"body={resp.text[:200]}")
            return False
        return True
    except Exception as e:
        logger.error(f"insert_service_probes failure: {e}")
        return False


async def fetch_service_probes(window_days: int = 30, limit: int = 5000) -> list[dict]:
    """SELECT probe rows inside the scoring window, newest first.
    [] on error/disabled/missing — the caller then scores this run's rows only."""
    if not sb_enabled():
        return []
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            async def _get(cols):
                return await client.get(
                    f"{settings.SUPABASE_URL}/rest/v1/service_probes",
                    headers={**sb_headers(), "Accept": "application/json"},
                    params={
                        "select":    ",".join(cols),
                        "probed_at": f"gte.{cutoff}",
                        "order":     "probed_at.desc",
                        "limit":     str(limit),
                    },
                )
            resp = await _get(_PROBE_COLUMNS)
            if resp.status_code == 400 and any(
                    c in resp.text for c in _PROBE_COLUMNS_OPTIONAL):
                # Migration not applied → skipped rows were never stored
                # (see insert fallback), so the legacy shape is complete.
                resp = await _get(
                    _without_optional(_PROBE_COLUMNS, _PROBE_COLUMNS_OPTIONAL))
        if resp.status_code != 200:
            if resp.status_code != 404:   # 404 = table not created yet
                logger.error(f"fetch_service_probes error: HTTP {resp.status_code}")
            return []
        return resp.json()
    except Exception as e:
        logger.error(f"fetch_service_probes failure: {e}")
        return []


async def fetch_paid_probe_history(window_days: int = 30, limit: int = 5000) -> list[dict]:
    """Settled paid probes OLDER than the scoring window, newest first — what
    score() needs to keep a no-delivery flag alive. [] on error/disabled."""
    if not sb_enabled():
        return []
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
    cols = _without_optional(_PROBE_COLUMNS, _PROBE_COLUMNS_OPTIONAL)
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/service_probes",
                headers={**sb_headers(), "Accept": "application/json"},
                params={
                    "select":     ",".join(cols),
                    "probed_at":  f"lt.{cutoff}",
                    "probe_type": "eq.paid",
                    "settle_ok":  "eq.true",
                    "order":      "probed_at.desc",
                    "limit":      str(limit),
                },
            )
        if resp.status_code != 200:
            logger.error(f"fetch_paid_probe_history error: HTTP {resp.status_code}")
            return []
        return resp.json()
    except Exception as e:
        logger.error(f"fetch_paid_probe_history failure: {e}")
        return []


async def upsert_service_scores(rows: list[dict]) -> bool:
    """UPSERT score rows on resource_url (merge-duplicates). Returns True on
    success. updated_at is stamped here, not by the caller."""
    if not sb_enabled() or not rows:
        return False
    now = datetime.now(timezone.utc).isoformat()

    def _payload(cols) -> list[dict]:
        return [{**{k: r.get(k) for k in cols}, "updated_at": now}
                for r in rows if r.get("resource_url")]

    if not _payload(_SCORE_COLUMNS):
        return False
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            async def _post(cols):
                return await client.post(
                    f"{settings.SUPABASE_URL}/rest/v1/service_scores",
                    headers={**sb_headers(),
                             "Prefer": "resolution=merge-duplicates,return=minimal"},
                    params={"on_conflict": "resource_url"},
                    json=_payload(cols),
                )
            resp = await _post(_SCORE_COLUMNS)
            if resp.status_code == 400 and any(
                    c in resp.text for c in _SCORE_COLUMNS_OPTIONAL):
                # Migration not applied yet — write the columns the table does
                # have rather than losing the whole rescore.
                logger.warning("upsert_service_scores: service_probes.sql not "
                               "applied (missing %s) — writing without them",
                               ", ".join(_SCORE_COLUMNS_OPTIONAL))
                resp = await _post(_without_optional(_SCORE_COLUMNS))
        if resp.status_code not in (200, 201, 204):
            logger.error(f"upsert_service_scores error: HTTP {resp.status_code} "
                         f"body={resp.text[:200]}")
            return False
        return True
    except Exception as e:
        logger.error(f"upsert_service_scores failure: {e}")
        return False


def _group_paid_receipts(rows: list[dict]) -> list[dict]:
    """Pure: group payment_logs rows into per-tool paid-call evidence,
    keeping only rows with a positive amount (Decimal(amount) > 0).

    amount_usdc is written to Supabase as a string, so a PostgREST
    `amount_usdc=gt.0` filter compares text — "0.000000" > "0"
    lexicographically — and lets every $0 free-flow receipt through (free
    tools traverse the full x402 lifecycle into payment_logs by design).
    The authoritative paid/free split therefore happens here, in Python,
    with a real Decimal comparison. Unparseable amounts are treated as
    unpaid (excluded). Rows are expected newest-first; the first row seen
    per tool provides last_paid_at."""
    from decimal import Decimal, InvalidOperation
    by_tool: dict[str, dict] = {}
    for r in rows:
        t = r.get("tool_name")
        if not t:
            continue
        try:
            if Decimal(str(r.get("amount_usdc") or "0")) <= 0:
                continue
        except (InvalidOperation, ValueError):
            continue
        row = by_tool.setdefault(t, {"tool": t, "paid_calls": 0,
                                     "last_paid_at": r.get("created_at")})
        row["paid_calls"] += 1
    return sorted(by_tool.values(), key=lambda r: -r["paid_calls"])


_RECEIPTS_TTL_SECONDS = 600
_receipts_cache: dict = {"at": 0.0, "rows": None}


def _receipts_cache_clear() -> None:
    _receipts_cache["at"], _receipts_cache["rows"] = 0.0, None


async def fetch_own_tool_receipts() -> list[dict]:
    """Per-tool receipt evidence for AgentPay's own paid tools, from
    payment_logs (state=payment_done, amount > 0). Powers the /probes
    self-section: delivery proof is real customers' on-chain receipts,
    never self-probes. [] on error/disabled.

    The server-side `amount_usdc=gt.0` filter is best-effort only (text
    column — see _group_paid_receipts); it never drops a paid row but does
    not reliably drop free ones. _group_paid_receipts is the authoritative
    filter.

    Cached 10 min: /scores.json is a public, crawler-hit route and this
    query is a filtered scan of payment_logs (no index on state) — one scan
    per 10 min instead of one per hit."""
    if not sb_enabled():
        return []
    import time as _time
    now = _time.monotonic()
    if _receipts_cache["rows"] is not None and now - _receipts_cache["at"] < _RECEIPTS_TTL_SECONDS:
        return _receipts_cache["rows"]
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            resp = await client.get(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers={**sb_headers(), "Accept": "application/json"},
                params={
                    "select":      "tool_name,created_at,amount_usdc",
                    "state":       "eq.payment_done",
                    "amount_usdc": "gt.0",
                    "order":       "created_at.desc",
                    "limit":       "2000",
                },
            )
        if resp.status_code != 200:
            logger.error(f"fetch_own_tool_receipts error: HTTP {resp.status_code}")
            return _receipts_cache["rows"] or []
        rows = _group_paid_receipts(resp.json())
        _receipts_cache["at"], _receipts_cache["rows"] = now, rows
        return rows
    except Exception as e:
        logger.error(f"fetch_own_tool_receipts failure: {e}")
        return _receipts_cache["rows"] or []


_SCORES_TTL_SECONDS = 120
_SCORES_MAX_ROWS = 5000
_scores_cache: dict = {"at": 0.0, "rows": None}


def _scores_cache_clear() -> None:
    _scores_cache["at"], _scores_cache["rows"] = 0.0, None


async def fetch_service_scores() -> dict[str, dict]:
    """SELECT all score rows keyed by resource_url — the input dict decide()
    joins on. {} on error/disabled/missing (decide() then treats every
    service as unprobed = neutral factor 1.0).

    Cached 2 min, like fetch_own_tool_receipts, and row-capped. Every caller is
    a public route — /scores.json, /probes, each /s/ page, the sitemap — and the
    /s/ pages are deliberately crawler-facing, so an uncached full-table read
    per request means one read per crawled URL. The rows are a rolling 30-day
    score, so two minutes of staleness costs nothing."""
    if not sb_enabled():
        return {}
    import time as _time
    now = _time.monotonic()
    if _scores_cache["rows"] is not None and now - _scores_cache["at"] < _SCORES_TTL_SECONDS:
        return _scores_cache["rows"]
    try:
        async with httpx.AsyncClient(timeout=_READ_TIMEOUT) as client:
            async def _get(cols):
                return await client.get(
                    f"{settings.SUPABASE_URL}/rest/v1/service_scores",
                    headers={**sb_headers(), "Accept": "application/json"},
                    params={"select": ",".join(cols) + ",updated_at",
                            "limit": str(_SCORES_MAX_ROWS)},
                )
            resp = await _get(_SCORE_COLUMNS)
            if resp.status_code == 400 and any(
                    c in resp.text for c in _SCORE_COLUMNS_OPTIONAL):
                resp = await _get(_without_optional(_SCORE_COLUMNS))
        if resp.status_code != 200:
            if resp.status_code != 404:
                logger.error(f"fetch_service_scores error: HTTP {resp.status_code}")
            # Serve the last good snapshot rather than telling every caller the
            # whole catalogue is unprobed.
            return _scores_cache["rows"] or {}
        rows = {r["resource_url"]: r for r in resp.json() if r.get("resource_url")}
        _scores_cache["at"], _scores_cache["rows"] = now, rows
        return rows
    except Exception as e:
        logger.error(f"fetch_service_scores failure: {e}")
        return _scores_cache["rows"] or {}


async def mark_refund_failed(payment_id: str, error_reason: str) -> None:
    """Terminal sad-path transition after cap exhaustion. Filters by
    expected_state IN ('refund_pending', 'refund_sending', 'refund_failed')
    so a retry of this terminal write is idempotent — second call lands as
    a no-op rather than a 0-rows update that callers can't distinguish
    from a bug. ('refund_sending' is included because the cap-exhaustion
    write happens while the row is claimed by the two-phase claim.)

    PostgREST 'in.(...)' syntax for the state filter.
    """
    if not sb_enabled():
        return
    payload = {"state": "refund_failed", "error_reason": error_reason}
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.patch(
                f"{settings.SUPABASE_URL}/rest/v1/payment_logs",
                headers=sb_headers(),
                params={
                    "payment_id": f"eq.{payment_id}",
                    "state":      "in.(refund_pending,refund_sending,refund_failed)",
                },
                json=payload,
            )
        if resp.status_code not in (200, 204):
            logger.error(
                f"mark_refund_failed error: HTTP {resp.status_code} "
                f"body={resp.text[:200]} (payment_id={payment_id})"
            )
    except Exception as e:
        logger.error(
            f"mark_refund_failed failure (payment_id={payment_id}): {e}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Tool registry persistence
# ─────────────────────────────────────────────────────────────────────────────
#
# Runtime tool registrations (POST /tools/register) live in the in-memory
# `_TOOLS` dict, which is re-seeded from registry.py on every restart.
# `_hydrate_tools_from_supabase` (main.py) merges the `tools` table onto the
# seed at startup, so a registration pushed here survives the next boot with
# its payout `developer_address` and `endpoint` intact.
#
# Upsert (merge-duplicates on the `name` PK) rather than a bare INSERT: the
# register route rejects in-memory duplicates before this is reached, but a row
# can already exist in Supabase from a prior deploy whose process died before
# the next hydrate — upsert makes re-registration converge instead of 409-ing on
# the DB side. Best-effort: a persistence failure does not fail the registration
# (the tool is already live in-memory for this process); the caller is told via
# the returned bool so the response can flag `persisted: false`.

async def persist_tool_registration(tool_dict: dict) -> bool:
    """Upsert a registered tool into the Supabase `tools` table.

    Returns True if Supabase acknowledged the write, False otherwise (disabled,
    network error, or non-2xx). Never raises — the tool is already registered
    in memory; persistence is what lets it survive the next restart.
    """
    if not sb_enabled():
        return False
    name = tool_dict.get("name", "")
    try:
        async with httpx.AsyncClient(timeout=_WRITE_TIMEOUT) as client:
            resp = await client.post(
                f"{settings.SUPABASE_URL}/rest/v1/tools",
                headers={**sb_headers(),
                         "Prefer": "resolution=merge-duplicates,return=minimal"},
                json={
                    "name":              tool_dict.get("name"),
                    "description":       tool_dict.get("description", ""),
                    "endpoint":          tool_dict.get("endpoint", ""),
                    "price_usdc":        tool_dict.get("price_usdc", "0"),
                    # NULL (not "") for AgentPay-owned tools, matching the
                    # store_pending_challenge convention.
                    "developer_address": tool_dict.get("developer_address") or None,
                    "parameters":        tool_dict.get("parameters", {}),
                    "category":          tool_dict.get("category", "data"),
                    "active":            tool_dict.get("active", True),
                    "uptime_pct":        tool_dict.get("uptime_pct", 100.0),
                    "total_calls":       tool_dict.get("total_calls", 0),
                    "triggers":          tool_dict.get("triggers", []),
                    "use_when":          tool_dict.get("use_when", ""),
                    "returns":           tool_dict.get("returns", ""),
                },
            )
        if resp.status_code not in (200, 201, 204):
            logger.error(
                f"persist_tool_registration error: HTTP {resp.status_code} "
                f"body={resp.text[:200]} (tool={name})"
            )
            return False
        logger.info(f"Persisted tool registration to Supabase: {name}")
        return True
    except Exception as e:
        logger.error(f"persist_tool_registration failure (tool={name}): {e}")
        return False
