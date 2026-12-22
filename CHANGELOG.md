# Changelog

All notable changes to **agentpay-x402** (the `agentpay` Python SDK).
Format loosely follows [Keep a Changelog](https://keepachangelog.com/); this
project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

MCP server 2.9.5: dependencies updated to clear every open `npm audit`
advisory (`@modelcontextprotocol/sdk` 1.32.2, `express` 5.2 and their
transitive packages). The package now requires Node 20 or newer.

MCP server 2.9.7: a priced tool called without a way to pay now answers in
plain words: the price, that nothing was charged, and the one route that fits
the client (the hosted connector cannot pay; a local install lists the three
steps to turn paid mode on). The sentence is its own text block after the x402
payment request, which is unchanged.

MCP server 2.9.6: the Base signer only authorizes USDC on Base (or Base
Sepolia). A 402 that names another token or another chain is refused before
anything is signed. The spend cap counts micro-USDC, so it gave no protection
for any other token.

MCP server 2.9.6: a Stacks wallet that cannot cover a paid call
is caught before anything is signed. With `AGENTPAY_PREFER_CHAIN` unset the
call settles on Base instead; with it set to `stacks` the call is refused with
a funding hint. A Stacks payment that was mined and aborted is reported as
such, where the message used to say nothing was broadcast.

## [0.5.3] — 2026-12-07

Also MCP server 2.9.4: the stdio server tells the client when the gateway's
tool list changes (`notifications/tools/list_changed`), so a removed tool
stops being offered without a restart. Package description and keywords name
Stacks and `verified_route`.

### Added (SDK)
- `Session.call(url, method="GET")` calls an x402 URL with GET straight away,
  for sellers that answer POST with a free 200 and charge on GET.
- A 200 that asked for no payment is marked on the result:
  `payment.paid` is `False`, with amount `0` and no transaction.

### Changed (gateway, affects every client)
- **Paid calls must state their required inputs.** `pre_trade_check` needs
  `symbol`, `verified_route` needs `need`, `session_create` needs `max_spend`.
  A paid call without them gets a 400 with `missing` and
  `suggested_parameters` before anything settles; resend the same payment
  with those parameters. Unpaid calls still get the 402, which now carries
  the same suggestion. Classic Stellar payments keep the old defaults.

### Removed (gateway)
- `dune_query` is gone. On the gateway's Dune plan it could not execute a
  query or read a cached result, so every call failed. 21 tools remain, 16
  of them free.

### Changed (prober)
- The prober pays the providers `verified_route` recommends: it buys one
  pick per need each sweep (`PROBER_PICK_NEEDS`, "none" to turn off), reads
  the picks paid calls returned in the last week from the gateway's gated
  queue, and reads the ledger's recommendations from where they are stored.
  A pick whose delivery is already confirmed is not probed again.
- The gateway holds each paid `verified_route` pick (no payer) and writes
  them in batches to `route_picks` (`db/migrations/route_picks.sql`).

### Changed (gateway, free tools)
- `crypto_news` reads the Cointelegraph and Decrypt feeds (Reddit refuses
  the gateway). Headlines carry `title`, `url`, `source`, `published_at` and
  `summary`; `sentiment`, `score` and the `filter` parameter are gone.
  `matched: false` means no headline named the tokens asked for.
- `web_search` needs `JINA_API_KEY` on the gateway (Jina Search no longer
  answers without one) and says so when it is missing. `url_reader` sends
  the key when set.
- CoinGecko prices are cached for a minute and retried once on a 429.
- `whale_activity` answers with an error when it has no price, instead of
  an unfiltered list.
- `/tools` serves `returns`, `use_when`, `avoid_when`, `triggers` and the
  response example from the registry, not from a stored older copy.


### Changed (gateway, `verified_route`)
- `survivors` holds the top 10 providers that match the need instead of
  every vetted provider (the full list had grown to about 2.3 MB). Pass
  `all_survivors: true` for the full list. `catalog.survivors_returned`
  says how many came back; the other `catalog` counts still cover the whole
  catalog.

### Changed (MCP server 2.9.3)
- Results over 8 KB are returned as compact JSON instead of indented.
- A gateway result that is an `error` object is returned with `isError`.

### Fixed (MCP server 2.9.2)
- A Stacks payment the gateway refuses before settling (any 4xx) releases
  its nonce and the booked spend once the chain confirms it never went out.
  Before, the next payment was signed one nonce ahead and waited in the
  mempool behind a nonce that was never broadcast.
- A pending Stacks payment is re-sent with the parameters of the call being
  made, not the ones it was first sent with.

### Changed (MCP server 2.9.1)
- The gateway's tool list is refreshed every 10 minutes
  (`AGENTPAY_TOOLS_TTL_MS`), so a gateway deploy reaches a running server.
- A priced call that leaves out a required input answers with a tool error
  naming it and the suggested defaults, before anything is signed.

## [0.5.2] — 2026-11-09

**Sponsored Stacks payments, with a fallback when the relay says no.**

### Added
- **Sponsored Stacks payments** — when the 402 carries
  `payment_options.stacks.sponsorship`, the wallet signs the SIP-005
  sponsored variant with fee 0 and the gateway's relay pays the STX fee, so
  an sBTC-only wallet can pay. `AgentWallet(stacks_sponsored=)` /
  `STACKS_SPONSORED` (`auto` default, `1` requires it, `0` never). The
  settled leg and `SettlementUncertain.tx_hash` carry the relay's on-chain
  txid; redemption resolves it by (sender, nonce) when the relay never
  named it.
- `GatewayUnavailable` — raised by `Session.call()` when the gateway does
  not answer the registry lookup (a connection error, a timeout, or a 5xx,
  after one retry). Carries the cause. Nothing is signed or paid.

- **Own-fee fallback after a sponsorship refusal.** The relay may cap
  sponsored transactions per sender. When the gateway answers `rejected`
  with a sponsorship-limit reason, nothing was broadcast: in `auto` mode
  the client zeroes the leg (`state: sponsor_refused_resigned`), requests a
  fresh 402 and re-signs the same call once with its own STX fee.
  `stacks_sponsored=True` raises `PaymentFailed` instead of paying.
  `AgentWallet.build_stacks_payment(..., sponsored=)` overrides the wallet
  preference for one transaction.

### Changed
- `ToolNotFound` is raised only on an actual 404 from the gateway. A lookup
  that timed out used to raise it too, sending the caller to fix a name that
  was not wrong. `estimate()`, `tool_cost()` and `tool_cost_usd()` keep
  answering "unknown" / `None` when the gateway does not answer.

## [0.5.1] — 2026-09-13

**Spending rules and the money-path fixes from the full-codebase review.**
The daily flagship agent runs on this release; 0.5.0 predates the spending
rules and the `Session` arguments below.

### Added
- **Spending rules beyond the cap, on every rail** —
  `Session(allowed_recipients=, max_per_call=, approve_above=, approver=)`.
  Checked against the 402 (the payee and amount that would be signed)
  before anything is signed, on Base, Stellar and Stacks; `max_per_call`
  also refuses on the registry quote. Refusals raise `PolicyRejected` /
  `ApprovalRequired` (subclasses of `BudgetExceeded`) carrying the rule,
  chain, payee and amount.
- **Receipt anomalies** — `spending_summary()["anomalies"]` /
  `Session.anomalies()`: policy refusals, approval holds, the same paid call
  repeated three or more times, a single call taking half the cap,
  unconfirmed legs, failed paid legs.
- **sBTC balance** — `AgentWallet.get_sbtc_balance()` (sats, from Hiro;
  `RuntimeError` when the API is unreachable, never a silent 0) and
  `get_sbtc_balance_usd(btc_usd_rate)`; `budget_policy(balance_usd=…)` is
  the rail-neutral spelling of the balance ceiling.
- `examples/stacks_policy_demo.py` — the rules refusing sBTC payments
  against the live gateway, then one approved settlement.

### Changed
- **The Base leg pays canonical USDC only.** Every dollar bound in the SDK
  divides the atomic amount by 1e6, which is true of USDC and nothing else;
  the leg nonetheless signed for whatever asset the 402 named. The asset is
  pinned per chain (`eip155:8453`, `eip155:84532`) and a 402 naming another
  contract is refused with `UnsupportedChainPayment`. A seller listing a
  bridged or proxy USDC comes back unsupported rather than paid; add the
  asset to the pinned map deliberately rather than widen the check.
- **An external Stellar option is payable on this wallet's network only.**
  The issuer and Horizon are fixed when the wallet is built, so a mainnet
  wallet "paying" a testnet seller sent real USDC nobody could recover; the
  option is now not selectable.
- **`max_per_tool` binds external-URL legs** against what the 402 asks for,
  as its docstring always said. A URL leg that crosses the per-tool cap now
  raises `BudgetExceeded` before signing instead of after the call that
  crossed it.
- **`allowed_recipients` compares EVM addresses case-insensitively** (EIP-55
  casing is cosmetic; the exact comparison refused every call for anyone who
  allowlisted the spelling their explorer showed). Stellar and c32 addresses
  stay exact.
- **`approve_above` fails closed** on an unparseable 402 amount, as
  `max_per_call` already did.
- A Base option is settleable only when its network resolves to Base
  mainnet or sepolia (the CAIP-2 ids or the `base`, `base-mainnet`,
  `base-sepolia`, `base-testnet` names); other strings starting with `base`
  are not Base.

### Fixed
- **A Stacks re-quote re-runs the spending rules.** A stale-nonce rejection
  makes the SDK ask for a fresh 402, which can name another recipient or sit
  on the other side of the approval threshold; only the cap was re-checked.
  `allowed_recipients`, `max_per_call` and `approve_above` now run again on
  the new quote before it is signed.
- **Concurrent calls can no longer exceed the cap by the overpay
  tolerance.** Other in-flight holds are counted at what they are permitted
  to spend, not at their quote; an exact-fit single call still passes.
- **`StacksKeypair` no longer prints the private key in its repr.** It is a
  local in the signing frames, so a crash reporter or rich traceback would
  have shipped the key.
- The faucet and register error paths report the response's key names
  rather than the body that holds the secret.
- An option with no `payTo` is skipped at selection instead of being
  selected, held and then raising — which leaked the hold for the life of
  the session.
- An unreadable `amount_usdc` in a 402 is a `PrePaymentError`, not a bare
  `decimal.InvalidOperation`.

## [0.5.0] — 2026-09-11

**Stacks sBTC on mainnet.** `pip install "agentpay-x402[stacks]"` and the
one-liner `quickstart(stacks_key="…", prefer_chain="stacks")` pay tools in
sBTC against `agentpay.tools` — sign-don't-broadcast, hard USD cap, receipts
chain-verified on the public ledger. Three mainnet receipts settled before
release (`30689b5e…`, `d1de1a79…`, `59ce7014…`); the daily flagship agent
runs on the same rail. Everything below is the M2 hardening that went in
between 0.4.0 (testnet) and this release.

### Fixed
- **Stacks confirmation never seen** — the gateway polled Hiro at
  `/extended/v1/tx/<txid>` without `0x`; Hiro answers that with a 302 the
  client did not follow, so every settle ended "uncertain" even after the
  tx confirmed. The poll asks for the `0x` form (found on the first mainnet
  settle, txid `30689b5e…`).
- **Uncertain reply swallowed by Cloudflare** — the gateway's uncertain
  settle answered 502, which Cloudflare replaces with its own HTML page in
  front of `agentpay.tools`; the SDK saw no JSON. It is 503 now, and a
  5xx without a body on redeem keeps the redeem context instead of failing.
- **Refund contract reply was a 502** — the same Cloudflare replacement as
  above hid the `refund_pending` body from the SDK on `agentpay.tools`; it
  is a 500 now (`payment_status` unchanged).
- **A gateway's `rejected` alone no longer zeroes a Stacks leg** — the SDK
  checks Hiro first; unless the tx is unknown or aborted on-chain the spend
  stays recorded and the call ends `SettlementUncertain` (redeemable).
  The gateway also stops treating `dropped_*` as definitive.
- **Stacks settle wall time is bounded** — `STACKS_SETTLE_DEADLINE_S`
  (75 s) turns a slow broadcast+confirm into a structured `uncertain`
  before the edge's 100 s cut can strip the body.
- `LEDGER_FLAGSHIP_ADDRESSES` rejected Stacks addresses (`SP…`/`ST…`), so a
  Stacks payer's receipts could never reach `/ledger`.
- **Stacks signing with a raw 64-hex key** — the presign sighash cleared the
  origin condition with the compressed key-encoding byte regardless of the
  key, so uncompressed keys produced signatures the node rejected
  (`SignatureValidation`). The sighash now keeps the key's own encoding;
  both encodings are fixture-tested byte-for-byte against stacks.js.

### Added
- **`pip install "agentpay-x402[stacks]"`** — the Stacks extra (the core
  install already carries the signing dependency; the extra mirrors `[base]`).
- **`quickstart(stacks_key=…, prefer_chain="stacks")`** — a Stacks-only
  wallet skips registration and needs no Stellar secret; the session exposes
  `stacks_public_key`.
- **Flagship analyst on the Stacks rail** — `FLAGSHIP_STACKS_KEY` puts the
  daily cron's gateway-paid calls on sBTC (`FLAGSHIP_RAIL` pins `stacks`,
  `base`, or alternates by day); an uncertain settle is redeemed once the
  transaction confirms instead of being dropped; the Bazaar keepalive and
  external x402 sellers stay on Base. `/ledger.json` names the Stacks payer
  under `wallets.stacks`.
- `agentpay._stacks_tx.verify_origin_signature(signed_tx)` — pure check that
  a signed transaction's origin signature recovers to its signer; the
  gateway runs it before consuming replay state or broadcasting.
- **`Session.redeem(exc)` / `AgentPayClient.redeem(exc)`** — finish a Stacks
  call that ended in `SettlementUncertain`: wait for the transaction to
  confirm, then re-present the identical signed payment; the gateway
  delivers exactly once per txid. `SettlementUncertain.redeem_ctx` carries
  what `redeem` needs.
- **Stacks mainnet** — `AgentWallet(network="mainnet", stacks_key=…)` pays
  sBTC on `stacks:1` against `agentpay.tools`; see `docs/stacks-mainnet.md`.
  `examples/stacks_m1_demo.py` takes `STACKS_NETWORK=mainnet`.
- **`Session.redeem_txid(txid, tool, params)`** /
  `AgentPayClient.uncertain_from_txid` — redeem an uncertain Stacks settle
  from the txid alone when the signing process is gone: the signed bytes
  come from Hiro and the memo is the challenge id. `_stacks_tx.memo_of`.
  The demo takes `STACKS_REDEEM_TXID=<txid>`.
- `tools/stacks_derive_key.py` — derive `STACKS_AGENT_KEY` from a Leather
  24-word Secret Key (`m/44'/5757'/0'/0/<account>`), hidden prompt, key
  written only with `--print-key`; tested against `@stacks/wallet-sdk`.

### Changed
- The STX fee a 402 suggests is clamped to `STACKS_MAX_FEE_MICROSTX`
  (0.05 STX; env can only lower it) before signing — a gateway cannot name
  the payer's fee freely.
- **Review lows:** the memo must equal the challenge id cut to 34
  bytes (a prefix rule let a 1-byte memo bind any id); the client floor
  rate is $20,000 on mainnet ($10,000 testnet, raise-only); the gateway
  quotes Hiro's medium fee tier capped at 20,000 µSTX; a replay-store
  outage before broadcast answers `rejected` with a re-sign hint (the SDK
  verifies absence on Hiro first) instead of an unfulfillable "retry the
  same proof"; the in-memory txid guard is bounded; `import os` moved to
  module scope.

## [0.4.0] — 2026-08-22

### Added
- **Stacks sBTC settlement (testnet)** — the SDK can now pay x402 challenges
  in sBTC over the Stacks rail. Opt-in only: `chain="stacks"` per call or
  `Session(prefer_chain="stacks")`; it is never a silent default. The client
  **signs and never broadcasts** — the gateway broadcasts the client-signed
  transaction, so a hostile gateway can settle at most the signed amount
  (nonce serialization + definitive-rejection reset included). `AgentWallet`
  accepts `stacks_key=`, and Stacks-only wallets are supported (the Stellar
  secret is optional). USD→sats pricing is quoted at 402-issuance with an
  overpay tolerance, and the client-side safety floors
  (`STACKS_MIN_BTC_USD`, `STACKS_SATS_TOLERANCE`) are clamped tighten-only.
  Proven live on Stacks testnet (PoX-5):
  `sbtc-token::transfer` in tx
  `0xa5351bad31ed6bbcb57c0f9fcbcd997cc203b7011d62666176452edaed2d8c87`
  (block 82215) — settled from a $0.05-capped `Session`, with the matching
  over-cap call rejected before signing and zero value moved.

### Changed
- **BREAKING — tool substitution is now opt-in** (`Session(fallback=)`,
  default `"off"`). Previously the Session silently rerouted to the cheapest
  same-category tool when the named tool was over budget or failed before
  payment — and an unknown (typo'd) tool name silently billed an unrelated
  `category="data"` tool. Now: an unknown tool raises the new typed
  `ToolNotFound` (never `BudgetExceeded`, never a substitute — even with
  `fallback="auto"`); an over-budget call raises `BudgetExceeded`; a
  pre-payment failure surfaces instead of rerouting. Pass
  `fallback="auto"` to restore the old rerouting for budget-breach and
  pre-payment-failure cases (post-payment behaviour is unchanged: a leg is
  never retried with a second payment). Note on cap semantics under
  `fallback="auto"`: `max_per_tool` binds the tool actually called — a cap
  keyed to the requested name does not transfer to its substitute, so cap
  plausible substitutes by name too.

### Fixed
- **`accepted` now echoes the seller's accepts entry verbatim** (HIGH —
  unblocks ~half the paid x402 marketplace). The X-PAYMENT envelope's
  `accepted` block was reconstructed — normalized network, stringified
  amount, clamped timeout, plus injected `resource`/`mimeType` keys. Strict
  v2 middlewares deep-compare `accepted` against their own advertised entry;
  the injected keys alone produced `"No matching payment requirements"` and
  a fresh `402 {}` on every paid retry — a stable 7-seller rejection cluster
  across two prober sweeps (ApiToll, AgentUtility, GEDX402, Agent402, JMT,
  Otto AI, kadec0), with the reason hidden in the re-challenge's
  PAYMENT-REQUIRED header, which error truncation never surfaced. Root-caused
  live 2026-07-28: echoing the entry verbatim flips the rejecting sellers
  from matcher rejection straight to signature verification. Normalization
  (CAIP-2 network, amount-key tolerance, timeout clamp) still applies
  to the SIGNED authorization — only the declarative echo is verbatim, which
  tolerant subset-matchers accept identically. Note: `accepted.network` now
  carries the seller's own vocabulary (e.g. `"base"`), not normalized CAIP-2.
- **GET-served x402 resources were being called with no arguments** (HIGH).
  When the seller's 402 declared `input.method: GET`, the SDK retried
  with `client.get(url, headers=…)` and silently dropped the caller's `params`
  — so the resource was paid for, then called with nothing. Sellers answered
  with an error or an empty body and looked like non-deliverers. Live evidence:
  `x402.shizu.me/pdf` (`GET ?url=`) scored 0.0 delivery across three paid
  Prober probes while being a working service. Params are now merged into the
  query string (`_with_query`): explicit params already in the URL win, values
  are URL-encoded, non-scalars JSON-encoded, `None`s dropped. POST resources
  are unchanged, and the signed `resource` is still the query-stripped URL, so
  signature matching is unaffected.

## [0.3.1] — 2026-07-20

Regression-fix release for the 0.3.0 budget-cap hardening, from the 2026-07-20
review follow-up (findings F1/F2/F7). No API changes.

### Fixed
- **Tight budgets no longer fail deterministically** (F1, HIGH — regression
  introduced by the cap in 0.3.0). The client-side cap was computed
  *after* this call's own budget hold was placed, and `remaining_usd()`
  subtracts that hold — so the cap double-counted it:
  `min(remaining_before − price, 1.05·price)`. Exact-fit budgets
  (`max_spend == price`) always raised `BudgetExceeded`, and every session
  silently stranded its last call once remaining < 2× price. The cap now adds
  the call's own hold back (`_cap_excluding_hold`), computed under a single
  lock. The fallback fit check likewise no longer counts the original hold
  (`_would_exceed_excluding_hold`). Regression tests: exact-fit succeeds,
  last-call-exhausts-budget succeeds, concurrent exact-fit loser still fails
  closed.
- **Spend booking and hold release are now one atomic locked section** (F2).
  The `finally` previously released the hold and absorbed the client log under
  two separate lock acquisitions; in the gap a concurrent `call()` saw
  inflated remaining and could over-reserve by up to one leg price. New
  `_absorb_and_release()` mirrors the URL path's `_record_spend`.
- **No duplicate receipt rows when a fallback re-reserve fails** (follow-up
  low). The failed $0 leg was absorbed once before the fallback hold swap and
  again by the `finally` if the re-reserve raised; the absorbed entries are
  now cleared from the old client's log.
- **`agentpay.__version__` now matches the published version** (F7). The
  0.3.0 wheel self-reported `0.2.7` because only `pyproject.toml` was bumped.
  Both are now `0.3.1`, and a pre-publish test
  (`test_version_matches_pyproject`) fails the suite if they ever diverge.

## [0.3.0] — 2026-07-19

Breaking payment-safety release from the 2026-07 gateway code review. Every fix
below hardens the pay path against overspend, double-pay, and hostile 402s.
Callers on `>=0.2` that relied on the budget cap silently clamping the amount
must now handle `BudgetExceeded`. This is the first release to raise it.

### Security / Fixed — Gateway Code Review 2026-07, SDK cluster
- **Budget cap now binds the amount actually paid** (CRITICAL).
  `Session.call()` passes `max_spend = min(remaining budget, quoted price
  × 1.05)` into the client, which hard-fails **before** paying or signing if
  the 402 demands more. A gateway advertising $0.001 and demanding $0.50 in
  the 402 is now refused instead of paid. The Base `payment_options` amount
  is bound by the same cap before signing.
- **Spend is recorded at broadcast/auth-transmission time, not at HTTP 200**.
  A payment whose tool call then fails still counts against
  `spent()`/`remaining()` (call-log `state`: `paid_no_result`,
  `uncertain_settlement`, `refund_pending`). Pay-then-fail loops can no
  longer overspend the cap.
- **No fallback after funds move**. `Session.call()` only retries a
  fallback tool on the new typed `PrePaymentError` (nothing moved, no auth
  transmitted). Post-payment failures propagate — one `session.call()` can
  no longer pay twice.
- **Transmitted EIP-3009 authorizations are treated as potentially spent**.
  A non-200 after the signed auth left the wire no longer claims
  "no payment settled", never re-pays on Stellar, and records the spend as
  `uncertain_settlement`. Signing failures (pre-transmission) still fall
  back to Stellar as before.
- **`allowed_tools` / `max_per_tool` / `rate_limit` now apply to external
  x402 URLs**. Policy checks run in `Session.call()` before any
  routing, so URL targets (and `discover_and_call`) can no longer bypass the
  allowlist or per-tool caps.
- Server-controlled `maxTimeoutSeconds` is clamped to 600s before signing:
  a hostile 402 can no longer request a year-long `validBefore`.

### Changed (breaking)
- `AgentPayClient.call_tool` raises `BudgetExceeded` (was `ValueError`) when
  the 402 amount exceeds `max_spend`.
- New exported exception: `agentpay.PrePaymentError`.
- External x402 4xx rejections after auth transmission now read
  "…settlement uncertain, spend recorded…" (prober matcher updated).

### Added
- **x402 v2 `PAYMENT-REQUIRED` header fallback**. The SDK now reads the
  v2 header form in addition to the JSON body; an endpoint it cannot score is
  rejected rather than paid blindly.

### Concurrency / Fixed
- **Budget is reserved before payment under a re-entrant lock**. Two
  concurrent `session.call()`s can no longer both clear the cap check and jointly
  overspend — each reserves its slice up front. This also fixes a double-release
  bug: a failed fallback re-reservation returned the hold twice and drove the
  reserved total negative, letting concurrent calls exceed the cap
  (regression-tested).
- **Timed-out submits are polled for their result, not blindly retried**.
  A slow settle that lands after the client gives up is detected on
  poll instead of triggering a second send.
- Base settlement records the **signed** amount, not the amount advertised in the
  402 body.

## [0.2.7] — 2026-06-17

### Fixed
- **External x402 URLs now work against GET + query-param endpoints** (e.g.
  CoinMarketCap's keyless DEX x402 endpoints). Two fixes to `_call_x402_url`:
  - **Canonical resource**: the signed payment's `resource` now uses the URL the
    server declares in its 402 (`resource.url`), not our request URL with query
    params. Servers like CMC declare the bare path (`…/dex/search`) while we
    request `…?q=BNB`; signing the request URL caused a "resource in payment
    header does not match required resource" rejection (off-chain, no funds lost).
  - **HTTP method**: the flow was POST-only; GET-only resources answered 405 after
    payment. The probe now retries as GET on a 405, the server's method is read
    from the 402's `extensions.bazaar.info.input.method` (default POST), and the
    paid retry is issued with that method (GET → query params + `X-PAYMENT` header).
  Verified live: a $0.01 settle to CMC `dex/search` now returns DEX data. AgentPay's
  own POST tools are unaffected.

## [0.2.6] — 2026-06-11

### Changed
- Base-unavailable diagnostics: when a 402 offers Base but the wallet can't
  settle there, the SDK now says WHY (missing `[base]` extra / venv not
  activated / bad key) — both as a warning at fallback time and inside the
  `PaymentFailed` funding hint. Previously it silently degraded to Stellar
  and surfaced only the Stellar error.

## [0.2.5] — 2026-06-11

### Added
- **`Session.estimate_plan(steps, budget=None)`** — price a multi-tool plan
  before spending anything, via the gateway's new free `POST /v1/plan/estimate`.
  Returns per-step cost, total, fits-budget verdict (defaults to the session's
  remaining budget), and a cheaper same-category alternative per paid step.

### Changed
- `AgentWallet.get_usdc_balance()` now raises `RuntimeError` when Horizon is
  unreachable instead of returning `"0"` — an infra blip no longer silently
  clamps `budget_policy()` spend caps to zero. `"0"` strictly means an
  unfunded account or missing trustline.

### Fixed
- Underfunded errors also trigger the funding hint on Horizon's
  `Resource Missing` (unfunded account); ImportError during Base settlement
  now names the `[base]` extra to install.
- `BASE_AGENT_KEY` env var takes precedence over client-side key minting in
  `quickstart()`.

## [0.2.4] — 2026-06-11

### Added
- **`quickstart()` mints a Base/EVM wallet client-side** (when `eth_account`
  is installed, i.e. `pip install "agentpay-x402[base]"`). The default paid
  chain is Base, so the minted wallet now has a fundable `0x` address from the
  first call instead of dead-ending on a Stellar-only wallet. The secret never
  leaves the machine. New Session attributes: `base_public_key`,
  `base_secret_key` (set only when minted — save it to reuse the wallet).
- `POST /v1/agent/register` accepts `network="both"` and returns a `wallets`
  object with both a Stellar and a Base wallet (gateway-side, for raw-API agents).

### Changed
- Underfunded payment failures (`op_underfunded`, missing trustline, unfunded
  account) now raise `PaymentFailed` with the agent's own fundable address(es)
  in the message, instead of a bare Stellar result code.

## [0.2.3] — 2026-06-01

### Changed
- **Base is now the DEFAULT paid settlement chain; Stellar is the fallback.**
  Previously paid calls picked the *cheapest payable* option (which, with equal
  prices, leaned Stellar). Now both the named-tool path and external x402 URLs
  prefer Base/EIP-3009 (Mode A) when the wallet has a Base key and the 402 offers
  a Base option — the CDP-facilitator path that keeps AgentPay discoverable on
  Bazaar — and fall back to Stellar automatically otherwise.
- The **named-tool paid path now supports Base** (it was Stellar-only). Paid
  AgentPay tools settle gaslessly via EIP-3009 (`AgentPayClient._settle_base`),
  falling back to Stellar on any failure.

### Added
- **`prefer_chain` on `quickstart()` and `Session`** to pin the default chain
  (e.g. `prefer_chain="stellar"`). An explicit chain (per-call `chain=` or session
  `prefer_chain=`) is a hard requirement and raises `PaymentFailed` if unpayable;
  the implicit Base default degrades silently to Stellar.
- `DEFAULT_PAID_CHAIN = "base"` constant in `agentpay/_wallet.py`.

### Unchanged
- Free ($0) tools never settle on-chain and ignore the chain preference (they keep
  flowing through the x402 lifecycle for receipts/analytics).

## [0.2.2] — 2026-05-31

### Added
- **Settlement chain is observable.** `ToolResult.network` is now populated for
  every paid path (AgentPay tools and third-party x402 tools), and each
  `spending_summary()` breakdown row carries `network`. The auto-printed session
  summary shows the chain per call. (One receipt, every chain — in the data.)
- **Explicit chain selection** for external x402 URLs: `session.call(url, chain="base")`
  and a session default `Session(..., prefer_chain="stellar")`.

### Changed
- **Robust payment-option selection.** When a 402 offers multiple networks, the
  SDK normalizes the options and picks the **cheapest payable** by default (or the
  explicitly requested chain). Unpayable/unknown chains now raise a clear
  `PaymentFailed` that lists what the tool offers vs what the wallet can pay,
  instead of a cryptic parse error. AgentPay-native `payment_options` 402s reached
  via URL now return guidance ("call AgentPay tools by name").

## [0.2.1] — 2026-05-31

### Added
- **`ToolResult`** — `session.call()` now returns a dict subclass with
  `.data` (inner tool output), `.cost`, `.tx`, `.network`. Fully backward
  compatible: `r["result"]`, `r["payment"]` still work.
- **Numeric budget accessors** — `remaining_usd()`, `spent_usd()`,
  `tool_cost_usd()` return `Decimal` for safe comparisons; `would_exceed()` now
  accepts str/float/Decimal.

### Fixed
- **Exact float budget caps.** `max_spend=0.10` (float) is coerced through
  `Decimal(str(...))`, so it equals `Decimal("0.10")` exactly (no float drift).
  `"0.10"` and `Decimal("0.10")` continue to work.
- README quickstart no longer shows the broken `AgentWallet(network=...)` (missing
  `secret_key`) example.

## [0.2.0] — 2026-05-30

### Added
- **`quickstart()`** — zero-setup one-liner: registers an agent, mints a wallet,
  and returns a ready budget-capped `Session`. No keys, no funding, no human.
  Free tools work immediately. `quickstart(secret_key=..., base_key=...)` to
  bring your own wallet.
- **`budget_policy()` / `BudgetDecision`** — decide a session cap from a clear
  precedence (explicit → env → interactive → policy → default), clamped to the
  wallet balance, with an approval gate.
- **Base settlement** via off-chain EIP-3009 (gasless, CDP facilitator). Pay
  third-party x402 tools on Base without losing funds on a rejected call.
- **`[base]` optional extra** — `pip install "agentpay-x402[base]"` pulls
  `eth-account` + `x402[evm]`. Core install stays Stellar-only and light.

### Fixed
- Free tools ($0) work without a funded wallet: they flow through the x402
  lifecycle (for receipts/analytics) but skip on-chain settlement.

## [0.1.x]

Initial releases: `AgentWallet`, budget-aware `Session`, Stellar settlement,
`session.call()` for AgentPay tools and external x402 URLs, `discover()`,
`spending_summary()`, faucet wallet.

[0.3.0]: https://pypi.org/project/agentpay-x402/0.3.0/
[0.2.7]: https://pypi.org/project/agentpay-x402/0.2.7/
[0.2.3]: https://pypi.org/project/agentpay-x402/0.2.3/
[0.2.2]: https://pypi.org/project/agentpay-x402/0.2.2/
[0.2.1]: https://pypi.org/project/agentpay-x402/0.2.1/
[0.2.0]: https://pypi.org/project/agentpay-x402/0.2.0/
