"""
base.py — Base/EVM payment verification for AgentPay.

Two settlement modes (detected automatically from PAYMENT-SIGNATURE content):

  Mode A — CDP facilitator (when CDP is live):
    Client signs EIP-3009 off-chain → sends payload in PAYMENT-SIGNATURE
    → gateway calls POST https://x402.coinbase.com/settle
    → CDP submits on-chain tx

  Mode B — Direct on-chain (current default; no CDP dependency):
    Client calls transferWithAuthorization on USDC contract directly
    → sends {"tx_hash": "0x...", "payer": "0x..."} in PAYMENT-SIGNATURE
    → gateway verifies the tx receipt via JSON-RPC
    → checks Transfer event: from=payer, to=gateway, value>=required

The gateway auto-detects the mode: if payload contains "tx_hash" → Mode B,
if it contains "payload" with an EIP-3009 signature → Mode A (CDP).
"""

import asyncio
import base64
import json
import logging
import secrets
import time
from decimal import Decimal

import httpx
import jwt
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from gateway.services import supabase as sb

logger = logging.getLogger(__name__)

# Coinbase CDP x402 facilitator — required for Base Bazaar auto-indexing.
# When a payment flows through /settle here, Bazaar reads the resource_url
# from paymentRequirements and indexes the tool at that URL automatically.
# Old URL (still works but not Bazaar-aware): https://x402.coinbase.com
CDP_FACILITATOR_URL = "https://api.cdp.coinbase.com/platform/v2/x402"

# Legacy alias — kept so existing callers that reference FACILITATOR_URL
# don't break. Remove once all internal callers are updated.
FACILITATOR_URL = CDP_FACILITATOR_URL

# In-memory replay protection for Base tx hashes
# Consumed Base tx hashes for this process. Insertion-ordered and bounded, like
# _used_stacks_txids and the Stellar guard: three settle paths write to it (Mode
# A, Mode B and the uncertain-settle recovery), so it would otherwise grow for
# the life of the worker. replay_tx_hashes is the authoritative consume, so
# eviction only shortens the window this cache covers on its own.
_used_base_tx_hashes: dict[str, None] = {}
_USED_BASE_HASHES_MAX = 50_000


def _remember_base_tx(tx_hash: str) -> None:
    _used_base_tx_hashes[tx_hash] = None
    while len(_used_base_tx_hashes) > _USED_BASE_HASHES_MAX:
        _used_base_tx_hashes.pop(next(iter(_used_base_tx_hashes)))

# USDC contract addresses
USDC_BASE_SEPOLIA = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
USDC_BASE_MAINNET = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

# CAIP-2 chain identifiers
CAIP2_BASE_SEPOLIA = "eip155:84532"
CAIP2_BASE_MAINNET = "eip155:8453"


# Maps a CAIP-2 network id to the canonical short label that Supabase's
# replay_tx_hashes table uses (composite PK on (tx_hash, network)). Keep
# it in sync if a new chain is added.
_CAIP2_TO_NETWORK_LABEL = {
    CAIP2_BASE_MAINNET: "base-mainnet",
    CAIP2_BASE_SEPOLIA: "base-sepolia",
}


def _network_label(caip2: str) -> str:
    """Translate a CAIP-2 chain id to the short label used in Supabase.

    Falls back to the CAIP-2 string itself if unknown so we never drop a
    record_tx_hash call due to a missing mapping — better to have a row
    keyed on "eip155:1234" than no row at all.
    """
    return _CAIP2_TO_NETWORK_LABEL.get(caip2, caip2)


def _build_cdp_jwt(key_id: str, key_secret_raw: str, uri: str) -> str:
    """Build a signed JWT for Coinbase CDP API authentication.

    CDP expects:
      Authorization: Bearer <jwt>

    Auto-detects key type from the secret format:
      - PEM string (starts with '-----BEGIN'): EC key → ES256
      - Short base64 string (Ed25519 seed):    Ed25519 key → EdDSA

    Args:
        key_id:         CDP key ID from portal.cdp.coinbase.com
                        (UUID format or "organizations/.../apiKeys/..." format)
        key_secret_raw: Key secret. For Ed25519 (portal): short base64 string.
                        For EC keys (cloud.coinbase.com): PEM with literal \\n.
        uri:            Request URI in CDP format: "METHOD hostname/path"
                        e.g. "POST api.cdp.coinbase.com/platform/v2/x402/settle"
    """
    import base64 as _base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    secret = key_secret_raw.strip()

    if secret.startswith("-----BEGIN"):
        # EC/RSA PEM key — Railway stores with literal \n, restore newlines
        pem = secret.replace("\\n", "\n").encode()
        private_key = load_pem_private_key(pem, password=None)
        algorithm = "ES256"
    else:
        # Ed25519 seed — base64-encoded 32-byte raw key from CDP portal
        seed = _base64.b64decode(secret + "=" * (-len(secret) % 4))  # pad only as needed (3.12+ rejects excess)
        private_key = Ed25519PrivateKey.from_private_bytes(seed[:32])
        algorithm = "EdDSA"

    now = int(time.time())
    payload = {
        "sub":   key_id,
        "iss":   "cdp",
        "nbf":   now,
        "exp":   now + 120,
        "uri":   uri,
    }
    headers = {
        "kid":   key_id,
        "nonce": secrets.token_hex(16),
    }
    return jwt.encode(payload, private_key, algorithm=algorithm, headers=headers)


def get_chain_config(network: str) -> tuple[str, str]:
    """Return (caip2_chain_id, usdc_contract) for a network name."""
    if network in ("base", "base-mainnet"):
        return CAIP2_BASE_MAINNET, USDC_BASE_MAINNET
    # default: base-sepolia
    return CAIP2_BASE_SEPOLIA, USDC_BASE_SEPOLIA


def usdc_to_atomic(amount_usdc: str) -> str:
    """Convert USDC decimal string to atomic integer string (6 decimals).
    '0.001' → '1000'  |  '0.002' → '2000'  |  '1.0' → '1000000'
    """
    return str(int(Decimal(amount_usdc) * Decimal("1000000")))


def build_payment_requirements(
    amount_usdc: str,
    pay_to: str,
    resource_url: str,
    network: str = "base-sepolia",
    description: str = "",
) -> dict:
    """
    Build the PaymentRequirements object used in both the 402 body and
    the /settle request to the CDP facilitator.

    `description` is the human/agent-readable purpose of the paid resource.
    Directories that read the base64 PAYMENT-REQUIRED header take
    `accepts[].description` from this field, not from the richer
    `resource.description` block, so the bare fallback is what they list.
    Pass the tool's real description at both the challenge and the settle
    call site so the header and the /settle requirements stay identical.
    """
    caip2, usdc_contract = get_chain_config(network)
    # Token name must match the USDC contract's EIP-712 domain exactly.
    # Base mainnet: "USD Coin" — Base Sepolia: "USDC"
    # CDP Facilitator reads extra.name to reconstruct the domain for sig verification.
    token_name = "USD Coin" if caip2 == CAIP2_BASE_MAINNET else "USDC"
    return {
        "scheme":            "exact",
        "network":           caip2,
        "amount":            usdc_to_atomic(amount_usdc),
        "asset":             usdc_contract,
        "payTo":             pay_to,
        "maxTimeoutSeconds": 300,
        "resource":          resource_url,
        "description":       description or "AgentPay tool call",
        "mimeType":          "application/json",
        "extra": {
            "name":                token_name,
            "version":             "2",
            "assetTransferMethod": "eip3009",
        },
    }


def build_accepts_entry(
    requirements: dict,
    resource_url: str,
    description: str = "",
) -> dict:
    """
    Build a standard x402 `accepts[]` entry for the 402 JSON body.

    Generic x402 payers discover payment options by reading `accepts[]` from
    the 402 body with the standard field names (`payTo`, `maxAmountRequired`,
    `asset`, `network`); the non-standard names in the body's
    `payment_options` (`pay_to`, `amount_atomic`) are not enough on their own.

    Carries both `amount` (x402 v2 / header dialect) and `maxAmountRequired`
    (v1 field name many payers still key off) — same atomic value.
    """
    entry = dict(requirements)  # shallow copy — don't mutate caller's dict
    entry["maxAmountRequired"] = entry.get("amount")
    entry["resource"] = resource_url
    entry["description"] = description or "AgentPay tool call"
    entry["mimeType"] = "application/json"
    return entry


def build_resource_block(
    resource_url: str,
    tool_description: str = "",
    bazaar_resource: dict | None = None,
) -> dict:
    """
    Build the x402 `resource` info block: {url, description, mimeType} plus
    serviceName/tags (and the canonical-URL override) from `bazaar_resource`.

    This is the single shared builder for the resource block. It feeds both
    the base64 PAYMENT-REQUIRED header (build_payment_required_header) and
    the 402 JSON body at every challenge emission point. Trust validators
    parse the body, so the block has to appear there as well as in the
    header, and both come from this one function so they cannot drift.
    """
    resource_block = {
        "url":         resource_url,
        "description": tool_description,
        "mimeType":    "application/json",
    }
    if bazaar_resource:
        # serviceName + tags inline on the resource (Bazaar reads these on the
        # live 402); keep our richer description if the bazaar copy has one.
        if bazaar_resource.get("serviceName"):
            resource_block["serviceName"] = bazaar_resource["serviceName"]
        if bazaar_resource.get("tags"):
            resource_block["tags"] = bazaar_resource["tags"]
        if bazaar_resource.get("description"):
            resource_block["description"] = bazaar_resource["description"]
        # A tool payable on more than one path declares one canonical
        # resource, so every settle refreshes the same Bazaar record.
        if bazaar_resource.get("url"):
            resource_block["url"] = bazaar_resource["url"]
    return resource_block


def build_error_responses() -> list[dict]:
    """Documented error responses for paid AgentPay resources.

    CDP's Bazaar curation bar lists "documented error responses" as part of
    the agent-ready metadata requirement, alongside input schema and per-call
    pricing. This is the single shared catalogue; it is embedded in the
    PAYMENT-REQUIRED header's outputSchema (build_payment_required_header)
    and in each curated resource's extensions.bazaar info block, so an agent
    can branch on failures without trial calls.

    Kept deliberately compact — the list rides inside the base64
    PAYMENT-REQUIRED header on every 402, so verbosity here is header bytes
    on every challenge.

    Returns a fresh list per call so callers can't mutate shared state.
    """
    return [
        {"status": 402,
         "when": ("No payment attached (this challenge), or the attached "
                  "payment failed verification: wrong amount/recipient, "
                  "memo mismatch, expired, or already used (replay)"),
         "body": {"error": "<summary>", "reason": "<machine-readable reason>"},
         "retry": "Re-request the challenge and pay again"},
        {"status": 422,
         "when": ("Request body present but malformed (invalid JSON or wrong "
                  "field types) WITH a payment header attached — checked "
                  "BEFORE settlement, so the payment is never consumed. "
                  "An unpaid malformed request gets the 402, not a 422"),
         "body": {"detail": [{"type": "<error type>", "loc": ["body"],
                              "msg": "<what is wrong>"}]},
         "retry": "Fix the body and retry with a fresh payment"},
        {"status": 404,
         "when": "Unknown tool name",
         "body": {"detail": "Tool '<name>' not found"}},
        {"status": 429,
         "when": "Rate limited (per-IP and per-wallet limits)",
         "body": {"error": "Rate limit exceeded"},
         "retry": "Back off and retry after a minute"},
        {"status": 500,
         "when": ("Payment settled on-chain but tool execution failed — the "
                  "payment is marked refund_pending automatically; you are "
                  "not charged for a failed call"),
         "body": {"error": "Tool execution failed", "tool": "<name>",
                  "payment_status": "refund_pending"}},
        {"status": 503,
         "when": ("Tool temporarily unavailable, or the gateway cannot "
                  "persist the challenge (fail-closed)"),
         "body": {"detail": "<what is unavailable>"},
         "retry": "Retry shortly"},
    ]


def build_payment_required_header(
    requirements: dict,
    resource_url: str,
    tool_description: str = "",
    output_schema: dict | None = None,
    bazaar_resource: dict | None = None,
    bazaar_extension: dict | None = None,
) -> str:
    """
    Build the PAYMENT-REQUIRED header value (base64-encoded x402 v2 JSON).
    Sent alongside the 402 response for x402-v2-aware clients.

    If `output_schema` is provided it's embedded inside the `accepts[0]`
    entry under the `outputSchema` key.

    Bazaar discovery depends on this header: x402 indexers validate a
    resource by GETting its URL and reading the live 402, looking for the
    `extensions.bazaar` block and `resource.serviceName`/`resource.tags` in
    the 402 payload. Passing `output_schema` into the settle payload alone is
    not enough; the validation crawl of the live endpoint has to see the
    extension too, or the resource stays in `processing` and never promotes
    to indexed.

      bazaar_resource  — {serviceName, tags, description} merged into `resource`.
      bazaar_extension — the {info, schema} block set under `extensions.bazaar`.
    """
    accepts_entry = dict(requirements)  # shallow copy — don't mutate caller's dict
    if output_schema is not None:
        # Every advertised outputSchema carries the documented error
        # responses (agent-ready curation requirement). Copy, don't mutate.
        if "errors" not in output_schema:
            output_schema = {**output_schema, "errors": build_error_responses()}
        accepts_entry["outputSchema"] = output_schema

    resource_block = build_resource_block(
        resource_url, tool_description, bazaar_resource,
    )

    payload = {
        "x402Version": 2,
        "error":        "Payment required",
        "resource":     resource_block,
        "accepts":     [accepts_entry],
    }
    if bazaar_extension:
        payload["extensions"] = {"bazaar": bazaar_extension}

    return base64.b64encode(json.dumps(payload).encode()).decode()


def _decode_payment_signature(header: str) -> tuple[dict | None, str]:
    """
    Decode the PAYMENT-SIGNATURE header (base64 JSON).
    Returns (payload_dict, error_message). On success error_message is "".
    """
    # Add padding if needed
    padded = header + "=" * (-len(header) % 4)
    try:
        return json.loads(base64.b64decode(padded)), ""
    except Exception as e:
        return None, f"Invalid PAYMENT-SIGNATURE encoding: {e}"


async def _tx_age_seconds(rpc_url: str, block_number) -> float | None:
    """Seconds since the block was mined, from the block's own timestamp.
    None when the block or its time cannot be read."""
    if not block_number:
        return None
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                rpc_url,
                json={"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber",
                      "params": [block_number, False]},
                headers={"Content-Type": "application/json"},
            )
        if resp.status_code != 200:
            return None
        block = resp.json().get("result") or {}
        return time.time() - int(block["timestamp"], 16)
    except Exception:
        return None


async def verify_base_tx(
    tx_hash: str,
    payer: str,
    required_amount_atomic: int,
    pay_to: str,
    rpc_url: str,
    usdc_contract: str,
    max_age_seconds: int | None = None,
    check_age: bool = True,
) -> dict:
    """
    Mode B settlement: verify an already-broadcast USDC transferWithAuthorization.

    Calls eth_getTransactionReceipt via JSON-RPC and checks that:
      - tx succeeded (status == 0x1)
      - USDC contract emitted a Transfer(from=payer, to=pay_to, value>=required)
      - the tx was mined within BASE_TX_PROOF_MAX_AGE_SECONDS (tx_too_old otherwise)

    usdc_contract is the asset the 402 asked for, and a log is only considered
    when it was emitted by that address. Any contract can emit an event with the
    Transfer topic, so without this check a worthless self-minted token settles
    a real invoice for the cost of gas. The uncertain-settle recovery scan and
    radar_settle.parse_settled_log pin the emitter the same way.

    Returns same shape as settle_base_payment():
        {"success": bool, "tx_hash": str, "payer": str, "network": str, "reason": str}

    Challenge binding: the SDK path is Mode A (sign EIP-3009, the gateway
    settles via CDP), which is bound to a specific challenge by a single-use
    authorization nonce (CDP rejects reuse on-chain) plus the signed
    paymentRequirements (amount + resource); the uncertain-settle recovery
    scan uses the same nonce. This Mode B path (a client presenting a raw
    tx_hash) is legacy: a raw ERC-20 Transfer carries no challenge
    nonce/memo, so it is bound only by (payer, pay_to, amount) plus one-time
    tx-hash consumption. While every paid tool costs the same amount to the
    same address, a payer can at most redeem one real payment for one tool
    call. If per-tool pricing diverges, route all Base payments through Mode
    A (nonce-bound) or add a per-challenge amount salt so the exact amount
    binds the transfer to the challenge.
    """
    # ERC-20 Transfer(address indexed from, address indexed to, uint256 value)
    TRANSFER_SIG = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                rpc_url,
                json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx_hash]},
                headers={"Content-Type": "application/json"},
            )
    except Exception as e:
        return {"success": False, "tx_hash": tx_hash, "payer": payer, "network": "", "reason": f"rpc_unreachable: {e}"}

    if resp.status_code != 200:
        return {"success": False, "tx_hash": tx_hash, "payer": payer, "network": "", "reason": f"rpc_http_{resp.status_code}"}

    data = resp.json()
    receipt = data.get("result")
    if receipt is None:
        return {"success": False, "tx_hash": tx_hash, "payer": payer, "network": "", "reason": "tx_not_found_or_pending"}

    if receipt.get("status") != "0x1":
        return {"success": False, "tx_hash": tx_hash, "payer": payer, "network": "", "reason": "tx_reverted"}

    # Scan logs for USDC Transfer event matching our requirements
    payer_padded   = "0x" + payer.lower().lstrip("0x").zfill(64)
    pay_to_padded  = "0x" + pay_to.lower().lstrip("0x").zfill(64)
    asset_expected = (usdc_contract or "").lower()
    if not asset_expected:
        return {"success": False, "tx_hash": tx_hash, "payer": payer, "network": "",
                "reason": "asset_not_configured"}

    for log in receipt.get("logs", []):
        # Emitter first: the topic alone says nothing about which token moved.
        if (log.get("address") or "").lower() != asset_expected:
            continue
        topics = log.get("topics", [])
        if len(topics) < 3:
            continue
        if topics[0].lower() != TRANSFER_SIG:
            continue
        if topics[1].lower() != payer_padded:
            continue
        if topics[2].lower() != pay_to_padded:
            continue
        # Decode value from data field (uint256, 32 bytes = 64 hex chars).
        # Read exactly one word: a longer data field is not a bigger uint256,
        # and reading it whole would turn padding into value.
        raw_data = log.get("data", "0x").removeprefix("0x")[:64]
        if not raw_data:
            continue
        try:
            transferred = int(raw_data.zfill(64), 16)
        except ValueError:
            continue
        if transferred < required_amount_atomic:
            return {
                "success": False, "tx_hash": tx_hash, "payer": payer, "network": "",
                "reason": f"insufficient_transfer: got {transferred}, need {required_amount_atomic}",
            }
        # Accept overpayments but flag >2x for analytics (mirrors Stellar).
        overpaid = required_amount_atomic > 0 and transferred > required_amount_atomic * 2
        if overpaid:
            logger.warning(
                f"[BASE] overpaid tx {tx_hash[:20]}...: transferred={transferred}, "
                f"required={required_amount_atomic}"
            )
        # A tx_hash proof is not tied to a challenge, so an old transfer that
        # predates the replay table would settle a new call. Only a transfer
        # mined within the window counts; an unreadable block time fails closed.
        if check_age:
            age = await _tx_age_seconds(rpc_url, receipt.get("blockNumber"))
            if max_age_seconds is None:
                from gateway.config import settings
                limit = settings.BASE_TX_PROOF_MAX_AGE_SECONDS
            else:
                limit = max_age_seconds
            if age is None:
                return {"success": False, "tx_hash": tx_hash, "payer": payer, "network": "",
                        "reason": "tx_age_unknown"}
            if age > limit:
                return {"success": False, "tx_hash": tx_hash, "payer": payer, "network": "",
                        "reason": f"tx_too_old: mined {int(age)}s ago, limit {int(limit)}s"}
        logger.info(f"[BASE] On-chain tx verified: {tx_hash[:20]}... transferred={transferred}")
        result = {"success": True, "tx_hash": tx_hash, "payer": payer, "network": "", "reason": "ok"}
        if overpaid:
            result["overpaid"] = True
        return result

    return {"success": False, "tx_hash": tx_hash, "payer": payer, "network": "", "reason": "no_matching_transfer_event"}


async def _base_rpc(client: httpx.AsyncClient, rpc_url: str, method: str, params: list):
    resp = await client.post(
        rpc_url,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={"Content-Type": "application/json"},
    )
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(f"rpc_{method}: {data['error']}")
    return data["result"]


async def send_base_refund(
    agent_address: str,
    amount_usdc: str,
    payment_id: str,
) -> dict:
    """Send USDC from the gateway's Base wallet back to the agent.

    The Base counterpart of stellar.send_refund, used by the refund worker
    for rows with network='base-*'. Requires BASE_GATEWAY_SECRET_KEY; the
    gateway pays the (sub-cent) Base gas.

    Returns:
      {"success": True,  "tx_hash": "0x...", "amount": "..."}  on success
      {"success": False, "reason": "..."}                      on failure
    """
    from gateway.config import settings

    if not settings.BASE_GATEWAY_SECRET_KEY:
        return {"success": False, "reason": "base_gateway_secret_not_configured"}

    try:
        from eth_account import Account
        account = Account.from_key(settings.BASE_GATEWAY_SECRET_KEY)

        caip2, usdc_contract = get_chain_config(settings.BASE_NETWORK)
        chain_id = int(caip2.split(":")[1])
        amount_atomic = int(usdc_to_atomic(amount_usdc))

        # ERC-20 transfer(address,uint256) calldata
        calldata = (
            bytes.fromhex("a9059cbb")
            + bytes.fromhex(agent_address.removeprefix("0x").zfill(64))
            + amount_atomic.to_bytes(32, "big")
        )

        async with httpx.AsyncClient(timeout=20.0) as client:
            nonce = int(await _base_rpc(
                client, settings.BASE_RPC_URL,
                "eth_getTransactionCount", [account.address, "latest"],
            ), 16)
            gas_price = int(await _base_rpc(
                client, settings.BASE_RPC_URL, "eth_gasPrice", [],
            ), 16)

            tx = {
                "chainId":  chain_id,
                "nonce":    nonce,
                "to":       usdc_contract,
                "value":    0,
                "data":     "0x" + calldata.hex(),
                "gas":      65_000,
                "gasPrice": gas_price,
            }
            signed = account.sign_transaction(tx)
            tx_hash = await _base_rpc(
                client, settings.BASE_RPC_URL,
                "eth_sendRawTransaction", ["0x" + signed.raw_transaction.hex()],
            )

        logger.info(
            f"[BASE-REFUND] sent {amount_usdc} USDC to {agent_address[:10]}... "
            f"payment_id={payment_id[:8]}... tx={tx_hash[:16]}..."
        )
        return {"success": True, "tx_hash": tx_hash, "amount": amount_usdc}

    except Exception as e:
        reason = f"base_refund_failed: {str(e)[:160]}"
        logger.error(f"[BASE-REFUND] FAILED payment_id={payment_id[:8]}... {reason}")
        return {"success": False, "reason": reason}


# CDP error signatures that mean "the tx may have confirmed anyway" — the
# facilitator broadcast it but gave up waiting. A settle can report
# settle_exact_node_failure while the transfer confirms seconds later,
# leaving the payer charged but unserved.
_UNCERTAIN_SETTLE_REASONS = ("settle_exact_node_failure",)
_UNCERTAIN_SETTLE_HINTS   = ("did not confirm in time", "context deadline exceeded")

# Recovery poll knobs (overridable in tests)
_RECOVER_ATTEMPTS = 5
_RECOVER_DELAY_SECS = 4.0

# USDC emits AuthorizationUsed(address indexed authorizer, bytes32 indexed
# nonce) when a transferWithAuthorization settles. Matching recovery on
# this event's nonce binds it to the exact signed authorization we sent,
# instead of "any (payer→gateway, ≥amount) transfer in the window", which
# could grab an unrelated second payment from the same payer. Computed via
# keccak so the topic can't drift from a hand-copied constant.
try:
    from eth_utils import keccak as _keccak
    _AUTH_USED_SIG = "0x" + _keccak(text="AuthorizationUsed(address,bytes32)").hex()
except Exception:   # eth_utils absent (Base extra not installed) — nonce match disabled
    _AUTH_USED_SIG = None


def _extract_auth_nonce(payload: dict | None) -> str | None:
    """Pull the EIP-3009 authorization nonce (bytes32 hex) out of an x402 v2
    payment payload, if present. Mode A payloads carry it under
    payload.authorization.nonce; tolerate a couple of shapes defensively."""
    if not isinstance(payload, dict):
        return None
    for inner in (payload.get("payload"), payload):
        if isinstance(inner, dict):
            auth = inner.get("authorization")
            if isinstance(auth, dict) and auth.get("nonce"):
                return str(auth["nonce"])
    return None


def payer_from_signature(header: str) -> str:
    """The address a PAYMENT-SIGNATURE says will pay: EIP-3009 `from` (Mode A)
    or the declared payer (Mode B). Declared, not verified — a settle binds it."""
    payload, err = _decode_payment_signature(header)
    if err or not isinstance(payload, dict):
        return ""
    if "tx_hash" in payload:
        return str(payload.get("payer") or "")
    inner = payload.get("payload")
    auth = inner.get("authorization") if isinstance(inner, dict) else None
    return str(auth.get("from") or "") if isinstance(auth, dict) else ""


# ── Is the declared payer the one who signed? ────────────────────────────────
# A session hold is taken before settlement, against the payer the payment
# names. Anyone can name any address, so the hold is only taken once the
# signature proves it: an EOA signature that recovers to `from`, or a contract
# wallet that accepts it (EIP-1271).

_EIP1271_MAGIC = "1626ba7e"


def _authorization_digest(auth: dict, requirements: dict) -> bytes | None:
    """EIP-712 digest of an EIP-3009 TransferWithAuthorization, on the domain
    of the token this gateway asked for."""
    try:
        from eth_utils import keccak, to_canonical_address

        def word(n) -> bytes:
            return int(n).to_bytes(32, "big")

        def addr(a: str) -> bytes:
            return b"\x00" * 12 + to_canonical_address(a)

        extra = requirements.get("extra") or {}
        chain_id = int(str(requirements.get("network", "")).split(":")[1])
        domain = keccak(
            keccak(text="EIP712Domain(string name,string version,uint256 chainId,"
                        "address verifyingContract)")
            + keccak(text=str(extra.get("name", "")))
            + keccak(text=str(extra.get("version", "")))
            + word(chain_id) + addr(requirements.get("asset", "")))
        nonce = bytes.fromhex(str(auth["nonce"]).removeprefix("0x")).rjust(32, b"\x00")
        struct = keccak(
            keccak(text="TransferWithAuthorization(address from,address to,uint256 value,"
                        "uint256 validAfter,uint256 validBefore,bytes32 nonce)")
            + addr(auth["from"]) + addr(auth["to"]) + word(auth["value"])
            + word(auth["validAfter"]) + word(auth["validBefore"]) + nonce)
        return keccak(b"\x19\x01" + domain + struct)
    except Exception:
        return None


async def _contract_accepts(rpc_url: str, wallet: str, digest: bytes, sig: bytes) -> bool | None:
    """EIP-1271: does the contract at `wallet` accept this signature?
    False when `wallet` has no code; None when the chain cannot be read."""
    padded = sig + b"\x00" * (-len(sig) % 32)
    data = ("0x" + _EIP1271_MAGIC + digest.hex() + (64).to_bytes(32, "big").hex()
            + len(sig).to_bytes(32, "big").hex() + padded.hex())
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            code = await _rpc_result(client, rpc_url, "eth_getCode", [wallet, "latest"])
            if not str(code).removeprefix("0x"):
                return False
            resp = await client.post(rpc_url, json={
                "jsonrpc": "2.0", "id": 1, "method": "eth_call",
                "params": [{"to": wallet, "data": data}, "latest"]})
        body = resp.json() if resp.status_code == 200 else None
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    if body.get("error"):            # the wallet reverted: not accepted
        return False
    return str(body.get("result") or "").removeprefix("0x").startswith(_EIP1271_MAGIC)


async def payer_proof(header: str, requirements: dict, rpc_url: str) -> str:
    """Whether the payer a PAYMENT-SIGNATURE names is the one who signed it.

      "proven"    — the signature is the named payer's
      "unproven"  — it is not, or the payment carries no signature at all
                    (a tx_hash proof); nothing may be held against that payer
      "unknown"   — it could not be checked (library or chain unavailable)
    """
    payload, err = _decode_payment_signature(header)
    if err or not isinstance(payload, dict):
        return "unproven"
    if "tx_hash" in payload:
        return "unproven"
    inner = payload.get("payload")
    auth = inner.get("authorization") if isinstance(inner, dict) else None
    if not isinstance(auth, dict) or not auth.get("from"):
        return "unproven"
    digest = _authorization_digest(auth, requirements)
    if digest is None:
        return "unknown"
    try:
        sig = bytes.fromhex(str(inner.get("signature") or "").removeprefix("0x"))
    except ValueError:
        return "unproven"
    if not sig:
        return "unproven"
    if len(sig) == 65:
        try:
            from eth_keys import keys
        except ImportError:
            return "unknown"
        try:
            v = sig[64] - 27 if sig[64] >= 27 else sig[64]
            signer = keys.Signature(sig[:64] + bytes([v])).recover_public_key_from_msg_hash(
                digest).to_checksum_address()
            if signer.lower() == str(auth["from"]).lower():
                return "proven"
        except Exception:
            pass
    accepted = await _contract_accepts(rpc_url, str(auth["from"]), digest, sig)
    if accepted is None:
        return "unknown"
    return "proven" if accepted else "unproven"


# The on-chain search after an uncertain settle looks back this far. A signed
# authorization is valid for 300s; the rest is margin for a slow facilitator.
_RECOVER_LOOKBACK_SECS = 600
_RECOVER_LOOKBACK_DEFAULT_BLOCKS = 3000   # 600s at 0.2s per block
_RECOVER_LOOKBACK_MAX_BLOCKS = 20000
_BLOCK_TIME_SAMPLE = 1000


def _host(url: str) -> str:
    return url.split("//", 1)[-1].split("/", 1)[0]


def _recovery_rpc_urls(rpc_url: str) -> list[str]:
    """The settle RPC first, then the configured fallbacks, without repeats."""
    from gateway.config import settings
    urls = [rpc_url, *(u.strip() for u in settings.BASE_RPC_FALLBACK_URLS.split(","))]
    return list(dict.fromkeys(u for u in urls if u))


async def _rpc_result(client: httpx.AsyncClient, url: str, method: str, params: list):
    """One JSON-RPC call. Raises on a non-200 answer or an RPC error, so a
    refused call is never read as an empty result."""
    resp = await client.post(url, json={"jsonrpc": "2.0", "id": 1,
                                        "method": method, "params": params})
    if resp.status_code != 200:
        raise RuntimeError(f"{method} http {resp.status_code}")
    data = resp.json()
    if not isinstance(data, dict) or data.get("error") or "result" not in data:
        raise RuntimeError(f"{method} rpc error: {str(data)[:120]}")
    return data["result"]


async def _lookback_blocks(client: httpx.AsyncClient, url: str, latest: int) -> int:
    """Blocks that cover _RECOVER_LOOKBACK_SECS, from the chain's measured
    block time. Block times change (Base went from 2s to 0.2s), so a fixed
    block count silently shrinks the window."""
    try:
        sample = min(_BLOCK_TIME_SAMPLE, latest)
        if sample < 1:
            return _RECOVER_LOOKBACK_DEFAULT_BLOCKS
        new = await _rpc_result(client, url, "eth_getBlockByNumber", [hex(latest), False])
        old = await _rpc_result(client, url, "eth_getBlockByNumber", [hex(latest - sample), False])
        per_block = (int(new["timestamp"], 16) - int(old["timestamp"], 16)) / sample
        if per_block <= 0:
            return _RECOVER_LOOKBACK_DEFAULT_BLOCKS
        return max(1, min(int(_RECOVER_LOOKBACK_SECS / per_block) + 1,
                          _RECOVER_LOOKBACK_MAX_BLOCKS))
    except Exception:
        return _RECOVER_LOOKBACK_DEFAULT_BLOCKS


async def _recover_uncertain_settle(
    payer: str,
    pay_to: str,
    required_amount_atomic: int,
    rpc_url: str,
    network_label: str,
    auth_nonce: str | None = None,
) -> dict | None:
    """After an uncertain CDP failure, look for the confirmed transfer on-chain.

    When the signed authorization's nonce is known, poll eth_getLogs for the
    USDC AuthorizationUsed(authorizer=payer, nonce) event. That binds
    recovery to the exact authorization we sent, so a payer's other transfer
    to the gateway in the same window can't be grabbed and consumed against
    this challenge. Falls back to the amount-only Transfer scan only when
    the nonce is unavailable (logged). Returns a success-shaped dict if found
    and successfully consumed (replay-protected), else None.
    """
    if not (payer and pay_to and rpc_url):
        return None
    caip2, usdc_contract = get_chain_config(
        "base" if network_label == "base-mainnet" else network_label
    )
    TRANSFER_SIG = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    payer_padded  = "0x" + payer.lower().removeprefix("0x").zfill(64)
    pay_to_padded = "0x" + pay_to.lower().removeprefix("0x").zfill(64)

    # Prefer the nonce-bound AuthorizationUsed filter; fall back to the broad
    # Transfer filter only if we have no nonce or can't build the topic.
    use_nonce = bool(auth_nonce and _AUTH_USED_SIG)
    if auth_nonce and not _AUTH_USED_SIG:
        logger.warning("[BASE] recovery: nonce present but keccak unavailable — "
                       "falling back to amount-only Transfer match")
    if not auth_nonce:
        logger.warning("[BASE] recovery: no authorization nonce — falling back to "
                       "amount-only Transfer match (may match an unrelated transfer)")
    if use_nonce:
        nonce_topic = auth_nonce if auth_nonce.startswith("0x") else "0x" + auth_nonce
        nonce_topic = "0x" + nonce_topic.removeprefix("0x").zfill(64)
        log_filter = {"address": usdc_contract,
                      "topics": [_AUTH_USED_SIG, payer_padded, nonce_topic]}
    else:
        log_filter = {"address": usdc_contract,
                      "topics": [TRANSFER_SIG, payer_padded, pay_to_padded]}

    async with httpx.AsyncClient(timeout=20.0) as client:
        for attempt in range(_RECOVER_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_RECOVER_DELAY_SECS)
            logs, logs_url = None, rpc_url
            # Some public RPCs refuse eth_getLogs (429); try each in turn.
            for url in _recovery_rpc_urls(rpc_url):
                try:
                    latest = int(await _rpc_result(client, url, "eth_blockNumber", []), 16)
                    lookback = await _lookback_blocks(client, url, latest)
                    logs = await _rpc_result(client, url, "eth_getLogs", [{
                        **log_filter,
                        "fromBlock": hex(max(latest - lookback, 0)),
                        "toBlock":   "latest"}])
                    logs_url = url
                    break
                except Exception as e:
                    logger.warning(f"[BASE] settle recovery RPC error on {_host(url)}: {e}")
            if logs is None:
                continue

            for log in logs:
                if use_nonce:
                    # AuthorizationUsed carries no amount; fetch the tx and
                    # verify the actual Transfer inside it matches our terms.
                    tx_hash = log.get("transactionHash", "")
                    if not tx_hash:
                        continue
                    verified = await verify_base_tx(
                        tx_hash=tx_hash, payer=payer,
                        required_amount_atomic=required_amount_atomic,
                        pay_to=pay_to, rpc_url=logs_url,
                        usdc_contract=usdc_contract,
                        # Found by the signed authorization's own nonce.
                        check_age=False,
                    )
                    if not verified.get("success"):
                        continue
                else:
                    raw = (log.get("data") or "0x").removeprefix("0x")
                    if not raw or int(raw, 16) < required_amount_atomic:
                        continue
                    tx_hash = log.get("transactionHash", "")
                # Replay-consume the recovered hash. Unlike normal Mode A
                # (where CDP's EIP-3009 nonce check prevents reuse), recovery
                # reads chain history — without this consume, re-sending the
                # same PAYMENT-SIGNATURE would re-recover the same transfer.
                # An already-consumed transfer is not ours to claim; with the
                # amount-only match another log in the window may still be.
                if tx_hash in _used_base_tx_hashes:
                    continue
                _remember_base_tx(tx_hash)
                recorded = await sb.record_tx_hash(tx_hash, network_label)
                if recorded is False:
                    continue
                if recorded is None:
                    # Fail closed: durable consume unconfirmed, so don't claim
                    # the recovered transfer. Release the in-memory hold so a
                    # later retry can re-recover it once the store is back.
                    _used_base_tx_hashes.pop(tx_hash, None)
                    return None
                logger.info(
                    f"[BASE] settle RECOVERED on-chain: {tx_hash[:20]}... "
                    f"(CDP reported failure but the transfer confirmed)"
                )
                return {
                    "success": True, "tx_hash": tx_hash, "payer": payer,
                    "network": caip2, "reason": "ok_recovered",
                }
    return None


async def settle_base_payment(
    payment_signature_header: str,
    payment_requirements: dict,
    rpc_url: str = "",
    bazaar_resource: dict | None = None,
    bazaar_extension: dict | None = None,
) -> dict:
    """
    Verify and settle a Base/EVM payment.

    Auto-detects settlement mode from PAYMENT-SIGNATURE content:
      - Mode B (direct): payload has "tx_hash" → verify on-chain via JSON-RPC
      - Mode A (CDP):    payload has "payload"  → call CDP /settle

    Returns:
        {
          "success": bool,
          "tx_hash": str,   # EVM transaction hash (0x...)
          "payer":   str,   # EVM address of payer
          "network": str,   # CAIP-2 network identifier
          "reason":  str,   # "ok" on success, error code on failure
        }
    """
    payload, err = _decode_payment_signature(payment_signature_header)
    if err:
        return {"success": False, "tx_hash": "", "payer": "", "network": "", "reason": err}

    # ── Mode B: direct on-chain tx ────────────────────────────────────────────
    if "tx_hash" in payload:
        tx_hash = payload.get("tx_hash", "")
        payer   = payload.get("payer", "")
        if not tx_hash or not payer:
            return {"success": False, "tx_hash": "", "payer": "", "network": "", "reason": "tx_hash_or_payer_missing"}

        # Replay check — Supabase primary, in-memory fallback.
        # Composite PK (tx_hash, network) means the same hash
        # on base-mainnet vs base-sepolia is treated as independent;
        # _used_base_tx_hashes has no network discriminator, so the
        # in-memory fallback is slightly less precise but only matters
        # if Supabase is unreachable and we're switching networks
        # mid-flight, which doesn't happen in practice.
        caip2 = payment_requirements.get("network", "")
        network_label = _network_label(caip2)
        is_replay = False
        if sb.sb_enabled():
            is_replay = await sb.is_tx_hash_consumed(tx_hash, network_label)
        if not is_replay and tx_hash in _used_base_tx_hashes:
            is_replay = True
        if is_replay:
            return {"success": False, "tx_hash": tx_hash, "payer": payer, "network": "", "reason": "replay_attack"}

        result = await verify_base_tx(
            tx_hash              = tx_hash,
            payer                = payer,
            required_amount_atomic = int(payment_requirements.get("amount", "0")),
            pay_to               = payment_requirements.get("payTo", ""),
            rpc_url              = rpc_url,
            usdc_contract        = payment_requirements.get("asset", ""),
        )
        if result["success"]:
            # Atomic consume: closes the TOCTOU on the replay pre-check.
            # The is_replay check above is a fast pre-check, but verify_base_tx
            # does JSON-RPC I/O with await boundaries — two concurrent retries
            # with the same tx_hash can both pass it and both settle. Serialize
            # the claim here, before declaring success:
            #   1. In-memory check-and-add with no await between is atomic
            #      within this worker's event loop.
            #   2. record_tx_hash() is an insert into a composite-PK table and
            #      returns False on a 409 — another worker/pod already consumed
            #      this hash. It is awaited so the 409 gates the result.
            if tx_hash in _used_base_tx_hashes:
                return {"success": False, "tx_hash": tx_hash, "payer": payer,
                        "network": payment_requirements.get("network", ""),
                        "reason": "replay_attack"}
            _remember_base_tx(tx_hash)
            recorded = await sb.record_tx_hash(tx_hash, network_label)
            if recorded is False:
                return {"success": False, "tx_hash": tx_hash, "payer": payer,
                        "network": payment_requirements.get("network", ""),
                        "reason": "replay_attack"}
            if recorded is None:
                # Fail closed: durable consume unconfirmed (Supabase blip /
                # broken table). The in-memory set dies on restart, so
                # settling here would make pre-restart payments replayable.
                # Reject retryably (not "replay_attack") and release the
                # in-memory hold so the same proof works once the store is back.
                _used_base_tx_hashes.pop(tx_hash, None)
                return {"success": False, "tx_hash": tx_hash, "payer": payer,
                        "network": payment_requirements.get("network", ""),
                        "reason": ("replay_check_unavailable: durable replay "
                                   "store unreachable — retry the same proof")}
        # Inject CAIP-2 network from requirements so callers don't see ""
        result["network"] = payment_requirements.get("network", "")
        return result

    # ── Mode A: CDP Facilitator ───────────────────────────────────────────────
    # Call https://api.cdp.coinbase.com/platform/v2/x402/settle.
    # The CDP facilitator submits the EIP-3009 signed tx on-chain and returns
    # the tx hash. Bazaar reads paymentRequirements.resource on settlement and
    # auto-indexes that URL — this is what makes AgentPay discoverable on Bazaar.
    #
    # Auth: CDP requires a signed JWT. Ed25519 keys (portal.cdp.coinbase.com)
    # use EdDSA; EC keys (cloud.coinbase.com) use ES256. Auto-detected.
    # Set CDP_KEY_ID + CDP_KEY_SECRET in Railway env vars to enable.
    from gateway.config import settings as _settings
    cdp_headers: dict[str, str] = {"Content-Type": "application/json"}
    if _settings.CDP_KEY_ID and _settings.CDP_KEY_SECRET:
        settle_uri = f"POST {CDP_FACILITATOR_URL.removeprefix('https://')}/settle"
        try:
            token = _build_cdp_jwt(_settings.CDP_KEY_ID, _settings.CDP_KEY_SECRET, settle_uri)
            cdp_headers["Authorization"] = f"Bearer {token}"
            logger.info(f"[BASE] CDP JWT built for key {_settings.CDP_KEY_ID[:8]}...")
        except Exception as e:
            logger.warning(f"[BASE] CDP JWT build failed: {e} — proceeding unauthenticated")

    # ── Inject AgentPay's canonical Bazaar indexing metadata ──────────────────
    # Bazaar indexes the resource from paymentPayload.resource + .extensions.bazaar
    # at settle time. We set these server-side (authoritatively, overriding
    # whatever the client sent for our own resource) so every session_create
    # settlement triggers discovery indexing — not just clients that happen to
    # include the extension. resource carries serviceName + tags; extensions.bazaar
    # carries the input/output schema Bazaar needs to rank the listing.
    if bazaar_resource is not None:
        payload["resource"] = bazaar_resource
    if bazaar_extension is not None:
        payload.setdefault("extensions", {})["bazaar"] = bazaar_extension

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{CDP_FACILITATOR_URL}/settle",
                json={
                    "x402Version":        2,
                    "paymentPayload":     payload,
                    "paymentRequirements": payment_requirements,
                },
                headers=cdp_headers,
            )
    except Exception as e:
        return {"success": False, "tx_hash": "", "payer": "", "network": "", "reason": f"Facilitator unreachable: {e}"}

    # Log Bazaar extension response so we can confirm indexing was accepted
    ext_resp = resp.headers.get("extension-responses") or resp.headers.get("EXTENSION-RESPONSES")
    if ext_resp:
        import base64 as _b64, json as _json
        try:
            decoded = _json.loads(_b64.b64decode(ext_resp + "=" * (-len(ext_resp) % 4)))
            logger.info(f"[BASE] Bazaar extension response: {decoded}")
        except Exception:
            logger.info(f"[BASE] EXTENSION-RESPONSES header: {ext_resp[:200]}")

    if resp.status_code != 200:
        logger.warning(f"[BASE] Facilitator HTTP {resp.status_code}: {resp.text[:200]}")
        # Uncertain failure: CDP may have broadcast the tx and timed out
        # waiting — verify on-chain before charging the agent with nothing.
        err_reason, err_msg, err_payer = "", "", ""
        try:
            err = resp.json()
            err_reason = err.get("errorReason", "") or ""
            err_msg    = err.get("errorMessage", "") or ""
            err_payer  = err.get("payer", "") or ""
        except Exception:
            pass
        if err_reason in _UNCERTAIN_SETTLE_REASONS or any(
            h in err_msg for h in _UNCERTAIN_SETTLE_HINTS
        ):
            caip2 = payment_requirements.get("network", "")
            recovered = await _recover_uncertain_settle(
                payer=err_payer,
                pay_to=payment_requirements.get("payTo", ""),
                required_amount_atomic=int(payment_requirements.get("amount", "0") or 0),
                rpc_url=rpc_url or "https://mainnet.base.org",
                network_label=_network_label(caip2),
                # Bind recovery to this exact signed authorization.
                auth_nonce=_extract_auth_nonce(payload),
            )
            if recovered:
                return recovered
        return {
            "success": False,
            "tx_hash": "",
            "payer":   "",
            "network": "",
            "reason":  f"facilitator_http_{resp.status_code}",
        }

    data = resp.json()
    logger.info(f"[BASE] Settle response: success={data.get('success')} tx={data.get('transaction','')[:20]}...")

    if data.get("success"):
        # Schema-validate the CDP response before trusting it. CDP can return
        # {"success": True} with missing or malformed transaction/payer/network
        # fields; propagating empty values would produce receipts whose
        # on-chain proof is unrecoverable.
        tx      = data.get("transaction", "")
        payer   = data.get("payer", "")
        network = data.get("network", "")

        # EVM tx hash: 0x-prefixed, 66-char (0x + 64 hex)
        if not (isinstance(tx, str) and tx.startswith("0x") and len(tx) == 66):
            logger.warning(f"[BASE] CDP success=true but malformed transaction: {tx!r}")
            return {
                "success": False, "tx_hash": tx, "payer": payer, "network": network,
                "reason": "cdp_malformed_transaction",
            }
        # EVM address: 0x-prefixed, 42-char (0x + 40 hex)
        if not (isinstance(payer, str) and payer.startswith("0x") and len(payer) == 42):
            logger.warning(f"[BASE] CDP success=true but malformed payer: {payer!r}")
            return {
                "success": False, "tx_hash": tx, "payer": payer, "network": network,
                "reason": "cdp_malformed_payer",
            }
        # CAIP-2 network identifier (e.g. "eip155:8453") — required, non-empty
        if not (isinstance(network, str) and network):
            logger.warning(f"[BASE] CDP success=true but missing network field")
            return {
                "success": False, "tx_hash": tx, "payer": payer, "network": "",
                "reason": "cdp_missing_network",
            }

        # Consume the settled hash, exactly as Mode B and the recovery scan do.
        # CDP's single-use authorization nonce stops the *authorization* being
        # replayed, but it leaves the resulting on-chain Transfer unconsumed —
        # and that transfer is public, so anyone reading the gateway's inbound
        # USDC history could present it as a Mode B proof (which is bound only
        # by payer/pay_to/amount plus this consume) and be served for free.
        if tx in _used_base_tx_hashes:
            return {"success": False, "tx_hash": tx, "payer": payer,
                    "network": network, "reason": "replay_attack"}
        _remember_base_tx(tx)
        recorded = await sb.record_tx_hash(tx, _network_label(network))
        if recorded is False:
            return {"success": False, "tx_hash": tx, "payer": payer,
                    "network": network, "reason": "replay_attack"}
        if recorded is None:
            # Fail closed, same as Mode B: the in-memory set dies on restart,
            # so an unconfirmed durable consume would make this settlement
            # replayable. Release the hold so the retry works once the store
            # is back. The authorization itself is spent either way, so this
            # rejection is retryable, not a replay accusation.
            _used_base_tx_hashes.pop(tx, None)
            return {"success": False, "tx_hash": tx, "payer": payer,
                    "network": network,
                    "reason": ("replay_check_unavailable: durable replay "
                               "store unreachable — retry the same proof")}

        return {
            "success": True,
            "tx_hash": tx, "payer": payer, "network": network,
            "reason":  "ok",
        }

    # Same uncertainty check for 200 + success:false responses.
    if data.get("errorReason", "") in _UNCERTAIN_SETTLE_REASONS or any(
        h in (data.get("errorMessage", "") or "") for h in _UNCERTAIN_SETTLE_HINTS
    ):
        caip2 = payment_requirements.get("network", "")
        recovered = await _recover_uncertain_settle(
            payer=data.get("payer", ""),
            pay_to=payment_requirements.get("payTo", ""),
            required_amount_atomic=int(payment_requirements.get("amount", "0") or 0),
            rpc_url=rpc_url or "https://mainnet.base.org",
            network_label=_network_label(caip2),
            # Bind recovery to this exact signed authorization, mirroring the
            # non-200 recovery call site above. Without the nonce this path
            # falls back to the broad amount-only Transfer filter, which can
            # bind an unrelated same-payer transfer (double-charge).
            auth_nonce=_extract_auth_nonce(payload),
        )
        if recovered:
            return recovered

    return {
        "success": False,
        "tx_hash": data.get("transaction", ""),
        "payer":   data.get("payer", ""),
        "network": data.get("network", ""),
        "reason":  data.get("errorReason", "settle_failed"),
    }
