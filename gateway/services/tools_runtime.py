"""
services/tools_runtime.py — Live API implementations for the 14 tools.

Each `_fetch_*` function calls the upstream API for one tool and returns
the response payload. `real_tool_response` dispatches by tool_name and
applies per-tool TTL caching from services.cache.

Constants live here because they're tool-runtime data — `_COINGECKO_IDS`
and `_ERC20_CONTRACTS` only matter inside fetcher
functions. Moving them anywhere else would force callers to import them
from a separate constants module just to read them back here.
"""

import asyncio
from datetime import timezone
import logging
import statistics
import time

import httpx

from gateway.config import settings
from gateway.services import bitflow
from gateway.services.cache import CACHE_TTL, cache_get, cache_set
from gateway.services import funding_spread, sbtc_peg, tool_inputs

logger = logging.getLogger(__name__)


# CoinGecko symbol → coin ID
_COINGECKO_IDS: dict[str, str] = {
    "btc": "bitcoin", "eth": "ethereum", "sol": "solana",
    "usdc": "usd-coin", "usdt": "tether", "bnb": "binancecoin",
    "xrp": "ripple", "ada": "cardano", "avax": "avalanche-2",
    "dot": "polkadot", "matic": "matic-network", "pol": "matic-network",
    "link": "chainlink", "uni": "uniswap", "aave": "aave",
    "doge": "dogecoin", "shib": "shiba-inu", "op": "optimism",
    "arb": "arbitrum", "atom": "cosmos", "near": "near",
    "stx": "blockstack",   # CoinGecko never renamed the id; "stx" resolves to nothing
}

# ERC-20 contract addresses for whale tracking
_ERC20_CONTRACTS: dict[str, str] = {
    "USDC": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
    "USDT": "0xdac17f958d2ee523a2206206994597c13d831ec7",
    "WETH": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
    "ETH":  "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",  # WETH as proxy
    "LINK": "0x514910771af9ca656af840dff83e8264ecf986ca",
    "UNI":  "0x1f9840a85d5af5bf1d1762f925bdaddc4201f984",
    "AAVE": "0x7fc66500c84a76ad7e9c93437bfc5ac33e2ddae9",
    "SHIB": "0x95ad61b0a150d79219dcf64e1e6cc01f0b64c4ce",
}

def _safe_error(e: Exception) -> str:
    """An upstream failure as host and status only. str(e) on an httpx error
    carries the full URL, and some upstreams take our API key in the query."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"upstream {e.request.url.host} returned {e.response.status_code}"
    if isinstance(e, httpx.HTTPError):
        try:
            host = e.request.url.host
        except RuntimeError:
            host = "request"
        return f"upstream {host} failed ({type(e).__name__})"
    # Not an HTTP failure: the type and where it was raised, never the message.
    tb = e.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    where = f" at line {tb.tb_lineno}" if tb is not None else ""
    return f"tool failed ({type(e).__name__}{where})"


async def real_tool_response(tool_name: str, params: dict) -> dict:
    # Second line of defence: the call route refuses these with a 400 first.
    bad = tool_inputs.invalid(tool_name, params)
    if bad:
        return tool_inputs.error_result(bad)

    # Build cache key (include params for tools where they matter)
    if tool_name in CACHE_TTL:
        cache_key = f"{tool_name}:{sorted(params.items())}"
        cached = cache_get(cache_key)
        if cached is not None:
            logger.debug(f"[CACHE] hit for {tool_name}")
            # Copy so the stored entry is never mutated; the flag lets
            # callers distinguish a cached read from a live one.
            return {**cached, "cached": True}
    else:
        cache_key = None

    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            if tool_name == "token_price":
                result = await _fetch_token_price(client, params)
            elif tool_name == "wallet_balance":
                result = await _fetch_wallet_balance(client, params)
            elif tool_name == "gas_tracker":
                result = await _fetch_gas_tracker(client)
            elif tool_name in ("dex_liquidity", "token_market_data"):
                result = await _fetch_dex_liquidity(client, params)
            elif tool_name == "whale_activity":
                result = await _fetch_whale_activity(client, params)
            elif tool_name == "dune_query":
                result = await _fetch_dune_query(client, params)
            elif tool_name == "fear_greed_index":
                result = await _fetch_fear_greed_index(client, params)
            elif tool_name == "crypto_news":
                result = await _fetch_crypto_news(client, params)
            elif tool_name == "defi_tvl":
                result = await _fetch_defi_tvl(client, params)
            elif tool_name == "token_security":
                result = await _fetch_token_security(client, params)
            elif tool_name == "yield_scanner":
                result = await _fetch_yield_scanner(client, params)
            elif tool_name == "funding_rates":
                result = await _fetch_funding_rates(client, params)
            elif tool_name == "funding_spread":
                result = await funding_spread.fetch(client, params)
            elif tool_name == "sbtc_peg":
                result = await sbtc_peg.fetch(client, params)
            elif tool_name == "open_interest":
                result = await _fetch_open_interest(client, params)
            elif tool_name == "orderbook_depth":
                result = await _fetch_orderbook_depth(client, params)
            elif tool_name == "url_reader":
                result = await _fetch_url_reader(client, params)
            elif tool_name == "web_search":
                result = await _fetch_web_search(client, params)
            elif tool_name == "market_snapshot":
                result = await _fetch_market_snapshot(client)
            elif tool_name == "pre_trade_check":
                result = await _fetch_pre_trade_check(params)
            elif tool_name == "verified_route":
                result = await _fetch_verified_route(client, params)
            elif tool_name == "session_create":
                # the registry lists session_create, so standards-pure
                # x402 clients (and the npm MCP) pay it via /tools/session_create/
                # call — which used to charge and then return "no implementation".
                # Mirror the /v1/session/create response (the payment envelope +
                # receipt are added by the tools route itself).
                result = _make_session_create(params)
            else:
                result = {"error": f"No real API implementation for tool: {tool_name}"}
        except Exception as e:
            result = {"error": _safe_error(e)}
            logger.error(f"Real API error for {tool_name}: {result['error']}")

    if cache_key and "error" not in result:
        cache_set(cache_key, result, CACHE_TTL[tool_name])

    return result


def _make_session_create(params: dict) -> dict:
    """Build the session_create result for the generic tools route.

    Mirrors POST /v1/session/create's Step-3 response: session creation is a
    pure response builder (session_id + endpoints; the payment lifecycle rows
    are written by the calling route). Kept in sync with
    gateway/routes/session.py — the canonical Bazaar-anchored endpoint.
    """
    import uuid
    from datetime import datetime, timezone
    from gateway.config import GATEWAY_URL

    return {
        "session_id":     str(uuid.uuid4()),
        "max_spend":      str(params.get("max_spend") or "0.10"),
        "agent_address":  params.get("agent_address"),
        "label":          params.get("label"),
        "gateway_url":    GATEWAY_URL,
        "tools_endpoint": f"{GATEWAY_URL}/tools",
        "created_at":     datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sdk_hint": "Use `from agentpay import Session` to enforce the max_spend cap client-side.",
    }


_CG_COIN_CACHE: dict[str, tuple[str, str | None] | None] = {}

# CoinGecko's keyless tier rate-limits by IP, and every caller shares ours.
_CG_PRICE_TTL = 60.0          # serve a fresh answer from memory
_CG_PRICE_STALE = 600.0       # serve this old an answer when CoinGecko refuses
_CG_PRICE_CACHE: dict[tuple, tuple[float, dict]] = {}


async def _cg_simple_price(client: httpx.AsyncClient, ids: str, **extra) -> dict:
    """/simple/price for `ids` in USD: cached briefly, retried once on a 429,
    and answered from a recent copy when CoinGecko still refuses."""
    key = (ids, tuple(sorted(extra.items())))
    hit = _CG_PRICE_CACHE.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _CG_PRICE_TTL:
        return hit[1]
    try:
        for attempt in (0, 1):
            resp = await client.get(f"{settings.COINGECKO_API_URL}/simple/price",
                                    params={"ids": ids, "vs_currencies": "usd", **extra},
                                    timeout=10.0)
            if resp.status_code != 429 or attempt:
                break
            await asyncio.sleep(1.0)
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        if hit and now - hit[0] < _CG_PRICE_STALE:
            return hit[1]
        raise
    if len(_CG_PRICE_CACHE) > 500:
        _CG_PRICE_CACHE.clear()
    _CG_PRICE_CACHE[key] = (now, data)
    return data


async def _coingecko_coin(client: httpx.AsyncClient, symbol: str) -> tuple[str, str | None] | None:
    """(coin id, name) for a symbol or id, or None. A bare symbol is never used
    as an id: CoinGecko ids like "wif" or "ape" belong to other coins."""
    key = symbol.strip().lower()
    if key in _COINGECKO_IDS:
        return _COINGECKO_IDS[key], None
    if key in _CG_COIN_CACHE:
        return _CG_COIN_CACHE[key]
    resp = await client.get(f"{settings.COINGECKO_API_URL}/search", params={"query": key})
    resp.raise_for_status()
    hits = [c for c in resp.json().get("coins", [])
            if key in (str(c.get("symbol", "")).lower(), c.get("id"))]
    # Several coins share a ticker; the best market-cap rank is the one meant.
    hits.sort(key=lambda c: c.get("market_cap_rank") or 10**9)
    found = (hits[0]["id"], hits[0].get("name")) if hits else None
    if len(_CG_COIN_CACHE) < 2000:
        _CG_COIN_CACHE[key] = found
    return found


async def _fetch_token_price(client: httpx.AsyncClient, params: dict) -> dict:
    symbol = params.get("symbol", "BTC").lower()
    coin = await _coingecko_coin(client, symbol)
    if not coin:
        return {"error": f"Token '{symbol}' not found on CoinGecko"}
    coin_id, name = coin
    data = (await _cg_simple_price(client, coin_id, include_24hr_change="true",
                                   include_market_cap="true")).get(coin_id, {})
    if not data:
        return {"error": f"Token '{symbol}' not found on CoinGecko"}
    return {
        "symbol": symbol.upper(),
        "coin_id": coin_id,
        **({"name": name} if name else {}),
        "price_usd": data.get("usd", 0),
        "change_24h_pct": round(data.get("usd_24h_change") or 0, 4),
        "market_cap_usd": data.get("usd_market_cap", 0),
        "source": "coingecko",
    }


async def _fetch_wallet_balance(client: httpx.AsyncClient, params: dict) -> dict:
    address = params.get("address", "")
    chain = params.get("chain", "stellar")

    if chain == "stellar":
        resp = await client.get(f"https://horizon.stellar.org/accounts/{address}")
        if resp.status_code == 404:
            return {"error": f"Stellar account {address} not found"}
        resp.raise_for_status()
        raw = resp.json()
        balances = []
        for b in raw.get("balances", []):
            balances.append({
                "token": b.get("asset_code", "XLM"),
                "issuer": b.get("asset_issuer", "native"),
                "amount": b.get("balance", "0"),
            })
        return {
            "address": address,
            "chain": "stellar",
            "balances": balances,
            "sequence": raw.get("sequence"),
            "source": "stellar_horizon",
        }

    # Ethereum: fetch ETH balance + top ERC-20 balances via Etherscan
    if not settings.ETHERSCAN_API_KEY:
        return {"error": "ETHERSCAN_API_KEY not configured — get a free key at etherscan.io/register"}

    api_key = settings.ETHERSCAN_API_KEY
    base = "https://api.etherscan.io/v2/api"

    eth_resp = await client.get(base, params={
        "chainid": "1", "module": "account", "action": "balance",
        "address": address, "tag": "latest", "apikey": api_key,
    })
    eth_resp.raise_for_status()
    eth_wei = int(eth_resp.json().get("result", "0"))
    eth_amount = eth_wei / 1e18

    # Discover ERC-20 tokens via recent transfer history
    tok_resp = await client.get(base, params={
        "chainid": "1", "module": "account", "action": "tokentx",
        "address": address, "sort": "desc", "page": 1, "offset": 50,
        "apikey": api_key,
    })
    seen_tokens: dict[str, str] = {}  # symbol → contract
    if tok_resp.status_code == 200:
        for tx in tok_resp.json().get("result", []):
            sym = tx.get("tokenSymbol", "")
            if sym and sym not in seen_tokens:
                seen_tokens[sym] = tx.get("contractAddress", "")

    # Hardcoded decimals for common ERC-20 tokens; fall back to 18
    _ERC20_DECIMALS: dict[str, int] = {
        "USDC": 6, "USDT": 6, "WBTC": 8, "DAI": 18, "WETH": 18,
        "LINK": 18, "UNI": 18, "AAVE": 18, "SHIB": 18, "MATIC": 18,
        "CRV": 18, "MKR": 18, "SNX": 18, "COMP": 18, "LDO": 18,
    }

    # Fetch actual balance for each detected ERC-20 contract
    balances = [{"token": "ETH", "amount": str(round(eth_amount, 6))}]
    for sym, contract in list(seen_tokens.items())[:8]:
        bal_resp = await client.get(base, params={
            "chainid": "1", "module": "account", "action": "tokenbalance",
            "contractaddress": contract, "address": address,
            "tag": "latest", "apikey": api_key,
        })
        amount = None
        if bal_resp.status_code == 200:
            raw = bal_resp.json().get("result", "0")
            try:
                decimals = _ERC20_DECIMALS.get(sym.upper(), 18)
                amount = str(round(int(raw) / (10 ** decimals), 6))
            except (ValueError, TypeError):
                amount = None
        balances.append({"token": sym, "contract": contract, "amount": amount})

    return {
        "address": address,
        "chain": "ethereum",
        "balances": balances,
        "source": "etherscan",
    }


async def _fetch_gas_tracker(client: httpx.AsyncClient) -> dict:
    resp = await client.get(
        "https://api.etherscan.io/v2/api",
        params={
            "chainid": "1", "module": "gastracker", "action": "gasoracle",
            "apikey": settings.ETHERSCAN_API_KEY,
        },
    )
    resp.raise_for_status()
    result = resp.json().get("result", {})
    if isinstance(result, str):
        return {"error": f"Etherscan gas tracker error: {result}"}
    return {
        "slow_gwei": float(result.get("SafeGasPrice", 0)),
        "standard_gwei": float(result.get("ProposeGasPrice", 0)),
        "fast_gwei": float(result.get("FastGasPrice", 0)),
        "base_fee_gwei": float(result.get("suggestBaseFee", 0)),
        "estimated_times": {"slow": "~5 min", "standard": "~1 min", "fast": "~15 sec"},
        "source": "etherscan",
    }


async def _fetch_dex_liquidity(client: httpx.AsyncClient, params: dict) -> dict:
    """Handles both legacy 'dex_liquidity' and renamed 'token_market_data' calls."""
    token_a = params.get("token_a", "ETH").lower()
    token_b = params.get("token_b", "USDC").upper()
    coin = await _coingecko_coin(client, token_a)
    if not coin:
        return {"error": f"Token '{token_a}' not found on CoinGecko"}
    coin_id = coin[0]

    resp = await client.get(
        f"{settings.COINGECKO_API_URL}/coins/{coin_id}",
        params={"localization": "false", "tickers": "false",
                "community_data": "false", "developer_data": "false"},
    )
    if resp.status_code == 404:
        return {"error": f"Token '{token_a}' not found on CoinGecko"}
    resp.raise_for_status()
    data = resp.json()
    market = data.get("market_data", {})

    return {
        "token_a": token_a.upper(),
        "token_b": token_b,
        "coin_id": coin_id,
        "price_usd": market.get("current_price", {}).get("usd", 0),
        "volume_24h_usd": market.get("total_volume", {}).get("usd", 0),
        "volume_change_24h_pct": round(market.get("total_volume_change_24h", 0) or 0, 2),
        "market_cap_usd": market.get("market_cap", {}).get("usd", 0),
        "price_change_24h_pct": round(market.get("price_change_percentage_24h") or 0, 4),
        "ath_usd": market.get("ath", {}).get("usd", 0),
        "source": "coingecko",
    }


async def _fetch_whale_activity(client: httpx.AsyncClient, params: dict) -> dict:
    import time
    token = params.get("token", "ETH").upper()
    min_usd = float(params.get("min_usd", 100_000))

    if not settings.ETHERSCAN_API_KEY:
        return {"error": "ETHERSCAN_API_KEY not configured — get a free key at etherscan.io/register"}

    contract = _ERC20_CONTRACTS.get(token)
    if not contract:
        return {"error": f"Token {token} not supported. Supported: {list(_ERC20_CONTRACTS)}"}

    # The USD filter needs a price; without one the list would be unfiltered.
    coin_id = _COINGECKO_IDS.get(token.lower())
    price_usd = 0.0
    if coin_id:
        try:
            price_usd = (await _cg_simple_price(client, coin_id)).get(coin_id, {}).get("usd", 0)
        except Exception:
            price_usd = 0.0
    if not price_usd:
        return {"error": f"price for {token} is unavailable, so the min_usd filter "
                         "cannot be applied; retry shortly"}

    # Fetch recent transfers for this token contract
    resp = await client.get(
        "https://api.etherscan.io/v2/api",
        params={
            "chainid": "1", "module": "account", "action": "tokentx",
            "contractaddress": contract,
            "sort": "desc", "page": 1, "offset": 50,
            "apikey": settings.ETHERSCAN_API_KEY,
        },
    )
    resp.raise_for_status()
    txs = resp.json().get("result", [])
    if isinstance(txs, str):
        return {"error": f"Etherscan error: {txs}"}

    now = time.time()
    large_moves = []
    total_volume = 0.0

    for tx in txs:
        try:
            decimals = int(tx.get("tokenDecimal", "18") or "18")
            amount = int(tx.get("value", "0")) / (10 ** decimals)
            usd_value = amount * price_usd
            if usd_value < min_usd:
                continue
            total_volume += usd_value

            # Full addresses + tx hash, unlabelled: callers do their own exchange lookup.
            large_moves.append({
                "from": tx.get("from", ""),
                "to": tx.get("to", ""),
                "amount": round(amount, 4),
                "token": tx.get("tokenSymbol", token),
                "usd_value": round(usd_value, 2),
                "minutes_ago": round((now - int(tx.get("timeStamp", now))) / 60),
                "tx_hash": tx.get("hash", ""),
            })
        except Exception:
            continue

    return {
        "token": token,
        "min_usd_filter": min_usd,
        "price_usd": price_usd,
        "large_transfers": large_moves[:15],
        "total_volume_usd": round(total_volume, 2),
        "source": "etherscan",
    }


async def _fetch_dune_query(client: httpx.AsyncClient, params: dict) -> dict:
    if not settings.DUNE_API_KEY:
        return {"error": "DUNE_API_KEY not configured"}

    try:
        query_id = int(params.get("query_id") or 0)
    except (TypeError, ValueError):
        query_id = 0
    if query_id <= 0:
        return {"error": "query_id is required (an integer)"}

    query_parameters = params.get("query_parameters", {})
    limit = int(params.get("limit", 25))
    fast_only = bool(params.get("fast_only", False))
    headers = {"X-Dune-API-Key": settings.DUNE_API_KEY}
    dune_base = "https://api.dune.com/api/v1"

    # Always try cached results first (fast path for live bots)
    cached = await client.get(
        f"{dune_base}/query/{query_id}/results",
        headers=headers,
        params={"limit": limit},
        timeout=15.0,
    )
    if cached.status_code == 200:
        data = cached.json()
        if data.get("is_execution_finished") and data.get("state") == "QUERY_STATE_COMPLETED":
            rows = data.get("result", {}).get("rows", [])
            cols = list(rows[0].keys()) if rows else []
            return {
                "query_id": query_id,
                "execution_id": data.get("execution_id"),
                "row_count": len(rows),
                "columns": cols,
                "rows": rows[:limit],
                "generated_at": data.get("execution_ended_at", ""),
                "source": "cached",
                "fast_only": fast_only,
            }

    # fast_only=True: never execute a fresh query — return immediately if no cache
    if fast_only:
        return {
            "error": "No cached results available for this query. Run without fast_only=True to execute fresh (may take up to 90s).",
            "query_id": query_id,
            "fast_only": True,
        }

    # fast_only=False (default): execute fresh query and poll up to 90s
    exec_resp = await client.post(
        f"{dune_base}/query/{query_id}/execute",
        headers=headers,
        json={"query_parameters": query_parameters},
        timeout=15.0,
    )
    if exec_resp.status_code != 200:
        return {"error": f"Dune execute failed (http {exec_resp.status_code})"}

    execution_id = exec_resp.json().get("execution_id")

    # Poll up to 90s
    poll_client = httpx.AsyncClient(timeout=15.0)
    async with poll_client:
        for _ in range(45):
            await asyncio.sleep(2)
            poll = await poll_client.get(
                f"{dune_base}/execution/{execution_id}/results",
                headers=headers,
                params={"limit": limit},
            )
            if poll.status_code != 200:
                continue
            pdata = poll.json()
            state = pdata.get("state", "")
            if state == "QUERY_STATE_COMPLETED":
                rows = pdata.get("result", {}).get("rows", [])
                cols = list(rows[0].keys()) if rows else []
                return {
                    "query_id": query_id,
                    "execution_id": execution_id,
                    "row_count": len(rows),
                    "columns": cols,
                    "rows": rows[:limit],
                    "generated_at": pdata.get("execution_ended_at", ""),
                    "source": "executed",
                    "fast_only": False,
                }
            if state in ("QUERY_STATE_FAILED", "QUERY_STATE_CANCELLED"):
                return {"error": f"Dune query {state}: {pdata.get('error', '')}"}

    return {"error": "Dune query timed out after 90s"}


async def _fetch_fear_greed_index(client: httpx.AsyncClient, params: dict) -> dict:
    limit = max(1, min(int(params.get("limit", 1)), 30))
    resp = await client.get(
        "https://api.alternative.me/fng/",
        params={"limit": limit, "format": "json"},
        timeout=10.0,
    )
    resp.raise_for_status()
    data = resp.json()
    entries = data.get("data", [])
    if not entries:
        return {"error": "No data returned from Fear & Greed API"}

    current = entries[0]
    result = {
        "value": int(current["value"]),
        "value_classification": current["value_classification"],
        "timestamp": int(current["timestamp"]),
        "source": "alternative.me",
    }
    if limit > 1:
        result["history"] = [
            {
                "value": int(e["value"]),
                "value_classification": e["value_classification"],
                "timestamp": int(e["timestamp"]),
            }
            for e in entries
        ]
    return result


# Publisher feeds: keyless, and reachable from a datacenter address.
_NEWS_FEEDS = (
    ("cointelegraph", "https://cointelegraph.com/rss"),
    ("decrypt", "https://decrypt.co/feed"),
)
_NEWS_UA = "Mozilla/5.0 (compatible; AgentPay/1.0; +https://agentpay.tools)"


def _parse_feed(xml_text: str, source: str) -> list[dict]:
    """RSS 2.0 items as headline dicts; [] when the document does not parse."""
    import re
    from email.utils import parsedate_to_datetime
    from xml.etree import ElementTree

    if "<!DOCTYPE" in xml_text or "<!ENTITY" in xml_text:   # no entity expansion
        return []
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return []
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            continue
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
            published_at = published.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError):
            published_at = None
        summary = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
        out.append({"title": title, "url": link, "source": source,
                    "published_at": published_at,
                    "summary": " ".join(summary.split())[:280]})
    return out


def _news_terms(currencies: str) -> list[str]:
    """Words that mark a headline as about a token: its symbol and its name."""
    terms = []
    for sym in (t.strip().lower() for t in currencies.split(",")):
        if sym:
            terms.append(sym)
            name = _COINGECKO_IDS.get(sym, "").split("-")[0]
            if name and name != sym:
                terms.append(name)
    return terms


async def _fetch_crypto_news(client: httpx.AsyncClient, params: dict) -> dict:
    import re

    currencies = params.get("currencies") or "BTC,ETH"

    async def _one(source: str, url: str) -> list[dict]:
        try:
            resp = await client.get(url, headers={"User-Agent": _NEWS_UA},
                                    timeout=10.0, follow_redirects=True)
            resp.raise_for_status()
            return _parse_feed(resp.text, source)
        except Exception as e:
            logger.warning(f"crypto_news feed {source} failed: {_safe_error(e)}")
            return []

    feeds = await asyncio.gather(*[_one(s, u) for s, u in _NEWS_FEEDS])
    items = [h for feed in feeds for h in feed]
    if not items:
        return {"error": "no news feed could be read; retry shortly"}
    items.sort(key=lambda h: h["published_at"] or "", reverse=True)

    terms = _news_terms(currencies)
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, terms)) + r")\b", re.I) if terms else None
    matched = [h for h in items if pattern and pattern.search(f"{h['title']} {h['summary']}")]
    headlines = (matched or items)[:8]
    return {
        "currencies": currencies,
        "matched": bool(matched),
        "count": len(headlines),
        "headlines": headlines,
        "source": "+".join(s for s, _ in _NEWS_FEEDS),
    }


async def _fetch_defi_tvl(client: httpx.AsyncClient, params: dict) -> dict:
    protocol = params.get("protocol", "").strip().lower()

    resp = await client.get("https://api.llama.fi/protocols", timeout=15.0)
    resp.raise_for_status()
    protocols = resp.json()

    if protocol:
        matches = [
            p for p in protocols
            if protocol in p.get("slug", "").lower()
            or protocol in p.get("name", "").lower()
        ]
        if not matches:
            return {"error": f"Protocol '{protocol}' not found. Try 'uniswap', 'aave', 'lido', etc."}
        p = matches[0]
        return {
            "name": p.get("name"),
            "slug": p.get("slug"),
            "tvl": round(p.get("tvl") or 0, 2),
            "change_1h": p.get("change_1h"),
            "change_1d": p.get("change_1d"),
            "change_7d": p.get("change_7d"),
            "chains": p.get("chains", []),
            "category": p.get("category"),
            "source": "defillama",
        }

    # Top 10 by TVL
    top = sorted(protocols, key=lambda x: x.get("tvl") or 0, reverse=True)[:10]
    return {
        "top_protocols": [
            {
                "name": p.get("name"),
                "tvl": round(p.get("tvl") or 0, 2),
                "change_1d": p.get("change_1d"),
                "change_7d": p.get("change_7d"),
                "chain": p.get("chain"),
                "category": p.get("category"),
            }
            for p in top
        ],
        "source": "defillama",
    }


async def _fetch_token_security(client: httpx.AsyncClient, params: dict) -> dict:
    address = params.get("contract_address", "").strip().lower()
    chain   = params.get("chain", "ethereum").lower()

    # pre_trade_check now auto-resolves majors on their HOME chains
    # (ARB lives on Arbitrum, OP on Optimism), so the GoPlus chain map has to
    # cover more than mainnet+BSC. GoPlus uses plain EVM chain ids.
    chain_id = {
        "ethereum": "1", "eth": "1",
        "bsc": "56", "binance": "56",
        "arbitrum": "42161",
        "optimism": "10",
        "base": "8453",
        "polygon": "137",
        "avalanche": "43114",
    }.get(chain, "1")

    resp = await client.get(
        f"https://api.gopluslabs.io/api/v1/token_security/{chain_id}",
        params={"contract_addresses": address},
        timeout=15.0,
    )
    resp.raise_for_status()
    data = resp.json()

    if data.get("code") != 1:
        return {"error": f"GoPlus API error: {data.get('message', 'unknown')}"}

    result = data.get("result", {}).get(address) or data.get("result", {}).get(address.lower())
    if not result:
        return {"error": f"No security data found for contract {address} on {chain}"}

    def _int(val, default=0) -> int:
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    def _float(val, default=0.0) -> float:
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    is_honeypot             = _int(result.get("is_honeypot"))
    is_mintable             = _int(result.get("is_mintable"))
    is_proxy                = _int(result.get("is_proxy"))
    can_take_back_ownership = _int(result.get("can_take_back_ownership"))
    is_blacklisted          = _int(result.get("is_blacklisted"))
    is_whitelisted          = _int(result.get("is_whitelisted"))
    holder_count            = _int(result.get("holder_count"))
    lp_holders              = result.get("lp_holders", [])

    # GoPlus returns tax as decimal fraction: 0.05 = 5%
    buy_tax_pct  = round(_float(result.get("buy_tax"))  * 100, 2)
    sell_tax_pct = round(_float(result.get("sell_tax")) * 100, 2)

    # ── Risk level ────────────────────────────────────────────────────────────
    if is_honeypot or buy_tax_pct > 10 or sell_tax_pct > 10 or can_take_back_ownership:
        risk_level = "danger"
    elif is_mintable or is_proxy or buy_tax_pct > 5 or sell_tax_pct > 5 or is_blacklisted:
        risk_level = "caution"
    else:
        risk_level = "safe"

    return {
        "contract_address":        address,
        "chain":                   chain,
        "risk_level":              risk_level,
        "is_honeypot":             is_honeypot,
        "is_mintable":             is_mintable,
        "is_proxy":                is_proxy,
        "can_take_back_ownership": can_take_back_ownership,
        "is_blacklisted":          is_blacklisted,
        "is_whitelisted":          is_whitelisted,
        "buy_tax":                 buy_tax_pct,
        "sell_tax":                sell_tax_pct,
        "holder_count":            holder_count,
        "lp_holder_count":         len(lp_holders),
        "owner_address":           result.get("owner_address", ""),
        "creator_address":         result.get("creator_address", ""),
        "source":                  "gopluslabs",
    }


async def _fetch_yield_scanner(client: httpx.AsyncClient, params: dict) -> dict:
    token   = params.get("token", "").strip().upper()
    chain   = params.get("chain", "").strip().lower()
    min_tvl = float(params.get("min_tvl", 1_000_000))

    if not token:
        return {"error": "token parameter is required (e.g. 'ETH', 'USDC')"}

    resp = await client.get("https://yields.llama.fi/pools", timeout=20.0)
    resp.raise_for_status()
    pools = resp.json().get("data", [])

    # Filter: symbol contains token, TVL >= min_tvl, apy > 0, not outlier
    matched = [
        p for p in pools
        if token in p.get("symbol", "").upper()
        and (p.get("tvlUsd") or 0) >= min_tvl
        and (p.get("apy") or 0) > 0
        and not p.get("outlier", False)
    ]

    if chain:
        matched = [p for p in matched if p.get("chain", "").lower() == chain]

    if not matched:
        return {"error": f"No yield pools found for {token}" + (f" on {chain}" if chain else "") + f" with TVL >= ${min_tvl:,.0f}"}

    # Sort by APY descending, take top 10
    matched.sort(key=lambda p: p.get("apy") or 0, reverse=True)
    top = matched[:10]

    def risk(tvl: float) -> str:
        if tvl >= 100_000_000:
            return "low"
        if tvl >= 10_000_000:
            return "medium"
        return "high"

    return {
        "token":      token,
        "chain":      chain or "all",
        "min_tvl":    min_tvl,
        "pool_count": len(matched),
        "pools": [
            {
                "protocol":   p.get("project"),
                "chain":      p.get("chain"),
                "symbol":     p.get("symbol"),
                "apy":        round(p.get("apy") or 0, 4),
                "apy_base":   round(p.get("apyBase") or 0, 4),
                "apy_reward": round(p.get("apyReward") or 0, 4),
                "tvl_usd":    round(p.get("tvlUsd") or 0, 2),
                "pool_id":    p.get("pool"),
                "il_risk":    p.get("ilRisk"),
                "risk_level": risk(p.get("tvlUsd") or 0),
            }
            for p in top
        ],
        "source": "defillama-yields",
    }


# symmetric ±0.02 band around the +0.01%/8h perp-funding EQUILIBRIUM
# (the default rate a balanced book settles at — plain 0 is not the neutral
# point). The old gates were −0.01/+0.05: the bearish side sat 4bp from
# equilibrium while the bullish side sat 2bp, so in a near-zero-funding week
# the basket was structurally predisposed to vote bullish — the flagship
# printed "crowded-short (bullish signal)" 6 days out of 6. "Crowded" now
# means the same 2bp deviation either way: < −0.01 or > +0.03.
_FUNDING_EQUILIBRIUM_PCT = 0.01
_FUNDING_CROWDED_BAND_PCT = 0.02


def _funding_sentiment(rate_pct: float) -> str:
    """Classify one venue's funding rate (% per 8h). PURE, module-level so the
    symmetry is unit-testable (the old asymmetric gates lived un-tested inside
    the fetcher for six weeks)."""
    if rate_pct < _FUNDING_EQUILIBRIUM_PCT - _FUNDING_CROWDED_BAND_PCT:
        return "bullish"   # shorts pay longs → market leans short → contrarian long
    if rate_pct > _FUNDING_EQUILIBRIUM_PCT + _FUNDING_CROWDED_BAND_PCT:
        return "bearish"   # longs pay shorts → overcrowded longs
    return "neutral"


_FUNDING_INTERVAL_TTL = 6 * 3600
_FUNDING_INTERVAL_CACHE: dict[tuple[str, str], tuple[float, float]] = {}


async def _funding_interval(client: httpx.AsyncClient, venue: str, asset: str) -> float:
    """Hours between funding settlements on Binance or Bybit. Most alts settle
    every 4h, not 8h; 8.0 is the default when the venue does not say."""
    key = (venue, asset)
    hit = _FUNDING_INTERVAL_CACHE.get(key)
    if hit and time.time() - hit[1] < _FUNDING_INTERVAL_TTL:
        return hit[0]
    hours = 8.0
    try:
        if venue == "binance":
            # Lists only contracts that differ from the 8h default.
            r = await client.get("https://fapi.binance.com/fapi/v1/fundingInfo", timeout=10.0)
            r.raise_for_status()
            for row in r.json():
                if row.get("symbol") == f"{asset}USDT" and row.get("fundingIntervalHours"):
                    hours = float(row["fundingIntervalHours"])
        else:
            r = await client.get(
                "https://api.bybit.com/v5/market/instruments-info",
                params={"category": "linear", "symbol": f"{asset}USDT"}, timeout=10.0)
            r.raise_for_status()
            mins = ((r.json().get("result") or {}).get("list") or [{}])[0].get("fundingInterval")
            if mins:
                hours = float(mins) / 60.0
    except Exception:
        return 8.0   # not cached, so the next call asks again
    _FUNDING_INTERVAL_CACHE[key] = (hours, time.time())
    return hours


def _funding_row(asset: str, exchange: str, rate: float, hours: float, next_ms) -> dict:
    pct = rate * 100
    return {
        "asset":    asset,
        "exchange": exchange,
        "funding_rate_pct":    round(pct, 6),
        "interval_hours":      hours,
        "funding_rate_8h_pct": round(pct * 8.0 / hours, 6),
        "annualized_rate_pct": round(pct * (24.0 / hours) * 365, 2),
        "next_funding_time":   next_ms,
    }


async def _fetch_funding_rates(client: httpx.AsyncClient, params: dict) -> dict:
    asset = params.get("asset", "").strip().upper()

    # Fetch from Binance, Bybit, OKX in parallel
    async def _binance() -> list[dict]:
        url = "https://fapi.binance.com/fapi/v1/premiumIndex"
        p   = {"symbol": f"{asset}USDT"} if asset else {}
        r   = await client.get(url, params=p, timeout=10.0)
        r.raise_for_status()
        data = r.json()
        rows = data if isinstance(data, list) else [data]
        # The no-asset list is majors only, which all settle every 8h.
        hours = await _funding_interval(client, "binance", asset) if asset else 8.0
        results = []
        for item in rows:
            sym = item.get("symbol", "")
            if not sym.endswith("USDT"):
                continue
            ticker = sym[:-4]
            if asset and ticker != asset:
                continue
            rate = float(item.get("lastFundingRate") or 0)
            results.append(_funding_row(ticker, "Binance", rate, hours,
                                        item.get("nextFundingTime")))
        return results

    async def _bybit() -> list[dict]:
        sym = f"{asset}USDT" if asset else None
        p   = {"category": "linear", **({"symbol": sym} if sym else {})}
        r   = await client.get("https://api.bybit.com/v5/market/tickers", params=p, timeout=10.0)
        r.raise_for_status()
        items = r.json().get("result", {}).get("list", [])
        hours = await _funding_interval(client, "bybit", asset) if asset and items else 8.0
        results = []
        for item in items:
            s = item.get("symbol", "")
            if not s.endswith("USDT"):
                continue
            ticker = s[:-4]
            rate   = float(item.get("fundingRate") or 0)
            results.append(_funding_row(ticker, "Bybit", rate, hours,
                                        int(item.get("nextFundingTime") or 0)))
        return results

    async def _okx() -> list[dict]:
        # OKX requires a specific instId — only query if asset is given
        if not asset:
            return []
        # USDT-margined swap, the contract family Binance and Bybit report.
        # The coin-margined `-USD-SWAP` is not listed for most alts.
        inst_id = f"{asset}-USDT-SWAP"
        r = await client.get(
            "https://www.okx.com/api/v5/public/funding-rate",
            params={"instId": inst_id},
            timeout=10.0,
        )
        r.raise_for_status()
        body = r.json()
        # OKX answers 200 on failure. 51001 = contract not listed; anything else
        # (rate limit, maintenance) is a venue that failed, worth a log line.
        if str(body.get("code", "0")) not in ("0", "51001"):
            logger.warning(f"funding_rates OKX code {body.get('code')}: {body.get('msg')}")
        results = []
        for item in body.get("data", []):
            rate = float(item.get("fundingRate") or 0)
            t0, t1 = int(item.get("fundingTime") or 0), int(item.get("nextFundingTime") or 0)
            hours = (t1 - t0) / 3.6e6 if t1 > t0 else 8.0
            # OKX `fundingTime` is the upcoming settlement; `nextFundingTime`
            # is the one after it.
            results.append(_funding_row(asset, "OKX", rate, hours, t0 or t1))
        return results

    # Run all three in parallel; ignore individual failures
    results_nested = await asyncio.gather(_binance(), _bybit(), _okx(), return_exceptions=True)
    rows: list[dict] = []
    for r in results_nested:
        if isinstance(r, list):
            rows.extend(r)

    if not rows:
        return {"error": f"Could not fetch funding rates" + (f" for {asset}" if asset else "")}

    # Keep top assets by absolute funding rate; limit to 30 rows when no asset specified
    if not asset:
        # Show major assets only
        major = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "AVAX", "ARB", "OP", "MATIC"}
        rows  = [r for r in rows if r["asset"] in major]

    rows.sort(key=lambda r: abs(r["funding_rate_8h_pct"]), reverse=True)

    for r in rows:
        r["sentiment"] = _funding_sentiment(r["funding_rate_8h_pct"])

    return {
        "asset":    asset or "major",
        "rates":    rows,
        "count":    len(rows),
        "sources":  [v for v in ("Binance", "Bybit", "OKX")
                     if any(r["exchange"] == v for r in rows)],
    }


async def _fetch_open_interest(client: httpx.AsyncClient, params: dict) -> dict:
    """Open interest summed across Binance/Bybit/OKX, 1h/24h change (Binance, else OKX) and the
    median account long/short ratio across Binance/OKX/Gate.io/Bitget. Free public APIs."""
    # Registry schema uses "symbol" (e.g. "ETH" or "BTC"); fall back to "asset" for compat
    raw = params.get("symbol", params.get("asset", "BTC")).strip().upper()
    # Strip trailing USDT/BUSD if caller passed the full pair
    asset = raw.replace("USDT", "").replace("BUSD", "") or raw
    symbol_binance = f"{asset}USDT"
    symbol_bybit   = f"{asset}USDT"

    async def _binance_oi() -> dict | None:
        try:
            # Spot OI
            r = await client.get(
                "https://fapi.binance.com/fapi/v1/openInterest",
                params={"symbol": symbol_binance},
                timeout=10.0,
            )
            r.raise_for_status()
            spot = r.json()
            oi_now = float(spot.get("openInterest", 0))

            # Historical OI for 1h change (5m intervals, last 13 candles = ~1h)
            hist = await client.get(
                "https://fapi.binance.com/futures/data/openInterestHist",
                params={"symbol": symbol_binance, "period": "5m", "limit": 13},
                timeout=10.0,
            )
            hist.raise_for_status()
            hist_data = hist.json()
            oi_1h_ago = float(hist_data[0]["sumOpenInterest"]) if hist_data else None

            # 24h change via 1h intervals
            hist_24h = await client.get(
                "https://fapi.binance.com/futures/data/openInterestHist",
                params={"symbol": symbol_binance, "period": "1h", "limit": 25},
                timeout=10.0,
            )
            hist_24h.raise_for_status()
            hist_24h_data = hist_24h.json()
            oi_24h_ago = float(hist_24h_data[0]["sumOpenInterest"]) if hist_24h_data else None

            # Long/short ratio
            ls = await client.get(
                "https://fapi.binance.com/futures/data/globalLongShortAccountRatio",
                params={"symbol": symbol_binance, "period": "5m", "limit": 1},
                timeout=10.0,
            )
            ls_ratio = None
            if ls.status_code == 200:
                ls_data = ls.json()
                if ls_data:
                    ls_ratio = round(float(ls_data[-1].get("longShortRatio", 0)), 3)

            return {
                "exchange":        "Binance",
                "oi_contracts":    round(oi_now, 2),
                "oi_change_1h_pct":  round((oi_now - oi_1h_ago) / oi_1h_ago * 100, 2) if oi_1h_ago else None,
                "oi_change_24h_pct": round((oi_now - oi_24h_ago) / oi_24h_ago * 100, 2) if oi_24h_ago else None,
                "long_short_ratio":  ls_ratio,
            }
        except httpx.HTTPStatusError as e:
            # 403/451 = geo-block from the gateway's region; permanent, not worth a warning per cache miss
            lvl = logger.debug if e.response.status_code in (403, 451) else logger.warning
            lvl(f"open_interest Binance error: {e}")
            return None
        except Exception as e:
            logger.warning(f"open_interest Binance error: {e}")
            return None

    async def _bybit_oi() -> dict | None:
        try:
            r = await client.get(
                "https://api.bybit.com/v5/market/open-interest",
                params={"category": "linear", "symbol": symbol_bybit,
                        "intervalTime": "5min", "limit": 2},
                timeout=10.0,
            )
            r.raise_for_status()
            items = r.json().get("result", {}).get("list", [])
            if not items:
                return None
            oi_now    = float(items[0].get("openInterest", 0))
            oi_prev   = float(items[1].get("openInterest", 0)) if len(items) > 1 else None
            return {
                "exchange":           "Bybit",
                "oi_contracts":       round(oi_now, 2),
                "oi_change_5m_pct":   round((oi_now - oi_prev) / oi_prev * 100, 2) if oi_prev else None,
            }
        except httpx.HTTPStatusError as e:
            # 403/451 = geo-block from the gateway's region; permanent, not worth a warning per cache miss
            lvl = logger.debug if e.response.status_code in (403, 451) else logger.warning
            lvl(f"open_interest Bybit error: {e}")
            return None
        except Exception as e:
            logger.warning(f"open_interest Bybit error: {e}")
            return None

    # Price when OKX gives none: Binance mark price, then CoinGecko for mapped
    # ids only. A bare symbol sent as a CoinGecko id can match another coin.
    async def _fallback_price() -> float:
        try:
            r = await client.get(
                "https://fapi.binance.com/fapi/v1/premiumIndex",
                params={"symbol": symbol_binance},
                timeout=8.0,
            )
            r.raise_for_status()
            mark = float(r.json().get("markPrice") or 0)
            if mark:
                return mark
        except Exception:
            pass
        coin_id = _COINGECKO_IDS.get(asset.lower())
        if not coin_id:
            return 0.0
        try:
            data = await _cg_simple_price(client, coin_id)
            return float(data.get(coin_id, {}).get("usd", 0))
        except Exception:
            return 0.0

    # OKX fallback — Binance (451) and Bybit (403) geo-block US datacenter IPs,
    # which is where the gateway runs. OKX answers from the same location.
    async def _okx_oi() -> dict | None:
        try:
            inst_id = f"{asset}-USDT-SWAP"
            r = await client.get(
                "https://www.okx.com/api/v5/public/open-interest",
                params={"instType": "SWAP", "instId": inst_id},
                timeout=10.0,
            )
            r.raise_for_status()
            items = r.json().get("data", [])
            if not items:
                return None
            # `oiCcy` is base-coin units — same basis as Binance/Bybit `openInterest`.
            # `oi` is in contracts (ctVal varies per instrument) and would not compare.
            oi_now     = float(items[0].get("oiCcy") or 0)
            oi_usd_now = float(items[0].get("oiUsd") or 0) or None

            # Hourly per-instrument history, newest first, rows [ts, oi, oiCcy, oiUsd].
            # Diff oiCcy (coin units) so a price move alone does not read as an OI swing —
            # _ptc_crowding's 20%/24h threshold assumes coin-denominated change.
            # series[0] is the in-progress hour, so "1h" lags by up to 60 min.
            async def _history() -> tuple[float | None, float | None]:
                try:
                    h = await client.get(
                        "https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-history",
                        params={"instId": inst_id, "period": "1H", "limit": 25},
                        timeout=10.0,
                    )
                    h.raise_for_status()
                    series = h.json().get("data", [])
                    def _pct(i: int) -> float | None:
                        if len(series) > i:
                            now_v, ago_v = float(series[0][2]), float(series[i][2])
                            return round((now_v - ago_v) / ago_v * 100, 2) if ago_v else None
                        return None
                    return _pct(1), _pct(24)
                except Exception as e:
                    logger.warning(f"open_interest OKX history error: {e}")
                    return None, None

            # Long/short account ratio (all-accounts, same semantics as Binance's
            # globalLongShortAccountRatio — levels differ per venue's user base)
            async def _long_short() -> float | None:
                try:
                    ls = await client.get(
                        "https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio",
                        params={"ccy": asset, "period": "5m"},
                        timeout=10.0,
                    )
                    if ls.status_code == 200:
                        ls_data = ls.json().get("data", [])
                        if ls_data:
                            return round(float(ls_data[0][1]), 3)
                except Exception as e:
                    logger.warning(f"open_interest OKX long/short error: {e}")
                return None

            (oi_1h, oi_24h), ls_ratio = await asyncio.gather(_history(), _long_short())

            return {
                "exchange":           "OKX",
                "oi_contracts":       round(oi_now, 2),
                "oi_usd":             round(oi_usd_now, 0) if oi_usd_now else None,
                "oi_change_1h_pct":   oi_1h,
                "oi_change_24h_pct":  oi_24h,
                "long_short_ratio":   ls_ratio,
            }
        except Exception as e:
            logger.warning(f"open_interest OKX error: {e}")
            return None

    # Long/short-only legs. Account L/S ratios differ by venue because user bases
    # differ (retail-heavy venues skew long), so one venue's level is a poor
    # stand-in for "positioning". These add two more readings; the headline
    # `long_short_ratio` is the median of whatever answers, with per-venue
    # values and the spread exposed so callers can see disagreement.
    async def _gate_ls() -> dict | None:
        try:
            r = await client.get(
                "https://api.gateio.ws/api/v4/futures/usdt/contract_stats",
                params={"contract": f"{asset}_USDT", "interval": "5m", "limit": 1},
                timeout=10.0,
            )
            r.raise_for_status()
            rows = r.json()
            if not rows:
                return None
            row = rows[0]
            lsr = row.get("lsr_account")
            if lsr is None:
                return None
            # Gate reports lsr_taker = 0 whenever no taker sold in the bucket
            # (x/0), including all-buy buckets. That is undefined, not "all sold".
            taker = row.get("lsr_taker")
            no_taker_flow = (
                "short_taker_size" in row
                and not float(row["short_taker_size"] or 0)
            )
            return {
                "exchange":             "Gate.io",
                "long_short_ratio":     round(float(lsr), 3),
                "taker_long_short":     round(float(taker), 3) if taker is not None and not no_taker_flow else None,
                "top_trader_long_short": round(float(row["top_lsr_size"]), 3) if row.get("top_lsr_size") is not None else None,
            }
        except httpx.HTTPStatusError as e:
            # 400 CONTRACT_NOT_FOUND for assets Gate does not list
            lvl = logger.debug if e.response.status_code == 400 else logger.warning
            lvl(f"open_interest Gate.io error: {e}")
            return None
        except Exception as e:
            logger.warning(f"open_interest Gate.io error: {e}")
            return None

    async def _bitget_ls() -> dict | None:
        try:
            r = await client.get(
                "https://api.bitget.com/api/v2/mix/market/account-long-short",
                params={"symbol": f"{asset}USDT", "period": "5m"},
                timeout=10.0,
            )
            r.raise_for_status()
            rows = r.json().get("data") or []
            if not rows:
                return None
            row = rows[-1]  # ascending by ts
            lsr = row.get("longShortAccountRatio")
            if lsr is None:
                return None
            return {
                "exchange":         "Bitget",
                "long_short_ratio": round(float(lsr), 3),
            }
        except httpx.HTTPStatusError as e:
            lvl = logger.debug if e.response.status_code == 400 else logger.warning
            lvl(f"open_interest Bitget error: {e}")
            return None
        except Exception as e:
            logger.warning(f"open_interest Bitget error: {e}")
            return None

    binance_res, bybit_res, okx_res, gate_res, bitget_res, price = await asyncio.gather(
        _binance_oi(), _bybit_oi(), _okx_oi(), _gate_ls(), _bitget_ls(), _fallback_price()
    )

    # Prefer the price OKX implies (same position in coin and in USD): it is
    # the perp's own price and keeps every venue in the sum on one basis.
    if okx_res and okx_res.get("oi_usd") and okx_res.get("oi_contracts"):
        price = okx_res["oi_usd"] / okx_res["oi_contracts"]
    if price:
        price = round(price, 2) if price >= 1 else round(price, 6)

    oi_venues = [e for e in [binance_res, bybit_res, okx_res] if e]
    ls_only   = [e for e in [gate_res, bitget_res] if e]
    exchanges = oi_venues + ls_only
    if not oi_venues:
        return {"error": f"Could not fetch open interest for {asset}"}

    # Median account L/S across every venue that reported one
    ls_by_venue = {
        e["exchange"]: e["long_short_ratio"]
        for e in exchanges
        if e.get("long_short_ratio") is not None
    }
    ls_median = ls_spread = ls_outlier = None
    if ls_by_venue:
        vals = list(ls_by_venue.values())
        ls_median = round(statistics.median(vals), 3)
        if len(vals) > 1:
            ls_spread = round(max(vals) - min(vals), 3)
            name, val = max(ls_by_venue.items(), key=lambda kv: abs(kv[1] - ls_median))
            ls_outlier = {"exchange": name, "long_short_ratio": val,
                          "deviation": round(val - ls_median, 3)}

    # total_oi_usd sums every venue that reported OI; oi_venues names them, so
    # a drop when a venue is unreachable is readable. OKX reports USD directly.
    for e in oi_venues:
        if e.get("oi_usd") is None and price:
            e["oi_usd"] = round(e["oi_contracts"] * price, 0)
    summed = [e for e in oi_venues if e.get("oi_usd")]
    total_oi_usd = sum(e["oi_usd"] for e in summed) if summed else None

    # 1h/24h change comes from one venue: Binance, else OKX
    primary = binance_res or okx_res

    return {
        "asset":              asset,
        "price_usd":          price or None,
        "total_oi_usd":       total_oi_usd,
        "oi_venues":          [e["exchange"] for e in summed],
        "oi_change_1h_pct":   primary.get("oi_change_1h_pct") if primary else None,
        "oi_change_24h_pct":  primary.get("oi_change_24h_pct") if primary else None,
        "long_short_ratio":   ls_median,
        "long_short_ratios":  ls_by_venue,
        "long_short_spread":  ls_spread,
        "long_short_outlier": ls_outlier,
        "exchanges":          exchanges,
        "source":             "binance/bybit/okx + gate/bitget (L/S)",
        "primary":            primary["exchange"].lower() if primary else None,
    }


async def _fetch_orderbook_depth(client: httpx.AsyncClient, params: dict) -> dict:
    """Real bid/ask depth + slippage at $10k, $50k, $250k notional. Free public APIs."""
    # Registry schema uses "symbol" = full pair e.g. "ETHUSDT"; accept bare asset too
    raw    = params.get("symbol", params.get("asset", "ETHUSDT")).strip().upper()
    symbol = raw if raw.endswith("USDT") else f"{raw}USDT"
    asset  = symbol.replace("USDT", "")
    exchange_pref = params.get("exchange", "binance").lower()

    async def _binance_book() -> list[dict] | None:
        try:
            r = await client.get(
                "https://api.binance.com/api/v3/depth",
                params={"symbol": symbol, "limit": 100},
                timeout=10.0,
            )
            r.raise_for_status()
            data = r.json()
            book = {
                "exchange": "Binance",
                "bids": [[float(p), float(q)] for p, q in data.get("bids", [])],
                "asks": [[float(p), float(q)] for p, q in data.get("asks", [])],
            }
            return book if book["bids"] and book["asks"] else None
        except httpx.HTTPStatusError as e:
            # 403/451 = geo-block from the gateway's region; permanent, not worth a warning per cache miss
            lvl = logger.debug if e.response.status_code in (403, 451) else logger.warning
            lvl(f"orderbook Binance error: {e}")
            return None
        except Exception as e:
            logger.warning(f"orderbook Binance error: {e}")
            return None

    async def _bybit_book() -> dict | None:
        try:
            r = await client.get(
                "https://api.bybit.com/v5/market/orderbook",
                params={"category": "spot", "symbol": symbol, "limit": 50},
                timeout=10.0,
            )
            r.raise_for_status()
            result = r.json().get("result", {})
            book = {
                "exchange": "Bybit",
                "bids": [[float(p), float(q)] for p, q in result.get("b", [])],
                "asks": [[float(p), float(q)] for p, q in result.get("a", [])],
            }
            return book if book["bids"] and book["asks"] else None
        except httpx.HTTPStatusError as e:
            # 403/451 = geo-block from the gateway's region; permanent, not worth a warning per cache miss
            lvl = logger.debug if e.response.status_code in (403, 451) else logger.warning
            lvl(f"orderbook Bybit error: {e}")
            return None
        except Exception as e:
            logger.warning(f"orderbook Bybit error: {e}")
            return None

    def _calc_slippage(asks: list, notional_usd: float) -> float | None:
        """Walk the ask side to estimate avg fill price vs best ask."""
        if not asks:
            return None
        best_ask  = asks[0][0]
        remaining = notional_usd
        total_cost = 0.0
        total_qty  = 0.0
        for price, qty in asks:
            cost = price * qty
            if cost >= remaining:
                fill_qty   = remaining / price
                total_cost += remaining
                total_qty  += fill_qty
                remaining   = 0
                break
            total_cost += cost
            total_qty  += qty
            remaining  -= cost
        if remaining > 0:
            return None  # not enough liquidity
        avg_fill = total_cost / total_qty
        return round((avg_fill - best_ask) / best_ask * 100, 4)

    # OKX fallback — Binance and Bybit geo-block the gateway's US datacenter IPs
    async def _okx_book() -> dict | None:
        try:
            r = await client.get(
                "https://www.okx.com/api/v5/market/books",
                params={"instId": f"{asset}-USDT", "sz": 100},
                timeout=10.0,
            )
            r.raise_for_status()
            data = r.json().get("data", [])
            if not data:
                return None
            # OKX rows are [price, size, liquidated_orders, order_count]
            book = {
                "exchange": "OKX",
                "bids": [[float(row[0]), float(row[1])] for row in data[0].get("bids", [])],
                "asks": [[float(row[0]), float(row[1])] for row in data[0].get("asks", [])],
            }
            return book if book["bids"] and book["asks"] else None
        except Exception as e:
            logger.warning(f"orderbook OKX error: {e}")
            return None

    binance_book, bybit_book, okx_book = await asyncio.gather(
        _binance_book(), _bybit_book(), _okx_book()
    )

    # Prefer exchange requested by caller; fall back to whichever is available
    books_by_name = {"binance": binance_book, "bybit": bybit_book, "okx": okx_book}
    preferred = books_by_name.get(exchange_pref)
    book = preferred or binance_book or bybit_book or okx_book
    if not book:
        return {"error": f"Could not fetch orderbook for {asset}"}

    asks = book["asks"]
    bids = book["bids"]
    best_ask = asks[0][0] if asks else None
    best_bid = bids[0][0] if bids else None
    spread_pct = round((best_ask - best_bid) / best_ask * 100, 4) if best_ask and best_bid else None

    notionals = [10_000, 50_000, 250_000]
    depth = []
    for n in notionals:
        slip = _calc_slippage(asks, n)
        depth.append({
            "notional_usd":  n,
            "slippage_pct":  slip,
            "executable":    slip is not None,
        })

    # Also aggregate both exchanges for best_bid/ask comparison
    exchange_summary = []
    for b in [binance_book, bybit_book, okx_book]:
        if b and b.get("asks") and b.get("bids"):
            exchange_summary.append({
                "exchange":  b["exchange"],
                "best_ask":  b["asks"][0][0],
                "best_bid":  b["bids"][0][0],
            })

    return {
        "asset":       asset,
        "pair":        f"{asset}/USDT",
        "exchange":    book["exchange"],
        "best_ask":    best_ask,
        "best_bid":    best_bid,
        "spread_pct":  spread_pct,
        "depth":       depth,
        "exchanges":   exchange_summary,
        "source":      "binance/bybit/okx",
    }


def _jina_headers() -> dict:
    headers = {"User-Agent": "AgentPay/1.0"}
    if settings.JINA_API_KEY:
        headers["Authorization"] = f"Bearer {settings.JINA_API_KEY}"
    return headers


async def _fetch_url_reader(client: httpx.AsyncClient, params: dict) -> dict:
    """Convert any URL to clean LLM-ready markdown via Jina Reader (r.jina.ai).

    Strips ads, navigation, and boilerplate. Works without a key; JINA_API_KEY
    raises the rate limit.
    Returns up to 10,000 characters of the page content.
    """
    url = params.get("url", "").strip()
    if not url:
        return {"error": "url parameter is required"}
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"

    resp = await client.get(
        f"https://r.jina.ai/{url}",
        headers={"Accept": "text/markdown", **_jina_headers()},
        timeout=20.0,
        follow_redirects=True,
    )
    if resp.status_code in (400, 403, 422, 451):
        return {"error": f"the reader could not fetch this URL (upstream status {resp.status_code})"}
    resp.raise_for_status()
    content = resp.text
    max_chars = 10_000
    truncated = len(content) > max_chars
    return {
        "url": url,
        "content": content[:max_chars],
        "length": len(content),
        "truncated": truncated,
        "source": "jina_reader",
    }


async def _fetch_web_search(client: httpx.AsyncClient, params: dict) -> dict:
    """Web search returning top results with full content via Jina Search (s.jina.ai).

    Jina Search needs JINA_API_KEY. Returns up to 5 results with LLM-ready content.
    """
    query = params.get("query", "").strip()
    if not query:
        return {"error": "query parameter is required"}
    if not settings.JINA_API_KEY:
        return {"error": "web_search is not available right now (search backend not configured)"}

    from urllib.parse import quote
    resp = await client.get(
        f"https://s.jina.ai/{quote(query)}",
        headers={"Accept": "application/json", **_jina_headers()},
        timeout=20.0,
        follow_redirects=True,
    )
    resp.raise_for_status()

    # Jina Search returns JSON when Accept: application/json is set
    try:
        data = resp.json()
        raw_results = data.get("data", []) if isinstance(data, dict) else data
        if not isinstance(raw_results, list):
            raw_results = []
    except Exception:
        # Fallback: Jina returned plain text — wrap it as a single result
        raw_results = [{"url": f"https://s.jina.ai/{quote(query)}", "title": query, "content": resp.text[:5000]}]

    results = []
    for r in raw_results[:5]:
        content = r.get("content", r.get("description", ""))
        results.append({
            "url":         r.get("url", ""),
            "title":       r.get("title", ""),
            "description": r.get("description", ""),
            "content":     content[:3000],  # cap per-result content
        })

    return {
        "query":   query,
        "count":   len(results),
        "results": results,
        "source":  "jina_search",
    }


def _yahoo_daily_quote(result: dict) -> dict:
    """Last price and one-session change from a Yahoo chart result. Measured
    against the previous session's close, not meta.chartPreviousClose, which is
    the close before the whole requested range (five sessions at range=5d)."""
    meta = result.get("meta") or {}
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
    bars = quote.get("close") or []
    closes = [c for c in bars if c is not None]
    price = meta.get("regularMarketPrice") or (closes[-1] if closes else None)

    # The latest bar is the session `price` belongs to. If Yahoo has not filled
    # its close yet, every remaining close is already a previous session.
    latest_missing = bool(bars) and bars[-1] is None
    prior = closes if latest_missing else closes[:-1]
    prev_close = prior[-1] if prior else meta.get("previousClose")

    change_pct = (
        round((price - prev_close) / prev_close * 100, 2)
        if price and prev_close else None
    )
    return {"price": price, "change_pct": change_pct}


async def _fetch_market_snapshot(client: httpx.AsyncClient) -> dict:
    """Macro + crypto market snapshot in one call.

    Combines: S&P 500 + 10-year Treasury yield (Yahoo Finance),
    BTC + ETH price (CoinGecko), Ethereum gas (Etherscan).
    All free APIs, no keys required for Yahoo Finance.
    """
    from datetime import datetime, timezone

    async def _yahoo(symbol: str) -> dict:
        """Fetch last close + change for a Yahoo Finance symbol."""
        try:
            r = await client.get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                params={"interval": "1d", "range": "5d"},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=10.0,
            )
            r.raise_for_status()
            result = r.json().get("chart", {}).get("result", [{}])[0]
            return _yahoo_daily_quote(result)
        except Exception as e:
            logger.warning(f"Yahoo Finance {symbol} error: {e}")
            return {"price": None, "change_pct": None}

    async def _crypto() -> dict:
        """BTC + ETH price from CoinGecko."""
        try:
            data = await _cg_simple_price(client, "bitcoin,ethereum")
            return {
                "btc": data.get("bitcoin", {}).get("usd", None),
                "eth": data.get("ethereum", {}).get("usd", None),
            }
        except Exception as e:
            logger.warning(f"CoinGecko market_snapshot error: {e}")
            return {"btc": None, "eth": None}

    async def _gas() -> float | None:
        """Standard gas price from Etherscan."""
        try:
            r = await client.get(
                "https://api.etherscan.io/v2/api",
                params={
                    "chainid": "1", "module": "gastracker", "action": "gasoracle",
                    "apikey": settings.ETHERSCAN_API_KEY,
                },
                timeout=8.0,
            )
            r.raise_for_status()
            result = r.json().get("result", {})
            if isinstance(result, dict):
                return float(result.get("ProposeGasPrice", 0))
        except Exception as e:
            logger.warning(f"Gas tracker market_snapshot error: {_safe_error(e)}")
        return None

    # Fetch all in parallel
    sp500_res, treasury_res, crypto_res, gas_val = await asyncio.gather(
        _yahoo("%5EGSPC"),    # S&P 500
        _yahoo("%5ETNX"),     # 10-year Treasury yield
        _crypto(),
        _gas(),
    )

    return {
        "sp500_price":       sp500_res.get("price"),
        "sp500_change_pct":  sp500_res.get("change_pct"),
        "treasury_yield_10y": treasury_res.get("price"),  # ^TNX price IS the yield in %
        "btc_price_usd":     crypto_res.get("btc"),
        "eth_price_usd":     crypto_res.get("eth"),
        "gas_standard_gwei": gas_val,
        "timestamp":         datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source":            "yahoo_finance+coingecko+etherscan",
    }


# ── pre_trade_check — composite bundle ($0.01) ────────────────────────────────

# "mixed" (venues disagree on positioning) is a note for now: it ranks as ok.
_PTC_RANK = {"ok": 0, "mixed": 0, "unknown": 1, "caution": 1, "avoid": 2}
# A venue is long-heavy at L/S >= 1.5 (60% of accounts long), short-heavy at <= 1/1.5.
_PTC_LS_LONG_HEAVY = 1.5
_PTC_LS_SHORT_HEAVY = 1 / 1.5


def _ptc_liquidity(ob: dict, size_usd: float) -> dict:
    if ob.get("error"):
        return {"level": "unknown", "reason": f"orderbook unavailable: {ob['error']}"}
    buckets = sorted(
        [d for d in ob.get("depth", []) if d.get("notional_usd")],
        key=lambda d: d["notional_usd"],
    )
    bucket = next((d for d in buckets if d["notional_usd"] >= size_usd),
                  buckets[-1] if buckets else None)
    slip = bucket.get("slippage_pct") if bucket else None
    # Slippage at the trade's own size, between the bucket below (or zero) and
    # the one above. Judging a $25k trade on the $50k bucket overstated it.
    at_size = slip is not None and bucket["notional_usd"] > size_usd > 0
    if at_size:
        below = [d for d in buckets if d["notional_usd"] < size_usd
                 and d.get("slippage_pct") is not None]
        x0, y0 = (below[-1]["notional_usd"], below[-1]["slippage_pct"]) if below else (0, 0.0)
        slip = round(y0 + (slip - y0) * (size_usd - x0) / (bucket["notional_usd"] - x0), 4)
    where = f"${size_usd:,.0f}" if at_size else (f"${bucket['notional_usd']:,}" if bucket else "")
    out = {
        "bucket_usd":   bucket["notional_usd"] if bucket else None,
        "slippage_pct": slip,
        "slippage_at_usd": size_usd if at_size else (bucket["notional_usd"] if bucket else None),
        "spread_pct":   ob.get("spread_pct"),
        "exchange":     ob.get("exchange"),
    }
    if bucket is None or slip is None or not bucket.get("executable", False):
        out.update(level="avoid",
                   reason=f"book can't absorb ~${size_usd:,.0f} without exhausting visible depth")
    elif slip > 0.5:
        out.update(level="avoid", reason=f"~{slip}% slippage at {where} — thin book")
    elif slip > 0.1:
        out.update(level="caution", reason=f"~{slip}% slippage at {where}")
    else:
        out.update(level="ok", reason=f"fills within {slip}% of best price")
    return out


def _ptc_carry(fr: dict, side: str) -> dict:
    if fr.get("error") or not fr.get("rates"):
        return {"level": "unknown", "reason": "funding rates unavailable"}
    import statistics
    # Per-8h rates, so venues on 4h or 1h funding compare with the 8h thresholds.
    rates = [r.get("funding_rate_8h_pct", r.get("funding_rate_pct")) for r in fr["rates"]]
    rates = [x for x in rates if x is not None]
    if not rates:
        return {"level": "unknown", "reason": "no funding data for asset"}
    med = statistics.median(rates)
    ann = round(med * 3 * 365, 2)
    out = {"median_funding_pct": round(med, 6), "annualized_pct": ann,
           "venues": len(rates)}
    # Funding is paid BY the crowded side: positive = longs pay, negative = shorts pay.
    paying = (side == "long" and med > 0) or (side == "short" and med < 0)
    mag = abs(med)
    if paying and mag > 0.1:
        out.update(level="avoid", reason=f"{side}s paying extreme funding ({med}%/8h ≈ {ann}%/yr)")
    elif paying and mag > 0.05:
        out.update(level="caution", reason=f"{side}s paying elevated funding ({med}%/8h)")
    else:
        out.update(level="ok", reason="carry unremarkable" if paying or mag <= 0.05
                   else f"funding pays your side ({med}%/8h)")
    return out


def _ptc_crowding(oi: dict, side: str) -> dict:
    if oi.get("error"):
        return {"level": "unknown", "reason": "open interest unavailable"}
    lsr  = oi.get("long_short_ratio")   # median across venues that answered
    ch24 = oi.get("oi_change_24h_pct")
    out = {"long_short_ratio": lsr, "oi_change_24h_pct": ch24,
           "total_oi_usd": oi.get("total_oi_usd"),
           "long_short_venues": len(oi.get("long_short_ratios") or {}),
           "long_short_spread": oi.get("long_short_spread"),
           # Gate's size-weighted ratio for large accounts. Shown, not scored:
           # it has been below 1 on nearly every check, whatever came next.
           "top_trader_long_short": next(
               (e["top_trader_long_short"] for e in oi.get("exchanges") or []
                if isinstance(e, dict) and e.get("top_trader_long_short") is not None),
               None)}
    crowded_same_side = (
        (side == "long" and lsr is not None and lsr > 2.5)
        or (side == "short" and lsr is not None and lsr < 0.5)
    )
    oi_swinging = ch24 is not None and abs(ch24) > 20
    # Venues split: one long-heavy and one short-heavy, which the median hides.
    ratios = {v: r for v, r in (oi.get("long_short_ratios") or {}).items() if r is not None}
    lo = min(ratios.items(), key=lambda kv: kv[1], default=None)
    hi = max(ratios.items(), key=lambda kv: kv[1], default=None)
    split = bool(ratios) and lo[1] <= _PTC_LS_SHORT_HEAVY and hi[1] >= _PTC_LS_LONG_HEAVY
    out["venues_split"] = split
    if crowded_same_side and oi_swinging:
        out.update(level="avoid", reason=f"crowded {side} (L/S {lsr}) with OI swinging {ch24}%/24h")
    elif crowded_same_side:
        out.update(level="caution", reason=f"positioning crowded on your side (L/S {lsr})")
    elif oi_swinging:
        out.update(level="caution", reason=f"open interest moved {ch24}% in 24h")
    elif split:
        out.update(level="mixed",
                   reason=(f"venues disagree on positioning: {lo[0]} L/S {lo[1]} (short-heavy) "
                           f"vs {hi[0]} L/S {hi[1]} (long-heavy); median {lsr}"))
    else:
        out.update(level="ok", reason="positioning unremarkable")
    return out


# symbol → (chain, contract) for tokens the flagship's rotation — and
# any caller passing just a symbol — should get screened WITHOUT having to know
# the address. GoPlus is keyed by contract, so before this map the security leg
# ran 0% of the time on symbol-only calls: every flagship "ok" this July was
# computed from 3 of 4 factors with contract-risk screening silently off.
_PTC_KNOWN_TOKENS: dict[str, tuple[str, str]] = {
    "LINK": ("ethereum", "0x514910771af9ca656af840dff83e8264ecf986ca"),
    "UNI":  ("ethereum", "0x1f9840a85d5af5bf1d1762f925bdaddc4201f984"),
    "AAVE": ("ethereum", "0x7fc66500c84a76ad7e9c93437bfc5ac33e2ddae9"),
    "PEPE": ("ethereum", "0x6982508145454ce325ddbe47a25d4ec3d2311933"),
    "SHIB": ("ethereum", "0x95ad61b0a150d79219dcf64e1e6cc01f0b64c4ce"),
    # Screened on their HOME chain — the L1 bridge copies aren't what trades.
    "ARB":  ("arbitrum", "0x912ce59144191c1204e64559fe8253a0e49e6548"),
    "OP":   ("optimism", "0x4200000000000000000000000000000000000042"),
}

# Native L1/L2 gas assets: there is no token contract to screen, so the factor
# is N/A — explicitly, not silently. (Wrapped versions exist, but a perp/spot
# position in the native asset carries no honeypot/mint/blacklist risk.)
_PTC_NATIVE_ASSETS = frozenset({
    "BTC", "ETH", "SOL", "AVAX", "DOGE", "ADA", "XRP", "BNB", "LTC",
    "TRX", "DOT", "ATOM", "NEAR", "SUI", "TON", "XLM", "BCH", "ETC",
})


# Stacks tokens that also trade as CEX perps: the Bitflow leg is added, the
# perp legs stay. sBTC is 1:1 BTC, so its funding/OI/book are BTC's.
_PTC_STACKS_CEX = {"STX": "STX", "SBTC": "BTC"}
_PTC_STACKS_NATIVE = frozenset({"STX", "SBTC"})


def _ptc_na(reason: str) -> dict:
    return {"level": "n/a", "reason": reason}


async def _ptc_stacks_token(symbol: str, raw: str) -> dict | None:
    """Bitflow classification for symbols the CEX resolvers do not know."""
    if symbol in _PTC_NATIVE_ASSETS or symbol in _PTC_KNOWN_TOKENS:
        return None
    if symbol not in _PTC_STACKS_CEX and symbol.lower() in _COINGECKO_IDS:
        return None
    async with httpx.AsyncClient(timeout=12.0) as client:
        return await bitflow.resolve(client, raw if "." in raw else symbol)


def _ptc_security(sec: dict | None, canonical: str | None = None) -> dict:
    if sec is None:
        # Legacy sentinel — kept for tolerance, but _fetch_pre_trade_check
        # no longer produces it: every path now yields ran / n/a / unknown.
        return {"level": "skipped", "reason": "no token_address provided"}
    if sec.get("error"):
        return {"level": "unknown", "reason": f"security scan unavailable: {sec['error']}"}
    level = {"danger": "avoid", "caution": "caution", "safe": "ok"}.get(
        sec.get("risk_level", ""), "unknown")
    out = {"level": level, "risk_level": sec.get("risk_level"),
           "reason": f"GoPlus risk level: {sec.get('risk_level', 'unknown')}"}
    # Mintable or upgradeable is how many large tokens are built (OP, ARB). For
    # a token in our own map it is information; for any other contract, or
    # with a tax or blacklist flag, the caution stands.
    traits = [name for key, name in (("is_mintable", "mintable"), ("is_proxy", "proxy"))
              if sec.get(key)]
    other = ((sec.get("buy_tax") or 0) > 5 or (sec.get("sell_tax") or 0) > 5
             or sec.get("is_blacklisted"))
    if canonical and level == "caution" and traits and not other:
        out.update(level="ok", contract_traits=traits,
                   reason=f"{canonical} contract is {' and '.join(traits)}, "
                          "expected for this token; no tax or blacklist flag")
    return out


async def _fetch_pre_trade_check(params: dict) -> dict:
    """Composite pre-trade sanity check (paid bundle, $0.01).

    Components run through real_tool_response so each hits the response
    cache; the bundle itself is computed fresh per call (size/side vary).
    """
    from datetime import datetime, timezone

    # "asset" is accepted as an alias: funding_rates and the C4A recipes use it,
    # and silently defaulting a SOL request to ETH is worse than taking both.
    raw      = (params.get("symbol") or params.get("asset") or "ETH").strip()
    symbol   = (raw.upper().replace("USDT", "") or "ETH")
    size_usd = float(params.get("size_usd") or 10_000)
    side     = (params.get("side") or "long").lower()
    if side not in ("long", "short"):
        side = "long"
    token_address = (params.get("token_address") or "").strip()
    venue = (params.get("venue") or "auto").lower()
    if venue not in ("auto", "cex", "bitflow"):
        venue = "auto"

    # Stacks tokens get the Bitflow venue. STX/sBTC keep their CEX
    # perp legs (and the CEX book in auto mode); DEX-only tokens get Bitflow
    # alone, with the perp factors visibly n/a.
    stacks = None if venue == "cex" else await _ptc_stacks_token(symbol, raw)
    if stacks:
        symbol = stacks["symbol"]
    use_bitflow = stacks is not None
    use_cex = not use_bitflow or (venue == "auto" and symbol in _PTC_STACKS_CEX)
    perp_symbol = (_PTC_STACKS_CEX.get(symbol, symbol)
                   if (not use_bitflow or symbol in _PTC_STACKS_CEX) else None)

    # resolve the security leg for EVERY call, not only when the caller
    # already knows the contract. Before this, the flagship passed symbols only,
    # so security was skipped on 100% of runs — and "skipped" was then silently
    # dropped from the verdict, printing "ok" on tokens whose contract risk was
    # never screened, on a public ledger. Resolution order:
    #   explicit token_address > known-token map > native (n/a) > unknown.
    chain = params.get("chain", "ethereum")
    security_static: dict | None = None
    canonical: str | None = None      # set only when the contract is from our map
    if use_bitflow and not token_address:
        if symbol in _PTC_STACKS_NATIVE:
            security_static = _ptc_na(f"{symbol} is a native Stacks asset — no contract "
                                      "risk to screen")
        else:
            security_static = {
                "level": "unknown",
                "reason": f"contract risk NOT screened — GoPlus has no Stacks coverage "
                          f"for {symbol} ({stacks['contract']})",
            }
    elif not token_address:
        known = _PTC_KNOWN_TOKENS.get(symbol)
        if known:
            chain, token_address = known
            canonical = symbol
        elif symbol in _PTC_NATIVE_ASSETS or symbol in _PTC_STACKS_NATIVE:
            # No contract exists; visibly N/A rather than silently absent.
            # Stacks-native symbols land here when the caller forces venue=cex.
            security_static = {
                "level": "n/a",
                "reason": f"{symbol} is a native chain asset — no token "
                          "contract to screen",
            }
        else:
            # A token that HAS a contract somewhere, which we can't resolve.
            # This is precisely the case contract screening exists for, so it
            # must weigh on the verdict — "ok" cannot be claimed unscreened.
            security_static = {
                "level": "unknown",
                "reason": f"no known contract address for {symbol} — contract "
                          "risk unscreened (pass token_address to screen)",
            }

    jobs = {}
    if use_cex:
        jobs["orderbook_depth"] = real_tool_response("orderbook_depth", {"symbol": perp_symbol})
    if perp_symbol:
        jobs["funding_rates"] = real_tool_response("funding_rates", {"asset": perp_symbol})
        jobs["open_interest"] = real_tool_response("open_interest", {"symbol": perp_symbol})
    if token_address:
        jobs["token_security"] = real_tool_response(
            "token_security",
            {"contract_address": token_address, "chain": chain},
        )
    if use_bitflow:
        async def _bf():
            async with httpx.AsyncClient(timeout=12.0) as client:
                return await bitflow.liquidity_factor(client, stacks, side, size_usd)
        jobs["bitflow"] = _bf()
    values = await asyncio.gather(*jobs.values(), return_exceptions=True)
    comp = {
        k: (v if isinstance(v, dict) else {"error": str(v)[:120]})
        for k, v in zip(jobs.keys(), values)
    }

    bf_factor = None
    if use_bitflow:
        bf_factor = comp.pop("bitflow")
        if bf_factor.get("error"):
            bf_factor = {"level": "unknown", "venue": "bitflow",
                         "reason": f"Bitflow venue unavailable: {bf_factor['error']}"}
    no_perp = _ptc_na(f"no perpetual market for {symbol} — funding and open interest "
                      "do not exist for a DEX-only token")
    factors = {
        "liquidity": (_ptc_liquidity(comp["orderbook_depth"], size_usd) if use_cex
                      else bf_factor),
        "carry":     _ptc_carry(comp["funding_rates"], side) if perp_symbol else no_perp,
        "crowding":  _ptc_crowding(comp["open_interest"], side) if perp_symbol else no_perp,
        "security":  (security_static if security_static is not None
                      else _ptc_security(comp.get("token_security"), canonical)),
    }
    if use_cex and use_bitflow:
        factors["dex_liquidity"] = bf_factor
    # n/a is excluded with a visible trace (native assets genuinely have no
    # contract); "unknown" COUNTS — missing data is never "ok". The old
    # "skipped" exclusion is kept for tolerance but no longer produced.
    considered = [f["level"] for f in factors.values()
                  if f["level"] not in ("skipped", "n/a")]
    worst = max(considered, key=lambda lv: _PTC_RANK.get(lv, 1))
    verdict = {0: "ok", 1: "caution", 2: "avoid"}[_PTC_RANK.get(worst, 1)]

    return {
        "symbol":     symbol,
        "side":       side,
        "size_usd":   size_usd,
        "venue":      "+".join(v for v, on in (("cex", use_cex), ("bitflow", use_bitflow)) if on),
        "verdict":    verdict,
        "factors":    factors,
        "not_checked": [k for k, f in factors.items() if f["level"] in ("n/a", "unknown")],
        "components": comp,
        "checked_at": datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


# ── verified_route — the paid trust oracle ($0.01) ────────────────────────────

async def _sweep_bazaar(client: httpx.AsyncClient, queries: list[str]) -> list[dict]:
    """Fetch many Bazaar discovery queries concurrently; return raw payloads.

    Failed queries are skipped (a flaky term must not sink the whole sweep).
    A bare unfiltered call is prepended to catch resources no term matches.
    """
    import urllib.parse
    from gateway import radar

    async def _one(q: str | None) -> dict | None:
        url = radar.BAZAAR_URL + (f"?query={urllib.parse.quote(q)}" if q else "")
        try:
            r = await client.get(url, headers={"User-Agent": radar.UA,
                                               "Accept": "application/json"})
            r.raise_for_status()
            return r.json()
        except Exception as e:
            logger.debug(f"[verified_route] sweep query {q!r} failed: {e}")
            return None

    results = await asyncio.gather(*[_one(q) for q in ([None] + queries)])
    return [d for d in results if d]


async def _fetch_verified_route(client: httpx.AsyncClient, params: dict) -> dict:
    """Paid buyer-side trust oracle ($0.01).

    Sweeps the whole Bazaar catalog across many query terms, collapses sybil/
    factory clusters (one wallet behind many "distinct" listings → one entry),
    ranks the genuinely-used survivors, and returns a vetted recommendation +
    ready-to-pay challenge. The thing an agent cannot do in a single query.
    """
    from decimal import Decimal, InvalidOperation
    from gateway import radar

    need  = (params.get("need") or "").strip()
    chain = (params.get("chain") or "").strip() or None
    try:
        budget = Decimal(str(params.get("budget_usd", "1")))
    except (InvalidOperation, ValueError, TypeError):
        budget = Decimal("1")
    # The full list is thousands of providers (megabytes); opt-in only.
    all_survivors = str(params.get("all_survivors", "")).strip().lower() in ("true", "1", "yes")

    # The catalog snapshot is the candidate set; the live sweep is a top-up for
    # listings newer than it (need + the agent's topical terms, same tokenizer
    # as the relevance tier). With no snapshot the broad term set is swept too.
    from gateway.services import catalog_cache
    catalog = catalog_cache.get() if settings.BAZAAR_CATALOG_CACHE else None
    need_terms = ([need.lower()] if need else []) + radar._need_tokens(need)[:4]
    queries = list(dict.fromkeys(need_terms + ([] if catalog is not None else radar.SWEEP_QUERIES)))

    payloads = await _sweep_bazaar(client, queries)
    if not payloads and catalog is None:
        return {"error": "Bazaar discovery unavailable — no queries returned"}

    # Delivery scores from the Prober: unprobed = neutral factor 1.0;
    # a service flagged took_payment_no_delivery is listed but never recommended.
    from gateway.services.supabase import fetch_provider_depth, fetch_service_scores
    scores = await fetch_service_scores()
    # on-chain payer depth per payTo (cached; {} = unweighted).
    depth = await fetch_provider_depth()

    result = radar.verified_route_from_payloads(
        payloads, need=need, budget=budget, chain=chain, scores=scores, depth=depth,
        extra=catalog, source="catalog+sweep" if catalog is not None else "sweep",
        snapshot_age_h=catalog_cache.age_hours() if catalog is not None else None,
        survivors_limit=None if all_survivors else radar.DEFAULT_SURVIVORS)
    # keep what the sweep resolved (payTo → host/URLs/need) for the
    # map — held in memory, written by the rollup flush, never from here.
    try:
        from gateway.services import provider_map
        cands = radar.filter_chain(radar.parse_resources(radar.merge_resources(payloads)), chain)
        provider_map.remember(radar.providers_from_candidates(cands, need=need, source="sweep"))
    except Exception as e:  # pragma: no cover — never fail a paid call over telemetry
        logger.debug(f"[verified_route] provider_map remember skipped: {e}")
    # Queue the pick for the prober, so what a buyer was sent to gets paid and tested.
    from gateway.services import route_picks
    route_picks.remember(need, result.get("recommendation"))
    return result
