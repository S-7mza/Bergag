"""Contract & regression tests for Bergag Analysis Engine + Moustashar AI Redesign (R0–R3)."""

from pathlib import Path
from src.api.main import app


def test_r0_silent_bug_fixes_in_source():
    prof = Path("src/engine/agent/profile_context.py").read_text(encoding="utf-8")
    assert "overall_score" in prof
    assert "final_score" not in prof

    chat = Path("src/api/routes/agent_chat.py").read_text(encoding="utf-8")
    assert 'getattr(ao, "lots"' in chat
    assert "lots_json" not in chat

    tools = Path("src/engine/agent/tools.py").read_text(encoding="utf-8")
    assert "caution_provisoire_mad" in tools
    assert "is_alloti" in tools
    assert "lots_count" in tools

    paths = set(app.openapi()["paths"].keys())
    assert "/api/tenders/{portal_id}/ai-v3/history" in paths
    assert "/api/ao/{portal_id}/ai-v3/history" in paths


def test_r0_markdown_strict_image_and_host_guard():
    md = Path("src/api/static/js/core/markdown.js").read_text(encoding="utf-8")
    assert "allowImages" in md
    assert "allowedHosts" in md
    assert "if (_renderOpts.allowImages === false) return '';" in md


def test_r1_offer_analysis_redesign_invariants():
    html = Path("src/api/templates/pages/offer_analysis.html").read_text(encoding="utf-8")
    js = Path("src/api/static/js/pages/offer_analysis.js").read_text(encoding="utf-8")

    # 3-level header + real history + guarded NO-GO
    assert "versionHistory" in html
    assert "nogoModalOpen" in html
    assert "Préparer malgré tout" in html
    assert "Vérifier l'éligibilité" in html
    # Human-formatted Casablanca deadline
    assert "formattedDeadline" in html
    assert "Africa/Casablanca" in js
    # Light + dark surface tokens
    assert "bg-analysis-card" in html
    assert "bg-analysis-inset" in html
    # Grouped KPI dashboard with formula tooltips
    assert "ms-kpi-grid" in html
    assert "ms-tooltip-body" in html
    # 4-category non-contradictory issue architecture
    assert "1. Blocages durs" in html
    assert "2. Points à vérifier" in html
    assert "3. Risques commerciaux" in html
    # Verify real getters exist in JS
    assert "hardBlockersList" in js
    assert "verificationItemsList" in js
    assert "commercialRisksList" in js


def test_r2_r3_moustashar_svg_motion_and_workspace():
    svg_tpl = Path("src/api/templates/partials/moustashar_avatar.html").read_text(encoding="utf-8")
    css = Path("src/api/static/css/moustashar.css").read_text(encoding="utf-8")
    drawer = Path("src/api/templates/partials/agent_chat_drawer.html").read_text(encoding="utf-8")
    js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")

    # Lightweight inline SVG (<= 6 KB), signature moustache & motion groups
    assert len(svg_tpl.encode("utf-8")) <= 6144
    assert "ms-moustache" in svg_tpl
    assert "ms-head" in svg_tpl
    assert "ms-pupils" in svg_tpl
    assert "ms-ring" in svg_tpl

    # All core states + reduced-motion accessibility
    for st in ("is-idle", "is-listening", "is-thinking", "is-researching", "is-comparing", "is-ready", "is-uncertain"):
        assert f".{st}" in css
    assert "prefers-reduced-motion: reduce" in css

    # Rebranded header + expand button + avatar wired
    assert "MOUSTASHAR AI" in drawer
    assert "Votre conseiller marchés publics" in drawer
    assert "partials/moustashar_avatar.html" in drawer
    assert "bergag-agent-expand-btn" in drawer
    assert "moustashar.css" in drawer

    # JS state machine wired cleanly
    assert "setMoustasharState" in js
    assert "is-listening" in js
    assert "is-thinking" in js
    assert "is-uncertain" in js
    assert "expandBtn" in js
