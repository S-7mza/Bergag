"""Contract tests for Slice 1D: Mobile-first chat UI, BiDi safety, Trust UX, and stream resilience."""

from pathlib import Path


DRAWER_PATH = Path("src/api/templates/partials/agent_chat_drawer.html")
JS_PATH = Path("src/api/static/js/components/agent_chat.js")
OFFER_PAGE_PATH = Path("src/api/templates/pages/offer_analysis.html")


def test_mobile_first_drawer_invariants():
    html = DRAWER_PATH.read_text(encoding="utf-8")
    # Full-screen sheet on mobile, 100dvh, safe-area insets
    assert "100dvh" in html
    assert "safe-area-inset-top" in html
    assert "safe-area-inset-bottom" in html
    # Sticky mobile launcher & >= 44px touch targets
    assert "bergag-agent-mobile-bar" in html
    assert "min-h-[44px]" in html
    # Textarea >= 16px prevents iOS auto-zoom, dir="auto", no forced lang
    assert 'dir="auto"' in html
    assert "font-size: 16px" in html
    # Lot + Sector Profile context selectors in header
    assert "bergag-agent-lot-select" in html
    assert "bergag-agent-profile-select" in html
    # Trust UX & expandable sources
    assert "Indicatif — ne constitue pas un avis juridique" in html
    assert "Sources utilisées" in html
    # Bottom sheet citations with "Ouvrir dans le DCE"
    assert "bergag-citation-sheet" in html
    assert "Ouvrir dans le DCE" in html
    assert "rounded-t-2xl" in html


def test_agent_chat_js_bidi_resilience_and_security():
    js = JS_PATH.read_text(encoding="utf-8")
    # visualViewport keyboard handling
    assert "visualViewport" in js
    # Resumable / flaky network handling
    assert "idempotency_key" in js
    assert "visibilitychange" in js
    assert "localStorage" in js
    assert "viewport_hint" in js
    # BiDi / RTL amount & date isolation
    assert '<bdi dir="ltr">' in js
    assert "wrapBidiTokens" in js
    # XSS & image stripping
    assert "escapeHtml" in js
    assert "noImg" in js
    # Sends active lot & sector profile slug
    assert "active_profile_slug" in js
    assert "lot_num" in js


def test_offer_analysis_includes_drawer_and_script():
    tpl = OFFER_PAGE_PATH.read_text(encoding="utf-8")
    base = Path("src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    assert 'extends "layouts/base.html"' in tpl
    assert 'partials/agent_chat_drawer.html' in base
    drawer = DRAWER_PATH.read_text(encoding="utf-8")
    assert '/static/js/components/agent_chat.js' in drawer
