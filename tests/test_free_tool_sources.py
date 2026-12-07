"""Free tools against their upstreams: news feeds, Jina, the CoinGecko price helper."""
import httpx
import pytest
import respx

from gateway.services import tools_runtime as tr

CG = "https://api.coingecko.com/api/v3/simple/price"
FEED = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Bitcoin ETF inflows hit a record</title><link>https://ct.example/a</link>
<pubDate>Mon, 07 Dec 2026 09:00:00 +0000</pubDate><description><![CDATA[<p>Funds took in <b>$1B</b>.</p>]]></description></item>
<item><title>Solana validators ship an upgrade</title><link>https://ct.example/b</link>
<pubDate>Mon, 07 Dec 2026 10:00:00 +0000</pubDate><description>Network news</description></item>
<item><title>No link here</title></item>
</channel></rss>"""


@pytest.fixture(autouse=True)
def _fresh_price_cache():
    tr._CG_PRICE_CACHE.clear()
    yield
    tr._CG_PRICE_CACHE.clear()


async def _call(fetch, params):
    async with httpx.AsyncClient() as client:
        return await fetch(client, params)


class TestCryptoNews:
    @respx.mock
    async def test_headlines_are_filtered_to_the_tokens_named(self):
        respx.get("https://cointelegraph.com/rss").mock(return_value=httpx.Response(200, text=FEED))
        respx.get("https://decrypt.co/feed").mock(return_value=httpx.Response(503))
        out = await _call(tr._fetch_crypto_news, {"currencies": "BTC"})
        assert out["matched"] is True and out["count"] == 1
        h = out["headlines"][0]
        assert h["title"].startswith("Bitcoin ETF") and h["source"] == "cointelegraph"
        assert h["published_at"] == "2026-12-07T09:00:00Z"
        assert h["summary"] == "Funds took in $1B ."

    @respx.mock
    async def test_no_match_returns_the_latest_and_says_so(self):
        respx.get("https://cointelegraph.com/rss").mock(return_value=httpx.Response(200, text=FEED))
        respx.get("https://decrypt.co/feed").mock(return_value=httpx.Response(200, text="not xml"))
        out = await _call(tr._fetch_crypto_news, {"currencies": "DOGE"})
        assert out["matched"] is False
        assert [h["url"] for h in out["headlines"]] == ["https://ct.example/b", "https://ct.example/a"]

    @respx.mock
    async def test_every_feed_down_is_an_error(self):
        respx.get("https://cointelegraph.com/rss").mock(return_value=httpx.Response(403))
        respx.get("https://decrypt.co/feed").mock(side_effect=httpx.ConnectError("x"))
        assert "error" in await _call(tr._fetch_crypto_news, {})

    def test_a_feed_declaring_entities_is_not_parsed(self):
        assert tr._parse_feed('<!DOCTYPE x [<!ENTITY a "b">]><rss/>', "s") == []


class TestJina:
    async def test_web_search_without_a_key_says_so_and_calls_nothing(self, monkeypatch):
        monkeypatch.setattr(tr.settings, "JINA_API_KEY", "")
        with respx.mock:
            out = await _call(tr._fetch_web_search, {"query": "x402"})
        assert "not available" in out["error"]

    @respx.mock
    async def test_web_search_sends_the_key(self, monkeypatch):
        monkeypatch.setattr(tr.settings, "JINA_API_KEY", "jina_test")
        route = respx.get("https://s.jina.ai/x402").mock(return_value=httpx.Response(
            200, json={"data": [{"url": "https://a.example", "title": "A", "content": "c"}]}))
        out = await _call(tr._fetch_web_search, {"query": "x402"})
        assert out["count"] == 1
        assert route.calls[0].request.headers["authorization"] == "Bearer jina_test"

    @respx.mock
    async def test_url_reader_names_a_refused_url(self, monkeypatch):
        monkeypatch.setattr(tr.settings, "JINA_API_KEY", "")
        route = respx.get("https://r.jina.ai/https://example.com").mock(return_value=httpx.Response(403))
        out = await _call(tr._fetch_url_reader, {"url": "https://example.com"})
        assert "could not fetch this URL" in out["error"]
        assert "authorization" not in route.calls[0].request.headers


class TestCoinGeckoPrice:
    @respx.mock
    async def test_one_429_is_retried(self, monkeypatch):
        async def _no_sleep(_):
            return None
        monkeypatch.setattr(tr.asyncio, "sleep", _no_sleep)
        route = respx.get(CG).mock(side_effect=[
            httpx.Response(429), httpx.Response(200, json={"bitcoin": {"usd": 48000}})])
        out = await _call(tr._fetch_token_price, {"symbol": "BTC"})
        assert out["price_usd"] == 48000 and route.call_count == 2

    @respx.mock
    async def test_a_fresh_answer_is_reused_and_a_stale_one_covers_a_refusal(self, monkeypatch):
        async def _no_sleep(_):
            return None
        monkeypatch.setattr(tr.asyncio, "sleep", _no_sleep)
        clock = [1000.0]
        monkeypatch.setattr(tr.time, "monotonic", lambda: clock[0])
        route = respx.get(CG).mock(side_effect=[
            httpx.Response(200, json={"bitcoin": {"usd": 1}}),
            httpx.Response(429), httpx.Response(429),
            httpx.Response(429), httpx.Response(429)])
        async with httpx.AsyncClient() as c:
            assert (await tr._cg_simple_price(c, "bitcoin"))["bitcoin"]["usd"] == 1
            assert (await tr._cg_simple_price(c, "bitcoin"))["bitcoin"]["usd"] == 1
            assert route.call_count == 1
            clock[0] += 120                       # past fresh, within stale
            assert (await tr._cg_simple_price(c, "bitcoin"))["bitcoin"]["usd"] == 1
            clock[0] += 3600                      # too old to serve
            with pytest.raises(httpx.HTTPStatusError):
                await tr._cg_simple_price(c, "bitcoin")

    @respx.mock
    async def test_whale_activity_without_a_price_refuses_to_list(self, monkeypatch):
        async def _no_sleep(_):
            return None
        monkeypatch.setattr(tr.asyncio, "sleep", _no_sleep)
        monkeypatch.setattr(tr.settings, "ETHERSCAN_API_KEY", "k")
        respx.get(CG).mock(return_value=httpx.Response(429))
        etherscan = respx.get("https://api.etherscan.io/v2/api").mock(return_value=httpx.Response(200, json={"result": []}))
        out = await _call(tr._fetch_whale_activity, {"token": "ETH"})
        assert "min_usd filter" in out["error"] and not etherscan.called
