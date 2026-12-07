"""keep our own Bazaar listing alive — check free, pay only if needed.

Bazaar re-indexes a resource from its LIVE 402 at settle time. A listing with
no recurring paid traffic goes stale and drops out of the index entirely:
measured 2026-08-09, `session_create` fell out within three days of its forced
re-index, taking `budget cap`, `spend control` and `session` with it
— the spend-governance category we deliberately chose to own. `verified_route`
and `pre_trade_check` survived only because a real customer buys them every
1-3h, which refreshes their records for free.

So the fix is not a bigger name or a one-off reindex. It is recurring traffic.

Design — check free, settle only on a miss or just before one:

  * The check is a free, read-only Bazaar search. Cadence guessing is avoided
    entirely: we do not settle on a schedule and hope it is inside the decay
    window, we settle when the listing is ACTUALLY missing.
  * A settle costs $0.01 and only happens on a confirmed miss, so the steady
    state is $0.00 for as long as the listing holds.
  * It FAILS CLOSED on spending: if the Bazaar query errors, times out,
    returns something we can't parse, OR returns an empty/missing resources
    list, we do NOT pay. An unreachable index is not evidence that we are
    missing from it — and the brand query can never legitimately come back
    empty while eight rival "AgentPay" products exist, so an empty result is
    an API change or a degraded index, not absence.
  * How often this has to fire IS the decay-rate measurement asks for.
    Every fire is logged, so the run log is the dataset.
  * Settle-on-miss alone leaves a hole: measured 2026-12-06, `sbtc_peg` aged
    out of the index 30 days after its last Base settle, minutes after the
    daily run, and stayed gone until the next one. So an indexed listing whose
    `lastCalledAt` is older than REFRESH_AFTER_DAYS is refreshed BEFORE it
    drops. That is one $0.01 settle per quiet tool roughly every 25 days. A
    listing with no readable `lastCalledAt` is left alone (fail closed).

On honesty: the flagship analyst is a disclosed AgentPay-operated agent that
pays for AgentPay tools with its own funded wallet (see this package's run.py
docstring — it is a real customer by design, and tools/reindex_bazaar.py
already names this wallet "disclosed paying customer"). A keepalive settle is
a real payment for a real product, not invented revenue. It must never be
counted as third-party demand: the payer address is ours and already excluded
wherever customer counts are derived. Keep it that way.

All I/O is injected, so the tests need no network and no wallet.
"""

from __future__ import annotations

import datetime as _dt
import json
import urllib.parse
import urllib.request

BAZAAR_SEARCH = "https://api.cdp.coinbase.com/platform/v2/x402/discovery/search"
UA = "agentpay-keepalive/1.0 (+https://agentpay.tools)"

# The brand term deliberately: it returns a SMALL result set (2 items on
# 2026-08-09), so absence from it is real absence rather than a ranking slip.
# A head term could miss us for ranking reasons and trigger a pointless spend.
PROBE_QUERY = "agentpay"

# The canonical resource made both payable paths declare.
SESSION_RESOURCE_URL = "https://agentpay.tools/v1/session/create"

KEEPALIVE_PARAMS = {"max_spend": "0.10"}

# Bazaar dropped a listing 30 days after its last CDP-settled call (measured
# 2026-12-06). Refresh an indexed listing once its last call is older than
# this, which leaves five daily runs of margin before the drop.
REFRESH_AFTER_DAYS = 25

# The other paid tools, each probed by its own Bazaar service name: the brand
# query returns only some of them. (tool, service name, params a settle sends)
TOOL_LISTINGS = (
    ("pre_trade_check", "AgentPay Pre-Trade Risk Check",
     {"symbol": "ETH", "size_usd": 1000, "side": "long"}),
    ("verified_route", "AgentPay x402 Trust Oracle",
     {"need": "crypto prices", "budget_usd": 0.01}),
    ("funding_spread", "AgentPay Funding Spread", {"symbol": "BTC"}),
    ("sbtc_peg", "AgentPay sBTC Peg", {}),
)


def tool_resource_url(tool: str) -> str:
    return f"https://agentpay.tools/tools/{tool}/call"


def _search(query: str, timeout: int = 20) -> dict:
    url = f"{BAZAAR_SEARCH}?query={urllib.parse.quote(query)}"
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
        return json.loads(r.read().decode())


def indexed_urls(payload: dict) -> set[str]:
    """Every resource url in a Bazaar search payload, however it is shaped.

    Bazaar returns `resource` as either a bare url string or an object with a
    `url` field; tolerate both rather than trusting one shape.
    """
    out: set[str] = set()
    for row in (payload or {}).get("resources", []) or []:
        res = row.get("resource")
        url = res if isinstance(res, str) else (res or {}).get("url", "")
        if url:
            out.add(url.rstrip("/"))
    return out


def is_indexed(payload: dict, resource_url: str = SESSION_RESOURCE_URL) -> bool:
    return resource_url.rstrip("/") in indexed_urls(payload)


def _parse_ts(value) -> _dt.datetime | None:
    """Bazaar timestamps look like 2026-11-28T03:30:58.2Z, with a fraction of
    any length or none. Parse to an aware UTC datetime; None if unreadable."""
    if not isinstance(value, str) or len(value) < 19:
        return None
    try:
        t = _dt.datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return t.replace(tzinfo=_dt.timezone.utc)


def last_called_at(payload: dict,
                   resource_url: str = SESSION_RESOURCE_URL) -> _dt.datetime | None:
    """When Bazaar last saw a settled call for this listing, or None."""
    want = resource_url.rstrip("/")
    for row in (payload or {}).get("resources", []) or []:
        res = row.get("resource")
        url = res if isinstance(res, str) else (res or {}).get("url", "")
        if url.rstrip("/") != want:
            continue
        # Bazaar puts the timestamp at row.quality.lastCalledAt (checked
        # 2026-12-07); row.lastUpdated carries the same moment. Take the first
        # one that parses, so a renamed or moved field degrades to "unknown".
        quality = row.get("quality") if isinstance(row.get("quality"), dict) else {}
        nested = res if isinstance(res, dict) else {}
        for raw in (quality.get("lastCalledAt"), row.get("lastCalledAt"),
                    nested.get("lastCalledAt"), row.get("lastUpdated")):
            seen = _parse_ts(raw)
            if seen is not None:
                return seen
        return None
    return None


def days_since_last_call(payload: dict, resource_url: str = SESSION_RESOURCE_URL,
                         now: _dt.datetime | None = None) -> float | None:
    """Age of the listing's last settled call in days; None when unknown."""
    seen = last_called_at(payload, resource_url)
    if seen is None:
        return None
    now = now or _dt.datetime.now(_dt.timezone.utc)
    return (now - seen).total_seconds() / 86400


def keepalive(session, log, *, search=_search, query: str = PROBE_QUERY,
              resource_url: str = SESSION_RESOURCE_URL,
              enabled: bool = True, price=None,
              tool: str = "session_create", params: dict | None = None,
              now: _dt.datetime | None = None,
              refresh_after_days: float = REFRESH_AFTER_DAYS) -> dict:
    """Check one listing; settle one $0.01 call of `tool` if it is gone, or if
    its last settled call is old enough that it is about to drop.

    `session` is the analyst's live Session (budget cap enforced by it).
    Returns a JSON-safe dict for the run payload. Never raises.
    """
    if not enabled:
        return {"ran": False, "reason": "disabled"}

    try:
        payload = search(query)
    except Exception as e:
        # Fail closed: an unreachable index is not proof we are absent.
        log(f"keepalive: Bazaar check failed ({type(e).__name__}: {e}) "
            f"— not settling")
        return {"ran": True, "indexed": None, "settled": False,
                "reason": f"check failed: {type(e).__name__}"}

    rows = payload.get("resources") if isinstance(payload, dict) else None
    if not rows:
        # Also fail closed. The brand query can never legitimately be empty —
        # eight rival "AgentPay" products guarantee matches — so an empty or
        # missing resources list means the API changed shape or the index is
        # degraded, not that we are absent. Treating it as absence would buy
        # a $0.01 settle on every run until someone noticed the log line.
        log(f"keepalive: implausible Bazaar payload for {query!r} "
            f"(resources missing/empty) — not settling")
        return {"ran": True, "indexed": None, "settled": False,
                "reason": "implausible payload: resources missing/empty"}

    indexed = is_indexed(payload, resource_url)
    if indexed:
        age = days_since_last_call(payload, resource_url, now)
        if age is None or age <= refresh_after_days:
            seen = "unknown" if age is None else f"{age:.0f}d ago"
            log(f"keepalive: {tool} listing is indexed, last call {seen} "
                f"— nothing to do ($0.00)")
            return {"ran": True, "indexed": True, "settled": False,
                    "reason": "already indexed"}
        reason = f"last call {age:.0f}d ago, refreshed before the drop"
        log(f"keepalive: {tool} listing is indexed but its last call was "
            f"{age:.0f}d ago (limit {refresh_after_days:g}d) — refreshing it")
    else:
        reason = "listing was de-indexed"
        log(f"keepalive: {tool} listing MISSING from Bazaar "
            f"({len(indexed_urls(payload))} results for {query!r}) "
            f"— refreshing it")

    cost = price if price is not None else (
        session.tool_cost_usd(tool) or _default_cost())
    if session.would_exceed(cost):
        log("keepalive: budget cap reached — listing left stale")
        return {"ran": True, "indexed": indexed, "settled": False,
                "reason": "budget cap reached"}

    try:
        # The Bazaar indexes CDP-settled (Base) payments, so the keepalive
        # settles on Base whatever rail the run itself is on.
        r = session.call(
            tool, dict(KEEPALIVE_PARAMS if params is None else params),
            chain="base")
    except Exception as e:
        # Same lesson as 2026-08-07: a paid-call failure degrades, never kills.
        log(f"keepalive: settle failed ({type(e).__name__}: {e})")
        return {"ran": True, "indexed": indexed, "settled": False,
                "reason": f"settle failed: {type(e).__name__}"}

    tx = getattr(r, "tx", None)
    log(f"keepalive: settled {tool} to refresh the listing | tx {tx}")
    return {"ran": True, "indexed": indexed, "settled": True, "tx": tx,
            "reason": reason}


def keepalive_all(session, log, *, search=_search, enabled: bool = True,
                  now: _dt.datetime | None = None) -> dict:
    """Run the keepalive for session_create and every tool in TOOL_LISTINGS.

    Each listing is checked and settled on its own, so one flaky query or one
    failed settle never stops the rest. Returns {tool: result}.
    """
    out = {"session_create": keepalive(session, log, search=search,
                                       enabled=enabled, now=now)}
    for tool, service_name, params in TOOL_LISTINGS:
        out[tool] = keepalive(
            session, log, search=search, query=service_name,
            resource_url=tool_resource_url(tool), enabled=enabled,
            tool=tool, params=params, now=now)
    return out


def _default_cost():
    from decimal import Decimal
    return Decimal("0.01")
