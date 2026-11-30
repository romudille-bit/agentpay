"""
— chain verification of off-gateway receipt legs.

Covers the PURE parts: the matcher (hash → amount+payTo → amount, consuming
transfers), needs_check, and the ledger view's three-way label + totals.
The RPC I/O is exercised by tools/verify_ledger_legs.py against Base.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from gateway.routes import ledger
from gateway.services import leg_verifier as lv


WALLET = "0x" + "a" * 40
SELLER = "0x" + "c" * 40
OTHER = "0x" + "d" * 40


def _t(value: int, to: str = SELLER, h: str = "0xt1") -> dict:
    return {"to": to, "value": str(value), "hash": h, "timeStamp": "1"}


# ── match_legs ───────────────────────────────────────────────────────────────

def test_match_by_hash_wins_and_consumes():
    breakdown = [
        {"tool": "https://s.example/a", "cost": "$0.01", "tx_hash": "0xAAA"},
        {"tool": "https://s.example/b", "cost": "$0.01"},
    ]
    transfers = [_t(10_000, h="0xaaa"), _t(10_000, h="0xbbb")]
    out = lv.match_legs(breakdown, transfers)
    assert [(r["leg_index"], r["method"], r["tx_hash"]) for r in out] == [
        (1, "hash", "0xaaa"),
        (2, "amount", "0xbbb"),       # the hash-matched transfer was consumed
    ]


def test_match_by_amount_and_payto_before_amount_only():
    breakdown = [
        {"tool": "https://s.example/a", "cost": "$0.005"},   # seller known
        {"tool": "https://u.example/b", "cost": "$0.005"},   # seller unknown
    ]
    transfers = [_t(5_000, to=OTHER, h="0x1"), _t(5_000, to=SELLER, h="0x2")]
    out = lv.match_legs(breakdown, transfers, {"https://s.example/a": SELLER})
    assert {r["leg_index"]: (r["method"], r["tx_hash"]) for r in out} == {
        1: ("amount+payto", "0x2"),
        2: ("amount", "0x1"),
    }


def test_no_force_match_on_amount_mismatch():
    breakdown = [{"tool": "https://s.example/a", "cost": "$0.02"}]
    assert lv.match_legs(breakdown, [_t(10_000)]) == []


def test_free_legs_are_skipped_and_indices_are_receipt_positions():
    breakdown = [
        {"tool": "token_price", "cost": "$0.000"},
        {"tool": "https://s.example/a", "cost": "$0.01"},
    ]
    out = lv.match_legs(breakdown, [_t(10_000, h="0x9")])
    assert out == [{"leg_index": 2, "tx_hash": "0x9", "to": SELLER,
                    "amount_usdc": "0.01", "method": "amount"}]


def test_one_transfer_backs_at_most_one_leg():
    breakdown = [{"tool": "x", "cost": "$0.01"}, {"tool": "y", "cost": "$0.01"}]
    out = lv.match_legs(breakdown, [_t(10_000, h="0x1")])
    assert len(out) == 1


# ── needs_check ──────────────────────────────────────────────────────────────

def _meta(run_at="2026-08-20T06:00:00+00:00", legs=1, wallet=WALLET):
    return {"run_at": run_at, "wallet": wallet,
            "objective": {"kind": "probe_sweep"},
            "receipt": {"breakdown": [{"tool": f"https://s.example/{i}", "cost": "$0.01"}
                                      for i in range(legs)]}}


def test_needs_check_never_checked():
    assert lv.needs_check(_meta(), {}) is True


def test_needs_check_all_matched_is_done():
    m = _meta(legs=2)
    k = lv.run_key(m["run_at"])
    existing = {(k, -1): {"verified_at": "2026-08-20T07:00:00+00:00"},
                (k, 1): {}, (k, 2): {}}
    assert lv.needs_check(m, existing) is False


def test_needs_check_rechecks_stale_partial():
    m = _meta(legs=2)
    k = lv.run_key(m["run_at"])
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()
    assert lv.needs_check(m, {(k, -1): {"verified_at": old}, (k, 1): {}}) is True
    assert lv.needs_check(m, {(k, -1): {"verified_at": fresh}, (k, 1): {}}) is False


def test_needs_check_no_paid_legs():
    assert lv.needs_check({"run_at": "2026-08-20T06:00:00+00:00",
                           "receipt": {"breakdown": [{"tool": "t", "cost": "$0"}]}}, {}) is False


def test_run_key_normalises_fractional_digits():
    assert lv.run_key("2026-08-20T06:00:00.12345+00:00") == lv.run_key("2026-08-20T06:00:00.123450+00:00")


def test_parse_ts_accepts_any_fraction_length_on_all_pythons():
    # PostgREST emits 1–6 fractional digits; py3.10 fromisoformat only takes 3/6.
    for s in ("2026-08-20T06:00:00.5+00:00", "2026-08-20T06:00:00.12345+00:00",
              "2026-08-20T06:00:00.1234567+00:00", "2026-08-20T06:00:00Z",
              "2026-08-20T06:00:00.25Z", "2026-08-20T06:00:00"):
        d = lv._parse_ts(s)
        assert d is not None and d.tzinfo is not None, s
    assert lv._parse_ts("2026-08-20T06:00:00.5+00:00").microsecond == 500_000
    assert lv._parse_ts("2026-08-20T06:00:00.1234567+00:00").microsecond == 123_456
    assert lv._parse_ts("not a date") is None


def test_run_wallet_prefers_meta_then_fallback():
    assert lv.run_wallet({"wallet": WALLET}, ["0x" + "f" * 40]) == WALLET
    assert lv.run_wallet({"wallet": "GABC"}, ["GABC", "0x" + "f" * 40]) == "0x" + "f" * 40
    assert lv.run_wallet({}, []) is None


# ── ledger view: three-way label + totals ───────────────────────────────────

def _breakdown():
    return [
        {"tool": "pre_trade_check", "cost": "$0.01", "tx_hash": "0xgw", "network": "eip155:8453"},
        {"tool": "https://s.example/a", "cost": "$0.01", "network": "eip155:8453"},
        {"tool": "https://s.example/b", "cost": "$0.01", "network": "eip155:8453"},
    ]


def test_view_labels_gateway_chain_and_attested():
    vlegs = Counter({("0xgw", Decimal("0.01")): 1})
    chain = {2: {"tx_hash": "0xchain", "amount_usdc": "0.01", "method": "amount+payto"}}
    view = ledger._run_view_from_breakdown(_breakdown(), Decimal("0.25"), vlegs, chain)
    labels = [(p["verification"], p["verification_method"]) for p in view["paid_calls"]]
    assert labels == [("onchain", "gateway"),
                      ("onchain_chain", "chain:amount+payto"),
                      ("agent_attested", None)]
    assert view["paid_calls"][1]["tx_hash"] == "0xchain"
    assert view["paid_calls"][1]["explorer_url"].endswith("/tx/0xchain")
    assert view["paid_calls"][2]["explorer_url"] is None
    assert view["verified_spent_usdc"] == "0.02"
    assert view["chain_verified_spent_usdc"] == "0.01"
    assert view["attested_spent_usdc"] == "0.01"
    assert view["has_chain_verified_spend"] is True


def test_view_ignores_chain_row_with_mismatched_amount():
    chain = {2: {"tx_hash": "0xchain", "amount_usdc": "0.05", "method": "amount"}}
    view = ledger._run_view_from_breakdown(_breakdown(), Decimal("0.25"), Counter(), chain)
    assert view["paid_calls"][1]["verification"] == "agent_attested"
    assert view["paid_calls"][1]["tx_hash"] is None


def test_view_checked_run_marks_unmatched_leg_no_settlement_found():
    """once the verifier has checked a run (marker row -1 present),
    an unmatched paid leg is 'no_settlement_found' — booked fail-closed, never
    settled — not 'agent_attested' (which now means 'not checked yet')."""
    chain = {-1: {"method": "checked"},
             2: {"tx_hash": "0xchain", "amount_usdc": "0.01", "method": "amount"}}
    view = ledger._run_view_from_breakdown(_breakdown(), Decimal("0.25"), Counter(), chain)
    labels = [p["verification"] for p in view["paid_calls"]]
    assert labels == ["no_settlement_found", "onchain_chain", "no_settlement_found"]
    assert view["unsettled_spent_usdc"] == "0.02"
    assert view["unsettled_paid_count"] == 2
    assert view["attested_spent_usdc"] == "0.00"
    assert view["has_unsettled_spend"] is True
    assert view["paid_calls"][0]["explorer_url"] is None


def test_synthesize_uses_chain_index_for_its_run():
    meta = {"run_at": "2026-08-20T06:00:00.5+00:00",
            "objective": {"kind": "probe_sweep", "cap_usdc": "0.50"},
            "receipt": {"breakdown": _breakdown()[1:]}}
    k = lv.run_key(meta["run_at"])
    chain_index = {(k, 1): {"tx_hash": "0x1", "amount_usdc": "0.01", "method": "hash"},
                   (k, -1): {"method": "checked"},
                   (lv.run_key("2026-08-21T06:00:00+00:00"), 2): {"tx_hash": "0xother", "amount_usdc": "0.01", "method": "hash"}}
    runs: list = []
    ledger.synthesize_offgateway_runs(runs, [meta], chain_index=chain_index)
    calls = runs[0]["paid_calls"]
    assert calls[0]["verification"] == "onchain_chain"
    # This run WAS checked (marker present) → unmatched leg = no settlement
    # found; the other run's row is not applied to it.
    assert calls[1]["verification"] == "no_settlement_found"


def test_totals_split_gateway_chain_attested_unsettled():
    data = {"runs": [
        {"spent_usdc": "0.04", "attested_spent_usdc": "0.01",
         "chain_verified_spent_usdc": "0.01", "attested_paid_count": 1,
         "unsettled_spent_usdc": "0.01", "unsettled_paid_count": 1,
         "paid_count": 4, "free_count": 0},
        {"spent_usdc": "0.02", "paid_count": 2, "free_count": 4},   # pure payment_logs run
    ]}
    ledger._recompute_totals(data)
    t = data["totals"]
    assert t["spent_usdc"] == "0.06"
    assert t["unsettled_spent_usdc"] == "0.01"
    assert t["settled_spent_usdc"] == "0.05"
    assert t["verified_spent_usdc"] == "0.04"          # spent − attested − unsettled
    assert t["chain_verified_spent_usdc"] == "0.01"
    assert t["gateway_verified_spent_usdc"] == "0.03"
    assert t["attested_spent_usdc"] == "0.01"
    assert t["attested_paid_calls"] == 1
    assert t["unsettled_paid_calls"] == 1
    assert t["verified_share"] == "0.667"
    assert t["verified_share_of_settled"] == "0.800"


# ── Stacks legs ────────────────────────────────────────────────────

import json

import httpx
import pytest
import respx

from gateway.config import settings

PAYEE = "SP23XKWSEQ9D4CVPT0H39N2TYVEE5AJECPKW6CZ3C"
PAYER = "SP1RGEE1XD949A8FFSTV9Q0KHE71N0HHW1TDXRSCB"
SBTC_MAIN = "SM3VDXK3WZZSA84XXFKAFAF15NNZX32CTSG82JFQ4.sbtc-token"
TXID = "ab" * 32


def _hiro_tx(txid=TXID, status="success", recipient=PAYEE, sender=PAYER,
             contract=SBTC_MAIN, fn="transfer", sats=13):
    return {
        "tx_id": "0x" + txid, "tx_status": status, "tx_type": "contract_call",
        "sender_address": sender,
        "contract_call": {
            "contract_id": contract, "function_name": fn,
            "function_args": [
                {"repr": f"u{sats}", "type": "uint"},
                {"repr": f"'{sender}", "type": "principal"},
                {"repr": f"'{recipient}", "type": "principal"},
                {"repr": "(some 0x30)", "type": "(optional (buff 34))"},
            ],
        },
    }


def test_stacks_tx_matches_confirmed_transfer_to_payee():
    m = lv.stacks_tx_matches(_hiro_tx(), TXID, payee=PAYEE, contract=SBTC_MAIN, wallet=PAYER)
    assert m == {"to": PAYEE, "sender": PAYER, "amount_sats": 13}


@pytest.mark.parametrize("bad", [
    dict(status="pending"), dict(status="abort_by_post_condition"),
    dict(recipient=PAYER), dict(fn="transfer-memo"), dict(contract="SP1.other"),
    dict(txid="cd" * 32),
])
def test_stacks_tx_matches_rejects(bad):
    assert lv.stacks_tx_matches(_hiro_tx(**bad), TXID, payee=PAYEE, contract=SBTC_MAIN) is None


def test_stacks_tx_matches_wallet_binding():
    assert lv.stacks_tx_matches(_hiro_tx(), TXID, payee=PAYEE, contract=SBTC_MAIN,
                                wallet=PAYEE) is None
    assert lv.stacks_tx_matches(_hiro_tx(), TXID, payee=PAYEE, contract=SBTC_MAIN,
                                wallet=None) is not None


def test_stacks_run_wallet_sources():
    assert lv.stacks_run_wallet({"stacks_wallet": PAYER}, []) == PAYER
    assert lv.stacks_run_wallet({"wallet": PAYER}, []) == PAYER
    assert lv.stacks_run_wallet({"wallet": WALLET}, [WALLET, PAYER]) == PAYER
    assert lv.stacks_run_wallet({}, [WALLET]) is None


@pytest.mark.asyncio
async def test_verify_run_stacks_leg_via_hiro(monkeypatch):
    monkeypatch.setattr(settings, "STACKS_NETWORK", "mainnet")
    monkeypatch.setattr(settings, "STACKS_HIRO_API", "")
    monkeypatch.setattr(settings, "STACKS_SBTC_CONTRACT", "")
    monkeypatch.setattr(settings, "STACKS_GATEWAY_ADDRESS", PAYEE)
    meta = {"run_at": "2026-10-01T12:00:00+00:00", "stacks_wallet": PAYER,
            "receipt": {"breakdown": [
                {"tool": "pre_trade_check", "cost": "$0.01", "tx_hash": TXID, "network": "stacks"},
                {"tool": "token_price", "cost": "$0", "network": "stacks"},
            ]}}
    with respx.mock:
        respx.get(f"https://api.hiro.so/extended/v1/tx/0x{TXID}").mock(
            return_value=httpx.Response(200, json=_hiro_tx()))
        rows = await lv.verify_run(meta, [])
    legs = [r for r in rows if r["leg_index"] != lv.MARKER_LEG]
    assert len(legs) == 1
    assert legs[0]["leg_index"] == 1 and legs[0]["method"] == "hiro"
    assert legs[0]["network"] == "stacks" and legs[0]["to_addr"] == PAYEE
    assert legs[0]["amount_usdc"] == "0.01" and legs[0]["wallet"] == PAYER
    marker = [r for r in rows if r["leg_index"] == lv.MARKER_LEG][0]
    assert marker["network"] == "stacks" and marker["method"] == "checked"


@pytest.mark.asyncio
async def test_verify_run_stacks_unconfirmed_leg_stays_unverified(monkeypatch):
    monkeypatch.setattr(settings, "STACKS_NETWORK", "mainnet")
    monkeypatch.setattr(settings, "STACKS_HIRO_API", "")
    monkeypatch.setattr(settings, "STACKS_SBTC_CONTRACT", "")
    monkeypatch.setattr(settings, "STACKS_GATEWAY_ADDRESS", PAYEE)
    meta = {"run_at": "2026-10-01T12:00:00+00:00",
            "receipt": {"breakdown": [
                {"tool": "pre_trade_check", "cost": "$0.01", "tx_hash": TXID, "network": "stacks"}]}}
    with respx.mock:
        respx.get(f"https://api.hiro.so/extended/v1/tx/0x{TXID}").mock(
            return_value=httpx.Response(200, json=_hiro_tx(status="pending")))
        rows = await lv.verify_run(meta, [])
    assert [r["leg_index"] for r in rows] == [lv.MARKER_LEG]


def test_ledger_stacks_network_and_explorer():
    assert ledger._norm_network("stacks-mainnet") == "stacks"
    assert ledger._norm_network("stacks:1") == "stacks"
    assert ledger._norm_network("stacks-testnet") == "stacks-testnet"
    assert ledger._explorer_url("stacks", TXID) == \
        f"https://explorer.hiro.so/txid/0x{TXID}?chain=mainnet"
    assert ledger._explorer_url("stacks-testnet", "0x" + TXID) == \
        f"https://explorer.hiro.so/txid/0x{TXID}?chain=testnet"


# ── block search, chunked logs, RPC fallback ────────────────────────────────

class _Chain:
    """2 s blocks up to SWITCH, 0.2 s after: the change that broke a fixed
    block-time estimate."""
    SWITCH, LATEST, T0 = 1_000_000, 3_000_000, 1_700_000_000

    def __init__(self):
        self.calls = 0

    def ts(self, n: int) -> int:
        slow = min(n, self.SWITCH)
        return self.T0 + slow * 2 + (n - slow) // 5

    async def ts_of(self, n: int) -> int:
        self.calls += 1
        return self.ts(n)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [2_999_990, 2_400_000, 1_000_003, 999_000, 12, 0])
async def test_block_at_finds_first_block_at_or_after_ts(target):
    chain = _Chain()
    ts = chain.ts(target)
    got = await lv.block_at(ts, chain.LATEST, chain.ts_of)
    assert chain.ts(got) >= ts and (got == 0 or chain.ts(got - 1) < ts)
    assert chain.calls < 120


@pytest.mark.asyncio
async def test_block_at_future_ts_is_latest():
    chain = _Chain()
    assert await lv.block_at(chain.ts(chain.LATEST) + 60, chain.LATEST, chain.ts_of) \
        == chain.LATEST


EVM_PAYER = "0x" + "c5" * 20


def _rpc_handler(chain, logs_by_block, seen):
    def handler(request):
        body = json.loads(request.content)
        m, p = body["method"], body["params"]
        if m == "eth_blockNumber":
            res = hex(chain.LATEST)
        elif m == "eth_getBlockByNumber":
            res = {"timestamp": hex(chain.ts(int(p[0], 16)))}
        else:
            lo, hi = int(p[0]["fromBlock"], 16), int(p[0]["toBlock"], 16)
            seen.append((lo, hi))
            res = [l for b, l in logs_by_block.items() if lo <= b <= hi]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": res})
    return handler


def _log(block, value, tx):
    return {"blockNumber": hex(block), "data": hex(value), "transactionHash": tx,
            "topics": [lv.TRANSFER_TOPIC, "0x" + "0" * 24 + EVM_PAYER[2:],
                       "0x" + "0" * 24 + "ab" * 20]}


@pytest.mark.asyncio
async def test_wallet_transfers_reads_the_window_in_chunks(monkeypatch):
    chain = _Chain()
    monkeypatch.setattr(settings, "BASE_RPC_URL", "https://rpc.one")
    monkeypatch.setattr(settings, "BASE_RPC_FALLBACK_URLS", "")
    lv._preferred_url.clear()
    inside, outside = 2_500_000, 2_700_000
    logs = {inside: _log(inside, 5000, "0xaa"), outside: _log(outside, 7000, "0xbb")}
    start = datetime.fromtimestamp(chain.ts(inside) - 600, tz=timezone.utc)
    end = start + timedelta(hours=3)          # ~54,000 blocks at 0.2 s
    seen: list = []
    with respx.mock:
        respx.post("https://rpc.one").mock(side_effect=_rpc_handler(chain, logs, seen))
        out = await lv.wallet_transfers(EVM_PAYER, start, end)
    assert [t["hash"] for t in out] == ["0xaa"] and out[0]["value"] == "5000"
    assert len(seen) > 1 and all(hi - lo < lv.LOGS_CHUNK_BLOCKS for lo, hi in seen)
    assert seen[0][0] <= inside <= seen[-1][1] < outside


@pytest.mark.asyncio
async def test_rpc_falls_back_when_the_first_url_refuses_logs(monkeypatch):
    chain = _Chain()
    monkeypatch.setattr(settings, "BASE_RPC_URL", "https://rpc.one")
    monkeypatch.setattr(settings, "BASE_RPC_FALLBACK_URLS", "https://rpc.two")
    monkeypatch.setattr(lv, "RPC_BACKOFF_SECONDS", 0)
    lv._preferred_url.clear()
    handler = _rpc_handler(chain, {}, [])

    def one(request):
        if json.loads(request.content)["method"] == "eth_getLogs":
            return httpx.Response(429)
        return handler(request)

    with respx.mock:
        first = respx.post("https://rpc.one").mock(side_effect=one)
        second = respx.post("https://rpc.two").mock(side_effect=handler)
        async with httpx.AsyncClient() as client:
            assert await lv._rpc(client, "eth_getLogs", [{"fromBlock": "0x1", "toBlock": "0x2"}]) == []
            n = first.call_count
            await lv._rpc(client, "eth_getLogs", [{"fromBlock": "0x1", "toBlock": "0x2"}])
    assert n == lv.RPC_RETRIES and second.call_count == 2
    assert first.call_count == n        # the URL that answered is tried first next time


def test_unchecked_counts_only_paid_runs_without_a_marker():
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    paid = {"receipt": {"breakdown": [{"tool": "u", "cost": "0.01"}]}}
    metas = [{**paid, "run_at": "2026-11-20T00:00:00+00:00"},
             {**paid, "run_at": "2026-11-29T00:00:00+00:00"},
             {"run_at": "2026-11-01T00:00:00+00:00", "receipt": {"breakdown": []}}]
    assert lv.unchecked(metas, [lv.run_key("2026-11-29T00:00:00+00:00")], now) == (1, 10.0)
    assert lv.unchecked(metas, [lv.run_key(m["run_at"]) for m in metas], now) == (0, None)
