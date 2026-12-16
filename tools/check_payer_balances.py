#!/usr/bin/env python3
"""Read the balance of every wallet AgentPay pays FROM and flag the low ones.

One line per wallet and asset. Read-only: public chain APIs, addresses only,
no keys. Standard library only.

    python3 tools/check_payer_balances.py            # exit 1 when a wallet is low
    python3 tools/check_payer_balances.py --json     # machine-readable

Exit codes: 0 all at or above their floor, 1 at least one low, 2 nothing low
but a balance, or the wallet list itself, could not be read.
"""
import json
import os
import sys
import urllib.error
import urllib.request

UA = "agentpay-balance-check/1.0 (+https://agentpay.tools)"
BASE_RPCS = [u.strip() for u in os.environ.get(
    "BASE_RPC_URLS", "https://base-rpc.publicnode.com,https://mainnet.base.org").split(",")
    if u.strip()]
HORIZON = os.environ.get("STELLAR_HORIZON_URL", "https://horizon.stellar.org")
HIRO = os.environ.get("STACKS_API_URL", "https://api.hiro.so")
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDC_STELLAR_ISSUER = "GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN"
SBTC = "SM3VDXK3WZZSA84XXFKAFAF15NNZX32CTSG82JFQ4.sbtc-token::sbtc-token"

# The wallet list is local and not in the repo: a JSON list of
# {wallet, chain, address, asset, floor}. Floor: USD for USDC and sBTC, whole
# coins for XLM and STX; null = report only. See payer_wallets.example.json.
WALLETS_FILE = os.environ.get("PAYER_WALLETS_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "payer_wallets.json")


def load_wallets() -> list[tuple]:
    with open(WALLETS_FILE, encoding="utf-8") as f:
        return [(w["wallet"], w["chain"], w["address"], w["asset"], w.get("floor"))
                for w in json.load(f)]


def _get(url: str, timeout: float = 20) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def base_usdc(address: str) -> float:
    data = "0x70a08231" + "0" * 24 + address[2:].lower()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                       "params": [{"to": USDC_BASE, "data": data}, "latest"]}).encode()
    last = None
    for url in BASE_RPCS:
        try:
            req = urllib.request.Request(url, data=body, headers={
                "Content-Type": "application/json", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                out = json.loads(r.read().decode())
            if out.get("error"):
                raise RuntimeError(str(out["error"])[:80])
            return int(out["result"], 16) / 1e6
        except Exception as e:      # try the next RPC
            last = e
    raise RuntimeError(f"no Base RPC answered ({type(last).__name__}: {last})")


_stellar_cache: dict = {}


def stellar(address: str, asset: str) -> float:
    if address not in _stellar_cache:
        try:
            _stellar_cache[address] = _get(f"{HORIZON}/accounts/{address}")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            _stellar_cache[address] = {"balances": []}   # never funded: holds nothing
    for b in _stellar_cache[address].get("balances", []):
        if asset == "XLM" and b.get("asset_type") == "native":
            return float(b["balance"])
        if (asset == "USDC" and b.get("asset_code") == "USDC"
                and b.get("asset_issuer") == USDC_STELLAR_ISSUER):
            return float(b["balance"])
    return 0.0


_stacks_cache: dict = {}


def stacks(address: str, asset: str) -> float:
    """sBTC in sats, STX in whole coins."""
    if address not in _stacks_cache:
        _stacks_cache[address] = _get(f"{HIRO}/extended/v1/address/{address}/balances")
    d = _stacks_cache[address]
    if asset == "STX":
        return int(d["stx"]["balance"]) / 1e6
    return float(int((d.get("fungible_tokens", {}).get(SBTC) or {}).get("balance", 0)))


_btc_usd = None


def btc_usd() -> float:
    global _btc_usd
    if _btc_usd is None:
        _btc_usd = float(_get("https://api.coinbase.com/v2/prices/BTC-USD/spot")["data"]["amount"])
    return _btc_usd


def read(chain: str, address: str, asset: str) -> tuple[float, str]:
    """(value compared with the floor, text shown)."""
    if chain == "base":
        v = base_usdc(address)
        return v, f"{v:,.4f} USDC"
    if chain == "stellar":
        v = stellar(address, asset)
        return v, f"{v:,.4f} {asset}"
    v = stacks(address, asset)
    if asset == "STX":
        return v, f"{v:,.4f} STX"
    usd = v / 1e8 * btc_usd()
    return usd, f"{int(v):,} sats sBTC (~${usd:,.2f})"


def main() -> int:
    as_json = "--json" in sys.argv[1:]
    try:
        wallets = load_wallets()
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"payer wallets: no usable list at {WALLETS_FILE} ({type(e).__name__}); "
              "copy tools/payer_wallets.example.json")
        return 2
    rows, low, unread = [], 0, 0
    for wallet, chain, address, asset, floor in wallets:
        row = {"wallet": wallet, "chain": chain, "address": address, "asset": asset,
               "floor": floor}
        try:
            value, text = read(chain, address, asset)
            row.update(value=round(value, 6), text=text)
            row["status"] = "low" if floor is not None and value < floor else "ok"
        except Exception as e:
            row.update(status="unread", text=f"{type(e).__name__}: {str(e)[:80]}")
        low += row["status"] == "low"
        unread += row["status"] == "unread"
        rows.append(row)
    if as_json:
        print(json.dumps({"low": low, "unread": unread, "wallets": rows}, indent=1))
    else:
        for r in rows:
            mark = {"ok": "ok    ", "low": "LOW   ", "unread": "UNREAD"}[r["status"]]
            unit = "" if r["floor"] is None else (
                f"  (floor {r['floor']:g} {r['asset']})" if r["asset"] in ("XLM", "STX")
                else f"  (floor ${r['floor']:.2f})")
            print(f"{mark} {r['wallet']:<12} {r['chain']:<8} {r['text']}{unit}  "
                  f"{r['address'][:6]}…{r['address'][-4:]}")
        print(f"payer wallets: {len(rows) - low - unread}/{len(rows)} ok, "
              f"{low} low, {unread} unread")
    return 1 if low else (2 if unread else 0)


if __name__ == "__main__":
    sys.exit(main())
