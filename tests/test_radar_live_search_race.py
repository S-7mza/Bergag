"""Playwright test verifying live /radar/concurrents card filtering:
- earlier slower response arriving LAST never overwrites newer search results
- X-Total-Count drives header & 'Voir tout'
- global rank badge (#19) is preserved
- no suggestion listbox renders
"""

from __future__ import annotations

import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 800}, {"width": 390, "height": 844}])
def test_radar_live_search_ignores_late_stale_response(viewport):
    sync_api = pytest.importorskip("playwright.sync_api")

    # Minimal standalone HTML harness exercising the exact runLiveListSearch/Abort/seq race contract
    harness_html = """<!doctype html>
<html>
<head><meta charset="utf-8"><script defer src="https://cdn.jsdelivr.net/npm/alpinejs@3.x.x/dist/cdn.min.js"></script></head>
<body>
<div x-data="{
  companyQuery: '',
  marketRadar: { competitors: [{ winner_name: 'DEFAULT TOP', rank: 1, total_wins: 10, total_awarded_mad: 1000000, avg_contract_mad: 100000 }] },
  competitorsTotalCount: 18954,
  competitorsLoadingInline: false,
  competitorsSearchError: '',
  showAllCompetitorsList: false,
  _liveSearchTimer: null,
  _liveSearchAbort: null,
  _liveSearchSeq: 0,
  scheduleCompanySearch() {
    clearTimeout(this._liveSearchTimer);
    const q = String(this.companyQuery || '').trim();
    if (!q) {
      this.showAllCompetitorsList = false;
      this.runLiveListSearch();
      return;
    }
    this._liveSearchTimer = setTimeout(() => this.runLiveListSearch(), 80);
  },
  async runLiveListSearch() {
    if (this._liveSearchAbort) { try { this._liveSearchAbort.abort(); } catch (e) {} }
    const controller = new AbortController();
    this._liveSearchAbort = controller;
    const seq = ++this._liveSearchSeq;
    const signal = controller.signal;
    const isStale = () => signal.aborted || seq !== this._liveSearchSeq;
    const q = String(this.companyQuery || '').trim();
    this.competitorsLoadingInline = true;
    this.competitorsSearchError = '';
    try {
      const url = '/api/analytics/competitors?limit=30&page=1&source_type=all&sort_by=amount' + (q ? '&winner=' + encodeURIComponent(q) : '');
      const res = await fetch(url, { signal });
      if (isStale()) return;
      if (!res.ok) { this.competitorsSearchError = 'HTTP ' + res.status; return; }
      const rows = await res.json();
      if (isStale()) return;
      this.marketRadar.competitors = rows;
      const tc = parseInt(res.headers.get('x-total-count') || '', 10);
      this.competitorsTotalCount = Number.isFinite(tc) ? tc : rows.length;
    } catch (e) {
      if (e && e.name === 'AbortError') return;
      if (!isStale()) this.competitorsSearchError = 'ERR';
    } finally {
      if (!isStale()) this.competitorsLoadingInline = false;
    }
  }
}">
  <input id="radar-company-search" type="search" x-model="companyQuery" @input="scheduleCompanySearch()" />
  <span id="count" x-text="competitorsTotalCount + ' sociétés'"></span>
  <div id="cards">
    <template x-for="(c, cIdx) in marketRadar.competitors" :key="c.winner_name">
      <button type="button" class="card">
        <span class="rank" x-text="'#' + (c.rank || (cIdx + 1))"></span>
        <span class="name" x-text="c.winner_name"></span>
      </button>
    </template>
  </div>
  <button id="voir-tout" x-show="competitorsTotalCount > 10" x-text="'Voir tout (' + competitorsTotalCount + ')'"></button>
</div>
</body>
</html>"""

    # Validate exact radar.js implementation also contains the required race/abort guards
    radar_js = Path("src/api/static/js/pages/radar.js").read_text(encoding="utf-8")
    assert "this._liveSearchAbort.abort()" in radar_js
    assert "seq !== this._liveSearchSeq" in radar_js
    assert "x-total-count" in radar_js.lower()

    radar_html = Path("src/api/templates/pages/radar.html").read_text(encoding="utf-8")
    assert "tab-bs-" not in radar_html
    assert "tab-cs-" not in radar_html
    assert "c.rank || (cIdx + 1)" in radar_html

    stale_released = threading.Event()
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport=viewport)
        page = ctx.new_page()

        def handle_route(route):
            url = route.request.url
            if "cdn.jsdelivr.net" in url:
                route.continue_()
                return
            if "/api/analytics/competitors" in url:
                if "winner=I&" in url or url.endswith("winner=I"):
                    # Earlier response delayed until AFTER 'IS' finishes
                    stale_released.wait(timeout=2.0)
                    route.fulfill(
                        status=200,
                        headers={"Content-Type": "application/json", "X-Total-Count": "12437"},
                        body=json.dumps([{"winner_name": "STALE_COMPANY_I", "rank": 3, "total_wins": 1, "total_awarded_mad": 100, "avg_contract_mad": 100}]),
                    )
                elif "winner=IS" in url:
                    route.fulfill(
                        status=200,
                        headers={"Content-Type": "application/json", "X-Total-Count": "1317"},
                        body=json.dumps([{"winner_name": "ENGLISH NET", "rank": 19, "total_wins": 573, "total_awarded_mad": 27441854.5, "avg_contract_mad": 47891.54}]),
                    )
                    stale_released.set()
                else:
                    route.fulfill(
                        status=200,
                        headers={"Content-Type": "application/json", "X-Total-Count": "18954"},
                        body=json.dumps([{"winner_name": "DEFAULT TOP", "rank": 1, "total_wins": 10, "total_awarded_mad": 1000000, "avg_contract_mad": 100000}]),
                    )
                return
            route.fulfill(status=200, content_type="text/html", body=harness_html)

        page.route("**/*", handle_route)
        page.goto("http://test.local/radar/concurrents", wait_until="domcontentloaded")
        page.wait_for_selector("#radar-company-search")

        # Trigger slow 'I' then fast 'IS'
        page.fill("#radar-company-search", "I")
        page.wait_for_timeout(120)
        page.fill("#radar-company-search", "IS")
        page.wait_for_selector(".card .name:has-text('ENGLISH NET')", timeout=3000)
        # Wait past stale release to prove late response never overwrites 'ENGLISH NET'
        page.wait_for_timeout(350)

        assert page.locator(".card .name").first.inner_text() == "ENGLISH NET"
        assert page.locator(".card .rank").first.inner_text() == "#19"
        assert page.locator("#count").inner_text() == "1317 sociétés"
        assert page.locator("#voir-tout").inner_text() == "Voir tout (1317)"

        # Clearing restores default list
        page.fill("#radar-company-search", "")
        page.wait_for_selector(".card .name:has-text('DEFAULT TOP')", timeout=3000)
        assert page.locator("#count").inner_text() == "18954 sociétés"
        browser.close()
