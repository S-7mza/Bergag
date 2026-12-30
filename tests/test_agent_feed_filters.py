"""Offline tests for Mostachar Agent live home-page filter & product search integration."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.engine.agent.feed_filter_service import (
    _build_base_clauses,
    build_offers_url,
    expand_search_word_variants,
    merge_feed_filters,
    normalize_ao_type_value,
    normalize_category_value,
    normalize_filter_dict,
    normalize_region_value,
)
from src.engine.agent.live_voice import LIVE_VOICE_ALLOWED_TOOLS, LIVE_VOICE_CORE_TOOLS
from src.engine.agent.radar_context import format_radar_context_for_prompt, parse_radar_page_context
from src.engine.agent.tools import (
    TOOL_REGISTRY,
    NavigateToPageArgs,
    SearchAndFilterOffersArgs,
    ToolContext,
    _tool_navigate_to_page,
    _tool_search_and_filter_offers,
)


def test_filter_normalization_and_synonyms():
    assert normalize_region_value("casa") == "Casablanca"
    assert normalize_region_value("Agadir") == "Souss"
    assert normalize_region_value("all") == "all"
    assert normalize_category_value("materiel") == "Fournitures"
    assert normalize_category_value("btp") == "Travaux"
    assert normalize_ao_type_value("marché-cadre") == "cadre"
    assert normalize_ao_type_value("multi lots") == "alloti"
    assert normalize_ao_type_value("invalid_unknown_type") == "all"

    clean = normalize_filter_dict({
        "source_type": "AO",
        "status_filter": "active",
        "region": "rabat",
        "category": "fourniture",
        "urgency": ["1d", "invalid", "2w"],
        "published_within": "1w",
        "min_score": 140,
        "studio_filter": "go",
        "integrity_filter": "hide_arranged",
        "ao_type": "marché-cadre",
        "sort_by": "deadline_asc",
        "min_estimation": "100000",
        "max_estimation": -5,
    })
    assert clean["source_type"] == "ao"
    assert clean["status_filter"] == "open"
    assert clean["region"] == "Rabat"
    assert clean["category"] == "Fournitures"
    assert clean["urgency"] == "1d,2w"
    assert clean["published_within"] == "7d"
    assert clean["min_score"] == 100
    assert clean["studio_filter"] == "go"
    assert clean["integrity_filter"] == "hide_arranged"
    assert clean["ao_type"] == "cadre"
    assert clean["sort_by"] == "deadline_asc"
    assert clean["min_estimation"] == 100000.0
    assert clean["max_estimation"] is None

    variants = expand_search_word_variants("imprimante")
    assert "imprimante" in variants and "imprimantes" in variants
    lic_variants = expand_search_word_variants("licence")
    assert "license" in lic_variants and "licences" in lic_variants


def test_merge_modes_and_canonical_url():
    current = {"source_type": "ao", "region": "Rabat", "search": "serveurs", "ao_type": "cadre"}
    merged = merge_feed_filters(current, {"source_type": "bdc", "min_score": 80}, mode="merge")
    assert merged["source_type"] == "bdc"
    assert merged["region"] == "Rabat"
    assert merged["search"] == "serveurs"
    assert merged["min_score"] == 80

    replaced = merge_feed_filters(current, {"source_type": "ao", "search": "cisco"}, mode="replace")
    assert replaced["region"] == "all"
    assert replaced["ao_type"] == "all"
    assert replaced["search"] == "cisco"

    reset = merge_feed_filters(current, {"region": "Casa"}, mode="reset")
    assert reset["source_type"] == "all"
    assert reset["search"] == ""
    assert reset["region"] == "all"

    url = build_offers_url(merged)
    assert url.startswith("/app?")
    assert "source_type=bdc" in url
    assert "region=Rabat" in url
    assert "q=serveurs" in url
    assert "min_score=80" in url
    assert "ao_type=cadre" in url


def test_build_base_clauses_searches_line_items_and_deadline():
    from datetime import datetime, timezone

    clauses = _build_base_clauses(
        {"source_type": "ao", "status_filter": "open", "search": "imprimante laser"},
        now_utc=datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc),
    )
    sql = " ".join(str(c) for c in clauses)
    assert "canonical_tender_id" in sql
    assert "deadline_at" in sql
    assert "line_items.designation" in sql or "line_item" in sql.lower() or "designation" in sql
    assert "technical_specs" in sql


def test_radar_context_parses_all_feed_filters_and_formats_prompt():
    ctx = parse_radar_page_context(
        "/?source_type=ao&q=serveurs&ao_type=cadre&region=Casablanca&studio_filter=go&integrity_filter=hide_arranged&sort_by=deadline_asc&total_visible=14"
    )
    assert ctx is not None
    assert ctx["page_kind"] == "feed"
    assert ctx["filters"]["source_type"] == "ao"
    assert ctx["filters"]["search"] == "serveurs"
    assert ctx["filters"]["ao_type"] == "cadre"
    assert ctx["filters"]["region"] == "Casablanca"
    assert ctx["filters"]["studio_filter"] == "go"
    assert ctx["filters"]["integrity_filter"] == "hide_arranged"
    assert ctx["filters"]["sort_by"] == "deadline_asc"
    assert ctx["total_visible"] == 14

    prompt = format_radar_context_for_prompt(ctx)
    assert "search_and_filter_offers" in prompt
    assert "ao_type=cadre" in prompt
    assert "visible_on_screen=14" in prompt


def test_tool_registry_and_live_voice_allowlist():
    assert "search_and_filter_offers" in TOOL_REGISTRY
    assert "search_and_filter_offers" in LIVE_VOICE_ALLOWED_TOOLS
    assert "search_and_filter_offers" in LIVE_VOICE_CORE_TOOLS


@pytest.mark.asyncio
async def test_search_and_filter_offers_emits_live_vs_navigate_vs_suggest():
    fake_result = {
        "found": True,
        "total_matching": 3,
        "by_source_type": {"bdc": 1, "ao": 2},
        "applied_filters": {"source_type": "ao", "search": "imprimante", "ao_type": "cadre", "region": "Rabat"},
        "label": "AO · cadre · « imprimante » · Rabat",
        "url": "/app?source_type=ao&q=imprimante&region=Rabat&ao_type=cadre",
        "offers": [],
        "relaxation_hints": [],
    }

    with patch("src.engine.agent.feed_filter_service.query_filtered_offers", new=AsyncMock(return_value=fake_result)):
        # 1. On feed with replace -> in-place auto apply_feed_filters
        ctx_feed = ToolContext(
            tenant_id="default",
            user_id=None,
            role="admin",
            allowed_profiles=["*"],
            active_profile_slug=None,
            portal_id=None,
            lot_num=None,
            session=None,
            radar_context={"page_kind": "feed", "filters": {"source_type": "bdc"}},
        )
        out = await _tool_search_and_filter_offers(
            ctx_feed,
            SearchAndFilterOffersArgs(mode="replace", source_type="ao", search="imprimante", ao_type="cadre"),
        )
        assert out["ui_applied"] == "in_place"
        assert ctx_feed.pending_ui_actions[0]["type"] == "apply_feed_filters"
        assert ctx_feed.pending_ui_actions[0]["auto"] is True

        # 2. On feed with query_only -> suggested button (auto=False)
        ctx_q = ToolContext(
            tenant_id="default",
            user_id=None,
            role="viewer",
            allowed_profiles=["*"],
            active_profile_slug=None,
            portal_id=None,
            lot_num=None,
            session=None,
            radar_context={"page_kind": "feed", "filters": {}},
        )
        out_q = await _tool_search_and_filter_offers(
            ctx_q,
            SearchAndFilterOffersArgs(mode="query_only", search="imprimante"),
        )
        assert out_q["ui_applied"] == "suggested_button"
        assert ctx_q.pending_ui_actions[0]["type"] == "apply_feed_filters"
        assert ctx_q.pending_ui_actions[0]["auto"] is False

        # 3. Off feed (/avis/123) with replace -> navigate with full query params
        ctx_off = ToolContext(
            tenant_id="default",
            user_id=None,
            role="admin",
            allowed_profiles=["*"],
            active_profile_slug=None,
            portal_id=123,
            lot_num=None,
            session=None,
            radar_context={"page_kind": "radar_home"},
        )
        out_off = await _tool_search_and_filter_offers(
            ctx_off,
            SearchAndFilterOffersArgs(mode="replace", source_type="ao", search="imprimante"),
        )
        assert out_off["ui_applied"] == "navigate"
        assert ctx_off.pending_ui_actions[0]["type"] == "navigate"
        assert "ao_type=cadre" in ctx_off.pending_ui_actions[0]["url"]

    # 4. navigate_to_page(page='offers') preserves all extended filters
    ctx_nav = ToolContext(
        tenant_id="default",
        user_id=None,
        role="admin",
        allowed_profiles=["*"],
        active_profile_slug=None,
        portal_id=None,
        lot_num=None,
        session=None,
    )
    nav = await _tool_navigate_to_page(
        ctx_nav,
        NavigateToPageArgs(
            page="offers",
            source_type="ao",
            query="serveurs",
            region="Casablanca",
            ao_type="alloti",
            studio_filter="go",
            integrity_filter="hide_arranged",
            sort_by="deadline_asc",
        ),
    )
    assert nav["ok"] is True
    assert "region=Casablanca" in nav["url"]
    assert "ao_type=alloti" in nav["url"]
    assert "studio_filter=go" in nav["url"]
    assert "integrity_filter=hide_arranged" in nav["url"]
    assert "sort_by=deadline_asc" in nav["url"]


def test_frontend_live_filter_contracts():
    feed_js = Path("src/api/static/js/pages/feed.js").read_text(encoding="utf-8")
    for token in (
        "qs.get('studio_filter')",
        "qs.get('integrity_filter')",
        "qs.get('sort_by')",
        "qs.get('buyer_id')",
        "getAgentFilterSnapshot()",
        "async applyAgentFilters(",
    ):
        assert token in feed_js

    chat_js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    for token in (
        'action.type === "apply_feed_filters"',
        "vm.applyAgentFilters(",
        "Appliquer ces filtres",
        "data-undo-filters",
        "window.BergagGetLivePageCtx = getCurrentPageCtx;",
    ):
        assert token in chat_js

    voice_js = Path("src/api/static/js/components/agent_live_voice.js").read_text(encoding="utf-8")
    assert "window.BergagGetLivePageCtx" in voice_js


def test_mobile_peek_contracts():
    css = Path("src/api/static/css/agent_chat.css").read_text(encoding="utf-8")
    assert "#bergag-agent-panel.is-peek" in css
    assert "height: 64px !important;" in css
    assert "68px + max(0.5rem, env(safe-area-inset-bottom, 0px))" in css
    assert "82px + max(0.5rem, env(safe-area-inset-bottom, 0px))" in css
    assert "prefers-reduced-motion: reduce" in css

    chat_js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    assert "function enterMobilePeek(" in chat_js
    assert "input?.blur()" in chat_js
    assert "getSheetCollapseLabel()" in chat_js
    assert "Réduire vers les offres" in chat_js
    assert "undo_filter" in chat_js
    assert "data-peek-results" in chat_js

    feed_js = Path("src/api/static/js/pages/feed.js").read_text(encoding="utf-8")
    assert "feed-mobile-results-anchor" in feed_js
    index_html = Path("src/api/templates/index.html").read_text(encoding="utf-8")
    assert 'id="feed-mobile-results-anchor"' in index_html
