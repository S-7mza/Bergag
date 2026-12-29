"""Phase 4 offline tests: global comeback pill, notifications, public DCE reference+buyer match,
RFC 5545 `.ics` deadline export, non-blocking single prompt, and iOS Home-Screen hint.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from src.engine.v3.public_dce_cache import (
    build_tender_deadline_ics,
    verify_public_dce_matches_notice,
)


def test_verify_public_dce_matches_reference_and_buyer():
    dce_ok = (
        "ROYAUME DU MAROC. Office National de Sécurité Sanitaire des Produits Alimentaires (ONSSA). "
        "Appel d'offres ouvert national sur offres de prix N° 1/2027 relatif à la plateforme IA."
    )
    res_ok = verify_public_dce_matches_notice(
        dce_ok,
        expected_reference="01/2027",
        expected_buyer="Office National de Sécurité Sanitaire des Produits Alimentaires",
    )
    assert res_ok["verified"] is True
    assert res_ok["reference_matched"] is True
    assert res_ok["buyer_matched"] is True

    res_wrong_ref = verify_public_dce_matches_notice(
        dce_ok,
        expected_reference="97/2026",
        expected_buyer="Office National de Sécurité Sanitaire des Produits Alimentaires",
    )
    assert res_wrong_ref["verified"] is False
    assert res_wrong_ref["reference_matched"] is False

    res_wrong_buyer = verify_public_dce_matches_notice(
        dce_ok,
        expected_reference="1/2027",
        expected_buyer="Administration des Douanes et Impôts Indirects",
    )
    assert res_wrong_buyer["verified"] is False
    assert res_wrong_buyer["buyer_matched"] is False


def test_build_tender_deadline_ics_rfc5545():
    ics = build_tender_deadline_ics(
        portal_id=10001073457,
        title="Plateforme souveraine IA",
        deadline_at=datetime(2027, 1, 12, 10, 0, tzinfo=timezone.utc),
        buyer_name="ONSSA",
        source_type="ao",
        detail_url="https://bergag.nexenflow.com/dossier/10001073457/analyse",
    )
    assert "BEGIN:VCALENDAR" in ics
    assert "END:VCALENDAR" in ics
    assert "DTSTART:20270112T100000Z" in ics
    assert "BEGIN:VALARM" in ics
    assert "TRIGGER:-P1D" in ics
    assert "AO #10001073457" in ics


def test_phase4_routes_pill_notifications_and_non_blocking_prompt():
    from src.api.routes.ai_auto import router

    paths = {getattr(r, "path", "") for r in router.routes}
    assert "/api/ai-auto/runs/active" in paths
    assert "/api/tenders/{portal_id}/calendar.ics" in paths
    assert "/api/ao/{portal_id}/calendar.ics" in paths

    base = Path("src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    assert "/api/ai-auto/runs/active" in base
    assert "isAnalysePage()" in base
    assert "Analyse arrêtée — Reprendre" in base

    sr = Path("src/engine/v3/server_run.py").read_text(encoding="utf-8")
    assert "async def _notify_run_finished(" in sr
    assert "send_plain_email" in sr
    assert "verify_public_dce_matches_notice" in sr

    oa_html = Path("src/api/templates/pages/offer_analysis.html").read_text(encoding="utf-8")
    oa_js = Path("src/api/static/js/pages/offer_analysis.js").read_text(encoding="utf-8")
    assert "optionalQuickPrompt" in oa_html and "optionalQuickPrompt" in oa_js
    assert "calendar.ics" in oa_html
    assert "showIosPushHint" in oa_html and "showIosPushHint" in oa_js
