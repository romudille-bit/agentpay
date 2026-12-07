"""
routes/prober.py — Active Prober ingest.

POST /v1/prober/run — the prober posts its raw probe rows (plus an optional
flagship-style run summary for /ledger reasoning); the GATEWAY does the
storage work, because it holds the Supabase creds and the 30-day history:

    1. INSERT raw rows into service_probes (private evidence)
    2. SELECT the full 30d window back (this run + history)
    3. score() — the SAME pure function the runner uses — over the window
    4. UPSERT service_scores (public, consumed by decide())
    5. optionally insert_flagship_run(run) so /ledger shows the reasoning

The prober stays a credential-free HTTP customer (flagship ingest pattern);
the secret gate is the same FLAGSHIP_INGEST_SECRET, reused per PROBER_SPEC.
"""

from __future__ import annotations

import hmac
import html as _html
import json as _json
import logging

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from agents.prober.probe import need_leaderboard as _need_leaderboard
from agents.prober.probe import with_window_scores
from agents.prober.probe import score
from gateway import radar
from gateway._limiter import client_ip, limiter
from gateway.config import settings
from gateway.services import probe_rollup
from gateway.services.supabase import (
    fetch_paid_probe_history,
    fetch_service_probes,
    insert_flagship_run,
    insert_service_probes,
    upsert_provider_map,
    upsert_service_scores,
)

logger = logging.getLogger(__name__)
router = APIRouter()


service_slug = radar.service_slug  # one slug function for /s/, scores.json, evidence refs


# slug → resource_url for one scores snapshot. Keyed on the snapshot's identity
# so it rebuilds when fetch_service_scores serves a new one and not otherwise.
_slug_index_cache: dict = {"key": None, "index": {}}


def _slug_index(scores: dict) -> dict[str, str]:
    key = (id(scores), len(scores))
    if _slug_index_cache["key"] != key:
        _slug_index_cache["key"] = key
        _slug_index_cache["index"] = {service_slug(u): u for u in scores}
    return _slug_index_cache["index"]


def service_has_probe_data(row: dict) -> bool:
    """True when a service_scores row carries actual probe evidence — the
    /s/ page for it says something unique (a delivery rate, real paid-probe
    history) rather than the near-identical "unprobed" boilerplate.

    Gate for search indexing (2026-08-22): the catalog grows faster than the
    Prober probes it, so most /s/ pages are empty templates (~113 of 135 at
    the time of this change). A sitemap where five of six URLs are duplicate
    shells is a domain-level quality signal against the pages that DO carry
    data — so unprobed pages serve with a robots noindex meta and stay out
    of the sitemap until their first probe result lands (they remain live
    for agents and humans; nothing 404s). One helper feeds both the sitemap
    builder and the /s/ renderer so the two surfaces can never disagree."""
    if row.get("delivery_rate") is not None:
        return True
    try:
        return int(row.get("paid_probes") or 0) > 0
    except (TypeError, ValueError):
        return False


@router.get("/scores.json")
async def scores_json(request: Request):
    """Public delivery scores — the Prober's findings.

    One row per probed x402 service: delivery rate/factor over the 30d
    window, p50 latency, rail labels (MPP/USDG), flags, last-known price,
    and the human why line verified_route shows. The raw probe evidence
    stays private (tx hash + response snapshots back every negative flag);
    these scores are the public asset. No-store: reflect fresh sweeps."""
    from decimal import Decimal

    ua = request.headers.get("user-agent") or ""
    if ua.startswith("x402-guard"):
        probe_rollup.record_guard_fetch(ua, client_ip(request))

    from gateway.radar import _delivery_why
    from gateway.radar import normalize_network as _norm_net
    from gateway.radar import probe_coverage_note
    from gateway.services.supabase import (fetch_own_tool_receipts,
                                           fetch_service_scores)
    from registry.registry import get_tool, list_tools

    scores = await fetch_service_scores()
    own = await fetch_own_tool_receipts()
    for t in own:                       # enrich with the registry price
        tool = get_tool(t["tool"])
        t["price_usdc"] = tool.price_usdc if tool else None
    free_count = sum(1 for t in list_tools()
                     if Decimal(t.price_usdc or "0") == 0)
    services = []
    for url in sorted(scores, key=lambda u: (
            -(float(scores[u].get("delivery_factor") or 1.0)), u)):
        row = scores[url]
        services.append({
            "resource_url": url,
            "page": f"/s/{service_slug(url)}",
            "name": row.get("name") or url.split("//")[-1].split("/")[0],
            "need": row.get("need"),
            # follow-up: normalize on read. Rows written before the
            # Solana aliases existed stored a LOWERCASED base58 CAIP-2
            # ("solana:5eykt4usfv8p8…"), which is not a valid identifier —
            # base58 is case-sensitive. Normalizing here fixes the published
            # value for legacy rows without a data migration.
            "network": _norm_net(row.get("network")),
            # follow-up: the honesty flag shipped on verified_route but
            # not here, so three Solana services sat on the public delivery
            # leaderboard with nothing saying we have never verified them and
            # currently cannot. Same note, same rule, every surface.
            "probe_coverage": probe_coverage_note(row.get("network")),
            "window_days": row.get("window_days", 30),
            "paid_probes": row.get("paid_probes"),
            "delivery_rate": row.get("delivery_rate"),
            "delivery_factor": row.get("delivery_factor"),
            # "provisional" = a single paid probe, so 0.0/1.0 says
            # nothing about whether the next call would work. The prober's
            # re-probe queue targets these first. The prober also reads this
            # field back off /scores.json, so it must stay in the payload.
            "confidence": row.get("confidence"),
            "no_delivery_probes": row.get("no_delivery_probes"),
            # payments of ours that did not settle — a different
            # claim from delivery ("wouldn't take my payment" is not "took my
            # payment and gave nothing"), so it rides as its own field and
            # never touches delivery_rate or the factor.
            "settle_failures": row.get("settle_failures"),
            "latency_p50_ms": row.get("latency_p50_ms"),
            "flags": row.get("flags") or [],
            "mpp_option": bool(row.get("mpp_option")),
            "usdg_option": bool(row.get("usdg_option")),
            "price_usdc": row.get("price_usdc"),
            "last_ok_at": row.get("last_ok_at"),
            "last_fail_at": row.get("last_fail_at"),
            "why": _delivery_why(row),
        })
    return JSONResponse(
        {
            "about": ("AgentPay Active Prober — paid delivery-quality probes "
                      "of the x402 marketplace. Unprobed services are neutral "
                      "(factor 1.0); these scores feed verified_route ranking."),
            "count": len(services),
            "services": services,
            # the head-to-head a buyer actually wants — "for pdf ocr,
            # A delivers and B doesn't". Only paid-probed services appear;
            # unprobed is neutral, not last.
            "by_need": _need_leaderboard(services),
            # AgentPay's own paid tools are code-excluded from probing (a
            # trust oracle must not score itself). Their delivery evidence is
            # real customers' receipted paid calls — verifiable on /ledger.
            "own_tools": {
                "policy": "self-excluded from probing; evidenced by customer receipts",
                "receipts_url": "https://agentpay.tools/ledger",
                "tools": own,
                # Free tools never settle on-chain, so there is no payment
                # evidence to show — surfaced as a count, not as rows that
                # could be mistaken for paid demand.
                "free_tools": {"count": free_count,
                               "note": "no payment needed, so no payment "
                                       "evidence to show"},
            },
        },
        headers={"Cache-Control": "no-store"},
    )


# ── Public leaderboard (the human surface for /scores.json) ──────────────────
# Self-contained HTML, same pattern/style as /radar: no build step, no external
# assets; fetches /scores.json client-side. Honest about early data — the
# prober runs Mon/Thu, so the table grows every sweep.
_PROBES_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>x402 Delivery Scores — AgentPay Prober</title>
<meta name="description" content="Live delivery scores for the x402 marketplace. The AgentPay Prober pays services real USDC twice a week and scores whether they actually deliver — latency, delivery rate, and flags, all public.">
<meta property="og:title" content="x402 Delivery Scores — AgentPay Prober">
<meta property="og:description" content="Usage stats say what's popular. Paying says what delivers. Live, public delivery scores for x402 services.">
<meta property="og:type" content="website">
<meta property="og:url" content="https://agentpay.tools/probes">
<meta property="og:image" content="https://agentpay.tools/og.png">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="https://agentpay.tools/og.png">
<link rel="canonical" href="https://agentpay.tools/probes">
<style>
  :root{--bg:#0b0e11;--card:#13181d;--line:#222a31;--fg:#e7edf3;--mut:#8a97a6;--ac:#c3f53c;--ac2:#5ad1ff;--bad:#ff6b6b}
  *{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
    font:15px/1.5 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
  .wrap{max-width:980px;margin:0 auto;padding:28px 18px 60px}
  h1{font-size:24px;margin:0 0 4px}.sub{color:var(--mut);margin:0 0 18px}
  .stats{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:18px}
  .stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px}
  .stat b{display:block;font-size:20px}.stat span{color:var(--mut);font-size:12px}
  table{width:100%;border-collapse:collapse;font-size:14px}
  th,td{text-align:left;padding:10px 8px;border-bottom:1px solid var(--line);vertical-align:top}
  th{color:var(--mut);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
  td.r,th.r{text-align:right}
  .url{color:var(--mut);font-size:12px;word-break:break-all}
  .name{font-weight:600}
  .need{color:var(--mut);font-size:11px;border:1px solid var(--line);border-radius:20px;
    padding:1px 8px;margin-left:6px;vertical-align:middle}
  .why{color:var(--mut);font-size:12px;margin-top:2px}
  .badge{font-size:12px;font-weight:700;border-radius:6px;padding:2px 8px;white-space:nowrap}
  .up{color:var(--ac);border:1px solid #2c4a1f}
  .neutral{color:var(--mut);border:1px solid var(--line)}
  .down{color:var(--bad);border:1px solid #4a1f1f}
  .flag{color:var(--bad);font-size:11px;border:1px solid #4a1f1f;border-radius:6px;padding:2px 6px}
  .rail{color:var(--ac2);font-size:11px;border:1px solid #1f3a45;border-radius:6px;padding:2px 6px}
  .note{background:var(--card);border:1px solid var(--line);border-radius:10px;
    padding:10px 14px;color:var(--mut);font-size:13px;margin-bottom:18px}
  .selfbadge{font-size:12px;font-weight:700;color:var(--ac);border:1px solid #2c4a1f;
    border-radius:20px;padding:2px 10px;vertical-align:middle;margin-left:8px;white-space:nowrap}
  .cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:12px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
  .card .top{display:flex;justify-content:space-between;align-items:baseline}
  .card .tool{font-weight:600;font-size:14px}.card .price{color:var(--mut);font-size:12px}
  .card b{display:block;font-size:26px;margin:6px 0 0}
  .card .cap{color:var(--mut);font-size:12px}
  .card .bot{display:flex;justify-content:space-between;align-items:center;
    border-top:1px solid var(--line);margin-top:10px;padding-top:8px;font-size:12px}
  .card .when{color:var(--mut)}
  .freerow{display:flex;justify-content:space-between;align-items:center;gap:10px;
    background:var(--card);border:1px solid var(--line);border-radius:10px;
    padding:10px 14px;color:var(--mut);font-size:13px}
  .msg{color:var(--mut);padding:18px 2px}
  a{color:var(--ac2)}.foot{color:var(--mut);font-size:12px;margin-top:22px;border-top:1px solid var(--line);padding-top:14px}
</style></head><body><div class="wrap">
  <h1>x402 Delivery Scores</h1>
  <p class="sub">The AgentPay Prober pays x402 services with real USDC and scores whether
  they actually deliver. Usage stats say what's popular — paying says what works.</p>
  <div class="stats" id="stats"></div>
  <div class="note">Early data, growing fast: the Prober sweeps the marketplace every
  Monday &amp; Thursday. Unprobed services rank neutral (factor 1.00) — absence of
  data never penalizes anyone. These scores feed
  <code>verified_route</code> ranking directly.</div>
  <div id="board" class="msg">PROBES_FALLBACK_PLACEHOLDER</div>
  <h2 style="font-size:18px;margin:28px 0 6px">AgentPay's own tools
    <span class="selfbadge">never self-scored</span></h2>
  <div class="note">A trust oracle shouldn't grade itself, so our tools are
  excluded from probing by design. The evidence below is the harder kind:
  <b>real customers paying real USDC</b> — every call verifiable on the
  <a href="/ledger">receipt ledger</a>.</div>
  <div id="own" class="msg">Loading…</div>
  <div id="ownfree"></div>
  <div class="foot">AgentPay's own tools are deliberately excluded — a trust
    oracle must not score itself (they're health-checked independently via
    x402scout). · Raw JSON: <a href="/scores.json">/scores.json</a> ·
    Methodology: paid probes over a 30-day window; delivered = payment settled ∧ HTTP 200 ∧
    non-empty response ∧ advertised schema matched. Factor: ≥90% → 1.15 boost · 50–90% → sliding ·
    &lt;50% → 0.25 · took-payment-without-delivering → flagged, never recommended.
    Negative flags are backed by on-chain tx evidence. ·
    <a href="/ledger">Receipt ledger</a> · <a href="/llms.txt">About AgentPay</a></div>
</div>
<script>
(async () => {
  const board = document.getElementById('board');
  try {
    const d = await (await fetch('/scores.json')).json();
    const svcs = d.services || [];
    const probed = svcs.filter(s => (s.paid_probes || 0) > 0);
    const flagged = svcs.filter(s => (s.flags || []).length > 0);
    const boosted = svcs.filter(s => (s.delivery_factor || 1) > 1);
    document.getElementById('stats').innerHTML = [
      ['' + svcs.length, 'services tracked'],
      ['' + probed.length, 'paid-probed (30d)'],
      ['' + boosted.length, 'proven deliverers'],
      ['' + flagged.length, 'flagged'],
    ].map(([b, s]) => `<div class="stat"><b>${b}</b><span>${s}</span></div>`).join('');
    if (!svcs.length) { board.innerHTML = '<p class="msg">No scores yet — first sweep lands Monday 05:00 UTC.</p>'; return; }
    const esc = t => String(t ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
    const CHAINS = {'eip155:8453':'Base','eip155:84532':'Base Sepolia',
      'eip155:1':'Ethereum','eip155:137':'Polygon','eip155:43114':'Avalanche',
      'eip155:42161':'Arbitrum','eip155:46630':'Robinhood'};
    const chain = n => {
      if (!n) return null;
      const k = String(n).toLowerCase();
      if (CHAINS[k]) return CHAINS[k];
      if (k.startsWith('solana')) return 'Solana';
      if (k.startsWith('stellar')) return 'Stellar';
      if (k.startsWith('eip155:')) return 'EVM ' + k.slice(7);
      return k.length > 14 ? k.slice(0, 12) + '…' : n;   // never a wall of hash
    };
    const badge = f => f > 1 ? `<span class="badge up">${f.toFixed(2)}×</span>`
      : f < 1 ? `<span class="badge down">${f.toFixed(2)}×</span>`
      : `<span class="badge neutral">1.00×</span>`;
    board.innerHTML = `<table><thead><tr>
      <th>Service</th><th class="r">Delivery</th><th class="r">Factor</th>
      <th class="r">p50</th><th class="r">Price</th><th>Rails / flags</th>
      </tr></thead><tbody>` + svcs.map(s => {
        const rate = s.delivery_rate == null ? '<span class="url">unprobed</span>'
          : Math.round(s.delivery_rate * 100) + '%';
        const extras = [
          chain(s.network) ? `<span class="rail">${esc(chain(s.network))}</span>` : '',
          s.probe_coverage ? `<span class="flag">${esc(s.probe_coverage)}</span>` : '',
          s.mpp_option ? '<span class="rail">MPP/Tempo</span>' : '',
          s.usdg_option ? '<span class="rail">USDG</span>' : '',
          ...(s.flags || []).map(f => `<span class="flag">${esc(f)}</span>`),
        ].filter(Boolean).join(' ') || '<span class="url">—</span>';
        return `<tr><td><div><a class="name" style="color:var(--fg)" href="${esc(s.page || '#')}">${esc(s.name || '')}</a>
          ${s.need ? `<span class="need">${esc(s.need)}</span>` : ''}</div>
          <div class="url">${esc(s.resource_url)}</div>
          ${s.why ? `<div class="why">${esc(s.why)}</div>` : ''}</td>
          <td class="r">${rate}</td>
          <td class="r">${badge(Number(s.delivery_factor) || 1)}</td>
          <td class="r">${s.latency_p50_ms != null ? esc(s.latency_p50_ms) + 'ms' : '—'}</td>
          <td class="r">${s.price_usdc != null ? '$' + esc(s.price_usdc) : '—'}</td>
          <td>${extras}</td></tr>`;
      }).join('') + '</tbody></table>';
    const ownEl = document.getElementById('own');
    const own = (d.own_tools || {}).tools || [];
    const ago = iso => {
      if (!iso) return '—';
      const days = Math.floor((Date.now() - Date.parse(iso)) / 86400000);
      if (isNaN(days)) return '—';
      if (days <= 0) return 'last paid today';
      if (days === 1) return 'last paid yesterday';
      if (days < 45) return `last paid ${days}d ago`;
      return 'last paid ' + String(iso).slice(0, 10);
    };
    ownEl.className = '';
    ownEl.innerHTML = own.length
      ? '<div class="cards">' + own.map(t => `<div class="card">
          <div class="top"><span class="tool">${esc(t.tool)}</span>
            <span class="price">${t.price_usdc != null ? '$' + esc(t.price_usdc) : ''}</span></div>
          <b>${esc(t.paid_calls)}</b><span class="cap">customer-paid calls</span>
          <div class="bot"><span class="when">${esc(ago(t.last_paid_at))}</span>
            <a href="/ledger">receipts →</a></div>
        </div>`).join('') + '</div>'
      : '<p class="msg">Receipt data unavailable — see <a href="/ledger">/ledger</a>.</p>';
    const freeN = ((d.own_tools || {}).free_tools || {}).count;
    if (freeN) document.getElementById('ownfree').innerHTML =
      `<div class="freerow"><span>${esc(freeN)} free tools — no payment needed,
       so no payment evidence to show</span>
       <a href="/ledger" style="white-space:nowrap">activity on the ledger →</a></div>`;
  } catch (e) { board.innerHTML = '<p class="msg">Could not load scores — try <a href="/scores.json">/scores.json</a>.</p>'; }
})();
</script></body></html>"""


@router.get("/probes", response_class=Response)
async def probes_page():
    """Public delivery-scores leaderboard — the human surface for /scores.json.

    The full table is built client-side from /scores.json, which crawlers
    without JS see as an empty shell. So the #board div is seeded SERVER-side
    with a plain link list to every /s/ page — that's the crawl path that
    makes the 52 per-service SEO pages discoverable by internal link, not
    just sitemap. The JS overwrites it with the rich table on load."""
    from gateway.services.supabase import fetch_service_scores
    try:
        scores = await fetch_service_scores()
    except Exception:
        scores = {}
    e = _html.escape
    items = []
    for u in sorted(scores):
        row = scores[u]
        name = row.get("name") or u.split("//")[-1].split("/")[0]
        rate = row.get("delivery_rate")
        rate_s = "unprobed" if rate is None else f"{round(float(rate) * 100)}% delivery"
        items.append(f'<li><a href="/s/{e(service_slug(u))}">{e(str(name))}</a>'
                     f' — {e(rate_s)}</li>')
    fallback = (f'<ul style="columns:2;font-size:13px">{"".join(items)}</ul>'
                if items else "Loading scores…")
    page = _PROBES_HTML.replace("PROBES_FALLBACK_PLACEHOLDER", fallback)
    return Response(content=page, media_type="text/html",
                    headers={"Cache-Control": "no-store"})


_PAGE_CSS = """
  :root{--bg:#0b0e11;--card:#13181d;--line:#222a31;--fg:#e7edf3;--mut:#8a97a6;--ac:#c3f53c;--ac2:#5ad1ff;--bad:#ff6b6b}
  *{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
    font:15px/1.55 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
  .wrap{max-width:760px;margin:0 auto;padding:28px 18px 60px}
  .crumb{font-size:13px;margin:0 0 14px}.crumb a{color:var(--ac2);text-decoration:none}
  h1{font-size:22px;margin:0 0 2px;word-break:break-word}
  .url{color:var(--mut);font-size:13px;word-break:break-all;margin:0 0 14px}
  .chips{margin:0 0 16px}.chip{display:inline-block;color:var(--mut);font-size:12px;
    border:1px solid var(--line);border-radius:20px;padding:2px 10px;margin:0 6px 6px 0}
  .chip.rail{color:var(--ac2);border-color:#1f3a45}
  .chip.flag{color:var(--bad);border-color:#4a1f1f}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:0 0 16px}
  .stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
  .stat b{display:block;font-size:22px}.stat span{color:var(--mut);font-size:12px}
  .stat b.up{color:var(--ac)}.stat b.down{color:var(--bad)}
  .why{background:var(--card);border:1px solid var(--line);border-radius:10px;
    padding:12px 14px;font-size:14px;margin:0 0 16px}
  .meta{color:var(--mut);font-size:13px;margin:0 0 20px}
  .cta{background:var(--card);border:1px solid #2c4a1f;border-radius:10px;padding:14px;font-size:14px}
  .cta a{color:var(--ac)}
  .foot{color:var(--mut);font-size:12px;margin-top:24px;border-top:1px solid var(--line);
    padding-top:12px}.foot a{color:var(--ac2)}
"""


@router.get("/s/{slug}", response_class=Response)
async def service_page(slug: str):
    """Per-service public page — the SEO surface for one probed
    x402 service. SERVER-rendered on purpose: /probes builds its table
    client-side, which crawlers without JS see as an empty shell (the exact
    trap that kept competitors' pages ranking while ours didn't). Everything
    a search engine needs — title, description, canonical, the delivery
    evidence itself — is in the HTML we return here."""
    from gateway.radar import _delivery_why
    from gateway.radar import normalize_network as _norm_net
    from gateway.radar import probe_coverage_note
    from gateway.services.supabase import fetch_service_scores

    scores = await fetch_service_scores()
    # Index once per snapshot rather than hashing every resource_url on every
    # request: these pages are crawler-facing, so a crawl walks one /s/ URL per
    # scored service and each walk would otherwise re-hash the whole table.
    index = _slug_index(scores)
    url = index.get(slug)
    row = scores.get(url) if url else None
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown service")

    e = _html.escape
    name = row.get("name") or url.split("//")[-1].split("/")[0]
    why = _delivery_why(row) or ""
    rate = row.get("delivery_rate")
    rate_s = "unprobed" if rate is None else f"{round(float(rate) * 100)}%"
    factor = float(row.get("delivery_factor") or 1.0)
    lat = row.get("latency_p50_ms")
    price = row.get("price_usdc")
    probes = row.get("paid_probes") or 0
    desc = (f"{name} — x402 delivery score from the AgentPay Prober: "
            f"{rate_s} delivery over {row.get('window_days', 30)} days"
            f"{', p50 ' + str(lat) + 'ms' if lat is not None else ''}. "
            "Paid probes with real USDC, not uptime pings.")
    chips = []
    if row.get("need"):
        chips.append(f'<span class="chip">{e(str(row["need"]))}</span>')
    if row.get("network"):
        chips.append(
            f'<span class="chip rail">{e(str(_norm_net(row["network"])))}</span>')
    # follow-up: never render a non-Base service on the delivery board
    # without saying we cannot verify its delivery. Same rule as scores.json
    # and verified_route — one helper, three surfaces.
    _cov = probe_coverage_note(row.get("network"))
    if _cov:
        chips.append(f'<span class="chip flag">probe coverage: {e(_cov)}</span>')
    if row.get("mpp_option"):
        chips.append('<span class="chip rail">also payable via MPP/Tempo</span>')
    if row.get("usdg_option"):
        chips.append('<span class="chip rail">USDG</span>')
    for f in (row.get("flags") or []):
        chips.append(f'<span class="chip flag">{e(str(f))}</span>')
    fcls = "up" if factor > 1 else ("down" if factor < 1 else "")
    # JSON-LD: entity grounding for search/answer engines — the page is a
    # WebPage about a Service, published by AgentPay. (No Review/Rating type:
    # delivery scores are measurements, not editorial reviews, and fake-able
    # rating markup is a manual-action magnet.)
    json_ld = _json.dumps({
        "@context": "https://schema.org",
        "@type": "WebPage",
        "name": f"{name} — x402 delivery score",
        "url": f"https://agentpay.tools/s/{slug}",
        "description": desc,
        "isPartOf": {"@type": "WebSite", "name": "AgentPay",
                     "url": "https://agentpay.tools"},
        "about": {"@type": "Service", "name": name, "url": url,
                  "serviceType": "x402 API service"},
        "publisher": {"@type": "Organization", "name": "AgentPay",
                      "url": "https://agentpay.tools"},
    }).replace("</", "<\\/")  # service names are external data — block </script> breakout
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(name)} — x402 delivery score | AgentPay Prober</title>
<meta name="description" content="{e(desc)}">
{'<meta name="robots" content="noindex">' if not service_has_probe_data(row) else ''}<link rel="canonical" href="https://agentpay.tools/s/{e(slug)}">
<meta property="og:title" content="{e(name)} — x402 delivery score">
<meta property="og:description" content="{e(desc)}">
<meta property="og:type" content="website">
<meta property="og:url" content="https://agentpay.tools/s/{e(slug)}">
<script type="application/ld+json">{json_ld}</script>
<style>{_PAGE_CSS}</style></head><body><div class="wrap">
<p class="crumb"><a href="/probes">← x402 delivery scores</a></p>
<h1>{e(name)}</h1>
<p class="url">{e(url)}</p>
<div class="chips">{''.join(chips)}</div>
<div class="grid">
  <div class="stat"><b>{e(rate_s)}</b><span>delivery rate ({row.get('window_days', 30)}d)</span></div>
  <div class="stat"><b class="{fcls}">{factor:.2f}×</b><span>ranking factor</span></div>
  <div class="stat"><b>{e(str(lat)) + 'ms' if lat is not None else '—'}</b><span>p50 latency</span></div>
  <div class="stat"><b>{'$' + e(str(price)) if price is not None else '—'}</b><span>price per call</span></div>
  <div class="stat"><b>{e(str(probes))}</b><span>paid probes (30d)</span></div>
</div>
{f'<div class="why">{e(why)}</div>' if why else ''}
<p class="meta">Delivered = payment settled ∧ HTTP 200 ∧ non-empty response ∧ advertised
schema matched. The AgentPay Prober pays this service real USDC on a Mon/Thu sweep —
these are settlement-verified delivery checks, not uptime pings. Negative flags are
backed by on-chain transaction evidence.</p>
<div class="cta">Routing an agent to a tool like this? <a href="/tools/verified_route">verified_route</a>
($0.01) sweeps the marketplace, applies these delivery scores, and returns one vetted,
ready-to-pay recommendation — one call instead of a score-then-choose pipeline.</div>
<div class="foot"><a href="/probes">All delivery scores</a> ·
<a href="/scores.json">Raw JSON</a> · <a href="/ledger">Receipt ledger</a> ·
<a href="/llms.txt">About AgentPay</a></div>
</div></body></html>"""
    return Response(content=page, media_type="text/html",
                    headers={"Cache-Control": "public, max-age=300"})


def _require_secret(given: str | None) -> None:
    """404 when ingest is not configured, 401 on a wrong or missing secret."""
    secret = settings.FLAGSHIP_INGEST_SECRET
    if not secret:
        raise HTTPException(status_code=404, detail="Not found")
    # compare_digest on str raises TypeError on any non-ASCII character, and
    # header values are latin-1 decoded — so a garbage byte in the header would
    # answer 500 instead of 401. Compare bytes, and treat any failure as no.
    authorized = False
    try:
        authorized = bool(given) and hmac.compare_digest(
            given.encode("utf-8", "ignore"), secret.encode("utf-8"),
        )
    except Exception:
        authorized = False
    if not authorized:
        raise HTTPException(status_code=401, detail="Unauthorized")


@router.get("/v1/prober/picks")
@limiter.limit("10/minute")
async def prober_picks(request: Request,
                       x_flagship_secret: str | None = Header(default=None)):
    """The providers paid verified_route calls recommended in the last week.
    Gated: the pick is the paid answer, so it is not served publicly."""
    _require_secret(x_flagship_secret)
    from gateway.services import route_picks
    return {"picks": await route_picks.recent(days=7)}


@router.post("/v1/prober/run")
@limiter.limit("10/minute")   # keeps the 401 path from being brute-forced
async def prober_ingest(request: Request,
                        x_flagship_secret: str | None = Header(default=None)):
    """Ingest one prober sweep: {"probes": [...], "run": {...}?}.

    Returns what was stored plus the rebuilt window scores, so the runner's
    logs show the authoritative (history-joined) numbers, not just its own
    run. Best-effort storage: 200 when fully stored, 202 when accepted but
    not (fully) stored — the prober never fails its run over storage.
    """
    _require_secret(x_flagship_secret)
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(payload, dict) or not isinstance(payload.get("probes"), list):
        raise HTTPException(status_code=400,
                            detail='Expected {"probes": [...], "run": {...}?}')

    probes = [p for p in payload["probes"] if isinstance(p, dict)]
    probes_stored = await insert_service_probes(probes)

    # Rebuild scores over the full window. When history isn't readable
    # (table missing, blip) fall back to scoring just this run's rows —
    # better a fresh score than none.
    window = await fetch_service_probes()
    # Older settled paid probes ride along so a failing seller keeps its
    # flag after its last probe leaves the window.
    history = await fetch_paid_probe_history() if window else []
    scores = score([*window, *history] if window else probes)
    scores_stored = await upsert_service_scores(scores)

    run_stored = False
    run = payload.get("run")
    if isinstance(run, dict) and run:
        if window:
            # The runner only knows this sweep; the ledger shows the window.
            run = with_window_scores(run, probes, scores)
        run_stored = await insert_flagship_run(run)

    # the sweep's payTo → provider resolution, once per sweep. The
    # runner posts what radar.rank() saw per need (providers_from_results);
    # the gateway merges it into provider_map. Best-effort like the rest.
    providers = payload.get("providers")
    providers_stored = 0
    if isinstance(providers, list) and providers:
        providers_stored = await upsert_provider_map(
            [p for p in providers if isinstance(p, dict)])

    fully = probes_stored and scores_stored and (run_stored or not run)
    return JSONResponse(
        {
            "probes_stored": probes_stored,
            "scores_stored": scores_stored,
            "run_stored": run_stored,
            "providers_stored": providers_stored,
            "window_rows": len(window),
            "scores": scores,
        },
        status_code=200 if fully else 202,
    )
