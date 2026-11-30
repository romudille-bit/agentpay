"""
test_agentpay_sdk.py — Tests for the agentpay-x402 SDK's retry-after-payment
parser. v0.1.4 adds RefundPending as a typed exception that callers can
catch, surfacing the gateway PR #12 contract (payment_status,
refund_eta_seconds, payment_id, error_reason) without forcing user code
to parse JSON.

The other parts of the SDK (AgentWallet, Session, _wallet helpers) are
exercised by the rest of the suite via the gateway integration tests.
This file is focused on the new parser path.

Mocks at the httpx layer with respx so we don't touch Stellar or the
gateway. The wallet itself is stubbed because we don't need real
on-chain signing for the parser tests.
"""

from unittest.mock import MagicMock

import httpx
import pytest
import respx

from agentpay._client import AgentPayClient
from agentpay._wallet import PaymentFailed, RefundPending, SettlementUncertain


GATEWAY = "https://gateway-fake.example"
TOOL_URL = f"{GATEWAY}/tools/token_price/call"

VALID_402 = {
    "payment_id":  "fake-uuid-123",
    "amount_usdc": "0.001",
    "pay_to":      "GFAKEPAYTOAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
}


@pytest.fixture
def fake_wallet():
    """Stub wallet that returns a synthetic successful payment without
    actually touching Stellar. The HTTP layer is what we're testing
    here, not the on-chain mechanics."""
    w = MagicMock()
    w.public_key = "GFAKEAGENTAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    w.network    = "testnet"
    w.pay.return_value = {"success": True, "tx_hash": "fakehash" + "a" * 56}
    return w


# ── Happy path: 200 → tool result returned ──────────────────────────────────

class TestHappyPath:

    def test_200_returns_tool_result(self, fake_wallet):
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            # First call: 402
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(200, json={
                    "tool": "token_price",
                    "result": {"price_usd": 2070.13},
                    "payment": {"amount_usdc": "0.001", "tx_hash": "fakehash"},
                }),
            ])
            result = client.call_tool("token_price", {"symbol": "ETH"})

        assert result["tool"] == "token_price"
        assert result["result"]["price_usd"] == 2070.13


# ── Free tool ($0): SDK skips settlement, never calls wallet.pay ─────────────

class TestFreeTool:

    FREE_402 = {
        "payment_id":  "free-uuid-456",
        "amount_usdc": "0.000",
        "pay_to":      "GFAKEPAYTOAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    }

    def test_free_tool_skips_payment(self, fake_wallet):
        """A $0 challenge must NOT trigger an on-chain payment. The wallet
        here would FAIL if paid (simulating an unfunded account), so the
        only way this passes is if the SDK skips settlement for $0 and
        retries with a free proof."""
        # If the SDK ever calls .pay here, the test fails loudly.
        fake_wallet.pay.side_effect = AssertionError("wallet.pay must not be called for a free tool")

        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            route = respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=self.FREE_402),
                httpx.Response(200, json={
                    "tool": "token_price",
                    "result": {"price_usd": 2070.13},
                    "payment": {"amount_usdc": "0.000", "tx_hash": ""},
                }),
            ])
            result = client.call_tool("token_price", {"symbol": "ETH"})

        assert result["result"]["price_usd"] == 2070.13
        assert fake_wallet.pay.call_count == 0
        # Retry carried a unique free proof derived from the payment_id.
        retry_req = route.calls[-1].request
        assert b"free:free-uuid-456" in retry_req.headers["X-Payment"].encode()
        # Recorded at $0 in the call log.
        assert client.call_log[-1]["amount_usdc"] == "0.000"


# ── 500 with refund_pending body → RefundPending raised ──────────────────────

class TestRefundPendingParse:

    def test_500_refund_pending_raises_typed_exception(self, fake_wallet):
        """Gateway PR #12 contract: tool fails post-verify → 500 with
        a body that carries payment_status='refund_pending',
        refund_eta_seconds=60, payment_id, and error_reason. The SDK
        should surface this as RefundPending, NOT a generic Exception,
        so callers can branch on it without parsing JSON.
        """
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(500, json={
                    "error":              "Tool execution failed",
                    "tool":               "token_price",
                    "payment_id":         "fake-uuid-123",
                    "payment_status":     "refund_pending",
                    "refund_eta_seconds": 60,
                    "error_reason":       "tool_exec_failed: upstream timeout",
                }),
            ])

            with pytest.raises(RefundPending) as exc_info:
                client.call_tool("token_price", {"symbol": "ETH"})

        e = exc_info.value
        assert e.payment_id          == "fake-uuid-123"
        assert e.refund_eta_seconds  == 60
        assert "tool_exec_failed"     in e.error_reason
        assert "upstream timeout"     in e.error_reason
        assert e.payment_status      == "refund_pending"
        # str(e) is the error_reason for readable logs
        assert "tool_exec_failed"     in str(e)

    def test_500_refund_disabled_raises_typed_exception_with_null_eta(self, fake_wallet):
        """Dark-launch path: REFUND_ENABLED=false on the gateway means
        the row is marked refund_pending in Supabase but no on-chain
        refund will fire. Body carries payment_status='refund_disabled'
        and refund_eta_seconds=null. SDK still raises RefundPending but
        with refund_eta_seconds=None — callers can use this to decide
        whether to wait (eta > 0) or escalate (eta is None).
        """
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(500, json={
                    "error":              "Tool execution failed",
                    "tool":               "token_price",
                    "payment_id":         "fake-uuid-123",
                    "payment_status":     "refund_disabled",
                    "refund_eta_seconds": None,
                    "error_reason":       "tool_exec_failed: oops",
                }),
            ])

            with pytest.raises(RefundPending) as exc_info:
                client.call_tool("token_price", {"symbol": "ETH"})

        e = exc_info.value
        assert e.payment_status     == "refund_disabled"
        assert e.refund_eta_seconds is None
        assert e.payment_id         == "fake-uuid-123"

    def test_502_unknown_body_shape_falls_back_to_generic_exception(self, fake_wallet):
        """Defensive: if the gateway returns 502 with a body that doesn't
        match the PR #12 contract — e.g. Railway edge served a plain
        500/502, or an unrelated gateway error — fall back to the
        generic Exception so the user still sees something useful.
        Backward-compatible with pre-#12 gateways."""
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(502, text="Internal Server Error"),
            ])

            with pytest.raises(Exception) as exc_info:
                client.call_tool("token_price", {"symbol": "ETH"})

        # Must NOT be a RefundPending — the body didn't say so
        assert not isinstance(exc_info.value, RefundPending)
        assert "Tool call failed after payment" in str(exc_info.value)

    def test_500_json_without_payment_status_falls_back(self, fake_wallet):
        """If the 502 body is valid JSON but doesn't have payment_status
        (e.g. an older gateway version, or some other failure mode like
        a malformed-tool-output reject), fall back to generic Exception
        rather than guessing at refund semantics."""
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(500, json={"error": "Something else broke"}),
            ])

            with pytest.raises(Exception) as exc_info:
                client.call_tool("token_price", {"symbol": "ETH"})

        assert not isinstance(exc_info.value, RefundPending)


# ── Payment failure path (existing pre-#12 behavior, regression guard) ──────

class TestPaymentFailedStillWorks:

    def test_wallet_pay_failure_raises_PaymentFailed(self, fake_wallet):
        """Pre-#12 sanity: if the on-chain payment itself fails (wallet
        empty, no trustline, etc.), the SDK should still raise
        PaymentFailed — not RefundPending. The gateway never got the
        payment, so there's nothing to refund."""
        fake_wallet.pay.return_value = {
            "success": False, "reason": "stellar:op_underfunded",
        }
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(402, json=VALID_402)
            )
            with pytest.raises(PaymentFailed) as exc_info:
                client.call_tool("token_price", {"symbol": "ETH"})

        assert "op_underfunded" in str(exc_info.value)


# ── Funding-wall hint on PaymentFailed (Phase 1.1) ───────────────────────────

class TestFundingHint:
    """Underfunded payment failures name the agent's own fundable
    address(es) so the agent (or its human) knows exactly what to fund."""

    def test_underfunded_names_stellar_address(self, fake_wallet):
        fake_wallet.base_address = None
        fake_wallet.pay.return_value = {
            "success": False, "reason": "stellar:op_underfunded",
        }
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(402, json=VALID_402)
            )
            with pytest.raises(PaymentFailed) as exc_info:
                client.call_tool("token_price", {"symbol": "ETH"})
        msg = str(exc_info.value)
        assert fake_wallet.public_key in msg
        assert "fund" in msg.lower()
        assert "0x" not in msg  # no Base wallet → no Base hint

    def test_underfunded_names_base_address_when_available(self, fake_wallet):
        fake_wallet.base_address = "0x" + "b" * 40
        fake_wallet.pay.return_value = {
            "success": False, "reason": "stellar:op_underfunded",
        }
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(402, json=VALID_402)
            )
            with pytest.raises(PaymentFailed) as exc_info:
                client.call_tool("token_price", {"symbol": "ETH"})
        msg = str(exc_info.value)
        assert fake_wallet.base_address in msg

    def test_non_funding_failure_keeps_plain_reason(self, fake_wallet):
        fake_wallet.base_address = None
        fake_wallet.pay.return_value = {
            "success": False, "reason": "stellar:tx_bad_seq",
        }
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(402, json=VALID_402)
            )
            with pytest.raises(PaymentFailed) as exc_info:
                client.call_tool("token_price", {"symbol": "ETH"})
        assert "fund" not in str(exc_info.value).lower()


# ── quickstart() mints a Base/EVM key client-side (Phase 1.1) ────────────────

class TestQuickstartEvmMint:

    def test_quickstart_mints_base_key(self):
        from stellar_sdk import Keypair
        from agentpay.client import quickstart

        kp = Keypair.random()
        register_resp = {
            "session_token": "tok-123",
            "free_tools": ["token_price"],
            "wallet": {
                "network": "stellar",
                "public_key": kp.public_key,
                "secret_key": kp.secret,
                "funded": False,
            },
        }
        with respx.mock:
            respx.post(f"{GATEWAY}/v1/agent/register").mock(
                return_value=httpx.Response(200, json=register_resp)
            )
            s = quickstart(gateway_url=GATEWAY, quiet=True)

        # eth_account is installed in the dev env, so a Base key is minted
        # locally and the wallet can settle on the default paid chain.
        assert s.base_public_key and s.base_public_key.startswith("0x")
        assert len(s.base_public_key) == 42
        assert s.base_secret_key and s.base_secret_key.startswith("0x")
        assert s.wallet.base_address == s.base_public_key
        assert s.wallet_public_key == kp.public_key

    def test_quickstart_byo_base_key_not_overwritten(self):
        from stellar_sdk import Keypair
        from eth_account import Account
        from agentpay.client import quickstart

        kp = Keypair.random()
        own = Account.create()
        register_resp = {
            "session_token": "tok-123",
            "free_tools": [],
            "wallet": {
                "network": "stellar",
                "public_key": kp.public_key,
                "secret_key": kp.secret,
                "funded": False,
            },
        }
        with respx.mock:
            respx.post(f"{GATEWAY}/v1/agent/register").mock(
                return_value=httpx.Response(200, json=register_resp)
            )
            s = quickstart(
                gateway_url=GATEWAY, quiet=True,
                base_key="0x" + own.key.hex(),
            )
        assert s.base_public_key == own.address
        assert s.base_secret_key is None  # brought, not minted — never echoed

    def test_quickstart_stacks_key_skips_registration(self):
        """The Stacks one-liner: a Stacks-only key needs no Stellar secret and
        never touches /v1/agent/register; the session is pinned to Stacks."""
        from agentpay.client import quickstart

        with respx.mock(assert_all_called=False) as m:
            reg = m.post(f"{GATEWAY}/v1/agent/register").mock(
                return_value=httpx.Response(500, json={"detail": "must not be called"})
            )
            s = quickstart(
                gateway_url=GATEWAY, quiet=True, max_spend="0.05",
                stacks_key="2f" * 32, prefer_chain="stacks",
            )
        assert not reg.called
        assert s.stacks_public_key and s.stacks_public_key.startswith("S")
        assert s._prefer_chain == "stacks"
        assert str(s.max_spend) == "0.05"
        assert s.session_token is None and s.free_tools == []


# ── Balance check: empty vs unreachable (Phase 2.3) ──────────────────────────

class TestBalanceErrorContract:

    def _wallet(self):
        from stellar_sdk import Keypair
        from agentpay._wallet import AgentWallet
        return AgentWallet(secret_key=Keypair.random().secret, network="testnet")

    def test_unfunded_account_is_zero(self, monkeypatch):
        from stellar_sdk.exceptions import NotFoundError
        w = self._wallet()
        def raise_not_found(_pk):
            raise NotFoundError.__new__(NotFoundError)
        monkeypatch.setattr(w.server, "load_account", raise_not_found)
        assert w.get_usdc_balance() == "0"

    def test_horizon_down_raises_not_zero(self, monkeypatch):
        w = self._wallet()
        def raise_conn(_pk):
            raise ConnectionError("horizon unreachable")
        monkeypatch.setattr(w.server, "load_account", raise_conn)
        with pytest.raises(RuntimeError, match="balance check failed"):
            w.get_usdc_balance()


# ── Base-disabled diagnostics (0.2.6 polish) ─────────────────────────────────

class TestBaseDisabledReason:

    def test_bad_base_key_records_reason(self):
        from stellar_sdk import Keypair
        from agentpay._wallet import AgentWallet
        w = AgentWallet(secret_key=Keypair.random().secret, network="testnet",
                        base_key="not-a-valid-key")
        assert w.base_address is None
        assert w.base_disabled_reason and "rejected" in w.base_disabled_reason

    def test_funding_hint_includes_disabled_reason(self, fake_wallet):
        fake_wallet.base_address = None
        fake_wallet.base_disabled_reason = (
            'eth_account not installed — run: pip install "agentpay-x402[base]" '
            "(if you have a venv, make sure it's activated)"
        )
        fake_wallet.pay.return_value = {
            "success": False, "reason": "stellar:Resource Missing",
        }
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(402, json=VALID_402)
            )
            with pytest.raises(PaymentFailed) as exc_info:
                client.call_tool("token_price", {"symbol": "ETH"})
        msg = str(exc_info.value)
        assert "Base settlement unavailable" in msg
        assert "agentpay-x402[base]" in msg


class TestPaymentRequiredHeaderDecode:
    """_decode_payment_required_header — x402 v2 header fallback for
    external 402s whose body carries no accepts."""

    def test_base64_header(self):
        import base64, json
        from agentpay._wallet import _decode_payment_required_header
        payload = {"accepts": [{"network": "eip155:8453", "amount": "10000"}]}
        raw = base64.b64encode(json.dumps(payload).encode()).decode()
        assert _decode_payment_required_header({"PAYMENT-REQUIRED": raw}) == payload

    def test_raw_json_and_casing(self):
        import json
        from agentpay._wallet import _decode_payment_required_header
        payload = {"accepts": []}
        assert _decode_payment_required_header(
            {"x-payment-required": json.dumps(payload)}) == payload

    def test_absent_or_garbage_is_none(self):
        from agentpay._wallet import _decode_payment_required_header
        assert _decode_payment_required_header({}) is None
        assert _decode_payment_required_header({"PAYMENT-REQUIRED": "%%%"}) is None


# ═════════════════════════════════════════════════════════════════════════════
# Gateway Code Review 2026-07 — SDK cluster regression tests
# ═════════════════════════════════════════════════════════════════════════════

from decimal import Decimal

from agentpay._wallet import (
    BudgetExceeded,
    PrePaymentError,
    Session,
    UnsupportedChainPayment,
)


def _session_wallet():
    """Stub wallet for Session-level tests: Stellar-only, successful pays."""
    w = MagicMock()
    w.public_key = "GFAKEAGENTAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    w.network = "testnet"
    w.base_address = None
    w.base_disabled_reason = None
    w.pay.return_value = {"success": True, "tx_hash": "fakehash" + "a" * 56}
    return w


TOKEN_PRICE_INFO = {"name": "token_price", "price_usdc": "0.001", "category": "data"}
TOOLS_LIST = {"tools": [
    {"name": "token_price", "price_usdc": "0.001", "category": "data", "active": True},
    {"name": "gas_tracker", "price_usdc": "0.001", "category": "data", "active": True},
]}


class TestBudgetCapBindsActualAmount:
    """the cap must bind the amount the 402 ACTUALLY demands,
    not the registry-advertised price."""

    def test_client_refuses_402_above_cap_before_paying(self, fake_wallet):
        fake_wallet.base_address = None
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        inflated = dict(VALID_402, amount_usdc="0.50")
        with respx.mock:
            respx.post(TOOL_URL).mock(return_value=httpx.Response(402, json=inflated))
            with pytest.raises(BudgetExceeded) as exc_info:
                client.call_tool("token_price", {"symbol": "ETH"}, max_spend="0.00105")
        assert "refusing to pay" in str(exc_info.value)
        assert fake_wallet.pay.call_count == 0        # nothing moved
        assert client.call_log == []                   # nothing recorded

    def test_session_binds_quote_not_budget(self):
        """Budget is $1.00 but the registry quote is $0.001 — a 402 demanding
        $0.50 must be refused even though it fits the session budget."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        inflated = dict(VALID_402, amount_usdc="0.50")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.post(TOOL_URL).mock(return_value=httpx.Response(402, json=inflated))
            with pytest.raises(BudgetExceeded):
                s.call("token_price", {"symbol": "ETH"})
        assert w.pay.call_count == 0
        assert s.spent_usd() == Decimal("0")

    def test_402_within_tolerance_is_paid(self):
        """Small overpay (<5% above quote) is tolerated — rounding/format
        drift must not brick every call."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        slightly_up = dict(VALID_402, amount_usdc="0.00104")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=slightly_up),
                httpx.Response(200, json={
                    "tool": "token_price", "result": {"price_usd": 1.0},
                    "payment": {"amount_usdc": "0.00104", "tx_hash": "t",
                                "network": "stellar-testnet"},
                }),
            ])
            result = s.call("token_price", {"symbol": "ETH"})
        assert result["result"]["price_usd"] == 1.0
        assert w.pay.call_count == 1
        assert s.spent_usd() == Decimal("0.00104")


class TestSpendRecordedOnBroadcast:
    """a broadcast payment counts against the budget even when the
    tool call then fails — spent() must never under-report."""

    def test_client_records_spend_when_retry_fails(self, fake_wallet):
        fake_wallet.base_address = None
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(500, text="upstream exploded"),
            ])
            with pytest.raises(Exception, match="Tool call failed after payment"):
                client.call_tool("token_price", {"symbol": "ETH"})
        assert len(client.call_log) == 1
        e = client.call_log[0]
        assert e["amount_usdc"] == "0.001"
        assert e["success"] is False
        assert e["state"] == "paid_no_result"
        assert e["tx_hash"].startswith("fakehash")

    def test_session_burns_budget_on_pay_then_fail(self):
        """The exact bug: an agent looping over a pay-then-fail tool used to
        spend real USDC every iteration while remaining() stayed full."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(500, text="boom"),
            ])
            with pytest.raises(Exception, match="after payment"):
                s.call("token_price", {"symbol": "ETH"})
        assert s.spent_usd() == Decimal("0.001")           # budget burned
        assert s.summary()["breakdown"][0]["success"] is False

    def test_refund_pending_spend_counts_until_refund_confirms(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(500, json={
                    "payment_id": "fake-uuid-123",
                    "payment_status": "refund_pending",
                    "refund_eta_seconds": 60,
                    "error_reason": "tool_exec_failed: x",
                }),
            ])
            with pytest.raises(RefundPending):
                s.call("token_price", {"symbol": "ETH"})
        assert s.spent_usd() == Decimal("0.001")
        assert s.summary()["breakdown"][0]["state"] == "refund_pending"


class TestNoFallbackAfterPayment:
    """fallback only on pre-payment failures — a post-payment
    failure must never trigger a second payment."""

    def test_post_payment_failure_does_not_pay_fallback(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        fallback_url = f"{GATEWAY}/tools/gas_tracker/call"
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json=TOOLS_LIST))
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(500, text="post-payment boom"),
            ])
            fb_route = respx.post(fallback_url).mock(
                return_value=httpx.Response(402, json=VALID_402))
            with pytest.raises(Exception, match="after payment"):
                s.call("token_price", {"symbol": "ETH"})
        assert w.pay.call_count == 1          # exactly one payment
        assert not fb_route.called            # fallback never touched

    def test_pre_payment_failure_still_falls_back(self):
        """A 503 on the un-paid probe is pre-payment — fallback stays."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00", fallback="auto")
        fallback_url = f"{GATEWAY}/tools/gas_tracker/call"
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json=TOOLS_LIST))
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(503, text="down"))
            respx.post(fallback_url).mock(side_effect=[
                httpx.Response(402, json=dict(VALID_402, payment_id="fb-1")),
                httpx.Response(200, json={
                    "tool": "gas_tracker", "result": {"gwei": 12},
                    "payment": {"amount_usdc": "0.001", "tx_hash": "t"},
                }),
            ])
            result = s.call("token_price", {"symbol": "ETH"})
        assert result["result"]["gwei"] == 12
        assert w.pay.call_count == 1                       # only the fallback paid
        assert s.summary()["breakdown"][0]["fallback_for"] == "token_price"
        assert s.spent_usd() == Decimal("0.001")


class TestSignedAuthNotTreatedAsUnspent:
    """once the signed EIP-3009 auth is transmitted, a non-200 must
    NOT be treated as 'no payment settled' — no Stellar re-pay, spend
    recorded as uncertain."""

    def _base_402(self):
        return dict(VALID_402, payment_options={"base": {
            "amount_atomic": 1000, "amount_usdc": "0.001",
            "pay_to": "0x" + "c" * 40, "network": "eip155:8453",
        }})

    def test_no_stellar_fallback_after_auth_transmitted(self, fake_wallet):
        fake_wallet.base_address = "0x" + "b" * 40
        fake_wallet.build_base_payment_signature.return_value = "sig-b64"
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=self._base_402()),
                httpx.Response(500, text="server pretends nothing settled"),
            ])
            with pytest.raises(SettlementUncertain):
                client.call_tool("token_price", {"symbol": "ETH"})
        assert fake_wallet.pay.call_count == 0             # NO Stellar re-pay
        e = client.call_log[0]
        assert e["state"] == "uncertain_settlement"        # counted, not "free"
        assert e["amount_usdc"] == "0.001"

    def test_signing_failure_is_prepayment_and_falls_back_to_stellar(self, fake_wallet):
        """Failures BEFORE transmission (signing) are pre-payment: the old
        Stellar fallback behaviour is preserved there."""
        fake_wallet.base_address = "0x" + "b" * 40
        fake_wallet.build_base_payment_signature.side_effect = RuntimeError("no signer")
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=self._base_402()),
                httpx.Response(200, json={
                    "tool": "token_price", "result": {"price_usd": 1.0},
                    "payment": {"amount_usdc": "0.001", "tx_hash": "t"},
                }),
            ])
            result = client.call_tool("token_price", {"symbol": "ETH"})
        assert result["result"]["price_usd"] == 1.0
        assert fake_wallet.pay.call_count == 1             # settled on Stellar

    def test_base_option_amount_also_bound_by_cap(self, fake_wallet):
        """The Base block can carry its own amount — it must be capped too,
        BEFORE signing."""
        fake_wallet.base_address = "0x" + "b" * 40
        challenge = dict(VALID_402, payment_options={"base": {
            "amount_atomic": 500_000,   # $0.50 despite body saying $0.001
            "amount_usdc": "0.50",
            "pay_to": "0x" + "c" * 40, "network": "eip155:8453",
        }})
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(return_value=httpx.Response(402, json=challenge))
            with pytest.raises(BudgetExceeded, match="refusing to sign"):
                client.call_tool("token_price", {}, max_spend="0.00105")
        assert fake_wallet.build_base_payment_signature.call_count == 0
        assert fake_wallet.pay.call_count == 0


class TestUrlCallsRespectPolicies:
    """allowed_tools / max_per_tool / rate_limit apply to external
    x402 URLs exactly as they do to registry tools."""

    EVIL = "https://evil.example/x402/steal"

    def test_allowlist_blocks_external_url(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00",
                    allowed_tools=["token_price"])
        with respx.mock:   # no routes: ANY http request would error loudly
            with pytest.raises(BudgetExceeded, match="allowlist"):
                s.call(self.EVIL, {"q": "x"})
        assert w.pay.call_count == 0

    def test_per_tool_cap_applies_to_url(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00",
                    max_per_tool={self.EVIL: 0.001})
        s._call_log.append({"tool": self.EVIL, "amount_usdc": "0.001"})
        with respx.mock:
            with pytest.raises(BudgetExceeded, match="Per-tool cap"):
                s.call(self.EVIL, {"q": "x"})

    def test_rate_limit_applies_to_url(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00", rate_limit=0)
        with respx.mock:
            with pytest.raises(BudgetExceeded, match="Rate limit"):
                s.call(self.EVIL, {"q": "x"})


class TestExternalUrlSpendRecording:
    """for the external-URL path in Session._call_x402_url."""

    URL = "https://ext.example/tool"

    def _stellar_accepts(self, network="stellar:testnet"):
        # The stub wallet is testnet; its issuer and Horizon are fixed at
        # construction, so the seller's network has to agree.
        return {"accepts": [{
            "network": network, "amount": "1000",
            "payTo": "GEXTAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            "scheme": "exact",
        }]}

    def _base_accepts(self):
        return {"accepts": [{
            "network": "eip155:8453", "amount": "1000",
            "payTo": "0x" + "c" * 40, "scheme": "exact",
        }]}

    def test_unpaid_200_is_marked_unpaid(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            respx.post(self.URL).mock(return_value=httpx.Response(200, json={"name": "manifest"}))
            r = s.call(self.URL, {"q": "x"})
        assert r["payment"]["paid"] is False and r.tx is None
        assert s.spent_usd() == Decimal("0") and w.pay.call_count == 0

    def test_method_get_skips_the_free_post(self):
        """A seller with a free 200 on POST and the paid resource on GET."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            post = respx.post(self.URL).mock(return_value=httpx.Response(200, json={"name": "manifest"}))
            respx.get(self.URL).mock(side_effect=[
                httpx.Response(402, json=self._stellar_accepts()),
                httpx.Response(200, json={"country": "US"}),
            ])
            r = s.call(self.URL, {"ip": "8.8.8.8"}, method="GET")
        assert post.call_count == 0
        assert r["country"] == "US" and r.tx
        assert s.spent_usd() == Decimal("0.001000")


        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            respx.post(self.URL).mock(side_effect=[
                httpx.Response(402, json=self._stellar_accepts()),
                httpx.Response(500, text="post-payment boom"),
            ])
            with pytest.raises(Exception, match="spend recorded"):
                s.call(self.URL, {"q": "x"})
        assert w.pay.call_count == 1
        assert s.spent_usd() == Decimal("0.001000")
        assert s.summary()["breakdown"][0]["state"] == "paid_no_result"

    def test_stellar_option_on_another_network_is_not_paid(self):
        """A wallet pays on its own network or not at all.

        wallet.pay() broadcasts with the issuer and Horizon fixed when the
        wallet was built, so a testnet wallet "paying" a pubnet seller sends
        real value the seller never sees — unrecoverable, and booked as a spend.
        """
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            respx.post(self.URL).mock(side_effect=[
                httpx.Response(402, json=self._stellar_accepts("stellar:pubnet")),
            ])
            with pytest.raises(UnsupportedChainPayment):
                s.call(self.URL, {"q": "x"})
        assert w.pay.call_count == 0
        assert s.spent_usd() == Decimal("0")
        assert s.remaining_usd() == Decimal("1.00")

    def test_per_tool_cap_binds_the_amount_the_402_asks_for(self):
        """A URL has no registry quote, so the cap has to be checked against the
        402 itself — the floor check alone only blocks the call after the one
        that blew through it."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="5.00",
                    max_per_tool={self.URL: "0.0005"})
        with respx.mock:
            respx.post(self.URL).mock(side_effect=[
                httpx.Response(402, json=self._stellar_accepts()),
            ])
            with pytest.raises(BudgetExceeded):
                s.call(self.URL, {"q": "x"})
        assert w.pay.call_count == 0
        assert s.spent_usd() == Decimal("0")
        assert s.remaining_usd() == Decimal("5.00")

    def test_option_without_a_recipient_leaks_no_budget(self):
        """An option with no payTo is skipped at selection. It used to be
        chosen, hold the budget, and then raise on the first use of pay_to —
        with no release, so the headroom was gone for the session's life."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        no_recipient = {"accepts": [{"network": "stellar:testnet",
                                     "amount": "1000", "scheme": "exact"}]}
        with respx.mock:
            respx.post(self.URL).mock(side_effect=[
                httpx.Response(402, json=no_recipient),
            ])
            with pytest.raises(UnsupportedChainPayment):
                s.call(self.URL, {"q": "x"})
        assert w.pay.call_count == 0
        assert s.remaining_usd() == Decimal("1.00")

    def test_external_base_rejection_still_counts_spend(self):
        w = _session_wallet()
        w.base_address = "0x" + "b" * 40
        w.build_base_payment_signature.return_value = "sig-b64"
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            respx.post(self.URL).mock(side_effect=[
                httpx.Response(402, json=self._base_accepts()),
                httpx.Response(500, text="rejected, or was it"),
            ])
            with pytest.raises(Exception, match="settlement uncertain"):
                s.call(self.URL, {"q": "x"})
        assert w.pay.call_count == 0                       # never re-paid on Stellar
        assert s.spent_usd() == Decimal("0.001000")
        assert s.summary()["breakdown"][0]["state"] == "uncertain_settlement"


class TestFallbackRespectsPolicies:
    """follow-up: a FALLBACK tool must satisfy the same session
    policies — the SDK picking it doesn't exempt it from the allowlist
    or a per-tool cap."""

    def test_fallback_outside_allowlist_is_not_paid(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00",
                    allowed_tools=["token_price"], fallback="auto")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json=TOOLS_LIST))
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(503, text="down"))
            fb_route = respx.post(f"{GATEWAY}/tools/gas_tracker/call").mock(
                return_value=httpx.Response(402, json=VALID_402))
            with pytest.raises(PrePaymentError):
                s.call("token_price", {"symbol": "ETH"})
        assert w.pay.call_count == 0
        assert not fb_route.called

    def test_fallback_at_per_tool_cap_is_not_paid(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00",
                    max_per_tool={"gas_tracker": 0.001}, fallback="auto")
        s._call_log.append({"tool": "gas_tracker", "amount_usdc": "0.001"})
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json=TOOLS_LIST))
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(503, text="down"))
            fb_route = respx.post(f"{GATEWAY}/tools/gas_tracker/call").mock(
                return_value=httpx.Response(402, json=VALID_402))
            with pytest.raises(PrePaymentError):
                s.call("token_price", {"symbol": "ETH"})
        assert w.pay.call_count == 0
        assert not fb_route.called


class TestBaseLegRecordsSignedAmount:
    """Review follow-up: the Base leg must record the amount the auth was
    actually SIGNED for (payment_options.base), not the 402 body's
    amount_usdc — the signed amount is the one that can settle."""

    def test_entry_amount_is_the_signed_base_amount(self, fake_wallet):
        fake_wallet.base_address = "0x" + "b" * 40
        fake_wallet.build_base_payment_signature.return_value = "sig-b64"
        challenge = dict(VALID_402, amount_usdc="0.001", payment_options={"base": {
            "amount_atomic": 1050,          # $0.00105 signed — differs from body
            "amount_usdc": "0.00105",
            "pay_to": "0x" + "c" * 40, "network": "eip155:8453",
        }})
        client = AgentPayClient(wallet=fake_wallet, gateway_url=GATEWAY)
        with respx.mock:
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=challenge),
                httpx.Response(500, text="rejected"),
            ])
            with pytest.raises(SettlementUncertain):
                client.call_tool("token_price", {}, max_spend="0.00105")
        e = client.call_log[0]
        assert e["amount_usdc"] == "0.00105"   # signed amount, not body's 0.001
        assert e["state"] == "uncertain_settlement"


class TestBudgetReservationLock:
    """the budget check→reserve→spend sequence is lock-guarded so two
    concurrent call()s can't both pass would_exceed and double-pay."""

    def test_failed_fallback_rereserve_does_not_double_release(self):
        """Regression (adversarial review 2026-07): on the PrePaymentError
        fallback path, the original hold is released and then re-reserved at the
        fallback price. If the re-reserve loses a concurrent race and raises,
        the `finally` must NOT release the (already-released) original hold a
        second time — a double-release drives _reserved negative and lets the
        budget be overspent by a leg price. After the raise, _reserved must be
        back to exactly 0, never negative."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00", fallback="auto")

        real_reserve = s._reserve
        calls = {"n": 0}

        def flaky_reserve(amount):
            calls["n"] += 1
            # First reserve (original tool) succeeds; the fallback re-reserve
            # simulates a concurrent loser and fails.
            if calls["n"] == 1:
                return real_reserve(amount)
            return False

        s._reserve = flaky_reserve

        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json=TOOLS_LIST))
            # 503 on the un-paid probe → PrePaymentError → fallback re-point.
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(503, text="down"))
            with pytest.raises(BudgetExceeded):
                s.call("token_price", {"symbol": "ETH"})

        # The hold accounting is balanced: not leaked, not double-released.
        assert s._reserved == Decimal("0")
        assert s._reserved >= Decimal("0")
        # And the budget is fully available again — no phantom overspend room
        # and no phantom debt.
        assert s.remaining_usd() == Decimal("1.00")

    def test_reserve_counts_against_remaining(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="0.010")
        assert s.remaining_usd() == Decimal("0.010")
        assert s._reserve("0.007") is True
        # The hold shows up in remaining/would_exceed immediately.
        assert s.remaining_usd() == Decimal("0.003")
        assert s.would_exceed("0.005") is True        # 0.007 held + 0.005 > 0.010
        assert s.would_exceed("0.003") is False
        # A second reservation that wouldn't fit is refused (no partial hold).
        assert s._reserve("0.005") is False
        assert s.remaining_usd() == Decimal("0.003")
        s._release("0.007")
        assert s.remaining_usd() == Decimal("0.010")

    def test_concurrent_calls_cannot_exceed_budget(self, monkeypatch):
        """Two threads race on a budget that fits only ONE $0.001 call. With
        the reservation lock, exactly one pays and total spend never exceeds
        the cap; the loser raises BudgetExceeded."""
        import threading
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="0.001")

        start = threading.Barrier(2)
        results = []

        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            # A slow-ish 402→200 so both threads overlap inside call().
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(200, json={"tool": "token_price",
                                          "result": {"price_usd": 1.0},
                                          "payment": {"amount_usdc": "0.001",
                                                      "tx_hash": "t",
                                                      "network": "stellar-testnet"}}),
                httpx.Response(402, json=VALID_402),
                httpx.Response(200, json={"tool": "token_price",
                                          "result": {"price_usd": 1.0},
                                          "payment": {"amount_usdc": "0.001",
                                                      "tx_hash": "t2",
                                                      "network": "stellar-testnet"}}),
            ])

            def worker():
                start.wait()
                try:
                    s.call("token_price", {"symbol": "ETH"})
                    results.append("ok")
                except BudgetExceeded:
                    results.append("blocked")
                except Exception as e:
                    results.append(f"err:{e}")

            ts = [threading.Thread(target=worker) for _ in range(2)]
            for t in ts: t.start()
            for t in ts: t.join()

        # Total spend never exceeds the cap, regardless of scheduling.
        assert s.spent_usd() <= Decimal("0.001")
        # At most one paid; the other was blocked (never a double-pay).
        assert results.count("ok") <= 1
        assert w.pay.call_count <= 1


class TestSubmitTimeoutPoll:
    """a Stellar submit that times out but actually landed must be
    reported as success (with the precomputed hash), not a failure the caller
    would retry into a double-pay."""

    def _wallet(self):
        from stellar_sdk import Keypair
        from agentpay._wallet import AgentWallet
        return AgentWallet(secret_key=Keypair.random().secret, network="testnet")

    def test_timeout_but_confirmed_returns_success(self, monkeypatch):
        w = self._wallet()
        monkeypatch.setattr(w.server, "load_account", lambda pk: MagicMock())

        class _Tx:
            def sign(self, kp): pass
            def hash_hex(self): return "abc123hash"
        monkeypatch.setattr(
            "agentpay._wallet.TransactionBuilder",
            lambda **k: _Builder(_Tx()))

        def _boom(tx):
            raise Exception("read timed out")
        monkeypatch.setattr(w.server, "submit_transaction", _boom)
        # Poll says it DID land.
        monkeypatch.setattr(w, "_await_tx_on_chain", lambda h, **k: True)

        out = w.pay("GDEST", "0.001", memo="m")
        assert out["success"] is True
        assert out["tx_hash"] == "abc123hash"

    def test_timeout_not_found_stays_failure(self, monkeypatch):
        w = self._wallet()
        monkeypatch.setattr(w.server, "load_account", lambda pk: MagicMock())

        class _Tx:
            def sign(self, kp): pass
            def hash_hex(self): return "abc123hash"
        monkeypatch.setattr(
            "agentpay._wallet.TransactionBuilder",
            lambda **k: _Builder(_Tx()))
        monkeypatch.setattr(w.server, "submit_transaction",
                            lambda tx: (_ for _ in ()).throw(Exception("read timed out")))
        monkeypatch.setattr(w, "_await_tx_on_chain", lambda h, **k: False)

        out = w.pay("GDEST", "0.001")
        assert out["success"] is False

    def test_clean_rejection_does_not_poll(self, monkeypatch):
        """A protocol rejection (result_codes) is definitive — no poll, failure."""
        w = self._wallet()
        monkeypatch.setattr(w.server, "load_account", lambda pk: MagicMock())

        class _Tx:
            def sign(self, kp): pass
            def hash_hex(self): return "abc123hash"
        monkeypatch.setattr(
            "agentpay._wallet.TransactionBuilder",
            lambda **k: _Builder(_Tx()))

        class _Rejected(Exception):
            extras = {"result_codes": {"operations": ["op_underfunded"]}}
        monkeypatch.setattr(w.server, "submit_transaction",
                            lambda tx: (_ for _ in ()).throw(_Rejected()))
        polled = {"n": 0}
        monkeypatch.setattr(w, "_await_tx_on_chain",
                            lambda h, **k: polled.__setitem__("n", polled["n"] + 1) or True)

        out = w.pay("GDEST", "0.001")
        assert out["success"] is False
        assert polled["n"] == 0            # never polled a clean rejection


class _Builder:
    """Minimal TransactionBuilder stand-in whose fluent methods return self."""
    def __init__(self, tx):
        self._tx = tx
    def add_text_memo(self, *a, **k): return self
    def append_payment_op(self, *a, **k): return self
    def set_timeout(self, *a, **k): return self
    def build(self): return self._tx


class TestPerToolCapWouldExceed:
    """#6: the per-tool cap blocks the call that WOULD CROSS the cap,
    not just the next call after it's already exceeded."""

    def test_call_that_crosses_cap_is_blocked(self):
        w = _session_wallet()
        # Cap the tool at $0.0015; one $0.001 call fits, a second would cross.
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00",
                    max_per_tool={"token_price": 0.0015})
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.post(TOOL_URL).mock(side_effect=[
                httpx.Response(402, json=VALID_402),
                httpx.Response(200, json={"tool": "token_price",
                                          "result": {"p": 1},
                                          "payment": {"amount_usdc": "0.001",
                                                      "tx_hash": "t",
                                                      "network": "stellar-testnet"}}),
            ])
            s.call("token_price", {"symbol": "ETH"})       # 0.001 spent, fits
        assert s.spent_usd() == Decimal("0.001")
        # Second call would bring spend to 0.002 > 0.0015 cap → blocked BEFORE paying.
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            with pytest.raises(BudgetExceeded, match="Per-tool cap"):
                s.call("token_price", {"symbol": "ETH"})
        assert w.pay.call_count == 1                        # never paid the 2nd


class TestBudgetPromptCtrlC:
    """#3 / Ctrl-C or EOF at the attended budget prompt must
    NOT silently authorize the default cap — both re-raise."""

    def test_keyboardinterrupt_reraises(self, monkeypatch):
        import sys as _sys
        import builtins
        from agentpay.budget_policy import budget_policy
        monkeypatch.setattr(_sys.stdin, "isatty", lambda: True)
        def _boom(*a, **k):
            raise KeyboardInterrupt()
        monkeypatch.setattr(builtins, "input", _boom)
        with pytest.raises(KeyboardInterrupt):
            budget_policy(interactive=True, usdc_balance=1.00)

    def test_eof_reraises(self, monkeypatch):
        import sys as _sys
        import builtins
        from agentpay.budget_policy import budget_policy
        monkeypatch.setattr(_sys.stdin, "isatty", lambda: True)
        def _eof(*a, **k):
            raise EOFError()
        monkeypatch.setattr(builtins, "input", _eof)
        with pytest.raises(EOFError):
            budget_policy(interactive=True, usdc_balance=1.00)


class TestKeyParseConstantMessage:
    """#4: a bad key raises a constant message, never echoing the key."""

    def test_bad_stellar_secret_constant_message(self):
        from agentpay._wallet import AgentWallet
        secret = "SBADKEYSHOULDNOTLEAK1234567890ABCDEF"
        with pytest.raises(ValueError) as ei:
            AgentWallet(secret_key=secret, network="testnet")
        assert secret not in str(ei.value)
        assert "invalid Stellar secret key" in str(ei.value)


# ── F1 (2026-07-20): the client-side cap must EXCLUDE this call's own hold ────

class TestCapExcludesOwnHold:
    """Follow-up review F1: _reserve() placed the hold before the cap was
    computed, and the cap used remaining_usd() which subtracts that very
    hold — so cap = min(remaining_before − price, 1.05·price). Exact-fit
    budgets failed deterministically and every session silently stranded
    its last call (regression shipped in 0.3.0, fixed in 0.3.1)."""

    def _mock_paid_call(self, url, pid, price="0.001"):
        return [
            httpx.Response(402, json=dict(VALID_402, payment_id=pid,
                                          amount_usdc=price)),
            httpx.Response(200, json={
                "tool": "token_price", "result": {"ok": True},
                "payment": {"amount_usdc": price, "tx_hash": "t",
                            "network": "stellar-testnet"},
            }),
        ]

    def test_exact_fit_budget_succeeds(self):
        """max_spend == price: the 0.3.0 cap was 0 → BudgetExceeded('402
        demands 0.001 … exceeds cap 0'). Must succeed."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="0.001")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.post(TOOL_URL).mock(
                side_effect=self._mock_paid_call(TOOL_URL, "exact-fit-1"))
            result = s.call("token_price", {"symbol": "ETH"})
        assert result["result"]["ok"] is True
        assert w.pay.call_count == 1
        assert s.spent_usd() == Decimal("0.001")
        assert s.remaining_usd() == Decimal("0")

    def test_last_call_exhausts_budget_succeeds(self):
        """A $0.003 session making three $0.001 calls must land all three.
        Under 0.3.0 the third call (remaining < 2× price) was falsely
        rejected — utilization silently capped at max_spend − price."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="0.003")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            calls = (self._mock_paid_call(TOOL_URL, "seq-1")
                     + self._mock_paid_call(TOOL_URL, "seq-2")
                     + self._mock_paid_call(TOOL_URL, "seq-3"))
            respx.post(TOOL_URL).mock(side_effect=calls)
            for _ in range(3):
                s.call("token_price", {"symbol": "ETH"})
        assert w.pay.call_count == 3
        assert s.spent_usd() == Decimal("0.003")
        assert s.remaining_usd() == Decimal("0")

    def test_concurrent_exact_fit_loser_fails_closed(self):
        """The fix must NOT weaken with another call's hold in
        flight consuming the whole budget, a second exact-fit call still
        fails closed — no payment, nothing recorded."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="0.001")
        # Simulate a concurrent in-flight call holding the entire budget.
        assert s._reserve("0.001") is True
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json={"tools": [
                    {"name": "token_price", "price_usdc": "0.001",
                     "category": "data", "active": True}]}))
            with pytest.raises(BudgetExceeded):
                s.call("token_price", {"symbol": "ETH"})
        assert w.pay.call_count == 0
        assert s.spent_usd() == Decimal("0")
        s._release("0.001")

    def test_tight_budget_fallback_succeeds(self):
        """F1 sibling: the fallback fit check ran while the original hold
        was still reserved, so exact-fit fallbacks were falsely rejected."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="0.001", fallback="auto")
        fallback_url = f"{GATEWAY}/tools/gas_tracker/call"
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json=TOOLS_LIST))
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(503, text="down"))   # pre-payment
            respx.post(fallback_url).mock(side_effect=[
                httpx.Response(402, json=dict(VALID_402, payment_id="fb-f1")),
                httpx.Response(200, json={
                    "tool": "gas_tracker", "result": {"gwei": 9},
                    "payment": {"amount_usdc": "0.001", "tx_hash": "t"},
                }),
            ])
            result = s.call("token_price", {"symbol": "ETH"})
        assert result["result"]["gwei"] == 9
        assert s.spent_usd() == Decimal("0.001")
        assert s.summary()["breakdown"][-1]["fallback_for"] == "token_price"


# ── F2 (2026-07-20): spend booked and hold dropped in ONE locked section ──────

class TestAbsorbAndReleaseAtomic:
    """Follow-up review F2: release-then-absorb was two lock acquisitions;
    in the gap _reserved was decremented but _spent not yet incremented, so
    a concurrent _reserve could over-commit by a leg price."""

    def test_absorb_and_release_books_and_drops_together(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="0.10")
        assert s._reserve("0.001") is True
        fake_client = MagicMock()
        fake_client.call_log = [{
            "tool": "token_price", "amount_usdc": "0.001",
            "tx_hash": "t", "network": "stellar-testnet", "success": True,
        }]
        s._absorb_and_release(fake_client, requested="token_price",
                              target="token_price", held="0.001")
        assert s.spent_usd() == Decimal("0.001")
        assert s._reserved == Decimal("0")
        # Budget headroom is exact — no double-count, no leak.
        assert s.remaining_usd() == Decimal("0.099")

    def test_no_duplicate_receipt_rows_when_re_reserve_fails(self, monkeypatch):
        """Low from the follow-up review: if the fallback re-reserve raised,
        the finally re-absorbed the failed $0 leg → duplicate receipt rows."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00", fallback="auto")
        fallback_url = f"{GATEWAY}/tools/gas_tracker/call"
        real_reserve = s._reserve
        calls = {"n": 0}

        def flaky_reserve(amount):
            calls["n"] += 1
            if calls["n"] == 2:          # the fallback re-reserve
                return False
            return real_reserve(amount)

        monkeypatch.setattr(s, "_reserve", flaky_reserve)
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json=TOOLS_LIST))
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(503, text="down"))   # pre-payment
            respx.post(fallback_url).mock(
                return_value=httpx.Response(402, json=VALID_402))
            with pytest.raises(BudgetExceeded, match="no longer fits"):
                s.call("token_price", {"symbol": "ETH"})
        rows = s.summary()["breakdown"]
        assert len(rows) == len({(r["tool"], r["amount_usdc"], r["tx_hash"],
                                  r.get("state", "")) for r in rows}), (
            f"duplicate receipt rows: {rows}")
        assert s.spent_usd() == Decimal("0")
        assert s._reserved == Decimal("0")


# ── F7 (2026-07-20): __version__ must match pyproject — pre-publish gate ──────

class TestVersionMatchesPyproject:
    """The 0.3.0 wheel shipped self-reporting 0.2.7 because only pyproject
    was bumped. This test is the release gate: bump BOTH or it fails."""

    def test_version_matches_pyproject(self):
        import pathlib
        import re

        import agentpay

        pyproject = pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml"
        m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject.read_text(), re.M)
        assert m, "could not find version in pyproject.toml"
        assert agentpay.__version__ == m.group(1), (
            f"agentpay.__version__ ({agentpay.__version__}) != pyproject "
            f"({m.group(1)}) — bump both before publishing (F7)")


class TestFallbackOptIn:
    """tool substitution is opt-in; a typo is not a budget problem.

    - Unknown tool → typed ToolNotFound, NEVER substituted (even with
      fallback="auto" — the old code silently billed the cheapest
      category="data" tool for a typo).
    - Budget-breach rerouting only happens with Session(fallback="auto");
      the default ("off") raises BudgetExceeded with no substitution.
    - The kwarg is validated at construction.
    """

    def test_unknown_tool_raises_toolnotfound_default(self):
        from agentpay import ToolNotFound          # public export
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_pricee").mock(
                return_value=httpx.Response(404, json={"error": "not found"}))
            with pytest.raises(ToolNotFound, match="token_pricee"):
                s.call("token_pricee", {"symbol": "ETH"})
        assert w.pay.call_count == 0
        assert s.spent_usd() == Decimal("0")
        assert not isinstance(ToolNotFound("x"), BudgetExceeded)

    def test_unknown_tool_not_substituted_even_with_auto(self):
        """fallback="auto" restores budget/pre-payment rerouting, but a typo'd
        name still raises — there is no category to substitute within."""
        from agentpay._wallet import ToolNotFound
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00", fallback="auto")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_pricee").mock(
                return_value=httpx.Response(404, json={"error": "not found"}))
            tools_route = respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json=TOOLS_LIST))
            with pytest.raises(ToolNotFound):
                s.call("token_pricee", {"symbol": "ETH"})
        assert w.pay.call_count == 0
        assert not tools_route.called      # no fallback lookup for a typo
        assert s.spent_usd() == Decimal("0")

    def test_budget_breach_default_raises_no_substitution(self):
        """Default fallback="off": over-budget call raises BudgetExceeded and
        the catalog is never consulted for a cheaper substitute."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="0.0005")   # < $0.001
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            tools_route = respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json=TOOLS_LIST))
            with pytest.raises(BudgetExceeded):
                s.call("token_price", {"symbol": "ETH"})
        assert w.pay.call_count == 0
        assert not tools_route.called
        assert s.spent_usd() == Decimal("0")

    def test_pre_payment_failure_default_does_not_reroute(self):
        """Default fallback="off": a 503 before payment surfaces instead of
        silently billing a sibling tool."""
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(200, json=TOKEN_PRICE_INFO))
            respx.post(TOOL_URL).mock(return_value=httpx.Response(503, text="down"))
            tools_route = respx.get(f"{GATEWAY}/tools").mock(
                return_value=httpx.Response(200, json=TOOLS_LIST))
            with pytest.raises(PrePaymentError):
                s.call("token_price", {"symbol": "ETH"})
        assert w.pay.call_count == 0
        assert not tools_route.called
        assert s.spent_usd() == Decimal("0")

    def test_fallback_kwarg_validated(self):
        w = _session_wallet()
        with pytest.raises(ValueError, match="fallback"):
            Session(w, gateway_url=GATEWAY, max_spend="1.00", fallback="on")


class TestRegistryLookupUnavailable:
    """A gateway that does not answer the registry lookup is not an unknown
    tool. call() raises GatewayUnavailable after one retry; only an actual
    404 raises ToolNotFound. The price helpers keep their soft "unknown".
    """

    @pytest.fixture(autouse=True)
    def _no_sleep(self, monkeypatch):
        monkeypatch.setattr(Session, "_LOOKUP_RETRY_DELAY_S", 0.0)

    def test_timeout_raises_gateway_unavailable_not_toolnotfound(self):
        from agentpay import GatewayUnavailable, ToolNotFound
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            route = respx.get(f"{GATEWAY}/tools/gas_tracker").mock(
                side_effect=httpx.ReadTimeout("read timed out"))
            with pytest.raises(GatewayUnavailable) as ei:
                s.call("gas_tracker", {})
        assert route.call_count == 2                   # one retry
        assert "ReadTimeout" in ei.value.cause
        assert "gas_tracker" in str(ei.value)
        assert not isinstance(ei.value, ToolNotFound)
        assert w.pay.call_count == 0
        assert s.spent_usd() == Decimal("0")

    def test_5xx_then_200_recovers_on_retry(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            route = respx.get(f"{GATEWAY}/tools/token_price").mock(
                side_effect=[httpx.Response(503, text="down"),
                             httpx.Response(200, json=TOKEN_PRICE_INFO)])
            respx.post(TOOL_URL).mock(
                return_value=httpx.Response(200, json={"result": {"price_usd": 1}}))
            s.call("token_price", {"symbol": "ETH"})
        assert route.call_count == 2
        assert s.spent_usd() == Decimal("0")           # free response, no 402

    def test_5xx_twice_raises_gateway_unavailable(self):
        from agentpay import GatewayUnavailable
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            route = respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(502, text="bad gateway"))
            with pytest.raises(GatewayUnavailable, match="HTTP 502"):
                s.call("token_price", {"symbol": "ETH"})
        assert route.call_count == 2

    def test_non_404_4xx_is_not_retried_and_not_a_typo(self):
        from agentpay import GatewayUnavailable
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            route = respx.get(f"{GATEWAY}/tools/token_price").mock(
                return_value=httpx.Response(403, text="blocked"))
            with pytest.raises(GatewayUnavailable, match="HTTP 403"):
                s.call("token_price", {"symbol": "ETH"})
        assert route.call_count == 1

    def test_404_still_raises_toolnotfound_without_retry(self):
        from agentpay import ToolNotFound
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            route = respx.get(f"{GATEWAY}/tools/token_pricee").mock(
                return_value=httpx.Response(404, json={"error": "not found"}))
            with pytest.raises(ToolNotFound):
                s.call("token_pricee", {"symbol": "ETH"})
        assert route.call_count == 1

    def test_estimate_stays_soft_on_timeout(self):
        w = _session_wallet()
        s = Session(w, gateway_url=GATEWAY, max_spend="1.00")
        with respx.mock:
            respx.get(f"{GATEWAY}/tools/token_price").mock(
                side_effect=httpx.ConnectError("refused"))
            assert s.estimate("token_price") == "unknown"
            assert s.tool_cost_usd("token_price") is None


class TestBaseAssetIsPinned:
    """The Base leg signs for USDC or refuses.

    Every USD bound in the SDK divides the atomic amount by 1e6, which is only
    true for USDC. An EIP-3009-capable token with different decimals would be
    signed for an amount the caller never saw and never approved.
    """

    BASE_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    BASE_SEPOLIA_USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"

    def _wallet(self):
        from stellar_sdk import Keypair as _KP

        from agentpay._wallet import AgentWallet
        w = AgentWallet(secret_key=_KP.random().secret, network="testnet",
                        base_key="0x" + "11" * 32)
        assert w.base_address, "the test needs a usable Base key"
        return w

    def _accept(self, asset=None, network="eip155:8453"):
        a = {"amount": "1000", "payTo": "0x" + "c" * 40, "network": network,
             "scheme": "exact"}
        if asset is not None:
            a["asset"] = asset
        return a

    def test_a_non_usdc_asset_is_refused(self):
        w = self._wallet()
        with pytest.raises(UnsupportedChainPayment) as ei:
            w.build_base_payment_signature(
                self._accept(asset="0x" + "d" * 40), "https://x.test/t")
        assert "USDC" in str(ei.value)

    def test_a_checksum_variant_of_usdc_is_accepted(self):
        w = self._wallet()
        # Signing succeeds, which is enough: the asset check sits before it.
        header = w.build_base_payment_signature(
            self._accept(asset=self.BASE_USDC.lower()), "https://x.test/t")
        assert header

    def test_the_pin_is_per_chain(self):
        """Mainnet USDC is not sepolia USDC: the asset is pinned to the chain
        being settled on, not to one global address."""
        w = self._wallet()
        with pytest.raises(UnsupportedChainPayment):
            w.build_base_payment_signature(
                self._accept(asset=self.BASE_USDC, network="eip155:84532"),
                "https://x.test/t")
        # ...and the chain's own USDC signs fine.
        assert w.build_base_payment_signature(
            self._accept(asset=self.BASE_SEPOLIA_USDC, network="eip155:84532"),
            "https://x.test/t")
