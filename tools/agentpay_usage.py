#!/usr/bin/env python3
"""
agentpay_usage.py — "Is anyone actually using AgentPay?"

Reads the durable payment_logs table from Supabase and reports real usage,
filtering out our own test wallets. Every AgentPay call (free or paid) writes a
payment_logs row, so this is the source of truth — unlike /stats, whose counters
are in-memory and reset on every Railway redeploy.

What counts as a REAL user: a call from an agent_address that isn't ours. The
strongest signal is a POST /v1/session/create settle (tool_name=session_create)
from an unknown address — someone discovered AgentPay (e.g. via Bazaar) and
opened a paid session.

Setup: needs SUPABASE_URL + SUPABASE_KEY in ../.env (already present for the gateway).

Usage:
  python3 tools/agentpay_usage.py            # last 7 days
  python3 tools/agentpay_usage.py 30         # last 30 days
  python3 tools/agentpay_usage.py 7 --all    # include our own test traffic too
"""

import os
import sys
import json
import urllib.request
import urllib.parse
from collections import Counter
from datetime import datetime, timezone, timedelta

# ── Our own wallets / addresses — excluded from "real user" counts ─────────────
SELF_ADDRESSES = {
    a.lower() for a in [
        "0x3312c6BE066AaEa646813365328E1893a6a2c156",  # Base test agent / index_bazaar
        "GBCVQCNFWPM3GDO4GPT4YEQ42ZHPY67QTJA3WN5ERQIKQDXKBX62SLNJ",  # Stellar test agent (mainnet)
        "GBLYTV4ZME4CARIUVG2WC4LWQUB7HQVZ5W6IZNXLYEMTUYNX2QYOUMU7",  # Stellar test agent (testnet)
        "0xE8B25A72dD6aeF69515452a61AD231C7DF2843b7",  # Base gateway wallet
        "GB7THTEVT2T7CZQ5TFUOIQSI32XCJ7BHWS35OBTAI2V4FNL7BXZZ2GM2",  # Stellar gateway (mainnet)
        # Added 2026-07-17. Both were landing in "real" traffic and only stayed
        # out of the KPI by accident (their UAs happen to hit the generic-runtime
        # bucket). Change either client's UA and our own spend books as revenue.
        # The flagship analyst has one address per rail: it settles paid calls on
        # whichever rail FLAGSHIP_RAIL selects and uses the other identities for
        # free legs. All three are ours.
        "0xe1601C10B8d4DbF71E0c592B779520380174bc3A",  # Flagship analyst — Base
        "GAACF3K43CEWDO2BMOGT3K3GSETBINQFXZ3EQFJUWFLYNTCRHRAA3KVD",  # Flagship analyst — Stellar
        "SP27VCS0HWCMKEZE8ESRG8J95RN3BXX559KPNBWK5",  # Flagship analyst / M2 demo payer — Stacks mainnet
        "0x1111111111111111111111111111111111111111",  # free_v2_smoke.py test payer
        "0x28211bC4BA5c634B935fd3B89B8Ed4123c73248C",  # agentpaytools Basename owner (operator wallet)
        "0x0dAaDd5f797752B6e2C30Fb8a4B3485eCA0D61f5",  # Claude Desktop MCP (npx, paid mode) — operator testing
        "0x16294335ada38313101dff45237bf759b1200b46",  # OKX Agentic Wallet (email login) — operator
        "0x9ca7924f4b4264b8f1d99c5bb66ab64f0b311623",  # OKX Agentic Wallet (Google login, unused) — operator
    ]
}

# Third-party monitors that PAY to verify delivery. A settled paid call is
# otherwise the strongest "real buyer" signal, so these are pinned by address:
# a bare `node` UA would promote them into the paid KPI.
MONITOR_ADDRESSES = {
    a.lower() for a in [
        "GCEOU7BSH7RIVZXYQJUYBS76YCTNVB63XWZGT5ZNPWMJW6MUQKN2KX7C",  # vet402 observatory (Stellar)
        "0xc9c7b38c0942914fc8ea12063bc92dcd3b581670",  # vet402 observatory (Base)
        "GCKTH26VNR4H4WLCXS5DX6563XRQQXWP5QKQWFD6CHOGTZJ2N5GKBU2L",  # unidentified Stellar x402 seller monitor, daily sweep since 2026-10-24
    ]
}


def _wallet_key(addr):
    """Canonical wallet identity for grouping: EVM addresses are case-insensitive
    (clients send checksummed or lowercase at random); Stellar/Stacks addresses
    are already canonical and case-significant."""
    a = addr or "—"
    return a.lower() if a.startswith("0x") else a


def _load_dotenv():
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(os.path.dirname(here), ".env"), os.path.join(here, ".env")):
        try:
            with open(path) as fh:
                for raw in fh:
                    s = raw.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, _, v = s.partition("=")
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        except FileNotFoundError:
            continue


# Automated crawlers / indexers / monitors / probes — NOT real agent users.
# Matched as substrings (case-insensitive) against the user_agent. These self-
# identify as directory indexers, uptime/trust monitors, network mappers, and
# endpoint probers: they read the 402 and leave, never pay. Left in "real
# traffic" they dwarf the handful of genuine agents and make abandonment look
# like a conversion problem when it's just discovery tooling doing its job.
CRAWLER_UA_HINTS = [
    # indexers / discovery
    "indexer", "discovery", "bazaar", "x402station", "x402scout", "scout",
    "crawler", "spider", "ari-indexer", "402explorer", "explorer", "paygent",
    # monitors / probes / mappers / verifiers (added 2026-07-11)
    "bot", "uptime", "monitor", "observer", "mapper", "network-mapper",
    "probe", "prober", "verifier", "research", "trust", "forum-labs",
    "litebeam", "dexter", "scan",
    # search-engine crawlers (added 2026-07-17) — GoogleOther hits /s/ pages and
    # tool endpoints, reads the 402, leaves. Was landing in "likely real".
    "googleother", "googlebot", "bingbot", "applebot", "duckduckbot",
]


def _is_crawler(ua):
    u = (ua or "").lower()
    return any(h in u for h in CRAWLER_UA_HINTS)


# Bare/generic HTTP runtimes with no product identity. Ambiguous — could be a
# genuine agent that never set a User-Agent, but far more often it's directory
# tooling / probes written in that runtime. Bucketed separately so they neither
# inflate "likely real" nor get asserted as crawlers. Reported as a side note.
GENERIC_RUNTIME_UA_HINTS = [
    "node", "deno", "python-httpx", "python-requests", "httpx", "aiohttp",
    "go-http-client", "okhttp", "curl", "wget", "java/", "libwww", "got (",
]


def _is_generic_runtime(ua):
    u = (ua or "").strip().lower()
    return any(h in u for h in GENERIC_RUNTIME_UA_HINTS)


# Known noise scanner — NOT a real buyer. As of 2026-06 a single `axios/1.14.0`
# client hammers the gateway (esp. the Stellar session_create path), abandons
# every 402, and never pays. Left in "real traffic" it dwarfs and skews every
# signal (volume, chain split, abandonment), so it gets its own bucket and is
# reported only as a side note. Add other confirmed-noise UAs here as found.
SCANNER_UA_HINTS = [
    "axios/1.14.0",
]

# Our own test harnesses (added 2026-07-17). free_v2_smoke.py writes real rows
# to payment_logs — incl. payment_done/verified — so without this it books its
# own smoke calls as customer traffic. Belt-and-braces with SELF_ADDRESSES:
# filter on BOTH, because genuine paid rows often carry user_agent=None and a
# UA-only filter would miss a self row whose payer we forgot to list.
SELF_TEST_UA_HINTS = [
    "agentpay-freev2-smoke",
    "agentpay-smoke",
    "agentpay-review",
]


def _is_self_test(ua):
    u = (ua or "").lower()
    return any(h in u for h in SELF_TEST_UA_HINTS)


# Spoofed browser UAs (added 2026-07-17). No human browses to
# /tools/{name}/call — a real browser UA on an x402 API endpoint is a scanner
# wearing a costume. These were landing in "likely real" and getting misread as
# a free-tool conversion wall (the 2026-07-17 wall-E false alarm: 6 rows from a
# stale iOS 13.2.3 UA, payer=None, abandoned). Checked AFTER _is_crawler so
# honest self-identifying bots (GoogleOther et al.) keep their own bucket.
def _is_spoofed_browser(ua):
    u = (ua or "").strip().lower()
    return u.startswith("mozilla/") and not _is_crawler(u)


def _is_scanner(ua):
    u = (ua or "").lower()
    if any(h in u for h in SCANNER_UA_HINTS):
        return True
    return _is_self_test(u) or _is_spoofed_browser(u)


# Security fuzzers run our own MCP client, so the User-Agent says nothing. What
# gives them away is the payload: callback hosts, cloud metadata addresses,
# shell and template injection. A wallet with such payloads on several rows is
# a scanner on all its rows.
FUZZ_MARKERS = [
    "ls-oob", "169.254.", "metadata.google.internal", "file:///etc/passwd",
    "$(", "`", "${ifs", "{{", "__import__", "--upload-pack", "proxycommand",
    "; curl", "| curl", ";sleep", "; sleep",
]
FUZZ_MIN_ROWS = 3


def _has_fuzz_payload(r):
    params = r.get("parameters")
    if not params:
        return False
    text = (params if isinstance(params, str) else json.dumps(params)).lower()
    return any(m in text for m in FUZZ_MARKERS)


def _fuzz_wallets(rows):
    hits = Counter(_wallet_key(r.get("agent_address")).lower() for r in rows
                   if r.get("agent_address") and _has_fuzz_payload(r))
    return {w for w, n in hits.items() if n >= FUZZ_MIN_ROWS}


def _fetch(url, key, since_iso):
    """Page through payment_logs (PostgREST caps each page at 1000)."""
    base = f"{url.rstrip('/')}/rest/v1/payment_logs"
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Accept": "application/json"}
    rows, offset, page = [], 0, 1000
    while True:
        q = urllib.parse.urlencode({
            "select": "created_at,tool_name,agent_address,client_ip,user_agent,amount_usdc,state,network,parameters,error_reason",
            "created_at": f"gte.{since_iso}",
            "order": "created_at.desc",
        })
        req = urllib.request.Request(f"{base}?{q}", headers={**headers, "Range-Unit": "items",
                                                              "Range": f"{offset}-{offset+page-1}"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            batch = json.loads(resp.read().decode())
        rows.extend(batch)
        if len(batch) < page:
            break
        offset += page
        if offset > 100000:  # safety cap
            break
    return rows


def _is_self(addr):
    return (addr or "").lower() in SELF_ADDRESSES


def _is_monitor(addr):
    return (addr or "").lower() in MONITOR_ADDRESSES


REFUSED_PREFIX = "refused_before_settle:"


def refused_before_settle(rows):
    """Paid calls that carried a payment and were refused before any settle,
    grouped by caller. Returns [(caller, tool, reason, count, last_seen)],
    most frequent first. Our own test calls are left out."""
    groups = {}
    for r in rows:
        reason = str(r.get("error_reason") or "")
        if r.get("state") != "rejected" or not reason.startswith(REFUSED_PREFIX):
            continue
        if _is_self(r.get("agent_address")) or _is_self_test(r.get("user_agent")):
            continue
        caller = (r.get("user_agent") or r.get("agent_address")
                  or r.get("client_ip") or "unknown")
        key = (caller, r.get("tool_name") or "?", reason[len(REFUSED_PREFIX):].strip())
        count, last = groups.get(key, (0, ""))
        seen = str(r.get("created_at") or "")[:16]
        groups[key] = (count + 1, max(last, seen))
    return sorted(((c, t, why, n, last) for (c, t, why), (n, last) in groups.items()),
                  key=lambda g: (-g[3], g[0]))


def _refused_report(rows):
    refused = refused_before_settle(rows)
    print(f"\n  Paid calls refused before settle (payment attached, nothing charged): "
          f"{sum(g[3] for g in refused)}")
    for caller, tool, why, n, last in refused[:10]:
        disp = (caller[:40] + "…") if len(caller) > 41 else caller
        print(f"    {n:>4}  {disp:<42} {tool:<16} {why}  (last {last})")


def main():
    _load_dotenv()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        print("✗ SUPABASE_URL / SUPABASE_KEY not found in .env"); sys.exit(1)

    days = 7
    include_self = "--all" in sys.argv
    for a in sys.argv[1:]:
        if a.isdigit():
            days = int(a)
    since = datetime.now(timezone.utc) - timedelta(days=days)
    since_iso = since.strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        rows = _fetch(url, key, since_iso)
    except Exception as e:
        print(f"✗ Supabase query failed: {e}"); sys.exit(1)

    real = [r for r in rows if include_self or not _is_self(r.get("agent_address"))]
    # Split real traffic into: known noise scanner, crawlers/indexers, and the
    # remainder (likely-human/agent). Scanner is bucketed first so it never lands
    # in "real" or "crawler" counts. Pass --with-scanner to fold it back in.
    keep_scanner = "--with-scanner" in sys.argv
    fuzz_wallets = _fuzz_wallets(real)

    def _is_noise(r):
        return (_is_scanner(r.get("user_agent"))
                or (r.get("agent_address") or "").lower() in fuzz_wallets)

    scanner = [] if keep_scanner else [r for r in real if _is_noise(r)]
    rest    = real if keep_scanner else [r for r in real if not _is_noise(r)]
    crawler = [r for r in rest if _is_crawler(r.get("user_agent")) or _is_monitor(r.get("agent_address"))]
    non_crawl = [r for r in rest if not (_is_crawler(r.get("user_agent")) or _is_monitor(r.get("agent_address")))]

    # Wallets that ever truly settled a paid tool are proven customers, and a bare
    # `node`/httpx User-Agent must not demote them. Compute the paying-wallet set
    # up front and promote ALL their rows out of the generic bucket into "likely
    # real" — the mirror image of the bot-wallet rule below (a wallet that pays is
    # real on every row, incl. its generic-/NULL-UA legs). Without this a genuine
    # buyer on a default runtime UA is filed under "generic → 0% convert" and never
    # counted as revenue: 0xFe21a68f (Aug 8, 3× $0.01) and 0x72F6d77a (Aug 10,
    # 2× $0.01) both settled real paid calls on a bare `node` UA and were silently
    # lost this way. The wallet + an on-chain settle is the reliable signal; the
    # UA is not. Bot/scanner wallets are resolved FIRST so a prober paying $0.01 to
    # verify us is never promoted as demand.
    bot_wallets = {
        (r.get("agent_address") or "").lower()
        for r in real
        if r.get("agent_address")
        and (_is_crawler(r.get("user_agent")) or _is_scanner(r.get("user_agent")))
    }
    bot_wallets.discard("")
    bot_wallets |= MONITOR_ADDRESSES | fuzz_wallets
    paying_wallets = {
        (r.get("agent_address") or "").lower()
        for r in non_crawl
        if r.get("agent_address")
        and r.get("tool_name") in PAID_TOOLS
        and r.get("state") in ("payment_done", "verified")
        and (r.get("agent_address") or "").lower() not in bot_wallets
    }
    paying_wallets.discard("")

    def _is_paying_wallet(r):
        return (r.get("agent_address") or "").lower() in paying_wallets

    # Bare runtimes (node/deno/httpx/…) are unattributed, not confirmed buyers —
    # keep them out of "likely real" UNLESS the wallet has actually paid.
    # --with-generic folds the rest back in.
    keep_generic = "--with-generic" in sys.argv
    generic = [] if keep_generic else [r for r in non_crawl
                                       if _is_generic_runtime(r.get("user_agent"))
                                       and not _is_paying_wallet(r)]
    human   = non_crawl if keep_generic else [r for r in non_crawl
                                              if not _is_generic_runtime(r.get("user_agent"))
                                              or _is_paying_wallet(r)]

    print(f"\n  AgentPay usage — last {days} day(s)  (since {since_iso})")
    print(f"  {'(including our own test traffic)' if include_self else '(real traffic only — self wallets excluded)'}")
    print("  " + "─" * 58)
    print(f"  total rows              : {len(rows)}")
    print(f"  after self-filter       : {len(real)}")
    if scanner:
        n_axios  = sum(1 for r in scanner if "axios/1.14.0" in (r.get("user_agent") or "").lower())
        n_spoof  = sum(1 for r in scanner if _is_spoofed_browser(r.get("user_agent")))
        n_smoke  = sum(1 for r in scanner if _is_self_test(r.get("user_agent")))
        n_fuzz   = sum(1 for r in scanner if (r.get("agent_address") or "").lower() in fuzz_wallets)
        print(f"  └─ noise scanner        : {len(scanner)}   (abandons every 402, never pays; --with-scanner to include)")
        print(f"     ├─ axios/1.14.0      : {n_axios}")
        print(f"     ├─ security scanner  : {n_fuzz}   ({len(fuzz_wallets)} wallet(s) sending injection payloads)")
        print(f"     ├─ spoofed browser UA: {n_spoof}   (fake iPhone/Chrome on an API endpoint — not a human)")
        print(f"     └─ our own smoke test: {n_smoke}   (free_v2_smoke.py — not traffic)")
    print(f"  └─ crawlers/indexers    : {len(crawler)}   (Bazaar/x402 directories, monitors, probes — not users)")
    if generic:
        print(f"  └─ generic runtimes     : {len(generic)}   (bare node/deno/httpx — unattributed; --with-generic to include)")
        _generic_breakdown(generic)
    print(f"  └─ likely real traffic  : {len(human)}")

    # Cohort classification (2026-07-17). A wallet that EVER appears under a
    # crawler/prober/scanner UA is one on all its rows — including rows where
    # the UA is absent. This is not pedantry: session_create settle rows carried
    # user_agent=NULL until the 2026-07-17 gateway fix, so the single row that
    # IS the KPI was the one row a UA filter could never classify. 0xEB3d1b…
    # booked as a "paying customer" on a NULL-UA session_create while its
    # pre_trade_check row read 'TrustprobeBot/1.0 (deep-probe)' — a peer trust
    # prober paying $0.01 to verify we deliver, not a buyer. Classify the WALLET.
    # (`bot_wallets` is computed above, before the generic-bucket promotion, so
    # both rules see the same wallet-level classification.)
    def _is_bot_wallet(r):
        return (r.get("agent_address") or "").lower() in bot_wallets

    # Completed PAID calls = the real KPI (challenge issued AND settled). Counts
    # ALL paid tools — session_create, pre_trade_check, funding_spread, sbtc_peg, verified_route — because an
    # agent that pays for pre_trade_check/verified_route directly is a paying
    # customer even if it never opens a session_create. (Broadened 2026-07-29: was
    # session_create-only, which hid repeat payer 0xcD513… settling $0.01 on the
    # trade tools ~7×/day.) Settle rows are tx-keyed and carry the wallet, so this
    # is unambiguous; abandoned/challenge legs stay out via the state filter.
    done_paid = [r for r in human if r.get("tool_name") in PAID_TOOLS
                 and r.get("state") in ("payment_done", "verified")
                 and not _is_bot_wallet(r)]
    bot_paid = [r for r in human if r.get("tool_name") in PAID_TOOLS
                and r.get("state") in ("payment_done", "verified")
                and _is_bot_wallet(r)]
    # 'abandoned' = we issued a 402 and NOTHING came back. Scoped to session_create:
    # it's the session-funnel wall signal, and paid-tool challenge legs read
    # 'abandoned' even when the SAME agent immediately settles on a separate
    # tx-keyed row, so counting them across all paid tools would overstate the wall.
    abandoned_sessions = [r for r in human if r.get("tool_name") == "session_create"
                          and r.get("state") == "abandoned"]

    # Roll paid calls up per wallet so a repeat payer is ONE auditable line, not N.
    # EVM addresses arrive in whichever case the client sent (checksummed or not),
    # so key on the canonical form or one wallet shows up as two lines.
    pay_by_wallet = {}
    for r in done_paid:
        w = _wallet_key(r.get("agent_address"))
        e = pay_by_wallet.setdefault(w, {"n": 0, "usd": 0.0, "tools": Counter()})
        e["n"] += 1
        try:
            e["usd"] += float(r.get("amount_usdc") or 0)
        except (TypeError, ValueError):
            pass
        e["tools"][r.get("tool_name")] += 1

    agents = Counter(_wallet_key(r.get("agent_address")) for r in human if r.get("agent_address"))
    ips     = Counter(r.get("client_ip") for r in human if r.get("client_ip"))
    tools   = Counter(r.get("tool_name") for r in human if r.get("tool_name"))
    uas     = Counter(r.get("user_agent") for r in real if r.get("user_agent"))

    total_usd = sum(e["usd"] for e in pay_by_wallet.values())
    print(f"\n  REAL-USAGE signals (crawlers excluded):")
    print(f"    completed paid calls    : {len(done_paid)}   <- the KPI: discovered + actually paid")
    print(f"                              (all paid tools; ${total_usd:.2f} across {len(pay_by_wallet)} wallet(s))")
    for w, e in sorted(pay_by_wallet.items(), key=lambda kv: -kv[1]["n"]):
        breakdown = ", ".join(f"{t}×{c}" for t, c in e["tools"].most_common())
        print(f"      · {w}  {e['n']} paid  ${e['usd']:.2f}  ({breakdown})")
    if bot_paid:
        print(f"    (excluded: {len(bot_paid)} paid call(s) from prober/crawler wallets — not demand)")
        for w, c in Counter(_wallet_key(r.get('agent_address')) for r in bot_paid).most_common():
            print(f"      · {w}  {c} paid  [bot cohort]")
    print(f"    abandoned session 402s  : {len(abandoned_sessions)}   (402 issued, NOTHING came back)")
    print(f"    unique IPs              : {len(ips)}")
    print(f"    unique agent wallets    : {len(agents)}   (note: quickstart mints a NEW wallet per run,")
    print(f"                                       so this overcounts distinct users)")

    # ── MCP bucket: persisted-address identity ────────────────────
    # v2.5.0 mints one EVM key per install (~/.agentpay/mcp-wallet.json), so
    # the agent_address on agentpay-mcp/* UA rows is finally a stable install
    # id. Pre-2.5.0 rows carry mcp-free-<uuid>, regenerated per process start —
    # counted separately as "legacy ephemeral" and NOT installs.
    mcp_rows = [r for r in real if (r.get("user_agent") or "").startswith("agentpay-mcp/")
                and (r.get("agent_address") or "").lower() not in fuzz_wallets]
    if mcp_rows:
        persisted = [r for r in mcp_rows
                     if (r.get("agent_address") or "").startswith("0x")]
        legacy = {r.get("agent_address") for r in mcp_rows
                  if (r.get("agent_address") or "").startswith("mcp-free-")}
        installs = {(r.get("agent_address") or "").lower() for r in persisted}
        installs.discard("")
        weeks_by_addr = {}
        for r in persisted:
            a = (r.get("agent_address") or "").lower()
            wk = str(r.get("created_at") or "")[:10]
            if a and wk:
                y, m, d = wk.split("-")
                iso = datetime(int(y), int(m), int(d)).isocalendar()
                weeks_by_addr.setdefault(a, set()).add((iso[0], iso[1]))
        retained = {a for a, ws in weeks_by_addr.items() if len(ws) >= 2}
        wall_rows = [r for r in persisted if r.get("tool_name") in PAID_TOOLS
                     and r.get("state") not in ("payment_done", "verified")]
        wall_addrs = {(r.get("agent_address") or "").lower() for r in wall_rows}
        wall_addrs.discard("")
        print(f"\n  MCP bucket (agentpay-mcp UA; persisted-address identity):")
        print(f"    installs (distinct persisted addresses) : {len(installs)}"
              + (f"   (+{len(legacy)} legacy mcp-free ephemerals — pre-2.5.0, not installs)" if legacy else ""))
        print(f"    retained (seen in ≥2 ISO weeks)         : {len(retained)}")
        print(f"    paid-wall reaches (402, never settled)  : {len(wall_addrs)} address(es) / {len(wall_rows)} row(s)")

    _refused_report(rows)
    _guard_report(url, key, since)

    if not human:
        print("\n  No non-crawler activity yet. Bazaar's crawler is hitting you (good), but no")
        print("  real agent has called through yet. Run with --all to confirm logging works.\n")
        _top_simple(uas, "user-agents seen (incl. crawlers)")
        return

    def _top(counter, label, n=8):
        if not counter:
            return
        print(f"\n  Top {label}:")
        for k, c in counter.most_common(n):
            disp = (k[:46] + "…") if k and len(k) > 47 else k
            print(f"    {c:>4}  {disp}")

    _top(tools, "tools called (real traffic)")
    _top(uas, "user-agents (all non-self, incl. crawlers)")

    print("\n  Most recent likely-real calls:")
    for r in human[:12]:
        ts = (r.get("created_at") or "")[:19]
        ag = (r.get("agent_address") or "—")[:14]
        print(f"    {ts}  {r.get('tool_name','?'):<16} {r.get('state','?'):<12} ${r.get('amount_usdc','0')}  {ag}  {r.get('network','')}")
    print()


PAID_TOOLS = {"session_create", "pre_trade_check", "verified_route"}


def _guard_report(url, key, since):
    """x402-guard installs: scores.json fetches from the daily rollup."""
    q = urllib.parse.urlencode({
        "select": "day,user_agent,network,n", "state": "eq.guard_fetch",
        "day": f"gte.{since.date().isoformat()}"})
    req = urllib.request.Request(
        f"{url.rstrip('/')}/rest/v1/payment_logs_daily_rollup?{q}",
        headers={"apikey": key, "Authorization": f"Bearer {key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            rows = json.loads(resp.read().decode())
    except Exception as e:
        print(f"\n  x402-guard: rollup read failed ({e})")
        return
    weeks, versions = {}, Counter()
    for r in rows:
        y, m, d = str(r["day"])[:10].split("-")
        iso = datetime(int(y), int(m), int(d)).isocalendar()
        weeks.setdefault(r.get("network") or "", set()).add((iso[0], iso[1]))
        versions[r.get("user_agent") or ""] += int(r.get("n") or 0)
    retained = sum(1 for ws in weeks.values() if len(ws) >= 2)
    print("\n  x402-guard (scores.json fetches; one caller = one hashed IP):")
    print(f"    active installs (distinct callers) : {len(weeks)}")
    print(f"    retained (seen in ≥2 ISO weeks)    : {retained}")
    print(f"    fetches                            : {sum(versions.values())}"
          + (f"   ({', '.join(f'{v} ×{n}' for v, n in versions.most_common(4))})" if versions else ""))


def _generic_breakdown(generic):
    """Split the generic-runtime bucket into free vs PAID tools, with completion.

    Added 2026-07-17. This bucket is excluded from "likely real"
    because bare runtimes are unattributed — but collapsing it to one count
    hid a growing, zero-converting cohort on the only revenue path we have.
    A cohort that keeps hitting PAID tools and never settles is either the
    funding wall or a second scanner; either way it must be visible, not
    summarised away.
    """
    paid = [r for r in generic if r.get("tool_name") in PAID_TOOLS]
    if not paid:
        return
    done = [r for r in paid if r.get("state") in ("payment_done", "verified")]
    rate = (len(done) / len(paid) * 100) if paid else 0.0
    by_ua = Counter((r.get("user_agent") or "—").strip().lower() for r in paid)
    top = ", ".join(f"{u}×{c}" for u, c in by_ua.most_common(3))
    print(f"     ├─ on PAID tools: {len(paid)}   ({len(done)} settled = {rate:.0f}% — see)")
    print(f"     └─ top UAs on paid    : {top}")


def _top_simple(counter, label, n=10):
    if not counter:
        return
    print(f"\n  {label}:")
    for k, c in counter.most_common(n):
        disp = (k[:50] + "…") if k and len(k) > 51 else k
        print(f"    {c:>4}  {disp}")


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


if __name__ == "__main__":
    main()
