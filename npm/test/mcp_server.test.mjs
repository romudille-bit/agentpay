/**
 * mcp_server.test.mjs — the MCP server against a fake gateway, over real stdio.
 *
 * settlePaid and the request handlers had no coverage, which is where the
 * spend-control bugs lived: the cap was checked against one field and the
 * signature built from another, and a spend was booked only when the settle
 * reply arrived. Both are about a 402 the server does not control —
 * AGENTPAY_GATEWAY_URL is an env var — so the tests drive the real binary with
 * crafted 402s and watch what it signs, sends and counts.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const BIN = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'bin', 'agentpay-mcp.js');
const KEY = '0x' + '11'.repeat(32);
const USDC = '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913';

/** A gateway that answers from a queue of handlers and records every request. */
function fakeGateway(routes) {
  const seen = [];
  const server = http.createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    seen.push({ url: req.url, method: req.method, headers: req.headers, body });
    const handler = routes(req, seen.length);
    const { status = 200, json = {} } = handler || {};
    res.writeHead(status, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(json));
  });
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      resolve({ server, seen, url: `http://127.0.0.1:${server.address().port}` });
    });
  });
}

const toolsList = { tools: [{ name: 'pre_trade_check', description: 'x', price_usdc: '0.01',
                              parameters: { type: 'object', properties: {} } }] };

function challenge({ usdc = '0.01', atomic = '10000' } = {}) {
  return {
    payment_id: 'pid-1',
    amount_usdc: usdc,
    pay_to: '0x' + 'cc'.repeat(20),
    payment_options: {
      base: {
        amount_atomic: atomic,
        asset: USDC,
        network: 'eip155:8453',
        pay_to: '0x' + 'cc'.repeat(20),
        resource: 'https://example.test/tools/pre_trade_check/call',
      },
    },
  };
}

/** Start the server, run one tools/call, return its result plus stderr. */
async function callOnce(gatewayUrl, { name = 'pre_trade_check', maxSpend = '0.10',
                                      calls = 1, bazaarUrl, args = { symbol: 'BTC' },
                                      env = {}, sequence = null } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'agentpay-mcp-'));
  const child = spawn(process.execPath, [BIN], {
    env: {
      ...process.env,
      AGENTPAY_GATEWAY_URL: gatewayUrl,
      AGENTPAY_BASE_KEY: KEY,
      AGENTPAY_ENABLE_PAID: '1',
      AGENTPAY_MAX_SPEND: maxSpend,
      AGENTPAY_WALLET_PATH: path.join(dir, 'w.json'),
      ...(bazaarUrl ? { AGENTPAY_BAZAAR_URL: bazaarUrl } : {}),
      ...env,
    },
    stdio: ['pipe', 'pipe', 'pipe'],
  });

  let out = '', err = '';
  child.stdout.on('data', (d) => { out += d; });
  child.stderr.on('data', (d) => { err += d; });

  const send = (msg) => child.stdin.write(JSON.stringify(msg) + '\n');
  send({ jsonrpc: '2.0', id: 1, method: 'initialize',
         params: { protocolVersion: '2024-11-05', capabilities: {},
                   clientInfo: { name: 'test', version: '0' } } });
  send({ jsonrpc: '2.0', method: 'notifications/initialized', params: {} });
  const seq = sequence ?? Array.from({ length: calls }, () => ({ name, arguments: args }));
  calls = seq.length;
  for (let i = 0; i < calls; i++) {
    send({ jsonrpc: '2.0', id: 10 + i, method: 'tools/call', params: seq[i] });
  }

  const replies = await new Promise((resolve) => {
    const deadline = setTimeout(() => resolve(parse(out)), 6000);
    const tick = setInterval(() => {
      const got = parse(out);
      if (got.filter((m) => m.id >= 10).length >= calls) {
        clearTimeout(deadline); clearInterval(tick); resolve(got);
      }
    }, 50);
  });
  child.kill();
  fs.rmSync(dir, { recursive: true, force: true });
  return {
    replies: replies.filter((m) => m.id >= 10).sort((a, b) => a.id - b.id),
    stderr: err,
  };
}

/** Ask for the tool list and nothing else. */
async function listOnce(gatewayUrl) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'agentpay-mcp-'));
  const child = spawn(process.execPath, [BIN], {
    env: { ...process.env, AGENTPAY_GATEWAY_URL: gatewayUrl,
           AGENTPAY_WALLET_PATH: path.join(dir, 'w.json') },
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  let out = '';
  child.stdout.on('data', (d) => { out += d; });
  const send = (m) => child.stdin.write(JSON.stringify(m) + '\n');
  send({ jsonrpc: '2.0', id: 1, method: 'initialize',
         params: { protocolVersion: '2024-11-05', capabilities: {},
                   clientInfo: { name: 'test', version: '0' } } });
  send({ jsonrpc: '2.0', method: 'notifications/initialized', params: {} });
  send({ jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} });

  const reply = await new Promise((resolve) => {
    const deadline = setTimeout(() => resolve(null), 6000);
    const tick = setInterval(() => {
      const got = parse(out).find((m) => m.id === 2);
      if (got) { clearTimeout(deadline); clearInterval(tick); resolve(got); }
    }, 50);
  });
  child.kill();
  fs.rmSync(dir, { recursive: true, force: true });
  return reply;
}

function parse(buf) {
  return buf.split('\n').filter(Boolean).flatMap((line) => {
    try { return [JSON.parse(line)]; } catch { return []; }
  });
}

const textOf = (reply) =>
  (reply?.result?.content?.[0]?.text ?? reply?.error?.message ?? '');

test('a Base option that would sign for more than the quoted price is refused before signing', async () => {
  // $0.01 quoted, $10 in the option that actually gets signed.
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    return { status: 402, json: challenge({ usdc: '0.01', atomic: '10000000' }) };
  });
  const { replies } = await callOnce(g.url);
  g.server.close();

  assert.match(textOf(replies[0]), /refusing to sign/i);
  // One POST only: the 402. Nothing was signed, so nothing was transmitted.
  const posts = g.seen.filter((r) => r.method === 'POST');
  assert.equal(posts.length, 1);
  assert.ok(!posts.some((p) => p.headers['payment-signature']));
});

test('a quote with no readable amount is refused rather than disabling the cap', async () => {
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    const c = challenge();
    delete c.amount_usdc;
    delete c.payment_options.base.amount_atomic;
    delete c.payment_options.base.amount;
    return { status: 402, json: c };
  });
  const { replies } = await callOnce(g.url);
  g.server.close();

  assert.match(textOf(replies[0]), /unreadable|refusing to sign/i);
  assert.equal(g.seen.filter((r) => r.method === 'POST').length, 1);
});

test('a spend is counted at transmission, so a failed settle still charges the cap', async () => {
  // Cap $0.015 and a $0.01 tool: the first settle is transmitted then 500s, so
  // the second call must be refused by the cap — the authorization from the
  // first is settleable whatever that 500 said.
  const g = await fakeGateway((req, n) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.headers && req.headers['payment-signature']) {
      return { status: 500, json: { error: 'boom' } };
    }
    return { status: 402, json: challenge() };
  });
  const { replies } = await callOnce(g.url, { maxSpend: '0.015', calls: 2 });
  g.server.close();

  const texts = replies.map(textOf);
  assert.ok(texts.some((t) => /stays counted against/i.test(t)),
            `no transmitted-spend notice in ${JSON.stringify(texts)}`);
  assert.ok(texts.some((t) => /Budget cap/i.test(t)),
            `the cap never refused the second call: ${JSON.stringify(texts)}`);
  // The second call never reached a signature.
  const signed = g.seen.filter((r) => r.headers['payment-signature']);
  assert.equal(signed.length, 1);
});

test('list_tools still serves the keyless tools when the gateway is unreachable', async () => {
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { status: 503, json: { error: 'down' } };
    return { status: 500, json: {} };
  });
  const reply = await listOnce(g.url);
  g.server.close();

  const names = (reply?.result?.tools || []).map((t) => t.name);
  assert.deepEqual(names, ['verified_route', 'route', 'estimate_plan', 'session_cap']);
});

test('list_tools refuses a payload with no tools array rather than caching it', async () => {
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: { message: 'nothing here' } };
    return { status: 500, json: {} };
  });
  const reply = await listOnce(g.url);
  g.server.close();

  const names = (reply?.result?.tools || []).map((t) => t.name);
  assert.deepEqual(names, ['verified_route', 'route', 'estimate_plan', 'session_cap']);
});

test('an unknown tool name is a protocol error, not a gateway call', async () => {
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    return { status: 402, json: challenge() };
  });
  const { replies } = await callOnce(g.url, { name: '../admin/thing' });
  g.server.close();

  assert.match(textOf(replies[0]), /Unknown tool/i);
  assert.equal(g.seen.filter((r) => r.method === 'POST').length, 0);
});

test('a gateway result that is an error object is marked isError', async () => {
  const tools = { tools: [{ name: 'web_search', description: 'x', price_usdc: '0',
                            parameters: { type: 'object', properties: {} } }] };
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: tools };
    if (!req.headers['x-payment']) return { status: 402, json: { payment_id: 'p1', amount_usdc: '0' } };
    return { json: { result: { error: 'upstream s.jina.ai returned 401' } } };
  });
  const { replies } = await callOnce(g.url, { name: 'web_search', arguments: { query: 'x' } });
  g.server.close();

  assert.equal(replies[0].result.isError, true);
  assert.match(textOf(replies[0]), /returned 401/);
});

test('verified_route_preview is a remote-only name: stdio keeps one verified_route', async () => {
  const g = await fakeGateway((req) => (req.url === '/tools'
    ? { json: { tools: [...toolsList.tools, { name: 'verified_route', description: 'x', price_usdc: '0.01' }] } }
    : { json: {} }));
  const { replies } = await callOnce(g.url, { name: 'verified_route_preview', args: { need: 'x' } });
  g.server.close();
  assert.equal(replies[0].error.code, -32601);
});

test('a listing priced in decimal USD is not reported as free', async () => {
  // Bazaar listings carry either atomic units or an already-decimal figure;
  // reading "0.01" as atomic priced a real paid tool at $0.00 and then ranked it
  // first on the price tiebreak.
  const listing = {
    resources: [{
      resource: { url: 'https://seller.test/tool', serviceName: 'seller' },
      // A schema, so the listing survives vetting and its price is reported.
      accepts: [{ amount: '0.01', asset: USDC, network: 'eip155:8453',
                  payTo: '0x' + 'dd'.repeat(20), outputSchema: { type: 'object' } }],
      quality: { l30DaysTotalCalls: '500', l30DaysUniquePayers: '5' },
    }],
  };
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.url && req.url.startsWith('/discovery')) return { json: listing };
    return { json: listing };
  });
  const { replies } = await callOnce(g.url, {
    name: 'route', bazaarUrl: `${g.url}/discovery/search`,
    args: { need: 'market data' },
  });
  g.server.close();

  const text = textOf(replies[0]);
  // Not free, and priced as the decimal it advertised.
  assert.doesNotMatch(text, /"price_usd":\s*0\s*[,}]/);
  assert.match(text, /"price_usd":\s*0\.01/);
});

/** One `route` call against a fake Bazaar that returns `resources`. */
async function routeOver(resources) {
  const listing = { resources };
  const g = await fakeGateway((req) => (req.url === '/tools' ? { json: toolsList } : { json: listing }));
  const { replies } = await callOnce(g.url, {
    name: 'route', bazaarUrl: `${g.url}/discovery/search`, args: { need: 'dex pair liquidity' },
  });
  g.server.close();
  return JSON.parse(textOf(replies[0]));
}

function bazaarListing(name, payers, calls, payTo = 'dd') {
  return {
    resource: { url: `https://${name}.test/tool`, serviceName: name },
    accepts: [{ amount: '10000', asset: USDC, network: 'eip155:8453',
                payTo: '0x' + payTo.repeat(20), outputSchema: { type: 'object' } }],
    quality: { l30DaysTotalCalls: String(calls), l30DaysUniquePayers: String(payers) },
  };
}

test('route answers with the preview: a pick, with the provider URL withheld', async () => {
  const out = await routeOver([bazaarListing('seller', 12, 90)]);
  assert.equal(out.verdict, 'pick');
  assert.equal(out.recommendation.name, 'seller');
  assert.match(out.recommendation.provider_url, /withheld/);
  assert.doesNotMatch(JSON.stringify(out), /seller\.test/);
  assert.equal(out.ranked_candidates, undefined);
});

test('route names no pick when the best listing has one payer', async () => {
  // The Nov 2026 shape: 34 calls from a single wallet topped the search.
  const out = await routeOver([bazaarListing('losbeto', 1, 34), bazaarListing('other', 2, 3, 'ee')]);
  assert.equal(out.verdict, 'no_confident_pick');
  assert.equal(out.recommendation, null);
  assert.match(out.no_pick_reason, /distinct payer|disqualifying/);
});

test('route names no pick when two providers are too close to call', async () => {
  const out = await routeOver([bazaarListing('a', 6, 40), bazaarListing('b', 6, 36, 'ee')]);
  assert.equal(out.verdict, 'no_confident_pick');
  assert.match(out.no_pick_reason, /too close to call/);
});

// ── Stacks (sBTC) settlement + the cap/receipt rule ──────────────────────────

// Throwaway fixture key (NEVER fund): tests/fixtures/stacks_tx_fixtures.json keys[0].
const STACKS_KEY = '000000000000000000000000000000000000000000000000000000000000000101';
const STACKS_ADDR = 'ST1THWXQ8368SDN2MJGE4BMDKMCHZ2GSVTSQDA7QF';
const PAYEE = 'ST2ZD731ANQZT6J4K3F5N8A40ZXWXC1XFXH4HF6PF';
const RELAYED = 'ab'.repeat(32);

function stacksChallenge({ sponsored = true } = {}) {
  return {
    payment_id: 'pid-stx-1', amount_usdc: '0.01', pay_to: PAYEE,
    payment_options: {
      stacks: { scheme: 'exact', network: 'stacks:2147483648', amount_sats: 10, amount_usdc: '0.01',
                btc_usd_rate: '100000', pay_to: PAYEE, fee_microstx: 3000, asset: 'sbtc',
                ...(sponsored ? { sponsorship: { available: true, relay: 'velumx', origin_fee_microstx: 0 } } : {}) },
    },
  };
}

const stacksEnv = (gwUrl, extra = {}) => ({ AGENTPAY_STACKS_KEY: STACKS_KEY, AGENTPAY_STACKS_NETWORK: 'testnet',
                                            AGENTPAY_STACKS_API: gwUrl, ...extra });

/** Gateway routes shared by the Stacks tests: nonce read + 402 + settle. */
function stacksRoutes(onSettle) {
  return (req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.url.startsWith('/v2/accounts/')) return { json: { nonce: 4, balance: '0x0' } };
    if (req.headers['payment-signature']) return onSettle(req);
    return { status: 402, json: stacksChallenge() };
  };
}

const decodeHeader = (req) => JSON.parse(Buffer.from(req.headers['payment-signature'], 'base64').toString());

test('a Stacks key settles in sBTC: sponsored when offered, receipt returned with the result', async () => {
  const g = await fakeGateway(stacksRoutes(() => ({
    json: { tool: 'pre_trade_check', result: { verdict: 'ok' },
            payment: { tx_hash: RELAYED, network: 'stacks-testnet', amount_usdc: '0.01' } },
  })));
  const { replies, stderr } = await callOnce(g.url, { env: stacksEnv(g.url) });
  g.server.close();

  const out = JSON.parse(textOf(replies[0]));
  assert.equal(out.verdict, 'ok');
  assert.equal(out.receipt.tx_hash, RELAYED);
  assert.equal(out.receipt.network, 'stacks-testnet');
  assert.equal(out.receipt.sponsored, true);
  assert.equal(out.receipt.amount_sats, 10);
  assert.equal(out.receipt.payer, STACKS_ADDR);
  assert.equal(out.receipt.session_spent_usd, '0.01');
  assert.equal(out.receipt.session_cap_usd, '0.1');
  assert.match(out.receipt.explorer_url, /explorer\.hiro\.so\/txid\/0xab.*chain=testnet/);

  const settle = g.seen.find((r) => r.headers['payment-signature']);
  assert.equal(settle.headers['x-agent-address'], STACKS_ADDR);
  const payload = decodeHeader(settle);
  assert.equal(payload.network, 'stacks:2147483648');
  assert.equal(payload.payment_id, 'pid-stx-1');
  assert.equal(payload.payload.sponsored, true);
  const tx = Buffer.from(payload.payload.signedTransaction, 'hex');
  assert.equal(tx[5], 0x05);                                   // sponsored auth
  assert.equal(tx.readBigUInt64BE(35), 0n);                     // origin fee 0
  assert.equal(tx.readBigUInt64BE(27), 4n);                     // nonce from Hiro
  assert.match(stderr, /settling 'pre_trade_check' on Stacks \(10 sats sBTC, sponsored\)/);
});

test('AGENTPAY_STACKS_SPONSORED=0 pays its own fee even when sponsorship is offered', async () => {
  const g = await fakeGateway(stacksRoutes(() => ({ json: { result: { ok: true }, payment: { tx_hash: 'cd'.repeat(32) } } })));
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url, { AGENTPAY_STACKS_SPONSORED: '0' }) });
  g.server.close();
  const out = JSON.parse(textOf(replies[0]));
  assert.equal(out.receipt.sponsored, false);
  const tx = Buffer.from(decodeHeader(g.seen.find((r) => r.headers['payment-signature'])).payload.signedTransaction, 'hex');
  assert.equal(tx[5], 0x04);
  assert.equal(tx.readBigUInt64BE(35), 3000n);
});

test('auto mode pays its own fee when the relay refuses to sponsor (per-sender quota)', async () => {
  // First settle: the relay's quota is spent (nothing broadcast). The MCP gives the cap
  // back, fetches a fresh 402 and re-signs unsponsored; the receipt says so.
  let settles = 0;
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.url.startsWith('/v2/accounts/')) return { json: { nonce: 4, balance: '0x0' } };
    if (req.url.startsWith('/extended/v1/address/')) return { json: { results: [] } };
    if (req.headers['payment-signature']) {
      settles += 1;
      if (settles === 1) {
        return { status: 402, json: { payment_status: 'rejected',
          error_reason: 'sponsor_rejected: Sponsorship limit reached: this user has already used 5 of 5 sponsored transactions.' } };
      }
      return { json: { result: { ok: true }, payment: { tx_hash: 'cd'.repeat(32), network: 'stacks-testnet' } } };
    }
    return { status: 402, json: { ...stacksChallenge(), payment_id: settles === 0 ? 'pid-stx-1' : 'pid-stx-2' } };
  });
  const { replies, stderr } = await callOnce(g.url, { env: stacksEnv(g.url) });
  g.server.close();

  const out = JSON.parse(textOf(replies[0]));
  assert.equal(out.ok, true);
  assert.equal(out.receipt.sponsored, false);
  assert.equal(out.receipt.session_spent_usd, '0.01');            // counted once, not twice
  const paid = g.seen.filter((r) => r.headers['payment-signature']).map(decodeHeader);
  assert.equal(paid.length, 2);
  assert.equal(paid[0].payload.sponsored, true);
  assert.equal(paid[1].payload.sponsored, false);
  assert.equal(paid[1].payment_id, 'pid-stx-2');                   // a fresh challenge, not a replay
  const tx2 = Buffer.from(paid[1].payload.signedTransaction, 'hex');
  assert.equal(tx2[5], 0x04);
  assert.equal(tx2.readBigUInt64BE(35), 3000n);
  assert.match(stderr, /sponsorship refused .* paying the STX fee instead/);
});

test('AGENTPAY_STACKS_SPONSORED=1 stops with a clear error when the relay refuses', async () => {
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.url.startsWith('/v2/accounts/')) return { json: { nonce: 4, balance: '0x0' } };
    if (req.url.startsWith('/extended/v1/address/')) return { json: { results: [] } };
    if (req.headers['payment-signature']) {
      return { status: 402, json: { payment_status: 'rejected', error_reason: 'sponsor_rejected: Sponsorship limit reached' } };
    }
    return { status: 402, json: stacksChallenge() };
  });
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url, { AGENTPAY_STACKS_SPONSORED: '1' }) });
  g.server.close();
  const text = textOf(replies[0]);
  assert.match(text, /Stacks payment rejected .*Sponsorship limit reached/);
  assert.match(text, /Sponsorship is required/);
  assert.equal(g.seen.filter((r) => r.headers['payment-signature']).length, 1);
});

test('a Base receipt is returned with the result too', async () => {
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.headers['payment-signature']) {
      return { json: { result: { verdict: 'ok' }, payment: { tx_hash: '0x' + 'ee'.repeat(32), network: 'base-mainnet' } } };
    }
    return { status: 402, json: challenge() };
  });
  const { replies } = await callOnce(g.url);
  g.server.close();
  const out = JSON.parse(textOf(replies[0]));
  assert.equal(out.verdict, 'ok');
  assert.equal(out.receipt.network, 'base-mainnet');
  assert.equal(out.receipt.session_spent_usd, '0.01');
  assert.match(out.receipt.explorer_url, /basescan\.org\/tx\/0xee/);
});

test('a rejected Stacks settle that never broadcast gives the cap back; the next call re-signs', async () => {
  let settles = 0;
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.url.startsWith('/v2/accounts/')) return { json: { nonce: 4, balance: '0x0' } };
    if (req.url.startsWith('/extended/v1/address/')) return { json: { results: [] } };   // nonce not on chain
    if (req.headers['payment-signature']) {
      settles++;
      return settles === 1
        ? { status: 402, json: { payment_status: 'rejected', error_reason: 'sponsor_rejected: cap exceeded' } }
        : { json: { result: { ok: true }, payment: { tx_hash: RELAYED } } };
    }
    return { status: 402, json: stacksChallenge() };
  });
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url), calls: 2 });
  g.server.close();
  assert.match(textOf(replies[0]), /rejected .*nothing was broadcast, the cap is unchanged/);
  const out = JSON.parse(textOf(replies[1]));
  assert.equal(out.receipt.session_spent_usd, '0.01');   // only the second settle counted
  assert.equal(settles, 2);
});

test('an uncertain Stacks settle is redeemed on the next call instead of paying twice', async () => {
  let settles = 0;
  const g = await fakeGateway(stacksRoutes(() => {
    settles++;
    return settles === 1
      ? { status: 503, json: { payment_status: 'uncertain', error_reason: 'relay_accepted_pending_confirmation', txid: RELAYED } }
      : { json: { result: { ok: true }, payment: { tx_hash: RELAYED } } };
  }));
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url), calls: 2 });
  g.server.close();
  assert.match(textOf(replies[0]), /not confirmed .*do not sign a new one/);
  const out = JSON.parse(textOf(replies[1]));
  assert.equal(out.ok, true);
  assert.equal(out.receipt.tx_hash, RELAYED);
  assert.equal(out.receipt.session_spent_usd, '0.01');   // booked once
  const headers = g.seen.filter((r) => r.headers['payment-signature']).map(decodeHeader);
  assert.equal(headers.length, 2);
  assert.equal(headers[0].payload.txid, headers[1].payload.txid);   // same signed bytes
});

test('session_cap reports and lowers the cap; raising above the ceiling is refused', async () => {
  const g = await fakeGateway(stacksRoutes(() => ({ json: { result: { ok: true }, payment: { tx_hash: RELAYED } } })));
  const { replies } = await callOnce(g.url, {
    env: stacksEnv(g.url),
    sequence: [
      { name: 'session_cap', arguments: {} },
      { name: 'session_cap', arguments: { max_usd: 0.005 } },
      { name: 'pre_trade_check', arguments: { symbol: 'BTC' } },
      { name: 'session_cap', arguments: { max_usd: 5 } },
    ],
  });
  g.server.close();
  const first = JSON.parse(textOf(replies[0]));
  assert.equal(first.cap_usd, '0.1');
  assert.equal(first.wallets.stacks, STACKS_ADDR);
  assert.equal(first.stacks_sponsored, 'auto');
  assert.equal(JSON.parse(textOf(replies[1])).cap_usd, '0.005');
  assert.match(textOf(replies[2]), /Budget cap/);
  assert.match(textOf(replies[3]), /above the configured ceiling/);
  assert.equal(g.seen.filter((r) => r.headers['payment-signature']).length, 0);
});

test('with a Stacks key and a Base-only 402, the call settles on Base', async () => {
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.headers['payment-signature']) return { json: { result: { ok: true }, payment: { tx_hash: '0x' + 'ee'.repeat(32), network: 'base-mainnet' } } };
    return { status: 402, json: challenge() };
  });
  const { replies, stderr } = await callOnce(g.url, { env: stacksEnv(g.url) });
  g.server.close();
  assert.equal(JSON.parse(textOf(replies[0])).receipt.network, 'base-mainnet');
  assert.match(stderr, /offers no Stacks option — settling on Base/);
});

// ── an underfunded Stacks wallet is caught before anything is signed ─────────

const SBTC_TESTNET = 'SN3VMHXEN64ZZF71JQ5VESXDWTR301XTTXGF4J8F1.sbtc-token::sbtc-token';
const bothRails = () => ({ ...stacksChallenge(),
  payment_options: { ...stacksChallenge().payment_options, ...challenge().payment_options } });

/** Routes for the pre-check tests: a balances read worth `sats`, a 402 from `make402`. */
function balanceRoutes(sats, make402, onSettle) {
  return (req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.url.endsWith('/balances')) {
      return { json: { fungible_tokens: sats === null ? {} : { [SBTC_TESTNET]: { balance: String(sats) } } } };
    }
    if (req.url.startsWith('/v2/accounts/')) return { json: { nonce: 4, balance: '0x0' } };
    if (req.headers['payment-signature']) return onSettle(req);
    return { status: 402, json: make402() };
  };
}
const baseSettled = () => ({ json: { result: { ok: true }, payment: { tx_hash: '0x' + 'ee'.repeat(32), network: 'base-mainnet' } } });

test('a Stacks wallet short of sBTC hands the call to Base before signing a Stacks tx', async () => {
  const g = await fakeGateway(balanceRoutes(2, bothRails, baseSettled));
  const { replies, stderr } = await callOnce(g.url, { env: stacksEnv(g.url) });
  g.server.close();
  const out = JSON.parse(textOf(replies[0]));
  assert.equal(out.receipt.network, 'base-mainnet');
  assert.equal(out.receipt.session_spent_usd, '0.01');
  const paid = g.seen.filter((r) => r.headers['payment-signature']);
  assert.equal(paid.length, 1);
  assert.equal(decodeHeader(paid[0]).payload.signedTransaction, undefined);   // no Stacks tx left the process
  assert.match(stderr, /Stacks wallet holds 2 sats of sBTC, 'pre_trade_check' costs 10 — settling on Base instead/);
  assert.doesNotMatch(stderr, /offers no Stacks option/);
});

test('a wallet that never held sBTC counts as empty', async () => {
  const g = await fakeGateway(balanceRoutes(null, bothRails, baseSettled));
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url) });
  g.server.close();
  assert.equal(JSON.parse(textOf(replies[0])).receipt.network, 'base-mainnet');
});

test('AGENTPAY_PREFER_CHAIN=stacks refuses a short wallet instead of moving to Base', async () => {
  const g = await fakeGateway(balanceRoutes(2, bothRails, baseSettled));
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url, { AGENTPAY_PREFER_CHAIN: 'stacks' }), calls: 2 });
  g.server.close();
  const text = textOf(replies[0]);
  assert.match(text, /holds 2 sats of sBTC and this call costs 10; nothing was signed, the cap is unchanged/);
  assert.match(text, /AGENTPAY_PREFER_CHAIN=stacks is set, so Base is not used/);
  assert.match(text, new RegExp(`fund ${STACKS_ADDR} with sBTC`));
  assert.equal(g.seen.filter((r) => r.headers['payment-signature']).length, 0);
  assert.match(textOf(replies[1]), /nothing was signed/);   // and the cap was not touched: same refusal again
});

test('a short Stacks wallet with no Base option refuses without signing', async () => {
  const g = await fakeGateway(balanceRoutes(0, stacksChallenge, baseSettled));
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url) });
  g.server.close();
  assert.match(textOf(replies[0]), /holds 0 sats of sBTC and this call costs 10; nothing was signed/);
  assert.doesNotMatch(textOf(replies[0]), /AGENTPAY_PREFER_CHAIN/);
  assert.equal(g.seen.filter((r) => r.headers['payment-signature']).length, 0);
});

test('a funded Stacks wallet still settles on Stacks when Base is offered too', async () => {
  const g = await fakeGateway(balanceRoutes(10, bothRails,
    () => ({ json: { result: { ok: true }, payment: { tx_hash: RELAYED, network: 'stacks-testnet' } } })));
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url) });
  g.server.close();
  assert.equal(JSON.parse(textOf(replies[0])).receipt.network, 'stacks-testnet');
});

test('a balance read that fails does not block the Stacks payment', async () => {
  const g = await fakeGateway((req) => {
    if (req.url.endsWith('/balances')) return { status: 503, json: {} };
    return stacksRoutes(() => ({ json: { result: { ok: true }, payment: { tx_hash: RELAYED, network: 'stacks-testnet' } } }))(req);
  });
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url) });
  g.server.close();
  assert.equal(JSON.parse(textOf(replies[0])).receipt.network, 'stacks-testnet');
});

test('a Stacks payment mined and aborted says so, gives the cap back and names the wallet to fund', async () => {
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.url.startsWith('/v2/accounts/')) return { json: { nonce: 4, balance: '0x0' } };
    if (req.url.includes('/transactions?')) return { json: { results: [{ nonce: 4, tx_status: 'abort_by_post_condition' }] } };
    if (req.url.startsWith('/extended/v1/address/')) return { json: { results: [] } };
    if (req.headers['payment-signature']) return { status: 402, json: { payment_status: 'rejected', error_reason: 'abort_by_post_condition' } };
    return { status: 402, json: stacksChallenge() };
  });
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url) });
  g.server.close();
  const text = textOf(replies[0]);
  assert.match(text, /rejected \(abort_by_post_condition\); the transaction was mined and aborted, no sBTC moved, the cap is unchanged/);
  assert.match(text, new RegExp(`fund ${STACKS_ADDR} with sBTC`));
});

// ── required inputs and tool-list refresh ───────────────────────────────────

test('a priced call with a required input missing is refused before anything is signed', async () => {
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    return { status: 402, json: { ...challenge(), required_parameters: ['symbol'],
                                  missing_parameters: ['symbol'],
                                  suggested_parameters: { symbol: 'ETH', side: 'long', size_usd: 10000 } } };
  });
  const { replies } = await callOnce(g.url, { args: {} });
  g.server.close();

  const result = replies[0].result;
  assert.equal(result.isError, true);
  assert.deepEqual(result.structuredContent.missing, ['symbol']);
  assert.equal(result.structuredContent.charged, false);
  assert.equal(result.structuredContent.suggested_parameters.symbol, 'ETH');
  assert.match(result.content[0].text, /needs: symbol/);
  assert.equal(g.seen.filter((r) => r.headers['payment-signature']).length, 0);
});

test('a 400 for missing inputs on an in-band payment says nothing was charged', async () => {
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    return { status: 400, json: { error: 'missing_required_parameters', tool: 'pre_trade_check',
                                  missing: ['symbol'], charged: false,
                                  suggested_parameters: { symbol: 'ETH' } } };
  });
  const payment = { x402Version: 2, accepted: { network: 'eip155:8453' },
                    payload: { authorization: { from: '0x' + 'ab'.repeat(20) } } };
  const { replies } = await callOnce(g.url, { sequence: [
    { name: 'pre_trade_check', arguments: {}, _meta: { 'x402/payment': payment } }] });
  g.server.close();

  const result = replies[0].result;
  assert.equal(result.isError, true);
  assert.deepEqual(result.structuredContent.missing, ['symbol']);
  assert.match(result.content[0].text, /Nothing was charged/);
});

test('the tool list is refreshed after its TTL, so a gateway deploy reaches a running server', async () => {
  let lists = 0;
  const g = await fakeGateway((req) => {
    if (req.url !== '/tools') return { status: 500, json: {} };
    lists += 1;
    return { json: { tools: [{ name: lists === 1 ? 'old_tool' : 'new_tool', description: 'x',
                               price_usdc: '0', parameters: { type: 'object', properties: {} } }] } };
  });
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'agentpay-mcp-'));
  const child = spawn(process.execPath, [BIN], {
    env: { ...process.env, AGENTPAY_GATEWAY_URL: g.url, AGENTPAY_TOOLS_TTL_MS: '200',
           AGENTPAY_WALLET_PATH: path.join(dir, 'w.json') },
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  let out = '';
  child.stdout.on('data', (d) => { out += d; });
  const send = (m) => child.stdin.write(JSON.stringify(m) + '\n');
  const reply = (id) => new Promise((resolve) => {
    const deadline = setTimeout(() => resolve(null), 6000);
    const tick = setInterval(() => {
      const got = parse(out).find((m) => m.id === id);
      if (got) { clearTimeout(deadline); clearInterval(tick); resolve(got); }
    }, 50);
  });
  send({ jsonrpc: '2.0', id: 1, method: 'initialize',
         params: { protocolVersion: '2024-11-05', capabilities: {},
                   clientInfo: { name: 'test', version: '0' } } });
  send({ jsonrpc: '2.0', method: 'notifications/initialized', params: {} });
  send({ jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} });
  const first = await reply(2);
  await new Promise((r) => setTimeout(r, 400));
  send({ jsonrpc: '2.0', id: 3, method: 'tools/list', params: {} });
  const second = await reply(3);
  child.kill();
  g.server.close();
  fs.rmSync(dir, { recursive: true, force: true });

  const names = (r) => (r?.result?.tools || []).map((t) => t.name);
  assert.ok(names(first).includes('old_tool'));
  assert.ok(names(second).includes('new_tool') && !names(second).includes('old_tool'));
  // The client is told to list again, without having asked.
  assert.ok(parse(out).some((m) => m.method === 'notifications/tools/list_changed'));
});

// ── a refusal before settlement must not keep the Stacks nonce ──────────────

test('a Stacks payment refused with a 400 releases its nonce and the booked spend', async () => {
  // First settle: the gateway refuses before broadcasting, with no payment_status.
  // The next call must sign at the chain nonce again, not one ahead.
  let settles = 0;
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.url.startsWith('/v2/accounts/')) return { json: { nonce: 4, balance: '0x0' } };
    if (req.url.startsWith('/extended/v1/address/')) return { json: { results: [] } };
    if (req.headers['payment-signature']) {
      settles += 1;
      if (settles === 1) return { status: 400, json: { detail: 'bad request body' } };
      return { json: { result: { verdict: 'ok' }, payment: { tx_hash: RELAYED, network: 'stacks-testnet' } } };
    }
    return { status: 402, json: stacksChallenge() };
  });
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url), calls: 2 });
  g.server.close();

  assert.match(textOf(replies[0]), /nothing was broadcast, the cap is unchanged/);
  const out = JSON.parse(textOf(replies[1]));
  assert.equal(out.verdict, 'ok');
  assert.equal(out.receipt.session_spent_usd, '0.01');          // the refused one is not counted

  const signed = g.seen.filter((r) => r.headers['payment-signature']);
  assert.equal(signed.length, 2);
  for (const req of signed) {
    const tx = Buffer.from(decodeHeader(req).payload.signedTransaction, 'hex');
    assert.equal(tx.readBigUInt64BE(27), 4n);                   // same nonce both times
  }
});

test('a pending Stacks payment is re-sent with the parameters of the new call', async () => {
  let settles = 0;
  const g = await fakeGateway((req) => {
    if (req.url === '/tools') return { json: toolsList };
    if (req.url.startsWith('/v2/accounts/')) return { json: { nonce: 4, balance: '0x0' } };
    if (req.headers['payment-signature']) {
      settles += 1;
      if (settles === 1) return { status: 503, json: { payment_status: 'uncertain', txid: RELAYED } };
      return { json: { result: { verdict: 'ok' }, payment: { tx_hash: RELAYED, network: 'stacks-testnet' } } };
    }
    return { status: 402, json: stacksChallenge() };
  });
  const { replies } = await callOnce(g.url, { env: stacksEnv(g.url), sequence: [
    { name: 'pre_trade_check', arguments: { symbol: 'BTC' } },
    { name: 'pre_trade_check', arguments: { symbol: 'STX' } }] });
  g.server.close();

  assert.equal(JSON.parse(textOf(replies[1])).verdict, 'ok');
  const signed = g.seen.filter((r) => r.headers['payment-signature']);
  assert.equal(signed.length, 2);
  assert.equal(signed[0].headers['payment-signature'], signed[1].headers['payment-signature']);
  assert.equal(JSON.parse(signed[1].body).parameters.symbol, 'STX');
});

