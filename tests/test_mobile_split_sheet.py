"""Tests for mobile 3-position split sheet (Phases 2-6)."""

from pathlib import Path

from src.engine.agent.orchestrator import _detect_nav_ui_action, _is_explicit_launch_analysis


def test_detect_nav_ui_action_is_navigation_only_and_explicit():
    act = _detect_nav_ui_action("montre moi le chiffrage et les prix", 433839)
    assert act is not None
    assert act["type"] == "navigate_sheet"
    assert act["state"] == "split"
    assert act["target"] == "annex-pricing-card"

    act_dz = _detect_nav_ui_action("werini tableau dyal BPDE", 433839)
    assert act_dz is not None and act_dz["type"] == "navigate_sheet"

    # Must NOT fire without an offer or without explicit show/open intent
    assert _detect_nav_ui_action("montre moi les prix", None) is None
    assert _detect_nav_ui_action("quel est le prix de cet écran ?", 433839) is None
    assert _detect_nav_ui_action("je postule sur cette offre", 433839) is None


def test_split_sheet_phases_2_to_6_present_in_templates_and_js():
    js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    drawer = Path("src/api/templates/partials/agent_chat_drawer.html").read_text(encoding="utf-8")
    bar = Path("src/api/templates/partials/offer_decision_bar.html").read_text(encoding="utf-8")

    # Phase 2: iOS Safari visualViewport offsetTop + scroll listener
    assert "vv.offsetTop" in js
    assert 'addEventListener("scroll", syncDockAndViewport)' in js
    # Phase 3: citation -> split sheet auto-link
    assert "resolveCitationTargetId" in js
    assert "bergag-cit-show-in-avis" in drawer
    # Phase 4: unread "Réponse prête" badge while closed
    assert "bergag-agent-mobile-unread" in drawer
    assert "bergag:open-mobile-menu" in drawer
    assert "Réponse prête" in js
    # Phase 6: live J-x deadline & comparatif gap warning
    assert "Échéance J-" in js
    assert "Écart " in js and "à vérifier" in js
    # Direct inline analysis launch & progress card
    assert "function startAnalysisInline" in js
    assert 'action.type === "start_analysis"' in js


def test_explicit_launch_analysis_matcher():
    for msg in ("lancez l'analyse", "Lancer l'étude IA", "run analysis", "dir l'analyse", "شغل التحليل"):
        assert _is_explicit_launch_analysis(msg) is True
    for msg in ("quel est l'objet de cet avis ?", "explique les risques", "je postule"):
        assert _is_explicit_launch_analysis(msg) is False
