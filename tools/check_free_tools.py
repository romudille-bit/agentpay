#!/usr/bin/env python3
"""Call every free AgentPay tool once through the remote MCP and report failures.

Read-only and free: paid tools are only checked for a well-formed payment
request, nothing is signed. Standard library only.

    python3 tools/check_free_tools.py            # exit 1 when a tool fails
    AGENTPAY_MCP_URL=... python3 tools/check_free_tools.py
"""
import json
import os
import sys
import urllib.request

MCP_URL = os.environ.get("AGENTPAY_MCP_URL", "https://agentpay.tools/mcp")
GATEWAY = os.environ.get("AGENTPAY_GATEWAY_URL", "https://agentpay.tools")

# Arguments that should always produce a real answer.
ARGS = {
    "token_price": {"symbol": "ETH"},
    "token_market_data": {"symbol": "ETH"},
    "yield_scanner": {"token": "USDC"},
    "web_search": {"query": "x402 protocol"},
    "url_reader": {"url": "https://example.com"},
    "orderbook_depth": {"symbol": "ETH"},
    "open_interest": {"symbol": "ETH"},
    "token_security": {"contract_address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
                       "chain": "base"},
    "wallet_balance": {"address": "GB7THTEVT2T7CZQ5TFUOIQSI32XCJ7BHWS35OBTAI2V4FNL7BXZZ2GM2"},
    "verified_route_preview": {"need": "web search"},
    "route": {"need": "web search"},
    "estimate_plan": {"steps": ["token_price", "verified_route"], "budget": 0.05},
}
PAID_ARGS = {"need": "web search", "symbol": "ETH", "max_spend": 0.05}
LOCAL_ONLY = {"session_cap"}


def rpc(method: str, params: dict) -> dict:
    req = urllib.request.Request(
        MCP_URL, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                  "params": params}).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream",
                 "User-Agent": "agentpay-tool-check/1.0"})
    with urllib.request.urlopen(req, timeout=90) as r:
        raw = r.read().decode()
    for line in raw.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    return json.loads(raw)


def check(name: str, paid: bool) -> tuple[bool, str]:
    try:
        res = rpc("tools/call", {"name": name,
                                 "arguments": PAID_ARGS if paid else ARGS.get(name, {})})["result"]
    except Exception as e:
        return False, f"no answer ({type(e).__name__})"
    text = (res.get("content") or [{}])[0].get("text", "")
    if paid:
        accepts = (res.get("structuredContent") or {}).get("accepts") or []
        return bool(accepts), f"payment request, {len(accepts)} option(s)" if accepts else text[:120]
    try:
        body = json.loads(text)
    except ValueError:
        return False, text[:120]
    if res.get("isError") or (isinstance(body, dict) and "error" in body):
        return False, str(body.get("error") if isinstance(body, dict) else body)[:120]
    return True, f"{len(text)} bytes"


def main() -> int:
    try:
        priced = {t["name"] for t in json.loads(urllib.request.urlopen(urllib.request.Request(
            f"{GATEWAY}/tools", headers={"User-Agent": "agentpay-tool-check/1.0"}),
            timeout=30).read())["tools"] if float(t.get("price_usdc") or 0) > 0}
        names = [t["name"] for t in rpc("tools/list", {})["result"]["tools"]]
    except Exception as e:
        print(f"FAIL could not list tools: {type(e).__name__}: {e}")
        return 1
    failed = []
    for name in names:
        if name in LOCAL_ONLY:
            continue
        ok, note = check(name, name in priced)
        print(f"{'ok  ' if ok else 'FAIL'} {name:24} {note}")
        if not ok:
            failed.append(name)
    print(f"\n{len(names) - len(failed)}/{len(names)} tools answered"
          + (f"; FAILED: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
