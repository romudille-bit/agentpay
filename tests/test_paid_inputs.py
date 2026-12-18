"""
test_paid_inputs.py — a paid call states its required inputs before it settles.

A paid call with an empty body used to settle and run on silent defaults. It
now gets a 400 naming what is missing, with the defaults ready to resend, and
no settle step runs. An unpaid call still gets the 402 challenge.
"""
import base64
import json

import pytest
from fastapi.responses import JSONResponse

from gateway.services import paid_inputs
from registry.registry import _TOOLS


def _sig(network: str) -> str:
    return base64.b64encode(json.dumps(
        {"x402Version": 2, "accepted": {"network": network}, "network": network,
         "payload": {}}).encode()).decode()


# One PAYMENT-SIGNATURE per rail that settles from a signed payload.
SIGNED_RAILS = {"base": _sig("eip155:8453"), "stacks": _sig("stacks:1"),
                "stellar-standard": _sig("stellar:pubnet")}
CLASSIC = {"X-Payment": "tx_hash=deadbeef,from=GABC,id=pay_x"}
SETTLERS = ("_settle_base_path", "_settle_stacks_path",
            "_settle_stellar_standard_path", "_settle_stellar")


@pytest.fixture
def no_settle(monkeypatch):
    """Any settle step fails the test."""
    import gateway.routes.tools as rt

    async def _boom(*a, **kw):
        raise AssertionError("a settle step ran")
    for name in SETTLERS:
        monkeypatch.setattr(rt, name, _boom)


@pytest.fixture
def settle_reached(monkeypatch):
    """Every settle step answers 418, so reaching one is visible."""
    import gateway.routes.tools as rt

    async def _teapot(*a, **kw):
        return JSONResponse(status_code=418, content={"settle": "reached"})
    for name in SETTLERS:
        monkeypatch.setattr(rt, name, _teapot)


class TestRules:
    def test_missing_and_alias(self):
        assert paid_inputs.missing("pre_trade_check", {}) == ["symbol"]
        assert paid_inputs.missing("pre_trade_check", {"symbol": "  "}) == ["symbol"]
        assert paid_inputs.missing("pre_trade_check", {"asset": "SOL"}) == []
        assert paid_inputs.missing("verified_route", None) == ["need"]
        assert paid_inputs.missing("session_create", {"max_spend": "0.05"}) == []

    def test_tools_without_a_rule_are_never_refused(self):
        assert paid_inputs.missing("funding_spread", {}) == []
        assert paid_inputs.refusal("sbtc_peg", {}) is None

    def test_suggestion_keeps_what_the_caller_sent(self):
        got = paid_inputs.suggested("pre_trade_check", {"side": "short", "size_usd": 500})
        assert got == {"symbol": "ETH", "side": "short", "size_usd": 500}

    def test_session_create_cap_is_optional_with_a_stated_default(self):
        assert _TOOLS["session_create"].parameters["required"] == []
        assert paid_inputs.missing("session_create", {}) == []
        assert paid_inputs.refusal("session_create", {}) is None
        assert paid_inputs.hint("session_create", {})["default_parameters"] == {
            "max_spend": paid_inputs.DEFAULT_SESSION_CAP}


class TestPaidToolCalls:
    @pytest.mark.parametrize("rail", SIGNED_RAILS)
    @pytest.mark.parametrize("tool,gap", [("pre_trade_check", "symbol"),
                                          ("verified_route", "need")])
    def test_empty_paid_call_is_refused_before_any_settle(self, client, no_settle,
                                                          rail, tool, gap):
        r = client.post(f"/tools/{tool}/call",
                        headers={"PAYMENT-SIGNATURE": SIGNED_RAILS[rail]})
        assert r.status_code == 400, r.text
        body = r.json()
        assert body["error"] == "missing_required_parameters"
        assert body["missing"] == [gap] and body["charged"] is False
        # Signing clients release their nonce and booked spend on "rejected".
        assert body["payment_status"] == "rejected"
        assert gap in body["suggested_parameters"]

    @pytest.mark.parametrize("rail", SIGNED_RAILS)
    def test_resending_with_the_suggestion_reaches_settle(self, client, monkeypatch, rail):
        headers = {"PAYMENT-SIGNATURE": SIGNED_RAILS[rail]}
        import gateway.routes.tools as rt

        async def _boom(*a, **kw):
            raise AssertionError("a settle step ran")
        for name in SETTLERS:
            monkeypatch.setattr(rt, name, _boom)
        refused = client.post("/tools/pre_trade_check/call", headers=headers).json()

        async def _teapot(*a, **kw):
            return JSONResponse(status_code=418, content={"settle": "reached"})
        for name in SETTLERS:
            monkeypatch.setattr(rt, name, _teapot)
        r = client.post("/tools/pre_trade_check/call", headers=headers,
                        json={"parameters": refused["suggested_parameters"]})
        assert r.status_code == 418, r.text

    def test_asset_alias_is_accepted(self, client, settle_reached):
        r = client.post("/tools/pre_trade_check/call", json={"asset": "SOL"},
                        headers={"PAYMENT-SIGNATURE": SIGNED_RAILS["base"]})
        assert r.status_code == 418, r.text

    def test_classic_stellar_has_already_paid_so_it_is_not_refused(self, client,
                                                                   settle_reached):
        r = client.post("/tools/pre_trade_check/call", headers=CLASSIC)
        assert r.status_code == 418, r.text

    def test_paid_tools_without_a_rule_are_unchanged(self, client, settle_reached):
        r = client.post("/tools/funding_spread/call",
                        headers={"PAYMENT-SIGNATURE": SIGNED_RAILS["base"]})
        assert r.status_code == 418, r.text

    def test_free_tools_are_unchanged(self, client):
        r = client.post("/tools/token_price/call",
                        headers={"PAYMENT-SIGNATURE": SIGNED_RAILS["base"]})
        assert r.json().get("error") != "missing_required_parameters"


class TestUnpaidStillGetsThe402:
    @pytest.mark.parametrize("path,key", [
        ("/tools/pre_trade_check/call", "symbol"),
        ("/tools/verified_route/call", "need")])
    def test_bare_post_is_a_402_that_carries_the_suggestion(self, client, path, key):
        r = client.post(path)
        assert r.status_code == 402, r.text
        body = r.json()
        assert body["required_parameters"] == [key]
        assert body["missing_parameters"] == [key]
        assert key in body["suggested_parameters"]

    def test_complete_unpaid_call_has_nothing_missing(self, client):
        r = client.post("/tools/pre_trade_check/call", json={"symbol": "SOL"})
        assert r.status_code == 402
        assert "missing_parameters" not in r.json()

    def test_session_402_states_the_default_cap_and_requires_nothing(self, client):
        body = client.post("/v1/session/create").json()
        assert body["required_parameters"] == []
        assert "missing_parameters" not in body
        assert body["default_parameters"] == {"max_spend": "0.10"}

    def test_free_tool_402_has_no_suggestion(self, client):
        assert "required_parameters" not in client.post("/tools/token_price/call").json()


class TestSessionCreate:
    PATH = "/v1/session/create"

    @pytest.mark.parametrize("rail", SIGNED_RAILS)
    def test_no_cap_goes_on_to_settlement(self, client, rail):
        r = client.post(self.PATH, json={"label": "x"},
                        headers={"PAYMENT-SIGNATURE": SIGNED_RAILS[rail]})
        assert r.json().get("error") != "missing_required_parameters", r.text

    @pytest.mark.parametrize("rail", SIGNED_RAILS)
    def test_no_cap_through_the_tools_route_goes_on_to_settlement(self, client, rail):
        r = client.post("/tools/session_create/call",
                        headers={"PAYMENT-SIGNATURE": SIGNED_RAILS[rail]})
        assert r.json().get("error") != "missing_required_parameters", r.text

    def test_with_a_cap_it_goes_on_to_settlement(self, client):
        r = client.post(self.PATH, json={"max_spend": "0.10"},
                        headers={"PAYMENT-SIGNATURE": SIGNED_RAILS["base"]})
        assert r.json().get("error") != "missing_required_parameters"

    def test_classic_stellar_keeps_the_default_cap(self, client):
        r = client.post(self.PATH, headers=CLASSIC)
        assert r.json().get("error") != "missing_required_parameters"


class TestRefusedCallsAreLogged:
    """A priced call refused before settle leaves a rejected row, but only
    when its header parses as a payment."""

    @pytest.fixture
    def rows(self, monkeypatch):
        import gateway.routes.tools as rt
        seen = []

        async def _insert(**kw):
            seen.append(kw)
        monkeypatch.setattr(rt, "sb_enabled", lambda: True)
        monkeypatch.setattr(rt, "insert_pending_payment_log", _insert)
        return seen

    def test_missing_inputs_with_a_real_payment_is_logged(self, client, rows, no_settle):
        r = client.post("/tools/pre_trade_check/call",
                        headers={"PAYMENT-SIGNATURE": SIGNED_RAILS["base"],
                                 "User-Agent": "buyer/1.0"})
        assert r.status_code == 400
        assert len(rows) == 1
        row = rows[0]
        assert row["state"] == "rejected"
        assert row["tool_name"] == "pre_trade_check"
        assert row["network"] == "eip155:8453"
        assert row["error_reason"] == "refused_before_settle: missing_required_parameters"
        assert row["user_agent"] == "buyer/1.0"
        assert row["payment_id"].startswith("refused-")

    def test_invalid_parameters_with_a_real_payment_is_logged(self, client, rows, no_settle):
        r = client.post("/tools/pre_trade_check/call",
                        json={"parameters": {"symbol": "ETH", "size_usd": "lots"}},
                        headers={"PAYMENT-SIGNATURE": SIGNED_RAILS["base"]})
        assert r.status_code == 400, r.text
        assert [x["error_reason"] for x in rows] == [
            "refused_before_settle: invalid_parameters"]

    @pytest.mark.parametrize("header", [
        "not-base64-json",
        base64.b64encode(b'"just a string"').decode(),
        base64.b64encode(json.dumps({"x402Version": 2}).encode()).decode(),
    ])
    def test_a_header_that_is_not_a_payment_leaves_no_row(self, client, rows, header):
        r = client.post("/tools/pre_trade_check/call",
                        headers={"PAYMENT-SIGNATURE": header})
        assert r.status_code == 400
        assert rows == []

    def test_free_tool_refusal_leaves_no_row(self, client, rows):
        client.post("/tools/token_price/call",
                    json={"parameters": {"symbol": ["x"]}},
                    headers={"PAYMENT-SIGNATURE": SIGNED_RAILS["base"]})
        assert rows == []
