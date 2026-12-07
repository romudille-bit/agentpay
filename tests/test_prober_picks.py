"""The prober's verified_route picks: ledger reader, pick queue, bought picks."""
import json
import pathlib
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.prober import probe, run
from gateway.routes import prober as prober_routes
from gateway.services import route_picks, tools_runtime

LEDGER = json.loads((pathlib.Path(__file__).parent / "fixtures" / "ledger_sample.json").read_text())
REC = {"name": "Exa", "url": "https://exa.x/search", "pay_to": "0xABC", "price_usd": "0.007",
       "network": "eip155:8453", "input_spec": {"method": "POST"}, "output_keys": ["results"],
       "ready_to_pay": {"accepts": {"scheme": "exact"}}, "quality": 2930}


class TestLedgerReader:
    def test_reads_picks_from_a_real_ledger_body(self):
        """The time and the pick sit under run.reasoning in the live ledger."""
        recs = run.recommendations_from_ledger(LEDGER, datetime(2026, 12, 1, tzinfo=timezone.utc))
        assert [r["url"] for r in recs] == ["https://news.apitoll.cloud/v1/cointelegraph/news"]
        rec = recs[0]
        assert rec["price_usd"] == Decimal("0.001")
        assert rec["accepts"]["scheme"] == "exact"
        assert rec["input_spec"]["method"] == "GET" and "articles" in rec["output_keys"]

    def test_cutoff_and_runs_without_reasoning(self):
        everything = run.recommendations_from_ledger(LEDGER, datetime(2026, 1, 1, tzinfo=timezone.utc))
        assert len(everything) == 2          # the two cron runs; paid-only runs carry no pick
        assert run.recommendations_from_ledger({"runs": [None, {}, {"reasoning": "x"}]},
                                               datetime(2026, 1, 1, tzinfo=timezone.utc)) == []


class TestPickSources:
    def test_bought_picks_carry_their_need_and_stop_at_the_cap(self):
        class Result:
            def __init__(self, data): self.data = data

        class Session:
            def __init__(self): self.calls = []
            def would_exceed(self, price): return len(self.calls) >= 3
            def call(self, tool, params):
                self.calls.append((tool, params))
                if params["need"] == "news":
                    return Result({"verdict": "no_confident_pick", "recommendation": None})
                if params["need"] == "boom":
                    raise RuntimeError("settle failed")
                return Result({"recommendation": {**REC, "url": f"https://x/{params['need']}"}})

        s = Session()
        picks = run.buy_picks(s, ["web search", "news", "boom", "never reached"], Decimal("0.05"))
        assert [(p["need"], p["url"]) for p in picks] == [("web search", "https://x/web search")]
        assert len(s.calls) == 3 and s.calls[0] == ("verified_route", {"need": "web search", "budget_usd": 0.05})

    def test_queued_picks_drop_the_buyers_need(self, monkeypatch):
        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"picks": [
                {"url": "https://exa.x/search", "need": "a buyer's own words", "name": "Exa",
                 "pay_to": "0xABC", "price_usd": "0.007", "accepts": {"scheme": "exact"}}, {"need": "no url"}]}).encode()
        seen = {}

        def _open(req, timeout=0):
            seen["secret"] = req.get_header("X-flagship-secret")
            return Resp()
        monkeypatch.setenv("FLAGSHIP_INGEST_SECRET", "s3")
        monkeypatch.setattr(run.urllib.request, "urlopen", _open)
        picks = run.queued_picks()
        assert seen["secret"] == "s3"
        assert len(picks) == 1 and "need" not in picks[0] and picks[0]["pay_to"] == "0xabc"

    def test_no_secret_no_queue_call(self, monkeypatch):
        monkeypatch.delenv("FLAGSHIP_INGEST_SECRET", raising=False)
        monkeypatch.setattr(run.urllib.request, "urlopen", lambda *a, **k: 1 / 0)
        assert run.queued_picks() == []

    def test_pick_needs_env(self, monkeypatch):
        monkeypatch.delenv("PROBER_PICK_NEEDS", raising=False)
        assert "ai inference" in run._pick_needs_from_env()
        monkeypatch.setenv("PROBER_PICK_NEEDS", "none")
        assert run._pick_needs_from_env() == []
        monkeypatch.setenv("PROBER_PICK_NEEDS", "a, b")
        assert run._pick_needs_from_env() == ["a", "b"]


class TestSelection:
    def test_confirmed_picks_are_left_out(self):
        picks = [{"url": "https://done.x"}, {"url": "https://once.x"}, {"url": "https://bad.x"}, {"url": "https://new.x"}]
        scores = [{"resource_url": "https://done.x", "confidence": "confirmed", "flags": []},
                  {"resource_url": "https://once.x", "confidence": "provisional", "flags": []},
                  {"resource_url": "https://bad.x", "confidence": "confirmed", "flags": ["took_payment_no_delivery"]}]
        assert [c["url"] for c in probe.unconfirmed_picks(picks, scores)] == \
            ["https://once.x", "https://bad.x", "https://new.x"]

    def test_a_bought_pick_keeps_its_need_a_queued_one_is_recently_recommended(self):
        bought = run.pick_candidate(REC, need="web search")
        queued = run.pick_candidate({**REC, "url": "https://other.x/a", "pay_to": "0xdef"})
        sel = probe.select_candidates({}, [bought, queued])
        assert [c["need"] for c in sel["t1"]] == ["web search", "recently recommended"]
        assert sel["t1"][0]["input_spec"] == {"method": "POST"}


class TestGatewayQueue:
    @pytest.fixture(autouse=True)
    def _clean(self):
        route_picks._pending.clear()
        yield
        route_picks._pending.clear()

    def test_remember_keeps_the_call_shape_and_no_ranking_detail(self):
        assert route_picks.remember("web search", REC) is True
        assert route_picks.remember("x", None) is False and route_picks.remember("x", {"name": "no url"}) is False
        row = route_picks.pending()[0]
        assert row["need"] == "web search" and row["url"] == REC["url"]
        assert row["pick"]["accepts"] == {"scheme": "exact"} and "quality" not in row["pick"]

    async def test_flush_inserts_once_and_puts_rows_back_on_failure(self, monkeypatch):
        sent = []

        async def _insert(rows):
            sent.append(rows)
            return len(sent) > 1
        monkeypatch.setattr(route_picks.sb, "sb_enabled", lambda: True)
        monkeypatch.setattr(route_picks.sb, "insert_route_picks", _insert)
        route_picks.remember("n", REC)
        assert await route_picks.flush() == 0 and len(route_picks.pending()) == 1
        assert await route_picks.flush() == 1 and route_picks.pending() == []

    async def test_recent_merges_held_and_stored_one_per_url(self, monkeypatch):
        async def _stored(days):
            return [{"url": REC["url"], "need": "old", "created_at": "t0", "pick": {"name": "stale"}},
                    {"url": "https://b.x", "need": "n2", "created_at": "t1", "pick": {"name": "B"}}]
        monkeypatch.setattr(route_picks.sb, "fetch_route_picks", _stored)
        route_picks.remember("web search", REC)
        got = await route_picks.recent()
        assert [(p["url"], p["name"]) for p in got] == [(REC["url"], "Exa"), ("https://b.x", "B")]

    def test_picks_endpoint_is_gated(self, monkeypatch):
        app = FastAPI()
        app.include_router(prober_routes.router)
        client = TestClient(app)
        monkeypatch.setattr(prober_routes.settings, "FLAGSHIP_INGEST_SECRET", "")
        assert client.get("/v1/prober/picks").status_code == 404
        monkeypatch.setattr(prober_routes.settings, "FLAGSHIP_INGEST_SECRET", "s3")
        assert client.get("/v1/prober/picks").status_code == 401
        assert client.get("/v1/prober/picks", headers={"X-Flagship-Secret": "nope"}).status_code == 401

        async def _stored(days):
            return []
        monkeypatch.setattr(route_picks.sb, "fetch_route_picks", _stored)
        route_picks.remember("web search", REC)
        r = client.get("/v1/prober/picks", headers={"X-Flagship-Secret": "s3"})
        assert r.status_code == 200 and r.json()["picks"][0]["url"] == REC["url"]

    async def test_a_paid_verified_route_call_queues_its_pick(self, monkeypatch):
        from gateway import radar
        from gateway.services import supabase

        async def _sweep(client, queries):
            return [{"resources": []}]

        async def _none():
            return {}
        monkeypatch.setattr(tools_runtime, "_sweep_bazaar", _sweep)
        monkeypatch.setattr(tools_runtime.settings, "BAZAAR_CATALOG_CACHE", False)
        monkeypatch.setattr(supabase, "fetch_service_scores", _none)
        monkeypatch.setattr(supabase, "fetch_provider_depth", _none)
        monkeypatch.setattr(radar, "verified_route_from_payloads",
                            lambda *a, **k: {"recommendation": REC, "survivors": []})
        await tools_runtime._fetch_verified_route(None, {"need": "web search"})
        assert [r["url"] for r in route_picks.pending()] == [REC["url"]]
