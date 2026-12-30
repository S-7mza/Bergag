"""Offline tests for smart-back, ← Liste separation from /radar, and tender-step loop prevention."""

from __future__ import annotations

from pathlib import Path


def test_ux_feedback_separates_feed_url_from_radar():
    js = Path("src/api/static/js/core/ux_feedback.js").read_text(encoding="utf-8")
    assert "const FEED_PATHS = ['/', '/app'];" in js
    assert "bergag_last_feed_url" in js
    assert "window.bergagGetLastFeedUrl" in js
    # Only feed paths write bergag_last_feed_url (radar/pipeline never overwrite Liste target)
    write_idx = js.index("sessionStorage.setItem('bergag_last_feed_url'")
    block = js[max(0, write_idx - 120) : write_idx]
    assert "if (isFeedPath(p))" in block
    # data-return-list must call bergagGetLastFeedUrl (never raw bergag_last_list_url from /radar)
    rl_idx = js.index("if (anchor.hasAttribute('data-return-list'))")
    rl_block = js[rl_idx : rl_idx + 350]
    assert "window.bergagGetLastFeedUrl(" in rl_block


def test_ux_feedback_prevents_detail_analysis_prep_ping_pong():
    js = Path("src/api/static/js/core/ux_feedback.js").read_text(encoding="utf-8")
    assert "bergag_nav_origin_map" in js
    assert "extractTenderId(originPath) === String(portalId)" in js
    assert "refIsSameTenderStep" in js
    assert "data-tender-step-link" in js
    assert "window.location.replace(url.pathname + url.search + url.hash)" in js


def test_templates_wire_data_tender_step_link_and_cache_bust():
    ws_bar = Path("src/api/templates/partials/tender_workspace_bar.html").read_text(encoding="utf-8")
    assert ws_bar.count("data-tender-step-link") >= 3
    assert "data-return-list" in ws_bar

    oa = Path("src/api/templates/pages/offer_analysis.html").read_text(encoding="utf-8")
    assert "data-tender-step-link" in oa

    prep = Path("src/api/templates/pages/dossier_prep.html").read_text(encoding="utf-8")
    assert prep.count("data-tender-step-link") >= 2

    base = Path("src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    assert "ux_feedback.js?v=20261230c" in base


def test_documents_hub_always_has_loop_free_back_button():
    ux_js = Path("src/api/static/js/core/ux_feedback.js").read_text(encoding="utf-8")
    assert "bergag_documents_origin_url" in ux_js
    assert "window.bergagGetDocumentsOriginUrl" in ux_js
    assert "window.bergagDocumentsBackLabel" in ux_js
    assert "isDocumentsPath(curPath)" in ux_js

    hub_js = Path("src/api/static/js/documents_hub.js").read_text(encoding="utf-8")
    assert "_explicitReturnTo" in hub_js
    assert "this.navigateTab(tab, { replace: true });" in hub_js
    assert "bergagGetDocumentsOriginUrl" in hub_js
    assert "goBack(event)" in hub_js

    hub_html = Path("src/api/templates/pages/documents_hub.html").read_text(encoding="utf-8")
    assert 'data-smart-back' in hub_html
    assert '@click="goBack($event)"' in hub_html
    assert 'x-show="returnToUrl"' not in hub_html
    assert "documents_hub.js?v=20261230c" in hub_html
