"""
routes/session.py — Session creation endpoint.

  POST /v1/session/create — Register a budget-capped agent session.
                            Priced at $0.01 USDC via x402 (Base = standard
                            x402 `exact`; Stellar = standard x402 `exact`
                            via the facilitator, or classic payment + memo
                            via the AgentPay SDK).
                            Returns session_id + budget config.
                            Indexed on Base Bazaar via CDP Facilitator.

This is AgentPay's "Session as a product" endpoint — agents pay once to open a
session, then call any tool within their max_spend budget cap. The endpoint is
priced so it gets settled through the CDP x402 Facilitator, which triggers
Bazaar auto-indexing. Agents that discover AgentPay on Bazaar will see
`/v1/session/create` as the entry point.
"""

import asyncio
import uuid
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import registry
from gateway import base as base_pay
from gateway import stellar_x402
from gateway._limiter import client_ip, limiter
from gateway import payment_response
from gateway.config import GATEWAY_URL, settings
from gateway.services import paid_inputs
from gateway.services import probe_rollup
from gateway.services import sessions
from gateway.services.supabase import (
    correlate_pending_challenge,
    insert_pending_payment_log,
    sb_enabled,
    update_payment_log_state,
)
from gateway.x402 import (
    build_402_headers,
    issue_payment_challenge,
    parse_payment_header,
    verify_and_fulfill,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# ── Constants ─────────────────────────────────────────────────────────────────

SESSION_PRICE_USDC  = "0.01"
SESSION_TOOL_NAME   = "session_create"
SESSION_RESOURCE_URL = f"{GATEWAY_URL}/v1/session/create"

_SESSION_DESCRIPTION = (
    "A stateful, multi-chain spending session for AI agents. One session "
    "enforces a hard USDC budget cap across every tool call, with a "
    "verifiable receipt and running ledger for each payment — not a "
    "one-shot budget check, but persistent spend governance with a full "
    "audit trail. USDC settles on Base (standard x402) or Stellar (via the "
    "AgentPay SDK). Costs $0.01 USDC once; "
    "returns a session_id and budget config. Enforce the cap client-side "
    "with the AgentPay SDK (from agentpay import Session)."
)

_SESSION_OUTPUT_SCHEMA = {
    "input": {
        "type": "object",
        "properties": {
            "agent_address": {"type": "string", "description": "Paying agent's wallet address"},
            "max_spend":     {"type": "string", "description": "Budget cap in USDC, e.g. '0.10'. Optional: 0.10 when omitted"},
            "label":         {"type": "string", "description": "Optional session label"},
        },
    },
    "output": {
        "session_id":    "uuid",
        "max_spend":     "0.10",
        "agent_address": "G...",
        "gateway_url":   "https://agentpay.tools",
        "created_at":    "2026-05-27T00:00:00Z",
        "tools_endpoint": "https://agentpay.tools/tools",
        "receipt": {
            "tx_hash":     "0x...",
            "network":     "base",
            "amount_usdc": "0.01",
        },
    },
}


# ── Bazaar indexing metadata (injected server-side into every CDP settle) ─────
# Bazaar reads paymentPayload.resource + .extensions.bazaar at settle time to
# auto-index this resource in discovery. We set these on the gateway so indexing
# fires on every session_create payment, not just clients that include them.
# serviceName <= 32 chars; tags <= 5 entries, each <= 32 chars.
_SESSION_BAZAAR_RESOURCE = {
    "url":         SESSION_RESOURCE_URL,
    "description": "A stateful, multi-chain spending session for AI agents. One session enforces a hard USDC budget cap across every tool call, with a verifiable receipt and running ledger for each payment — not a one-shot budget check, but persistent spend governance with a full audit trail. The gateway enforces the cap for the paying wallet on Stacks and Base. USDC on Base (standard x402) or Stellar (via the AgentPay SDK); sBTC on Stacks (any Stacks x402 client).",
    "mimeType":    "application/json",
    "serviceName": "AgentPay Spend Cap & Receipts",
    # ≤5 tags, ≤32 chars each — own the governance category, not the data-API
    # commodity. Bazaar matches exact tags, so plain words ("budget",
    # "receipts", "session") catch real queries the hyphenated compounds miss.
    "tags":        ["budget", "receipts", "session", "spend-control", "agent-commerce"],
}

_SESSION_BAZAAR_EXTENSION = {
    # Top-level description mirrors indexed resources (their bazaar block is
    # {description, info, schema}); also carried on resource.description.
    "description": "A stateful, multi-chain spending session for AI agents: a hard USDC budget cap across every tool call, with a verifiable receipt and running ledger per payment. Not a one-shot budget check — persistent spend governance with a full audit trail. The gateway enforces the cap for the paying wallet on Stacks and Base. USDC on Base (standard x402) or Stellar (via the AgentPay SDK); sBTC on Stacks (any Stacks x402 client).",
    "info": {
        "input": {
            "type":     "http",
            "method":   "POST",
            "bodyType": "json",
            "body": {
                "agent_address": "0x0000000000000000000000000000000000000000",
                "max_spend":     "0.10",
                "label":         "session",
            },
        },
        "output": {
            "type": "json",
            "example": {
                "session_id":     "f47ac10b-58cc-4372-a567-0e02b2c3d479",
                "max_spend":      "0.10",
                "gateway_url":    GATEWAY_URL,
                "tools_endpoint": f"{GATEWAY_URL}/tools",
                "created_at":     "2026-05-29T00:00:00Z",
                "receipt": {
                    "tx_hash":     "0xee85d8dd374b5d1cb40bfa441086af557d356acc2bb4d5819f56331fce42adee",
                    "network":     "eip155:8453",
                    "amount_usdc": "0.01",
                },
            },
        },
    },
    "schema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "input": {
                "type": "object",
                "required": ["type", "method", "body"],
                "properties": {
                    "type":     {"type": "string"},
                    "method":   {"type": "string"},
                    "bodyType": {"type": "string"},
                    "body": {
                        "type": "object",
                        "required": ["agent_address"],
                        "properties": {
                            "agent_address": {"type": "string", "description": "Paying agent's EVM wallet address"},
                            "max_spend":     {"type": "string", "description": "Hard budget cap in USDC, e.g. '0.10'. Optional: 0.10 when omitted"},
                            "label":         {"type": "string", "description": "Optional human-readable session label"},
                        },
                    },
                },
            },
        },
    },
}

# Documented error responses — same shared catalogue as the tools map
# (gateway.base.build_error_responses), carried on the live 402's
# extensions.bazaar and the settle payload.
_SESSION_BAZAAR_EXTENSION["info"]["errors"] = base_pay.build_error_responses()


# ── Request model ─────────────────────────────────────────────────────────────

class SessionCreateRequest(BaseModel):
    agent_address: Optional[str] = None
    max_spend: Optional[str] = None   # hard cap; 0.10 when omitted
    label: Optional[str] = None  # Optional human label for this session
    ttl_seconds: Optional[int] = None  # server-side cap lifetime (bounded)


# ── 402 challenge builder (shared by POST no-payment branch + GET probe) ──────

def _decoded_signature(header: str) -> dict:
    payload, _ = base_pay._decode_payment_signature(header)
    return payload if isinstance(payload, dict) else {}


def _is_stellar_standard(header: str) -> bool:
    return stellar_x402.is_standard_payload(_decoded_signature(header))


def _session_402_payload(challenge) -> tuple[dict, dict]:
    """
    Build the (content, headers) for a session_create 402 challenge.

    Pure — no DB writes. Used both by the POST no-payment branch (which also
    persists a pending row) and by the GET discovery probe (which does not).
    Advertises the Base option + PAYMENT-REQUIRED header whenever Base is
    configured, so x402 indexers (Bazaar) can validate the resource on a plain
    GET the same way they would on a POST.
    """
    resource_url = SESSION_RESOURCE_URL
    base_option = None
    payment_required_header = None
    accepts_entry = None
    if settings.BASE_GATEWAY_ADDRESS:
        base_req = base_pay.build_payment_requirements(
            amount_usdc=SESSION_PRICE_USDC,
            pay_to=settings.BASE_GATEWAY_ADDRESS,
            resource_url=resource_url,
            network=settings.BASE_NETWORK,
            description=_SESSION_BAZAAR_RESOURCE["description"],
        )
        base_option = {
            "scheme":            base_req["scheme"],
            "network":           base_req["network"],
            "amount_atomic":     base_req["amount"],
            "amount_usdc":       SESSION_PRICE_USDC,
            "asset":             base_req["asset"],
            "pay_to":            settings.BASE_GATEWAY_ADDRESS,
            "maxTimeoutSeconds": base_req["maxTimeoutSeconds"],
            "instructions": (
                "Sign an EIP-3009 transferWithAuthorization for the amount above, "
                "encode as base64 JSON PaymentPayload, and retry with header "
                "PAYMENT-SIGNATURE: <base64_payload>"
            ),
        }
        payment_required_header = base_pay.build_payment_required_header(
            requirements=base_req,
            resource_url=resource_url,
            tool_description=_SESSION_DESCRIPTION,
            output_schema=_SESSION_OUTPUT_SCHEMA,
            # Expose the Bazaar extension + serviceName/tags on the live 402 so
            # discovery crawlers can validate the resource; settle-only metadata
            # leaves a listing stuck in 'processing'.
            bazaar_resource=_SESSION_BAZAAR_RESOURCE,
            bazaar_extension=_SESSION_BAZAAR_EXTENSION,
        )
        accepts_entry = base_pay.build_accepts_entry(
            requirements=base_req,
            resource_url=resource_url,
            description=_SESSION_DESCRIPTION,
        )

    # Standard Stellar entry after Base (index 0 is what Bazaar reads).
    stellar_entries = []
    if stellar_x402.configured():
        from gateway.routes.tools import _append_accepts_to_header
        stellar_entries.append(base_pay.build_accepts_entry(
            requirements=stellar_x402.payment_requirements(
                SESSION_PRICE_USDC, resource_url, _SESSION_DESCRIPTION),
            resource_url=resource_url,
            description=_SESSION_DESCRIPTION,
        ))
        payment_required_header = _append_accepts_to_header(
            payment_required_header, stellar_entries[0], resource_url, _SESSION_DESCRIPTION,
        )

    headers = build_402_headers(challenge)
    if payment_required_header:
        headers["PAYMENT-REQUIRED"] = payment_required_header

    # Classic payment + memo for the AgentPay SDK and manual payers; standard
    # @x402/stellar clients take the stellar:* accepts entry instead.
    stellar_option = {
        "scheme":      "agentpay-classic-memo",
        "payment_id":  challenge.payment_id,
        "amount_usdc": challenge.amount_usdc,
        "pay_to":      challenge.gateway_address,
        "network":     settings.STELLAR_NETWORK,
        "asset":       "USDC",
        "header":      f"X-Payment: tx_hash=<hash>,from=<addr>,id={challenge.payment_id}",
        "note": (
            "Classic Stellar payment + text memo (payment_id), verified via "
            "Horizon, for the AgentPay SDK (pip install agentpay-x402) or a "
            "manual payment. Standard @x402/stellar clients use the exact "
            "entry in accepts[] instead."
        ),
    }
    stellar_instructions = (
        f"[Stellar] Send {challenge.amount_usdc} USDC to {challenge.gateway_address} "
        f"on Stellar {settings.STELLAR_NETWORK} with memo: {challenge.payment_id}. "
        f"Retry with X-Payment: tx_hash=<hash>,from=<addr>,id={challenge.payment_id}."
    )

    content = {
        "error":       "Payment required",
        "x402Version": 2,
        # Resource-info block mirrored into the body: trust validators parse
        # the body, not the base64 header, and score a header-only envelope as
        # missing resource info. Shared builder with the header; present even
        # when Base isn't configured.
        "resource":    base_pay.build_resource_block(
            resource_url, _SESSION_DESCRIPTION, _SESSION_BAZAAR_RESOURCE,
        ),
        # Standard x402 accepts[] in the body (not just the PAYMENT-REQUIRED
        # header) so generic payers find the Base path.
        "accepts":     ([accepts_entry] if accepts_entry else []) + stellar_entries,
        # extensions.bazaar mirrored for body/header parity (additive).
        "extensions":  {"bazaar": _SESSION_BAZAAR_EXTENSION},
    }

    if base_option:
        # ── Lead with Base (canonical paid chain; CDP/Bazaar-native). ──────────
        # Generic x402 clients read the top-level network/pay_to/instructions as
        # the default offer, so those must advertise Base to match the
        # PAYMENT-REQUIRED header and the "Base is the canonical paid chain"
        # strategy. Stellar stays available as the secondary payment_option.
        # `payment_id` is still surfaced at top level for backward-compat clients
        # that key off it (Stellar memo).
        content.update({
            "network":      base_option["network"],
            "pay_to":       base_option["pay_to"],
            "asset":        base_option["asset"],
            "amount_usdc":  base_option["amount_usdc"],
            "instructions": base_option["instructions"],
            "payment_id":   challenge.payment_id,
            # ── Structured multi-chain options (Base first) ───────────────────
            "payment_options": {
                "base":    base_option,
                "stellar": stellar_option,
            },
        })
    else:
        # ── No Base configured → fall back to leading with Stellar. ────────────
        content.update({
            "payment_id":   challenge.payment_id,
            "amount_usdc":  challenge.amount_usdc,
            "pay_to":       challenge.gateway_address,
            "asset":        "USDC",
            "network":      settings.STELLAR_NETWORK,
            "instructions": stellar_instructions,
            "payment_options": {
                "stellar": stellar_option,
            },
        })
    return content, headers


# ── Discovery probe: GET returns the 402 challenge (no DB row) ────────────────
# x402 indexers (Bazaar) validate a resource by GETting its URL and expecting a
# 402 with payment requirements. The paid flow is POST-only, so without this a
# crawler GET would hit 405 and the listing could never be validated (stuck in
# 'processing'). This handler advertises the same challenge for discovery
# without persisting a pending payment row.
@router.api_route("/v1/session/create", methods=["GET", "HEAD"])
@limiter.limit("60/minute")
async def session_create_probe(request: Request):
    challenge = issue_payment_challenge(
        tool_name=SESSION_TOOL_NAME,
        price_usdc=SESSION_PRICE_USDC,
        developer_address=settings.GATEWAY_PUBLIC_KEY,
        request_data={"max_spend": "0.10"},
        persist=False,   # a crawler never comes back to pay
    )
    # Count the probe in the rollup (parity with the tools route).
    probe_rollup.record_402(
        tool_name=SESSION_TOOL_NAME,
        user_agent=request.headers.get("user-agent"),
        kind="probe_get",
    )
    content, headers = _session_402_payload(challenge)
    # FastAPI does not auto-answer HEAD for GET routes, and a 405 on HEAD reads
    # to an external prober as "does not return 402". HEAD mirrors the GET
    # probe: same 402 status + headers (incl. PAYMENT-REQUIRED with the bazaar
    # extension), empty body per HEAD semantics.
    if request.method == "HEAD":
        return Response(status_code=402, headers=headers)
    return JSONResponse(status_code=402, content=content, headers=headers)


# ── Route ─────────────────────────────────────────────────────────────────────

@router.post(
    "/v1/session/create",
    # Body is read manually inside the handler — keep the schema
    # visible in OpenAPI/docs since FastAPI can no longer infer it.
    openapi_extra={"requestBody": {
        "required": False,
        "content": {"application/json": {
            "schema": SessionCreateRequest.model_json_schema()}},
    }},
)
@limiter.limit("30/minute")
async def create_session(
    request: Request,
    x_payment: Optional[str] = Header(None),
    x_agent_address: Optional[str] = Header(None),
    payment_signature: Optional[str] = Header(None),   # x402 v2 Base/EVM
):
    """
    Open a budget-capped agent session for $0.01 USDC.

    Supports two payment paths:
      Stellar — X-Payment: tx_hash=<hash>,from=<addr>,id=<payment_id>
      Base    — PAYMENT-SIGNATURE: <base64(PaymentPayload JSON)>

    On verified payment returns:
      session_id       — unique UUID for this session
      max_spend        — budget cap from request body
      agent_address    — paying agent's address
      gateway_url      — root of agentpay.tools
      tools_endpoint   — where to call tools
      created_at       — ISO 8601 timestamp
      receipt          — tx_hash + network + amount
    """
    resource_url  = SESSION_RESOURCE_URL

    # Standards-pure x402 clients (Coinbase for Agents, x402 SDKs) send the
    # v2 payload in X-PAYMENT alone; route it to the Base path instead of
    # the legacy Stellar parser.
    from gateway.routes.tools import (normalize_payment_headers,
                                      parse_body_after_payment_gate)
    x_payment, payment_signature = normalize_payment_headers(x_payment, payment_signature)

    # Parse the body after the payment-gate decision. Unpaid → lenient (any
    # body shape still gets the 402 below); paid → strict 422 before
    # settlement so a malformed paid call never burns the payment.
    unpaid = not x_payment and not payment_signature
    body, body_err = await parse_body_after_payment_gate(
        request, SessionCreateRequest, strict=not unpaid,
    )
    if body_err is not None:
        return body_err

    agent_address = x_agent_address or body.agent_address

    # ── Step 1: No payment → 402 ──────────────────────────────────────────────
    if unpaid:
        agent_short = (agent_address or "unknown")[:8]
        logger.info(f"[SESSION] agent={agent_short}... status=402_challenge")

        challenge = issue_payment_challenge(
            tool_name=SESSION_TOOL_NAME,
            price_usdc=SESSION_PRICE_USDC,
            developer_address=settings.GATEWAY_PUBLIC_KEY,
            request_data={"max_spend": body.max_spend or paid_inputs.DEFAULT_SESSION_CAP},
            # Durable mirror only for an identified payer (same rule as the
            # tools route); monitors POST anonymously.
            persist=bool(agent_address),
        )

        # No pre-402 payment_logs INSERT — same as the tools route. The row is
        # created at settle time instead (state='verified' below, or 'rejected'
        # via _record_rejected_attempt), so payment_logs only contains real
        # payment attempts; unpaid 402 volume (monitors/scanners) is counted in
        # the probe rollup. This also keeps the awaited Supabase write, and a
        # 503 on a Supabase blip, off the 402 path.
        probe_rollup.record_402(
            tool_name=SESSION_TOOL_NAME,
            user_agent=request.headers.get("user-agent"),
            kind="paid_402",
        )

        # Build the 402 challenge body + headers (Base option + PAYMENT-REQUIRED
        # included for Bazaar CDP Facilitator indexing).
        content, headers = _session_402_payload(challenge)
        content.update(paid_inputs.hint(
            SESSION_TOOL_NAME, {"max_spend": body.max_spend}))
        return JSONResponse(status_code=402, content=content, headers=headers)

    # No cap sent: open the session at the default and say so in the response.
    cap_defaulted = not str(body.max_spend or "").strip()
    if cap_defaulted:
        body.max_spend = paid_inputs.DEFAULT_SESSION_CAP

    # ── Step 2a: Stellar payment ───────────────────────────────────────────────
    if x_payment:
        if not agent_address:
            raise HTTPException(
                status_code=400,
                detail="agent_address required (body field or X-Agent-Address header)",
            )

        agent_short = (agent_address or "unknown")[:8]
        logger.info(f"[SESSION] agent={agent_short}... verifying Stellar X-Payment")
        auth = await verify_and_fulfill(
            payment_header=x_payment, agent_address=agent_address,
            expected_tools=(SESSION_TOOL_NAME,),
            expected_price_usdc=SESSION_PRICE_USDC,
        )

        if not auth["authorized"]:
            parsed = parse_payment_header(x_payment) or {}
            rejected_pid = parsed.get("id")
            if rejected_pid:
                # No pending row to PATCH — the shared helper updates a legacy
                # row when one exists and otherwise INSERTs a complete
                # 'rejected' row, skipping scanner noise (unknown payment_id /
                # unparseable header).
                from gateway.routes.tools import _record_rejected_attempt
                await _record_rejected_attempt(
                    rejected_pid, auth["reason"],
                    tool_name=SESSION_TOOL_NAME,
                    network=f"stellar-{settings.STELLAR_NETWORK}",
                    amount_usdc=SESSION_PRICE_USDC,
                    agent_address=agent_address,
                )
            return JSONResponse(
                status_code=402,
                content={"error": "Payment verification failed", "reason": auth["reason"]},
            )
        logger.info(f"[SESSION] agent={agent_short}... stellar OK tx={auth.get('tx_hash','')[:16]}")

        # No 'verified' PATCH here — no pending row exists; the state='verified'
        # row is INSERTed below (Step 3) for every settle, Stellar included.

    # ── Step 2b: standard Stellar payment ─────────────────────────────────────
    elif payment_signature and _is_stellar_standard(payment_signature):
        from gateway.routes.tools import _settle_stellar_standard_path
        logger.info("[SESSION] verifying standard Stellar PAYMENT-SIGNATURE")
        auth = await _settle_stellar_standard_path(
            registry.get_tool(SESSION_TOOL_NAME), SESSION_TOOL_NAME,
            _decoded_signature(payment_signature), resource_url)
        if isinstance(auth, JSONResponse):
            return auth
        agent_address = auth["payer"] or agent_address
        logger.info(f"[SESSION] stellar OK payer={auth['payer'][:8]}... tx={auth['tx_hash'][:16]}")

    # ── Step 2c: Base/EVM payment ─────────────────────────────────────────────
    elif payment_signature:
        if not settings.BASE_GATEWAY_ADDRESS:
            raise HTTPException(status_code=503, detail="Base payment not configured on this gateway")

        base_req = base_pay.build_payment_requirements(
            amount_usdc=SESSION_PRICE_USDC,
            pay_to=settings.BASE_GATEWAY_ADDRESS,
            resource_url=resource_url,
            network=settings.BASE_NETWORK,
            description=_SESSION_BAZAAR_RESOURCE["description"],
        )
        logger.info("[SESSION] verifying Base PAYMENT-SIGNATURE")
        declared_payer = base_pay.payer_from_signature(payment_signature)
        # The duplicate check marks a create in flight for this wallet, so it
        # only runs for a payer the signature proves.
        proof = (await base_pay.payer_proof(payment_signature, base_req, settings.BASE_RPC_URL)
                 if sessions.enabled() and declared_payer else "unknown")
        if proof != "unproven":
            dup = await sessions.refuse_duplicate_create(declared_payer)
            if dup is not None:
                return JSONResponse(status_code=402, content=dup)
        try:
            result = await base_pay.settle_base_payment(
                payment_signature, base_req, rpc_url=settings.BASE_RPC_URL,
                bazaar_resource=_SESSION_BAZAAR_RESOURCE,
                bazaar_extension=_SESSION_BAZAAR_EXTENSION,
            )
        except BaseException:
            if proof != "unproven":
                sessions.abandon_create(declared_payer)
            raise

        if not result["success"]:
            if proof != "unproven":
                sessions.abandon_create(declared_payer)
            status = "REPLAY_ATTACK" if result["reason"] == "replay_attack" else "FAILED"
            logger.info(f"[SESSION] base status={status} reason={result['reason']}")
            return JSONResponse(
                status_code=402,
                content={"error": "Base payment settlement failed", "reason": result["reason"]},
            )
        logger.info(f"[SESSION] base OK payer={result['payer'][:8]}... tx={result['tx_hash'][:16]}")
        auth = {
            "authorized": True,
            "tx_hash":    result["tx_hash"],
            "payer":      result["payer"],
            "network":    result["network"],
        }
        # The settle result's payer is verified (Mode A: CDP-attested EIP-3009
        # signer; Mode B: bound to the Transfer log's from-topic). The body/
        # header-declared agent_address is not — buyers often copy-paste a
        # docs-example address into the request body. Verified payer wins;
        # declared is the fallback.
        agent_address = result["payer"] or agent_address

    # ── Step 3: Payment verified → create session ─────────────────────────────
    if x_payment:
        parsed      = parse_payment_header(x_payment) or {}
        payment_id  = parsed.get("id") or auth.get("tx_hash", "")
        is_base     = False
    else:
        payment_id  = auth.get("tx_hash", "")
        is_base     = True

    receipt_network = auth.get("network") or f"stellar-{settings.STELLAR_NETWORK}"
    tx_hash         = auth.get("tx_hash", "")

    # Insert the settled row so the terminal PATCH below has somewhere to land
    # (same pattern as the tools route). Both paths insert here — payment_id is
    # the challenge UUID on Stellar, the tx_hash on Base.
    #
    # client_ip/user_agent are recorded so a UA-based filter can classify
    # session_create rows (the KPI) the same way it classifies the same
    # client's /tools/…/call rows — e.g. a trust-prober paying $0.01 to check
    # delivery is not demand.
    #
    # The task handle is kept and awaited before the terminal PATCH. If the
    # insert were fire-and-forget, the PATCH could run first, no-op on the
    # missing row, and the row would then land as 'verified' and never
    # advance.
    insert_task = None
    if sb_enabled():
        settle_ip = client_ip(request) or None
        settle_ua = request.headers.get("user-agent")
        insert_task = asyncio.create_task(insert_pending_payment_log(
            payment_id=payment_id,
            tool_name=SESSION_TOOL_NAME,
            network=receipt_network,
            amount_usdc=SESSION_PRICE_USDC,
            state="verified",
            agent_address=agent_address,
            tx_hash=tx_hash,
            developer_address=settings.GATEWAY_PUBLIC_KEY,
            client_ip=settle_ip,
            user_agent=settle_ua,
        ))
        # Mark the 402 that prompted this settle 'superseded' rather than
        # letting the sweep book it as 'abandoned'. See
        # supabase.correlate_pending_challenge for why (conversion is wrong by
        # construction otherwise, and the error grows with success).
        asyncio.create_task(correlate_pending_challenge(
            tool_name=SESSION_TOOL_NAME,
            client_ip=settle_ip,
            user_agent=settle_ua,
            tx_hash=tx_hash,
        ))

    session_id = str(uuid.uuid4())
    created_at = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        gateway_fee = str(Decimal(SESSION_PRICE_USDC) * Decimal(str(settings.GATEWAY_FEE_PERCENT)))
    except Exception:
        gateway_fee = None

    # Terminal PATCH — awaited so analytics are consistent at response time.
    # The insert is awaited first so the PATCH lands on the inserted row.
    # Insert failures are logged, not raised: the payment already settled
    # on-chain, so bookkeeping never fails the session-create response.
    if insert_task is not None:
        try:
            await insert_task
        except Exception as e:
            logger.warning(f"tx-keyed row insert failed for {payment_id[:16]}…: {e}")
    await update_payment_log_state(
        payment_id,
        "payment_done",
        network=receipt_network,
        agent_address=agent_address,
        tx_hash=tx_hash,
        developer_address=settings.GATEWAY_PUBLIC_KEY,
        gateway_fee_usdc=gateway_fee,
    )

    # Server-side cap, bound to the verified payer. An address that already
    # holds an active session gets that session back: its cap is not raised
    # by paying for another create.
    enforced = sessions.enabled()
    expires_at = None
    reused = False
    if enforced:
        stored = await sessions.open_session(
            payer=agent_address, network=receipt_network, max_spend=body.max_spend,
            label=body.label, payment_id=payment_id, ttl_seconds=body.ttl_seconds,
        )
        if stored is None:
            enforced = False
        else:
            session_id = stored["session_id"]
            expires_at = stored.get("expires_at")
            reused = bool(stored.get("reused"))

    logger.info(f"[SESSION] created session_id={session_id[:8]}... agent={str(agent_address or '')[:8]}... tx={tx_hash[:16]} enforced={enforced}")

    hint = ("The gateway enforces max_spend for this wallet on Stacks and Base: "
            "priced calls past the cap are refused with nothing charged. "
            "`from agentpay import Session` adds client-side rules and receipts."
            if enforced else
            "Use `from agentpay import Session` to enforce the max_spend cap client-side.")
    receipt_headers = payment_response.headers_for(
        {"authorized": True, "tx_hash": tx_hash, "network": receipt_network,
         "payer": agent_address})
    return JSONResponse(headers=receipt_headers, content=jsonable_encoder({
        "session_id":     session_id,
        "max_spend":      body.max_spend,
        "max_spend_defaulted": cap_defaulted,
        "enforced":       enforced,
        "reused":         reused,
        "expires_at":     expires_at,
        "session_url":    f"{GATEWAY_URL}/v1/session/{session_id}",
        "agent_address":  agent_address,
        "label":          body.label,
        "gateway_url":    GATEWAY_URL,
        "tools_endpoint": f"{GATEWAY_URL}/tools",
        "created_at":     created_at,
        "receipt": {
            "tx_hash":     tx_hash,
            "network":     receipt_network,
            "amount_usdc": SESSION_PRICE_USDC,
        },
        "sdk_hint": hint,
        # In-band upsell — buyers are wallets, not emails; the response
        # payload is the only channel that reliably reaches them.
        "related": {
            "hint": ("Price any multi-tool plan for free before spending: "
                     "POST /v1/plan/estimate"),
            "paid_tools": [
                {"tool": "verified_route", "price_usdc": "0.01",
                 "why": ("usage-vetted pick of the best x402 provider for any "
                         "need — sybil tails collapsed, ready-to-pay challenge "
                         "included")},
                {"tool": "pre_trade_check", "price_usdc": "0.01",
                 "why": ("one-call ok/caution/avoid trade verdict: live "
                         "slippage at your size + funding + OI + security")},
            ],
        },
        }))


@router.get("/v1/session/{session_id}")
@limiter.limit("60/minute")
async def get_session(session_id: str, request: Request):
    """Server-side ledger for a session: cap, spent, remaining, receipts."""
    if not sessions.enabled():
        raise HTTPException(status_code=404, detail="Server-side sessions are not enabled on this gateway")
    try:
        uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown session")
    row = await sessions.get_session(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown session")
    receipts = await sessions.receipts_for(session_id)
    return sessions.public_view(row, receipts)
