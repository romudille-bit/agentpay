"""Sponsored Stacks payments relayed through VelumX (gateway/stacks_sponsor.py).

Pins: a sponsored tx is refused unless a relay is configured; the 402 option
and accepts[] advertise sponsorship only when it is; the relayed txid (not
the payer-bytes hash) is what gets confirmed and returned; a relay 4xx is a
definitive rejection; an ambiguous relay answer is resolved by (sender,
nonce) on Hiro. Network I/O is respx-mocked.
"""

import httpx
import pytest
import respx

import gateway.stacks as stacks_pay
from gateway import stacks_sponsor
from gateway.config import settings
from tests.test_stacks_gateway import (  # noqa: F401 — reuses the autouse settings fixture
    EXPECTED_SATS, GATEWAY_ADDR, HIRO, PAYER_KEY, PAYMENT_ID,
    _header_for, _verify, stacks_settings,
)
from agentpay._stacks_tx import StacksKeypair, build_sbtc_transfer, sign_transaction, txid_of

VELUMX = "https://velumx.test/api/v1"
RELAYED = "ab" * 32


@pytest.fixture
def sponsor_on(monkeypatch):
    monkeypatch.setattr(settings, "STACKS_SPONSOR", "velumx")
    monkeypatch.setattr(settings, "VELUMX_API_KEY", "vx_test_key")
    monkeypatch.setattr(settings, "VELUMX_API_URL", VELUMX)


def _sponsored_tx(nonce=4) -> bytes:
    kp = StacksKeypair.from_secret(PAYER_KEY)
    unsigned = build_sbtc_transfer(
        sender=kp, recipient=GATEWAY_ADDR, amount_sats=EXPECTED_SATS,
        payment_id=PAYMENT_ID, nonce=nonce, fee_microstx=0,
        network="testnet", sponsored=True,
    )
    return sign_transaction(unsigned, kp)


def _as_relayed(signed: bytes) -> bytes:
    """The signed tx as the chain holds it: the sponsor's condition filled in."""
    start, end = stacks_pay._ORIGIN_END, stacks_pay._SPONSOR_END
    return signed[:start] + b"\x5a" * (end - start) + signed[end:]


def _hiro_raw(txid: str, raw: bytes | None, status: int = 200):
    body = {"raw_tx": "0x" + raw.hex()} if raw is not None else {"error": "not found"}
    return respx.get(f"{HIRO}/extended/v1/tx/0x{txid}/raw").mock(
        return_value=httpx.Response(status, json=body))


def _hiro_tx(txid: str, status: str):
    return respx.get(f"{HIRO}/extended/v1/tx/0x{txid}").mock(
        return_value=httpx.Response(200, json={"tx_status": status}))


class TestVerify:
    async def test_refused_without_relay(self):
        auth = await _verify(_header_for(_sponsored_tx()))
        assert not auth["authorized"]
        assert auth["reason"] == "sponsored_not_supported"

    async def test_refused_with_relay_name_but_no_key(self, monkeypatch):
        monkeypatch.setattr(settings, "STACKS_SPONSOR", "velumx")
        monkeypatch.setattr(settings, "VELUMX_API_KEY", "")
        auth = await _verify(_header_for(_sponsored_tx()))
        assert auth["reason"] == "sponsored_not_supported"

    async def test_accepted_with_relay(self, sponsor_on):
        tx = _sponsored_tx()
        auth = await _verify(_header_for(tx))
        assert auth["authorized"], auth
        assert auth["sponsored"] is True
        assert auth["nonce"] == 4
        assert auth["txid"] == txid_of(tx)


class TestOffer:
    def test_402_option_silent_by_default(self):
        opt = stacks_pay.stacks_402_option((1030, "100000"), "0.001", fee_microstx=500)
        assert "sponsorship" not in opt
        entry = stacks_pay.stacks_accepts_entry((1030, "100000"), "0.001", PAYMENT_ID, 300)
        assert "sponsoredAccepted" not in entry["extra"]

    def test_402_option_advertises_when_on(self, sponsor_on):
        opt = stacks_pay.stacks_402_option((1030, "100000"), "0.001", fee_microstx=500)
        assert opt["sponsorship"]["available"] is True
        assert opt["sponsorship"]["origin_fee_microstx"] == 0
        assert opt["sponsorship"]["relay"] == "velumx"
        entry = stacks_pay.stacks_accepts_entry((1030, "100000"), "0.001", PAYMENT_ID, 300)
        assert entry["extra"]["sponsoredAccepted"] is True
        stx = stacks_pay.stacks_accepts_entry_stx((31152, "0.32"), "0.01", PAYMENT_ID, 300)
        assert stx["extra"]["sponsoredAccepted"] is True


class TestSettle:
    @respx.mock
    async def test_relay_accepted_then_confirmed(self, sponsor_on):
        tx = _sponsored_tx()
        origin = txid_of(tx)
        relay = respx.post(f"{VELUMX}/broadcast").mock(
            return_value=httpx.Response(200, json={"txid": "0x" + RELAYED}))
        _hiro_tx(RELAYED, "success")
        out = await stacks_pay.settle_stacks_payment(
            tx, origin, payment_id=PAYMENT_ID, sponsored=True,
            sender=StacksKeypair.from_secret(PAYER_KEY).address("testnet"), nonce=4)
        assert out["ok"] and out["state"] == "ok"
        assert out["txid"] == RELAYED            # the on-chain txid, not the payer-bytes hash
        assert relay.called
        body = relay.calls[0].request
        assert body.headers["x-api-key"] == "vx_test_key"
        assert b'"network": "testnet"' in body.content or b'"network":"testnet"' in body.content
        assert origin in stacks_pay._used_stacks_txids   # consume key stays the payer hash

    @respx.mock
    async def test_relay_4xx_is_definitive_rejection(self, sponsor_on):
        tx = _sponsored_tx()
        respx.post(f"{VELUMX}/broadcast").mock(
            return_value=httpx.Response(402, json={"error": "Insufficient relayer balance"}))
        hiro = _hiro_tx(RELAYED, "success")
        out = await stacks_pay.settle_stacks_payment(
            tx, txid_of(tx), payment_id=PAYMENT_ID, sponsored=True, sender="ST1", nonce=4)
        assert not out["ok"] and out["state"] == "rejected"
        assert out["reason"].startswith("sponsor_rejected: Insufficient relayer balance")
        assert not hiro.called

    @respx.mock
    async def test_relay_5xx_policy_refusal_is_definitive(self, sponsor_on):
        """VelumX reports its per-sender quota as a 500: nothing was broadcast,
        so the payer gets a rejection it can act on, not an uncertain loop."""
        tx = _sponsored_tx()
        respx.post(f"{VELUMX}/broadcast").mock(return_value=httpx.Response(
            500, json={"error": "Sponsorship limit reached: this user has already "
                                "used 5 of 5 sponsored transactions."}))
        hiro = respx.get(url__regex=rf"{HIRO}/extended/v1/.*").mock(
            return_value=httpx.Response(200, json={"results": []}))
        out = await stacks_pay.settle_stacks_payment(
            tx, txid_of(tx), payment_id=PAYMENT_ID, sponsored=True, sender="ST1", nonce=4)
        assert not out["ok"] and out["state"] == "rejected"
        assert out["reason"].startswith("sponsor_rejected: Sponsorship limit reached")
        assert not hiro.called

    @respx.mock
    async def test_relay_unreachable_is_rejection(self, sponsor_on):
        tx = _sponsored_tx()
        respx.post(f"{VELUMX}/broadcast").mock(side_effect=httpx.ConnectError("refused"))
        out = await stacks_pay.settle_stacks_payment(
            tx, txid_of(tx), payment_id=PAYMENT_ID, sponsored=True, sender="ST1", nonce=4)
        assert out["state"] == "rejected"
        assert out["reason"].startswith("sponsor_unreachable")

    @respx.mock
    async def test_relay_5xx_resolved_by_sender_nonce(self, sponsor_on):
        tx = _sponsored_tx(nonce=7)
        sender = StacksKeypair.from_secret(PAYER_KEY).address("testnet")
        respx.post(f"{VELUMX}/broadcast").mock(
            return_value=httpx.Response(502, json={"error": "upstream timeout"}))
        respx.get(f"{HIRO}/extended/v1/address/{sender}/mempool?limit=50").mock(
            return_value=httpx.Response(200, json={"results": [
                {"tx_id": "0x" + "cd" * 32, "nonce": 6, "sender_address": sender},
                {"tx_id": "0x" + RELAYED, "nonce": 7, "sender_address": sender},
            ]}))
        _hiro_raw(RELAYED, _as_relayed(tx))
        _hiro_tx(RELAYED, "success")
        out = await stacks_pay.settle_stacks_payment(
            tx, txid_of(tx), payment_id=PAYMENT_ID, sponsored=True, sender=sender, nonce=7)
        assert out["ok"] and out["txid"] == RELAYED

    def _relay_unsure_with_a_tx_at_the_nonce(self, sender):
        respx.post(f"{VELUMX}/broadcast").mock(
            return_value=httpx.Response(502, json={"error": "upstream timeout"}))
        respx.get(f"{HIRO}/extended/v1/address/{sender}/mempool?limit=50").mock(
            return_value=httpx.Response(200, json={"results": [
                {"tx_id": "0x" + RELAYED, "nonce": 7, "sender_address": sender}]}))

    @respx.mock
    async def test_another_tx_at_the_same_nonce_is_not_the_payment(self, sponsor_on):
        """The payer can put any confirmed tx at its own (sender, nonce). It
        must not be taken for the payment that was signed for the gateway."""
        tx = _sponsored_tx(nonce=7)
        sender = StacksKeypair.from_secret(PAYER_KEY).address("testnet")
        self._relay_unsure_with_a_tx_at_the_nonce(sender)
        kp = StacksKeypair.from_secret(PAYER_KEY)
        other = sign_transaction(build_sbtc_transfer(
            sender=kp, recipient=sender, amount_sats=1, payment_id=PAYMENT_ID,
            nonce=7, fee_microstx=0, network="testnet", sponsored=True), kp)
        _hiro_raw(RELAYED, _as_relayed(other))
        confirmed = _hiro_tx(RELAYED, "success")
        out = await stacks_pay.settle_stacks_payment(
            tx, txid_of(tx), payment_id=PAYMENT_ID, sponsored=True, sender=sender, nonce=7)
        assert out["ok"] is False
        assert out["state"] == "rejected"
        assert out["reason"] == stacks_pay.NONCE_TAKEN
        assert not confirmed.called

    @respx.mock
    async def test_unreadable_tx_at_the_nonce_stays_uncertain(self, sponsor_on):
        tx = _sponsored_tx(nonce=7)
        sender = StacksKeypair.from_secret(PAYER_KEY).address("testnet")
        self._relay_unsure_with_a_tx_at_the_nonce(sender)
        _hiro_raw(RELAYED, None, status=404)
        out = await stacks_pay.settle_stacks_payment(
            tx, txid_of(tx), payment_id=PAYMENT_ID, sponsored=True, sender=sender, nonce=7)
        assert out["ok"] is False and out["state"] == "uncertain"

    @respx.mock
    async def test_relay_5xx_unresolved_is_uncertain(self, sponsor_on):
        tx = _sponsored_tx(nonce=7)
        sender = StacksKeypair.from_secret(PAYER_KEY).address("testnet")
        respx.post(f"{VELUMX}/broadcast").mock(return_value=httpx.Response(503, text="down"))
        respx.get(url__regex=rf"{HIRO}/extended/v1/address/{sender}/.*").mock(
            return_value=httpx.Response(200, json={"results": []}))
        out = await stacks_pay.settle_stacks_payment(
            tx, txid_of(tx), payment_id=PAYMENT_ID, sponsored=True, sender=sender, nonce=7)
        assert out["state"] == "uncertain"
        assert out["txid"] == txid_of(tx)
        assert out["reason"].startswith("sponsor_http_503")

    @respx.mock
    async def test_relay_accepted_then_aborted(self, sponsor_on):
        tx = _sponsored_tx()
        respx.post(f"{VELUMX}/broadcast").mock(
            return_value=httpx.Response(200, json={"txid": RELAYED}))
        _hiro_tx(RELAYED, "abort_by_post_condition")
        out = await stacks_pay.settle_stacks_payment(
            tx, txid_of(tx), payment_id=PAYMENT_ID, sponsored=True, sender="ST1", nonce=4)
        assert out["state"] == "rejected" and out["txid"] == RELAYED

    async def test_replay_of_payer_bytes_dies_before_relay(self, sponsor_on):
        tx = _sponsored_tx()
        stacks_pay._remember_txid(txid_of(tx))
        out = await stacks_pay.settle_stacks_payment(
            tx, txid_of(tx), payment_id=PAYMENT_ID, sponsored=True, sender="ST1", nonce=4)
        assert out["reason"] == "replay_attack"


class TestHelpers:
    def test_same_payment_ignores_only_the_sponsor_condition(self):
        tx = _sponsored_tx()
        assert stacks_pay.same_payment(tx, _as_relayed(tx))
        assert stacks_pay.same_payment(tx, tx)

    def test_same_payment_refuses_any_other_difference(self):
        tx = _sponsored_tx()
        relayed = bytearray(_as_relayed(tx))
        for i in (10, stacks_pay._ORIGIN_END - 1, stacks_pay._SPONSOR_END, len(tx) - 1):
            changed = bytearray(relayed)
            changed[i] ^= 0x01
            assert not stacks_pay.same_payment(tx, bytes(changed)), i
        assert not stacks_pay.same_payment(tx, bytes(relayed) + b"\x00")
        assert not stacks_pay.same_payment(tx, _as_relayed(_sponsored_tx(nonce=5)))
        assert not stacks_pay.same_payment(tx, b"")

    def test_is_sponsored(self):
        assert stacks_pay.is_sponsored(_sponsored_tx())
        kp = StacksKeypair.from_secret(PAYER_KEY)
        plain = sign_transaction(build_sbtc_transfer(
            sender=kp, recipient=GATEWAY_ADDR, amount_sats=10, payment_id=PAYMENT_ID,
            nonce=1, fee_microstx=500, network="testnet"), kp)
        assert not stacks_pay.is_sponsored(plain)

    @respx.mock
    async def test_find_relayed_tx_falls_through_to_confirmed(self):
        sender = "ST1SENDER"
        respx.get(f"{HIRO}/extended/v1/address/{sender}/mempool?limit=50").mock(
            return_value=httpx.Response(200, json={"results": []}))
        respx.get(f"{HIRO}/extended/v1/address/{sender}/transactions?limit=50").mock(
            return_value=httpx.Response(200, json={"results": [
                {"tx": {"tx_id": "0x" + RELAYED, "nonce": 3, "sender_address": sender}}]}))
        assert await stacks_sponsor.find_relayed_tx(HIRO, sender, 3) == RELAYED
        assert await stacks_sponsor.find_relayed_tx(HIRO, sender, 9) is None
