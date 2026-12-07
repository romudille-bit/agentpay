"""
wallet.py — Agent-side Stellar wallet + budget session management.

Two main classes:
  AgentWallet  — Stellar wallet that sends USDC payments
  Session      — Budget-aware session with fallback routing
"""

import base64
import hashlib
import json
import os
import re

import httpx
import logging
import secrets
import threading
import time
from decimal import Decimal
from typing import Callable, Optional

from stellar_sdk import (
    Keypair, Server, Network, Asset,
    TransactionBuilder
)

# ── Bazaar discovery endpoint (read-only, no API key required) ─────────────────
BAZAAR_SEARCH_URL = "https://api.cdp.coinbase.com/platform/v2/x402/discovery/search"

logger = logging.getLogger(__name__)

HORIZON_TESTNET = "https://horizon-testnet.stellar.org"
HORIZON_MAINNET = "https://horizon.stellar.org"

# ── Stacks (sBTC) settlement ─────────────────────────────────────────────────
STACKS_API_TESTNET = "https://api.testnet.hiro.so"
STACKS_API_MAINNET = "https://api.hiro.so"
# STX network fee when neither the 402's stacks option nor STACKS_FEE_MICROSTX
# provides one. The 402's suggestion is clamped to STACKS_MAX_FEE_MICROSTX
# (env can only lower it): the fee leaves the payer's STX balance, so a
# gateway must not be able to name it freely.
DEFAULT_STACKS_FEE_MICROSTX = 3000
MAX_STACKS_FEE_MICROSTX = 50_000
USDC_ISSUER_TESTNET = "GBBD47IF6LWK7P7MDEVSCWR7DPUWV3NY3DTQEVFL4NAT4AQH3ZLLFLA5"
USDC_ISSUER_MAINNET = "GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN"


# ── Exceptions ────────────────────────────────────────────────────────────────


def _settlement_from_headers(headers) -> dict | None:
    """Parse the x402 settlement header a seller returns on a paid 200.

    v2: `PAYMENT-RESPONSE`, v1: `X-PAYMENT-RESPONSE` — base64 (standard or
    urlsafe, padding optional) JSON like
    {"success": true, "transaction": "0x…", "network": "eip155:8453",
     "payer": "0x…"}. Some servers spell the hash txHash / tx_hash /
    transactionHash. Returns {"tx_hash", "network", "payer", "success"} or
    None when absent/undecodable. Does not raise: a bad header must not turn
    a successful paid call into a failure (the spend is already booked)."""
    if not headers:
        return None
    raw = None
    for name in ("PAYMENT-RESPONSE", "X-PAYMENT-RESPONSE"):
        try:
            raw = headers.get(name)
        except Exception:
            raw = None
        if raw:
            break
    if not raw:
        return None
    try:
        text = str(raw).strip()
        data = None
        if text.startswith("{"):
            data = json.loads(text)
        else:
            padded = text + "=" * (-len(text) % 4)
            for dec in (base64.b64decode, base64.urlsafe_b64decode):
                try:
                    data = json.loads(dec(padded).decode("utf-8"))
                    break
                except Exception:
                    continue
        if not isinstance(data, dict):
            return None
        tx = (data.get("transaction") or data.get("txHash") or data.get("tx_hash")
              or data.get("transactionHash") or "")
        return {
            "tx_hash": str(tx) if tx else "",
            "network": str(data.get("network") or "") or None,
            "payer": str(data.get("payer") or "") or None,
            "success": data.get("success"),
        }
    except Exception:
        return None

def _params_key(parameters) -> str:
    """Stable fingerprint of a call's parameters, for spotting the same call
    paid for repeatedly. Not a secret; unhashable input just yields ""."""
    try:
        return hashlib.sha256(
            json.dumps(parameters, sort_keys=True, default=str).encode()
        ).hexdigest()[:16]
    except Exception:
        return ""


class BudgetExceeded(Exception):
    """Raised when a tool call would exceed the session budget."""
    pass


class PolicyRejected(BudgetExceeded):
    """A session spending rule refused the call before anything was signed or
    paid: recipient not on the allowlist, amount over the per-call maximum.
    Subclasses BudgetExceeded so existing handlers keep catching it.

    Attributes:
        rule:    which rule fired ("allowed_recipients", "max_per_call",
                 "approve_above").
        chain:   the rail the payment would have used, when known.
        pay_to:  the recipient the 402 named, when known.
        amount:  the USD amount the call would have cost, as a string.
    """
    def __init__(self, message: str, *, rule: str, chain: str = "",
                 pay_to: str = "", amount: str = ""):
        super().__init__(message)
        self.rule, self.chain, self.pay_to, self.amount = rule, chain, pay_to, amount


class ApprovalRequired(PolicyRejected):
    """The call is above the session's approval threshold and no approver
    confirmed it. Nothing was signed; approve and call again."""
    def __init__(self, message: str, **kw):
        super().__init__(message, rule="approve_above", **kw)


class ToolNotFound(Exception):
    """Raised when the requested tool name does not exist on the gateway.

    A typo'd or unknown tool is an input error, not a budget problem — it is
    never substituted with another tool and never raises BudgetExceeded.
    Check the name against GET {gateway_url}/tools. Raised only on an actual
    404 from the gateway; a gateway that does not answer raises
    GatewayUnavailable instead.
    """
    pass


class GatewayUnavailable(Exception):
    """Raised when the gateway did not answer a registry lookup: a connection
    error, a timeout, or a 5xx, after one retry.

    Distinct from ToolNotFound because the tool may well exist and the same
    call can succeed a moment later. Nothing was signed or paid.

    Attributes:
        cause: the transport error or the HTTP status, as a short string.
    """
    def __init__(self, message: str, *, cause: str = ""):
        super().__init__(message)
        self.cause = cause


class PaymentFailed(Exception):
    """
    Raised when the on-chain payment itself fails (insufficient funds,
    wallet not initialized, network error, etc.).

    The message is a short, human-readable reason like
    'stellar:op_underfunded' or 'stellar:tx_insufficient_fee', not a raw
    XDR dump. Catch this in routine code to skip on payment errors without
    flooding logs.
    """
    pass


class UnsupportedChainPayment(PaymentFailed):
    """
    Raised when a 402's only payment options are on chains this wallet cannot
    settle — e.g. a Base/Stellar wallet meeting an Avalanche-only
    (eip155:43114) or Arbitrum-only (eip155:42161) seller.

    This is not a settlement failure: no signature is produced and no value can
    move, so the seller should not be scored as a delivery failure. It
    subclasses PaymentFailed so existing ``except PaymentFailed`` handlers keep
    catching it, but carries the offered CAIP-2 networks so a caller can
    record the unserved-chain demand as a discovery signal rather than a fault.

    Attributes:
        offered_networks: CAIP-2 networks the 402 advertised that this wallet
                          can't settle (read from the live 402, not from
                          discovery metadata).
        settleable:       the chains this wallet can pay on.
    """
    def __init__(self, message: str, offered_networks=None, settleable=None):
        super().__init__(message)
        self.offered_networks = list(offered_networks or [])
        self.settleable = list(settleable or [])


class SettlementUncertain(PaymentFailed):
    """
    Raised when a signed payment was transmitted but the gateway could not
    confirm settlement within the request window. The transaction may be — and
    on the Stacks rail usually is — live on-chain, confirming asynchronously
    (Stacks testnet blocks take minutes; the gateway can't hold an open HTTP
    connection that long). Distinct from PaymentFailed (nothing settled) and
    RefundPending (settled, then the tool failed).

    The spend is recorded; do not retry the call (a retry would double-pay).
    On the Stacks rail, ``Session.redeem(exc)`` / ``AgentPayClient.redeem(exc)``
    waits for the transaction to confirm and re-presents the same signed
    payment, which the gateway honours exactly once. Subclasses PaymentFailed
    so existing ``except PaymentFailed`` handlers still catch it.

    Attributes:
        tx_hash:     the transmitted transaction id, when known.
        network:     the settlement network ("stacks" / "base").
        redeem_ctx:  what redeem() needs to re-present the payment (Stacks).
    """
    def __init__(self, message: str, *, tx_hash: str = "", network: str = "",
                 redeem_ctx: dict | None = None):
        super().__init__(message)
        self.tx_hash = tx_hash
        self.network = network
        self.redeem_ctx = redeem_ctx


class PrePaymentError(Exception):
    """
    Raised when a tool call fails before any funds move and before any
    signed payment authorization leaves the process — e.g. the initial
    request errored, the 402 couldn't be parsed, or the gateway returned
    an unexpected status on the un-paid probe.

    This is the only failure class Session.call() will fall back on:
    anything else is treated as potentially-paid (fail closed) so a
    fallback can never turn into a second payment.
    """
    pass


class RefundPending(Exception):
    """
    Raised when the gateway accepted the payment on-chain but the tool
    execution itself failed. The gateway has marked the row for refund;
    the agent's USDC is on its way back (or already arrived).

    Surfaces the gateway's refund contract — the 500 response body carries `payment_status`,
    `refund_eta_seconds`, and `payment_id`, and this exception type
    lets callers branch on the failure mode without parsing JSON:

        try:
            result = session.call("token_price", {"symbol": "ETH"})
            use(result["result"])
        except RefundPending as e:
            log_warn(
                f"refund queued for {e.payment_id}, "
                f"tx will appear within ~{e.refund_eta_seconds}s"
            )
        except PaymentFailed:
            # On-chain payment failed (wallet empty, no trustline, etc.)
            skip()

    Attributes:
        payment_id: UUID echoed back by the gateway; cross-references
                    payment_logs row for manual reconciliation.
        refund_eta_seconds: gateway's estimate for when the refund tx
                    will appear on-chain. None when the gateway's
                    REFUND_ENABLED flag is False (dark-launch mode);
                    in that case the agent should treat it as
                    "lost until manually reconciled" and may want to
                    escalate.
        error_reason: short string describing what went wrong upstream,
                    starts with 'tool_exec_failed:' for the common case.
        payment_status: raw value from the gateway — either
                    'refund_pending' (worker will retry) or
                    'refund_disabled' (worker is off, manual handling
                    needed). Callers can branch on this if they want
                    sub-states without separate exception classes.
    """
    def __init__(
        self,
        message: str = "",
        *,
        payment_id: str = "",
        refund_eta_seconds = None,
        error_reason: str = "",
        payment_status: str = "",
    ):
        super().__init__(message or error_reason or "refund pending")
        self.payment_id = payment_id
        self.refund_eta_seconds = refund_eta_seconds
        self.error_reason = error_reason
        self.payment_status = payment_status


def _is_timeout_error(exc) -> bool:
    """Does this exception look like a submit timeout / transport loss
    (as opposed to a clean protocol rejection like op_underfunded)? On these
    the tx may actually have been accepted, so the caller should poll for the
    precomputed hash before declaring failure."""
    # A stellar-sdk error carrying result_codes is a definitive on-chain
    # rejection, not a timeout, so polling is skipped for those.
    extras = getattr(exc, "extras", None)
    if isinstance(extras, dict) and extras.get("result_codes"):
        return False
    name = exc.__class__.__name__.lower()
    text = f"{name} {str(exc)[:200]}".lower()
    needles = ("timeout", "timed out", "connect", "read", "temporarily",
               "connection", "504", "502", "503", "network")
    return any(n in text for n in needles)


def _extract_stellar_reason(exc) -> str:
    """
    Pull a short, clean reason string out of a stellar-sdk exception.

    Stellar errors carry the real cause in `extras.result_codes` — the
    str() of the exception itself can be a massive XDR dump that is
    useless in logs. This returns 'stellar:op_underfunded' or similar.
    """
    try:
        extras = getattr(exc, "extras", None) or {}
        if isinstance(extras, dict):
            codes = extras.get("result_codes") or {}
            if isinstance(codes, dict):
                ops = codes.get("operations")
                if isinstance(ops, list) and ops:
                    return f"stellar:{ops[0]}"
                tx = codes.get("transaction")
                if tx:
                    return f"stellar:{tx}"
        title = getattr(exc, "title", None) or getattr(exc, "message", None)
        if title:
            return f"stellar:{str(title)[:80]}"
    except Exception:
        pass
    first = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
    return first[:200]


# ── Stellar Wallet ────────────────────────────────────────────────────────────


def _env_sponsored_preference() -> Optional[bool]:
    """STACKS_SPONSORED: auto/unset → None, 1/true/always → True, 0/false/never → False."""
    raw = os.environ.get("STACKS_SPONSORED", "").strip().lower()
    if raw in ("1", "true", "yes", "always", "required"):
        return True
    if raw in ("0", "false", "no", "never"):
        return False
    return None


class AgentWallet:
    """
    Multi-network wallet for an AI agent.
    Supports Stellar (primary) and Base EVM (optional) USDC payments.

    Args:
        secret_key:   Stellar secret key (S...). Optional — omit for a
                      Stacks/Base-only wallet: an ephemeral Stellar identity
                      is generated and the Stellar pay path is disabled.
        network:      "mainnet" or "testnet" (applies to Stellar).
        base_key:     Optional Base/EVM private key (0x...) for paying
                      x402 tools that only accept Base USDC.
                      Read from env var BASE_AGENT_KEY if not passed.
        stacks_key:   Optional Stacks private key (64 hex, or 66 hex ending
                      in 01) for sBTC settlement over the Stacks x402 rail.
                      Read from env var STACKS_AGENT_KEY if not passed.
        stacks_sponsored: None (default) signs a sponsored, fee-0 tx whenever
                      the 402 offers sponsorship; True requires it; False
                      always pays the STX fee itself. Env STACKS_SPONSORED
                      (auto|1|0) when not passed.

    Example:
        wallet = AgentWallet(
            secret_key=os.environ["STELLAR_SECRET"],
            network="mainnet",
            base_key=os.environ.get("BASE_AGENT_KEY"),
        )
    """

    # Base mainnet config
    BASE_RPC_URL   = "https://mainnet.base.org"
    BASE_CHAIN_ID  = 8453
    BASE_USDC      = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    # ERC20 transfer(address,uint256) selector
    _ERC20_TRANSFER_SIG = bytes.fromhex("a9059cbb")

    def __init__(self, secret_key: str = None, network: str = "testnet", *,
                 base_key: str = None, stacks_key: str = None,
                 stacks_sponsored: Optional[bool] = None):
        # secret_key is optional: a Stacks/Base-only payer can omit it. An
        # ephemeral Stellar keypair is generated so the wallet keeps a working
        # in-process identity (public_key, request signing), and the Stellar
        # pay path is guarded with a clear error instead of failing at Horizon
        # on an unfunded random account. Note the ephemeral identity differs
        # per process.
        self.stellar_ephemeral = secret_key is None
        if secret_key is None:
            self.keypair = Keypair.random()
        else:
            # Key parsing is wrapped so a malformed secret raises a constant
            # message: a raw stellar_sdk error can echo fragments of the key
            # into logs/tracebacks.
            try:
                self.keypair = Keypair.from_secret(secret_key)
            except Exception:
                raise ValueError("invalid Stellar secret key (expected S...)") from None
        self.network = network
        self.server = Server(HORIZON_TESTNET if network == "testnet" else HORIZON_MAINNET)
        self.network_passphrase = (
            Network.TESTNET_NETWORK_PASSPHRASE
            if network == "testnet"
            else Network.PUBLIC_NETWORK_PASSPHRASE
        )
        self.usdc = Asset(
            "USDC",
            USDC_ISSUER_TESTNET if network == "testnet" else USDC_ISSUER_MAINNET
        )
        self._total_spent = Decimal("0")

        # ── Base/EVM wallet (optional) ────────────────────────────────────────
        # base_disabled_reason records why Base is unavailable so payment
        # errors can say so instead of silently degrading to Stellar.
        self.base_disabled_reason: str | None = None
        _base_key = base_key or os.environ.get("BASE_AGENT_KEY")
        if _base_key:
            try:
                from eth_account import Account as _Account
                self._evm_account = _Account.from_key(_base_key)
                self.base_address = self._evm_account.address
                logger.info(f"Base wallet loaded: {self.base_address[:10]}...")
            except ImportError:
                self.base_disabled_reason = (
                    "eth_account not installed — run: pip install \"agentpay-x402[base]\" "
                    "(if you have a venv, make sure it's activated)"
                )
                logger.warning(f"Base wallet init failed: {self.base_disabled_reason}")
                self._evm_account = None
                self.base_address = None
            except Exception:
                # Constant message — never echo the exception text, which can
                # contain fragments of the private key.
                self.base_disabled_reason = (
                    "Base key rejected: not a valid EVM private key (0x + 64 hex)"
                )
                logger.warning("Base wallet init failed: invalid Base key — Base payments disabled")
                self._evm_account = None
                self.base_address = None
        else:
            self._evm_account = None
            self.base_address = None

        # ── Stacks/sBTC wallet (optional) ────────────────────────────────────
        # sign-don't-broadcast: the SDK signs a complete sBTC transfer and
        # hands it to the gateway, which broadcasts (gateway/stacks.py).
        # stacks_disabled_reason records why Stacks is unavailable so payment
        # errors can say so instead of failing bare.
        self.stacks_disabled_reason: str | None = None
        self._stacks_keypair = None
        self.stacks_address: str | None = None
        # Serializes the whole sign→transmit→response leg: Stacks nonces are
        # sequential, so there is one in-flight signed tx per wallet.
        # _stacks_next_nonce tracks our local successor so back-to-back legs
        # don't reuse a nonce the chain read hasn't caught up to yet.
        self._stacks_lock = threading.Lock()
        self._stacks_next_nonce: int | None = None
        self.stacks_sponsored = (stacks_sponsored if stacks_sponsored is not None
                                 else _env_sponsored_preference())
        _stacks_key = stacks_key or os.environ.get("STACKS_AGENT_KEY")
        if _stacks_key:
            try:
                from agentpay._stacks_tx import StacksKeypair
                self._stacks_keypair = StacksKeypair.from_secret(_stacks_key)
                self.stacks_address = self._stacks_keypair.address(
                    "mainnet" if network == "mainnet" else "testnet"
                )
                logger.info(f"Stacks wallet loaded: {self.stacks_address[:8]}...")
            except ImportError:
                self.stacks_disabled_reason = (
                    "eth-keys not installed — run: pip install \"agentpay-x402[base]\" "
                    "(if you have a venv, make sure it's activated)"
                )
                logger.warning(f"Stacks wallet init failed: {self.stacks_disabled_reason}")
            except Exception:
                # Constant message — never echo the exception text, which can
                # contain fragments of the private key.
                self.stacks_disabled_reason = (
                    "Stacks key rejected: not a valid Stacks private key "
                    "(64 hex, or 66 hex ending in 01)"
                )
                logger.warning("Stacks wallet init failed: invalid Stacks key — Stacks payments disabled")

    @property
    def public_key(self) -> str:
        return self.keypair.public_key

    @property
    def total_spent_usdc(self) -> str:
        return str(self._total_spent)

    def get_usdc_balance(self) -> str:
        """Return current USDC balance.

        '0' means genuinely empty (unfunded account / no trustline). An
        unreachable Horizon raises RuntimeError instead of masquerading as
        $0 — otherwise budget_policy() silently clamps the spend cap to
        zero on an infra blip.
        """
        from stellar_sdk.exceptions import NotFoundError
        try:
            account = self.server.load_account(self.public_key)
        except NotFoundError:
            return "0"   # account not on-chain yet — genuinely unfunded
        except Exception as e:
            raise RuntimeError(f"balance check failed (Horizon): {e}") from e
        for b in account.raw_data.get("balances", []):
            if b.get("asset_code") == "USDC":
                return b.get("balance", "0")
        return "0"

    def pay(self, destination: str, amount_usdc: str, memo: str = "") -> dict:
        """
        Send USDC to destination on Stellar.

        Returns:
            {"success": True, "tx_hash": "..."}
            {"success": False, "reason": "..."}

        A submit that times out is not a clean failure — Horizon may have
        accepted the transaction while the HTTP response was lost. The tx
        hash is deterministic (computed from the signed envelope before submit),
        so on a timeout-class error Horizon is polled for that exact hash before
        declaring failure. If it landed, success is returned with the real hash
        instead of reporting a failure the caller would retry into a double-pay.
        """
        if getattr(self, "stellar_ephemeral", False):
            return {"success": False,
                    "reason": "no Stellar secret configured — this wallet was "
                              "constructed without one (Stacks/Base-only); "
                              "pass secret_key= to pay on Stellar"}
        tx_hash_precomputed = ""
        try:
            account = self.server.load_account(self.public_key)

            builder = TransactionBuilder(
                source_account=account,
                network_passphrase=self.network_passphrase,
                base_fee=100,
            )
            if memo:
                builder.add_text_memo(memo[:28])
            builder.append_payment_op(
                destination=destination,
                asset=self.usdc,
                amount=amount_usdc,
            )
            builder.set_timeout(30)
            tx = builder.build()
            tx.sign(self.keypair)
            # Deterministic hash of the signed envelope — valid to look up on
            # Horizon whether or not submit's response makes it back.
            try:
                tx_hash_precomputed = tx.hash_hex()
            except Exception:
                tx_hash_precomputed = ""
            response = self.server.submit_transaction(tx)

            tx_hash = response.get("hash", "") or tx_hash_precomputed
            self._total_spent += Decimal(amount_usdc)
            logger.info(f"Paid {amount_usdc} USDC → {destination[:8]}... | tx: {tx_hash[:12]}...")

            return {"success": True, "tx_hash": tx_hash}

        except Exception as e:
            reason = _extract_stellar_reason(e)
            # On a timeout/transport-class error the tx may have landed. Poll
            # Horizon for the precomputed hash before calling it a failure.
            if tx_hash_precomputed and _is_timeout_error(e):
                landed = self._await_tx_on_chain(tx_hash_precomputed)
                if landed:
                    self._total_spent += Decimal(amount_usdc)
                    logger.warning(
                        f"Payment submit timed out but tx CONFIRMED on-chain: "
                        f"{tx_hash_precomputed[:16]}... — treating as success"
                    )
                    return {"success": True, "tx_hash": tx_hash_precomputed}
            logger.error(f"Payment failed: {reason}")
            return {"success": False, "reason": reason}

    def _await_tx_on_chain(self, tx_hash: str, attempts: int = 3, delay: float = 2.0) -> bool:
        """Poll Horizon for a specific tx hash. True once it appears as a
        successful transaction; False if it never shows within the window
        (so the caller can safely treat the payment as not-sent)."""
        import time as _t
        from stellar_sdk.exceptions import NotFoundError
        for i in range(attempts):
            try:
                rec = self.server.transactions().transaction(tx_hash).call()
                if rec.get("successful", True):
                    return True
            except NotFoundError:
                pass
            except Exception as e:
                logger.warning(f"tx poll error for {tx_hash[:16]}...: {e}")
            if i < attempts - 1:
                _t.sleep(delay)
        return False

    def would_exceed_budget(self, amount_usdc: str, max_budget: str) -> bool:
        """Return True if paying this amount would exceed the budget."""
        return (self._total_spent + Decimal(amount_usdc)) > Decimal(max_budget)

    def pay_evm(self, to: str, amount_raw: int) -> dict:
        """
        Send USDC on Base mainnet.

        Args:
            to:          Recipient EVM address (0x...).
            amount_raw:  Amount in USDC smallest unit (6 decimals).
                         e.g. 100000 = $0.10 USDC.

        Returns:
            {"success": True,  "tx_hash": "0x..."}
            {"success": False, "reason": "..."}
        """
        if self._evm_account is None:
            return {
                "success": False,
                "reason": (
                    "Base wallet not configured. Pass base_key= to AgentWallet "
                    "or set BASE_AGENT_KEY env var."
                ),
            }

        try:
            from eth_account import Account as _Account

            # ── Build ERC20 transfer calldata ──────────────────────────────────
            # transfer(address,uint256)
            to_padded     = bytes.fromhex(to.removeprefix("0x").zfill(64))
            amount_padded = amount_raw.to_bytes(32, "big")
            calldata = self._ERC20_TRANSFER_SIG + to_padded + amount_padded

            # ── RPC helpers ────────────────────────────────────────────────────
            def _rpc(method: str, params: list):
                resp = httpx.post(
                    self.BASE_RPC_URL,
                    json={"jsonrpc": "2.0", "method": method, "params": params, "id": 1},
                    timeout=15.0,
                )
                resp.raise_for_status()
                data = resp.json()
                if "error" in data:
                    raise Exception(f"RPC error: {data['error']}")
                return data["result"]

            nonce     = int(_rpc("eth_getTransactionCount", [self._evm_account.address, "latest"]), 16)
            gas_price = int(_rpc("eth_gasPrice", []), 16)
            gas_limit = 65_000   # ERC20 transfer is ~50k gas; small safety buffer

            tx = {
                "chainId":  self.BASE_CHAIN_ID,
                "nonce":    nonce,
                "to":       self.BASE_USDC,
                "value":    0,
                "data":     "0x" + calldata.hex(),
                "gas":      gas_limit,
                "gasPrice": gas_price,
            }

            signed  = self._evm_account.sign_transaction(tx)
            raw_hex = "0x" + signed.raw_transaction.hex()
            tx_hash = _rpc("eth_sendRawTransaction", [raw_hex])

            self._total_spent += Decimal(amount_raw) / Decimal("1000000")
            logger.info(f"Base payment sent: {amount_raw / 1e6:.6f} USDC → {to[:10]}... | tx: {tx_hash[:16]}...")
            return {"success": True, "tx_hash": tx_hash}

        except Exception as e:
            reason = f"evm:{str(e)[:120]}"
            logger.error(f"Base payment failed: {reason}")
            return {"success": False, "reason": reason}

    def build_base_payment_signature(self, accept: dict, resource_url: str,
                                     challenge_extensions: dict | None = None) -> str:
        """
        Sign an EIP-3009 transferWithAuthorization off-chain for an x402 Base
        payment option and return the base64 X-PAYMENT payload.

        Nothing is broadcast here. The signed authorization is settled
        server-side by the resource server's facilitator only if the request
        is accepted, so a rejected retry costs nothing. This is the gasless
        x402 v2 flow (the same one the gateway's session_create uses); a raw
        ERC-20 transfer + tx_hash proof would pay on-chain first and lose the
        funds when a CDP-facilitator tool then rejects the request.

        Args:
            accept:        One entry from the 402 response 'accepts' list
                           (amount, asset, payTo, network, scheme, extra).
            resource_url:  The tool URL being paid for.

        Returns:
            base64-encoded x402 v2 PaymentPayload, ready for the X-PAYMENT
            header.

        Raises:
            RuntimeError:  if no Base wallet is configured.
            ImportError:   if the x402[evm] extra isn't installed.
        """
        if self._evm_account is None:
            raise RuntimeError(
                "Base wallet not configured. Pass base_key= to AgentWallet "
                "or set BASE_AGENT_KEY env var."
            )
        from x402.mechanisms.evm.signers import EthAccountSigner
        from x402.mechanisms.evm.exact.client import ExactEvmScheme
        from x402.schemas import PaymentRequirements

        _atomic = _x402_amount_atomic(accept)
        if _atomic is None:
            # Standard x402 uses maxAmountRequired; AgentPay uses amount. If a
            # 402 carries neither it is malformed, so raise a clear error.
            raise KeyError("x402 payment requirements missing amount / maxAmountRequired")
        amount  = str(_atomic)
        # payTo is standard x402; tolerate a pay_to alias, clear error if neither.
        pay_to  = accept.get("payTo") or accept.get("pay_to")
        if not pay_to:
            raise KeyError("x402 payment requirements missing payTo")
        # Live services often advertise 'base' instead of CAIP-2 eip155:8453;
        # the signing lib requires CAIP-2. Normalize before it validates.
        network = _normalize_evm_network(accept.get("network"))
        if not _is_base_settleable(network):
            # Defense in depth: never sign a Base USDC authorization for a chain
            # the facilitator can't settle (Avalanche eip155:43114, Arbitrum
            # eip155:42161, …). Selection already filters these; if one still
            # reaches here, refuse cleanly instead of transmitting a doomed auth
            # that spends but never confirms.
            raise UnsupportedChainPayment(
                f"cannot settle a Base payment on {network!r} "
                f"(settleable: {sorted(_BASE_SETTLEABLE_CAIP2)})",
                offered_networks=[network],
                settleable=sorted(_BASE_SETTLEABLE_CAIP2),
            )
        # Pin the asset to this chain's USDC instead of signing for whatever the
        # 402 names. The amount is interpreted as 6-decimal USDC everywhere the
        # budget is checked, so a different token would mean signing for an
        # amount the caller never saw.
        asset = _BASE_USDC_BY_CAIP2[_normalize_evm_network(network)]
        offered_asset = accept.get("asset")
        if offered_asset and offered_asset.lower() != asset.lower():
            raise UnsupportedChainPayment(
                f"402 asks to pay asset {offered_asset} on {network}, but this "
                f"wallet settles only USDC ({asset}) — refusing to sign",
                offered_networks=[network],
                settleable=sorted(_BASE_SETTLEABLE_CAIP2),
            )
        scheme_name = accept.get("scheme", "exact")
        # maxTimeoutSeconds comes from the server's 402 and becomes the signed
        # authorization's validBefore window. Clamp it so a hostile 402 can't
        # request a year-long validity and hold a settleable authorization
        # long after the session/budget is gone.
        timeout = min(int(accept.get("maxTimeoutSeconds", 300)), MAX_AUTH_VALIDITY_SECONDS)
        extra   = accept.get("extra") or {
            "name": "USD Coin", "version": "2", "assetTransferMethod": "eip3009",
        }

        signer = EthAccountSigner(self._evm_account)
        scheme = ExactEvmScheme(signer)
        requirements = PaymentRequirements(
            scheme=scheme_name, network=network, asset=asset, amount=amount,
            pay_to=pay_to, max_timeout_seconds=timeout, extra=extra,
        )
        payload_dict = scheme.create_payment_payload(requirements)

        # `accepted` echoes the seller's chosen accepts entry verbatim. Strict
        # v2 middlewares deep-compare it against their own advertised entry, so
        # a reconstructed copy (normalized network, stringified amount, clamped
        # timeout, injected `resource`/`mimeType`) is rejected with "No matching
        # payment requirements". Tolerant matchers accept the echo just the
        # same. All normalization (CAIP-2 network, amount key, timeout clamp)
        # still applies to the signed authorization above; only the declarative
        # echo is verbatim.
        # `scheme` and `network` are carried twice, on purpose. x402 v1 put
        # them at the top level of the envelope; v2 moved them inside
        # `accepted`. Live sellers do not agree on which layout to read: some
        # v2 servers still match the payload back to their advertised
        # accepts[] entry on the top-level pair, and a miss is answered with a
        # fresh 402, never a silent accept — so an envelope that nests them
        # only inside `accepted` is unpayable there, and the signed
        # authorization has already been transmitted by the time the 402
        # comes back. The reference v2 schema ignores unknown keys, so the
        # extra pair costs nothing with sellers that read `accepted`. Do not
        # remove either copy. The top-level pair echoes the accept's own
        # spelling verbatim, for the same reason `accepted` is echoed
        # verbatim: a normalized copy can miss a strict deep-compare.
        payment_payload = {
            "x402Version": 2,
            "scheme": accept.get("scheme") or scheme_name,
            "network": accept.get("network") or network,
            "payload": payload_dict,
            "resource": {"url": resource_url, "mimeType": "application/json"},
            "accepted": json.loads(json.dumps(accept)),   # deep copy, untouched
        }
        # Echo the seller's own `extensions` block back verbatim. Some sellers
        # mint a signed, expiring payment-attempt token in the 402 and require
        # it returned with the payment to link the two; without it the paid
        # retry is answered with a fresh 402 and the authorization is never
        # settled. Sellers that do this rarely document it, so the only safe
        # general rule is: hand back whatever the seller handed us.
        # It is the seller's own data — MAC'd by them, opaque to us — so
        # echoing it leaks nothing, and sellers that ignore extensions are
        # unaffected.
        if challenge_extensions:
            payment_payload["extensions"] = json.loads(json.dumps(challenge_extensions))
        return base64.b64encode(json.dumps(payment_payload).encode()).decode()

    # ── Stacks/sBTC payment path ──────────────────────────────────────────────

    @property
    def _stacks_api_base(self) -> str:
        return os.environ.get("STACKS_API_URL") or (
            STACKS_API_MAINNET if self.network == "mainnet" else STACKS_API_TESTNET
        )

    def get_sbtc_balance(self) -> str:
        """The wallet's sBTC balance in sats, as a string, read from Hiro.

        '0' means the address holds no sBTC. An unreachable or erroring API
        raises RuntimeError rather than answering 0, so a budget rule that
        clamps to the balance is not silently clamped to nothing on an infra
        blip — the same contract as get_usdc_balance on Horizon.
        """
        from agentpay import _stacks_tx
        if not self.stacks_address:
            raise RuntimeError(
                "Stacks wallet not configured. Pass stacks_key= to AgentWallet "
                "or set STACKS_AGENT_KEY env var."
            )
        contract = (
            _stacks_tx.SBTC_CONTRACT_MAINNET if self.network == "mainnet"
            else _stacks_tx.SBTC_CONTRACT_TESTNET
        )
        try:
            resp = httpx.get(
                f"{self._stacks_api_base}/extended/v1/address/{self.stacks_address}/balances",
                timeout=10.0,
            )
            resp.raise_for_status()
            tokens = resp.json().get("fungible_tokens") or {}
        except Exception as e:
            raise RuntimeError(f"sBTC balance check failed (Hiro unreachable or errored): {e}")
        entry = tokens.get(f"{contract}::{_stacks_tx.SBTC_ASSET_NAME}") or {}
        try:
            return str(int(entry.get("balance") or 0))
        except (ValueError, TypeError):
            raise RuntimeError("sBTC balance check failed: unparseable balance from Hiro")

    def get_sbtc_balance_usd(self, btc_usd_rate) -> str:
        """The sBTC balance valued in USD at `btc_usd_rate`, for budget rules
        that reason in dollars (e.g. budget_policy(balance_usd=...)). The
        rate is the caller's — typically the one quoted on the last 402."""
        rate = Decimal(str(btc_usd_rate))
        if rate <= 0:
            raise ValueError("btc_usd_rate must be positive")
        sats = Decimal(self.get_sbtc_balance())
        return _num(sats / Decimal(100_000_000) * rate)

    def _use_sponsored(self, offered: bool) -> bool:
        if self.stacks_sponsored is None:
            return offered
        if self.stacks_sponsored and not offered:
            raise ValueError(
                "sponsored Stacks payment required (stacks_sponsored=True / "
                "STACKS_SPONSORED=1) but the 402 offers no sponsorship"
            )
        return bool(self.stacks_sponsored)

    def fetch_stacks_nonce(self) -> int:
        """Next valid account nonce from the Stacks node (`/v2/accounts`)."""
        resp = httpx.get(
            f"{self._stacks_api_base}/v2/accounts/{self.stacks_address}?proof=0",
            timeout=10.0,
        )
        resp.raise_for_status()
        return int(resp.json()["nonce"])

    def build_stacks_payment(self, stacks_opt: dict, payment_id: str, resource_url: str,
                             sponsored: Optional[bool] = None) -> dict:
        """Sign, but do not broadcast, an sBTC transfer for a 402 stacks
        option, and build the lowercase `payment-signature` header payload.

        The gateway broadcasts; once the header leaves the process the tx is
        live, so the caller records the spend at transmission. The caller
        holds self._stacks_lock across sign→transmit→response (nonces are
        sequential: one signed tx in flight per wallet); the nonce is
        max(chain's next nonce, our local successor). Budget cap math stays
        in USD; amount_sats is what gets signed.

        Sponsored (relay-paid) when the 402 offers `sponsorship` and the
        wallet allows it: fee 0, sponsored auth variant; the relay's txid
        then differs from `txid` (the hash of these bytes). `sponsored`
        overrides the wallet preference for this one tx (the client passes
        False to pay its own fee after a relay refusal).

        Returns {"header", "txid", "nonce", "amount_sats", "amount_usd",
                 "sponsored", "sender"}.
        """
        from agentpay import _stacks_tx
        if self._stacks_keypair is None:
            raise RuntimeError(
                "Stacks wallet not configured. Pass stacks_key= to AgentWallet "
                "or set STACKS_AGENT_KEY env var."
            )
        network = "mainnet" if self.network == "mainnet" else "testnet"
        expected_caip2 = (
            _stacks_tx.STACKS_MAINNET_CAIP2 if network == "mainnet"
            else _stacks_tx.STACKS_TESTNET_CAIP2
        )
        offered = stacks_opt.get("network") or expected_caip2
        if offered != expected_caip2:
            raise ValueError(
                f"402 stacks option targets {offered} but this wallet is on "
                f"{expected_caip2} — refusing to sign"
            )
        amount_sats = int(stacks_opt["amount_sats"])
        # The cap is enforced in USD; bind it to the sats actually signed.
        _stacks_tx.assert_sats_within_cap(
            amount_sats,
            stacks_opt.get("amount_usdc"),
            stacks_opt.get("btc_usd_rate"),
            network=network,
        )
        pay_to = stacks_opt.get("pay_to") or stacks_opt.get("payTo")
        if not pay_to:
            raise ValueError("402 stacks option has no pay_to address")
        if sponsored is None:
            sponsored = self._use_sponsored(
                bool((stacks_opt.get("sponsorship") or {}).get("available")))
        if sponsored:
            fee = 0
        else:
            fee = int(
                stacks_opt.get("fee_microstx")
                or os.environ.get("STACKS_FEE_MICROSTX")
                or DEFAULT_STACKS_FEE_MICROSTX
            )
            fee_cap = min(
                int(os.environ.get("STACKS_MAX_FEE_MICROSTX", MAX_STACKS_FEE_MICROSTX)),
                MAX_STACKS_FEE_MICROSTX,
            )
            if fee > fee_cap:
                logger.warning(f"402 suggested fee {fee} µSTX exceeds the cap; using {fee_cap}")
                fee = fee_cap
            if fee < 1:
                raise ValueError("fee_microstx must be positive")
        chain_nonce = self.fetch_stacks_nonce()
        nonce = (
            chain_nonce if self._stacks_next_nonce is None
            else max(chain_nonce, self._stacks_next_nonce)
        )
        unsigned = _stacks_tx.build_sbtc_transfer(
            sender=self._stacks_keypair,
            recipient=pay_to,
            amount_sats=amount_sats,
            payment_id=payment_id,   # memo = challenge binding
            nonce=nonce,
            fee_microstx=fee,
            network=network,
            sponsored=sponsored,
        )
        signed = _stacks_tx.sign_transaction(unsigned, self._stacks_keypair)
        txid = _stacks_tx.txid_of(signed)
        payload = {
            "x402Version": 2,
            "scheme": stacks_opt.get("scheme", "exact"),
            "network": expected_caip2,
            # The gateway binds verification to this challenge id: it looks up
            # the pending challenge, then requires the memo inside the signed
            # tx to match it (the memo is the cryptographic binding; this
            # field is the lookup key). docs/stacks-adapter.md §Wire contract.
            "payment_id": payment_id,
            "payload": {"signedTransaction": signed.hex(), "txid": txid,
                        "sponsored": sponsored},
            "accepted": {
                "scheme": stacks_opt.get("scheme", "exact"),
                "network": expected_caip2,
                "amount": str(amount_sats),
                "asset": "sbtc",
                "payTo": pay_to,
                "resource": resource_url,
                "mimeType": "application/json",
            },
        }
        header = base64.b64encode(json.dumps(payload).encode()).decode()
        return {
            "header": header,
            "txid": txid,
            "nonce": nonce,
            "amount_sats": amount_sats,
            "amount_usd": stacks_opt.get("amount_usdc"),
            "sponsored": sponsored,
            "sender": self.stacks_address,
        }

    def note_stacks_nonce_used(self, nonce: int) -> None:
        """The signed tx carrying `nonce` is live (transmitted) or settled —
        the next leg must sign nonce+1 even if the chain read lags."""
        self._stacks_next_nonce = nonce + 1

    def reset_stacks_nonce(self) -> None:
        """Definitive broadcast rejection (e.g. BadNonce): the signed tx is
        dead and our local successor may be wrong — refetch from chain."""
        self._stacks_next_nonce = None

    def note_stacks_settled(self, amount_usd) -> None:
        """The wallet-level spend counter moves for sign-don't-broadcast
        settles too, not only for local broadcasts."""
        try:
            self._total_spent += Decimal(str(amount_usd))
        except (ArithmeticError, ValueError) as e:
            logger.warning(f"note_stacks_settled ignored bad amount {amount_usd!r}: {e}")


# ── Budget-Aware Session ──────────────────────────────────────────────────────

# Default settlement chain for paid calls when the caller hasn't pinned one.
# Base/EIP-3009 (Mode A) is preferred because it settles through the CDP
# facilitator that keeps AgentPay discoverable on Bazaar; Stellar is the
# automatic fallback when no Base wallet/option is available.
DEFAULT_PAID_CHAIN = "base"

# How much the 402-demanded amount may exceed the registry-quoted price
# before the SDK refuses to pay/sign. Covers rounding/format drift
# ("0.001" vs "0.0010") plus small legitimate repricing; anything larger is
# treated as a hostile or misconfigured gateway and hard-fails pre-payment.
OVERPAY_TOLERANCE = Decimal("0.05")   # 5% relative

# Ceiling for the server-controlled maxTimeoutSeconds that becomes the
# EIP-3009 validBefore window. 10 minutes is generous for any
# legitimate settlement; without a clamp a hostile 402 could request a
# year-long window and settle the signed authorization long after the
# session is gone.
MAX_AUTH_VALIDITY_SECONDS = 600


def _x402_amount_atomic(entry: dict):
    """Atomic amount from an x402 payment-requirements ('accepts') entry.

    Tolerates both AgentPay's native `amount` key and the standard x402 v2
    `maxAmountRequired`. Standard-compliant sellers send only
    `maxAmountRequired`; reading `amount` alone would price those options at
    $0 (so they win the "cheapest" selection) and then fail at signing. An
    explicit `amount` of 0 is honoured (a real free option); only a
    missing/blank `amount` falls through to `maxAmountRequired`.

    Returns the atomic int, or None when neither key is present/parseable
    (callers skip such an option rather than mis-pricing it at $0).
    """
    raw = entry.get("amount")
    if raw is None or raw == "":
        raw = entry.get("maxAmountRequired")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (ValueError, TypeError):
        return None


# Friendly EVM network names → CAIP-2. The x402 signing lib requires CAIP-2
# (eip155:CHAIN_ID); standard x402 uses it too, but many live services
# advertise a friendly name ("base"), which the signing lib rejects with
# "Unsupported network format".
_EVM_NETWORK_CAIP2 = {
    "base": "eip155:8453",
    "base-mainnet": "eip155:8453",
    "base-sepolia": "eip155:84532",
    "base-testnet": "eip155:84532",
}


def _normalize_evm_network(net) -> str:
    """Map a friendly EVM network name to CAIP-2. An already-CAIP-2 value passes
    through; a blank one defaults to Base mainnet (the wallet's chain); an
    unknown non-empty value passes through so the x402 lib can validate it."""
    n = str(net or "").strip().lower()
    if not n:
        return "eip155:8453"
    if n.startswith("eip155:"):
        return n
    return _EVM_NETWORK_CAIP2.get(n, n)


# Base chains this wallet can actually settle on (Base mainnet + sepolia). The
# Base signer builds an EIP-3009 USDC authorization the CDP facilitator settles
# on Base; it cannot settle any other eip155 chain. Treating any eip155:* as
# Base would mistake an Avalanche- (eip155:43114) or Arbitrum-only
# (eip155:42161) seller for Base and sign + transmit a doomed auth (real
# spend, never confirmed).
_BASE_SETTLEABLE_CAIP2 = frozenset({"eip155:8453", "eip155:84532"})

# An EVM address, for the one comparison where case must not matter.
_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

# Every USD bound in this module — max_spend, max_per_call, approve_above, the
# session cap — divides the atomic amount by 1e6, which is only true for USDC.
# So the asset is pinned per chain rather than taken from the 402: an
# EIP-3009-capable token with 8 decimals would be signed for 100x what the
# caller was shown and approved.
_BASE_USDC_BY_CAIP2 = {
    "eip155:8453":  "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
    "eip155:84532": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
}


def _is_base_settleable(net) -> bool:
    """True iff `net` is a Base chain this wallet can settle on — Base mainnet
    (8453) / sepolia (84532), or a friendly 'base…' alias. Every other eip155
    chain (Avalanche, Arbitrum, Optimism, Polygon, Solana, …) is False."""
    n = str(net or "").strip().lower()
    if not n:
        return False
    # A friendly alias counts only if it resolves to a chain we can settle on:
    # "basecamp" starts with "base" and is not Base.
    return _normalize_evm_network(n) in _BASE_SETTLEABLE_CAIP2


def _fmt(amount) -> str:
    """Format a Decimal/str/float as '$0.0030' with clean trailing-zero stripping."""
    s = f"{Decimal(str(amount)):.7f}".rstrip("0").rstrip(".")
    return f"${s}"


def _num(amount) -> str:
    """The same number without the currency sign, for machine-readable fields."""
    s = f"{Decimal(str(amount)):.7f}".rstrip("0").rstrip(".")
    return s or "0"


class ToolResult(dict):
    """
    The value returned by `Session.call()`.

    It is the gateway envelope dict (``{"tool", "result", "payment"}``), so all
    existing code keeps working unchanged::

        r = s.call("token_price", {"symbol": "ETH"})
        r["result"]["price_usd"]      # still works

    …but it also adds accessors so you don't have to double-index::

        r.data["price_usd"]           # inner tool output  (== r["result"])
        r.cost                        # payment amount, e.g. "0.001" or "0"
        r.tx                          # settlement tx hash (or None)
        r.network                     # settlement network (or None)

    For third-party x402 tools whose response isn't enveloped, ``.data`` falls
    back to the whole response.
    """

    @property
    def data(self):
        v = self.get("result")
        return v if v is not None else self

    @property
    def _pay(self) -> dict:
        return self.get("payment") or {}

    @property
    def cost(self):
        return self._pay.get("amount_usdc")

    @property
    def tx(self):
        return self._pay.get("tx_hash")

    @property
    def network(self):
        return self._pay.get("network")


def _wrap_result(r):
    """Wrap a gateway/tool response so callers get .data/.cost/.tx ergonomics
    without losing dict behaviour. Non-dicts pass through untouched."""
    return ToolResult(r) if isinstance(r, dict) and not isinstance(r, ToolResult) else r


def _with_query(url: str, params: dict | None) -> str:
    """Merge `params` into `url`'s query string — for GET-served x402 resources.

    A GET resource takes its arguments in the URL, so a POST-shaped params dict
    has nowhere else to go; dropping them would call the seller with no
    arguments at all — it takes the payment, then answers with an error or an
    empty body.

    Caller-supplied query params in `url` win over `params` (the caller was
    explicit). Non-scalar values are JSON-encoded; None values are dropped.
    """
    if not params:
        return url
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    parts = urlsplit(url)
    existing = dict(parse_qsl(parts.query, keep_blank_values=True))
    merged: dict[str, str] = {}
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, bool):
            merged[str(k)] = "true" if v else "false"
        elif isinstance(v, (str, int, float)):
            merged[str(k)] = str(v)
        else:
            merged[str(k)] = json.dumps(v, default=str)
    merged.update(existing)          # explicit URL params are authoritative
    return urlunsplit(parts._replace(query=urlencode(merged)))


def _decode_payment_required_header(headers) -> dict | None:
    """Decode an x402 v2 PAYMENT-REQUIRED (or X-PAYMENT-REQUIRED) header.

    The header carries the payment-required payload as base64-encoded JSON
    (some servers send raw JSON). Returns the payload dict, or None when the
    header is absent/undecodable. `headers` is any case-insensitive mapping
    (httpx.Headers) or a plain dict."""
    raw = None
    try:
        raw = headers.get("PAYMENT-REQUIRED") or headers.get("X-PAYMENT-REQUIRED")
    except Exception:
        pass
    if not raw and isinstance(headers, dict):   # plain dict, unknown casing
        lowered = {str(k).lower(): v for k, v in headers.items()}
        raw = lowered.get("payment-required") or lowered.get("x-payment-required")
    if not raw:
        return None
    for decode in (
        lambda s: json.loads(base64.b64decode(s + "=" * (-len(s) % 4))),
        json.loads,
    ):
        try:
            payload = decode(raw)
            return payload if isinstance(payload, dict) else None
        except Exception:
            continue
    return None


class Session:
    """
    Budget-aware session for multi-tool agent tasks.

    Enforces a hard spend cap across all tool calls. Tool substitution is
    opt-in: by default (fallback="off") a call either runs the tool
    you named or raises a typed exception — ToolNotFound for an unknown name,
    BudgetExceeded when it doesn't fit. Pass fallback="auto" to restore
    automatic rerouting to the next-cheapest tool in the same category when
    the budget is tight or the named tool fails before any payment moved.

    Cap semantics under substitution (fallback="auto"): allowed_tools and
    max_per_tool are enforced against the tool actually called (the resolved
    target). A max_per_tool cap keyed to the requested name does not transfer
    to a substitute — if you cap a tool, cap its plausible substitutes by
    name too, or leave fallback off.

    Usage:
        with Session(wallet, gateway_url, max_spend="0.10") as s:
            price   = s.estimate("token_price")   # "$0.001"
            balance = s.remaining()               # "$0.099"
            result  = s.call("token_price", {"symbol": "ETH"})
            print(s.summary())
    """

    def __init__(
        self,
        wallet: AgentWallet,
        gateway_url: str,
        max_spend: str = "0.10",
        *,
        allowed_tools: list[str] | None = None,
        max_per_tool: dict[str, float] | None = None,
        rate_limit: int | None = None,
        prefer_chain: str | None = None,
        fallback: str = "off",
        allowed_recipients: list[str] | None = None,
        max_per_call: str | float | None = None,
        approve_above: str | float | None = None,
        approver: Callable[[dict], bool] | None = None,
    ):
        self.wallet = wallet
        self.gateway_url = gateway_url.rstrip("/")
        # Default settlement chain for tools that offer several (e.g. "base",
        # "stellar", or "stacks"). Overridable per-call via call(..., chain=).
        # "stacks" is never a silent default — it only settles when explicitly
        # preferred here or per-call.
        self._prefer_chain = prefer_chain.lower() if prefer_chain else None
        # Coerce through str() so a float cap is exact: Decimal(0.10) drifts to
        # 0.1000000000000000055…, but Decimal(str(0.10)) == Decimal("0.10").
        # Accepts "0.10", 0.10, or Decimal("0.10") — all do the right thing.
        self.max_spend = Decimal(str(max_spend))
        self._spent = Decimal("0")
        # Guards the budget check→reserve→spend sequence so two threads
        # calling call() concurrently can't both read the full remaining budget
        # over seconds of network I/O and both pay. `_reserved` is the sum of
        # in-flight (broadcast not yet accounted) holds; remaining/would_exceed
        # count it so a second concurrent call sees the money as already
        # committed. Reentrant so the guarded helpers can nest.
        self._lock = threading.RLock()
        self._reserved = Decimal("0")
        self._call_log: list[dict] = []
        self._tool_cache: dict[str, dict] = {}   # tool_name → full tool metadata
        self._all_tools_cache: list[dict] | None = None
        # Policy parameters
        self._allowed_tools: list[str] | None = allowed_tools
        self._max_per_tool: dict[str, Decimal] = {
            k: Decimal(str(v)) for k, v in (max_per_tool or {}).items()
        }
        self._rate_limit: int | None = rate_limit   # max calls per minute
        self._rate_window: list[float] = []          # timestamps of recent calls
        # Spending rules beyond the cap. They are checked against the 402 —
        # the recipient and amount the call would actually sign for — before
        # anything is signed, on every rail (Base, Stellar, Stacks).
        #
        # Recipient comparison is exact for Stellar G-addresses and Stacks c32,
        # where case is significant and two spellings are two addresses. EVM is
        # the exception: EIP-55 checksum casing is cosmetic, so 0xAbC… and
        # 0xabc… are one recipient, and comparing those exactly would reject
        # every call for a user who allowlisted the spelling their explorer
        # showed them.
        self._allowed_recipients: set[str] | None = (
            {str(a).strip() for a in allowed_recipients if str(a).strip()}
            if allowed_recipients is not None else None
        )
        self._allowed_recipients_evm: set[str] = {
            a.lower() for a in (self._allowed_recipients or ())
            if _EVM_ADDRESS_RE.match(a)
        }
        self._max_per_call: Decimal | None = (
            Decimal(str(max_per_call)) if max_per_call is not None else None
        )
        self._approve_above: Decimal | None = (
            Decimal(str(approve_above)) if approve_above is not None else None
        )
        self._approver = approver
        # Policy refusals and approvals, surfaced as receipt anomalies.
        self._policy_events: list[dict] = []
        # Tool substitution is opt-in. "off" (default) = the tool you named or
        # a typed exception; "auto" = reroute to the cheapest same-category
        # tool on budget breach or pre-payment failure.
        if fallback not in ("auto", "off"):
            raise ValueError(f'fallback must be "auto" or "off", got {fallback!r}')
        self._fallback = fallback

    # ── Context manager ───────────────────────────────────────────────────────

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self._call_log:
            print(self._format_summary())

    # ── Public API ────────────────────────────────────────────────────────────

    def estimate(self, tool_name: str) -> str:
        """
        Query gateway for tool price.
        Returns formatted string like "$0.003", or "unknown".
        """
        info = self._fetch_tool_info(tool_name)
        if info:
            return _fmt(info["price_usdc"])
        return "unknown"

    def remaining(self) -> str:
        """Remaining budget as a formatted display string, e.g. '$0.097'.
        For comparisons use remaining_usd() (a Decimal) — comparing the
        '$'-prefixed strings is a foot-gun."""
        return _fmt(self.remaining_usd())

    def remaining_usd(self) -> Decimal:
        """Remaining budget as a Decimal — use this for math/comparisons.
        Counts in-flight reservations so a concurrent call sees money
        already committed by another thread's in-progress payment."""
        with self._lock:
            return max(self.max_spend - self._spent - self._reserved, Decimal("0"))

    def spent(self) -> str:
        """Total spent so far as a formatted display string."""
        return _fmt(self._spent)

    def spent_usd(self) -> Decimal:
        """Total spent so far as a Decimal — use this for math/comparisons."""
        return self._spent

    def would_exceed(self, amount_usdc) -> bool:
        """True if adding this cost would exceed the budget. The recommended
        way to ask "does this fit?" — accepts a str, float, or Decimal.
        Counts in-flight reservations."""
        with self._lock:
            return (self._spent + self._reserved + Decimal(str(amount_usdc))) > self.max_spend

    def _reserve(self, amount) -> bool:
        """Atomically check budget and place a hold. True if the hold
        was placed (call may proceed); False if it wouldn't fit. Paired with
        _absorb_and_release() in a finally after the payment attempt."""
        amt = Decimal(str(amount))
        with self._lock:
            if (self._spent + self._reserved + amt) > self.max_spend:
                return False
            self._reserved += amt
            return True

    def _cap_excluding_hold(self, quote, held) -> str:
        """Client-side max_spend ceiling for a call whose own budget hold is
        already placed. remaining_usd() subtracts _reserved including this
        call's hold, so a cap based on it would double-count the hold and
        falsely reject any call with remaining < 2× price (exact-fit budgets
        would fail). The hold is added back under a single lock acquisition so
        the snapshot is internally consistent.

        Computed after the hold lands, this is race-free with respect to this
        call's own hold. Holds placed after the computation can make it stale,
        as with any pre-computed ceiling; that is bounded by the
        overpay-tolerance arm and enforced anyway by reserve + absorb.

        Other calls' holds are counted at what they are *allowed* to spend, not
        at their quote: each one may legitimately accept a 402 up to its own
        tolerance, and assuming otherwise let two concurrent calls each take a
        within-tolerance 402 and together exceed max_spend. This call's own hold
        is added back at face value, so an exact-fit budget still passes."""
        q = Decimal(str(quote))
        tol = Decimal("1") + OVERPAY_TOLERANCE
        with self._lock:
            others_held = max(self._reserved - Decimal(str(held)), Decimal("0"))
            remaining_excl = max(
                self.max_spend - self._spent - others_held * tol,
                Decimal("0"),
            )
        return str(min(remaining_excl, q * tol))

    def _would_exceed_excluding_hold(self, amount_usdc, held) -> bool:
        """Like would_exceed(), but ignores `held`, the hold this call already
        placed. Used for the fallback fit check, which runs while the original
        hold is still reserved; counting it would falsely reject tight-budget
        fallbacks."""
        with self._lock:
            return (
                self._spent
                + self._reserved
                - Decimal(str(held))
                + Decimal(str(amount_usdc))
            ) > self.max_spend

    def _release(self, amount) -> None:
        """Drop a hold placed by _reserve() (the actual spend is booked
        separately by _absorb_client_log / _call_x402_url)."""
        with self._lock:
            self._reserved = max(self._reserved - Decimal(str(amount)), Decimal("0"))

    def tool_cost(self, tool_name: str) -> str:
        """
        Return the cost of a tool as a formatted display string, e.g. '$0.005'
        (or 'unknown'). For deciding whether to call it, use would_exceed()
        or tool_cost_usd(); do not compare the '$' strings directly.

        Example (correct):
            if session.would_exceed(session.tool_cost_usd('pre_trade_check')):
                result = session.call('token_price', {...})  # cheaper alternative
        """
        info = self._fetch_tool_info(tool_name)
        if info:
            return _fmt(info["price_usdc"])
        return "unknown"

    def tool_cost_usd(self, tool_name: str) -> Decimal | None:
        """The tool's price as a Decimal (None if unknown) — use for math /
        comparisons / passing to would_exceed()."""
        info = self._fetch_tool_info(tool_name)
        if info and info.get("price_usdc") is not None:
            try:
                return Decimal(str(info["price_usdc"]))
            except (ValueError, ArithmeticError):
                return None
        return None

    def suggest_cheaper(self, tool_name: str) -> dict | None:
        """
        Return the cheapest available tool in the same category as tool_name
        that fits within the remaining budget, excluding tool_name itself.
        Returns a dict with 'name' and 'price', or None if no alternative exists.

        Example:
            alt = session.suggest_cheaper('pre_trade_check')
            if alt:
                result = session.call(alt['name'], params)
        """
        info = self._fetch_tool_info(tool_name)
        category = info.get("category", "data") if info else "data"
        fallback = self._find_fallback(category=category, exclude=tool_name)
        if fallback:
            return {"name": fallback["name"], "price": _fmt(fallback["price_usdc"])}
        return None

    def estimate_plan(self, steps, budget=None) -> dict:
        """Price a multi-step plan before spending anything.

        Calls the gateway's free POST /v1/plan/estimate — no payment, no
        funded wallet needed. `steps` accepts tool names, (tool, params)
        tuples, or {"tool":..., "params":...} dicts. `budget` defaults to
        this session's remaining budget, so the verdict answers "does this
        plan fit what I have left?".

        Example:
            plan = s.estimate_plan(["token_price", "funding_rates", "session_create"])
            if plan["fits_budget"]:
                for step in plan["steps"]:
                    s.call(step["tool"], {...})
        """
        norm = []
        for step in steps:
            if isinstance(step, str):
                norm.append({"tool": step})
            elif isinstance(step, dict):
                norm.append({"tool": step["tool"], "params": step.get("params", {})})
            else:  # (tool, params) tuple/list
                norm.append({
                    "tool": step[0],
                    "params": step[1] if len(step) > 1 else {},
                })
        if budget is None:
            budget = str(self.remaining_usd())
        resp = httpx.post(
            f"{self.gateway_url}/v1/plan/estimate",
            json={"steps": norm, "budget": str(budget)},
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()

    def spending_summary(self) -> dict:
        """
        Developer-friendly session receipt — every call, cost, and timestamp.
        Suitable for logging, visibility dashboards, and session receipts.

        Returns:
            {
                "calls": 5,
                "spent": "$0.000",
                "remaining": "$0.100",
                "budget": "$0.100",
                "tools": ["token_price", "whale_activity", ...],
                "breakdown": [{"tool": ..., "cost": ..., "tx_hash": ...}, ...],
            }
        """
        return {
            "calls":     len(self._call_log),
            "spent":     self.spent(),
            "remaining": self.remaining(),
            "budget":    _fmt(self.max_spend),
            "tools":     [e["tool"] for e in self._call_log],
            "breakdown": [
                {
                    "tool":     e["tool"],
                    "cost":     _fmt(e["amount_usdc"]),
                    "tx_hash":  e.get("tx_hash", ""),
                    "network":  e.get("network", "") or "",   # settlement chain
                    # Failed/uncertain spends appear in the ledger too, so
                    # receipt consumers need to tell them from settled legs.
                    "success":  e.get("success", True),
                    **({"state": e["state"]} if e.get("state") else {}),
                    **({"fallback_for": e["fallback_for"]} if "fallback_for" in e else {}),
                }
                for e in self._call_log
            ],
            "anomalies": self.anomalies(),
        }

    def anomalies(self) -> list[dict]:
        """Spending patterns worth a second look, computed from the session
        ledger and the policy log. Each entry is {"flag", "detail", ...}.
        An empty list is the normal case.

        Flags:
          policy_rejected      — a spending rule refused a call (one entry
                                 per rule that fired, with a count).
          approval_required    — a call crossed approve_above and was not
                                 confirmed.
          repeated_call        — the same paid tool with the same parameters
                                 three or more times (a loop, or a retry
                                 storm that keeps paying).
          large_single_call    — one paid leg took half or more of the cap.
          uncertain_settlement — a leg was transmitted but never confirmed
                                 in-session (redeemable on Stacks).
          failed_paid_leg      — a spend was booked but the call failed.
        """
        out: list[dict] = []
        with self._lock:
            log = list(self._call_log)
            events = list(self._policy_events)
        by_rule: dict[str, int] = {}
        for ev in events:
            by_rule[ev["rule"]] = by_rule.get(ev["rule"], 0) + 1
        for rule, n in by_rule.items():
            flag = "approval_required" if rule == "approve_above" else "policy_rejected"
            out.append({"flag": flag, "rule": rule, "count": n,
                        "detail": f"{n} call(s) refused by {rule}"})
        seen: dict[tuple, int] = {}
        for e in log:
            if Decimal(str(e.get("amount_usdc") or "0")) <= 0:
                continue
            key = (e.get("tool"), e.get("params_key"))
            seen[key] = seen.get(key, 0) + 1
        for (tool, _pk), n in seen.items():
            if n >= 3:
                out.append({"flag": "repeated_call", "tool": tool, "count": n,
                            "detail": f"'{tool}' paid {n}× with identical parameters"})
        half = self.max_spend / 2
        for e in log:
            amt = Decimal(str(e.get("amount_usdc") or "0"))
            if amt > 0 and amt >= half:
                out.append({"flag": "large_single_call", "tool": e.get("tool"),
                            "amount": _num(amt),
                            "detail": f"'{e.get('tool')}' cost {_fmt(amt)} — "
                                      f"{_num(amt / self.max_spend * 100)}% of the cap"})
        for e in log:
            if e.get("state") == "uncertain_settlement":
                out.append({"flag": "uncertain_settlement", "tool": e.get("tool"),
                            "tx_hash": e.get("tx_hash", ""),
                            "detail": f"'{e.get('tool')}' transmitted but unconfirmed"})
            elif Decimal(str(e.get("amount_usdc") or "0")) > 0 and not e.get("success", True) \
                    and e.get("state") not in ("uncertain_settlement",):
                out.append({"flag": "failed_paid_leg", "tool": e.get("tool"),
                            "detail": f"'{e.get('tool')}' booked a spend but the call failed"})
        return out

    def _recipient_allowed(self, pay_to: str) -> bool:
        """Exact match, except that an EVM address compares case-insensitively."""
        if pay_to in self._allowed_recipients:
            return True
        return bool(_EVM_ADDRESS_RE.match(pay_to)
                    and pay_to.lower() in self._allowed_recipients_evm)

    def _pre_pay_check(self, *, tool: str, chain: str, pay_to: str, amount_usd) -> None:
        """The spending rules, evaluated against what a 402 actually asks for.
        Called by the client after the payment option is chosen and before
        anything is signed; raises PolicyRejected / ApprovalRequired and
        records the refusal for the receipt. A $0 call is never gated."""
        try:
            amt = Decimal(str(amount_usd)) if amount_usd is not None else None
        except (ValueError, ArithmeticError):
            amt = None
        if amt is not None and amt <= 0:
            return
        pay_to = str(pay_to or "")
        if self._allowed_recipients is not None and not self._recipient_allowed(pay_to):
            self._note_policy("allowed_recipients", tool, chain, pay_to, amt)
            raise PolicyRejected(
                f"'{tool}' would pay {pay_to or '<unknown>'} on {chain}, which is not "
                f"in the session's allowed_recipients — refusing to sign",
                rule="allowed_recipients", chain=chain, pay_to=pay_to,
                amount=_num(amt) if amt is not None else "",
            )
        if self._max_per_call is not None and (amt is None or amt > self._max_per_call):
            self._note_policy("max_per_call", tool, chain, pay_to, amt)
            raise PolicyRejected(
                f"'{tool}' asks {_fmt(amt) if amt is not None else 'an unparseable amount'} "
                f"USD, over the session's max_per_call of {_fmt(self._max_per_call)} — "
                f"refusing to sign",
                rule="max_per_call", chain=chain, pay_to=pay_to,
                amount=_num(amt) if amt is not None else "",
            )
        # Fails closed on an unparseable amount, like max_per_call above: a gate
        # that waves through an amount it could not read is not a gate.
        if self._approve_above is not None and (amt is None or amt > self._approve_above):
            approved = False
            if self._approver is not None:
                try:
                    approved = bool(self._approver({
                        "tool": tool, "chain": chain, "pay_to": pay_to,
                        "amount_usd": _num(amt) if amt is not None else "",
                        "threshold": _num(self._approve_above),
                    }))
                except Exception:
                    approved = False
            if not approved:
                self._note_policy("approve_above", tool, chain, pay_to, amt)
                raise ApprovalRequired(
                    f"'{tool}' asks "
                    f"{_fmt(amt) if amt is not None else 'an unparseable amount'} "
                    f"USD, above the session's approve_above threshold of "
                    f"{_fmt(self._approve_above)} and not approved — refusing to sign",
                    chain=chain, pay_to=pay_to,
                    amount=_num(amt) if amt is not None else "",
                )

    def _note_policy(self, rule: str, tool: str, chain: str, pay_to: str, amt) -> None:
        with self._lock:
            self._policy_events.append({
                "rule": rule, "tool": tool, "chain": chain, "pay_to": pay_to,
                "amount_usd": _num(amt) if amt is not None else "",
            })

    # ── Bazaar discovery ──────────────────────────────────────────────────────

    def discover(
        self,
        query: str,
        max_price_usd: float = None,
        limit: int = 5,
        network: str = None,
    ) -> list[dict]:
        """
        Search the x402 Bazaar for tools matching query, filtered by remaining budget.

        Args:
            query:         Natural language search, e.g. "whale activity" or "web search".
            max_price_usd: Optional price ceiling in USD. Defaults to remaining budget.
            limit:         Max results to return (Bazaar caps at 20).
            network:       Optional CAIP-2 filter, e.g. "eip155:8453" for Base.

        Returns:
            List of dicts, each with:
              "resource"    — the callable URL
              "description" — what the tool does
              "price_usd"   — cheapest payment option in USD
              "network"     — network of the cheapest option
              "accepts"     — full list of payment options

        Example:
            tools = session.discover("whale activity", max_price_usd=0.01)
            print(tools[0]["resource"], tools[0]["price_usd"])
            result = session.call(tools[0]["resource"], {"token": "ETH"})
        """
        remaining_usd = float(self.max_spend - self._spent)
        effective_max = min(
            max_price_usd if max_price_usd is not None else remaining_usd,
            remaining_usd,
        )

        params: dict = {
            "query": query,
            "maxUsdPrice": f"{effective_max:.6f}",
            "limit": min(limit, 20),
        }
        if network:
            params["network"] = network

        try:
            resp = httpx.get(BAZAAR_SEARCH_URL, params=params, timeout=10.0)
            if resp.status_code != 200:
                logger.warning(f"Bazaar search returned {resp.status_code}")
                return []

            resources = resp.json().get("resources", [])
            results = []
            for r in resources:
                accepts = r.get("accepts", [])
                if not accepts:
                    continue

                # Build a clean list of payment options with USD prices
                options = []
                for a in accepts:
                    try:
                        amount_raw = _x402_amount_atomic(a)
                        if amount_raw is None:
                            continue   # no readable price — skip, don't price at $0
                        # Decimal, not binary float, for USDC money.
                        price_usd = Decimal(amount_raw) / Decimal("1000000")
                        options.append({
                            "price_usd":  price_usd,
                            "network":    a.get("network", ""),
                            "pay_to":     a.get("payTo", ""),
                            "asset":      a.get("asset", ""),
                            "scheme":     a.get("scheme", ""),
                            "amount_raw": amount_raw,
                        })
                    except (ValueError, TypeError):
                        continue

                if not options:
                    continue

                cheapest = min(options, key=lambda x: x["price_usd"])
                results.append({
                    "resource":    r.get("resource", ""),
                    "description": r.get("description", ""),
                    "price_usd":   cheapest["price_usd"],
                    "network":     cheapest["network"],
                    "accepts":     options,
                })

            return results

        except Exception as e:
            logger.warning(f"Bazaar discover failed: {e}")
            return []

    def discover_and_call(
        self,
        query: str,
        params: dict = None,
        max_price_usd: float = None,
    ) -> dict:
        """
        Discover the best tool for a query and call it in one step.

        Searches Bazaar, picks the top result within budget, and calls it.
        The agent never needs to know which specific URL was used.

        Example:
            result = session.discover_and_call(
                "solana transaction explanation",
                {"signature": "5KQw..."},
            )
        """
        results = self.discover(query, max_price_usd=max_price_usd, limit=5)
        if not results:
            raise BudgetExceeded(
                f"No tools found on Bazaar for '{query}' "
                f"within remaining budget {self.remaining()}"
            )

        best = results[0]
        logger.info(
            f"[discover] '{query}' → {best['resource']} "
            f"(${best['price_usd']:.4f}, {best['network']})"
        )
        return self.call(best["resource"], params or {})

    # ── External x402 call ────────────────────────────────────────────────────

    def _call_x402_url(self, url: str, params: dict, chain: str | None = None,
                       method: str | None = None) -> dict:
        """
        Call any external x402-compatible URL directly.

        Handles the full x402 v2 payment flow:
          1. POST to URL
          2. Parse 402 payment requirements from response
          3. Select a Stellar payment option from accepts[]
          4. Pay via Stellar wallet
          5. Retry with X-Payment header (base64 JSON proof)
          6. Record spend in session

        Currently supports Stellar mainnet and testnet.
        Base/Solana support: add EVM wallet to AgentWallet (roadmap).

        Policy checks (allowed_tools, max_per_tool, rate_limit) are enforced
        by call() before routing here; call() is the only entry point, so URL
        targets cannot bypass the allowlist.
        """
        with httpx.Client(timeout=60.0) as client:
            # ── First request — probe for 402 ─────────────────────────────────
            # Default POST (AgentPay's own tools); GET-only servers (e.g. CMC's
            # DEX endpoints) answer 405 → re-probe with GET.
            logger.info(f"→ x402 external call: {url}")
            # method="GET" skips the POST probe: some sellers answer POST with
            # a free 200 (their manifest) and only charge on GET.
            probe_method = "GET" if (method or "").upper() == "GET" else "POST"
            try:
                if probe_method == "GET":
                    resp = client.get(_with_query(url, params))
                else:
                    resp = client.post(url, json=params)
                    if resp.status_code == 405:
                        # GET-only server: params belong in the query string,
                        # not a discarded body.
                        probe_method = "GET"
                        resp = client.get(_with_query(url, params))
            except Exception as e:
                raise PrePaymentError(f"External x402 call failed: {e}")

            if resp.status_code == 200:
                # No 402, so nothing was signed or spent. Say so on the result.
                result = resp.json()
                if isinstance(result, dict) and "payment" not in result:
                    result["payment"] = {"amount_usdc": "0", "tx_hash": None,
                                         "network": None, "paid": False}
                return result

            if resp.status_code != 402:
                raise PrePaymentError(
                    f"Expected 200 or 402 from {url}, got {resp.status_code}: {resp.text[:200]}"
                )

            # ── Parse payment options (x402 v2 'accepts[]') ───────────────────
            try:
                data = resp.json()
            except Exception:
                data = None
            # x402 v2: requirements also (or only) ride the PAYMENT-REQUIRED
            # header as base64 JSON — many sellers send an empty/minimal body.
            # Non-empty body keys win over the header's.
            hdr_payload = _decode_payment_required_header(resp.headers)
            if not isinstance(data, dict):
                if hdr_payload is None:
                    raise PrePaymentError(f"Could not parse 402 response from {url}: {resp.text[:200]}")
                data = hdr_payload
            elif hdr_payload and not (data.get("accepts") or []):
                data = {**hdr_payload, **{k: v for k, v in data.items() if v}}
            # The signed payment's `resource` must match what the server declared
            # in its 402, not our request URL. Servers like CMC declare the bare
            # path (…/dex/search) while we request with query params (…?q=BNB) —
            # signing the request URL → "resource ... does not match" rejection.
            # Prefer the 402's resource.url; fall back to the query-stripped URL.
            resource_for_payment = (data.get("resource") or {}).get("url") or url.split("?", 1)[0]
            # HTTP method the server serves the resource with. CMC's DEX endpoints
            # declare GET (query params in the URL); AgentPay's own tools use POST.
            # Default to whichever method actually produced the 402: a GET-only
            # seller 405s the POST probe, and retrying that same POST after
            # paying 405s again — funds moved, no data, no retry allowed. The
            # bazaar extension still wins when the seller sends one; sellers
            # that send none are why the probe is the default.
            req_method = probe_method
            try:
                _inp = (((data.get("extensions") or {}).get("bazaar") or {}).get("info") or {}).get("input") or {}
                _m = str(_inp.get("method") or "").upper()
                if _m in ("GET", "POST"):
                    req_method = _m
            except Exception:
                pass
            accepts = data.get("accepts", []) or []
            if not accepts:
                # AgentPay's own endpoints use the native 'payment_options' shape,
                # not x402-v2 'accepts' — guide the caller instead of failing cryptically.
                if data.get("payment_options"):
                    raise PrePaymentError(
                        f"{url} returned an AgentPay-native 402 (payment_options, not "
                        f"x402-v2 'accepts'). Call AgentPay tools by name — "
                        f"session.call('tool_name') — rather than by URL."
                    )
                raise PrePaymentError(f"402 from {url} had no payment requirements in 'accepts'")

            # ── Normalise into payable candidates, tagged by chain ────────────
            def _chain_kind(net) -> str | None:
                n = str(net or "").lower()
                # Base is settleable only on Base chain-ids (8453 / 84532), not
                # every eip155:* — an Avalanche/Arbitrum-only seller must not be
                # mistaken for Base.
                if _is_base_settleable(n):
                    return "base"
                if "stellar" in n:
                    # The wallet's issuer and Horizon are fixed at construction,
                    # so a mainnet wallet paying a "stellar-testnet" option would
                    # send real USDC to an address expecting testnet — the seller
                    # never sees it and it cannot be recovered. A bare "stellar"
                    # means this wallet's own network.
                    wants_test = "test" in n
                    if wants_test == (self.wallet.network == "testnet") or n == "stellar":
                        return "stellar"
                    return None
                return None

            candidates = []
            for a in accepts:
                kind_ = _chain_kind(a.get("network"))
                if kind_ is None:
                    continue
                atomic = _x402_amount_atomic(a)
                if atomic is None:
                    continue
                # No recipient, nothing to pay: without this the option is
                # selected, the hold is placed, and the first use of pay_to
                # raises before anything can release it.
                if not (a.get("payTo") or a.get("pay_to")):
                    continue
                can = bool(self.wallet.base_address) if kind_ == "base" else True  # any Stellar wallet can pay
                candidates.append({
                    "kind": kind_, "network": a.get("network", ""),
                    "pay_to": a.get("payTo") or a.get("pay_to"),
                    # Decimal, not float, for the USDC amount string.
                    "amount_atomic": atomic,
                    "amount_usdc": f"{Decimal(atomic) / Decimal('1000000'):.6f}",
                    "scheme": a.get("scheme", "exact"), "accept": a, "payable": can,
                })

            payable_opts = [c for c in candidates if c["payable"]]
            wallet_can = (["base"] if self.wallet.base_address else []) + ["stellar"]

            # ── Select by policy ──────────────────────────────────────────────
            # Explicit chain (per-call chain= or Session prefer_chain=) is a hard
            # requirement → raise if not payable. With no explicit pin we default
            # to Base (Mode A / Bazaar-indexable) when it's payable, otherwise the
            # cheapest payable option (Stellar fallback).
            want = (chain or self._prefer_chain)
            want = want.lower() if want else None
            if want:
                match = [c for c in payable_opts if c["kind"] == want]
                if not match:
                    offered = sorted({c["kind"] for c in candidates})
                    raise PaymentFailed(
                        f"chain='{want}' is not usable for {url}. Tool offers "
                        f"{offered or 'no recognised chains'}; your wallet can pay "
                        f"{sorted(set(wallet_can))}."
                    )
                chosen = min(match, key=lambda c: c["amount_atomic"])
            elif payable_opts:
                base_payable = [c for c in payable_opts if c["kind"] == DEFAULT_PAID_CHAIN]
                pool = base_payable or payable_opts
                chosen = min(pool, key=lambda c: c["amount_atomic"])
            else:
                if not candidates:
                    # No advertised option is on a chain AgentPay can settle at
                    # all (distinct from a missing-key case). Unmet demand on an
                    # unsupported chain, not a settlement failure — surface the
                    # offered networks structurally so callers can record the
                    # chain instead of scoring the seller as a failure.
                    unsettleable = sorted({str(a.get("network", "?")) for a in accepts})
                    raise UnsupportedChainPayment(
                        f"{url} requires payment on {unsettleable}, none of which "
                        f"AgentPay can settle (settleable: {sorted(set(wallet_can))}).",
                        offered_networks=unsettleable,
                        settleable=sorted(set(wallet_can)),
                    )
                offered = sorted({c["kind"] for c in candidates})
                raise PaymentFailed(
                    f"{url} requires payment on {offered}, but your wallet can only pay "
                    f"on {sorted(set(wallet_can))}. Add a Base key (base_key= / "
                    f"BASE_AGENT_KEY) to pay on Base."
                )

            kind        = chosen["kind"]
            base_accept = chosen["accept"]
            amount_usdc = chosen["amount_usdc"]
            pay_to      = chosen["pay_to"]
            pay_network = chosen["network"]
            pay_scheme  = chosen["scheme"]

            # Spending rules against the option actually chosen, before the
            # hold and before any signing.
            self._pre_pay_check(tool=url, chain=kind, pay_to=pay_to, amount_usd=amount_usdc)

            # A URL has no registry quote, so max_per_tool is checked here
            # against what the 402 actually asks for. The floor check in
            # _check_call_policies only blocks the call *after* the one that
            # crosses the cap, which is no use when the crossing call is the
            # 490x one.
            _tool_cap = self._max_per_tool.get(url)
            if _tool_cap is not None and Decimal(str(amount_usdc)) > _tool_cap:
                raise BudgetExceeded(
                    f"{url} asks ${float(amount_usdc):.4f}, over its max_per_tool "
                    f"cap of {_fmt(_tool_cap)} — refusing to pay"
                )

            # ── Budget check + atomic reservation ─────────────────────────────
            if not self._reserve(amount_usdc):
                raise BudgetExceeded(
                    f"Tool costs ${float(amount_usdc):.4f} but only "
                    f"{self.remaining()} remains (budget: {_fmt(self.max_spend)})"
                )
            _url_reserved = Decimal(str(amount_usdc))

            # ── Pay on the selected network and retry ─────────────────────────
            # Spend is recorded the moment value can leave the wallet — at
            # Stellar broadcast, or at Base auth transmission — not when the
            # call returns 200. A pay-then-fail loop must burn budget.
            tx_hash = ""
            entry = {
                "tool":        url,
                "amount_usdc": amount_usdc,
                "tx_hash":     "",
                "network":     pay_network,
                "success":     False,
                "external":    True,
                "params_key":  _params_key(params),
            }

            def _record_spend(state: str):
                # Book the spend and drop the hold atomically.
                entry["state"] = state
                with self._lock:
                    self._spent += Decimal(amount_usdc)
                    self._reserved = max(self._reserved - _url_reserved, Decimal("0"))
                    self._call_log.append(entry)

            if kind == "base":
                # Base: sign EIP-3009 off-chain — nothing is broadcast here. The
                # resource server's facilitator settles the authorization if it
                # accepts the request. Signing failures are pre-payment; but the
                # moment the POST carrying the auth leaves the wire, the server
                # holds a signature it can settle within validBefore, so any
                # failure after transmission is treated as potentially spent,
                # never as "no payment settled".
                logger.info(f"  402 — signing {amount_usdc} USDC auth for {pay_to[:10]}... (Base, off-chain)")
                try:
                    x_payment = self.wallet.build_base_payment_signature(
                        base_accept, resource_for_payment, data.get("extensions"))
                except Exception as e:
                    self._release(_url_reserved)   # pre-payment, no funds moved
                    raise PaymentFailed(f"evm:could not sign x402 payment: {str(e)[:160]}")
                payer_address = self.wallet.base_address

                _headers = {
                    "X-PAYMENT":         x_payment,   # x402 v2 standard header
                    "PAYMENT-SIGNATURE": x_payment,   # alias some gateways use
                    "X-Agent-Address":   payer_address,
                }
                # Recorded before transmission: if the request itself times out,
                # the auth may still have reached the server.
                _record_spend("signed_auth_transmitted")
                try:
                    # GET: arguments ride the query string. The signed
                    # `resource` is resource_for_payment (query-stripped), so
                    # adding params here can't break the signature match.
                    retry = (client.get(_with_query(url, params), headers=_headers)
                             if req_method == "GET"
                             else client.post(url, json=params, headers=_headers))
                except Exception as e:
                    entry["state"] = "uncertain_settlement"
                    raise Exception(
                        f"External x402 call errored after the signed authorization "
                        f"was transmitted — settlement uncertain, spend recorded: {e}"
                    )
                if retry.status_code != 200:
                    # The server rejected the call but still holds a valid signed
                    # authorization it could settle within validBefore. Count the
                    # spend (fail closed) instead of claiming nothing was paid.
                    entry["state"] = "uncertain_settlement"
                    raise Exception(
                        f"External x402 call rejected after auth transmission "
                        f"(settlement uncertain, spend recorded): "
                        f"{retry.status_code} {retry.text[:200]}"
                    )
                result = retry.json()
                if isinstance(result, dict):
                    tx_hash = ((result.get("payment") or {}).get("tx_hash")) or ""
                # Third-party sellers don't wrap the settlement in the AgentPay
                # JSON envelope — the x402 standard puts it in the
                # PAYMENT-RESPONSE (v2) / X-PAYMENT-RESPONSE (v1) header as
                # base64 JSON {success, transaction, network, payer}. Without
                # it an off-gateway leg carries tx_hash="" and can't be
                # verified on /ledger.
                if not tx_hash:
                    settled = _settlement_from_headers(retry.headers)
                    if settled:
                        tx_hash = settled.get("tx_hash") or ""
                        if settled.get("network"):
                            entry["network"] = settled["network"]
                        entry["settlement_source"] = "header"
                entry["tx_hash"] = tx_hash
            else:
                # Stellar: broadcast the payment, then prove it with the tx_hash.
                # The memo carries a fresh nonce instead of a constant marker,
                # so the on-chain record is attributable to the specific request
                # and not replayable as a generic proof. Stellar text memos are
                # ≤28 bytes.
                _memo = f"ap:{secrets.token_hex(8)}"[:28]
                logger.info(f"  402 — paying {amount_usdc} USDC to {pay_to[:10]}... (Stellar, memo={_memo})")
                payment = self.wallet.pay(
                    destination=pay_to, amount_usdc=amount_usdc, memo=_memo,
                )
                if not payment["success"]:
                    self._release(_url_reserved)   # pre-payment, no funds moved
                    raise PaymentFailed(payment["reason"])
                tx_hash = payment["tx_hash"]
                entry["tx_hash"] = tx_hash
                payer_address = self.wallet.public_key
                logger.info(f"  ✓ Payment sent | tx: {tx_hash[:16]}...")
                # Funds have left the wallet — record now, regardless of what
                # the retry returns.
                _record_spend("paid_awaiting_result")

                proof_payload = {
                    "x402Version": 2,
                    "scheme":      pay_scheme,
                    "network":     pay_network,
                    "payload":     {"signature": tx_hash, "from": payer_address},
                }
                x_payment = base64.b64encode(json.dumps(proof_payload).encode()).decode()
                _headers = {"X-Payment": x_payment, "X-Agent-Address": payer_address}
                try:
                    retry = (client.get(_with_query(url, params), headers=_headers)
                             if req_method == "GET"
                             else client.post(url, json=params, headers=_headers))
                except Exception as e:
                    entry["state"] = "paid_no_result"
                    raise Exception(
                        f"External x402 call errored after payment "
                        f"(spend recorded): {e}"
                    )
                if retry.status_code != 200:
                    entry["state"] = "paid_no_result"
                    raise Exception(
                        f"External x402 call failed after payment (spend recorded): "
                        f"{retry.status_code} {retry.text[:200]}"
                    )
                result = retry.json()

            # ── Success: mark the already-recorded spend entry settled ─────────
            cost = Decimal(amount_usdc)
            entry["success"] = True
            entry["state"] = "settled"
            # Make the settlement chain observable on the result (ToolResult.network)
            # for third-party tools whose response isn't already enveloped.
            if isinstance(result, dict) and "payment" not in result:
                result["payment"] = {"amount_usdc": amount_usdc, "tx_hash": tx_hash, "network": pay_network}

            logger.info(f"  ✓ External x402 call complete on {pay_network} | spent {_fmt(cost)}")
            return result

    def call(self, tool_name: str, params: dict = None, *, chain: str | None = None,
             method: str | None = None) -> dict:
        """
        Call a paid tool within budget.

        Accepts either:
          - A tool name from AgentPay's registry ("token_price", "whale_activity", ...)
          - Any external x402-compatible URL ("https://api.oatp.cc/tools/tx_explainer")

        For external URLs that offer payment on several chains, `chain=` ("base"
        or "stellar") picks which to settle on; for AgentPay registry tools
        `chain="stacks"` selects sBTC settlement over the Stacks x402 rail
        (sign-don't-broadcast; requires stacks_key= on the wallet). Without
        chain=, the Session's
        prefer_chain (or cheapest payable option) is used. The chosen chain is
        recorded on the result (``.network``) and the receipt.

        For external URLs, payment goes directly to the tool provider.
        AgentPay tracks the spend locally and enforces the budget cap.
        An external URL has no registry quote, so a URL call is bounded
        only by the remaining session budget (its 402 is the quote). To bound
        spend on a specific URL, use max_per_tool={"https://…": cap}.
        `method="GET"` calls a URL with GET from the start (default: POST
        first, GET on a 405). An unpaid 200 comes back with
        ``payment["paid"] = False``.

        - Pre-checks the price against remaining budget.
        - Raises ToolNotFound for an unknown registry tool name (never
          substituted — a typo is an input error, not a budget problem).
        - With Session(fallback="auto") only: if budget would be exceeded, or
          the tool fails before any payment moved, reroutes to the
          next-cheapest tool in the same category that fits. Failures after
          funds moved (or after a signed authorization was transmitted) are
          never retried with a second payment. With the default
          fallback="off", no substitution ever happens.
        - Raises BudgetExceeded if no affordable option exists, or if the 402
          demands more than the quoted price allows.
        - Records actual spend from the x402 payment receipt — including
          payments whose tool call then failed.
        """
        from agentpay._client import AgentPayClient

        params = params or {}

        # ── Policy gate: allowlist, rate limit, per-tool cap apply to both
        # registry tools and external x402 URLs, before any routing.
        self._check_call_policies(tool_name)

        # ── External x402 URL: route directly, skip AgentPay registry ─────────
        if isinstance(tool_name, str) and tool_name.startswith(("http://", "https://")):
            return _wrap_result(self._call_x402_url(tool_name, params, chain=chain,
                                                    method=method))

        # ── Resolve paid-tool chain preference (Base default, Stellar fallback)
        # An explicit chain (per-call chain= or Session prefer_chain=) is a hard
        # requirement; otherwise we default to Base so paid AgentPay settlements
        # flow through the CDP/Mode-A path that keeps the Bazaar listing live.
        _chain_is_explicit = bool(chain or self._prefer_chain)
        _prefer_chain = (chain or self._prefer_chain or DEFAULT_PAID_CHAIN).lower()

        # ── Resolve which tool to actually call ───────────────────────────────
        # An unknown tool name is an input error. It is never substituted
        # (even with fallback="auto" there is no category to substitute
        # within, and substituting would silently bill an unrelated tool for a
        # typo) and it is not a budget problem, so it raises the typed
        # ToolNotFound rather than BudgetExceeded. A gateway that does not
        # answer is a different failure and raises GatewayUnavailable.
        tool_info = self._fetch_tool_info(tool_name, strict=True)
        if tool_info is None:
            raise ToolNotFound(
                f"Tool '{tool_name}' not found on gateway {self.gateway_url} — "
                f"check the name against GET {self.gateway_url}/tools"
            )

        price = tool_info["price_usdc"]
        target = tool_name

        if self.would_exceed(price):
            # Budget-breach rerouting is opt-in (fallback="auto").
            # Default "off" keeps budget semantics predictable: the tool you
            # named either fits or the call raises BudgetExceeded.
            fallback = None
            if self._fallback == "auto":
                category = tool_info.get("category", "data")
                fallback = self._find_fallback(category=category, exclude=target)
            if fallback and not self.would_exceed(fallback["price_usdc"]):
                logger.info(
                    f"  [budget] '{target}' costs {_fmt(price)}, "
                    f"remaining {self.remaining()} — "
                    f"falling back to '{fallback['name']}' ({_fmt(fallback['price_usdc'])})"
                )
                target = fallback["name"]
                price = fallback["price_usdc"]
            else:
                raise BudgetExceeded(
                    f"'{tool_name}' costs {_fmt(price)} but only "
                    f"{self.remaining()} remains (budget: {_fmt(self.max_spend)})"
                )

        # ── Execute via x402 flow ─────────────────────────────────────────────
        # The cap handed to the client binds the amount actually demanded by
        # the 402, not just the registry-advertised price: never more than the
        # remaining session budget, and never more than the quoted price plus
        # a small overpay tolerance. The client hard-fails before paying or
        # signing if the 402 demands more. The cap is computed after this
        # call's own hold is placed, so it adds the hold back — see
        # _cap_excluding_hold.

        # Per-tool cap as a would-exceed check on the resolved target. The
        # floor check in _check_call_policies only blocks the next call once
        # already-spent ≥ cap (letting the call that crosses the cap through)
        # and is keyed on the requested name, so a fallback escapes it. Here
        # the real target and price are known.
        if target in self._max_per_tool:
            already = sum(
                Decimal(e["amount_usdc"]) for e in self._call_log if e["tool"] == target
            )
            if already + Decimal(str(price)) > self._max_per_tool[target]:
                raise BudgetExceeded(
                    f"Per-tool cap for '{target}': this call ({_fmt(price)}) would "
                    f"bring spend to {_fmt(already + Decimal(str(price)))}, over the "
                    f"{_fmt(self._max_per_tool[target])} cap"
                )

        # Per-call maximum against the quoted price: refuse before the HTTP
        # round-trip. The 402's demanded amount is checked again in
        # _pre_pay_check, since it is the amount that would be signed.
        if self._max_per_call is not None and Decimal(str(price)) > self._max_per_call:
            self._note_policy("max_per_call", target, _prefer_chain, "", Decimal(str(price)))
            raise PolicyRejected(
                f"'{target}' costs {_fmt(price)}, over the session's max_per_call of "
                f"{_fmt(self._max_per_call)}",
                rule="max_per_call", chain=_prefer_chain, amount=_num(price),
            )

        # Place an atomic budget hold before any funds can move. Even
        # if two threads both cleared would_exceed above, only one gets the
        # reservation; the loser fails closed rather than double-paying.
        #
        if not self._reserve(price):
            raise BudgetExceeded(
                f"'{target}' costs {_fmt(price)} but the remaining budget was "
                f"just consumed by a concurrent call ({self.remaining()} left)"
            )
        reserved_amt = Decimal(str(price))

        client = AgentPayClient(wallet=self.wallet, gateway_url=self.gateway_url)
        try:
            try:
                result = client.call_tool(
                    target, params,
                    max_spend=self._cap_excluding_hold(price, reserved_amt),
                    prefer_chain=_prefer_chain, chain_is_explicit=_chain_is_explicit,
                    pre_pay_check=self._pre_pay_check,
                )
            except (PaymentFailed, RefundPending):
                # PaymentFailed: the on-chain payment itself failed — a fallback
                # tool would fail for the same reason (empty wallet, wrong
                # network, etc.). RefundPending: the agent already paid and the
                # gateway queued a refund — falling back would spend more USDC
                # on the same upstream failure mode. Surface the typed
                # exceptions so callers can branch on them explicitly.
                raise
            except PrePaymentError as exc:
                # Fall back only when no funds moved and no signed
                # authorization left the process. Any other exception (e.g.
                # "Tool call failed after payment", transport errors during the
                # paid retry) is treated as potentially-paid and re-raised —
                # a fallback there would be a second payment.
                if target != tool_name:
                    raise
                # Pre-payment-failure rerouting is the same class of silent
                # substitution — gated on the same opt-in switch.
                if self._fallback != "auto":
                    raise
                category = tool_info.get("category", "data")
                fallback = self._find_fallback(category=category, exclude=target)
                # The fit check runs while this call's original hold is still
                # reserved, so it must exclude it — would_exceed() counts the
                # hold and would falsely reject tight-budget fallbacks. The
                # _reserve below stays the authoritative (fail-closed) check.
                if not (
                    fallback
                    and not self._would_exceed_excluding_hold(
                        fallback["price_usdc"], reserved_amt
                    )
                ):
                    raise
                logger.warning(
                    f"  '{target}' failed pre-payment ({exc}) — trying '{fallback['name']}'"
                )
                # Keep the failed leg's (necessarily $0) entries on the receipt
                # before the client is replaced — full session visibility.
                self._absorb_client_log(client, requested=tool_name, target=target)
                # ...and clear the absorbed entries so the `finally` can't fold
                # them in a second time (duplicate $0 receipt rows) if the
                # re-reserve below raises.
                client.call_log.clear()
                # Re-point the hold at the fallback price. Zero reserved_amt
                # the instant the release lands: if the re-reserve below raises
                # BudgetExceeded, the `finally` must not release the original
                # hold a second time. A double-release drives _reserved
                # negative and, under concurrent Session.call, lets the budget
                # be overspent by a leg price.
                self._release(reserved_amt)
                reserved_amt = Decimal("0")
                if not self._reserve(fallback["price_usdc"]):
                    raise BudgetExceeded(
                        f"fallback '{fallback['name']}' no longer fits the "
                        f"remaining budget ({self.remaining()} left)"
                    )
                reserved_amt = Decimal(str(fallback["price_usdc"]))
                # Set target before the call so a fallback leg that pays and
                # then fails still gets its fallback_for tag in the finally.
                target = fallback["name"]
                client = AgentPayClient(wallet=self.wallet, gateway_url=self.gateway_url)
                result = client.call_tool(
                    target, params,
                    max_spend=self._cap_excluding_hold(
                        fallback["price_usdc"], reserved_amt
                    ),
                    prefer_chain=_prefer_chain, chain_is_explicit=_chain_is_explicit,
                    pre_pay_check=self._pre_pay_check,
                )
        finally:
            # Fold every payment the client made into the session (success or
            # failure — a broadcast payment whose tool call then failed still
            # burned budget) and drop this call's hold, in one locked section.
            # A two-step release-then-absorb would leave a window where
            # _reserved is already decremented but _spent not yet incremented,
            # letting a concurrent _reserve see inflated remaining and
            # over-commit the budget by up to one leg price. Mirrors the URL
            # path's _record_spend.
            self._absorb_and_release(
                client, requested=tool_name, target=target, held=reserved_amt
            )

        # Settlement chain from the gateway receipt (e.g. 'stellar-mainnet',
        # 'base', or 'free' for $0 tools) — recorded so it shows on the receipt.
        if isinstance(result, dict) and self._call_log:
            net = (result.get("payment") or {}).get("network", "") or ""
            if net and not self._call_log[-1].get("network"):
                self._call_log[-1]["network"] = net

        return _wrap_result(result)

    def _check_call_policies(self, name_or_url: str) -> None:
        """Pre-payment policy gate shared by registry tools and external x402
        URLs: allowed_tools allowlist, rate limit, per-tool cap. call() is
        the single entry point, so URL targets cannot bypass the allowlist by
        skipping the registry path. Rate-window reads run under the session
        lock so concurrent calls can't both slip past the same limit."""
        import time as _time

        if self._allowed_tools is not None and name_or_url not in self._allowed_tools:
            raise BudgetExceeded(
                f"Tool '{name_or_url}' is not in the session allowlist: {self._allowed_tools}"
            )

        with self._lock:
            if self._rate_limit is not None:
                now = _time.monotonic()
                # Prune calls older than 60 seconds
                self._rate_window = [t for t in self._rate_window if now - t < 60.0]
                if len(self._rate_window) >= self._rate_limit:
                    raise BudgetExceeded(
                        f"Rate limit exceeded: max {self._rate_limit} calls/min "
                        f"(made {len(self._rate_window)} in the last 60s)"
                    )
                self._rate_window.append(now)

        if name_or_url in self._max_per_tool:
            already_spent_on_tool = sum(
                Decimal(e["amount_usdc"])
                for e in self._call_log
                if e["tool"] == name_or_url
            )
            if already_spent_on_tool >= self._max_per_tool[name_or_url]:
                raise BudgetExceeded(
                    f"Per-tool cap reached for '{name_or_url}': "
                    f"spent {_fmt(already_spent_on_tool)} of max {_fmt(self._max_per_tool[name_or_url])}"
                )

    def _absorb_client_log(self, client, requested: str, target: str) -> None:
        """Fold an AgentPayClient's call_log into the session ledger and
        budget. Runs on success and failure paths: the client records an
        entry the moment value can leave the wallet, so every broadcast
        payment counts against the cap even when the tool call then failed.
        _spent/_call_log mutations run under the session lock."""
        with self._lock:
            self._absorb_client_log_locked(client, requested, target)

    def _absorb_and_release(self, client, requested: str, target: str, held) -> None:
        """Book the client's spend and drop this call's budget hold in one
        locked section, mirroring the URL path's _record_spend.
        Absorb-before-release inside the same lock means no observer can see
        the hold gone while the spend is unbooked (the overspend direction);
        the momentary spent+held double-count is impossible too, since both
        mutations commit atomically."""
        with self._lock:
            self._absorb_client_log_locked(client, requested, target)
            self._reserved = max(self._reserved - Decimal(str(held)), Decimal("0"))

    def _absorb_client_log_locked(self, client, requested: str, target: str) -> None:
        """Core of _absorb_client_log — the caller holds self._lock."""
        for e in client.call_log:
            cost = Decimal(str(e.get("amount_usdc", "0")))
            self._spent += cost
            entry: dict = {
                "tool":        e.get("tool", target),
                "amount_usdc": str(cost),
                "tx_hash":     e.get("tx_hash", "") or "",
                "network":     e.get("network", "") or "",
                "success":     bool(e.get("success")),
            }
            if e.get("state"):
                entry["state"] = e["state"]
            if e.get("params_key"):
                entry["params_key"] = e["params_key"]
            if target != requested and entry["tool"] == target:
                entry["fallback_for"] = requested
            self._call_log.append(entry)
            if entry["success"]:
                self._tool_cache.setdefault(entry["tool"], {})["price_usdc"] = str(cost)

    def redeem(self, exc: "SettlementUncertain", **kw) -> dict:
        """Finish a Stacks call this session left in SettlementUncertain: wait
        for the tx to confirm, re-present the same signed payment, and mark
        the ledger leg settled. The spend was already counted at transmission,
        so nothing changes in the budget. See AgentPayClient.redeem."""
        from agentpay._client import AgentPayClient
        client = AgentPayClient(wallet=self.wallet, gateway_url=self.gateway_url)
        result = client.redeem(exc, **kw)
        with self._lock:
            for e in reversed(self._call_log):
                if e.get("tx_hash") == exc.tx_hash and e.get("state") == "uncertain_settlement":
                    e["state"] = "settled"
                    e["success"] = True
                    break
        return result

    def redeem_txid(self, txid: str, tool: str, params: "dict | None" = None, **kw) -> dict:
        """`redeem` for a settle whose process is gone: only the txid is
        needed, the signed bytes and challenge id are read back from Hiro.
        Nothing is counted against this session's budget — the spend belongs
        to the session that signed."""
        from agentpay._client import AgentPayClient
        client = AgentPayClient(wallet=self.wallet, gateway_url=self.gateway_url)
        return client.redeem(client.uncertain_from_txid(txid, tool, params), **kw)

    def summary(self) -> dict:
        return {
            "calls": len(self._call_log),
            "spent_usdc": str(self._spent),
            "spent_fmt": self.spent(),
            "remaining_usdc": str(max(self.max_spend - self._spent, Decimal("0"))),
            "remaining_fmt": self.remaining(),
            "max_spend_usdc": str(self.max_spend),
            "breakdown": self._call_log,
        }

    def print_summary(self):
        print(self._format_summary())

    # ── Internal helpers ──────────────────────────────────────────────────────

    # A registry lookup that fails to reach the gateway is retried once after a
    # short pause; the two attempts stay well under a typical tool call.
    _LOOKUP_TIMEOUT_S = 5.0
    _LOOKUP_RETRY_DELAY_S = 1.0

    def _fetch_tool_info(self, tool_name: str, *, strict: bool = False) -> dict | None:
        """Fetch and cache tool metadata from the gateway.

        Returns the tool's metadata, or None when the gateway answered 404:
        the name is unknown. When the gateway does not answer at all (a
        connection error, a timeout, or a 5xx, after one retry) the outcome
        depends on `strict`: the price helpers pass False and get None, so
        estimate() keeps reading "unknown"; call() passes True and gets a
        GatewayUnavailable, because reporting a stalled gateway as an unknown
        tool would send the caller to fix a name that is not wrong.
        """
        if tool_name in self._tool_cache:
            return self._tool_cache[tool_name]
        url = f"{self.gateway_url}/tools/{tool_name}"
        cause = ""
        for attempt in (1, 2):
            try:
                resp = httpx.get(url, timeout=self._LOOKUP_TIMEOUT_S)
            except httpx.HTTPError as e:
                cause = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            except Exception as e:  # pragma: no cover - defensive
                cause = f"{type(e).__name__}: {e}"
            else:
                if resp.status_code == 200:
                    try:
                        info = resp.json()
                    except ValueError:
                        cause = "HTTP 200 with a non-JSON body"
                    else:
                        self._tool_cache[tool_name] = info
                        return info
                elif resp.status_code == 404:
                    return None
                else:
                    cause = f"HTTP {resp.status_code}"
                    if resp.status_code < 500:
                        break   # the same request would get the same answer
            if attempt == 1:
                time.sleep(self._LOOKUP_RETRY_DELAY_S)
        if strict:
            raise GatewayUnavailable(
                f"Gateway {self.gateway_url} did not answer GET /tools/{tool_name} "
                f"({cause}) — the tool may exist; retry, or check "
                f"{self.gateway_url}/health",
                cause=cause,
            )
        return None

    def _all_tools(self) -> list[dict]:
        """Fetch and cache the full tool list from gateway."""
        if self._all_tools_cache is not None:
            return self._all_tools_cache
        try:
            resp = httpx.get(f"{self.gateway_url}/tools", timeout=5.0)
            if resp.status_code == 200:
                self._all_tools_cache = resp.json().get("tools", [])
                return self._all_tools_cache
        except Exception:
            pass
        return []

    def _find_fallback(self, category: str, exclude: str) -> dict | None:
        """
        Find the cheapest available tool in `category` within remaining budget,
        excluding `exclude`. Returns tool dict or None.

        Policy-aware: a fallback must satisfy the same session
        policies as a named tool — the SDK picking it instead of the caller
        does not exempt it from the allowed_tools allowlist or a per-tool cap.
        """
        remaining = self.max_spend - self._spent

        def _policy_ok(t: dict) -> bool:
            name = t.get("name")
            if self._allowed_tools is not None and name not in self._allowed_tools:
                return False
            if name in self._max_per_tool:
                already = sum(
                    Decimal(e["amount_usdc"])
                    for e in self._call_log
                    if e["tool"] == name
                )
                if already >= self._max_per_tool[name]:
                    return False
            return True

        candidates = [
            t for t in self._all_tools()
            if t.get("category") == category
            and t.get("name") != exclude
            and t.get("active", True)
            and Decimal(t.get("price_usdc", "999")) <= remaining
            and _policy_ok(t)
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda t: Decimal(t["price_usdc"]))

    def _format_summary(self) -> str:
        width = 58
        lines = [
            "",
            "─" * width,
            "  AgentPay Session Summary",
            "─" * width,
            f"  Calls made:  {len(self._call_log)}",
            f"  Spent:       {self.spent()}  (budget: {_fmt(self.max_spend)})",
            f"  Remaining:   {self.remaining()}",
            "",
            "  Breakdown:",
        ]
        for entry in self._call_log:
            tx = (entry.get("tx_hash") or "")[:16]
            net = entry.get("network") or ""
            label = entry["tool"]
            if "fallback_for" in entry:
                label += f"  (fallback for {entry['fallback_for']})"
            lines.append(
                f"    {label:<30} {_fmt(entry['amount_usdc']):>9}"
                + (f"  {net}" if net else "")
                + (f"  |  {tx}..." if tx else "")
            )
        lines.append("─" * width)
        return "\n".join(lines)


# Backwards-compatible alias
BudgetSession = Session
