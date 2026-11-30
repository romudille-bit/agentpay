"""
leg_verifier.py — chain-verify the paid legs of receipt-derived ledger runs.

Why
---
/ledger renders two kinds of run. Runs clustered from `payment_logs` are
gateway-settled and fully verified. Runs rebuilt from an agent-posted SDK
receipt (the prober's probe_sweeps, the strategy run's direct CMC legs) can
only be verified against `payment_logs` too — and their legs settle
agent→seller, never touching our books — so without this module every one
of them renders as `agent_attested`, with no on-chain evidence attached, on
a page whose whole point is "verifiable receipts".

The evidence exists on Base regardless of who submitted the tx: an EIP-3009
`transferWithAuthorization` emits a standard USDC `Transfer` event from our
wallet. So for each receipt-derived run we pull the run wallet's outbound USDC
transfers in the run window (public JSON-RPC `eth_getLogs`, no key — the same
path `tools/reconcile_prober_spend.py` uses) and match them to the receipt's
paid legs. Results are cached in `ledger_leg_verifications` so the ledger
render never touches the chain: verification is batched, not request-time.

Matching, strongest first (pure function, unit-tested):
  hash          leg carries a tx_hash and that tx is among the wallet's
                outbound transfers in the window
  amount+payto  no hash; a transfer with the same amount to the seller's
                known payTo (hint from service_probes by resource_url)
  amount        a same-amount transfer from the run wallet in the window,
                by elimination (the wallet did pay this amount on-chain in
                the window; attribution to this leg is positional)
Every match consumes the transfer, so one settlement backs at most one leg.
Legs with no match stay agent_attested — never force-matched.

The label on /ledger is three-way and never collapsed:
  onchain          gateway-settled (payment_logs)      — we settled it
  onchain_chain    chain-verified (this module)        — we observed it
  agent_attested   no evidence found                   — reported only

Stacks legs (network "stacks…") carry the txid the SDK computed before
broadcast; each is looked up on Hiro and must be a confirmed
`sbtc-token::transfer` to the gateway's payee address (method "hiro").
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional

import httpx

from gateway.config import settings

logger = logging.getLogger(__name__)

USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
LOGS_CHUNK_BLOCKS = 10_000     # public RPCs cap eth_getLogs ranges (50k at best)
RPC_RETRIES = 3
RPC_BACKOFF_SECONDS = 0.5
STALE_AFTER_DAYS = 7
# A prober sweep settles its legs over the ~1-2h it runs; run_at is the sweep
# start. Strategy runs settle within minutes. Window = run_at - lead … + lag.
WINDOW_LEAD = timedelta(minutes=15)
WINDOW_LAG = timedelta(hours=3)
VERIFY_INTERVAL_SECONDS = 6 * 3600
VERIFY_RUNS_PER_CYCLE = 12
RECHECK_AFTER = timedelta(hours=36)     # re-check runs that had no evidence yet
MARKER_LEG = -1


# ── pure: matching ──────────────────────────────────────────────────────────

def _atomic(cost) -> Optional[int]:
    """'$0.0075' / '0.01' / Decimal → micro-USDC int, or None."""
    try:
        return int(Decimal(str(cost).strip().lstrip("$")) * 1_000_000)
    except (InvalidOperation, ValueError, TypeError):
        return None


def paid_legs(breakdown: Iterable[dict]) -> list[tuple[int, dict]]:
    """(1-based leg index, entry) for every receipt leg with cost > 0 — the
    same indexing `_run_view_from_breakdown` uses for `step`."""
    out = []
    for i, e in enumerate(breakdown, start=1):
        a = _atomic(e.get("cost"))
        if a and a > 0:
            out.append((i, e))
    return out


def match_legs(breakdown: Iterable[dict], transfers: Iterable[dict],
               payto_hints: Optional[dict[str, str]] = None) -> list[dict]:
    """Match receipt paid legs to the wallet's outbound USDC transfers.

    breakdown:   SDK receipt rows — {"tool" (url or name), "cost", "tx_hash"?}
    transfers:   {"to", "value" (atomic str/int), "hash", "timeStamp"?} —
                 already filtered to the run window and the run wallet
    payto_hints: {resource_url_or_tool: payto_lower} from service_probes

    Returns one row per matched leg: {"leg_index", "tx_hash", "to",
    "amount_usdc", "method"}. Transfers are consumed on match. Pure."""
    pool: list[dict] = []
    for t in transfers:
        try:
            pool.append({**t, "_value": int(Decimal(str(t.get("value")))),
                         "_to": str(t.get("to") or "").lower(),
                         "_hash": str(t.get("hash") or "").lower()})
        except (InvalidOperation, ValueError, TypeError):
            continue
    hints = {str(k).lower(): str(v).lower() for k, v in (payto_hints or {}).items()}
    legs = paid_legs(breakdown)
    out: list[dict] = []
    matched: set[int] = set()

    def _take(pred) -> Optional[dict]:
        for i, t in enumerate(pool):
            if pred(t):
                return pool.pop(i)
        return None

    # Pass 1 — by hash (strongest).
    for idx, e in legs:
        tx = str(e.get("tx_hash") or "").lower()
        if not tx:
            continue
        t = _take(lambda t: t["_hash"] == tx)
        if t:
            out.append(_row(idx, t, "hash"))
            matched.add(idx)
    # Pass 2 — by amount + known payTo.
    for idx, e in legs:
        if idx in matched:
            continue
        amt = _atomic(e.get("cost"))
        payto = hints.get(str(e.get("tool") or "").lower())
        if not payto:
            continue
        t = _take(lambda t: t["_value"] == amt and t["_to"] == payto)
        if t:
            out.append(_row(idx, t, "amount+payto"))
            matched.add(idx)
    # Pass 3 — by amount alone, in leg order.
    for idx, e in legs:
        if idx in matched:
            continue
        amt = _atomic(e.get("cost"))
        t = _take(lambda t: t["_value"] == amt)
        if t:
            out.append(_row(idx, t, "amount"))
            matched.add(idx)
    out.sort(key=lambda r: r["leg_index"])
    return out


def _row(idx: int, t: dict, method: str) -> dict:
    return {
        "leg_index": idx,
        "tx_hash": t["_hash"],
        "to": t["_to"],
        "amount_usdc": f"{Decimal(t['_value']) / Decimal(1_000_000):f}",
        "method": method,
    }


# ── I/O: Base JSON-RPC ─────────────────────────────────────────────────────

_preferred_url: dict[str, str] = {}     # method → the RPC that last answered it


def _rpc_urls(method: str) -> list[str]:
    urls = [settings.BASE_RPC_URL,
            *(u.strip() for u in settings.BASE_RPC_FALLBACK_URLS.split(","))]
    urls = list(dict.fromkeys(u for u in urls if u))
    first = _preferred_url.get(method)
    return [first, *(u for u in urls if u != first)] if first in urls else urls


async def _rpc(client: httpx.AsyncClient, method: str, params: list):
    """One JSON-RPC call. Retries 429/5xx with backoff, then moves to the next
    URL: a public RPC can refuse eth_getLogs while serving everything else."""
    last: Exception = RuntimeError(f"rpc {method}: no RPC URL configured")
    for url in _rpc_urls(method):
        for attempt in range(RPC_RETRIES):
            try:
                resp = await client.post(
                    url,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    headers={"Content-Type": "application/json",
                             "User-Agent": "agentpay-ledger-verifier/1.0 (+https://agentpay.tools/ledger)"},
                )
            except httpx.HTTPError as e:
                last = e
                break
            if resp.status_code == 429 or resp.status_code >= 500:
                last = RuntimeError(f"rpc {method}: HTTP {resp.status_code}")
                await asyncio.sleep(RPC_BACKOFF_SECONDS * 2 ** attempt)
                continue
            try:
                data = resp.json() if resp.status_code == 200 else {}
            except ValueError:
                data = {}
            if "result" not in data:
                last = RuntimeError(
                    f"rpc {method}: {data.get('error') or f'HTTP {resp.status_code}'}")
                break
            _preferred_url[method] = url
            return data["result"]
    raise last


async def _block_ts(client: httpx.AsyncClient, n: int, cache: dict) -> int:
    if n not in cache:
        blk = await _rpc(client, "eth_getBlockByNumber", [hex(n), False])
        cache[n] = int(blk["timestamp"], 16)
    return cache[n]


async def block_at(ts: float, latest: int, ts_of) -> int:
    """First block whose timestamp is >= ts (latest if none is). `ts_of(n)`
    is awaited for a block's timestamp. Searches by timestamp, so it holds
    whatever the block time is or was (Base went from 2 s to 0.2 s)."""
    if await ts_of(latest) < ts:
        return latest
    # Bracket: step back from the head until a block is older than ts.
    hi, span = latest, 1_000
    lo = max(0, hi - span)
    while lo > 0 and await ts_of(lo) >= ts:
        hi, span = lo, span * 4
        lo = max(0, hi - span)
    if await ts_of(lo) >= ts:
        return lo
    # ts_of(lo) < ts <= ts_of(hi). Interpolate, bisect on alternate steps.
    bisect = False
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if not bisect:
            lo_ts, hi_ts = await ts_of(lo), await ts_of(hi)
            if hi_ts > lo_ts:
                mid = lo + int((ts - lo_ts) * (hi - lo) / (hi_ts - lo_ts))
                mid = min(max(mid, lo + 1), hi - 1)
        bisect = not bisect
        if await ts_of(mid) >= ts:
            hi = mid
        else:
            lo = mid
    return hi


async def wallet_transfers(wallet: str, start: datetime, end: datetime,
                           client: Optional[httpx.AsyncClient] = None) -> list[dict]:
    """Outbound USDC Transfer events from `wallet` on Base between start and
    end. The block range is found by timestamp and read in chunks; each log's
    block timestamp is then checked exactly. Shape matches match_legs()."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=20.0)
    try:
        cache: dict = {}
        latest = int(await _rpc(client, "eth_blockNumber", []), 16)

        async def ts_of(n: int) -> int:
            return await _block_ts(client, n, cache)

        from_block = await block_at(start.timestamp(), latest, ts_of)
        to_block = await block_at(end.timestamp(), latest, ts_of)
        logs = []
        for lo in range(from_block, to_block + 1, LOGS_CHUNK_BLOCKS):
            logs += await _rpc(client, "eth_getLogs", [{
                "address": USDC_BASE,
                "fromBlock": hex(lo),
                "toBlock": hex(min(lo + LOGS_CHUNK_BLOCKS - 1, to_block)),
                "topics": [TRANSFER_TOPIC, "0x" + "0" * 24 + wallet[2:].lower()],
            }])
        out = []
        for log in logs:
            ts = await _block_ts(client, int(log["blockNumber"], 16), cache)
            t = datetime.fromtimestamp(ts, tz=timezone.utc)
            if not (start <= t <= end):
                continue
            out.append({
                "to": "0x" + log["topics"][2][-40:],
                "value": str(int(log["data"], 16)),
                "hash": log["transactionHash"],
                "timeStamp": str(ts),
            })
        return out
    finally:
        if own:
            await client.aclose()


# ── orchestration ───────────────────────────────────────────────────────────

_FRACTION = re.compile(r"(\d{2}:\d{2}:\d{2})\.(\d+)")


def _parse_ts(value) -> Optional[datetime]:
    """Parse a PostgREST timestamptz. Python < 3.11's fromisoformat only
    accepts 0, 3 or 6 fractional digits; PostgREST emits any number
    (`.5`, `.12345`), so normalise to exactly 6 first."""
    if not value:
        return None
    try:
        s = str(value).replace("Z", "+00:00")
        s = _FRACTION.sub(lambda m: f"{m.group(1)}.{m.group(2)[:6].ljust(6, '0')}", s, count=1)
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def run_key(value) -> str:
    """Canonical key for a run_at timestamp: PostgREST emits variable
    fractional digits, so compare parsed datetimes, not strings."""
    d = _parse_ts(value)
    return d.astimezone(timezone.utc).isoformat() if d else str(value or "")


def _is_stacks_leg(entry: dict) -> bool:
    return str(entry.get("network") or "").lower().startswith("stacks")


def _c32_arg(arg: dict) -> str:
    """Principal from a Hiro function_args entry (repr is `'SP…` or `'SP….name`)."""
    return str(arg.get("repr") or "").lstrip("'")


def stacks_tx_matches(tx: dict, leg_txid: str, *, payee: str, contract: str,
                      wallet: Optional[str] = None) -> Optional[dict]:
    """Pure check of a Hiro `/extended/v1/tx/{id}` body against a receipt leg:
    confirmed sbtc-token::transfer from `wallet` (when known) to `payee`.
    Returns {"to", "sender", "amount_sats"} or None. """
    if str(tx.get("tx_status")) != "success" or tx.get("tx_type") != "contract_call":
        return None
    if str(tx.get("tx_id") or "").lower().removeprefix("0x") != leg_txid.lower().removeprefix("0x"):
        return None
    call = tx.get("contract_call") or {}
    if call.get("contract_id") != contract or call.get("function_name") != "transfer":
        return None
    args = call.get("function_args") or []
    if len(args) < 3:
        return None
    recipient = _c32_arg(args[2])
    sender = str(tx.get("sender_address") or "")
    if recipient != payee:
        return None
    if wallet and sender != wallet:
        return None
    try:
        amount_sats = int(str(args[0].get("repr") or "u0").lstrip("u"))
    except ValueError:
        amount_sats = 0
    return {"to": recipient, "sender": sender, "amount_sats": amount_sats}


def stacks_run_wallet(meta: dict, fallbacks: Iterable[str]) -> Optional[str]:
    """The Stacks payer of this run: meta `stacks_wallet`, a c32 `wallet`, or
    the first c32 address in the allowlist."""
    for w in (meta.get("stacks_wallet"), meta.get("wallet"), *fallbacks):
        w = str(w or "")
        if w[:2] in ("SP", "SM", "ST", "SN") and 38 <= len(w) <= 42:
            return w
    return None


async def verify_stacks_legs(legs: list[tuple[int, dict]], wallet: Optional[str],
                             client: httpx.AsyncClient) -> list[dict]:
    """Hiro lookups for the Stacks legs of one run. One GET per leg; a leg
    without a txid, or whose tx is not a confirmed transfer to our payee,
    stays unverified."""
    from gateway import stacks as stacks_pay
    payee = settings.STACKS_GATEWAY_ADDRESS
    contract = stacks_pay._sbtc_contract()
    out = []
    for idx, e in legs:
        txid = str(e.get("tx_hash") or "").lower().removeprefix("0x")
        if not txid or not payee:
            continue
        resp = await client.get(f"{stacks_pay._hiro_api()}/extended/v1/tx/0x{txid}")
        if resp.status_code != 200:
            continue
        m = stacks_tx_matches(resp.json(), txid, payee=payee, contract=contract, wallet=wallet)
        if m:
            out.append({"leg_index": idx, "tx_hash": txid, "to": m["to"],
                        "amount_usdc": f"{Decimal(_atomic(e.get('cost'))) / Decimal(1_000_000):f}",
                        "method": "hiro", "wallet": m["sender"]})
    return out


def run_wallet(meta: dict, fallbacks: Iterable[str]) -> Optional[str]:
    """The Base wallet that paid this run: the meta's own `wallet` if it's an
    EVM address, else the first EVM address in the ledger allowlist."""
    w = str(meta.get("wallet") or "")
    if w.startswith("0x") and len(w) == 42:
        return w
    for a in fallbacks:
        if str(a).startswith("0x") and len(str(a)) == 42:
            return str(a)
    return None


async def verify_run(meta: dict, fallbacks: Iterable[str],
                     payto_hints: Optional[dict[str, str]] = None,
                     client: Optional[httpx.AsyncClient] = None) -> list[dict]:
    """Verify one flagship_runs meta. Returns the rows to cache (matched legs
    + the marker row). [] if the run has no paid legs or no usable wallet."""
    run_at = _parse_ts(meta.get("run_at"))
    breakdown = (meta.get("receipt") or {}).get("breakdown") or []
    legs = paid_legs(breakdown)
    if run_at is None or not legs:
        return []
    stacks_legs = [(i, e) for i, e in legs if _is_stacks_leg(e)]
    base_breakdown = [e if not _is_stacks_leg(e) else {**e, "cost": "0"} for e in breakdown]
    now = datetime.now(timezone.utc).isoformat()
    rows: list[dict] = []
    marker_wallet = None

    wallet = run_wallet(meta, fallbacks) if paid_legs(base_breakdown) else None
    if wallet:
        transfers = await wallet_transfers(wallet, run_at - WINDOW_LEAD,
                                           run_at + WINDOW_LAG, client=client)
        for m in match_legs(base_breakdown, transfers, payto_hints):
            rows.append({
                "run_at": meta.get("run_at"), "leg_index": m["leg_index"],
                "tx_hash": m["tx_hash"], "to_addr": m["to"],
                "amount_usdc": m["amount_usdc"], "wallet": wallet.lower(),
                "network": "base", "method": m["method"], "verified_at": now,
            })
        marker_wallet = wallet.lower()

    if stacks_legs:
        own = client is None
        client = client or httpx.AsyncClient(timeout=20.0)
        try:
            swallet = stacks_run_wallet(meta, fallbacks)
            for m in await verify_stacks_legs(stacks_legs, swallet, client):
                rows.append({
                    "run_at": meta.get("run_at"), "leg_index": m["leg_index"],
                    "tx_hash": m["tx_hash"], "to_addr": m["to"],
                    "amount_usdc": m["amount_usdc"], "wallet": m["wallet"],
                    "network": "stacks", "method": m["method"], "verified_at": now,
                })
            marker_wallet = marker_wallet or swallet
        finally:
            if own:
                await client.aclose()

    if marker_wallet is None and not stacks_legs:
        return []
    rows.append({
        "run_at": meta.get("run_at"), "leg_index": MARKER_LEG,
        "tx_hash": None, "to_addr": None, "amount_usdc": None,
        "wallet": marker_wallet, "network": "stacks" if not wallet else "base",
        "method": "checked", "verified_at": now,
    })
    return rows


def needs_check(meta: dict, existing: dict[tuple[str, int], dict],
                now: Optional[datetime] = None) -> bool:
    """A run needs (re)checking if it has paid legs and either was never
    checked, or was checked >RECHECK_AFTER ago with at least one paid leg
    still unmatched (transfers can lag a very late settle)."""
    breakdown = (meta.get("receipt") or {}).get("breakdown") or []
    legs = paid_legs(breakdown)
    if not legs:
        return False
    key = run_key(meta.get("run_at"))
    marker = existing.get((key, MARKER_LEG))
    if marker is None:
        return True
    if all((key, i) in existing for i, _ in legs):
        return False
    checked = _parse_ts(marker.get("verified_at"))
    now = now or datetime.now(timezone.utc)
    return bool(checked) and (now - checked) > RECHECK_AFTER


_status: dict = {"last_cycle_at": None, "last_error": None,
                 "unchecked_runs": None, "oldest_unchecked_days": None}


def unchecked(metas: Iterable[dict], checked_keys: Iterable[str],
              now: Optional[datetime] = None) -> tuple[int, Optional[float]]:
    """(count, age in days of the oldest) of paid runs never checked. PURE."""
    now = now or datetime.now(timezone.utc)
    done = set(checked_keys)
    ages = []
    for m in metas:
        if not paid_legs((m.get("receipt") or {}).get("breakdown") or []):
            continue
        at = _parse_ts(m.get("run_at"))
        if at and run_key(m.get("run_at")) not in done:
            ages.append((now - at).total_seconds() / 86400)
    return len(ages), (round(max(ages), 1) if ages else None)


def status() -> dict:
    """For /health. `stale` = a paid run has waited over a week for its check."""
    return {**_status,
            "stale": (_status["oldest_unchecked_days"] or 0) > STALE_AFTER_DAYS}


async def verify_pending(limit: int = VERIFY_RUNS_PER_CYCLE) -> int:
    """One verification cycle: newest runs first, up to `limit`. Returns rows
    written. Imports Supabase helpers lazily so the pure parts stay import-
    light for tests."""
    from gateway.services import supabase as sb
    from gateway.routes.ledger import _flagship_addresses  # allowlist

    if not sb.sb_enabled():
        return 0
    metas = await sb.fetch_flagship_runs(limit=200)
    existing = await sb.fetch_leg_verifications()
    hints = await sb.fetch_payto_hints()
    todo = [m for m in metas if needs_check(m, existing)][:limit]
    checked = {k for k, i in existing if i == MARKER_LEG}
    written = 0
    _status["last_error"] = None
    async with httpx.AsyncClient(timeout=20.0) as client:
        for meta in todo:
            try:
                rows = await verify_run(meta, _flagship_addresses(), hints, client)
            except Exception as e:      # RPC hiccup — try again next cycle
                logger.warning(f"[leg-verifier] {meta.get('run_at')}: {e}")
                _status["last_error"] = f"{meta.get('run_at')}: {str(e)[:160]}"
                continue
            if rows and await sb.upsert_leg_verifications(rows):
                written += len(rows)
                checked.add(run_key(meta.get("run_at")))
                logger.info(f"[leg-verifier] {meta.get('run_at')}: "
                            f"{len(rows) - 1} leg(s) chain-verified")
    n, oldest = unchecked(metas, checked)
    _status.update(last_cycle_at=datetime.now(timezone.utc).isoformat(),
                   unchecked_runs=n, oldest_unchecked_days=oldest)
    if (oldest or 0) > STALE_AFTER_DAYS:
        logger.error(f"[leg-verifier] {n} paid run(s) unchecked, oldest {oldest} days")
    return written


async def verify_loop() -> None:
    """Background verifier — register in main.py's lifespan. First pass runs
    shortly after boot so a fresh deploy backfills without waiting a cycle."""
    await asyncio.sleep(90)
    while True:
        try:
            n = await verify_pending()
            if n:
                from gateway.routes.ledger import _invalidate_ledger_cache
                _invalidate_ledger_cache()
        except Exception as e:  # pragma: no cover
            logger.warning(f"[leg-verifier] cycle failed: {e}")
        await asyncio.sleep(VERIFY_INTERVAL_SECONDS)
