"""
test_market_snapshot.py — the S&P 500 daily change in market_snapshot.

Yahoo's chart endpoint is replayed through httpx.MockTransport. The fixture is
the real ^GSPC response shape from 2026-11-20, when the tool reported -8.61%
for a session that fell 3.70%: it was dividing by meta.chartPreviousClose, the
close before the whole 5-day range.
"""
import httpx
import pytest

from gateway.services import tools_runtime as tr

CLOSES = [7416.59, 7340.53, 7323.63, 7175.83, 6910.39]


def _chart(closes, price=6910.39, chart_prev=7561.67):
    return {"meta": {"regularMarketPrice": price, "chartPreviousClose": chart_prev},
            "timestamp": list(range(len(closes))),
            "indicators": {"quote": [{"close": closes}]}}


def test_change_is_one_session_not_the_whole_range():
    q = tr._yahoo_daily_quote(_chart(CLOSES))
    assert q == {"price": 6910.39, "change_pct": -3.7}


def test_latest_bar_without_a_close_compares_to_last_completed_session():
    q = tr._yahoo_daily_quote(_chart(CLOSES[:-1] + [None], price=7200.0))
    assert q["change_pct"] == round((7200.0 - 7175.83) / 7175.83 * 100, 2)


def test_gaps_inside_the_range_are_skipped():
    q = tr._yahoo_daily_quote(_chart([7323.63, None, 7175.83, 6910.39]))
    assert q["change_pct"] == -3.7


def test_single_bar_falls_back_to_previous_close_or_none():
    assert tr._yahoo_daily_quote(_chart([6910.39]))["change_pct"] is None
    one = _chart([6910.39])
    one["meta"]["previousClose"] = 7175.83
    assert tr._yahoo_daily_quote(one)["change_pct"] == -3.7


def test_empty_result_degrades_to_nulls():
    assert tr._yahoo_daily_quote({}) == {"price": None, "change_pct": None}


@pytest.mark.asyncio
async def test_market_snapshot_reports_the_daily_change():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "query1.finance.yahoo.com":
            return httpx.Response(200, json={"chart": {"result": [_chart(CLOSES)]}})
        return httpx.Response(503, text="down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await tr._fetch_market_snapshot(client)

    assert out["sp500_price"] == 6910.39
    assert out["sp500_change_pct"] == -3.7
    assert out["btc_price_usd"] is None      # CoinGecko down: degrades, no raise
