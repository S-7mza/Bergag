"""Offline unit and API contract tests for hybrid automatic Gemini offer analysis."""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.api.auth import User, get_current_user
from src.api.main import app
from src.database.session import get_db_session
from src.engine.ai_proposals import extract_ai_proposals
from src.engine.ai_quota import casablanca_day_bounds, resolve_tenant_ai_auto_policy
from src.engine.ai_runner import (
    build_api_analysis_payload,
    compute_content_hash,
    estimate_cost_usd,
    format_structured_result_to_brief,
    mask_api_key,
    merge_runtime_config,
    parse_api_json,
    select_model,
)
from src.models.ai_auto import DEFAULT_AI_RUNTIME_CONFIG


def test_casablanca_day_bounds_and_policy_override():
    day_key, start_utc, reset_utc, ttl = casablanca_day_bounds(datetime(2026, 12, 19, 23, 30, tzinfo=timezone.utc))
    assert day_key == "2026-12-20" or day_key == "2026-12-19"
    assert reset_utc > start_utc
    assert 60 <= ttl <= 86400

    p_default = resolve_tenant_ai_auto_policy(None, global_enabled=True, global_daily_limit=2)
    assert p_default["enabled"] is True and p_default["daily_limit"] == 2

    p_override = resolve_tenant_ai_auto_policy({"ai_auto": {"daily_limit": 5}}, global_enabled=True, global_daily_limit=2)
    assert p_override["enabled"] is True and p_override["daily_limit"] == 5

    p_disabled = resolve_tenant_ai_auto_policy({"ai_auto": {"enabled": False, "daily_limit": 10}}, global_enabled=True, global_daily_limit=2)
    assert p_disabled["enabled"] is False

    p_global_off = resolve_tenant_ai_auto_policy({"ai_auto": {"enabled": True}}, global_enabled=False, global_daily_limit=2)
    assert p_global_off["enabled"] is False


def test_model_routing_cost_and_key_masking():
    cfg = merge_runtime_config(DEFAULT_AI_RUNTIME_CONFIG)
    assert select_model("bdc", 120000.0, cfg) == "gemini-3.5-flash-lite"
    assert select_model("bdc", 750000.0, cfg) == "gemini-3.5-flash-lite"
    assert select_model("ao", 100000.0, cfg) == "gemini-3.5-flash-lite"

    # Verified 2026-12-28 pricing for gemini-3.5-flash-lite ($0.30 in / $2.50 out incl. thinking)
    c_no_think = estimate_cost_usd("gemini-3.5-flash-lite", 6000, 1800, 0, cfg)
    c_with_think = estimate_cost_usd("gemini-3.5-flash-lite", 6000, 1800, 1000, cfg)
    assert c_no_think == pytest.approx(0.00630, abs=1e-5)
    assert c_with_think == pytest.approx(0.00880, abs=1e-5)

    assert mask_api_key("AIzaSyDUMMYKEY123456") == "····3456"
    assert mask_api_key("") == ""


def test_compact_payload_budget_and_proposal_compatibility():
    from src.engine.ai_runner import _filter_comparables_band, compute_deterministic_economics

    tender = SimpleNamespace(
        portal_id=433086,
        reference="BDC/12/2026",
        title="Fourniture de postes informatiques et écrans LED",
        execution_location="Rabat",
        deadline_at="25/12/2026 15:00",
        line_items=[
            SimpleNamespace(designation="PC Bureau Core i7 16Go RAM 512Go SSD", quantity=5, unit="U", warranty_required="36 mois", extracted_brand="Dell/HP"),
            SimpleNamespace(designation="Ecran 27 pouces IPS FHD", quantity=5, unit="U", warranty_required="24 mois", extracted_brand=""),
        ],
    )
    dce_bundle = {
        "files_included": [
            {
                "filename": "CPS.pdf",
                "role": "cps",
                "text": "Scanné avec CamScanner\nOujda, le 18 DEC, 2076\n\nArticle 1 : Objet du marché.\n\n" + ("Blabla administratif générique. " * 250) + "\n\nArticle 9 : Caution provisoire 5 000 DH et garantie 36 mois obligatoire.",
            }
        ]
    }
    sim_data = {
        "similar_awards": [
            {"winner_name": "ROCHE", "amount_ttc": 5939, "title": "Consommables", "devis_received_count": 5},
            {"winner_name": "VALORIT", "amount_ttc": 9506, "title": "Consommables", "devis_received_count": 5},
            {"winner_name": "STERIFIL", "amount_ttc": 14029, "title": "Consommables", "devis_received_count": 7},
            {"winner_name": "HOSPITAL", "amount_ttc": 440255, "title": "Gros lot hôpital", "devis_received_count": 12},
        ]
    }
    kept, discarded, band = _filter_comparables_band(sim_data["similar_awards"])
    assert discarded == 1 and len(kept) == 3 and band == (5939.0, 14029.0)

    payload, dce_digest = build_api_analysis_payload(
        tender=tender,
        source_type="bdc",
        ao_detail=None,
        buyer_name="Ministère Test",
        dce_bundle=dce_bundle,
        similarity_data=sim_data,
        profile=None,
        target_margin_pct=25.0,
        max_input_chars=2400,
    )
    assert len(payload) <= 2400
    assert "PC Bureau Core i7" in payload
    assert "Caution provisoire" in payload
    assert "CamScanner" not in payload
    assert "2076" in payload and "CONFLITS_OCR_DETECTES" in payload
    assert "COMPARABLES_ECARTES: 1" in payload
    assert "PIECES_ABSENTES:" in payload
    assert dce_digest and dce_digest != "no_dce"
    assert compute_content_hash(433086, dce_digest, "it_hardware", 20.0) == compute_content_hash(433086, dce_digest, "it_hardware", 20.0)

    # Schema v2 LLM output (no arithmetic, no verdict — Python computes economics & verdict)
    raw_json = """```json
    {
      "blockers": [],
      "lines": [
        {"n": 1, "pack_unit": "unité", "units_per_pack": 1, "spec_norm": "PC i7 16Go/512Go", "ambiguities": [], "assumed": "PC standard", "docs_required": [], "pu_ht_min": 6800, "pu_ht_likely": 7200, "pu_ht_max": 7600, "basis": "Prix catalogue distributeur", "source": "connaissance_marche", "confidence": "moyenne", "needs_quote": false},
        {"n": 2, "pack_unit": "unité", "units_per_pack": 1, "spec_norm": "Ecran 27 IPS FHD", "ambiguities": [], "assumed": "27 pouces", "docs_required": [], "pu_ht_min": 1300, "pu_ht_likely": 1400, "pu_ht_max": 1500, "basis": "Prix moyen marché", "source": "connaissance_marche", "confidence": "moyenne", "needs_quote": false}
      ],
      "conflicts": [],
      "coverage": {"files_read": ["CPS.pdf"], "gaps": ["RC"]},
      "gate_inputs": {"profile_match": "oui", "regulatory_risk": "faible", "timeline_feasible": true},
      "reasons": ["Bande cohérente et marge positive"],
      "checklist": ["Vérifier garantie 36 mois"]
    }
    ```"""
    parsed = parse_api_json(raw_json)
    cfg = merge_runtime_config(DEFAULT_AI_RUNTIME_CONFIG)
    econ = compute_deterministic_economics(parsed, config=cfg, tender=tender, payment_days=120, avg_bidders=5.0, days_left=5.0, target_margin_pct=25.0)
    assert econ["cost_likely_ht"] == 43000.0
    assert econ["verdict"] == "GO"
    assert econ["ev_mad"] > 0

    brief_md = format_structured_result_to_brief(parsed, "gemini-3.5-flash-lite", econ=econ)
    proposals = extract_ai_proposals(
        summary=brief_md,
        current_pricing={"line_items": [{"item_order": 1, "designation": "PC Bureau", "quantity": 5, "unit_cost_ht": 8000}]},
        current_study={},
        current_tender={"portal_id": 433086, "match_score": 80.0, "decision_verdict": "CONSIDER", "references_requises": []},
    )
    assert proposals["has_proposals"] is True
    assert proposals["detected_verdict"] == "GO"


def test_ai_auto_status_rbac_and_manual_fallback():
    async def _override_db():
        mock_sess = AsyncMock()
        r_none = MagicMock()
        r_none.scalar_one_or_none.return_value = None
        r_zero = MagicMock()
        r_zero.scalar.return_value = 0
        mock_sess.execute = AsyncMock(side_effect=[r_none, r_none, r_zero, r_none, r_none, r_none, r_none, r_zero, r_none])
        yield mock_sess

    analyst = User(
        id="u-analyst",
        email="analyst@co.ma",
        username="analyst",
        full_name="Analyst",
        role="analyst",
        title="Analyst",
        avatar_color="#10b981",
        permissions=["view:feed"],
        is_platform_admin=False,
    )
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_user] = lambda: analyst
    try:
        client = TestClient(app)
        with patch("src.api.routes.ai_auto.settings") as mock_settings:
            mock_settings.gemini_api_key = ""
            st = client.get("/api/tenders/433086/ai-auto/status")
            assert st.status_code == 200, st.text
            assert st.json()["available"] is False
            assert st.json()["reason"] == "no_key"

            run = client.post("/api/tenders/433086/ai-auto/run", json={})
            assert run.status_code == 200, run.text
            assert run.json()["success"] is False
            assert run.json()["fallback"] == "manual"
            assert run.json()["reason"] == "no_key"

        # Non-platform-admin blocked from global AI config
        cfg_res = client.put("/api/admin/ai-config", json={"enabled": True})
        assert cfg_res.status_code == 403
    finally:
        app.dependency_overrides.clear()

    root = Path(__file__).resolve().parents[1]
    js = (root / "src/api/static/js/components/radar_dossiers.js").read_text(encoding="utf-8")
    html = (root / "src/api/templates/partials/expert_prompt_tools.html").read_text(encoding="utf-8")
    avis_html = (root / "src/api/templates/pages/avis_detail.html").read_text(encoding="utf-8")
    assert "runAutoAnalysis()" in js and "fetchAiAutoStatus()" in js
    assert "Analyse automatique Bergag" in html
    assert "Mode manuel (votre IA locale)" in html
    assert "radar_dossiers.js?v=20261220d" in avis_html
