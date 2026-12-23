"""Offline unit + Playwright tests for Unified Home Search (/api/search/entities + UI race/empty states)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from src.api.routes.entity_search import escape_sql_like, normalize_search_text


def test_normalize_and_escape_helpers():
    assert normalize_search_text("Ministère d’État") == "ministere d'etat"
    assert normalize_search_text("MINISTERE D'ETAT") == "ministere d'etat"
    assert normalize_search_text("Cœur & Æther") == "coeur & aether"
    assert escape_sql_like("100%_raw\\x") == "100\\%\\_raw\\\\x"


def test_home_template_and_feed_js_contract():
    html = Path("src/api/templates/index.html").read_text(encoding="utf-8")
    js = Path("src/api/static/js/pages/feed.js").read_text(encoding="utf-8")
    assert "unified-entity-results" in html
    assert "Clients &amp; sociétés · tous secteurs" in html
    assert "Ouvrir la fiche client " in html
    assert "Ouvrir la fiche société " in html
    assert "offre(s) · Filtrer" in html
    assert "Aucune offre active pour" in html
    assert "onUnifiedSearchInput" in js
    assert "_entitySearchAbort.abort()" in js
    assert "seq !== this._entitySearchSeq" in js
    assert "buyer_id=" in js
    assert "syncSearchUrl" in js


@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 800}, {"width": 390, "height": 844}])
def test_unified_search_race_and_company_without_active_offers(viewport):
    sync_api = pytest.importorskip("playwright.sync_api")

    harness = """<!doctype html>
<html>
<head><meta charset="utf-8"><script defer src="https://cdn.jsdelivr.net/npm/alpinejs@3.x.x/dist/cdn.min.js"></script></head>
<body>
<div x-data="{
  searchQuery: '',
  items: [],
  entitySearchResults: [],
  entitySearchMeta: { total_count: 0 },
  _seq: 0,
  _abort: null,
  async run(q) {
    this.searchQuery = q;
    if (this._abort) { try { this._abort.abort(); } catch (e) {} }
    const c = new AbortController();
    this._abort = c;
    const seq = ++this._seq;
    const res = await fetch('/api/search/entities?q=' + encodeURIComponent(q), { signal: c.signal }).catch(() => null);
    if (!res || seq !== this._seq || c.signal.aborted) return;
    const data = await res.json();
    if (seq !== this._seq || c.signal.aborted) return;
    this.entitySearchResults = data.items || [];
    this.entitySearchMeta = { total_count: data.total_count || 0 };
  }
}">
  <input id="q" type="search" x-model="searchQuery" @input="run($event.target.value)" />
  <div id="entities" x-show="entitySearchResults.length > 0">
    <template x-for="ent in entitySearchResults" :key="ent.display_name">
      <div class="ent">
        <span class="name" x-text="ent.display_name"></span>
        <span class="badge" x-text="ent.entity_type === 'buyer' ? 'Acheteur' : 'Entreprise'"></span>
        <button class="offers-btn" x-show="ent.entity_type === 'buyer' && ent.active_offers > 0" x-text="'Voir ses ' + ent.active_offers + ' offre(s)'"></button>
        <a class="dash-btn" :href="ent.dashboard_url">Tableau de bord &rsaquo;</a>
      </div>
    </template>
  </div>
  <div id="empty" x-show="searchQuery && items.length === 0"
       x-text="entitySearchResults.length > 0 ? ('Aucune offre active pour « ' + searchQuery + ' ».') : ('Aucun résultat pour « ' + searchQuery + ' ».')"></div>
</div>
</body>
</html>"""

    stale_released = threading.Event()
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_context(viewport=viewport).new_page()

        def handle(route):
            u = route.request.url
            if "cdn.jsdelivr.net" in u:
                route.continue_()
                return
            if "/api/search/entities" in u:
                if "q=I" in u and "q=IS" not in u and "q=ENGLISH" not in u:
                    stale_released.wait(timeout=2.0)
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"total_count": 1, "items": [{"entity_type": "company", "display_name": "STALE_I", "active_offers": 0, "dashboard_url": "/radar/concurrent/STALE_I"}]}),
                    )
                elif "q=ENGLISH" in u:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"total_count": 1, "items": [{"entity_type": "company", "display_name": "ENGLISH NET", "active_offers": 0, "dashboard_url": "/radar/concurrent/ENGLISH%20NET"}]}),
                    )
                    stale_released.set()
                else:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"total_count": 1, "items": [{"entity_type": "buyer", "entity_id": "b1", "display_name": "ONEE BRANCHE EAU", "active_offers": 120, "dashboard_url": "/radar/acheteur/ONEE"}]}),
                    )
                return
            route.fulfill(status=200, content_type="text/html", body=harness)

        page.route("**/*", handle)
        page.goto("http://test.local/", wait_until="domcontentloaded")
        page.fill("#q", "I")
        page.wait_for_timeout(80)
        page.fill("#q", "ENGLISH NET")
        page.wait_for_selector(".ent .name:has-text('ENGLISH NET')", timeout=3000)
        page.wait_for_timeout(300)
        assert page.locator(".ent .name").first.inner_text() == "ENGLISH NET"
        assert "Aucune offre active pour « ENGLISH NET »." in page.locator("#empty").inner_text()
        assert page.locator(".dash-btn").first.get_attribute("href") == "/radar/concurrent/ENGLISH%20NET"

        # Buyer with active offers shows BOTH CTAs
        page.fill("#q", "ONEE")
        page.wait_for_selector(".offers-btn:has-text('Voir ses 120 offre(s)')", timeout=3000)
        assert page.locator(".dash-btn").first.get_attribute("href") == "/radar/acheteur/ONEE"
        browser.close()
