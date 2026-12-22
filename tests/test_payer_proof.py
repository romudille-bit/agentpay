"""A session hold is only taken against a payer the payment's signature proves."""
import base64
import json

import httpx
import pytest
import respx

import gateway.base as base_mod

RPC = "https://rpc.test.invalid"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
GATEWAY = "0xE8B25A72dD6aeF69515452a61AD231C7DF2843b7"
# Hardhat account #0: a published test key, never funded.
KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
ADDR = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
VICTIM = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
REQ = {"network": "eip155:8453", "asset": USDC,
       "extra": {"name": "USD Coin", "version": "2"}}
AUTH = {"from": ADDR, "to": GATEWAY, "value": "10000",
        "validAfter": "1700000000", "validBefore": "1700000300",
        "nonce": "0x" + "11" * 32}
# The same authorization signed by the Node signer (npm/test/eip3009.test.mjs).
NODE_DIGEST = "447a774ce92c4dde3616d8b57984fdfa5909b77ffff5c4c893b95d87a172dff9"
NODE_SIG = ("0x0dda696074eb86d2e8ad73bd01d02ee95b35dbc18012c5a7cdd709ae0cc1da46"
            "2990e5e55522affac302378db7be6f3b23e87164d22f57b0a13c1b6d09739df11b")


def _header(auth: dict, signature: str) -> str:
    return base64.b64encode(json.dumps(
        {"x402Version": 2, "payload": {"authorization": auth, "signature": signature}}
    ).encode()).decode()


def _chain(code: str = "0x", call=None):
    def rpc(request):
        m = json.loads(request.content)["method"]
        if m == "eth_getCode":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": code})
        return call if call is not None else httpx.Response(500)
    return rpc


def test_digest_matches_the_node_signer():
    assert base_mod._authorization_digest(AUTH, REQ).hex() == NODE_DIGEST


async def test_the_signers_own_address_is_proven_without_touching_the_chain():
    assert await base_mod.payer_proof(_header(AUTH, NODE_SIG), REQ, RPC) == "proven"


@respx.mock
async def test_naming_someone_elses_address_is_unproven():
    respx.post(RPC).mock(side_effect=_chain(code="0x"))
    forged = {**AUTH, "from": VICTIM}
    assert await base_mod.payer_proof(_header(forged, NODE_SIG), REQ, RPC) == "unproven"


@respx.mock
async def test_a_garbage_signature_is_unproven():
    respx.post(RPC).mock(side_effect=_chain(code="0x"))
    assert await base_mod.payer_proof(_header(AUTH, "0x" + "ab" * 65), REQ, RPC) == "unproven"
    assert await base_mod.payer_proof(_header(AUTH, "not-hex"), REQ, RPC) == "unproven"
    assert await base_mod.payer_proof(_header(AUTH, ""), REQ, RPC) == "unproven"


async def test_a_tx_hash_proof_carries_no_signature():
    header = base64.b64encode(json.dumps(
        {"tx_hash": "0x" + "1" * 64, "payer": VICTIM}).encode()).decode()
    assert await base_mod.payer_proof(header, REQ, RPC) == "unproven"
    assert await base_mod.payer_proof("not-base64", REQ, RPC) == "unproven"


@respx.mock
async def test_a_contract_wallet_that_accepts_the_signature_is_proven():
    magic = "0x1626ba7e" + "00" * 28
    respx.post(RPC).mock(side_effect=_chain(
        code="0x6080", call=httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": magic})))
    wallet = {**AUTH, "from": VICTIM}
    assert await base_mod.payer_proof(_header(wallet, "0x" + "cd" * 97), REQ, RPC) == "proven"


@respx.mock
@pytest.mark.parametrize("answer", [
    {"jsonrpc": "2.0", "id": 1, "result": "0xffffffff" + "00" * 28},
    {"jsonrpc": "2.0", "id": 1, "error": {"code": 3, "message": "execution reverted"}},
])
async def test_a_contract_wallet_that_rejects_it_is_unproven(answer):
    respx.post(RPC).mock(side_effect=_chain(code="0x6080", call=httpx.Response(200, json=answer)))
    wallet = {**AUTH, "from": VICTIM}
    assert await base_mod.payer_proof(_header(wallet, NODE_SIG), REQ, RPC) == "unproven"


@respx.mock
async def test_an_unreadable_chain_is_unknown_not_unproven():
    respx.post(RPC).mock(return_value=httpx.Response(503))
    wallet = {**AUTH, "from": VICTIM}
    assert await base_mod.payer_proof(_header(wallet, NODE_SIG), REQ, RPC) == "unknown"


def test_the_wallet_rate_limit_key_is_per_caller():
    from gateway._limiter import wallet_or_ip

    class R:
        def __init__(self, ip, wallet=None):
            self.headers = {"x-real-ip": ip, **({"x-agent-address": wallet} if wallet else {})}
            self.client = None
    assert wallet_or_ip(R("1.1.1.1", VICTIM)) != wallet_or_ip(R("2.2.2.2", VICTIM))
    assert wallet_or_ip(R("1.1.1.1", VICTIM)) == wallet_or_ip(R("1.1.1.1", VICTIM.lower()))
    assert wallet_or_ip(R("1.1.1.1")) == "1.1.1.1"
