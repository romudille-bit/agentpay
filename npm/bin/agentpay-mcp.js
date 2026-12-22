#!/usr/bin/env node
/**
 * agentpay-mcp.js — AgentPay MCP Server (Node-native, self-contained)
 *
 * Exposes AgentPay's 16 free tools as MCP tools via stdio transport,
 * plus `verified_route` / `route` for buyer-side x402 marketplace routing.
 * No Python, no repo checkout — runs anywhere with Node ≥ 20.
 *
 * x402 free-flow (mirrors agentpay/_client.py):
 *   1. POST /tools/{name}/call → 402 with payment_id, amount_usdc = "0"
 *   2. Retry with X-Payment: tx_hash=free:<id>,from=<addr>,id=<id>
 *   3. Return result["result"] to the MCP caller
 *
 * verified_route(need, budget_usd, chain) — MCP-4:
 *   Keyless buyer-side trust preview, named to match the paid gateway tool +
 *   Bazaar listing. Vets the marketplace (discover → junk-filter → usage-rank)
 *   and returns a recommendation — or "no confident pick" — with the provider
 *   URL and ready_to_pay withheld, plus an honest handoff: the PAID
 *   verified_route ($0.01) runs the full multi-query sweep + usage-based sybil-
 *   collapse + trust allowlist — settle it via the agentpay-x402 SDK. The MCP is
 *   keyless and never settles a paid call itself.
 *
 * route(need, budget) — MCP-2 (legacy alias of the free preview, kept for back-compat).
 *
 * Wallet identity (v2.5.0): every install mints ONE EVM key on
 * first run, persisted at ~/.agentpay/mcp-wallet.json (0600); the address is
 * the stable agent_address across restarts. SPENDING IS OFF BY DEFAULT: paid
 * tools settle x402 in-place (gasless EIP-3009 Mode A, same PAYMENT-SIGNATURE
 * path as the Python SDK) only with AGENTPAY_ENABLE_PAID=1 (fund the wallet
 * first) or a BYO AGENTPAY_BASE_KEY (explicit intent — v2.4.x behaviour).
 * Every settle goes through the CDP facilitator, so it also feeds Bazaar
 * indexing. AGENTPAY_MAX_SPEND caps the session's total spend (default $0.10).
 * In paid mode, verified_route returns the FULL paid payload (provider URL +
 * ready_to_pay); otherwise it is the free thin preview.
 *
 * Usage:
 *   npx @romudille/agentpay-mcp
 *
 * Env:
 *   AGENTPAY_GATEWAY_URL  — default https://agentpay.tools
 *   AGENTPAY_TOOLS_TTL_MS — how long the gateway's tool list is kept (default 10 min)
 *   AGENTPAY_ENABLE_PAID  — "1" to settle paid tools from the persisted wallet
 *   AGENTPAY_BASE_KEY     — optional BYO EVM private key (implies paid mode)
 *   AGENTPAY_WALLET_PATH  — override the wallet file location (sandboxed hosts)
 *   AGENTPAY_MAX_SPEND    — session budget cap in USDC (default 0.10; paid mode only)
 *   AGENTPAY_STACKS_KEY   — optional Stacks private key: paid tools settle in sBTC on Stacks
 *                           (sponsored/gasless when the gateway offers it). Implies paid mode.
 *   AGENTPAY_STACKS_NETWORK — mainnet (default) | testnet
 *   AGENTPAY_STACKS_SPONSORED — auto (default: sponsored when offered, own fee when the relay
 *                           refuses) | 1 (require) | 0 (pay own fee)
 *   AGENTPAY_PREFER_CHAIN — "stacks" (default when a Stacks key is set) | "base". Left unset, a
 *                           Stacks wallet that cannot cover a call hands it to Base before
 *                           anything is signed; set to "stacks", it refuses instead.
 *   AGENTPAY_TRANSPORT    — "stdio" (default) or "http": Streamable HTTP at /mcp on $PORT.
 *                           HTTP is the shared remote server: always keyless, never paid.
 *   AGENTPAY_AGENT_ADDRESS — http only: the 0x identity remote calls carry (no key).
 */

import { Server } from '@modelcontextprotocol/sdk/server/index.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js';
import {
  ListToolsRequestSchema,
  CallToolRequestSchema,
  ErrorCode,
  McpError,
} from '@modelcontextprotocol/sdk/types.js';
import { buildPaymentSignature } from './eip3009.js';
import { loadOrCreateWallet, loadStacksWallet, paidModeEnabled, remoteIdentity } from './wallet.js';
import * as stacksTx from './stacks_tx.js';

// ── Config ────────────────────────────────────────────────────────────────────

const VERSION = '2.9.7';
const GATEWAY_URL = (process.env.AGENTPAY_GATEWAY_URL || 'https://agentpay.tools').replace(/\/$/, '');

// Silence all non-critical logging — any stray stdout corrupts the MCP stream.
// All diagnostic output goes to stderr. (Declared before wallet init uses it.)
const log = (...args) => process.stderr.write(args.join(' ') + '\n');

// ── Wallet identity + paid mode ───────────────────────────
// EVERY install has a wallet now: AGENTPAY_BASE_KEY if set (BYO), else a key
// minted on first run and persisted at ~/.agentpay/mcp-wallet.json (override:
// AGENTPAY_WALLET_PATH). The address is the stable agent identity across
// restarts — installs, retention and paid-wall reaches become measurable.
// SPENDING is separate: paid tools settle in-place only in PAID mode —
// AGENTPAY_ENABLE_PAID=1 (persisted wallet, once funded) or a BYO key
// (explicit intent, preserves 2.4.x behaviour). Default: identity only.
// one binary, two transports. The remote (http) server is shared by
// every client that reaches it, so it never holds a key and never settles —
// whatever the env says. Paid tools stay on the local stdio server or the SDK.
const TRANSPORT = (process.argv.includes('--http') ||
                   (process.env.AGENTPAY_TRANSPORT || '').trim().toLowerCase() === 'http')
  ? 'http' : 'stdio';
const REMOTE = TRANSPORT === 'http';

// { key, address, source, path }. The remote never signs, so it never loads or mints a key.
const WALLET = REMOTE ? remoteIdentity(process.env) : loadOrCreateWallet(process.env, log);
// Optional Stacks wallet ({ keypair, address, network } or null). A BYO Stacks
// key is explicit intent, so it switches paid mode on like AGENTPAY_BASE_KEY.
const STACKS = REMOTE ? null : loadStacksWallet(process.env, log);
const PAID = !REMOTE && (paidModeEnabled(process.env, WALLET.source) || Boolean(STACKS));
const PREFER_CHAIN_RAW = (process.env.AGENTPAY_PREFER_CHAIN || '').trim().toLowerCase();
const PREFER_CHAIN = (PREFER_CHAIN_RAW === 'base' || PREFER_CHAIN_RAW === 'stacks')
  ? PREFER_CHAIN_RAW
  : (STACKS ? 'stacks' : 'base');
// Stacks asked for by name is a demand, not a default: like the SDK's explicit
// prefer_chain, it never moves a payment onto another chain.
const STACKS_DEMANDED = PREFER_CHAIN_RAW === 'stacks';
// null = sponsored whenever the 402 offers it; true requires it; false pays its own fee.
const STACKS_SPONSORED = (() => {
  const raw = (process.env.AGENTPAY_STACKS_SPONSORED || '').trim().toLowerCase();
  if (['1', 'true', 'yes', 'always', 'required'].includes(raw)) return true;
  if (['0', 'false', 'no', 'never'].includes(raw)) return false;
  return null;
})();
const STACKS_API = (process.env.AGENTPAY_STACKS_API ||
  (STACKS?.network === 'testnet' ? 'https://api.testnet.hiro.so' : 'https://api.hiro.so')).replace(/\/$/, '');

// Session budget guard (wallet mode). Tracked in micro-USDC integers so float
// drift can never leak past the cap. Default $0.10 — the cap story, dogfooded.
const MAX_SPEND_USD = (() => {
  const raw = parseFloat(process.env.AGENTPAY_MAX_SPEND || '0.10');
  return Number.isFinite(raw) && raw >= 0 ? raw : 0.10;
})();
const MAX_SPEND_MICRO = Math.round(MAX_SPEND_USD * 1_000_000);
// The cap in force. AGENTPAY_MAX_SPEND is the ceiling; `session_cap` can only
// lower it (and restore it), never raise it above the configured value.
let capMicro = MAX_SPEND_MICRO;
let spentMicro = 0;
const usd = (micro) => (micro / 1e6).toFixed(6).replace(/\.?0+$/, '') || '0';

const fundingHint = () => {
  const stacks = STACKS
    ? ` For Stacks: fund ${STACKS.address} with sBTC (and a little STX for fees unless the ` +
      'gateway sponsors them).'
    : '';
  return (PAID
    ? `To settle paid tools, fund ${WALLET.address} with USDC on Base mainnet ` +
      '(gasless EIP-3009 — no ETH needed).'
    : `This install's wallet is ${WALLET.address} — fund it with USDC on Base and ` +
      'set AGENTPAY_ENABLE_PAID=1 to settle paid tools in-place (gasless, no ETH needed).') + stacks;
};

// Every paid result carries its receipt: the on-chain proof and the session
// spend against the cap, never only in this server's log.
function explorerUrl(network, tx) {
  if (!tx) return null;
  if (String(network).startsWith('stacks')) {
    const chain = String(network).includes('testnet') || STACKS?.network === 'testnet' ? 'testnet' : 'mainnet';
    return `https://explorer.hiro.so/txid/0x${String(tx).replace(/^0x/, '')}?chain=${chain}`;
  }
  return `https://basescan.org/tx/${tx}`;
}

function withReceipt(resp, receipt) {
  const data = resp?.result ?? resp;
  const full = {
    ...receipt,
    explorer_url: explorerUrl(receipt.network, receipt.tx_hash),
    session_spent_usd: usd(spentMicro),
    session_cap_usd: usd(capMicro),
    session_remaining_usd: usd(Math.max(capMicro - spentMicro, 0)),
  };
  return (data && typeof data === 'object' && !Array.isArray(data))
    ? { ...data, receipt: full } : { result: data, receipt: full };
}

const budgetRefusal = (toolName, amountUsdc) => new McpError(
  ErrorCode.InvalidRequest,
  `Budget cap: '${toolName}' costs $${amountUsdc} but the session has spent ` +
  `$${usd(spentMicro)} of its $${usd(capMicro)} cap. Raise it with session_cap (up to the ` +
  `configured $${MAX_SPEND_USD}) or restart with a higher AGENTPAY_MAX_SPEND.`,
);

// Agent identity — the wallet address in ALL modes, so free and paid calls
// share one stable identity in payment_logs across restarts.
// The remote server carries one configured identity for all callers (an
// address, never a key); ephemeral otherwise, so free calls still get a receipt.
const AGENT_ADDRESS = WALLET.address;

const USER_AGENT = `agentpay-mcp/${VERSION} (+https://agentpay.tools)`;

// How a paid call settles in this process, for descriptions and the receipt.
const PAID_RAIL = STACKS && PREFER_CHAIN === 'stacks'
  ? `sBTC on Stacks ${STACKS.network}${STACKS_SPONSORED === false ? '' : ' (sponsored/gasless when the gateway offers it)'}, ` +
    (STACKS_DEMANDED ? 'Base USDC only when a 402 offers no Stacks option'
                     : 'Base USDC when the Stacks wallet cannot cover the call')
  : `USDC on Base (gasless)${STACKS ? ', sBTC on Stacks when a 402 offers no Base option' : ''}`;
const CAP_RULE = `Session cap $${MAX_SPEND_USD} (AGENTPAY_MAX_SPEND). Before the first paid call, tell the ` +
  'user the cap and offer to lower it with session_cap; every paid result carries a `receipt` ' +
  '(tx, network, amount, session spend vs cap) — show it to the user.';

// ── Tool registry cache ───────────────────────────────────────────────────────

// Refreshed every TOOLS_TTL_MS, so a gateway deploy reaches a long-running
// server without a restart.
const TOOLS_TTL_MS = Number(process.env.AGENTPAY_TOOLS_TTL_MS) || 10 * 60_000;
let _tools = null;
let _toolsAt = 0;
// Set by the stdio server: tells the client to list again when the names change.
let _onToolsChanged = null;
const toolNames = (tools) => tools.map((t) => t.name).sort().join(',');

async function fetchTools() {
  const resp = await fetch(`${GATEWAY_URL}/tools`, {
    headers: { 'User-Agent': USER_AGENT },
    signal: AbortSignal.timeout(10_000),
  });
  if (!resp.ok) throw new Error(`GET /tools → ${resp.status}`);
  const data = await resp.json();
  // Throw rather than cache a payload with no tools array: a bad response
  // would otherwise poison every list until the next refresh.
  if (!Array.isArray(data.tools)) throw new Error('GET /tools returned no tools array');
  return data.tools;
}

async function getTools() {
  if (_tools && Date.now() - _toolsAt < TOOLS_TTL_MS) return _tools;
  try {
    const before = _tools;
    _tools = await fetchTools();
    _toolsAt = Date.now();
    if (before && toolNames(before) !== toolNames(_tools)) _onToolsChanged?.();
  } catch (err) {
    if (!_tools) throw err;
    // Keep serving the last good list; ask again in a minute.
    log(`AgentPay MCP: tool list refresh failed (${err.message}); keeping the previous list`);
    _toolsAt = Date.now() - TOOLS_TTL_MS + 60_000;
  }
  return _tools;
}

/** The gateway's own `reason`, or nothing — never its raw body.
 *
 * A 5xx body can carry framework internals, and this text is returned to the
 * MCP client. The full body goes to stderr instead, where the operator can see
 * it and the model cannot.
 */
async function failureReason(resp) {
  let text = '';
  try { text = await resp.text(); } catch { /* body already consumed */ }
  if (text) log(`AgentPay MCP: gateway ${resp.status} body: ${text.slice(0, 1000)}`);
  try {
    const reason = JSON.parse(text).reason;
    if (typeof reason === 'string' && reason) return `: ${reason}`;
  } catch { /* non-JSON body */ }
  return '';
}

// ── x402 over MCP ───────────────────────────────────────────────────
// Transport spec: an unpaid paid-tool call returns a RESULT with isError and the
// PaymentRequired in both structuredContent and content[0].text; the client
// retries with _meta["x402/payment"]; the data comes back with
// _meta["x402/payment-response"]. The gateway already speaks x402 v2 over HTTP,
// so this is a translation: PaymentRequired ← the 402 body, the payment → the
// PAYMENT-SIGNATURE header (base64 JSON), the receipt ← the response body.

const META_PAYMENT = 'x402/payment';
const META_PAYMENT_RESPONSE = 'x402/payment-response';
// The free preview's name. On the remote `verified_route` is the gateway's paid
// tool (an unpaid call answers PaymentRequired), so the preview is listed apart.
const PREVIEW_TOOL = REMOTE ? 'verified_route_preview' : 'verified_route';

/** A priced call that leaves out an input the gateway requires. The gateway
 * refuses it before settling, so this is raised before anything is signed. */
class MissingInputsError extends Error {
  constructor(toolName, body) {
    const missing = body.missing ?? body.missing_parameters ?? [];
    super(`missing ${missing.join(', ')}`);
    const suggested = body.suggested_parameters ?? {};
    this.result = {
      isError: true,
      structuredContent: { error: 'missing_required_parameters', tool: toolName,
                           missing, suggested_parameters: suggested, charged: false },
      content: [{ type: 'text', text:
        `AgentPay '${toolName}' needs: ${missing.join(', ')}. Nothing was charged. ` +
        `Ask the user for the value, or call again with ${JSON.stringify(suggested)} ` +
        'to accept the defaults.' }],
    };
  }
}

class PaymentRequiredError extends Error {
  constructor(paymentRequired) {
    super('Payment required');
    this.paymentRequired = paymentRequired;
  }
}

// What a person (or the model answering them) reads when a priced tool is
// called without a way to pay: the price first, then the one route that fits
// this client. The x402 payment request itself travels beside it.
function payHint(toolName, amountUsdc, url) {
  const price = `'${toolName}' is a paid tool: $${amountUsdc} in USDC per call. Nothing was charged.`;
  if (REMOTE) {
    return `${price} This hosted connector holds no wallet, so it cannot pay from here. ` +
      'To use paid tools, run the local server (npx @romudille/agentpay-mcp) with a funded ' +
      'wallet, or use the agentpay-x402 Python SDK: https://agentpay.tools/connect. ' +
      'The free tools work here as they are. ' +
      `(An MCP client that carries a wallet can pay this request in-band, or pay the HTTP 402 at ${url}.)`;
  }
  return `${price} Paid mode is off on this install. To turn it on: ` +
    `1) send USDC on Base to ${WALLET.address} (no ETH needed), ` +
    '2) set AGENTPAY_ENABLE_PAID=1 in this server\'s config, 3) restart it. ' +
    `Spending is then capped at $${usd(capMicro)} per session (AGENTPAY_MAX_SPEND). ` +
    '(An MCP client that carries a wallet can also pay this request in-band.)';
}

function paymentRequiredFrom(challenge, toolName, url) {
  return {
    x402Version: 2,
    error: payHint(toolName, challenge.amount_usdc, url),
    resource: challenge.resource ?? { url, mimeType: 'application/json' },
    accepts: challenge.accepts ?? [],
    ...(challenge.extensions ? { extensions: challenge.extensions } : {}),
  };
}

// x402 over MCP wants the payment request as JSON in content[0] and in
// structuredContent. The plain sentence follows as its own block, so a reader
// does not have to find it inside the JSON.
function paymentRequiredResult(pr) {
  return { isError: true, structuredContent: pr,
           content: [{ type: 'text', text: JSON.stringify(pr) },
                     { type: 'text', text: String(pr.error) }] };
}

// The EIP-3009 signer, or null: a Stacks payload carries its payer inside the signed tx.
function signerOf(payment) {
  const from = payment?.payload?.authorization?.from;
  return /^0x[0-9a-fA-F]{40}$/.test(from || '') ? from : null;
}

const payerOf = (payment) => signerOf(payment) ?? AGENT_ADDRESS;

// Indentation adds over half again to a large result; keep it for small ones only.
const COMPACT_OVER = 8000;
function resultText(value) {
  const compact = JSON.stringify(value);
  return compact.length > COMPACT_OVER ? compact : JSON.stringify(value, null, 2);
}

function paymentResult(payment, resp) {
  return { content: [{ type: 'text', text: resultText(resp.result ?? resp) }],
           _meta: { [META_PAYMENT_RESPONSE]: {
             success: true,
             transaction: resp.payment?.tx_hash ?? null,
             network: resp.payment?.network ?? payment?.accepted?.network ?? null,
             payer: signerOf(payment),
             ...(resp.session ? { session: resp.session } : {}),
           } } };
}

// A paid call that fails once the payment has left the client must say what
// happened to the money; a bare status invites a second payment.
function paidFailure(toolName, payment, status, body) {
  const tx = body.txid ?? body.payment_id ?? null;
  const state = typeof body.payment_status === 'string' ? body.payment_status : 'unknown';
  let text, success = false;
  if (state === 'uncertain') {
    text = `payment sent, not confirmed yet (${body.error_reason ?? 'unconfirmed'}). Do NOT sign a new ` +
           `payment: retry this call with the same _meta x402/payment once transaction ${tx} confirms.`;
  } else if (state.startsWith('refund_')) {
    success = true;
    text = `payment settled (transaction ${tx}) but the tool failed. ` + (state === 'refund_pending'
      ? `A refund is queued (about ${body.refund_eta_seconds ?? 60}s).`
      : 'No automatic refund on this rail: keep the transaction id and open an issue at ' +
        'https://github.com/romudille-bit/agentpay/issues.');
  } else {
    text = `the gateway answered ${status} after the payment was sent, so whether it settled is ` +
           'unknown. Check the payer\'s transactions before paying again.';
  }
  return { isError: true,
           content: [{ type: 'text', text: `AgentPay '${toolName}': ${text}` }],
           _meta: { [META_PAYMENT_RESPONSE]: {
             success, ...(success ? {} : { errorReason: state }),
             transaction: tx, network: payment?.accepted?.network ?? null, payer: signerOf(payment),
           } } };
}

const rateLimited = (toolName) =>
  new Error(`'${toolName}' is rate limited at the gateway — retry in up to a minute`);

async function payInBand(toolName, url, params, payment) {
  const payer = payerOf(payment);
  let r;
  try {
    r = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'User-Agent': USER_AGENT,
        'PAYMENT-SIGNATURE': Buffer.from(JSON.stringify(payment)).toString('base64'),
        'X-Agent-Address': payer,
      },
      body: JSON.stringify({ parameters: params, agent_address: payer }),
      signal: AbortSignal.timeout(90_000),
    });
  } catch (err) {
    log(`AgentPay MCP: paid call to ${toolName} got no answer: ${err.message}`);
    return paidFailure(toolName, payment, 'nothing', {});
  }
  if (r.status === 402) {
    // Rejected. The gateway's rejection body is only {error, reason}, so
    // re-fetch the challenge: the client gets a complete PaymentRequired
    // (accepts, amount) to retry from, with the reason up front.
    const again = await r.json().catch(() => ({}));
    const challenge = (Array.isArray(again.accepts) && again.accepts.length)
      ? again : (await freshChallenge(url, params, payer)) ?? again;
    const pr = paymentRequiredFrom({ ...challenge, amount_usdc: challenge.amount_usdc ?? '?' }, toolName, url);
    const why = again.reason ?? again.error_reason ?? again.error;
    // This client did carry a wallet, so the "cannot pay from here" text does not apply.
    if (why) {
      pr.error = `'${toolName}': payment rejected (${why}). Nothing was charged. ` +
        'Sign a new payment for the request in this result and call again.';
    }
    throw new PaymentRequiredError(pr);
  }
  if (r.status === 429) throw rateLimited(toolName);
  if (r.status === 400) {
    const refused = await r.clone().json().catch(() => ({}));
    if (refused.error === 'missing_required_parameters') throw new MissingInputsError(toolName, refused);
  }
  // Other 4xx are refused before settlement (bad body, unknown tool).
  if (r.status < 500 && !r.ok) throw new Error(`Paid call failed: ${r.status}${await failureReason(r)}`);
  if (!r.ok) {
    const text = await r.text().catch(() => '');
    if (text) log(`AgentPay MCP: gateway ${r.status} body: ${text.slice(0, 1000)}`);
    let body = {};
    try { const j = JSON.parse(text); if (j && typeof j === 'object') body = j; } catch { /* edge error page */ }
    return paidFailure(toolName, payment, r.status, body);
  }
  return paymentResult(payment, await r.json());
}

async function freshChallenge(url, params, payer) {
  try {
    const r = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'User-Agent': USER_AGENT },
      body: JSON.stringify({ parameters: params, agent_address: payer }),
      signal: AbortSignal.timeout(45_000),
    });
    return r.status === 402 ? await r.json() : null;
  } catch { return null; }
}

// ── x402 free-flow ────────────────────────────────────────────────────────────

async function callTool(toolName, params, payment = null) {
  const url = `${GATEWAY_URL}/tools/${encodeURIComponent(toolName)}/call`;
  if (payment) return payInBand(toolName, url, params, payment);
  const body = JSON.stringify({ parameters: params, agent_address: AGENT_ADDRESS });
  const baseHeaders = {
    'Content-Type': 'application/json',
    'User-Agent': USER_AGENT,
  };

  // Step 1: initial POST — expect 402
  const r1 = await fetch(url, {
    method: 'POST',
    headers: baseHeaders,
    body,
    signal: AbortSignal.timeout(45_000),
  });

  if (r1.status === 200) {
    // Shouldn't happen on first call, but handle it gracefully
    const data = await r1.json();
    return data.result ?? data;
  }

  if (r1.status === 429) throw rateLimited(toolName);
  if (r1.status !== 402) {
    throw new Error(`Unexpected status ${r1.status}${await failureReason(r1)}`);
  }

  const challenge = await r1.json();
  const paymentId = challenge.payment_id;
  const amountUsdc = challenge.amount_usdc;

  const isFree = parseFloat(amountUsdc) === 0;
  // The gateway names the required inputs a priced call left out; ask for
  // them before anyone signs or pays.
  if (!isFree && Array.isArray(challenge.missing_parameters) && challenge.missing_parameters.length) {
    throw new MissingInputsError(toolName, challenge);
  }
  if (!isFree) {
    // ── Paid tool: settle in-place when a wallet is configured ──
    if (!PAID) throw new PaymentRequiredError(paymentRequiredFrom(challenge, toolName, url));
    return settlePaid(toolName, url, body, baseHeaders, challenge);
  }

  // Step 2: retry with free proof (no on-chain settlement)
  const txHash = `free:${paymentId}`;
  const xPayment = `tx_hash=${txHash},from=${AGENT_ADDRESS},id=${paymentId}`;

  const r2 = await fetch(url, {
    method: 'POST',
    headers: {
      ...baseHeaders,
      'X-Payment': xPayment,
      'X-Agent-Address': AGENT_ADDRESS,
    },
    body,
    signal: AbortSignal.timeout(45_000),
  });

  if (r2.status === 429) throw rateLimited(toolName);
  if (!r2.ok) {
    throw new Error(
      `Tool call failed after free proof: ${r2.status}${await failureReason(r2)}`);
  }

  const result = await r2.json();
  return result.result ?? result;
}

// ── Paid settle — EIP-3009 Mode A via PAYMENT-SIGNATURE ─────────────
//
// Mirrors agentpay/_client.py:_settle_base: sign the challenge's Base option
// off-chain, retry with PAYMENT-SIGNATURE ONLY (sending the same payload in
// X-PAYMENT collides with the gateway's legacy Stellar X-Payment header and
// gets rejected with 'Invalid X-Payment header format'). Nothing is broadcast
// client-side, but the signed authorization is settleable by whoever receives
// it for as long as it is valid, so the cap is charged before it is sent.

async function settlePaid(toolName, url, body, baseHeaders, challenge) {
  const amountUsdc = challenge.amount_usdc;

  const baseOpt = (challenge.payment_options || {}).base;
  const stacksOpt = (challenge.payment_options || {}).stacks;
  let stacksShort = null;
  if (STACKS && stacksOpt && (PREFER_CHAIN === 'stacks' || !baseOpt)) {
    // A payment the wallet cannot cover is still relayed, mined and aborted by
    // its post-condition, at the sponsor's expense. Read the balance first and
    // decide before anything is signed. A pending payment is redeemed as is.
    stacksShort = pendingStacks.has(toolName) ? null : await sbtcShortfall(stacksOpt);
    if (!stacksShort) {
      return serializedStacks(() => settleStacks(toolName, url, JSON.parse(body).parameters ?? {}, challenge, stacksOpt));
    }
    if (!baseOpt || STACKS_DEMANDED) {
      throw new Error(
        `'${toolName}': the Stacks wallet holds ${stacksShort.have} sats of sBTC and this call costs ` +
        `${stacksShort.need}; nothing was signed, the cap is unchanged.` +
        (baseOpt ? ' AGENTPAY_PREFER_CHAIN=stacks is set, so Base is not used.' : '') +
        ` ${fundingHint()}`);
    }
    log(`AgentPay MCP: Stacks wallet holds ${stacksShort.have} sats of sBTC, '${toolName}' costs ` +
        `${stacksShort.need} — settling on Base instead`);
  }
  if (!baseOpt) {
    throw new McpError(
      ErrorCode.InvalidRequest,
      `'${toolName}' offered no Base payment option` +
      (STACKS ? ' and no Stacks option' : ' — set AGENTPAY_STACKS_KEY to settle in sBTC on Stacks') +
      '. Use the agentpay-x402 Python SDK for Stellar settlement.',
    );
  }
  if (STACKS && PREFER_CHAIN === 'stacks' && !stacksShort) log(`AgentPay MCP: '${toolName}' offers no Stacks option — settling on Base`);

  // Charge the cap for the amount that will actually be signed. The headline
  // amount_usdc is advisory; the Base option's atomic amount is what goes into
  // the authorization, and AGENTPAY_GATEWAY_URL is overridable, so the two
  // disagreeing is untrusted input rather than a rounding quirk.
  const amountMicro = Number(baseOpt.amount_atomic ?? baseOpt.amount);
  if (!Number.isFinite(amountMicro) || amountMicro <= 0) {
    throw new McpError(
      ErrorCode.InvalidRequest,
      `'${toolName}' quoted an unreadable Base amount (${String(baseOpt.amount_atomic ?? baseOpt.amount)}) ` +
      `— refusing to sign.`,
    );
  }
  const headlineMicro = Math.round(parseFloat(amountUsdc) * 1_000_000);
  if (!Number.isFinite(headlineMicro) || headlineMicro !== amountMicro) {
    throw new McpError(
      ErrorCode.InvalidRequest,
      `'${toolName}' asks $${amountUsdc} but its Base option would sign for ` +
      `${amountMicro} atomic units ($${(amountMicro / 1e6).toFixed(6)}) — refusing to sign.`,
    );
  }

  // Budget guard — refuse BEFORE signing anything.
  if (spentMicro + amountMicro > capMicro) throw budgetRefusal(toolName, amountUsdc);

  log(`AgentPay MCP: settling '${toolName}' on Base (EIP-3009, gasless) — $${amountUsdc} USDC`);
  const { header } = buildPaymentSignature(baseOpt, url, WALLET.key, WALLET.address);

  // Book the spend at transmission, not on success: once the authorization
  // leaves, the gateway's facilitator can settle it within validBefore whatever
  // this request answers, so a timed-out or 5xx retry that went unbooked would
  // let the cap be spent many times over.
  spentMicro += amountMicro;

  const r2 = await fetch(url, {
    method: 'POST',
    headers: {
      ...baseHeaders,
      'PAYMENT-SIGNATURE': header,
      'X-Agent-Address': WALLET.address,
    },
    body,
    signal: AbortSignal.timeout(60_000),
  });

  if (!r2.ok) {
    let reason = '';
    try { reason = (await r2.json()).reason || ''; } catch { /* non-JSON body */ }
    let msg = `Paid settle failed for '${toolName}' (${r2.status}${reason ? `: ${reason}` : ''}).`;
    // The authorization was already transmitted, so the amount stays booked and
    // the caller needs to know the cap moved without a result.
    msg += ` $${usd(amountMicro)} stays counted against the ` +
           `$${usd(capMicro)} cap: the signed authorization is settleable until it expires.`;
    // Underfunded errors name the fundable address (matches the SDK's copy).
    msg += ` If the wallet is underfunded: ${fundingHint()}`;
    throw new Error(msg);
  }

  const result = await r2.json();
  const tx = (result.payment || {}).tx_hash || r2.headers.get('x-tx-hash') || '';
  log(`AgentPay MCP: '${toolName}' settled${tx ? ` | tx ${tx.slice(0, 18)}…` : ''} | ` +
      `session spend $${usd(spentMicro)} / $${usd(capMicro)}`);
  return withReceipt(result, {
    tx_hash: tx || null, network: (result.payment || {}).network || 'base-mainnet',
    amount_usdc: amountUsdc, payer: WALLET.address, sponsored: false,
  });
}

// ── Paid settle — Stacks sBTC, sign-don't-broadcast ──────────────────────────
//
// Mirrors agentpay/_client.py:_settle_stacks: the gateway broadcasts (or its
// relay does, for a sponsored tx), so the spend is booked when the header
// leaves. One in-flight tx per wallet: nonces are sequential.

let stacksNextNonce = null;
// Uncertain settles by tool: the same header is re-presented on the next call
// instead of signing a second payment.
const pendingStacks = new Map();
// Nonces are sequential, so Stacks settles run one at a time.
let stacksQueue = Promise.resolve();
function serializedStacks(fn) {
  const run = stacksQueue.then(fn, fn);
  stacksQueue = run.catch(() => {});
  return run;
}

async function fetchStacksNonce() {
  const r = await fetch(`${STACKS_API}/v2/accounts/${STACKS.address}?proof=0`,
                        { signal: AbortSignal.timeout(10_000) });
  if (!r.ok) throw new Error(`Hiro nonce read failed (${r.status})`);
  const chain = Number((await r.json()).nonce);
  if (!Number.isInteger(chain)) throw new Error('Hiro nonce read returned no nonce');
  return stacksNextNonce === null ? chain : Math.max(chain, stacksNextNonce);
}

// { have, need } in sats when the wallet's sBTC cannot cover this option, else
// null. Best-effort: a read that fails or cannot be understood returns null and
// the payment goes ahead as before, so Hiro being down never blocks a call.
async function sbtcShortfall(stacksOpt) {
  const need = Number(stacksOpt.amount_sats);
  if (!Number.isFinite(need) || need <= 0) return null;
  try {
    const r = await fetch(`${STACKS_API}/extended/v1/address/${STACKS.address}/balances`,
                          { signal: AbortSignal.timeout(10_000) });
    if (!r.ok) return null;
    const tokens = (await r.json()).fungible_tokens;
    if (!tokens || typeof tokens !== 'object') return null;
    const contract = stacksTx.SBTC_CONTRACT[STACKS.network];
    // A wallet that never held sBTC has no entry at all: that is a zero balance.
    const key = Object.keys(tokens).find((k) => k.startsWith(`${contract}::`));
    const have = key ? Number(tokens[key]?.balance) : 0;
    if (!Number.isFinite(have)) return null;
    return have < need ? { have, need } : null;
  } catch { return null; }
}

// 'absent' when Hiro cannot find the tx (by txid, or by nonce for a sponsored
// tx whose relayed txid we never learned), 'aborted' when it was mined and
// aborted, else false. Either way no sBTC moved. Errors keep the leg.
async function stacksTxAbsent(built) {
  const stateOf = (status) => (String(status || '').startsWith('abort_') ? 'aborted' : false);
  try {
    if (!built.sponsored) {
      const r = await fetch(`${STACKS_API}/extended/v1/tx/0x${built.txid}`, { signal: AbortSignal.timeout(10_000) });
      if (r.status === 404) return 'absent';
      if (!r.ok) return false;
      return stateOf((await r.json()).tx_status);
    }
    for (const path of ['/mempool?limit=50', '/transactions?limit=50']) {
      const r = await fetch(`${STACKS_API}/extended/v1/address/${STACKS.address}${path}`, { signal: AbortSignal.timeout(10_000) });
      if (!r.ok) return false;
      for (const row of (await r.json()).results || []) {
        const tx = row.tx ?? row;
        if (Number(tx.nonce) === built.nonce) return stateOf(tx.tx_status);
      }
    }
    return 'absent';
  } catch { return false; }
}

async function postStacksPayment(url, built, params) {
  return fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'User-Agent': USER_AGENT,
               'payment-signature': built.header, 'x-agent-address': STACKS.address },
    body: JSON.stringify({ parameters: params, agent_address: STACKS.address }),
    signal: AbortSignal.timeout(120_000),
  });
}

async function settleStacks(toolName, url, params, challenge, stacksOpt, { unsponsored = false } = {}) {
  const amountUsdc = challenge.amount_usdc;

  // Redeem first: an earlier uncertain settle for this tool may have confirmed.
  const pending = pendingStacks.get(toolName);
  if (pending) {
    // The payment is the same; the parameters are the ones asked for now.
    const r = await postStacksPayment(url, pending.built, params);
    if (r.status === 200) {
      pendingStacks.delete(toolName);
      const result = await r.json();
      return withReceipt(result, pending.receipt(result));
    }
    let b = {}; try { b = await r.json(); } catch { /* non-JSON */ }
    if (String(b.payment_status || '') === 'uncertain') {
      throw new Error(`'${toolName}': the earlier payment (tx ${pending.txid(b)}) is still unconfirmed — ` +
                      'not paying again; call once more in a minute.');
    }
    pendingStacks.delete(toolName); // rejected or redeemed elsewhere: fall through and pay anew
  }

  const headlineMicro = Math.round(parseFloat(amountUsdc) * 1_000_000);
  const amountMicro = Math.round(parseFloat(stacksOpt.amount_usdc) * 1_000_000);
  if (!Number.isFinite(amountMicro) || amountMicro <= 0 || amountMicro !== headlineMicro) {
    throw new McpError(ErrorCode.InvalidRequest,
      `'${toolName}' asks $${amountUsdc} but its Stacks option is priced $${stacksOpt.amount_usdc} — refusing to sign.`);
  }
  if (spentMicro + amountMicro > capMicro) throw budgetRefusal(toolName, amountUsdc);

  let built;
  try {
    const nonce = await fetchStacksNonce();
    built = stacksTx.buildStacksPayment(stacksOpt, challenge.payment_id, url, STACKS.keypair,
                                        STACKS.network, nonce,
                                        { sponsored: unsponsored ? false : STACKS_SPONSORED });
  } catch (err) {
    throw new McpError(ErrorCode.InvalidRequest, `'${toolName}': ${err.message} (nothing was signed)`);
  }
  const network = `stacks-${STACKS.network}`;
  const receiptFor = (result) => ({
    tx_hash: (result?.payment || {}).tx_hash || built.txid, network,
    amount_usdc: amountUsdc, amount_sats: built.amountSats, payer: STACKS.address,
    sponsored: built.sponsored,
  });
  log(`AgentPay MCP: settling '${toolName}' on Stacks (${built.amountSats} sats sBTC` +
      `${built.sponsored ? ', sponsored' : ''}) — $${amountUsdc}`);
  spentMicro += amountMicro;

  let r;
  try {
    r = await postStacksPayment(url, built, params);
  } catch (err) {
    stacksNextNonce = built.nonce + 1;
    pendingStacks.set(toolName, { built, params, receipt: receiptFor, txid: () => built.txid });
    throw new Error(`'${toolName}': signed Stacks tx transmitted but no answer (${err.message}). ` +
                    `$${usd(amountMicro)} stays counted; the tx may be live. Call again to redeem it, do not fund a second payment.`);
  }
  if (r.status === 200) {
    stacksNextNonce = built.nonce + 1;
    const result = await r.json();
    const rc = receiptFor(result);
    log(`AgentPay MCP: '${toolName}' settled on Stacks | tx ${String(rc.tx_hash).slice(0, 18)}… | ` +
        `session spend $${usd(spentMicro)} / $${usd(capMicro)}`);
    return withReceipt(result, rc);
  }

  let body = {}; try { body = await r.json(); } catch { /* non-JSON */ }
  const reason = String(body.error_reason || body.reason || body.detail || body.error || `HTTP ${r.status}`);
  // A 4xx is the gateway refusing before it settles (bad or missing inputs,
  // rate limit), whether or not the body says "rejected". Keeping the nonce
  // for a payment that never went out strands the next one behind a gap.
  const refused = String(body.payment_status || '') === 'rejected'
    || (r.status >= 400 && r.status < 500 && String(body.payment_status || '') !== 'uncertain');
  const txState = refused ? await stacksTxAbsent(built) : false;
  if (txState) {
    // No sBTC moved: give the cap back and let the next call sign afresh.
    spentMicro -= amountMicro;
    stacksNextNonce = null;
    if (body.error === 'missing_required_parameters') throw new MissingInputsError(toolName, body);
    // The relay refused to sponsor (per-sender quota, budget). Auto mode pays
    // its own fee against a fresh 402; required mode stops here.
    const sponsorRefused = built.sponsored && /sponsor/i.test(reason)
      && /limit|quota|budget|not (allowed|permitted|eligible)/i.test(reason);
    if (sponsorRefused && STACKS_SPONSORED === null && !unsponsored) {
      const fresh = await freshChallenge(url, params, STACKS.address);
      const freshOpt = (fresh?.payment_options || {}).stacks;
      if (freshOpt) {
        log(`AgentPay MCP: '${toolName}' sponsorship refused (${reason}) — paying the STX fee instead`);
        return settleStacks(toolName, url, params, fresh, freshOpt, { unsponsored: true });
      }
    }
    const hint = sponsorRefused && STACKS_SPONSORED === true
      ? ' Sponsorship is required (AGENTPAY_STACKS_SPONSORED=1); set it to auto or 0 to pay the fee.'
      : (/NotEnoughFunds|underfund|insufficient|abort_by_post_condition/i.test(reason) ? ` ${fundingHint()}` : '');
    const what = txState === 'aborted' ? 'the transaction was mined and aborted, no sBTC moved'
                                       : 'nothing was broadcast';
    throw new Error(`'${toolName}': Stacks payment rejected (${reason}); ${what}, the cap is unchanged.${hint}`);
  }
  stacksNextNonce = built.nonce + 1;
  const txid = String(body.txid || built.txid).replace(/^0x/, '');
  pendingStacks.set(toolName, { built, params, receipt: receiptFor, txid: (b) => String(b?.txid || txid) });
  throw new Error(`'${toolName}': payment sent, settlement not confirmed (${reason}; tx ${txid}). ` +
                  `$${usd(amountMicro)} stays counted. Call the tool again to redeem the same payment — do not sign a new one.`);
}

// ── Route tool — buyer-side x402 routing (MCP-2) ─────────────────────────────

const BAZAAR_URL = (process.env.AGENTPAY_BAZAAR_URL
  || 'https://api.cdp.coinbase.com/platform/v2/x402/discovery/search').replace(/\/$/, '');
const DEFAULT_BUDGET = 0.01;

// Known stub-factory payTo addresses (from 2026-06-03 competitor scan).
// Same wallet behind ≥3 distinct service names = factory.
const KNOWN_FACTORY_PREFIXES = ['0x2bb72231eed3']; // Orbis

function fmtPrice(usd) {
  if (usd == null) return '?';
  return '$' + usd.toFixed(6).replace(/\.?0+$/, '');
}

async function bazaarSearch(need) {
  const url = `${BAZAAR_URL}?query=${encodeURIComponent(need)}`;
  const resp = await fetch(url, {
    headers: { 'User-Agent': USER_AGENT, 'Accept': 'application/json' },
    signal: AbortSignal.timeout(25_000),
  });
  if (!resp.ok) throw new Error(`Bazaar search → ${resp.status}`);
  return resp.json();
}

function discover(data) {
  const out = [];
  const seen = new Set();

  for (const r of (data.resources || [])) {
    const res = r.resource;
    const rd = (res && typeof res === 'object') ? res : {};
    const url = (typeof res === 'string') ? res : (rd.url || '');
    if (!url || seen.has(url)) continue;
    seen.add(url);

    const accepts = r.accepts || rd.accepts || [{}];
    const a = accepts[0] || {};
    // Listings advertise either atomic units or an already-decimal USD figure.
    // parseInt read "0.01" as 0, which priced a real paid tool at free and then
    // ranked it first on the price tiebreak.
    const amountRaw = Number(a.amount);
    let priceUsd = null;
    if (Number.isFinite(amountRaw) && amountRaw > 0) {
      priceUsd = (Number.isInteger(amountRaw) && amountRaw >= 100)
        ? amountRaw / 1_000_000
        : amountRaw;
    }

    const ext = ((r.extensions || rd.extensions || {}).bazaar) || {};
    const outSchema = a.outputSchema || ext?.info?.output || ext?.schema;
    const hasSchema = !!outSchema && JSON.stringify(outSchema) !== '{}';

    const q = r.quality || {};
    const calls30d = parseInt(q.l30DaysTotalCalls || 0, 10) || 0;
    const payers30d = parseInt(q.l30DaysUniquePayers || 0, 10) || 0;

    out.push({
      name: r.serviceName || rd.serviceName || url.split('/').pop() || url,
      url,
      priceUsd,
      network: a.network || '',
      payTo: (a.payTo || '').toLowerCase(),
      asset: a.asset || '',
      amount: a.amount || '0',
      tags: r.tags || rd.tags || [],
      hasSchema,
      calls30d,
      payers30d,
      lastCalled: q.lastCalledAt || null,
      // store accepts[0] for ready-to-pay details
      acceptsEntry: a,
    });
  }
  return out;
}

function recencyDays(iso) {
  if (!iso) return null;
  try {
    const dt = new Date(iso);
    return Math.floor((Date.now() - dt.getTime()) / 86_400_000);
  } catch {
    return null;
  }
}

// Ranking rules mirrored from gateway/radar.py — keep the two in step.
// Distinct payers dominate; raw call volume is capped per payer so one wallet
// pumping calls cannot buy rank.
const CALLS_PER_PAYER_CAP = 20;
const SINGLE_PAYER_MAX_PAYERS = 2;
const FLAG_SINGLE_PAYER_VOLUME = 'single_payer_volume';
// The other tail: every payer called about once (onboarding / free-tier shape).
const SHALLOW_LEGS_PER_PAYER = 1.5;
const SHALLOW_MIN_PAYERS = 3;
const FLAG_SHALLOW_USAGE = 'shallow_usage';
// Confidence floor: below it the answer is "no confident pick", not a winner.
const MIN_PICK_PAYERS = 3;
const MIN_PICK_QUALITY = 25;
const PICK_MARGIN = 1.2;

function usageQ(payers, calls, days) {
  let q = payers * 5 + Math.min(calls, payers * CALLS_PER_PAYER_CAP);
  if (days != null && days <= 7) q += 5; // recency bonus: recently used = alive
  return q;
}

/** The pick, or { pick: null, reason }. `survivors` is already ranked. */
function confidentPick(survivors) {
  const eligible = survivors.filter((s) => !s.flags.includes(FLAG_SINGLE_PAYER_VOLUME));
  if (!eligible.length) {
    return { pick: null, reason: survivors.length
      ? 'no eligible provider — every candidate carries a disqualifying flag'
      : 'no candidates' };
  }
  const top = eligible[0];
  if (top.payers30d < MIN_PICK_PAYERS) {
    return { pick: null, reason:
      `top candidate '${top.name}' has ${top.payers30d} distinct payer(s) in 30d — need ${MIN_PICK_PAYERS}` };
  }
  if (top.quality < MIN_PICK_QUALITY) {
    return { pick: null, reason:
      `top candidate '${top.name}' quality ${top.quality} is below the floor of ${MIN_PICK_QUALITY}` };
  }
  const runner = eligible.slice(1).find((s) => s.payTo !== top.payTo);
  if (runner && runner.quality > 0 && top.quality < PICK_MARGIN * runner.quality) {
    return { pick: null, reason:
      `too close to call: '${top.name}' ${top.quality} vs '${runner.name}' ${runner.quality}` };
  }
  return { pick: top, reason: null };
}

function decide(cands, budget) {
  // Factory detection: count distinct service names per payTo wallet
  const namesPerPayTo = {};
  for (const c of cands) {
    if (c.payTo) {
      if (!namesPerPayTo[c.payTo]) namesPerPayTo[c.payTo] = new Set();
      namesPerPayTo[c.payTo].add(c.name);
    }
  }

  const scored = [];
  for (const c of cands) {
    const flags = [];
    let dropped = false;
    let dropReason = '';

    // Stage 2 — junk filter: no usable schema = stub
    if (!c.hasSchema) {
      dropped = true;
      dropReason = 'no usable schema (stub)';
    }

    // Factory fingerprint: ≥3 DISTINCT names behind one payTo, or known factory wallet
    const isFactory = (namesPerPayTo[c.payTo]?.size >= 3) ||
      KNOWN_FACTORY_PREFIXES.some(p => c.payTo.startsWith(p));
    if (isFactory) flags.push('factory');

    // Budget gate
    if (!dropped) {
      if (c.priceUsd == null) {
        dropped = true;
        dropReason = 'no usable price';
      } else if (c.priceUsd > budget) {
        dropped = true;
        dropReason = `${fmtPrice(c.priceUsd)} > budget ${fmtPrice(budget)}`;
      }
    }

    // Stage 3 — usage quality score (Bazaar cold-start signal)
    const days = recencyDays(c.lastCalled);
    let quality = usageQ(c.payers30d, c.calls30d, days);
    if (isFactory) quality = Math.floor(quality / 4); // heavy downrank
    if (c.payers30d === 0 && c.calls30d === 0) flags.push('unproven(0/0)');
    // Usage shape, as the gateway flags it from listing counters. The on-chain
    // fleet check needs payer depth, which only the paid tool has.
    const legs = c.payers30d ? c.calls30d / c.payers30d : c.calls30d;
    if (c.payers30d <= SINGLE_PAYER_MAX_PAYERS
        && c.calls30d > Math.max(c.payers30d, 1) * CALLS_PER_PAYER_CAP) {
      flags.push(FLAG_SINGLE_PAYER_VOLUME);
    }
    if (c.payers30d >= SHALLOW_MIN_PAYERS && legs < SHALLOW_LEGS_PER_PAYER) {
      flags.push(FLAG_SHALLOW_USAGE);
    }
    if (flags.includes(FLAG_SINGLE_PAYER_VOLUME) || flags.includes(FLAG_SHALLOW_USAGE)) {
      quality = Math.floor(quality / 2);
    }

    scored.push({ ...c, flags, dropped, dropReason, quality, recDays: days });
  }

  // Stage 4 — rank survivors: quality desc, then price asc
  const survivors = scored.filter(s => !s.dropped);
  survivors.sort((a, b) => (b.quality - a.quality) || (a.priceUsd - b.priceUsd));

  const { pick: recommendation, reason: noPickReason } = confidentPick(survivors);
  return { scored, survivors, recommendation, noPickReason };
}

// ── verified_route — keyless trust preview, named for the paid tool (MCP-4) ──

const _CHAIN_CAIP = { base: 'eip155:8453', arbitrum: 'eip155:42161' };

async function verifiedRouteTool(need, budgetUsd, chain) {
  const data = await bazaarSearch(need);
  let cands = discover(data);

  if (chain) {
    const want = chain.toLowerCase();
    const caip = _CHAIN_CAIP[want] || want;
    cands = cands.filter(
      (c) => !c.network || c.network.toLowerCase().includes(caip) || c.network.toLowerCase().includes(want),
    );
  }

  const { survivors, recommendation, noPickReason } = decide(cands, budgetUsd);

  // THIN PREVIEW: prove a real, used provider exists (name + usage stats + why),
  // but WITHHOLD the actionable payload — provider URL + ready_to_pay x402
  // challenge. Those are what the PAID verified_route sells; handing them out
  // free here would let an agent pay the provider peer-to-peer and skip AgentPay.
  let rec = null;
  if (recommendation) {
    rec = {
      name: recommendation.name,
      price_usd: recommendation.priceUsd,
      network: recommendation.network,
      payers30d: recommendation.payers30d,
      calls30d: recommendation.calls30d,
      flags: recommendation.flags,
      why: `real schema; ${recommendation.payers30d} unique payers / ${recommendation.calls30d} calls in 30d; fits the $${budgetUsd} budget`,
      // Typed like the paid tool's evidence[], minus refs; delivery probes are paid-only.
      evidence: [
        { type: 'third-party', source: 'coinbase-bazaar', metric: 'unique_payers_30d', value: recommendation.payers30d },
        { type: 'third-party', source: 'coinbase-bazaar', metric: 'calls_30d', value: recommendation.calls30d },
      ],
      provider_url: 'withheld — returned by the paid verified_route',
      ready_to_pay: 'withheld — returned by the paid verified_route',
    };
  }

  return {
    need,
    budget_usd: budgetUsd,
    chain: chain || null,
    scanned: cands.length,
    survivors: survivors.length,
    verdict: rec ? 'pick' : 'no_confident_pick',
    ...(rec ? {} : { no_pick_reason: noPickReason }),
    recommendation: rec,
    // Names + stats only (no URLs) — proof the vetting works, not a usable list.
    top_survivors: survivors.slice(0, 5).map((s) => ({
      name: s.name, price_usd: s.priceUsd, network: s.network,
      payers30d: s.payers30d, calls30d: s.calls30d, flags: s.flags,
    })),
    vetting: `free keyless PREVIEW — single-query vet of '${need}': ${cands.length} listings → ${survivors.length} survivors. ${rec ? 'Provider URL + ready-to-pay challenge are withheld.' : `No confident pick: ${noPickReason}.`}`,
    upgrade: [
      ...(rec ? [
        'This is the keyless, single-query PREVIEW: it proves a real, used provider',
        'exists, but withholds the provider URL + ready-to-pay x402 challenge.',
      ] : [
        'This is the keyless, single-query PREVIEW: nothing in this one Bazaar search',
        'cleared the confidence floor, so it names no pick.',
      ]),
      'The PAID verified_route ($0.01) returns those AND runs the FULL multi-query',
      'catalog sweep + usage-based sybil-collapse (folds one-wallet factories) +',
      'trust allowlist + delivery evidence from paid probes — the authoritative pick',
      'you can settle immediately.',
      ...(REMOTE ? [
        'Get it here by calling verified_route (x402 in-band), or with the agentpay-x402 SDK.',
        'This preview call is free.',
      ] : [
        'Get it with a wallet via the agentpay-x402 SDK:',
        '  pip install "agentpay-x402[base]"',
        '  s.call("verified_route", {"need": "' + need + '", "budget_usd": ' + budgetUsd + '})',
        'No payment happens in this MCP (it is keyless by design).',
      ]),
    ].join(' '),
  };
}

// ── MCP Server ────────────────────────────────────────────────────────────────

// Built per transport: stdio connects one server for the process lifetime;
// stateless HTTP connects a fresh server + transport per request.
function buildServer() {
  const server = new Server(
    { name: 'agentpay', version: VERSION },
    { capabilities: { tools: REMOTE ? {} : { listChanged: true } },
      ...(PAID ? { instructions:
        'AgentPay paid tools spend real funds from this install\'s wallet (' + PAID_RAIL + '). ' + CAP_RULE } : {}) },
  );
  server.setRequestHandler(ListToolsRequestSchema, listTools);
  server.setRequestHandler(CallToolRequestSchema, callToolRequest);
  return server;
}

const VERIFIED_ROUTE_TOOL_DEF = {
  name: PREVIEW_TOOL,
  description: [
    'Buyer-side trust oracle for the x402 marketplace: "I need X, budget $Y — which',
    'tool is real?" Vets Coinbase Bazaar (discover → drop stubs/factory clones →',
    'rank by real unique-payer usage → budget-gate).',
    '',
    ...(PAID ? [
      'PAID MODE: this call runs the PAID verified_route ($0.01, settled in-place —',
      `${PAID_RAIL}) and returns the FULL payload —`,
      'the vetted pick WITH provider URL + ready-to-pay x402 challenge, from the full',
      'multi-query catalog sweep + usage-based sybil-collapse + trust allowlist.',
      CAP_RULE,
    ] : [
      'This MCP runs the FREE single-query PREVIEW: it returns the vetted pick',
      '(name + usage stats + why) and survivor count to PROVE a real provider exists,',
      'but WITHHOLDS the provider URL + ready-to-pay x402 challenge. To get those —',
      'plus the full multi-query sweep + usage-based sybil-collapse + trust allowlist —',
      ...(REMOTE ? [
        'call verified_route ($0.01: an unpaid call returns the x402 PaymentRequired, which a',
        'wallet-carrying client pays in-band), or use the agentpay-x402 SDK.',
        'This preview never charges.',
      ] : [
        'fund this install\'s wallet with USDC on Base and set AGENTPAY_ENABLE_PAID=1',
        '(the paid verified_route costs $0.01), or use the agentpay-x402 SDK.',
        'No payment happens while paid mode is off.',
      ]),
    ]),
    '',
    'Use when: "which x402 tool for X", "find a real/trustworthy paid API for X",',
    '"avoid a scam or dead stub", "vet this provider before I pay".',
  ].join(' '),
  inputSchema: {
    type: 'object',
    properties: {
      need: {
        type: 'string',
        description: 'What you need, e.g. "dex pair liquidity", "funding rates", "token security"',
      },
      budget_usd: {
        type: 'number',
        description: 'Max USDC the agent will pay the downstream tool per call (default 0.01).',
        default: DEFAULT_BUDGET,
      },
      chain: {
        type: 'string',
        description: 'Optional chain filter: "base", "arbitrum". Empty = all chains.',
      },
    },
    required: ['need'],
  },
  annotations: {
    // Paid mode runs the PAID tool ($0.01 settles on call) — not read-only.
    // A persisted wallet WITHOUT AGENTPAY_ENABLE_PAID stays read-only: the
    // "read-only tool that moves money" case must remain impossible.
    title: PAID
      ? 'Verified Route (x402 trust oracle, paid $0.01)'
      : 'Verified Route (x402 trust oracle, preview)',
    readOnlyHint: !PAID,
    openWorldHint: true,
  },
};

const ROUTE_TOOL_DEF = {
  name: 'route',
  description: [
    'Legacy alias of the free verified_route preview (kept for back-compat). Vets one',
    'Coinbase Bazaar search for a need within a budget: drops stubs, down-ranks factory',
    'clones and one-wallet or one-call-per-wallet usage, ranks on distinct payers, and',
    'names a pick only above a confidence floor (otherwise verdict no_confident_pick).',
    'Returns the pick\'s name, usage stats and reason; the provider URL and ready-to-pay',
    'details are withheld, as in the preview. This is NOT the paid verified_route, which',
    'ranks the whole catalog with sybil collapse and delivery evidence. Advise-only —',
    'no payment happens here. Prefer verified_route.',
    '',
    'Use when: "which x402 tool for X", "find a paid API for X under $Y".',
  ].join(' '),
  inputSchema: {
    type: 'object',
    properties: {
      need: {
        type: 'string',
        description: 'What capability you need, e.g. "funding rates", "token security", "DeFi TVL"',
      },
      budget: {
        type: 'number',
        description: 'Maximum USDC per call (default 0.01). Tools priced above this are excluded.',
        default: DEFAULT_BUDGET,
      },
    },
    required: ['need'],
  },
  annotations: {
    title: 'Route (x402 marketplace routing, legacy)',
    readOnlyHint: true,
    openWorldHint: true,
  },
};

const SESSION_CAP_TOOL_DEF = {
  name: 'session_cap',
  description: [
    'The hard spending cap of this AgentPay session and what has been spent so far,',
    'with the wallets that pay. Pass max_usd to LOWER the cap for this session (or',
    'restore it, up to the configured AGENTPAY_MAX_SPEND ceiling); raising the ceiling',
    'needs a restart. Call it before the first paid call so the user can confirm or',
    'change the cap, and whenever they ask what the agent may spend. Free, local.',
  ].join(' '),
  inputSchema: {
    type: 'object',
    properties: {
      max_usd: { type: 'number', description: 'New session cap in USD, at most the configured ceiling and not below what is already spent.' },
    },
  },
  annotations: { title: 'Session Cap', readOnlyHint: false, openWorldHint: false },
};

function sessionCapTool(maxUsd) {
  if (maxUsd !== undefined) {
    const n = Number(maxUsd);
    if (!Number.isFinite(n) || n < 0) throw new McpError(ErrorCode.InvalidParams, 'max_usd must be a non-negative number');
    const micro = Math.round(n * 1_000_000);
    if (micro > MAX_SPEND_MICRO) {
      throw new McpError(ErrorCode.InvalidParams,
        `max_usd ${n} is above the configured ceiling $${MAX_SPEND_USD}; restart with AGENTPAY_MAX_SPEND=${n} to raise it`);
    }
    if (micro < spentMicro) {
      throw new McpError(ErrorCode.InvalidParams, `max_usd ${n} is below what this session already spent ($${usd(spentMicro)})`);
    }
    capMicro = micro;
    log(`AgentPay MCP: session cap set to $${usd(capMicro)} (ceiling $${MAX_SPEND_USD})`);
  }
  return {
    paid_mode: PAID,
    cap_usd: usd(capMicro),
    configured_ceiling_usd: String(MAX_SPEND_USD),
    spent_usd: usd(spentMicro),
    remaining_usd: usd(Math.max(capMicro - spentMicro, 0)),
    settles_with: PAID ? PAID_RAIL : 'nothing — paid mode is off (free tools only)',
    wallets: { base: WALLET.address, ...(STACKS ? { stacks: STACKS.address, stacks_network: STACKS.network } : {}) },
    ...(STACKS ? { stacks_sponsored: STACKS_SPONSORED === null ? 'auto' : STACKS_SPONSORED } : {}),
    pending_stacks_redemptions: [...pendingStacks.keys()],
  };
}

const ESTIMATE_PLAN_TOOL_DEF = {
  name: 'estimate_plan',
  description: [
    'Price a multi-tool plan BEFORE spending anything. Submits the tool calls',
    'an agent intends to make to the gateway\'s free /v1/plan/estimate and',
    'returns per-step cost, total, a fits-budget verdict, and a cheaper',
    'alternative per paid step. No payment, no wallet needed.',
    '',
    'Use when: planning a multi-step task with paid tools, "what would this',
    'cost", "does this plan fit my budget", or before committing a Session cap.',
  ].join(' '),
  inputSchema: {
    type: 'object',
    properties: {
      steps: {
        type: 'array',
        description: 'Tool names to price, in order, e.g. ["token_price", "funding_rates", "session_create"]',
        items: { type: 'string' },
      },
      budget: {
        type: 'number',
        description: 'Optional USDC budget for the fits_budget verdict, e.g. 0.05',
      },
    },
    required: ['steps'],
  },
  annotations: {
    title: 'Estimate Plan (pre-flight plan pricing)',
    readOnlyHint: true,
    openWorldHint: true,
  },
};

async function estimatePlanTool(steps, budget) {
  const body = { steps: steps.map((t) => ({ tool: t })) };
  if (typeof budget === 'number') body.budget = String(budget);
  const res = await fetch(`${GATEWAY_URL}/v1/plan/estimate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'User-Agent': USER_AGENT },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(15_000),
  });
  if (!res.ok) throw new Error(`gateway returned ${res.status}`);
  return res.json();
}

async function listTools() {
  // An unreachable gateway must not take the three local tools with it:
  // verified_route and route need only Bazaar, and estimate_plan degrades on its
  // own. Returning an error here would leave the client with no tools at all.
  let tools;
  try {
    tools = await getTools();
  } catch (err) {
    log(`AgentPay MCP: /tools unavailable (${err.message}) — listing the keyless tools only`);
    return {
      tools: [VERIFIED_ROUTE_TOOL_DEF, ROUTE_TOOL_DEF, ESTIMATE_PLAN_TOOL_DEF,
              ...(REMOTE ? [] : [SESSION_CAP_TOOL_DEF])],
    };
  }

  // The gateway's PAID verified_route: stdio reaches it through VERIFIED_ROUTE_TOOL_DEF
  // (one name in the list); the remote lists it as itself, beside the preview.
  const gatewayTools = tools.filter((t) => REMOTE || t.name !== 'verified_route').map((t) => {
    let description = t.description ?? '';
    if (t.use_when) description += `\n\nUse when: ${t.use_when}`;
    if (t.avoid_when) description += `\nNot for: ${t.avoid_when}`;
    if (t.returns) description += `\nReturns: ${t.returns}`;
    if (t.response_example) {
      description += `\nExample response: ${JSON.stringify(t.response_example)}`;
    }
    description += `\n\nPrice: $${t.price_usdc} USDC per call`;
    if (!PAID && parseFloat(t.price_usdc) > 0) {
      description += ' (x402 over MCP: an unpaid call returns PaymentRequired; pay via _meta x402/payment)';
    }
    if (PAID && parseFloat(t.price_usdc) > 0) {
      description += ` (paid mode: settles in-place — ${PAID_RAIL}. ${CAP_RULE})`;
    }

    // Directory requirement: every tool carries a human title + read/destructive
    // hint. Keyless stdio (the default, and what the directory reviews): every
    // tool is a read-only data/advice call. Wallet mode: a priced tool
    // SPENDS USDC when called — declare it, so clients prompt before the first
    // paid call instead of auto-approving a "read-only" tool that moves money.
    // The remote is the same from the client's side: a wallet-carrying
    // client auto-pays the in-band 402, so a priced tool is not read-only there.
    const spends = (PAID || REMOTE) && parseFloat(t.price_usdc) > 0;
    const title = t.name
      .split('_').map((w) => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
    return {
      name: t.name,
      description,
      inputSchema: t.parameters ?? { type: 'object', properties: {} },
      annotations: { title, readOnlyHint: !spends, openWorldHint: true },
    };
  });

  const listed = [...gatewayTools, VERIFIED_ROUTE_TOOL_DEF, ROUTE_TOOL_DEF, ESTIMATE_PLAN_TOOL_DEF,
                  ...(REMOTE ? [] : [SESSION_CAP_TOOL_DEF])];
  // Remote: the priced tools are the point of the endpoint and what
  // x402 probers look for with a bounded number of unpaid calls — list them
  // first so a client or scanner meets the in-band 402 before the free tools.
  if (REMOTE) listed.sort((a, b) => Number(b.annotations.readOnlyHint === false) - Number(a.annotations.readOnlyHint === false));
  return { tools: listed };
}

async function callToolRequest(request) {
  const { name, arguments: args = {} } = request.params;
  const payment = request.params._meta?.[META_PAYMENT] ?? null;

  if (name === 'session_cap' && !REMOTE) {
    const status = sessionCapTool(args.max_usd);
    return { content: [{ type: 'text', text: JSON.stringify(status, null, 2) }] };
  }

  if (name === 'estimate_plan') {
    try {
      const steps = args.steps;
      if (!Array.isArray(steps) || steps.length === 0) {
        throw new McpError(ErrorCode.InvalidParams, '`steps` is required and must be a non-empty array of tool names');
      }
      const result = await estimatePlanTool(steps, args.budget);
      return { content: [{ type: 'text', text: resultText(result) }] };
    } catch (err) {
      if (err instanceof McpError) throw err;
      return {
        content: [{ type: 'text', text: `AgentPay estimate_plan error: ${err.message}` }],
        isError: true,
      };
    }
  }

  // verified_route — keyless: thin trust preview; wallet mode: the PAID tool
  // ($0.01, settled in-place) with the full payload (provider URL + ready_to_pay,
  // multi-query sweep + usage-based sybil-collapse + trust allowlist).
  if (name === PREVIEW_TOOL) {
    try {
      const need = args.need;
      if (!need || typeof need !== 'string') {
        throw new McpError(ErrorCode.InvalidParams, '`need` is required and must be a string');
      }
      const budget = typeof args.budget_usd === 'number' ? args.budget_usd : DEFAULT_BUDGET;
      const chain = typeof args.chain === 'string' ? args.chain : '';
      // Keyless stdio: the free preview — unless the client brought a payment, in
      // which case it is buying the paid tool in-band. The remote preview never charges.
      const result = (PAID || (payment && !REMOTE))
        ? await callTool('verified_route', { need, budget_usd: budget, ...(chain ? { chain } : {}) }, payment)
        : await verifiedRouteTool(need, budget, chain);
      if (result && result._meta?.[META_PAYMENT_RESPONSE]) return result;
      return { content: [{ type: 'text', text: resultText(result) }] };
    } catch (err) {
      if (err instanceof McpError) throw err;
      if (err instanceof MissingInputsError) return err.result;
      if (err instanceof PaymentRequiredError) {
        const pr = err.paymentRequired;
        return paymentRequiredResult(pr);
      }
      return {
        content: [{ type: 'text', text: `AgentPay verified_route error: ${err.message}` }],
        isError: true,
      };
    }
  }

  // route — legacy alias (back-compat). Answers with the free preview, never the paid tool.
  if (name === 'route') {
    try {
      const need = args.need;
      if (!need || typeof need !== 'string') {
        throw new McpError(ErrorCode.InvalidParams, '`need` is required and must be a string');
      }
      const budget = typeof args.budget === 'number' ? args.budget : DEFAULT_BUDGET;
      const result = {
        ...(await verifiedRouteTool(need, budget, '')),
        legacy_alias: 'route returns the free verified_route preview; call verified_route instead.',
      };
      return { content: [{ type: 'text', text: resultText(result) }] };
    } catch (err) {
      if (err instanceof McpError) throw err;
      return {
        content: [{ type: 'text', text: `AgentPay route error: ${err.message}` }],
        isError: true,
      };
    }
  }

  // Resolve the name against the registry before it reaches a URL: an unknown
  // name is a protocol error, not an AgentPay tool failure, and a name carrying
  // path segments would be normalised into a POST at a different gateway path.
  try {
    const known = await getTools();
    if (!known.some((t) => t.name === name)) {
      throw new McpError(ErrorCode.MethodNotFound, `Unknown tool '${name}'`);
    }
  } catch (err) {
    if (err instanceof McpError) throw err;
    // The registry is unreachable; a well-formed name may still be callable.
    if (!/^[A-Za-z0-9_-]+$/.test(name)) {
      throw new McpError(ErrorCode.MethodNotFound, `Unknown tool '${name}'`);
    }
  }

  try {
    const result = await callTool(name, args, payment);
    if (result && result._meta?.[META_PAYMENT_RESPONSE]) return result;
    const text = resultText(result);
    // The gateway reports an upstream failure as { error }; mark it so the client can tell.
    const failed = result && typeof result === 'object' && typeof result.error === 'string';
    return { content: [{ type: 'text', text }], ...(failed ? { isError: true } : {}) };
  } catch (err) {
    if (err instanceof McpError) throw err;
    if (err instanceof MissingInputsError) return err.result;
    if (err instanceof PaymentRequiredError) {
      const pr = err.paymentRequired;
      return paymentRequiredResult(pr);
    }
    return {
      content: [{ type: 'text', text: `AgentPay error calling '${name}': ${err.message}` }],
      isError: true,
    };
  }
}

// ── Entry point ───────────────────────────────────────────────────────────────

async function main() {
  // Pre-fetch tools so the first list_tools responds instantly
  try {
    const tools = await getTools();
    log(`AgentPay MCP v${VERSION} (node ${process.versions.node}): loaded ${tools.length} tools from ${GATEWAY_URL} (+ verified_route, route, estimate_plan)`);
    if (!REMOTE) {
      const src = { env: 'AGENTPAY_BASE_KEY', file: WALLET.path, minted: `minted → ${WALLET.path}`,
                    ephemeral: 'EPHEMERAL (not persisted — see stderr above)' }[WALLET.source];
      log(`AgentPay MCP: wallet ${WALLET.address} (${src})`);
      if (STACKS) {
        log(`AgentPay MCP: Stacks wallet ${STACKS.address} (${STACKS.network}, AGENTPAY_STACKS_KEY) — ` +
            `preferred chain ${PREFER_CHAIN}, sponsored ${STACKS_SPONSORED === null ? 'auto' : STACKS_SPONSORED}`);
      }
    }
    log(REMOTE
      ? 'AgentPay MCP: remote (http) mode — keyless by design; paid tools return the 402 handoff'
      : PAID
        ? `AgentPay MCP: paid mode ON — paid tools settle in-place (${PAID_RAIL}) | session cap $${MAX_SPEND_USD} (AGENTPAY_MAX_SPEND)`
        : 'AgentPay MCP: paid mode OFF — free tools only. Fund the wallet with USDC on Base and set AGENTPAY_ENABLE_PAID=1 to enable paid tools.');
  } catch (err) {
    log(`AgentPay MCP v${VERSION}: could not pre-fetch tools (${err.message}) — will retry on first request`);
  }

  if (REMOTE) return serveHttp();
  const transport = new StdioServerTransport();
  const server = buildServer();
  await server.connect(transport);
  // A client lists tools once; without this it keeps offering a tool the
  // gateway has dropped until it restarts.
  _onToolsChanged = () => { server.sendToolListChanged().catch(() => {}); };
  setInterval(() => { getTools().catch(() => {}); }, TOOLS_TTL_MS).unref();
  log('AgentPay MCP: server ready (stdio)');
}

// Streamable HTTP, stateless: no session ids, so any replica can answer any
// request; a fresh server + transport per request is the SDK's stateless shape.
async function serveHttp() {
  const { default: express } = await import('express');
  const app = express();
  app.disable('x-powered-by');
  app.use(express.json({ limit: '1mb' }));

  app.get('/health', (_req, res) => {
    res.json({ ok: true, service: 'agentpay-mcp', version: VERSION, transport: 'http', paid: false });
  });

  // No server-initiated streams and no sessions: GET (SSE) and DELETE are
  // refused up front, which the spec allows, instead of holding a socket open.
  app.get('/mcp', (_req, res) => res.set('Allow', 'POST').status(405).end());
  app.delete('/mcp', (_req, res) => res.set('Allow', 'POST').status(405).end());

  app.post('/mcp', async (req, res) => {
    const server = buildServer();
    const transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined });
    res.on('close', () => { transport.close(); server.close(); });
    try {
      await server.connect(transport);
      await transport.handleRequest(req, res, req.body);
    } catch (err) {
      log(`AgentPay MCP: /mcp request failed: ${err.message}`);
      if (!res.headersSent) {
        res.status(500).json({ jsonrpc: '2.0', id: null,
                               error: { code: -32603, message: 'Internal error' } });
      }
    }
  });

  const port = Number(process.env.PORT) || 8787;
  // '::' is dual-stack: Railway's private network reaches services over IPv6.
  // Hosts without IPv6 fall back to IPv4; any other bind error is fatal.
  const { createServer } = await import('node:http');
  const listen = (host) => new Promise((resolve, reject) => {
    const srv = createServer(app);
    srv.once('error', reject);
    srv.listen(port, host, () => resolve(srv));
  });
  let srv;
  try {
    srv = await listen(process.env.HOST || '::');
  } catch (err) {
    if (process.env.HOST || err.code !== 'EAFNOSUPPORT') throw err;
    srv = await listen('0.0.0.0');
  }
  const bound = srv.address();
  log(`AgentPay MCP: server ready (http) — POST /mcp on ${bound.address}:${bound.port}, keyless, identity ${AGENT_ADDRESS}`);
}

main().catch((err) => {
  log(`AgentPay MCP: fatal error: ${err.message}`);
  process.exit(1);
});
