"""Shape checks on tool arguments, run before any upstream call.

Arguments end up in upstream URLs, some of them sent with our API keys. An
argument that is not the expected shape is refused with a 400 and no upstream
request is made. Absent arguments are not checked here: defaults apply.
"""
import math
import re

from fastapi.responses import JSONResponse

_SYMBOL  = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,127}$")   # ETH, ETHUSDT, a Stacks contract id
_WORD    = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:\-]{0,31}$")     # ethereum, eip155:8453, long
_SLUG    = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._\-]{0,63}$")    # aave-v3, Uniswap V3
_CSV     = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ,._\-]{0,99}$")   # BTC,ETH
_EVM     = re.compile(r"^0x[0-9a-fA-F]{40}$")
_STELLAR = re.compile(r"^G[A-Z2-7]{55}$")
_STACKS  = re.compile(r"^S[0-9A-Z]{38,40}(\.[A-Za-z][A-Za-z0-9_\-]{0,127})?$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _text(limit: int):
    return lambda v, p: isinstance(v, str) and len(v) <= limit and not _CONTROL.search(v)


def _matches(pattern: re.Pattern):
    return lambda v, p: (isinstance(v, str) and not _CONTROL.search(v)
                         and bool(pattern.fullmatch(v.strip())))


def _number(v, p) -> bool:
    if isinstance(v, bool):
        return False
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _integer(v, p) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return 0 <= v < 10**12
    return isinstance(v, str) and v.strip().isdigit() and len(v.strip()) <= 12


def _wallet(v, p) -> bool:
    # Same default as the fetcher: no chain means Stellar.
    stellar = str(p.get("chain") or "stellar").strip().lower() == "stellar"
    return isinstance(v, str) and bool((_STELLAR if stellar else _EVM).fullmatch(v.strip()))


def _token_address(v, p) -> bool:
    return isinstance(v, str) and bool(_EVM.fullmatch(v.strip()) or _STACKS.fullmatch(v.strip()))


# kind -> (check, what a valid value looks like)
_KINDS = {
    "symbol":  (_matches(_SYMBOL), "a token symbol such as ETH"),
    "symbols": (_matches(_CSV), "comma-separated token symbols such as BTC,ETH"),
    "word":    (_matches(_WORD), "a short name such as ethereum"),
    "slug":    (_matches(_SLUG), "a protocol or chain name such as aave"),
    "text":    (_text(400), "plain text, at most 400 characters"),
    "url":     (_text(2048), "a URL, at most 2048 characters"),
    "number":  (_number, "a number"),
    "integer": (_integer, "a non-negative integer"),
    "object":  (lambda v, p: isinstance(v, dict), "a JSON object"),
    "evm":     (_matches(_EVM), "a 0x contract address (40 hex characters)"),
    "wallet":  (_wallet, "a Stellar G... address, or a 0x address with chain=ethereum"),
    "token_address": (_token_address, "a 0x contract address or a Stacks contract id"),
}

_ASSET = {"symbol": "symbol", "asset": "symbol"}

# tool -> {argument: kind}. Arguments not listed are not read by the tool.
_RULES: dict[str, dict[str, str]] = {
    "token_price":       {"symbol": "symbol"},
    "wallet_balance":    {"address": "wallet", "chain": "word"},
    "token_market_data": {"token_a": "symbol", "token_b": "symbol"},
    "dex_liquidity":     {"token_a": "symbol", "token_b": "symbol"},
    "dune_query":        {"query_id": "integer", "limit": "integer",
                          "query_parameters": "object"},
    "fear_greed_index":  {"limit": "integer"},
    "crypto_news":       {"currencies": "symbols", "filter": "word"},
    "defi_tvl":          {"protocol": "slug"},
    "whale_activity":    {"token": "symbol", "min_usd": "number"},
    "yield_scanner":     {"token": "symbol", "chain": "slug", "min_tvl": "number"},
    "funding_rates":     {"asset": "symbol"},
    "token_security":    {"contract_address": "evm", "chain": "word"},
    "open_interest":     dict(_ASSET),
    "orderbook_depth":   {**_ASSET, "exchange": "word"},
    "url_reader":        {"url": "url"},
    "web_search":        {"query": "text"},
    "funding_spread":    {**_ASSET, "notional_usd": "number"},
    "pre_trade_check":   {**_ASSET, "size_usd": "number", "side": "word", "venue": "word",
                          "chain": "word", "token_address": "token_address"},
    "verified_route":    {"need": "text", "chain": "word", "budget_usd": "number"},
    "session_create":    {"max_spend": "number", "ttl_seconds": "integer"},
}


def invalid(tool: str, params: dict | None) -> list[dict]:
    """The arguments that are not the expected shape; empty when all are fine."""
    rules = _RULES.get(tool)
    if not rules or not isinstance(params, dict):
        return []
    bad = []
    for name, kind in rules.items():
        value = params.get(name)
        if value is None or value == "":
            continue
        check, expected = _KINDS[kind]
        if not check(value, params):
            bad.append({"parameter": name, "expected": expected})
    return bad


def error_result(bad: list[dict]) -> dict:
    """Tool result for a call that reached the runtime with invalid arguments."""
    return {"error": "invalid_parameters", "invalid": bad}


def refusal(tool: str, params: dict | None) -> JSONResponse | None:
    """400 naming the invalid arguments; None when all are fine.
    Call it before any settle step: nothing has been charged at that point."""
    bad = invalid(tool, params)
    if not bad:
        return None
    return JSONResponse(status_code=400, content={
        "error":   "invalid_parameters",
        "tool":    tool,
        "invalid": bad,
        # Clients print "reason" as the failure text.
        "reason":  "invalid parameters: " + "; ".join(
            f"{b['parameter']} must be {b['expected']}" for b in bad),
        "charged": False,
        # Same contract as missing_required_parameters: signing clients read
        # this to release the payment they booked.
        "payment_status": "rejected",
        "message": "Nothing was charged. Fix the listed parameters and resend.",
    })
