"""
tests/test_verified_route.py — pure-function tests for the paid trust oracle.

No network: a synthetic Bazaar payload (plus the captured live fixture, if
present) is fed through radar.verified_route_from_payloads. Asserts the
sybil-collapse, survivor count, and ready-to-pay recommendation shape.
"""

import json
import pathlib
from decimal import Decimal

import pytest

from gateway import radar


def _res(name, url, pay_to, amount="1000", payers=10, calls=50, schema=True,
         network="eip155:8453"):
    """One Bazaar resource record in discovery-payload shape."""
    return {
        "serviceName": name,
        "resource": {"url": url},
        "accepts": [{
            "scheme": "exact", "network": network, "amount": amount,
            "payTo": pay_to, "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            "outputSchema": {"type": "object"} if schema else {},
        }],
        "quality": {"l30DaysUniquePayers": payers, "l30DaysTotalCalls": calls},
        "tags": [],
    }


# A factory wallet stamping 5 fake-distinct listings (≥ SYBIL_COLLAPSE_MIN) + 2
# independent real tools. (A 3–4 listing cluster would NOT collapse by design.)
FACTORY_WALLET = "0xfac0000000000000000000000000000000000000"
SYNTHETIC = {"resources": [
    _res("Fake A", "https://f.x/a", FACTORY_WALLET, payers=1, calls=2),
    _res("Fake B", "https://f.x/b", FACTORY_WALLET, payers=1, calls=1),
    _res("Fake C", "https://f.x/c", FACTORY_WALLET, payers=0, calls=0),
    _res("Fake D", "https://f.x/d", FACTORY_WALLET, payers=2, calls=3),
    _res("Fake E", "https://f.x/e", FACTORY_WALLET, payers=1, calls=4),
    _res("Real Otto", "https://otto.x/dex", "0x0e84ddedaae6a7000000000000000000000000",
         amount="1000", payers=200, calls=3246),
    _res("Real Exa", "https://exa.x/search", "0x52e29e0d2aa49b000000000000000000000000",
         amount="7000", payers=96, calls=1986),
]}


def test_collapses_factory_to_single_entry():
    out = radar.verified_route_from_payloads([SYNTHETIC], "data", Decimal("1"))
    cat = out["catalog"]
    # 7 listings scanned; the 5-listing factory collapses to 1 → 3 real providers.
    assert cat["scanned"] == 7
    assert cat["real_providers"] == 3
    assert cat["sybil_collapsed"] == 4            # 5 listings - 1 representative
    assert cat["biggest_factory"]["pay_to"] == FACTORY_WALLET
    assert cat["biggest_factory"]["listings"] == 5


def test_legit_multiproduct_provider_not_collapsed_by_usage():
    """A wallet with many PROVEN endpoints (real payers) keeps ALL of them and is
    not flagged a factory — decide on usage, not endpoint count (the CMC case)."""
    legit = {"resources": [
        _res(f"Multi {i}", f"https://m.x/{i}", "0xmulti0000000000000000000000000000000bbbb",
             payers=50 + i, calls=500 + i) for i in range(6)
    ]}
    out = radar.verified_route_from_payloads([legit], "data", Decimal("1"))
    assert out["catalog"]["sybil_collapsed"] == 0
    assert out["catalog"]["real_providers"] == 6
    assert out["catalog"]["biggest_factory"] is None
    assert all("factory" not in s["flags"] for s in out["survivors"])


def test_trusted_provider_never_collapsed_even_if_unproven():
    """A known-trusted wallet (CMC) keeps every endpoint even with an unproven
    tail — brand allowlist overrides the usage gate for reputable providers."""
    cmc_payto = next(iter(radar.KNOWN_TRUSTED))
    cmc = {"resources": [
        _res(f"CMC {i}", f"https://pro-api.coinmarketcap.com/x402/{i}", cmc_payto,
             payers=1, calls=1) for i in range(6)   # brand-new, unproven, but trusted
    ]}
    out = radar.verified_route_from_payloads([cmc], "crypto data", Decimal("1"))
    assert out["catalog"]["sybil_collapsed"] == 0
    assert out["catalog"]["real_providers"] == 6
    assert all("factory" not in s["flags"] for s in out["survivors"])


def test_small_cluster_not_collapsed():
    """A 4-listing wallet (below the ≥5 threshold) must stay fully visible."""
    four = {"resources": [
        _res("Quad 1", "https://q.x/1", "0xquad00000000000000000000000000000000aaaa", payers=5, calls=20),
        _res("Quad 2", "https://q.x/2", "0xquad00000000000000000000000000000000aaaa", payers=4, calls=15),
        _res("Quad 3", "https://q.x/3", "0xquad00000000000000000000000000000000aaaa", payers=3, calls=10),
        _res("Quad 4", "https://q.x/4", "0xquad00000000000000000000000000000000aaaa", payers=2, calls=8),
    ]}
    out = radar.verified_route_from_payloads([four], "data", Decimal("1"))
    assert out["catalog"]["sybil_collapsed"] == 0
    assert out["catalog"]["real_providers"] == 4
    assert out["catalog"]["biggest_factory"] is None


def test_recommendation_is_most_used_and_payable():
    out = radar.verified_route_from_payloads([SYNTHETIC], "data", Decimal("1"))
    rec = out["recommendation"]
    assert rec is not None
    assert rec["name"] == "Real Otto"            # highest unique-payer usage
    assert rec["ready_to_pay"]["network"] == "eip155:8453"
    assert rec["ready_to_pay"]["url"] == "https://otto.x/dex"
    assert rec["ready_to_pay"]["accepts"]["scheme"] == "exact"


def test_budget_gate_excludes_too_expensive():
    # Exa is $0.007; a $0.005 budget must drop it, leaving Otto ($0.001).
    out = radar.verified_route_from_payloads([SYNTHETIC], "data", Decimal("0.005"))
    names = {s["name"] for s in out["survivors"]}
    assert "Real Otto" in names
    assert "Real Exa" not in names


def test_factory_representative_carries_collapsed_count():
    out = radar.verified_route_from_payloads([SYNTHETIC], "data", Decimal("1"))
    fac = next((s for s in out["survivors"] if s["pay_to"] == FACTORY_WALLET), None)
    assert fac is not None
    assert fac["collapsed_siblings"] == 4


def test_merge_resources_dedups_by_url():
    merged = radar.merge_resources([SYNTHETIC, SYNTHETIC])   # same payload twice
    cands = radar.parse_resources(merged)
    assert len({c["url"] for c in cands}) == len(cands)      # no dup urls
    assert len(cands) == 7


def test_against_live_fixture_if_present():
    """If the captured live sweep exists, the real catalog must collapse hard."""
    fx = pathlib.Path(__file__).resolve().parents[1] / "tests/fixtures/bazaar_sweep.json"
    if not fx.exists():
        return
    data = json.loads(fx.read_text())
    out = radar.verified_route_from_payloads([data], "dex liquidity", Decimal("1"))
    cat = out["catalog"]
    assert cat["scanned"] > 50
    assert cat["real_providers"] < cat["scanned"]            # collapse actually happened
    assert cat["sybil_collapsed"] > 0
    assert out["recommendation"] is not None


# ── Relevance tier ───────────────────────────────────────────────────
# Regression for the live miss: paid verified_route for "dex pair liquidity"
# recommended an EMAIL tool — the highest-usage real provider catalog-wide —
# because `need` never touched the ranking.

def test_need_relevant_provider_beats_higher_usage_irrelevant():
    """The email tool has 4x the usage; the dex tool matches the need. Dex wins."""
    payload = {"resources": [
        _res("Agent Email", "https://mail.x/mailboxes/search",
             "0xmail0000000000000000000000000000000aaaa", payers=873, calls=881),
        _res("DexScreener Pairs", "https://dexdata.x/pairs",
             "0xdex00000000000000000000000000000000bbbb", payers=40, calls=300),
    ]}
    out = radar.verified_route_from_payloads(
        [payload], "dex pair liquidity", Decimal("1"))
    assert out["recommendation"]["name"] == "DexScreener Pairs"
    assert out["catalog"]["need_relevant"] == 1
    assert "matches_need" in out["recommendation"]
    assert "dex" in out["recommendation"]["matches_need"]
    # the email tool stays LISTED (vetting is transparent), just not on top
    assert any(s["name"] == "Agent Email" for s in out["survivors"])
    assert out["survivors"][0]["name"] == "DexScreener Pairs"
    assert "relevance_fallback" not in out


def test_more_need_concepts_covered_outranks_usage_within_tier():
    """Within the relevant tier, covering more of the buyer's concepts beats
    raw usage; usage still breaks ties at equal coverage."""
    payload = {"resources": [
        _res("Pair Prices", "https://a.x/pair-price",
             "0xaaa0000000000000000000000000000000000001", payers=500, calls=900),
        _res("Dex Pair Liquidity", "https://b.x/dex-pair-liquidity",
             "0xbbb0000000000000000000000000000000000002", payers=20, calls=100),
    ]}
    out = radar.verified_route_from_payloads(
        [payload], "dex pair liquidity", Decimal("1"))
    # b matches dex+pair+liquidity (3); a matches pair (+ pool synonym) only
    assert out["recommendation"]["name"] == "Dex Pair Liquidity"


def test_relevance_synonyms_match_domain_terms():
    """'dex pair liquidity' matches a listing that only says swap/amm/pool."""
    payload = {"resources": [
        _res("Agent Email", "https://mail.x/inbox",
             "0xmail0000000000000000000000000000000aaaa", payers=873, calls=881),
        _res("AMM Pool Stats", "https://amm.x/pools",
             "0xamm00000000000000000000000000000000cccc", payers=15, calls=60),
    ]}
    out = radar.verified_route_from_payloads(
        [payload], "dex pair liquidity", Decimal("1"))
    assert out["recommendation"]["name"] == "AMM Pool Stats"


def test_relevance_is_word_boundary_prefix_not_substring():
    """'dex' must not match 'Index Fund API' (no word-boundary prefix)."""
    payload = {"resources": [
        _res("Index Fund API", "https://index.x/funds",
             "0xidx00000000000000000000000000000000dddd", payers=300, calls=900),
        _res("Dex Aggregator", "https://agg.x/dex",
             "0xagg00000000000000000000000000000000eeee", payers=10, calls=30),
    ]}
    out = radar.verified_route_from_payloads([payload], "dex", Decimal("1"))
    assert out["recommendation"]["name"] == "Dex Aggregator"
    assert out["catalog"]["need_relevant"] == 1


def test_no_relevant_match_falls_back_catalog_wide_and_says_so():
    out = radar.verified_route_from_payloads(
        [SYNTHETIC], "quantum entanglement telemetry", Decimal("1"))
    assert out["relevance_fallback"] is True
    assert out["catalog"]["need_relevant"] == 0
    assert out["recommendation"]["name"] == "Real Otto"     # usage order preserved
    assert "none match the need" in out["vetting"]


def test_generic_need_terms_do_not_retier():
    """Stopword-only needs ('data', 'api') keep the pure usage ranking."""
    out = radar.verified_route_from_payloads([SYNTHETIC], "data api", Decimal("1"))
    assert out["recommendation"]["name"] == "Real Otto"
    assert "relevance_fallback" not in out
    assert out["catalog"]["need_relevant"] == 0


def test_no_delivery_flag_still_blocks_relevant_recommendation():
    """Relevance can't resurrect a took_payment_no_delivery service: the
    relevant-but-flagged listing is listed, the next relevant one wins."""
    payload = {"resources": [
        _res("Dex Bad", "https://bad.x/dex", "0xbad00000000000000000000000000000000f00d",
             payers=100, calls=500),
        _res("Dex Good", "https://good.x/dex", "0xgood000000000000000000000000000000f00d",
             payers=8, calls=20),
    ]}
    scores = {"https://bad.x/dex": {
        "delivery_factor": 0.25, "delivery_rate": 0.0, "paid_probes": 2,
        "flags": [radar.FLAG_NO_DELIVERY],
    }}
    out = radar.verified_route_from_payloads(
        [payload], "dex", Decimal("1"), scores=scores)
    assert out["recommendation"]["name"] == "Dex Good"
    bad = next(s for s in out["survivors"] if s["name"] == "Dex Bad")
    assert radar.FLAG_NO_DELIVERY in bad["flags"]


def test_agentpay_own_tools_rankable_never_factory_flagged():
    """AgentPay's own listings must be fairly recommendable by verified_route:
    exempt from factory misclassification (multiple tools, one wallet, modest
    payer counts) but receiving NO boost — the Prober never delivery-scores
    them, so their factor stays neutral. Pinned so future heuristic changes
    can't silently punish (or privilege) our own catalog entries."""
    GW = "0xE8B25A72dD6aeF69515452a61AD231C7DF2843b7".lower()
    def own(name, url):
        r = _res(name, url, GW, payers=5, calls=40)
        return r
    payload = {"resources": [
        own("AgentPay Session", "https://agentpay.tools/v1/session/create"),
        own("AgentPay Pre-Trade", "https://agentpay.tools/tools/pre_trade_check/call"),
        own("AgentPay Verified Route", "https://agentpay.tools/tools/verified_route/call"),
        _res("Rival", "https://rival.x/t", "0x999", payers=50, calls=400),
    ]}
    out = radar.verified_route_from_payloads([payload], "spend control",
                                             Decimal("1"))
    ours = [s for s in out["survivors"] if "agentpay.tools" in s["url"]]
    assert len(ours) == 3                                   # all listed
    assert all("factory" not in s["flags"] for s in ours)   # never misflagged
    # no self-boost: a genuinely better-used rival still wins
    assert out["recommendation"]["url"] == "https://rival.x/t"


# ── Solana in the sweep — discovery only ─────────────────────────────
# Solana listings are swept, filtered and ranked identically to Base, but the
# Prober settles on Base only: every Solana pick carries the probe-coverage
# flag, ready_to_pay passes the seller's accepts through as-is (the SDK cannot
# sign SVM — that is grant M1, deliberately not built here), and the catalog
# counts swept Solana endpoints for the grant evidence.

SOLANA_CAIP2 = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"


def _sol_res(name, url, pay_to, amount="10000", payers=20, calls=100):
    """A Solana-only Bazaar listing (SPL USDC asset, base58 payTo)."""
    return {
        "serviceName": name,
        "resource": {"url": url},
        "accepts": [{
            "scheme": "exact", "network": SOLANA_CAIP2, "amount": amount,
            "payTo": pay_to, "asset": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
            "outputSchema": {"type": "object"},
        }],
        "quality": {"l30DaysUniquePayers": payers, "l30DaysTotalCalls": calls},
        "tags": [],
    }


def test_solana_listing_swept_ranked_and_flagged():
    payload = {"resources": [
        _res("Base Tool", "https://b.x/t", "0xbase000000000000000000000000000000000001",
             payers=5, calls=20),
        _sol_res("SolTrust", "https://sol.x/deployer", "3fPw1ntfRAsTsDtNeJoEyoiTddJePWZ59oRoaRSBShRk",
                 payers=40, calls=300),
    ]}
    out = radar.verified_route_from_payloads([payload], "solana deployer trust",
                                             Decimal("1"))
    assert out["catalog"]["solana_swept"] == 1
    assert out["catalog"]["networks"][radar.normalize_network(SOLANA_CAIP2)] == 1
    sol = next(s for s in out["survivors"] if s["name"] == "SolTrust")
    assert sol["probe_coverage"] == radar.PROBE_COVERAGE_UNVERIFIED
    base = next(s for s in out["survivors"] if s["name"] == "Base Tool")
    assert "probe_coverage" not in base
    # the flag rides the recommendation too, and ready_to_pay is the seller's
    # own accepts blob, untouched
    assert out["recommendation"]["name"] == "SolTrust"
    assert out["recommendation"]["probe_coverage"] == radar.PROBE_COVERAGE_UNVERIFIED
    rtp = out["recommendation"]["ready_to_pay"]
    assert rtp["network"] == radar.normalize_network(SOLANA_CAIP2)
    assert rtp["accepts"]["asset"] == "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def test_chain_solana_filter_works_via_alias_and_caip2():
    payload = {"resources": [
        _res("Base Tool", "https://b.x/t", "0xbase000000000000000000000000000000000001"),
        _sol_res("SolTrust", "https://sol.x/deployer", "3fPw1ntfRAsTsDtNeJoEyoiTddJePWZ59oRoaRSBShRk"),
    ]}
    for chain in ("solana", "Solana", SOLANA_CAIP2):
        out = radar.verified_route_from_payloads([payload], "trust", Decimal("1"),
                                                 chain=chain)
        assert out["catalog"]["scanned"] == 1
        assert out["recommendation"]["name"] == "SolTrust"
    out = radar.verified_route_from_payloads([payload], "trust", Decimal("1"),
                                             chain="base")
    assert out["recommendation"]["name"] == "Base Tool"


def test_dual_rail_listing_is_a_solana_option_with_repointed_accepts():
    """A Base-first listing that ALSO accepts Solana (real Bazaar shape) must
    surface for chain='solana' — with ready_to_pay re-pointed to the SOLANA
    accepts entry, not the Base one."""
    dual = _res("DualRail", "https://d.x/t", "0xdual000000000000000000000000000000000001",
                amount="30000", payers=30, calls=200)
    dual["accepts"].append({
        "scheme": "exact", "network": SOLANA_CAIP2, "amount": "30000",
        "payTo": "3fPw1ntfRAsTsDtNeJoEyoiTddJePWZ59oRoaRSBShRk",
        "asset": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "outputSchema": {"type": "object"},
    })
    payload = {"resources": [dual]}
    out = radar.verified_route_from_payloads([payload], "data", Decimal("1"),
                                             chain="solana")
    assert out["catalog"]["scanned"] == 1
    assert out["catalog"]["solana_swept"] == 1
    rec = out["recommendation"]
    assert rec["name"] == "DualRail"
    assert rec["probe_coverage"] == radar.PROBE_COVERAGE_UNVERIFIED
    rtp = rec["ready_to_pay"]
    assert rtp["network"] == radar.normalize_network(SOLANA_CAIP2)
    assert rtp["accepts"]["network"] == SOLANA_CAIP2
    assert rtp["accepts"]["payTo"] == "3fPw1ntfRAsTsDtNeJoEyoiTddJePWZ59oRoaRSBShRk"
    # ...and for chain='base' the same listing stays a Base option, unflagged
    out_base = radar.verified_route_from_payloads([payload], "data", Decimal("1"),
                                                  chain="base")
    assert out_base["recommendation"]["ready_to_pay"]["network"] == "eip155:8453"
    assert "probe_coverage" not in out_base["recommendation"]


def test_solana_count_is_zero_when_none_swept():
    out = radar.verified_route_from_payloads([SYNTHETIC], "data", Decimal("1"))
    assert out["catalog"]["solana_swept"] == 0
    assert not any(k.startswith("solana") for k in out["catalog"]["networks"])


# ── typed evidence[] ──────────────────────────────────────────────────────────
from datetime import datetime, timezone  # noqa: E402

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
ALLOWED_TYPES = {"behavioral", "regulatory", "self-attested", "third-party",
                 "cryptographic", "observational", "delivery"}


def _by_metric(ev):
    return {e["metric"]: e for e in ev}


def test_pick_carries_usage_evidence_survivors_stay_lean():
    out = radar.verified_route_from_payloads([SYNTHETIC], "data", Decimal("1"), now=NOW)
    rec = out["recommendation"]
    ev = _by_metric(rec["evidence"])
    assert ev["unique_payers_30d"]["type"] == "third-party"
    assert ev["unique_payers_30d"]["value"] == rec["payers30d"]
    assert ev["calls_30d"]["observed_at"] == "2026-10-01T12:00:00Z"
    assert set(rec["evidence"][0]) >= {"type", "source", "metric", "value", "observed_at", "ref"}
    for s in out["survivors"]:
        assert all(e["type"] in ALLOWED_TYPES - {"third-party"} for e in s["evidence"])


def test_delivery_evidence_anchored_to_last_paid_check_with_page_ref():
    scores = {"https://otto.x/dex": {
        "delivery_factor": 1.0, "delivery_rate": 0.9, "paid_probes": 10,
        "latency_p50_ms": 420, "last_ok_at": "2026-09-30T08:00:00Z",
        "last_fail_at": "2026-09-20T08:00:00Z", "flags": [],
    }}
    out = radar.verified_route_from_payloads([SYNTHETIC], "data", Decimal("1"),
                                             scores=scores, now=NOW)
    ev = _by_metric(out["recommendation"]["evidence"])
    d = ev["delivery_rate"]
    assert (d["type"], d["value"], d["n"]) == ("delivery", 0.9, 10)
    assert d["observed_at"] == "2026-09-30T08:00:00Z"
    assert d["ref"] == f"/s/{radar.service_slug('https://otto.x/dex')}"
    assert ev["latency_p50_ms"]["type"] == "observational"


def test_unprobed_service_has_no_delivery_evidence():
    out = radar.verified_route_from_payloads([SYNTHETIC], "data", Decimal("1"), now=NOW)
    assert not any(e["type"] == "delivery" for e in out["recommendation"]["evidence"])


def test_no_delivery_flag_and_sybil_collapse_are_evidence():
    scores = {"https://otto.x/dex": {"delivery_rate": 0.0, "paid_probes": 2,
                                     "last_fail_at": "2026-09-29T00:00:00Z",
                                     "flags": [radar.FLAG_NO_DELIVERY]}}
    out = radar.verified_route_from_payloads([SYNTHETIC], "data", Decimal("1"),
                                             scores=scores, now=NOW)
    otto = next(s for s in out["survivors"] if s["name"] == "Real Otto")
    flag = _by_metric(otto["evidence"])[radar.FLAG_NO_DELIVERY]
    assert flag["type"] == "delivery" and flag["value"] is True
    fac = next(s for s in out["survivors"] if s["pay_to"] == FACTORY_WALLET)
    ev = _by_metric(fac["evidence"])
    assert ev["collapsed_siblings"]["type"] == "behavioral"
    assert ev["collapsed_siblings"]["value"] == 4


def test_slug_shared_with_prober_pages():
    from gateway.routes import prober
    assert prober.service_slug is radar.service_slug


def test_timestamps_normalised_and_survivor_depth_not_repeated():
    scores = {"https://exa.x/search": {"delivery_rate": 1.0, "paid_probes": 3,
                                       "last_ok_at": "2026-09-30T05:37:24.751994+00:00", "flags": []}}
    depth = {"0x52e29e0d2aa49b000000000000000000000000": {
        "payers": 96, "effective_payers": 80, "payer_quality": 0.9, "retention": 0.4,
        "legs": 300, "updated_at": datetime.now(timezone.utc).isoformat()}}
    out = radar.verified_route_from_payloads([SYNTHETIC], "data", Decimal("1"),
                                             scores=scores, depth=depth, now=NOW)
    exa = next(s for s in out["survivors"] if s["name"] == "Real Exa")
    ev = _by_metric(exa["evidence"])
    assert ev["delivery_rate"]["observed_at"] == "2026-09-30T05:37:24Z"
    assert "effective_payers" not in ev and exa["depth"] is not None
    fac = next(s for s in out["survivors"] if s["pay_to"] == FACTORY_WALLET)
    assert "collapsed_siblings" in _by_metric(fac["evidence"])


# ── usage-shape band, never-pick flags, confidence floor, catalog merge ──────

def _vr(payload, need="dex pair liquidity", **kw):
    return radar.verified_route_from_payloads([payload], need, Decimal("1"), **kw)


def test_shallow_usage_halves_quality_but_stays_eligible():
    """100 wallets calling once is weaker evidence than 40 wallets calling 300
    times. The one-call-per-payer listing is flagged and halved, still listed,
    still eligible — and loses to repeat use."""
    payload = {"resources": [
        _res("Onboarding Pool", "https://wide.x/dex/pool", "0x" + "a1" * 20, payers=100, calls=100),
        _res("Repeat Pairs", "https://deep.x/dex/pairs", "0x" + "b2" * 20, payers=40, calls=300),
    ]}
    out = _vr(payload)
    by = {s["name"]: s for s in out["survivors"]}
    assert radar.FLAG_SHALLOW_USAGE in by["Onboarding Pool"]["flags"]
    assert by["Onboarding Pool"]["quality"] == radar._usage_q(100, 100, None) // 2
    assert radar.FLAG_SHALLOW_USAGE not in by["Repeat Pairs"]["flags"]
    assert out["verdict"] == "pick"
    assert out["recommendation"]["name"] == "Repeat Pairs"


def test_shallow_flag_needs_three_payers():
    payload = {"resources": [
        _res("Tiny", "https://tiny.x/dex", "0x" + "c3" * 20, payers=2, calls=2),
    ]}
    out = _vr(payload)
    assert radar.FLAG_SHALLOW_USAGE not in out["survivors"][0]["flags"]


def test_heavy_repeat_use_is_not_penalised_from_listing_numbers():
    """30 wallets averaging 333 calls each is how the market head looks
    (BlockRun, StableEnrich, AX1 run 100–350). Listing counters never flag
    it; only on-chain depth can call a provider fleet-shaped."""
    payload = {"resources": [
        _res("Busy", "https://busy.x/dex/pairs", "0x" + "d4" * 20, payers=30, calls=10_000),
        _res("Modest", "https://modest.x/dex/pairs", "0x" + "e5" * 20, payers=20, calls=100),
    ]}
    out = _vr(payload)
    busy = next(s for s in out["survivors"] if s["name"] == "Busy")
    assert busy["flags"] == []
    assert busy["quality"] == radar._usage_q(30, 10_000, None)   # calls capped, not halved
    assert out["recommendation"]["name"] == "Busy"


def test_single_payer_volume_means_one_or_two_wallets():
    """The flag is literal: two wallets behind 900 calls, yes; 141 payers at
    25 calls each is a busy service, not wash volume."""
    payload = {"resources": [
        _res("Two Wallets", "https://two.x/dex/pairs", "0x" + "a9" * 20, payers=2, calls=900),
        _res("Busy", "https://busy.x/dex/pairs", "0x" + "b1" * 20, payers=141, calls=3525),
    ]}
    out = _vr(payload)
    by = {s["name"]: s for s in out["survivors"]}
    assert radar.FLAG_SINGLE_PAYER_VOLUME in by["Two Wallets"]["flags"]
    assert radar.FLAG_SINGLE_PAYER_VOLUME not in by["Busy"]["flags"]
    assert radar.FLAG_FLEET_SHAPED not in by["Busy"]["flags"]
    assert out["recommendation"]["name"] == "Busy"


def test_too_close_to_call_returns_no_pick_with_reason():
    """70 vs 66 is a coin flip, not a recommendation."""
    payload = {"resources": [
        _res("A Bench", "https://a.x/dex/pool", "0x" + "f6" * 20, payers=6, calls=40),
        _res("B Screen", "https://b.x/dex/pools", "0x" + "a7" * 20, payers=6, calls=36),
    ]}
    out = _vr(payload)
    assert out["verdict"] == "no_confident_pick"
    assert out["recommendation"] is None
    assert "too close" in out["no_pick_reason"]
    assert len(out["survivors"]) == 2                     # the ranking is still handed over


def test_pick_needs_three_distinct_payers():
    payload = {"resources": [
        _res("Lonely", "https://lonely.x/dex", "0x" + "b8" * 20, payers=1, calls=9),
    ]}
    out = _vr(payload)
    assert out["verdict"] == "no_confident_pick"
    assert "distinct payer" in out["no_pick_reason"]


def test_margin_is_waived_for_same_provider_and_other_relevance_tiers():
    """A provider's own second endpoint is not a rival, and a listing matching
    fewer need concepts is not competing at the same relevance."""
    same = "0x" + "c9" * 20
    payload = {"resources": [
        _res("Pool", "https://one.x/dex/pool", same, payers=120, calls=400),
        _res("Candles", "https://one.x/dex/candles", same, payers=110, calls=380),
        _res("Generic Dex", "https://other.x/dex", "0x" + "d0" * 20, payers=115, calls=390),
    ]}
    out = _vr(payload, need="dex pool liquidity")
    assert out["verdict"] == "pick"
    assert out["recommendation"]["name"] == "Pool"


def test_catalog_extra_is_deduped_and_live_sweep_wins():
    """The snapshot and the live sweep both carry the same URL: counted once,
    with the live numbers."""
    url = "https://same.x/dex/pairs"
    live = {"resources": [_res("Same Live", url, "0x" + "e1" * 20, payers=60, calls=300)]}
    snapshot = radar.parse_resources({"resources": [
        _res("Same Snapshot", url, "0x" + "e1" * 20, payers=10, calls=20),
        _res("Only In Catalog", "https://cat.x/dex/pools", "0x" + "f2" * 20, payers=25, calls=120),
    ]})
    out = _vr(live, extra=snapshot, source="catalog+sweep", snapshot_age_h=5.25)
    names = [s["name"] for s in out["survivors"]]
    assert names.count("Same Live") == 1 and "Same Snapshot" not in names
    assert "Only In Catalog" in names
    assert out["catalog"]["scanned"] == 2
    assert out["catalog"]["source"] == "catalog+sweep"
    assert out["catalog"]["snapshot_age_h"] == 5.2
    assert out["vetting"].startswith("catalog snapshot + 1 live queries")


def test_sweep_only_result_says_so():
    out = _vr({"resources": [_res("X", "https://x.x/dex", "0x" + "a3" * 20, payers=40, calls=200)]})
    assert out["catalog"]["source"] == "sweep"
    assert "snapshot_age_h" not in out["catalog"]
    assert out["vetting"].startswith("swept 1 queries")


def test_the_nov7_shape_fails_the_floor_not_the_margin():
    """5 payers calling 6 times (the real Nov 7 pick, quality 31 then) is
    shallow usage; halved it sits under the quality floor and says so."""
    payload = {"resources": [
        _res("A Bench", "https://a.x/dex/pool", "0x" + "f6" * 20, payers=5, calls=6),
        _res("Lone Screen", "https://b.x/dex/screen", "0x" + "a7" * 20, payers=1, calls=51),
    ]}
    out = _vr(payload)
    assert out["verdict"] == "no_confident_pick"
    assert "below the floor" in out["no_pick_reason"]


def test_survivors_limit_caps_the_list_not_the_counts():
    """The default paid answer lists the top of the need-matching pool; the
    catalog counts still describe everything that was vetted."""
    payload = {"resources": [
        _res(f"Dex {i}", f"https://d{i}.x/dex/pool", "0x" + f"{i:02x}" * 20,
             payers=200 - i, calls=900 - i) for i in range(1, 15)
    ] + [_res("Agent Email", "https://mail.x/send", "0x" + "ee" * 20, payers=500, calls=5000)]}
    full = _vr(payload, need="dex pool")
    capped = _vr(payload, need="dex pool", survivors_limit=radar.DEFAULT_SURVIVORS)
    assert len(full["survivors"]) == 15
    assert len(capped["survivors"]) == 10
    assert all(s["matches_need"] for s in capped["survivors"])        # the off-need giant is not listed
    assert [s["url"] for s in capped["survivors"]] == [s["url"] for s in full["survivors"][:10]]
    assert capped["recommendation"] == full["recommendation"]
    assert capped["catalog"]["real_providers"] == 15
    assert capped["catalog"]["need_relevant"] == 14
    assert capped["catalog"]["survivors_returned"] == 10


@pytest.mark.parametrize("params,expected", [
    ({}, 10), ({"all_survivors": True}, 15), ({"all_survivors": "true"}, 15),
    ({"all_survivors": False}, 10),
])
def test_paid_tool_lists_ten_unless_all_survivors(monkeypatch, params, expected):
    import asyncio

    from gateway.services import supabase, tools_runtime
    payload = {"resources": [
        _res(f"Dex {i}", f"https://d{i}.x/dex/pool", "0x" + f"{i:02x}" * 20,
             payers=200 - i, calls=900 - i) for i in range(1, 16)]}

    async def _sweep(client, queries):
        return [payload]

    async def _none():
        return {}
    monkeypatch.setattr(tools_runtime, "_sweep_bazaar", _sweep)
    monkeypatch.setattr(tools_runtime.settings, "BAZAAR_CATALOG_CACHE", False)
    monkeypatch.setattr(supabase, "fetch_service_scores", _none)
    monkeypatch.setattr(supabase, "fetch_provider_depth", _none)
    out = asyncio.run(tools_runtime._fetch_verified_route(None, {"need": "dex pool", **params}))
    assert len(out["survivors"]) == expected
    assert out["catalog"]["real_providers"] == 15
