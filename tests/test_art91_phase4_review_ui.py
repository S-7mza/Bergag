"""Phase 4 tests: save-time YAML lint gate, /art91-mappings/review endpoint, and Admin/Radar UI markers."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from fastapi.testclient import TestClient

from src.api.auth import User, get_current_user
from src.database.session import get_db_session
from src.api.main import app
from src.engine import art91_mapping


def _admin_user() -> User:
    return User(
        id="adm-p4",
        email="admin@bergag.ma",
        full_name="Admin",
        title="Admin",
        role="admin",
        avatar_color="#6366f1",
        permissions=["*"],
        is_active=True,
        is_platform_admin=True,
    )


def test_put_art91_mappings_enforces_linter_at_save_time(tmp_path, monkeypatch):
    tmp_yaml = tmp_path / "art91_mappings.yaml"
    tmp_yaml.write_text(
        'version: "2026.12.annexe4.v7"\n'
        'annexe4_catalog:\n'
        '  annexe4_fourn_it_logiciels:\n'
        '    macro_category: "Fournitures"\n'
        '    label: "IT"\n'
        'legal_natures: {}\n'
        'authority_scopes: {}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(art91_mapping, "DEFAULT_MAPPINGS_PATH", tmp_yaml)
    monkeypatch.setattr(art91_mapping, "RUNTIME_MAPPINGS_PATH", tmp_path / "runtime_art91.yaml")
    art91_mapping.load_art91_mappings.cache_clear()

    app.dependency_overrides[get_current_user] = _admin_user
    try:
        client = TestClient(app)
        bad_yaml = (
            'version: "2026.12.annexe4.v7"\n'
            'annexe4_catalog:\n'
            '  annexe4_fourn_it_logiciels:\n'
            '    macro_category: "Fournitures"\n'
            '    label: "IT"\n'
            '    line_item_signals:\n'
            '      strong: ["ordinateur"]\n'
            '    line_item_exclusions: ["ordinateur"]\n'
            'legal_natures: {}\n'
        )
        res = client.put("/api/profiles/art91-mappings", json={"yaml_content": bad_yaml})
        assert res.status_code == 400
        assert "both signals" in res.json()["detail"] or "invalide" in res.json()["detail"]
    finally:
        app.dependency_overrides.clear()
        art91_mapping.load_art91_mappings.cache_clear()


def test_art91_review_queue_endpoint_and_ui_markers():
    art91_mapping.load_art91_mappings.cache_clear()
    aw_id = uuid.uuid4()
    row_ambig = SimpleNamespace(
        id=aw_id,
        tender_id=501,
        reference="55/2026",
        buyer_name_raw="COMMUNE CASABLANCA",
        title_raw="Fourniture de matériel informatique et fourniture de bureau",
        amount_ttc=180_000.0,
        legal_nature_code=None,
        legal_nature_source=None,
        legal_nature_score=None,
        legal_nature_margin=None,
        legal_nature_runner_up=None,
        legal_nature_match_status=None,
        main_category="Fournitures",
    )
    res_rows = MagicMock()
    res_rows.all.return_value = [row_ambig]
    res_li = MagicMock()
    res_li.all.return_value = [(501, "Ordinateur portable et ramettes papier A4", "")]

    call_n = {"i": 0}

    async def _fake_exec(stmt, *args, **kwargs):
        i = call_n["i"]
        call_n["i"] += 1
        return res_rows if i == 0 else res_li

    fake_session = AsyncMock()
    fake_session.execute = AsyncMock(side_effect=_fake_exec)

    async def _override_db():
        yield fake_session

    app.dependency_overrides[get_current_user] = _admin_user
    app.dependency_overrides[get_db_session] = _override_db
    try:
        client = TestClient(app)
        r_rev = client.get("/api/profiles/art91-mappings/review")
        assert r_rev.status_code == 200
        body = r_rev.json()
        assert body["scanned"] == 1
        assert len(body["items"]) == 1
        assert body["items"][0]["award_id"] == str(aw_id)
        assert body["items"][0]["multi_nature_flag"] is True or body["items"][0]["match_status"] == "review"

        # Verify NDJSON streaming endpoint for Cas Ambigus
        import json as _json
        call_n["i"] = 0
        r_stream = client.get("/api/profiles/art91-mappings/review/stream")
        assert r_stream.status_code == 200
        evts = [_json.loads(ln) for ln in r_stream.text.splitlines() if ln.strip()]
        assert any(e.get("type") == "progress" and 0 < e.get("pct", 0) < 100 for e in evts)
        done_evts = [e for e in evts if e.get("type") == "complete"]
        assert len(done_evts) == 1
        assert done_evts[0]["pct"] == 100
        assert done_evts[0]["data"]["scanned"] == 1
        assert len(done_evts[0]["data"]["items"]) == 1

        admin_html = client.get("/admin/profils").text
        assert "art91Tab = 'review'" in admin_html
        assert "loadArt91Review()" in admin_html
        assert "art91ReviewProgress" in admin_html
        assert "confirmArt91ReviewItem(rv" in admin_html
        assert "confirmArt91UnclassifiedNearest(u)" in admin_html
        assert "Plus proche :" in admin_html

        admin_js = client.get("/static/js/pages/admin_profiles.js").text
        assert "/api/profiles/art91-mappings/review/stream" in admin_js
        assert "_runArt91NdjsonStream" in admin_js

        radar_html = client.get("/radar").text
        assert "⚖️ À vérifier" in radar_html
        assert "🔀 Multi-natures" in radar_html
    finally:
        app.dependency_overrides.clear()


def test_diagnose_annexe4_near_miss_and_prompt_inclusion():
    from src.api.routes.profiles import _build_art91_missing_prompt

    mini_cat = {
        "annexe4_serv_impression_test": {
            "macro_category": "Services",
            "label": "Impression et reliure",
            "line_item_signals": {
                "strong": ["impression de registre"],
                "contextual": ["impression"],
            },
            "title_exclusions": ["photocopieur"],
        },
        "annexe4_fourn_it_test": {
            "macro_category": "Fournitures",
            "label": "Matériel IT",
            "line_item_signals": {"contextual": ["serveur"]},
        },
    }

    # 1) Blocked by title veto -> nearest_code still surfaced with veto reason
    veto_diag = art91_mapping.diagnose_annexe4_near_miss(
        "Impression de registre pour photocopieur | format A4",
        mini_cat,
        title_text="Impression de registre pour photocopieur",
    )
    assert veto_diag["nearest_code"] == "annexe4_serv_impression_test"
    assert veto_diag["miss_reason_code"] == "title_veto"
    assert "photocopieur" in veto_diag["veto_terms"]

    # 2) Single contextual hit -> nearest_code surfaced with single_contextual_hit reason
    ctx_diag = art91_mapping.diagnose_annexe4_near_miss("Acquisition serveur lame", mini_cat, title_text="Acquisition serveur lame")
    assert ctx_diag["nearest_code"] == "annexe4_fourn_it_test"
    assert ctx_diag["miss_reason_code"] == "single_contextual_hit"

    # 3) Missing prompt includes Diagnostic= when near-miss metadata is attached
    prompt = _build_art91_missing_prompt(
        [{
            "occurrences": 3,
            "total_mad": 42000.0,
            "sample_buyer": "CHU TEST",
            "sample_title": "Acquisition serveur lame",
            "detail_snippet": "Baie lame",
            **ctx_diag,
        }],
        {"annexe4_catalog": mini_cat},
    )
    assert "Diagnostic=Plus proche : annexe4_fourn_it_test" in prompt
    assert "1 seul signal contextuel" in prompt
    assert veto_diag["fallback_code"] is None
    assert veto_diag["nearest_confirmable"] is False
    assert ctx_diag["fallback_code"] == "annexe4_fourn_it_test"
    assert ctx_diag["nearest_confirmable"] is True

    # 4) Domain-compatible candidate (Services/maintenance) beats cross-macro false positive (Fournitures/fourniture)
    # and when only incompatible candidate matches, nearest_confirmable=False & fallback_code=None
    compat_cat = {
        "annexe4_fourn_meds": {
            "macro_category": "Fournitures",
            "default_work_type": "fourniture",
            "label": "Médicaments & Réactifs",
            "line_item_signals": {"contextual": ["medical", "polyclinique"]},
        },
        "annexe4_serv_maint": {
            "macro_category": "Services",
            "default_work_type": "maintenance",
            "label": "Entretien équipements techniques",
            "line_item_signals": {"contextual": ["maintenance preventive"]},
        },
    }
    incompat_only = art91_mapping.diagnose_annexe4_near_miss(
        "Maintenance de la centrale pour polyclinique medical",
        {"annexe4_fourn_meds": compat_cat["annexe4_fourn_meds"]},
        macro_category_hint="Services",
        title_text="Maintenance de la centrale pour polyclinique medical",
    )
    assert incompat_only["nearest_code"] == "annexe4_fourn_meds"
    assert incompat_only["nearest_confirmable"] is False
    assert incompat_only["nearest_incompatible"] is True
    assert incompat_only["fallback_code"] is None

    compat_wins = art91_mapping.diagnose_annexe4_near_miss(
        "Maintenance preventive centrale polyclinique medical",
        compat_cat,
        macro_category_hint="Services",
        title_text="Maintenance preventive centrale polyclinique medical",
    )
    assert compat_wins["nearest_code"] == "annexe4_serv_maint"
    assert compat_wins["nearest_confirmable"] is True
    assert compat_wins["fallback_code"] == "annexe4_serv_maint"


def test_unclassified_near_fallback_stays_in_unclassified_report_while_showing_in_radar():
    from src.api.routes.profiles import _compute_art91_unclassified_report
    import asyncio

    art91_mapping.load_art91_mappings.cache_clear()
    aw_id = uuid.uuid4()
    # "Transport des colis administratifs" hits 1 contextual signal ("transport") in
    # annexe4_serv_transport_courrier -> match_annexe4_signals is None, fallback_code exists!
    row_fb = SimpleNamespace(
        id=aw_id,
        tender_id=None,
        reference="88/2026",
        buyer_name_raw="COMMUNE TEST",
        title_raw="Transport de colis administratifs divers",
        amount_ttc=22_000.0,
        legal_nature_code="annexe4_serv_transport_courrier",
        legal_nature_source="near_fallback",
        main_category="Services",
    )
    res_rows = MagicMock()
    res_rows.all.return_value = [row_fb]
    fake_session = AsyncMock()
    fake_session.execute = AsyncMock(return_value=res_rows)

    report = asyncio.run(_compute_art91_unclassified_report(fake_session, limit=50, offset=0, scan_limit=500))
    assert report["unclassified_count"] == 1
    assert report["items"][0]["nearest_code"] == "annexe4_serv_transport_courrier"
    assert report["items"][0]["fallback_code"] == "annexe4_serv_transport_courrier"


def test_art91_unclassified_closed_avis_scope_and_cta():
    art91_mapping.load_art91_mappings.cache_clear()

    row_unclassified = SimpleNamespace(
        id=None,
        award_id=None,
        tender_id=499001,
        reference="404/2026",
        buyer_name_raw="COMMUNE CLOSED TEST",
        title_raw="Fourniture de matériel non identifié XYZ",
        amount_ttc=45_000.0,
        legal_nature_code="unresolved",
        legal_nature_source=None,
        prestation_type=None,
        main_category="Fournitures",
    )
    row_resolved = SimpleNamespace(
        id=None,
        award_id=None,
        tender_id=499002,
        reference="405/2026",
        buyer_name_raw="COMMUNE CLOSED TEST",
        title_raw="Acquisition de PC portables et serveurs",
        amount_ttc=120_000.0,
        legal_nature_code="unresolved",
        legal_nature_source=None,
        prestation_type="Matériel informatique, logiciels et pièces de rechange",
        main_category="Fournitures",
    )
    row_noise_test = SimpleNamespace(
        id=None,
        award_id=None,
        tender_id=499003,
        reference="TEST/TEST2",
        buyer_name_raw="TESTPDCP",
        title_raw="TEST NE PAS REPONDRE",
        amount_ttc=0.0,
        legal_nature_code="unresolved",
        legal_nature_source=None,
        prestation_type=None,
        main_category="Fournitures",
    )
    row_noise_cancel = SimpleNamespace(
        id=None,
        award_id=None,
        tender_id=499004,
        reference="ANNUL/2026",
        buyer_name_raw="COMMUNE CLOSED TEST",
        title_raw="DÉCISION D'ANNULATION DE L’AVIS D’ACHAT SUR BON DE COMMANDE N° 38/2026",
        amount_ttc=0.0,
        legal_nature_code="unresolved",
        legal_nature_source=None,
        prestation_type=None,
        main_category="Fournitures",
    )

    res_tenders = MagicMock()
    res_tenders.all.return_value = [row_unclassified, row_resolved, row_noise_test, row_noise_cancel]
    res_lines = MagicMock()
    res_lines.all.return_value = []

    fake_session = AsyncMock()
    fake_session.execute = AsyncMock(side_effect=[res_tenders, res_lines])

    async def _fake_db():
        yield fake_session

    app.dependency_overrides[get_current_user] = _admin_user
    app.dependency_overrides[get_db_session] = _fake_db
    try:
        client = TestClient(app)
        res = client.get("/api/profiles/art91-mappings/unclassified?scope=closed_avis&limit=50&scan_limit=500")
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["scope"] == "closed_avis"
        assert data["total_bdc_awards"] == 4
        assert data["classified_count"] >= 1
        assert data["unclassified_count"] == 1
        assert len(data["items"]) == 1
        item = data["items"][0]
        assert item["portal_id"] == 499001
        assert item["award_id"] is None

        html_res = client.get("/admin/profils")
        assert html_res.status_code == 200
        assert "toggleClosedAvisUnclassified()" in html_res.text
        assert "Analyser Avis Clôturés (Non-Actifs)" in html_res.text
    finally:
        app.dependency_overrides.clear()


def test_rank_annexe4_candidates_endpoint_and_radar_modal_ui():
    art91_mapping.load_art91_mappings.cache_clear()
    app.dependency_overrides[get_current_user] = _admin_user
    try:
        client = TestClient(app)
        res = client.post(
            "/api/profiles/art91-mappings/candidates",
            json={
                "title": "Achat de matériels d’enseignement pour établissements scolaires",
                "detail_snippet": "Ensemble système décimal en cubes géométriques et tableaux magnétiques",
                "current_code": "annexe4_trav_amenagement_entretien",
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()
        cands = data["candidates"]
        assert len(cands) >= 20
        assert cands[0]["rank"] == 1
        assert cands[0]["code"] == "annexe4_fourn_mobilier"
        assert cands[0]["score"] > 0
        assert cands[0]["status"] == "accepted"
        assert any(c["code"] == "annexe4_trav_amenagement_entretien" and c["is_current"] is True for c in cands)
        # Scores among non-vetoed positive matches remain descending
        pos = [c["score"] for c in cands if c["score"] > 0 and c["status"] != "vetoed"]
        assert pos == sorted(pos, reverse=True)

        radar_html = client.get("/radar").text
        assert "Segments classés par score" in radar_html
        assert "selectCatCandidate(cand)" in radar_html
        assert "filteredCatCandidates" in radar_html
        assert "Lignes de l’Avis" in radar_html
        assert "toggleBdcLines" in radar_html
        assert "copyBdcWithLines" in radar_html
        assert "awardModalLinesOpen" in radar_html
        assert "catReqIncludeLines" in radar_html
        assert "setBuyerAwardSort('amount')" in radar_html
        assert "setBuyerAwardSort('devis')" in radar_html
        assert "setBuyerAwardSort('audit')" in radar_html

        radar_js = client.get("/static/js/pages/radar.js").text
        assert "/api/profiles/art91-mappings/candidates" in radar_js
        assert "selectCatCandidate" in radar_js
        assert "toggleBdcLines" in radar_js
        assert "_dedupeLineItems" in radar_js
        assert "formatBdcCopyText" in radar_js
        assert "setBuyerAwardSort" in radar_js

        # format_line_items_preview deduplicates identical/prefix specs and preserves up to 60 items
        pv, tot = art91_mapping.format_line_items_preview([
            ("PC portable", "16 Go RAM"),
            ("3-Carène", "3-Carène"),
            ("Tapis de gymnastique en mousse", "Tapis de gymnastique en mousse — Housse PVC M2"),
            ("", ""),
        ])
        assert tot == 3
        assert pv == [
            {"designation": "PC portable", "specs": "16 Go RAM"},
            {"designation": "3-Carène", "specs": ""},
            {"designation": "Tapis de gymnastique en mousse", "specs": "Housse PVC M2"},
        ]
        assert "line_items_preview" in data
    finally:
        app.dependency_overrides.clear()
