"""
test_base.py — Tests for gateway/base.py CDP Mode A response validation.

Focused on the schema validation added in Tier 2 #19. Mode A is the
CDP-facilitator settlement path; CDP has occasionally returned
{"success": True} with missing or malformed transaction/payer/network
fields, and the gateway used to silently propagate those empty values
as receipts — making the paid call look successful even though the
on-chain proof was unrecoverable. This file pins the shape checks.

Mode B (direct on-chain via JSON-RPC) is exercised by the existing
production test wallet and is out of scope for these unit tests.
"""

import base64
import json

import httpx
import pytest
import respx

from gateway.base import settle_base_payment


# Canonical EVM-shaped values
VALID_TX_HASH = "0x" + "a" * 64           # 66 chars total — passes shape check
VALID_PAYER   = "0x" + "b" * 40           # 42 chars total — passes shape check
VALID_NETWORK = "eip155:8453"             # CAIP-2 Base mainnet
PAYTO         = "0x" + "c" * 40

CDP_URL = "https://api.cdp.coinbase.com/platform/v2/x402"


def _mode_a_signature_header() -> str:
    """A Mode A PAYMENT-SIGNATURE: base64-encoded JSON with no tx_hash key.

    The presence of `payload` (an EIP-3009 signature object) and absence
    of `tx_hash` is what tells settle_base_payment to take the CDP route
    instead of the direct on-chain Mode B route.
    """
    payload = {"payload": {"signature": "0xfake", "from": VALID_PAYER}}
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _payment_requirements() -> dict:
    return {
        "amount": "1000",
        "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "network": VALID_NETWORK,
        "payTo": PAYTO,
    }


# ── Mode A schema validation (Tier 2 #19) ────────────────────────────────────

class TestModeASchemaValidation:

    @pytest.mark.asyncio
    async def test_happy_path(self):
        """Valid CDP response → success returned with all fields populated."""
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(200, json={
                    "success": True,
                    "transaction": VALID_TX_HASH,
                    "payer": VALID_PAYER,
                    "network": VALID_NETWORK,
                })
            )
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert result["success"] is True
        assert result["tx_hash"] == VALID_TX_HASH
        assert result["payer"] == VALID_PAYER
        assert result["network"] == VALID_NETWORK
        assert result["reason"] == "ok"

    @pytest.mark.asyncio
    async def test_missing_transaction_key_rejected(self):
        """CDP returned success=true but no transaction key — fail closed."""
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(200, json={
                    "success": True,
                    # transaction key omitted
                    "payer": VALID_PAYER,
                    "network": VALID_NETWORK,
                })
            )
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert result["success"] is False
        assert result["reason"] == "cdp_malformed_transaction"

    @pytest.mark.asyncio
    async def test_malformed_transaction_hash_rejected(self):
        """transaction is too short — must be 66 chars (0x + 64 hex)."""
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(200, json={
                    "success": True,
                    "transaction": "0xabc",                      # too short
                    "payer": VALID_PAYER,
                    "network": VALID_NETWORK,
                })
            )
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert result["success"] is False
        assert result["reason"] == "cdp_malformed_transaction"

    @pytest.mark.asyncio
    async def test_transaction_missing_0x_prefix_rejected(self):
        """transaction is the right length but missing 0x prefix."""
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(200, json={
                    "success": True,
                    "transaction": "a" * 66,                     # no 0x
                    "payer": VALID_PAYER,
                    "network": VALID_NETWORK,
                })
            )
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert result["success"] is False
        assert result["reason"] == "cdp_malformed_transaction"

    @pytest.mark.asyncio
    async def test_malformed_payer_rejected(self):
        """payer should be 0x + 40 hex (42 chars total)."""
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(200, json={
                    "success": True,
                    "transaction": VALID_TX_HASH,
                    "payer": "0xshort",                          # too short
                    "network": VALID_NETWORK,
                })
            )
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert result["success"] is False
        assert result["reason"] == "cdp_malformed_payer"

    @pytest.mark.asyncio
    async def test_missing_network_rejected(self):
        """network field is required."""
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(200, json={
                    "success": True,
                    "transaction": VALID_TX_HASH,
                    "payer": VALID_PAYER,
                    # network key omitted
                })
            )
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert result["success"] is False
        assert result["reason"] == "cdp_missing_network"

    @pytest.mark.asyncio
    async def test_empty_string_network_rejected(self):
        """network is present but an empty string — also reject."""
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(200, json={
                    "success": True,
                    "transaction": VALID_TX_HASH,
                    "payer": VALID_PAYER,
                    "network": "",
                })
            )
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert result["success"] is False
        assert result["reason"] == "cdp_missing_network"


# ── Sanity: CDP failure path is unaffected ──────────────────────────────────

class TestModeAFailurePath:

    @pytest.mark.asyncio
    async def test_cdp_returns_success_false(self):
        """When CDP returns {success: false, errorReason: ...}, we propagate
        the error reason without going through the schema-validation path."""
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(200, json={
                    "success": False,
                    "errorReason": "insufficient_balance",
                })
            )
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert result["success"] is False
        assert result["reason"] == "insufficient_balance"

    @pytest.mark.asyncio
    async def test_cdp_http_5xx(self):
        """CDP returned 502 → fail closed, don't try to parse JSON body."""
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(502, text="Bad Gateway")
            )
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert result["success"] is False
        assert "facilitator_http_502" in result["reason"]


# ── Mode B replay-check cutover (PR #13e) ─────────────────────────────────────
#
# After cutover, the replay check on Base Mode B reads from Supabase first
# (composite PK on tx_hash, network) and falls back to the in-memory set if
# Supabase says "not consumed" or is unreachable. These tests pin both
# paths.

def _mode_b_signature_header(tx_hash: str, payer: str) -> str:
    """Mode B PAYMENT-SIGNATURE: base64-encoded JSON with tx_hash key.

    The presence of `tx_hash` is what tells settle_base_payment to take
    the direct-on-chain Mode B path instead of routing through CDP.
    """
    payload = {"tx_hash": tx_hash, "payer": payer}
    return base64.b64encode(json.dumps(payload).encode()).decode()


# ── verify_base_tx: overpayment observability (Phase 0.2) ────────────────────

TRANSFER_SIG = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
RPC_URL = "https://rpc.test.invalid"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
OTHER_TOKEN = "0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef"


def _rpc_mock(receipt: dict, mined_seconds_ago: float | None = 60):
    """Answer the receipt call and the block call the age check makes.
    mined_seconds_ago=None makes the block unreadable."""
    import json as _json
    import time as _time

    def _answer(request):
        method = _json.loads(request.content)["method"]
        if method == "eth_getBlockByNumber":
            block = (None if mined_seconds_ago is None else
                     {"timestamp": hex(int(_time.time() - mined_seconds_ago))})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": block})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": receipt})
    return _answer


def _receipt(transferred: int, emitter: str = USDC) -> dict:
    """eth_getTransactionReceipt result with one matching Transfer log.

    `emitter` is the contract that logged it — the field that decides whether
    real USDC moved or some other token did.
    """
    return {
        "status": "0x1",
        "blockNumber": "0x1234",
        "logs": [{
            "address": emitter,
            "topics": [
                TRANSFER_SIG,
                "0x" + VALID_PAYER.lower().lstrip("0x").zfill(64),
                "0x" + PAYTO.lower().lstrip("0x").zfill(64),
            ],
            "data": "0x" + format(transferred, "x").zfill(64),
        }],
    }


class TestVerifyBaseTxOverpayment:
    """Overpayments > 2x required verify but carry an `overpaid` flag,
    mirroring the Stellar path."""

    async def _run(self, transferred: int, required: int,
                   emitter: str = USDC, asset: str = USDC) -> dict:
        from gateway.base import verify_base_tx
        with respx.mock:
            respx.post(RPC_URL).mock(side_effect=_rpc_mock(_receipt(transferred, emitter)))
            return await verify_base_tx(
                tx_hash=VALID_TX_HASH,
                payer=VALID_PAYER,
                required_amount_atomic=required,
                pay_to=PAYTO,
                rpc_url=RPC_URL,
                usdc_contract=asset,
            )

    @pytest.mark.asyncio
    async def test_10x_overpay_verifies_with_flag(self):
        result = await self._run(transferred=10_000, required=1_000)
        assert result["success"] is True
        assert result.get("overpaid") is True

    @pytest.mark.asyncio
    async def test_exact_amount_has_no_flag(self):
        result = await self._run(transferred=1_000, required=1_000)
        assert result["success"] is True
        assert "overpaid" not in result

    @pytest.mark.asyncio
    async def test_underpay_still_rejected(self):
        result = await self._run(transferred=500, required=1_000)
        assert result["success"] is False
        assert "insufficient_transfer" in result["reason"]


class TestModeBReplayCutover:

    @pytest.mark.asyncio
    async def test_supabase_says_replay_rejects_before_rpc(self, monkeypatch):
        """If Supabase reports the tx_hash as already consumed on this
        network, Mode B must reject as replay BEFORE making the JSON-RPC
        eth_getTransactionReceipt call. Cheaper, and means a Railway
        redeploy that wipes _used_base_tx_hashes can still catch replays.
        """
        import gateway.base as base_mod
        monkeypatch.setattr(base_mod.sb, "sb_enabled", lambda: True)

        rpc_calls = []
        async def fake_rpc(*args, **kwargs):
            rpc_calls.append(1)
            raise AssertionError("verify_base_tx should not have been called")
        monkeypatch.setattr(base_mod, "verify_base_tx", fake_rpc)

        async def supabase_says_consumed(tx, net):
            assert net == "base-mainnet"
            return True
        monkeypatch.setattr(
            base_mod.sb, "is_tx_hash_consumed", supabase_says_consumed
        )

        result = await settle_base_payment(
            _mode_b_signature_header(VALID_TX_HASH, VALID_PAYER),
            _payment_requirements(),
        )
        assert result["success"] is False
        assert result["reason"] == "replay_attack"
        assert rpc_calls == []  # short-circuited before RPC

    @pytest.mark.asyncio
    async def test_supabase_clean_falls_through_to_rpc(self, monkeypatch):
        """When Supabase says not-consumed and in-memory has no record,
        Mode B proceeds with the JSON-RPC receipt check normally.
        """
        import gateway.base as base_mod
        monkeypatch.setattr(base_mod.sb, "sb_enabled", lambda: True)

        # Make sure in-memory set is empty so we're testing the
        # Supabase-clean-AND-memory-clean path
        base_mod._used_base_tx_hashes.pop(VALID_TX_HASH, None)

        async def supabase_says_clean(tx, net):
            return False
        async def supabase_record(tx, net):
            return True
        monkeypatch.setattr(
            base_mod.sb, "is_tx_hash_consumed", supabase_says_clean
        )
        monkeypatch.setattr(
            base_mod.sb, "record_tx_hash", supabase_record
        )

        async def fake_verify(**kwargs):
            return {
                "success": True, "tx_hash": kwargs["tx_hash"],
                "payer": kwargs["payer"], "network": "", "reason": "ok",
            }
        monkeypatch.setattr(base_mod, "verify_base_tx", fake_verify)

        result = await settle_base_payment(
            _mode_b_signature_header(VALID_TX_HASH, VALID_PAYER),
            _payment_requirements(),
        )
        assert result["success"] is True
        assert result["tx_hash"] == VALID_TX_HASH
        # In-memory set was updated as a cache for graceful degradation
        assert VALID_TX_HASH in base_mod._used_base_tx_hashes


# ── PAYMENT-REQUIRED outputSchema (Bazaar indexing) ───────────────────────────
#
# Coinbase's Bazaar reads `accepts[0].outputSchema` from the PAYMENT-REQUIRED
# header on the first Base mainnet payment through the CDP facilitator to
# auto-index the tool. Without it the listing shows price but no shape.
# These tests pin the header shape and the non-mutation invariant on the
# caller's requirements dict.

from gateway.base import build_payment_required_header, build_payment_requirements


def _sample_requirements() -> dict:
    return build_payment_requirements(
        amount_usdc="0.001",
        pay_to=PAYTO,
        resource_url="https://agentpay.tools/tools/token_price",
        network="base-mainnet",
    )


def _sample_output_schema() -> dict:
    return {
        "input": {
            "type": "object",
            "properties": {"symbol": {"type": "string"}},
            "required": ["symbol"],
        },
        "output": {"symbol": "ETH", "price_usd": 2069.73, "source": "coingecko"},
    }


class TestPaymentRequiredHeader:

    def test_output_schema_embedded_in_accepts_entry(self):
        """outputSchema lives inside accepts[0], not at payload top level —
        this is the shape Bazaar's indexer reads."""
        header = build_payment_required_header(
            requirements=_sample_requirements(),
            resource_url="https://agentpay.tools/tools/token_price",
            tool_description="Get current USD price",
            output_schema=_sample_output_schema(),
        )
        decoded = json.loads(base64.b64decode(header))
        assert decoded["x402Version"] == 2
        assert "outputSchema" in decoded["accepts"][0]
        assert decoded["accepts"][0]["outputSchema"]["input"]["properties"]["symbol"]["type"] == "string"
        assert decoded["accepts"][0]["outputSchema"]["output"]["price_usd"] == 2069.73

    def test_output_schema_omitted_when_none(self):
        """Backward compat: callers that don't pass output_schema get a
        payload with no outputSchema key — same shape as before the patch."""
        header = build_payment_required_header(
            requirements=_sample_requirements(),
            resource_url="https://agentpay.tools/tools/token_price",
            tool_description="Get current USD price",
        )
        decoded = json.loads(base64.b64decode(header))
        assert "outputSchema" not in decoded["accepts"][0]

    def test_caller_requirements_dict_not_mutated(self):
        """The function does a shallow copy of `requirements` before embedding
        outputSchema. The same dict is reused as input to settle_base_payment,
        so leaking outputSchema into it would pollute the CDP /settle call."""
        req = _sample_requirements()
        original_keys = set(req.keys())
        build_payment_required_header(
            requirements=req,
            resource_url="x",
            tool_description="y",
            output_schema=_sample_output_schema(),
        )
        assert set(req.keys()) == original_keys
        assert "outputSchema" not in req

    def test_payload_is_valid_base64_json(self):
        """Cheap smoke test — corruption here would silently break every
        x402-v2-aware client, not just Bazaar."""
        header = build_payment_required_header(
            requirements=_sample_requirements(),
            resource_url="x",
            tool_description="y",
            output_schema=_sample_output_schema(),
        )
        # Round-trip without error
        decoded = json.loads(base64.b64decode(header))
        assert isinstance(decoded, dict)
        assert decoded["error"] == "Payment required"


# ── send_base_refund (Phase 3.3, dark-launched) ──────────────────────────────

class TestSendBaseRefund:

    @pytest.mark.asyncio
    async def test_no_key_short_circuits(self, monkeypatch):
        from gateway.config import settings
        from gateway.base import send_base_refund
        monkeypatch.setattr(settings, "BASE_GATEWAY_SECRET_KEY", "")
        r = await send_base_refund("0x" + "a" * 40, "0.01", "pid-1")
        assert r["success"] is False
        assert r["reason"] == "base_gateway_secret_not_configured"

    @pytest.mark.asyncio
    async def test_happy_path_signs_and_broadcasts(self, monkeypatch):
        from eth_account import Account
        from gateway.config import settings
        from gateway.base import send_base_refund

        acct = Account.create()
        monkeypatch.setattr(settings, "BASE_GATEWAY_SECRET_KEY", "0x" + acct.key.hex())
        monkeypatch.setattr(settings, "BASE_NETWORK", "base")
        monkeypatch.setattr(settings, "BASE_RPC_URL", "https://rpc.test.invalid")

        sent = {}

        def rpc_side_effect(request):
            body = json.loads(request.content)
            method = body["method"]
            if method == "eth_getTransactionCount":
                result = "0x5"
            elif method == "eth_gasPrice":
                result = "0x3b9aca00"  # 1 gwei
            elif method == "eth_sendRawTransaction":
                sent["raw"] = body["params"][0]
                result = "0x" + "f" * 64
            else:
                raise AssertionError(f"unexpected RPC method {method}")
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

        with respx.mock:
            respx.post("https://rpc.test.invalid").mock(side_effect=rpc_side_effect)
            r = await send_base_refund("0x" + "a" * 40, "0.01", "pid-2")

        assert r["success"] is True
        assert r["tx_hash"] == "0x" + "f" * 64
        assert sent["raw"].startswith("0x")  # a signed raw tx was broadcast

    @pytest.mark.asyncio
    async def test_rpc_error_returns_failure(self, monkeypatch):
        from eth_account import Account
        from gateway.config import settings
        from gateway.base import send_base_refund

        acct = Account.create()
        monkeypatch.setattr(settings, "BASE_GATEWAY_SECRET_KEY", "0x" + acct.key.hex())
        monkeypatch.setattr(settings, "BASE_RPC_URL", "https://rpc.test.invalid")

        with respx.mock:
            respx.post("https://rpc.test.invalid").mock(
                return_value=httpx.Response(200, json={
                    "jsonrpc": "2.0", "id": 1,
                    "error": {"code": -32000, "message": "insufficient funds"},
                })
            )
            r = await send_base_refund("0x" + "a" * 40, "0.01", "pid-3")

        assert r["success"] is False
        assert "base_refund_failed" in r["reason"]


# ── Uncertain-settle recovery (paid-but-unserved fix, 2026-06-11) ────────────
#
# Live incident: CDP reported settle_exact_node_failure ("did not confirm in
# time") but the transfer confirmed seconds later — the payer was charged and
# got nothing, invisibly. On uncertain failures the gateway now verifies
# on-chain before failing the call.

RPC_URL_R = "https://rpc.recovery.invalid"
TRANSFER_SIG_R = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def _transfer_log(payer, pay_to, amount_atomic, tx_hash):
    return {
        "address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "topics": [
            TRANSFER_SIG_R,
            "0x" + payer.lower().removeprefix("0x").zfill(64),
            "0x" + pay_to.lower().removeprefix("0x").zfill(64),
        ],
        "data": "0x" + format(amount_atomic, "x").zfill(64),
        "transactionHash": tx_hash,
    }


class TestUncertainSettleRecovery:

    @pytest.fixture(autouse=True)
    def fast_recovery(self, monkeypatch):
        import gateway.base as base_mod
        monkeypatch.setattr(base_mod, "_RECOVER_ATTEMPTS", 2)
        monkeypatch.setattr(base_mod, "_RECOVER_DELAY_SECS", 0.0)
        base_mod._used_base_tx_hashes.clear()

        async def supabase_record_ok(tx, net):
            return True
        monkeypatch.setattr(base_mod.sb, "record_tx_hash", supabase_record_ok)

    def _rpc_side_effect(self, logs):
        def side_effect(request):
            body = json.loads(request.content)
            if body["method"] == "eth_blockNumber":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x1000"})
            if body["method"] == "eth_getLogs":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 2, "result": logs})
            raise AssertionError(body["method"])
        return side_effect

    @pytest.mark.asyncio
    async def test_node_failure_recovers_when_tx_confirmed(self):
        recovered_tx = "0x" + "7" * 64
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(500, json={
                    "errorMessage": "transaction did not confirm in time: context deadline exceeded",
                    "errorReason": "settle_exact_node_failure",
                    "network": VALID_NETWORK,
                    "payer": VALID_PAYER,
                })
            )
            respx.post(RPC_URL_R).mock(side_effect=self._rpc_side_effect(
                [_transfer_log(VALID_PAYER, PAYTO, 1000, recovered_tx)]
            ))
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(), rpc_url=RPC_URL_R,
            )
        assert result["success"] is True
        assert result["tx_hash"] == recovered_tx
        assert result["reason"] == "ok_recovered"
        assert result["payer"] == VALID_PAYER

    @pytest.mark.asyncio
    async def test_node_failure_without_onchain_tx_still_fails(self):
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(500, json={
                    "errorReason": "settle_exact_node_failure",
                    "errorMessage": "transaction did not confirm in time",
                    "payer": VALID_PAYER,
                })
            )
            respx.post(RPC_URL_R).mock(side_effect=self._rpc_side_effect([]))
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(), rpc_url=RPC_URL_R,
            )
        assert result["success"] is False
        assert result["reason"] == "facilitator_http_500"

    @pytest.mark.asyncio
    async def test_recovered_tx_cannot_be_recovered_twice(self):
        recovered_tx = "0x" + "8" * 64
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(500, json={
                    "errorReason": "settle_exact_node_failure",
                    "payer": VALID_PAYER,
                })
            )
            respx.post(RPC_URL_R).mock(side_effect=self._rpc_side_effect(
                [_transfer_log(VALID_PAYER, PAYTO, 1000, recovered_tx)]
            ))
            r1 = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(), rpc_url=RPC_URL_R,
            )
            r2 = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(), rpc_url=RPC_URL_R,
            )
        assert r1["success"] is True
        assert r2["success"] is False  # same transfer can't pay twice

    @pytest.mark.asyncio
    async def test_unrelated_500_does_not_trigger_recovery(self):
        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(
                return_value=httpx.Response(500, json={
                    "errorReason": "invalid_signature", "payer": VALID_PAYER,
                })
            )
            # No RPC mock — recovery must NOT be attempted (would error if hit)
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(), rpc_url=RPC_URL_R,
            )
        assert result["success"] is False


class TestNonceBoundRecovery:
    """when the signed authorization's nonce is known, recovery matches
    the USDC AuthorizationUsed(payer, nonce) event — binding it to THIS exact
    authorization — then verifies the Transfer inside that tx. A payer's other
    transfer to the gateway in the window is no longer grabbable."""

    NONCE = "0x" + "a5" * 32

    @pytest.fixture(autouse=True)
    def fast_recovery(self, monkeypatch):
        import gateway.base as base_mod
        monkeypatch.setattr(base_mod, "_RECOVER_ATTEMPTS", 2)
        monkeypatch.setattr(base_mod, "_RECOVER_DELAY_SECS", 0.0)
        base_mod._used_base_tx_hashes.clear()

        async def rec_ok(tx, net):
            return True
        monkeypatch.setattr(base_mod.sb, "record_tx_hash", rec_ok)

    def _mode_a_header_with_nonce(self):
        payload = {"payload": {"signature": "0xfake", "from": VALID_PAYER,
                               "authorization": {"from": VALID_PAYER, "to": PAYTO,
                                                 "value": "1000", "nonce": self.NONCE}}}
        return base64.b64encode(json.dumps(payload).encode()).decode()

    def _auth_used_log(self, tx_hash):
        import gateway.base as base_mod
        return {
            "address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            "topics": [
                base_mod._AUTH_USED_SIG,
                "0x" + VALID_PAYER.lower().removeprefix("0x").zfill(64),
                "0x" + self.NONCE.removeprefix("0x").zfill(64),
            ],
            "data": "0x",                       # AuthorizationUsed carries no amount
            "transactionHash": tx_hash,
        }

    def _receipt(self, payer, pay_to, amount_atomic, tx_hash):
        return {
            "status": "0x1",
            "logs": [_transfer_log(payer, pay_to, amount_atomic, tx_hash)],
        }

    @pytest.mark.asyncio
    async def test_recovers_by_nonce_then_verifies_transfer(self):
        import gateway.base as base_mod
        if not base_mod._AUTH_USED_SIG:
            pytest.skip("eth_utils unavailable — nonce match disabled")
        tx = "0x" + "9" * 64

        def rpc(request):
            body = json.loads(request.content)
            m = body["method"]
            if m == "eth_blockNumber":
                return httpx.Response(200, json={"result": "0x1000"})
            if m == "eth_getLogs":
                # Must be the AuthorizationUsed filter (nonce-bound), not Transfer.
                topics = body["params"][0]["topics"]
                assert topics[0] == base_mod._AUTH_USED_SIG
                assert topics[2] == "0x" + self.NONCE.removeprefix("0x").zfill(64)
                return httpx.Response(200, json={"result": [self._auth_used_log(tx)]})
            if m == "eth_getTransactionReceipt":
                return httpx.Response(200, json={"result": self._receipt(
                    VALID_PAYER, PAYTO, 1000, tx)})
            raise AssertionError(m)

        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(return_value=httpx.Response(500, json={
                "errorReason": "settle_exact_node_failure",
                "errorMessage": "transaction did not confirm in time",
                "payer": VALID_PAYER}))
            respx.post(RPC_URL_R).mock(side_effect=rpc)
            result = await settle_base_payment(
                self._mode_a_header_with_nonce(), _payment_requirements(), rpc_url=RPC_URL_R)
        assert result["success"] is True
        assert result["tx_hash"] == tx
        assert result["reason"] == "ok_recovered"

    @pytest.mark.asyncio
    async def test_200_body_success_false_recovery_is_also_nonce_bound(self):
        """Regression (adversarial review 2026-07): the OTHER uncertain-settle
        branch — CDP returns HTTP 200 with {"success": false, uncertain reason} —
        must bind recovery to the nonce too. It previously omitted auth_nonce and
        fell back to the broad amount-only Transfer filter, re-opening the
        double-charge that closed. Assert eth_getLogs is nonce-scoped."""
        import gateway.base as base_mod
        if not base_mod._AUTH_USED_SIG:
            pytest.skip("eth_utils unavailable — nonce match disabled")
        tx = "0x" + "7" * 64
        saw_nonce_filter = {"hit": False}

        def rpc(request):
            body = json.loads(request.content)
            m = body["method"]
            if m == "eth_blockNumber":
                return httpx.Response(200, json={"result": "0x1000"})
            if m == "eth_getLogs":
                topics = body["params"][0]["topics"]
                # The bug would send a Transfer filter (amount-only, no nonce
                # in topics[2]); the fix sends the AuthorizationUsed filter.
                assert topics[0] == base_mod._AUTH_USED_SIG
                assert topics[2] == "0x" + self.NONCE.removeprefix("0x").zfill(64)
                saw_nonce_filter["hit"] = True
                return httpx.Response(200, json={"result": [self._auth_used_log(tx)]})
            if m == "eth_getTransactionReceipt":
                return httpx.Response(200, json={"result": self._receipt(
                    VALID_PAYER, PAYTO, 1000, tx)})
            raise AssertionError(m)

        with respx.mock:
            # HTTP 200, success:false, uncertain reason → 200-body recovery branch.
            respx.post(f"{CDP_URL}/settle").mock(return_value=httpx.Response(200, json={
                "success": False,
                "errorReason": "settle_exact_node_failure",
                "errorMessage": "transaction did not confirm in time",
                "payer": VALID_PAYER}))
            respx.post(RPC_URL_R).mock(side_effect=rpc)
            result = await settle_base_payment(
                self._mode_a_header_with_nonce(), _payment_requirements(), rpc_url=RPC_URL_R)
        assert result["success"] is True
        assert result["tx_hash"] == tx
        assert saw_nonce_filter["hit"], "recovery did not use the nonce-bound filter"

    @pytest.mark.asyncio
    async def test_no_authorizationused_event_does_not_recover(self):
        """If the authorization's nonce was never used on-chain (no
        AuthorizationUsed log), recovery finds nothing — it cannot fall back to
        grabbing an unrelated Transfer, because the filter is nonce-scoped."""
        import gateway.base as base_mod
        if not base_mod._AUTH_USED_SIG:
            pytest.skip("eth_utils unavailable")

        def rpc(request):
            body = json.loads(request.content)
            m = body["method"]
            if m == "eth_blockNumber":
                return httpx.Response(200, json={"result": "0x1000"})
            if m == "eth_getLogs":
                return httpx.Response(200, json={"result": []})   # nonce never used
            raise AssertionError(m)

        with respx.mock:
            respx.post(f"{CDP_URL}/settle").mock(return_value=httpx.Response(500, json={
                "errorReason": "settle_exact_node_failure",
                "errorMessage": "transaction did not confirm in time",
                "payer": VALID_PAYER}))
            respx.post(RPC_URL_R).mock(side_effect=rpc)
            result = await settle_base_payment(
                self._mode_a_header_with_nonce(), _payment_requirements(), rpc_url=RPC_URL_R)
        assert result["success"] is False


class TestVerifyBaseTxAssetProvenance:
    """A Transfer log only counts when the asset the 402 named emitted it.

    Any contract can log an event with the Transfer topic, so a token the payer
    minted themselves would otherwise settle a real invoice for the cost of gas.
    """

    @pytest.mark.asyncio
    async def test_transfer_from_another_contract_is_not_payment(self):
        result = await TestVerifyBaseTxOverpayment()._run(
            transferred=1_000, required=1_000, emitter=OTHER_TOKEN,
        )
        assert result["success"] is False
        assert result["reason"] == "no_matching_transfer_event"

    @pytest.mark.asyncio
    async def test_emitter_comparison_ignores_checksum_casing(self):
        result = await TestVerifyBaseTxOverpayment()._run(
            transferred=1_000, required=1_000,
            emitter=USDC.lower(), asset=USDC.upper().replace("0X", "0x"),
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_unconfigured_asset_refuses_rather_than_matching_anything(self):
        result = await TestVerifyBaseTxOverpayment()._run(
            transferred=1_000, required=1_000, asset="",
        )
        assert result["success"] is False
        assert result["reason"] == "asset_not_configured"

class TestModeAConsumesItsTxHash:
    """A settled Mode A hash is spent, on the durable store and in memory.

    CDP's authorization nonce stops the authorization being replayed, but the
    resulting Transfer is public on-chain, and Mode B accepts a raw hash bound
    only by payer/pay_to/amount plus the replay consume. Without this, every
    payment the gateway has ever received could be presented once as a Mode B
    proof by anyone reading the chain.
    """

    @staticmethod
    def _settle_ok():
        return respx.post(f"{CDP_URL}/settle").mock(
            return_value=httpx.Response(200, json={
                "success": True,
                "transaction": VALID_TX_HASH,
                "payer": VALID_PAYER,
                "network": VALID_NETWORK,
            })
        )

    @pytest.mark.asyncio
    async def test_hash_is_consumed_and_not_settleable_twice(self, monkeypatch):
        import gateway.base as base_mod
        base_mod._used_base_tx_hashes.pop(VALID_TX_HASH, None)
        recorded = []

        async def fake_record(tx_hash, network):
            if tx_hash in recorded:
                return False          # composite-PK conflict
            recorded.append(tx_hash)
            return True

        monkeypatch.setattr(base_mod.sb, "record_tx_hash", fake_record)

        with respx.mock:
            self._settle_ok()
            first = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert first["success"] is True
        assert recorded == [VALID_TX_HASH]

        # The same authorization settling again (a retry CDP also honours)
        # must not produce a second delivery.
        with respx.mock:
            self._settle_ok()
            second = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert second["success"] is False
        assert second["reason"] == "replay_attack"
        base_mod._used_base_tx_hashes.pop(VALID_TX_HASH, None)

    @pytest.mark.asyncio
    async def test_unconfirmed_durable_consume_fails_closed_and_is_retryable(
        self, monkeypatch,
    ):
        import gateway.base as base_mod
        base_mod._used_base_tx_hashes.pop(VALID_TX_HASH, None)

        async def blip(tx_hash, network):
            return None

        monkeypatch.setattr(base_mod.sb, "record_tx_hash", blip)

        with respx.mock:
            self._settle_ok()
            result = await settle_base_payment(
                _mode_a_signature_header(), _payment_requirements(),
            )
        assert result["success"] is False
        assert "replay_check_unavailable" in result["reason"]
        # The in-memory hold was released, so the same proof retries cleanly.
        assert VALID_TX_HASH not in base_mod._used_base_tx_hashes


def test_used_base_tx_hashes_is_bounded(monkeypatch):
    """Three settle paths write to it — Mode A, Mode B and the uncertain-settle
    recovery — so it would otherwise grow for the life of the worker.
    replay_tx_hashes is the authoritative consume, so eviction only shortens the
    window this cache covers on its own."""
    import gateway.base as base_mod

    monkeypatch.setattr(base_mod, "_USED_BASE_HASHES_MAX", 10)
    base_mod._used_base_tx_hashes.clear()
    for i in range(50):
        base_mod._remember_base_tx(f"0xhash{i}")

    assert len(base_mod._used_base_tx_hashes) == 10
    assert "0xhash49" in base_mod._used_base_tx_hashes
    assert "0xhash0" not in base_mod._used_base_tx_hashes
    base_mod._used_base_tx_hashes.clear()


class TestVerifyBaseTxAge:
    """A tx_hash proof only settles while the transfer is recent."""

    async def _run(self, mined_seconds_ago, **kw) -> dict:
        from gateway.base import verify_base_tx
        with respx.mock:
            respx.post(RPC_URL).mock(
                side_effect=_rpc_mock(_receipt(1_000), mined_seconds_ago))
            return await verify_base_tx(
                tx_hash=VALID_TX_HASH, payer=VALID_PAYER, required_amount_atomic=1_000,
                pay_to=PAYTO, rpc_url=RPC_URL, usdc_contract=USDC, **kw)

    @pytest.mark.asyncio
    async def test_recent_transfer_settles(self):
        assert (await self._run(60))["success"] is True

    @pytest.mark.asyncio
    async def test_transfer_from_months_ago_is_refused(self):
        result = await self._run(90 * 86400)
        assert result["success"] is False
        assert result["reason"].startswith("tx_too_old")

    @pytest.mark.asyncio
    async def test_just_past_the_limit_is_refused(self):
        result = await self._run(901)
        assert result["reason"].startswith("tx_too_old")

    @pytest.mark.asyncio
    async def test_unreadable_block_time_fails_closed(self):
        result = await self._run(None)
        assert result == {"success": False, "tx_hash": VALID_TX_HASH, "payer": VALID_PAYER,
                          "network": "", "reason": "tx_age_unknown"}

    @pytest.mark.asyncio
    async def test_limit_can_be_set_per_call(self):
        assert (await self._run(120, max_age_seconds=60))["reason"].startswith("tx_too_old")


class TestRecoveryRpcFallbackAndWindow:
    """The search after an uncertain settle survives an RPC that refuses
    eth_getLogs, and sizes its window by time, not by a fixed block count."""

    FALLBACK = "https://fallback.test.invalid"
    NONCE = "0x" + "b7" * 32

    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        import gateway.base as base_mod
        from gateway.config import settings
        monkeypatch.setattr(base_mod, "_RECOVER_ATTEMPTS", 1)
        monkeypatch.setattr(base_mod, "_RECOVER_DELAY_SECS", 0.0)
        monkeypatch.setattr(settings, "BASE_RPC_FALLBACK_URLS", self.FALLBACK)
        base_mod._used_base_tx_hashes.clear()

        async def rec_ok(tx, net):
            return True
        monkeypatch.setattr(base_mod.sb, "record_tx_hash", rec_ok)

    def _chain(self, tx, seen, block_seconds=0.2, latest=0x100000):
        """A working RPC: blocks `block_seconds` apart, one AuthorizationUsed log."""
        import gateway.base as base_mod

        def rpc(request):
            body = json.loads(request.content)
            m, params = body["method"], body["params"]
            if m == "eth_blockNumber":
                return httpx.Response(200, json={"result": hex(latest)})
            if m == "eth_getBlockByNumber":
                n = int(params[0], 16)
                return httpx.Response(200, json={"result": {
                    "timestamp": hex(int(1_800_000_000 + n * block_seconds))}})
            if m == "eth_getLogs":
                seen["from_block"] = int(params[0]["fromBlock"], 16)
                seen["latest"] = latest
                return httpx.Response(200, json={"result": [{
                    "address": USDC, "data": "0x", "transactionHash": tx,
                    "topics": [base_mod._AUTH_USED_SIG,
                               "0x" + VALID_PAYER.lower().removeprefix("0x").zfill(64),
                               "0x" + self.NONCE.removeprefix("0x").zfill(64)]}]})
            if m == "eth_getTransactionReceipt":
                return httpx.Response(200, json={"result": {
                    "status": "0x1",
                    "logs": [_transfer_log(VALID_PAYER, PAYTO, 1000, tx)]}})
            raise AssertionError(m)
        return rpc

    async def _recover(self):
        import gateway.base as base_mod
        if not base_mod._AUTH_USED_SIG:
            pytest.skip("eth_utils unavailable — nonce match disabled")
        return await base_mod._recover_uncertain_settle(
            payer=VALID_PAYER, pay_to=PAYTO, required_amount_atomic=1000,
            rpc_url=RPC_URL, network_label="base-mainnet", auth_nonce=self.NONCE)

    @pytest.mark.asyncio
    async def test_falls_back_when_the_first_rpc_refuses_logs(self):
        tx, seen = "0x" + "7" * 64, {}
        good = self._chain(tx, seen)

        def refusing(request):
            m = json.loads(request.content)["method"]
            if m == "eth_getLogs":
                return httpx.Response(429, text="rate limited")
            return good(request)
        with respx.mock:
            respx.post(RPC_URL).mock(side_effect=refusing)
            respx.post(self.FALLBACK).mock(side_effect=good)
            result = await self._recover()
        assert result and result["reason"] == "ok_recovered" and result["tx_hash"] == tx

    @pytest.mark.asyncio
    async def test_an_rpc_error_body_is_not_read_as_no_logs(self):
        tx, seen = "0x" + "6" * 64, {}
        good = self._chain(tx, seen)

        def erroring(request):
            m = json.loads(request.content)["method"]
            if m == "eth_getLogs":
                return httpx.Response(200, json={"error": {"code": -32005, "message": "limit"}})
            return good(request)
        with respx.mock:
            respx.post(RPC_URL).mock(side_effect=erroring)
            respx.post(self.FALLBACK).mock(side_effect=good)
            result = await self._recover()
        assert result and result["tx_hash"] == tx

    @pytest.mark.asyncio
    async def test_every_rpc_refusing_recovers_nothing(self):
        with respx.mock:
            respx.post(RPC_URL).mock(return_value=httpx.Response(429))
            respx.post(self.FALLBACK).mock(return_value=httpx.Response(429))
            assert await self._recover() is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("block_seconds,blocks", [(0.2, 3001), (2.0, 301)])
    async def test_window_covers_ten_minutes_at_the_measured_block_time(
            self, block_seconds, blocks):
        seen = {}
        with respx.mock:
            respx.post(RPC_URL).mock(
                side_effect=self._chain("0x" + "5" * 64, seen, block_seconds))
            await self._recover()
        assert seen["latest"] - seen["from_block"] == blocks

    @pytest.mark.asyncio
    async def test_unreadable_block_time_uses_the_default_window(self):
        tx, seen = "0x" + "4" * 64, {}
        good = self._chain(tx, seen)

        def no_blocks(request):
            if json.loads(request.content)["method"] == "eth_getBlockByNumber":
                return httpx.Response(500)
            return good(request)
        with respx.mock:
            respx.post(RPC_URL).mock(side_effect=no_blocks)
            result = await self._recover()
        assert result and seen["latest"] - seen["from_block"] == 3000
