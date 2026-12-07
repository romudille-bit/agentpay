#!/usr/bin/env python3
"""
run.py — the AgentPay flagship analyst agent.

An autonomous market analyst that lives on AgentPay's own payment rails as a
REAL customer: it installs the published SDK (`pip install "agentpay-x402[base]"`),
talks to the production gateway over HTTP, holds its own funded wallet, and
operates under a hard per-run budget cap it cannot exceed.

Each run:
  1. PLAN     — decide what to look at (free intel + paid pre_trade_check on majors)
  2. ESTIMATE — price the whole plan via POST /v1/plan/estimate BEFORE spending
  3. EXECUTE  — free tools first, then buy verdicts while budget remains
  4. PUBLISH  — a market note + the spending receipt, as JSON on stdout
                (Railway logs are the v1 publish surface; /ledger reads
                payment_logs server-side)

Identity & config (env):
  FLAGSHIP_STELLAR_SECRET  — persistent Stellar secret (identity; unfunded is fine)
  FLAGSHIP_BASE_KEY        — persistent Base/EVM key (0x..; fund this with USDC)
  FLAGSHIP_MAX_SPEND       — hard cap per run in USDC (default "0.25")
  FLAGSHIP_SYMBOLS         — comma list for paid verdicts (default "BTC,ETH")
  FLAGSHIP_STACKS_KEY      — optional Stacks key (64/66 hex; fund with sBTC + a
                             little STX for fees). Enables the Stacks rail.
  FLAGSHIP_RAIL            — which rail settles gateway calls: "base" or
                             "stacks" (hard pin), or "alternate" (odd days on
                             Stacks, even days on Base). Default: "stacks"
                             when FLAGSHIP_STACKS_KEY is set, else "base".
  AGENTPAY_GATEWAY_URL     — override gateway (default https://agentpay.tools)
  LISTING_KEEPALIVE        — "off" disables the Bazaar listing keepalive
                             (default on; free check, $0.01 only on a real miss)

Exit codes: 0 = note published; 1 = run failed (Railway cron surfaces it).
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

GATEWAY = os.environ.get("AGENTPAY_GATEWAY_URL", "https://agentpay.tools")
TRADE_SIZE_USD = 25_000   # the notional the verdicts are priced at

# Production (Railway) pip-installs agentpay-x402; a local dev run from the
# repo has neither that nor the repo root on sys.path (python puts the
# SCRIPT's directory there, not the cwd). Fall back to the repo checkout.
try:
    import agentpay  # noqa: F401
except ModuleNotFoundError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# strategy.py is a sibling module. Works both as a script (its dir is on path)
# and as a package import (tests do `from agents.analyst import strategy`).
# The Stacks rail's uncertain-settle exception exists from agentpay-x402 0.4.
# An older SDK never raises it; a stand-in keeps the handlers importable.
try:
    from agentpay import SettlementUncertain
except ImportError:  # pragma: no cover
    from agentpay import PaymentFailed as _PaymentFailed

    class SettlementUncertain(_PaymentFailed):  # type: ignore[no-redef]
        tx_hash = ""

try:
    from agents.analyst import strategy, backtest, listing_keepalive
except ModuleNotFoundError:
    import strategy  # type: ignore
    import backtest  # type: ignore
    import listing_keepalive  # type: ignore


def log(msg: str) -> None:
    print(f"[analyst] {msg}", flush=True)


def _keepalive_enabled() -> bool:
    """keepalive is on unless explicitly switched off."""
    return os.environ.get("LISTING_KEEPALIVE", "on").strip().lower() not in (
        "0", "off", "false", "no")


# CoinGecko ids for the tokens we backtest (free historical OHLCV source).
_COINGECKO_IDS = {
    "BTC": "bitcoin", "ETH": "ethereum", "BNB": "binancecoin",
    "SOL": "solana", "XRP": "ripple", "ADA": "cardano", "DOGE": "dogecoin",
}


def _fetch_history(symbol: str, days: int = 180) -> tuple[list[dict], dict]:
    """Fetch free daily history for a backtest: token close + Fear & Greed.

    Both are FREE public sources (honest routing: never pay for prices/regime).
    Returns (bars, fg_by_date). Best-effort: any failure returns ([], {}) and the
    spec ships without backtest results rather than failing the run.
    """
    import urllib.request
    from datetime import date

    def _get(url: str) -> dict | list | None:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "agentpay-flagship/2"})
            with urllib.request.urlopen(req, timeout=12) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            log(f"history fetch failed ({url.split('?')[0]}): {e}")
            return None

    bars: list[dict] = []
    cg_id = _COINGECKO_IDS.get(symbol.upper())
    if cg_id:
        cg = _get(f"https://api.coingecko.com/api/v3/coins/{cg_id}/market_chart"
                  f"?vs_currency=usd&days={days}&interval=daily")
        prices = (cg or {}).get("prices") if isinstance(cg, dict) else None
        for row in prices or []:
            try:
                ts_ms, px = row[0], row[1]
                d = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).date().isoformat()
                bars.append({"date": d, "close": float(px)})
            except Exception:
                continue
        # market_chart can return two points for the same day at the boundary;
        # keep the last close per date.
        dedup: dict[str, dict] = {}
        for b in bars:
            dedup[b["date"]] = b
        bars = [dedup[k] for k in sorted(dedup)]

    fg_by_date: dict[str, int] = {}
    fng = _get(f"https://api.alternative.me/fng/?limit={days}&format=json")
    for row in (fng or {}).get("data", []) if isinstance(fng, dict) else []:
        try:
            d = datetime.fromtimestamp(int(row["timestamp"]), tz=timezone.utc).date().isoformat()
            fg_by_date[d] = int(row["value"])
        except Exception:
            continue

    return bars, fg_by_date


def run_backtest(symbol: str) -> dict | None:
    """Fetch free history and run the parameter sweep. Returns a compact summary
    (best params + metrics) or None if data couldn't be gathered."""
    bars, fg = _fetch_history(symbol)
    if len(bars) < 30 or len(fg) < 30:
        log(f"backtest skipped — insufficient history (bars={len(bars)}, fg={len(fg)})")
        return None
    summary = backtest.summarize(backtest.sweep(bars, fg))
    log(f"backtest {symbol}: best {summary['best_params']} | "
        f"return {summary['total_return_pct']}% | sharpe {summary['sharpe']} | "
        f"maxDD {summary['max_drawdown_pct']}% | {summary['n_trades']} trades")
    return summary


# ── Note composition (pure — unit-tested) ─────────────────────────────────────

# a "crowded" call needs a real share of venues behind it, not a
# plurality of the non-neutral few — 3 bullish vs 0 bearish out of 20 mostly
# neutral rows used to print "crowded-short" with full conviction.
_FUNDING_VOTE_SHARE = 1 / 3

# The regime headline speaks for the market, so it must be anchored to what
# BTC/ETH funding actually shows — on 07-23 the majors were flat-neutral and
# the "bullish" headline was carried entirely by smaller basket members.
_CORE_ASSETS = ("BTC", "ETH")


def _funding_vote(rates: list[dict]) -> str | None:
    """Crowding vote over funding rows: 'crowded-long' | 'crowded-short' |
    'balanced' | None (no data). A side must beat the other AND carry at
    least _FUNDING_VOTE_SHARE of all rated venues. PURE."""
    if not rates:
        return None
    bear = sum(1 for r in rates if r.get("sentiment") == "bearish")
    bull = sum(1 for r in rates if r.get("sentiment") == "bullish")
    floor = len(rates) * _FUNDING_VOTE_SHARE
    if bear > bull and bear >= floor:
        return "crowded-long"
    if bull > bear and bull >= floor:
        return "crowded-short"
    return "balanced"


def regime_line(fear_greed: dict | None, funding: dict | None) -> str:
    """One-line market regime from free intel. Defensive on missing data.

    the funding half is split into the CORE read (BTC/ETH — the
    assets the note's verdicts are about) and the broad basket. The headline
    only claims a signal the core supports; a broad-only tilt is reported as
    exactly that. With symmetric thresholds + the vote-share floor, "funding
    unremarkable" is now the common honest state instead of a six-day
    "crowded-short (bullish signal)" loop.
    """
    parts = []
    fg = (fear_greed or {}).get("value")
    fg_label = (fear_greed or {}).get("value_classification")
    if fg is not None:
        parts.append(f"Fear & Greed {fg} ({fg_label})")
    rates = (funding or {}).get("rates") or []
    if rates:
        core = [r for r in rates if r.get("asset") in _CORE_ASSETS]
        label = {"crowded-long": "crowded-long (bearish signal)",
                 "crowded-short": "crowded-short (bullish signal)"}
        core_vote = _funding_vote(core)
        broad_vote = _funding_vote(rates)
        if core_vote in label:
            parts.append(f"BTC/ETH funding {label[core_vote]}")
        elif broad_vote in label:
            # Honest attribution: the majors don't confirm it, say so.
            prefix = "BTC/ETH funding neutral; " if core else ""
            parts.append(f"{prefix}broader basket {label[broad_vote]}")
        else:
            parts.append("funding unremarkable")
    return "; ".join(parts) if parts else "regime data unavailable"


def _human_usd(n: float | int | None) -> str | None:
    """Compact USD: 23_800_000_000 → '$23.8B'."""
    if not isinstance(n, (int, float)):
        return None
    for unit, div in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= div:
            return f"${n / div:.1f}{unit}"
    return f"${n:.0f}"


def news_summary(news: dict | None) -> dict | None:
    """Compress crypto_news headlines into count + net sentiment + top story."""
    headlines = (news or {}).get("headlines") or []
    if not headlines:
        return None
    # Publisher feeds carry no sentiment or score: then the first headline is the newest.
    rated = any(h.get("sentiment") for h in headlines)
    bull = sum(1 for h in headlines if h.get("sentiment") == "bullish")
    bear = sum(1 for h in headlines if h.get("sentiment") == "bearish")
    net = ("bullish" if bull > bear else "bearish" if bear > bull else "mixed") if rated else None
    top = max(headlines, key=lambda h: h.get("score") or 0).get("title")
    return {"count": len(headlines), "net_sentiment": net,
            "bullish": bull, "bearish": bear, "top_headline": top}


def _tvl_total(tvl: dict | list | None) -> float | None:
    """Total DeFi TVL from defi_tvl, tolerant of single-protocol or top-N shapes."""
    if isinstance(tvl, dict):
        if isinstance(tvl.get("tvl"), (int, float)):
            return float(tvl["tvl"])
        items = tvl.get("protocols")
        if isinstance(items, list):
            return float(sum(p.get("tvl", 0) for p in items if isinstance(p, dict)))
    if isinstance(tvl, list):
        return float(sum(p.get("tvl", 0) for p in tvl if isinstance(p, dict)))
    return None


def context_line(news: dict | None, gas: dict | None, tvl: dict | list | None) -> str:
    """One-line macro context from the curated free tools (defensive on missing)."""
    parts: list[str] = []
    ns = news_summary(news)
    if ns:
        net = f" (net {ns['net_sentiment']})" if ns["net_sentiment"] else ""
        parts.append(f"{ns['count']} headlines{net}")
    if gas and gas.get("standard_gwei") is not None:
        parts.append(f"ETH gas {gas['standard_gwei']} gwei")
    total = _tvl_total(tvl)
    if total is not None:
        ch = (tvl or {}).get("change_1d") if isinstance(tvl, dict) else None
        chs = f" ({ch:+.1f}% 24h)" if isinstance(ch, (int, float)) else ""
        parts.append(f"DeFi TVL {_human_usd(total)}{chs}")
    return "; ".join(parts)


def compose_note(
    run_at: str,
    regime: str,
    verdicts: dict[str, dict],
    skipped: dict[str, str],
    context: str = "",
) -> str:
    """Render the daily market note. `verdicts` maps symbol → pre_trade_check
    data; `skipped` maps symbol → reason; `context` is the optional free-intel
    macro line (news/gas/DeFi)."""
    lines = [
        f"AgentPay flagship analyst — {run_at}",
        f"Regime: {regime}",
    ]
    if context:
        lines.append(f"Context: {context}")
    lines += [
        "",
        f"Long-entry check at ${TRADE_SIZE_USD:,} notional:",
    ]
    for sym, v in verdicts.items():
        factors = v.get("factors", {})
        # "unknown" belongs here too — it caps the verdict at caution,
        # so the note must say WHY ("contract risk unscreened") instead of
        # printing an unexplained CAUTION. ("n/a" stays out: a native asset's
        # security leg is visibly n/a in the data but never drives verdicts.)
        worst = [
            f"{name}: {f.get('reason', '?')}"
            for name, f in factors.items()
            if f.get("level") in ("caution", "avoid", "unknown")
        ]
        detail = f" ({'; '.join(worst)})" if worst else ""
        lines.append(f"  {sym}: {v.get('verdict', '?').upper()}{detail}")
    for sym, why in skipped.items():
        lines.append(f"  {sym}: skipped ({why})")
    return "\n".join(lines)


# ── Goal rotation ─────────────────────────────────────────────────────────────
# AgentPay does NOT reason about trades. It gives an agent budgeted, priced,
# receipted access to data tools. To demonstrate that honestly — with real
# day-to-day variation and zero fabricated "judgment" — the flagship asks a
# DIFFERENT real question each run and lets the live data differ. Four goals
# rotate deterministically by date; an honest mix means two are paid (a real
# on-chain receipt) and two are free (showing the free tier), so not every day
# spends. Nothing here decides a trade — the pre_trade_check verdict is a tool
# output (a rules-based safety screen the gateway computes from real feeds).

ALT_PAIRS = [["SOL", "AVAX"], ["ARB", "OP"], ["LINK", "UNI"], ["DOGE", "ADA"]]

# Which sub-tool each pre_trade_check factor comes from — used to show that the
# one $0.01 call fans out to several real data sources (not opaque rent).
_FACTOR_TOOL = {
    "liquidity": "orderbook_depth",
    "carry":     "funding_rates",
    "crowding":  "open_interest",
    "security":  "token_security",
}


def _pretrade_spec(symbols: list[str]) -> dict:
    gt = f"Screen {', '.join(symbols)} for safe long entry at ${TRADE_SIZE_USD:,} position size"
    return {
        "kind": "pre_trade",
        "goal_text": gt,
        "free_tools": [
            ("fear_greed_index", {}), ("funding_rates", {}), ("market_snapshot", {}),
            ("crypto_news", {"currencies": ",".join(symbols)}),
            ("gas_tracker", {}), ("defi_tvl", {}),
        ],
        "paid_symbols": list(symbols),
        "objective": {"kind": "pre_trade", "goal_text": gt, "symbols": list(symbols),
                      "trade_size_usd": TRADE_SIZE_USD, "side": "long"},
    }


def goal_pretrade_majors(day: int, override: list[str] | None) -> dict:
    return _pretrade_spec(override or ["BTC", "ETH"])


def goal_pretrade_alts(day: int, override: list[str] | None) -> dict:
    return _pretrade_spec(override or ALT_PAIRS[(day // 4) % len(ALT_PAIRS)])


def goal_regime_brief(day: int, override: list[str] | None) -> dict:
    gt = "Read the market regime — sentiment, funding, catalysts, gas, DeFi"
    return {
        "kind": "regime", "goal_text": gt,
        "free_tools": [
            ("fear_greed_index", {}), ("funding_rates", {}),
            ("crypto_news", {"currencies": "BTC,ETH"}), ("defi_tvl", {}),
            ("gas_tracker", {}), ("market_snapshot", {}),
        ],
        "paid_symbols": [],
        "objective": {"kind": "regime", "goal_text": gt},
    }


def goal_crowding_watch(day: int, override: list[str] | None) -> dict:
    syms = override or ["BTC", "ETH"]
    gt = f"Watch perp positioning on {', '.join(syms)} — open interest, funding, book depth"
    free = [("funding_rates", {})]
    for sym in syms:
        free.append(("open_interest", {"symbol": sym}))
        free.append(("orderbook_depth", {"symbol": sym}))
    return {
        "kind": "crowding", "goal_text": gt,
        "free_tools": free, "paid_symbols": [],
        "objective": {"kind": "crowding", "goal_text": gt, "symbols": list(syms)},
    }


def goal_strategy_spec(day: int, override: list[str] | None) -> dict:
    """Flagship v2 (hackathon) — produce a backtestable strategy spec.

    Free intel for prices/regime; then the buyer-side trust step (verified_route)
    to vet the marketplace; then PAID CMC DEX data (no free equivalent) for the
    target token. Honest routing throughout: pay only what isn't free.
    Force-only (FLAGSHIP_GOAL=strategy_spec) — never auto-rotates, never spends
    on a random day."""
    syms = override or ["BTC", "ETH", "BNB"]
    target = (os.environ.get("FLAGSHIP_TARGET_TOKEN", "").strip() or "BNB").upper()
    gt = (f"Build & backtest a strategy spec for {target} on BSC/PancakeSwap: "
          f"free regime intel + vetted (verified_route) CMC DEX data")
    return {
        "kind": "strategy",
        "goal_text": gt,
        "free_tools": [
            ("fear_greed_index", {}), ("funding_rates", {}),
            ("market_snapshot", {}), ("crypto_news", {"currencies": ",".join(syms)}),
        ],
        "paid_symbols": [],                 # paid path = verified_route + CMC (in the branch)
        "target_token": target,
        "objective": {"kind": "strategy", "goal_text": gt, "target_token": target},
    }


# One need per rotation slot: six identical "dex pair liquidity" runs in a row
# taught us nothing about the marketplace. FLAGSHIP_VR_NEED still overrides.
_VR_NEEDS = [
    "dex pair liquidity", "token price feed", "wallet balance lookup",
    "crypto news headlines", "token security scan", "web search",
    "gas price oracle",
]


def goal_verified_route(day: int, override: list[str] | None) -> dict:
    """Daily buyer-side trust run — vet the x402 marketplace and settle ONE paid
    verified_route ($0.01) under the cap. The autonomous, on-chain proof that an
    agent pays for trust BEFORE it spends: sweep the catalog, collapse sybils,
    return the real used provider. Free regime intel for context; the only paid
    leg is the single verified_route call."""
    need = os.environ.get("FLAGSHIP_VR_NEED", "").strip() or _VR_NEEDS[day % len(_VR_NEEDS)]
    gt = (f"Vet the x402 marketplace for '{need}' — pay verified_route for the "
          f"real, used provider before trusting a stranger")
    return {
        "kind": "vetting",
        "goal_text": gt,
        "free_tools": [
            ("fear_greed_index", {}), ("funding_rates", {}), ("market_snapshot", {}),
        ],
        "paid_symbols": [],                 # paid path = one verified_route call (in the branch)
        "vr_need": need,
        "objective": {"kind": "vetting", "goal_text": gt, "need": need},
    }


_GOAL_BUILDERS = {
    "pretrade_majors": goal_pretrade_majors,
    "regime_brief":    goal_regime_brief,
    "verified_route":  goal_verified_route,
    "pretrade_alts":   goal_pretrade_alts,
    "crowding_watch":  goal_crowding_watch,
    "strategy_spec":   goal_strategy_spec,   # force-only; NOT in _ROTATION
}
# Interleaves paid/free across the 5-day cycle (honest mix): two paid days
# (pretrade_majors, verified_route) + pretrade_alts, with free regime/crowding.
_ROTATION = ["pretrade_majors", "regime_brief", "verified_route", "pretrade_alts", "crowding_watch"]


def select_goal(day_ordinal: int, force: str = "",
                symbols_override: list[str] | None = None) -> dict:
    """Pick the day's goal. PURE. `force` (FLAGSHIP_GOAL) pins a goal for
    demos/testing; otherwise rotate by date. `symbols_override` (FLAGSHIP_SYMBOLS)
    overrides the symbols of a symbol-based goal."""
    name = force if force in _GOAL_BUILDERS else _ROTATION[day_ordinal % len(_ROTATION)]
    spec = _GOAL_BUILDERS[name](day_ordinal, symbols_override)
    spec["name"] = name
    return spec


RAILS = ("base", "stacks")


def select_rail(day_ordinal: int, rail_env: str = "", has_stacks_key: bool = False) -> str:
    """Which rail settles this run's gateway-paid calls. PURE.

    `rail_env` (FLAGSHIP_RAIL) pins "base" or "stacks", or "alternate" puts
    odd days on Stacks and even days on Base. Unset, the rail follows the
    keys on hand: Stacks when a Stacks key is configured, Base otherwise.
    Stacks is never chosen without a key — the run would fail on the first
    paid call.
    """
    r = (rail_env or "").strip().lower()
    if r == "alternate":
        r = "stacks" if day_ordinal % 2 else "base"
    elif r not in RAILS:
        r = "stacks" if has_stacks_key else "base"
    if r == "stacks" and not has_stacks_key:
        return "base"
    return r


def payer_address(wallet, rail: str) -> str:
    """The address that pays this run on `rail` — what the ledger keys the
    run on (a c32 address on Stacks, the EVM address on Base)."""
    if rail == "stacks":
        return getattr(wallet, "stacks_address", None) or ""
    return getattr(wallet, "base_address", None) or ""


def session_kwargs(session_cls, rail: str, max_per_leg: str, log_fn=log):
    """Keyword arguments for the run's Session, or None when the run must not
    start.

    The per-leg ceiling bounds what a single 402 can ask for. Gateway legs are
    quoted from the registry, but the CMC leg is an external URL with no quote:
    it is gated against a hardcoded price and would otherwise sign whatever
    its 402 demands, up to everything left in the run cap.

    The ceiling is passed only when the installed SDK accepts it. The cron
    installs the SDK from PyPI on its own pin, so an argument this code knows
    about can be one the running SDK does not — and an unexpected keyword is a
    TypeError before the first call, a dead run with nothing on the ledger.
    An older SDK gets the run cap alone, said out loud in the log."""
    import inspect
    kw = {"prefer_chain": "stacks"} if rail == "stacks" else {}
    try:
        per_leg = Decimal(str(max_per_leg).strip())
        if per_leg <= 0:
            raise ValueError("must be positive")
    except Exception as e:
        log_fn(f"FATAL: FLAGSHIP_MAX_PER_LEG={max_per_leg!r} is not a USD amount ({e})")
        return None
    try:
        params = inspect.signature(session_cls.__init__).parameters
    except (TypeError, ValueError):
        params = {}
    if "max_per_call" in params:
        kw["max_per_call"] = str(per_leg)
    else:
        log_fn("WARN: installed agentpay SDK has no max_per_call; the per-leg "
               "ceiling is off and external legs are bounded by the run cap only")
    return kw


def _redeem_uncertain(s, exc, log_fn=log, *, wait_s: float = 300.0):
    """A Stacks payment that was broadcast but not confirmed inside the
    gateway's settle window raises SettlementUncertain. The spend is already
    recorded against the cap; redeeming re-presents the same signed tx once
    it confirms, so the verdict is not lost. Returns the tool data, or None
    when still unconfirmed / refused (the leg stays on the receipt as
    uncertain either way)."""
    from agentpay import PaymentFailed
    txid = getattr(exc, "tx_hash", None)
    log_fn(f"settlement uncertain (tx {txid}) — waiting for confirmation to redeem")
    try:
        out = s.redeem(exc, wait_s=wait_s, poll_s=10)
    except PaymentFailed as e:          # SettlementUncertain is a PaymentFailed
        log_fn(f"redeem did not complete: {type(e).__name__}: {str(e)[:160]}")
        return None
    except Exception as e:
        # Redeem re-presents the tx over HTTP, so a transport error is a normal
        # outcome here. This runs inside the caller's `except
        # SettlementUncertain`, where the sibling handlers no longer apply — so
        # anything escaping kills the run after the money is spent, losing the
        # note, the receipt and every verdict already bought.
        log_fn(f"redeem did not complete: {type(e).__name__}: {str(e)[:160]}")
        return None
    return (out or {}).get("result") if isinstance(out, dict) else out


def _funding_bias(funding: dict | None) -> str | None:
    """same vote-share rule as the regime line — a bias needs
    ≥1/3 of rated venues behind it, not a plurality of the non-neutral few.
    This feeds /ledger regime findings and the strategy entry-bias gate, so
    it must not claim conviction a mostly-neutral basket doesn't have."""
    return _funding_vote((funding or {}).get("rates") or [])


def compact_verdict(v: dict) -> dict:
    """pre_trade_check data → verdict + the sub-tools it fanned out to, with each
    sub-tool's real reading. This is what makes the $0.01 legible: one call =
    several live data sources synthesized."""
    subtools = []
    for factor, f in (v.get("factors") or {}).items():
        subtools.append({
            "tool":    _FACTOR_TOOL.get(factor, factor),
            "factor":  factor,
            "level":   (f or {}).get("level"),
            "reading": (f or {}).get("reason"),
        })
    return {"verdict": v.get("verdict"), "subtools": subtools}


def build_findings(kind: str, intel_calls: list[dict], verdicts: dict[str, dict]) -> dict:
    """Structured 'what came back' for the run, by goal kind. PURE.

    intel_calls is an ordered list of {tool, params, data} (data may be None)."""
    def find(tool):
        return next((c["data"] for c in reversed(intel_calls) if c["tool"] == tool), None)

    if kind == "pre_trade":
        return {"verdicts": {sym: compact_verdict(v) for sym, v in verdicts.items()}}

    if kind == "regime":
        fg, fr = find("fear_greed_index"), find("funding_rates")
        ns = news_summary(find("crypto_news"))
        tvl = find("defi_tvl")
        # defi_tvl(no args) returns a top_protocols leaderboard (incl. CEXs), not
        # a single total — surface the largest by name+TVL rather than a misleading
        # sum. Fall back to a real total only when the tool returned one.
        top = (tvl or {}).get("top_protocols") if isinstance(tvl, dict) else None
        defi_top = None
        if isinstance(top, list) and top:
            lead = max(top, key=lambda p: p.get("tvl", 0) if isinstance(p, dict) else 0)
            defi_top = {"name": lead.get("name"), "tvl": lead.get("tvl")}
        return {"regime": {
            "fear_greed":       (fg or {}).get("value"),
            "fear_greed_label": (fg or {}).get("value_classification"),
            "funding_bias":     _funding_bias(fr),
            "headlines":        (ns or {}).get("count"),
            "news_sentiment":   (ns or {}).get("net_sentiment"),
            "gas_gwei":         (find("gas_tracker") or {}).get("standard_gwei"),
            "defi_tvl_usd":     _tvl_total(tvl),
            "defi_top":         defi_top,
        }}

    if kind == "crowding":
        rows: dict[str, dict] = {}
        for c in intel_calls:
            sym = (c.get("params") or {}).get("symbol")
            if not sym:
                continue
            d = c.get("data") or {}
            row = rows.setdefault(sym, {})
            if c["tool"] == "open_interest":
                row["oi_usd"] = d.get("total_oi_usd")
                row["oi_change_24h_pct"] = d.get("oi_change_24h_pct")
                row["long_short_ratio"] = d.get("long_short_ratio")
            elif c["tool"] == "orderbook_depth":
                row["spread_pct"] = d.get("spread_pct")
        return {"crowding": rows, "funding_bias": _funding_bias(find("funding_rates"))}

    return {}


# ── The run ───────────────────────────────────────────────────────────────────

def main() -> int:
    from agentpay import AgentWallet, Session, PaymentFailed, RefundPending

    # Config first, credentials second: both are fatal and both are free, and a
    # spend limit that does not parse should be named here rather than raised
    # from inside the SDK at Session construction — a dead run with nothing on
    # the ledger. Same treatment session_kwargs gives the per-leg ceiling.
    _raw_cap = (os.environ.get("FLAGSHIP_MAX_SPEND") or "0.25").strip()
    try:
        if Decimal(_raw_cap) <= 0:
            raise ValueError("must be positive")
    except Exception as e:
        log(f"FATAL: FLAGSHIP_MAX_SPEND={_raw_cap!r} is not a USD amount ({e})")
        return 1
    max_spend = _raw_cap

    stellar_secret = os.environ.get("FLAGSHIP_STELLAR_SECRET", "")
    base_key       = os.environ.get("FLAGSHIP_BASE_KEY", "")
    if not (stellar_secret and base_key):
        log("FATAL: FLAGSHIP_STELLAR_SECRET and FLAGSHIP_BASE_KEY are required")
        return 1
    override = [s.strip().upper() for s in
                os.environ.get("FLAGSHIP_SYMBOLS", "").split(",") if s.strip()] or None
    force_goal = os.environ.get("FLAGSHIP_GOAL", "").strip()

    day_ordinal = datetime.now(tz=timezone.utc).date().toordinal()
    spec = select_goal(day_ordinal, force=force_goal, symbols_override=override)
    objective = dict(spec["objective"])
    objective["cap_usdc"] = str(max_spend)

    # Rail: gateway-paid calls settle on Base (USDC) or, with a Stacks key,
    # on Stacks (sBTC). The cap is the same USD figure either way.
    stacks_key = os.environ.get("FLAGSHIP_STACKS_KEY", "").strip()
    rail = select_rail(day_ordinal, os.environ.get("FLAGSHIP_RAIL", ""), bool(stacks_key))
    wallet_kw = {"secret_key": stellar_secret, "network": "mainnet", "base_key": base_key}
    if stacks_key:
        wallet_kw["stacks_key"] = stacks_key
    wallet = AgentWallet(**wallet_kw)
    if not getattr(wallet, "base_address", None):
        # Needed on both rails: keepalive and the CMC leg always settle on Base.
        # Without this the run proceeds with an empty payer, every paid leg
        # fails, and a free-only goal still exits 0 — so the cron reports
        # success while the ledger records a run with no wallet.
        log(f"FATAL: FLAGSHIP_BASE_KEY did not load a Base wallet "
            f"({getattr(wallet, 'base_disabled_reason', 'unknown')}) — it must "
            f"be the 0x… private key, not the address")
        return 1
    if rail == "stacks" and not getattr(wallet, "stacks_address", None):
        log(f"FATAL: FLAGSHIP_STACKS_KEY set but the Stacks wallet did not load: "
            f"{getattr(wallet, 'stacks_disabled_reason', 'unknown')}")
        return 1
    session_kw = session_kwargs(Session, rail, os.environ.get("FLAGSHIP_MAX_PER_LEG", "0.02"))
    if session_kw is None:
        return 1
    s = Session(wallet=wallet, gateway_url=GATEWAY, max_spend=max_spend, **session_kw)
    payer = payer_address(wallet, rail)
    objective["rail"] = rail
    run_at = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    run_at_iso = datetime.now(tz=timezone.utc).isoformat()
    log(f"run start {run_at} | goal {spec['name']} | rail {rail} | wallet {payer} | cap ${max_spend}")
    log(f"goal: {spec['goal_text']}")

    paid_symbols = list(spec["paid_symbols"])
    free_step_names = [t for t, _ in spec["free_tools"]]

    # 1-2. PLAN + ESTIMATE — price everything before spending a cent.
    # estimate_plan prices registry tools (verified_route included); external CMC
    # x402 calls aren't in the registry, so for the strategy goal the plan covers
    # the vetting step and the CMC legs are gated live by the session cap.
    if spec["kind"] in ("strategy", "vetting"):
        plan_steps = free_step_names + ["verified_route"]
    else:
        plan_steps = free_step_names + ["pre_trade_check"] * len(paid_symbols)
    plan = s.estimate_plan(plan_steps)
    log(f"plan: total ${plan['total_usdc']} for {len(plan_steps)} steps | "
        f"fits budget: {plan.get('fits_budget')}")
    if spec["kind"] != "strategy" and plan.get("fits_budget") is False:
        # Trim paid steps until the plan fits — the cap is the law. Free intel
        # is never trimmed (it costs nothing against the cap).
        while paid_symbols and plan.get("fits_budget") is False:
            paid_symbols.pop()
            plan = s.estimate_plan(free_step_names + ["pre_trade_check"] * len(paid_symbols))
        log(f"plan trimmed to fit: {len(paid_symbols)} paid verdicts")

    # 3. EXECUTE — free tools first (these cost $0 and never settle on-chain)
    intel_calls: list[dict] = []
    free_used: list[str] = []
    for tool, params in spec["free_tools"]:
        try:
            data = s.call(tool, params).data
            intel_calls.append({"tool": tool, "params": params, "data": data})
            free_used.append(tool)
        except Exception as e:
            log(f"free tool {tool} failed: {e}")
            intel_calls.append({"tool": tool, "params": params, "data": None})

    def _last(tool):
        return next((c["data"] for c in reversed(intel_calls) if c["tool"] == tool), None)

    # keep our own Bazaar listings alive. The checks are free; a $0.01 call
    # settles ONLY for a paid tool that has actually dropped out of the index.
    # Placed before the goal branches (which return) so it runs on every goal
    # kind, and wrapped so it can never cost us the run.
    try:
        listing_keepalive.keepalive_all(s, log, enabled=_keepalive_enabled())
    except Exception as e:
        log(f"keepalive: unexpected error ({type(e).__name__}: {e})")

    # Flagship v2 (hackathon): strategy goal has its own paid path —
    # verified_route vetting + CMC consume → backtestable strategy spec.
    if spec["kind"] == "strategy":
        return run_strategy(s, spec, intel_calls, run_at, run_at_iso,
                            payer, max_spend, objective, plan)

    if spec["kind"] == "vetting":
        return run_vetting(s, spec, intel_calls, run_at, run_at_iso,
                           payer, max_spend, objective, plan)

    # Paid verdicts (only on pre_trade goals) — stop the moment the cap says stop
    verdicts: dict[str, dict] = {}
    skipped: dict[str, str] = {}
    log(f"paid phase: {len(paid_symbols)} symbol(s) — {', '.join(paid_symbols)}")
    for sym in paid_symbols:
        if s.would_exceed(s.tool_cost_usd("pre_trade_check") or Decimal("0.01")):
            skipped[sym] = "budget cap reached"
            continue
        try:
            r = s.call("pre_trade_check",
                       {"symbol": sym, "size_usd": TRADE_SIZE_USD, "side": "long"})
            verdicts[sym] = r.data
            log(f"bought verdict {sym}: {r.data.get('verdict')} | tx {r.tx}")
        except SettlementUncertain as e:
            # Stacks: broadcast, not yet confirmed. The spend is booked; the
            # verdict is redeemed once the tx confirms.
            data = _redeem_uncertain(s, e)
            if data is not None:
                verdicts[sym] = data
                log(f"redeemed verdict {sym}: {(data or {}).get('verdict') if isinstance(data, dict) else data} | tx {e.tx_hash}")
            else:
                skipped[sym] = "settlement uncertain"
        except (PaymentFailed, RefundPending) as e:
            log(f"paid verdict {sym} failed: {e}")
            skipped[sym] = "payment failed"
        except Exception as e:
            # One unexpected paid-call error must not kill the whole run.
            log(f"paid verdict {sym} error: {type(e).__name__}: {e}")
            skipped[sym] = f"error: {type(e).__name__}"

    # 4. PUBLISH — note + structured findings + receipt
    regime = regime_line(_last("fear_greed_index"), _last("funding_rates"))
    context = context_line(_last("crypto_news"), _last("gas_tracker"), _last("defi_tvl"))
    findings = build_findings(spec["kind"], intel_calls, verdicts)
    if spec["kind"] == "pre_trade":
        note = compose_note(run_at, regime, verdicts, skipped, context=context)
    else:
        note = f"AgentPay flagship — {run_at}\nGoal: {spec['goal_text']}\nRegime: {regime}"
        if context:
            note += f"\nContext: {context}"
    receipt = s.spending_summary()
    free_intel = {
        "tools": free_used,
        "news": news_summary(_last("crypto_news")),
        "gas_gwei": (_last("gas_tracker") or {}).get("standard_gwei"),
        "defi_tvl_usd": _tvl_total(_last("defi_tvl")),
    }
    print("\n" + note + "\n", flush=True)
    print("FLAGSHIP_NOTE " + json.dumps({
        "run_at": run_at,
        "goal": spec["name"],
        "note": note,
        "verdicts": {k: v.get("verdict") for k, v in verdicts.items()},
        "receipt": receipt,
        "wallet": payer,
    }), flush=True)
    log(f"run done | spent {receipt['spent']} of {receipt['budget']} "
        f"across {receipt['calls']} calls")

    # 5. PERSIST — POST the full run to the gateway so /ledger can show what the
    # agent asked, how it spent, and what came back. Best-effort: a failure here
    # never affects the exit code (any spend already settled on-chain).
    publish_run({
        "run_at": run_at,
        "run_at_iso": run_at_iso,
        "wallet": payer,
        "max_spend": str(max_spend),
        "objective": objective,
        "plan": plan,
        "regime": regime,
        "context": context,
        "verdicts": verdicts,
        "skipped": skipped,
        "findings": findings,
        "receipt": receipt,
        "free_intel": free_intel,
        "note": note,
    })

    # A pre_trade run that bought no verdict at all is a failure worth surfacing;
    # free-only goals (regime/crowding) succeed as long as they ran.
    if spec["kind"] == "pre_trade":
        return 0 if verdicts or not paid_symbols else 1
    return 0


def run_vetting(s, spec, intel_calls, run_at, run_at_iso, payer, max_spend, objective, plan):
    """Daily buyer-side trust path (verified_route goal).

    Free regime intel for context, then settle ONE paid verified_route ($0.01)
    under the cap — the autonomous, on-chain proof that the agent vets the
    marketplace before it pays a stranger. verified_route settles through the
    gateway (a normal Base tx in payment_logs), so no off-gateway reconcile is
    needed. Degrades gracefully if the cap or a payment failure blocks it.
    """
    from decimal import Decimal
    from agentpay import PaymentFailed, RefundPending

    def last(tool):
        return next((c["data"] for c in reversed(intel_calls) if c["tool"] == tool), None)

    PRICE = Decimal("0.01")
    need = spec["vr_need"]

    vetting = None
    if not s.would_exceed(PRICE):
        try:
            vr = s.call("verified_route",
                        {"need": need, "budget_usd": float(s.remaining_usd())})
            vetting = vr.data
            rec = (vetting or {}).get("recommendation") or {}
            log(f"verified_route: {(vetting or {}).get('vetting')} | "
                f"rec {rec.get('name')} ({rec.get('payers30d')} payers) | tx {getattr(vr, 'tx', None)}")
        except SettlementUncertain as e:
            vetting = _redeem_uncertain(s, e)
            if vetting is None:
                log("verified_route: settlement uncertain, verdict not redeemed")
        except (PaymentFailed, RefundPending) as e:
            log(f"verified_route failed: {e}")
        except Exception as e:
            log(f"verified_route error: {type(e).__name__}: {e}")
    else:
        log("verified_route skipped — cap reached")

    regime_text = regime_line(last("fear_greed_index"), last("funding_rates"))
    receipt = s.spending_summary()
    rec = (vetting or {}).get("recommendation") or {}
    note = (f"AgentPay flagship — {run_at}\nGoal: {spec['goal_text']}\n"
            f"Regime: {regime_text}")
    if vetting:
        note += f"\nVetted: {vetting.get('vetting')}"
        if rec.get("name"):
            note += f" → {rec.get('name')} ({rec.get('payers30d')} payers)"
    print("\n" + note + "\n", flush=True)
    print("FLAGSHIP_VETTING " + json.dumps({
        "run_at": run_at, "goal": spec["name"], "note": note,
        "vetting": vetting, "receipt": receipt, "wallet": payer,
    }), flush=True)
    log(f"run done | spent {receipt['spent']} of {receipt['budget']} "
        f"across {receipt['calls']} calls")

    publish_run({
        "run_at": run_at, "run_at_iso": run_at_iso, "wallet": payer,
        "max_spend": str(max_spend), "objective": objective, "plan": plan,
        "regime": regime_text, "context": "",
        "findings": {"vetting": vetting},
        "receipt": receipt, "note": note,
    })
    return 0


def run_strategy(s, spec, intel_calls, run_at, run_at_iso, payer, max_spend, objective, plan):
    """Flagship v2 paid path (hackathon strategy goal).

    Vet the marketplace (verified_route) → consume CMC DEX data (the one leg with
    no free equivalent; honest routing keeps prices/regime free) → assemble a
    backtestable strategy spec → publish + persist. Each paid leg is gated by the
    session cap and degrades gracefully on failure.
    """
    from decimal import Decimal
    from agentpay import PaymentFailed, RefundPending

    def last(tool):
        return next((c["data"] for c in reversed(intel_calls) if c["tool"] == tool), None)

    target = spec["target_token"]
    PRICE = Decimal("0.01")

    # Honest routing: what's free vs what's worth paying for (surfaced in output).
    needs = ["spot_price", "market_regime", "dex_token_discovery", "dex_pair_liquidity"]
    routing = strategy.routing_table(needs)
    log("routing: " + "; ".join(f"{r['need']}={r['decision']}" for r in routing))

    # ── Buyer-side trust step: vet before paying a stranger ──
    vetting = None
    if not s.would_exceed(PRICE):
        try:
            vr = s.call("verified_route",
                        {"need": "dex pair liquidity data",
                         "budget_usd": float(s.remaining_usd())})
            vetting = vr.data
            rec = (vetting or {}).get("recommendation") or {}
            log(f"verified_route: {(vetting or {}).get('vetting')} | "
                f"rec {rec.get('name')} ({rec.get('payers30d')} payers) | tx {getattr(vr, 'tx', None)}")
        except SettlementUncertain as e:
            vetting = _redeem_uncertain(s, e)
            if vetting is None:
                log("verified_route: settlement uncertain, verdict not redeemed")
        except (PaymentFailed, RefundPending) as e:
            log(f"verified_route failed: {e}")
        except Exception as e:
            log(f"verified_route error: {type(e).__name__}: {e}")

    # ── Consume CMC DEX data — the ONE paid leg with no free equivalent ──
    # dex_search returns token + price + liquidity in a single response, so a
    # single $0.01 call settles the whole DEX-data need (honest routing: don't
    # pay twice — no separate dex_pairs call).
    token = {"symbol": target, "name": target, "address": None, "network": None}
    liquidity: dict = {}
    cmc_calls: list[dict] = []
    if not s.would_exceed(PRICE):
        try:
            # External x402 seller: settles on Base regardless of the run's rail.
            r = s.call(strategy.cmc_url("dex_search", {"q": target}), chain="base")
            matches = strategy.parse_dex_search(r.data)
            cmc_calls.append({"endpoint": "dex_search", "matches": len(matches),
                              "tx": getattr(r, "tx", None)})
            if matches:
                m0 = matches[0]
                token = {**token, **{k: v for k, v in m0.items()
                                     if v and k in ("name", "symbol", "address", "network")}}
                liquidity = {"liquidity_usd": m0.get("liquidity_usd"),
                             "price_usd": m0.get("price_usd"),
                             "volume_24h": m0.get("volume_24h")}
            log(f"CMC dex_search '{target}': {len(matches)} matches | "
                f"liq {liquidity.get('liquidity_usd')} | tx {getattr(r, 'tx', None)}")
        except (PaymentFailed, RefundPending) as e:
            log(f"CMC dex_search failed: {e}")
        except Exception as e:
            log(f"CMC dex_search error: {e}")

    # ── Backtest the rule on free history (the cooked dish, not just a recipe) ──
    bt_summary = run_backtest(target)

    # ── Assemble the backtestable spec (free regime + paid CMC data + results) ──
    regime = strategy.regime_gate((last("fear_greed_index") or {}).get("value"),
                                  _funding_bias(last("funding_rates")))
    receipt = s.spending_summary()
    spec_out = strategy.build_strategy_spec(
        token=token, regime=regime, liquidity=liquidity,
        routing=routing, receipt=receipt, run_at=run_at,
        backtest_results=bt_summary,
    )

    regime_text = regime_line(last("fear_greed_index"), last("funding_rates"))
    note = (f"AgentPay flagship v2 — {run_at}\nGoal: {spec['goal_text']}\n"
            f"Regime: {regime_text}\n"
            f"Strategy: {spec_out['name']} (entry_bias={regime['entry_bias']})")
    # Trim the survivor list for output/persistence — the recommendation + catalog
    # carry the proof; the full 60+ list bloats the payload (and the ledger row).
    vetting_pub = (dict(vetting, survivors=(vetting.get("survivors") or [])[:8])
                   if isinstance(vetting, dict) else vetting)
    print("\n" + note + "\n", flush=True)
    print("FLAGSHIP_STRATEGY " + json.dumps({
        "run_at": run_at, "goal": spec["name"], "note": note,
        "strategy_spec": spec_out, "vetting": vetting_pub, "cmc_calls": cmc_calls,
        "receipt": receipt, "wallet": payer,
    }), flush=True)
    log(f"run done | spent {receipt['spent']} of {receipt['budget']} "
        f"across {receipt['calls']} calls")

    publish_run({
        "run_at": run_at, "run_at_iso": run_at_iso, "wallet": payer,
        "max_spend": str(max_spend), "objective": objective, "plan": plan,
        "regime": regime_text, "context": "",
        "findings": {"strategy_spec": spec_out, "vetting": vetting_pub},
        "receipt": receipt, "note": note,
    })
    return 0


# The ingest is the only copy of the run that reaches the ledger: a run that
# completes and then loses this one POST leaves no row anywhere, so a
# transient stall costs a whole day. Retries are safe because the gateway
# keys the row on run_at, so a POST that landed but whose response was lost
# is a no-op the second time.
INGEST_ATTEMPTS = 3
INGEST_BACKOFF_S = (2.0, 5.0)
INGEST_TIMEOUT_S = 30.0


def publish_run(payload: dict, *, sleep=None) -> bool:
    """POST a completed run to the gateway's flagship ingest endpoint.

    Auth is a shared secret (FLAGSHIP_INGEST_SECRET) sent as a header; the gateway
    holds the Supabase credentials and does the write, so the flagship stays a
    credential-free HTTP customer. No-op (returns False) when the secret is unset.
    Best-effort: a transport error or a 5xx is retried with backoff, a 4xx is
    not (the secret or the payload is wrong, and the same request would get the
    same answer); the final failure is logged and swallowed.
    """
    secret = os.environ.get("FLAGSHIP_INGEST_SECRET", "")
    if not secret:
        log("ingest skipped — FLAGSHIP_INGEST_SECRET unset")
        return False
    import time
    import urllib.error
    import urllib.request
    sleep = sleep or time.sleep
    body_bytes = json.dumps(payload).encode()
    for attempt in range(1, INGEST_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(
                f"{GATEWAY}/v1/flagship/run",
                data=body_bytes,
                headers={"Content-Type": "application/json",
                         "X-Flagship-Secret": secret,
                         # Cloudflare rejects urllib's default User-Agent
                         # at the edge, before the gateway sees the request.
                         "User-Agent": "Mozilla/5.0 (compatible; x402-client)"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=INGEST_TIMEOUT_S) as resp:
                status = resp.status
                try:
                    body = json.loads(resp.read().decode() or "{}")
                except Exception:
                    body = {}
            # A 202 means the gateway accepted but did not store the run, so
            # the reasoning would be missing on /ledger. Only stored=True is ok.
            stored = bool(body.get("stored"))
            if stored:
                log("ingest ok → /v1/flagship/run (stored)")
            else:
                log(f"ingest NOT STORED → /v1/flagship/run (HTTP {status}, "
                    f"stored={body.get('stored')!r}) — reasoning will be missing on /ledger")
            return stored
        except urllib.error.HTTPError as e:
            if e.code < 500:
                log(f"ingest failed: HTTP {e.code} — not retrying")
                return False
            err = f"HTTP {e.code}"
        except Exception as e:
            err = str(e) or type(e).__name__
        if attempt < INGEST_ATTEMPTS:
            delay = INGEST_BACKOFF_S[min(attempt - 1, len(INGEST_BACKOFF_S) - 1)]
            log(f"ingest attempt {attempt}/{INGEST_ATTEMPTS} failed: {err} — retrying in {delay:g}s")
            sleep(delay)
        else:
            log(f"ingest failed after {INGEST_ATTEMPTS} attempts: {err}")
    return False


if __name__ == "__main__":
    sys.exit(main())
