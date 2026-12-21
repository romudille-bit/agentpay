"""Startup warm-up of the in-memory replay stores from Supabase."""
import httpx
import pytest
import respx

SB = "https://sb.test.invalid"


@pytest.fixture
def stores(monkeypatch):
    import gateway.main as main
    import gateway.base as base_mod
    import gateway.stacks as stacks_mod
    import gateway.x402 as x402_mod
    monkeypatch.setattr(main.settings, "SUPABASE_URL", SB)
    for store in (base_mod._used_base_tx_hashes, stacks_mod._used_stacks_txids,
                  x402_mod._completed_payments, x402_mod._pending_challenges):
        store.clear()
    yield main, base_mod, stacks_mod, x402_mod
    for store in (base_mod._used_base_tx_hashes, stacks_mod._used_stacks_txids,
                  x402_mod._completed_payments, x402_mod._pending_challenges):
        store.clear()


@respx.mock
async def test_each_rail_lands_in_its_own_store_and_challenges_load(stores, caplog):
    main, base_mod, stacks_mod, x402_mod = stores
    respx.get(f"{SB}/rest/v1/replay_payment_ids").mock(
        return_value=httpx.Response(200, json=[{"payment_id": "pid-1"}]))
    respx.get(f"{SB}/rest/v1/replay_tx_hashes").mock(return_value=httpx.Response(200, json=[
        {"tx_hash": "0xbase1", "network": "base-mainnet"},
        {"tx_hash": "stx1", "network": "stacks-mainnet"},
        {"tx_hash": "stellar1", "network": "stellar-mainnet"},
    ]))
    challenges = respx.get(f"{SB}/rest/v1/pending_challenges").mock(
        return_value=httpx.Response(200, json=[]))
    with caplog.at_level("WARNING"):
        await main._hydrate_replay_state_from_supabase()
    assert "0xbase1" in base_mod._used_base_tx_hashes
    assert "stx1" in stacks_mod._used_stacks_txids
    assert "stellar1" in x402_mod._completed_payments
    assert "pid-1" in x402_mod._completed_payments
    assert "stx1" not in x402_mod._completed_payments
    # A Base row used to raise here, which skipped the challenges below it.
    assert challenges.called
    assert not [r for r in caplog.records if "hydrat" in r.getMessage().lower()]
