from fastapi.testclient import TestClient

from src.api.auth import User, get_current_user
from src.api.main import app
from src.engine import art91_mapping


def test_admin_art91_mappings_endpoints_and_ui_markers(tmp_path, monkeypatch):
    tmp_yaml = tmp_path / "art91_mappings.yaml"
    tmp_yaml.write_text(
        'version: "2026.12.annexe4.v1"\n'
        'annexe4_catalog:\n'
        '  annexe4_fourn_it_logiciels:\n'
        '    macro_category: "Fournitures"\n'
        '    label: "Matériel informatique, logiciels et pièces de rechange"\n'
        'legal_natures:\n'
        '  "Matériel informatique, logiciels et pièces de rechange": "annexe4_fourn_it_logiciels"\n'
        'authority_scopes: {}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(art91_mapping, "DEFAULT_MAPPINGS_PATH", tmp_yaml)
    monkeypatch.setattr(art91_mapping, "RUNTIME_MAPPINGS_PATH", tmp_path / "runtime_art91.yaml")
    art91_mapping.load_art91_mappings.cache_clear()

    app.dependency_overrides[get_current_user] = lambda: User(
        id="adm-1",
        email="admin@bergag.ma",
        full_name="Admin",
        title="Admin",
        role="admin",
        avatar_color="#6366f1",
        permissions=["*"],
        is_active=True,
        is_platform_admin=True,
    )
    try:
        client = TestClient(app)

        # 1) GET returns catalog + yaml
        r_get = client.get("/api/profiles/art91-mappings")
        assert r_get.status_code == 200
        body = r_get.json()
        assert "annexe4_fourn_it_logiciels" in body["annexe4_catalog"]

        # 2) PUT rejects invalid non-Annexe-4 code
        r_bad = client.put(
            "/api/profiles/art91-mappings",
            json={"legal_natures": {"Test": "commercial_fake_code"}, "authority_scopes": {}},
        )
        assert r_bad.status_code == 400

        # 3) PUT saves valid authority + Annexe 4 mapping
        r_ok = client.put(
            "/api/profiles/art91-mappings",
            json={
                "authority_scopes": {"CHU IBN SINA": "ord_chu_ibn_sina"},
                "legal_natures": {"Matériel informatique, logiciels et pièces de rechange": "annexe4_fourn_it_logiciels"},
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["authority_scopes_count"] == 1

        # 4) Admin UI markers
        html = client.get("/admin/profils").text
        assert "Mappings Art. 91 (Annexe 4)" in html
        assert "Demandes &amp; Prompt IA" in html
        assert "copyArt91AiPrompt()" in html
        assert "saveAndSyncArt91Mappings()" in html
        assert "/static/js/pages/admin_profiles.js?v=" in html

        # 5) Radar UI markers
        radar_html = client.get("/radar").text
        assert "openCatRequestModal(aw)" in radar_html
        assert "/static/js/pages/radar.js?v=" in radar_html
    finally:
        app.dependency_overrides.clear()
        art91_mapping.load_art91_mappings.cache_clear()


def test_art91_category_requests_and_detail_signal_matcher(tmp_path, monkeypatch):
    from src.api.routes import profiles as profiles_route

    req_file = tmp_path / "art91_requests.json"
    monkeypatch.setattr(profiles_route, "_art91_requests_file", lambda: req_file)

    # 1) Detail-level signal matcher picks up line-item detail even when title is generic
    sig = art91_mapping.match_annexe4_signals("Achat de matériel divers | Imprimante à badges et ruban Evolis")
    assert sig is not None
    assert sig["code"] == "annexe4_fourn_it_materiel"

    # Respects line_item_exclusions
    excl = art91_mapping.match_annexe4_signals("Entretien annuel remplacement d'ascenseurs")
    assert excl is None or excl["code"] != "annexe4_trav_equipements_techniques"

    # 2) Consolidated requests + secured AI review prompt
    app.dependency_overrides[get_current_user] = lambda: User(
        id="adm-2", email="admin@bergag.ma", full_name="Admin", title="Admin",
        role="admin", avatar_color="#6366f1", permissions=["*"], is_active=True,
        is_platform_admin=True,
    )
    try:
        client = TestClient(app)
        r_post = client.post(
            "/api/profiles/art91-mappings/requests",
            json={
                "award_id": "aw-999",
                "reference": "12/2026",
                "buyer_name": "CHU RABAT",
                "title": "Achat de matériel divers",
                "detail_snippet": "Imprimante à badges Evolis",
                "current_category": "Autre / Divers",
                "requested_category": "annexe4_fourn_it_materiel",
                "note": "Le détail concerne des imprimantes à badges",
            },
        )
        assert r_post.status_code == 200
        req_id = r_post.json()["request"]["id"]

        r_list = client.get("/api/profiles/art91-mappings/requests")
        assert r_list.status_code == 200
        data = r_list.json()
        assert data["count"] == 1
        assert "annexe4_catalog" in data["ai_review_prompt"]
        assert "Imprimante à badges Evolis" in data["ai_review_prompt"]

        r_del = client.delete(f"/api/profiles/art91-mappings/requests/{req_id}")
        assert r_del.status_code == 200
        assert r_del.json()["count"] == 0
    finally:
        app.dependency_overrides.clear()


def test_art91_missing_prompt_no_35_truncation_and_batch_offset():
    from src.api.routes.profiles import _build_art91_missing_prompt

    items = [
        {
            "occurrences": 2,
            "total_mad": 15000.0,
            "sample_buyer": f"Acheteur {i}",
            "sample_title": f"Objet manquant {i}",
            "detail_snippet": f"Ligne détail {i}",
        }
        for i in range(1, 61)
    ]
    mappings = {"annexe4_catalog": {"annexe4_fourn_it_materiel": {}}}

    prompt = _build_art91_missing_prompt(items, mappings, offset=150, total_distinct=1023)
    assert "Lot 151-210 sur 1023" in prompt
    assert "151. Occurrences=2" in prompt
    assert "210. Occurrences=2" in prompt
    assert "Objet manquant 60" in prompt
    assert "match_annexe4_signals" in prompt


def test_art91_unclassified_stream_progress_error_and_ui_markers():
    import json
    from unittest.mock import MagicMock
    from src.database.session import get_db_session

    class _FakeDb:
        def __init__(self, fail=False):
            self.fail = fail
            self.calls = []

        async def execute(self, stmt):
            if self.fail:
                raise RuntimeError("DB timeout during scan")
            sql = str(stmt).lower()
            self.calls.append(sql)
            res = MagicMock()
            if "from awards" in sql:
                res.all.return_value = [
                    MagicMock(
                        id="aw-1",
                        tender_id=101,
                        reference="01/2026",
                        buyer_name_raw="CHU Rabat",
                        title_raw="Acquisition PC",
                        amount_ttc=50000.0,
                        legal_nature_code="annexe4_fourn_it_materiel",
                        main_category="Fournitures",
                    ),
                    MagicMock(
                        id="aw-2",
                        tender_id=202,
                        reference="02/2026",
                        buyer_name_raw="Commune Casa",
                        title_raw="Prestation inclassable xyz",
                        amount_ttc=25000.0,
                        legal_nature_code="unresolved",
                        main_category="Services",
                    ),
                ]
            else:
                res.all.return_value = [(202, "Article inconnu abc", "Spec abc")]
            return res

    fake_db = _FakeDb(fail=False)
    app.dependency_overrides[get_current_user] = lambda: User(
        id="adm-3", email="admin@bergag.ma", full_name="Admin", title="Admin",
        role="admin", avatar_color="#6366f1", permissions=["*"], is_active=True,
        is_platform_admin=True,
    )
    app.dependency_overrides[get_db_session] = lambda: fake_db
    try:
        client = TestClient(app)

        # 1) Streaming NDJSON progress + completion
        r_stream = client.get("/api/profiles/art91-mappings/unclassified/stream?limit=50&offset=0&scan_limit=500")
        assert r_stream.status_code == 200
        events = [json.loads(line) for line in r_stream.text.splitlines() if line.strip()]
        assert any(e.get("type") == "progress" and 0 < e.get("pct", 0) < 100 for e in events)
        done_evts = [e for e in events if e.get("type") == "complete"]
        assert len(done_evts) == 1
        assert done_evts[0]["pct"] == 100
        assert done_evts[0]["data"]["total_bdc_awards"] == 2
        assert done_evts[0]["data"]["classified_count"] == 1
        assert done_evts[0]["data"]["unclassified_count"] == 1
        assert done_evts[0]["data"]["items"][0]["detail_snippet"] == "Article inconnu abc Spec abc"

        # Verify LineItem query skipped tender_id=101 (already classified) and only queried 202
        li_sqls = [s for s in fake_db.calls if "line_items" in s]
        assert len(li_sqls) == 1

        # 2) Error event streamed cleanly when DB fails
        app.dependency_overrides[get_db_session] = lambda: _FakeDb(fail=True)
        r_err = client.get("/api/profiles/art91-mappings/unclassified/stream?limit=50&offset=0&scan_limit=500")
        assert r_err.status_code == 200
        err_events = [json.loads(line) for line in r_err.text.splitlines() if line.strip()]
        assert any(e.get("type") == "error" and "DB timeout" in (e.get("detail") or "") for e in err_events)

        # 3) UI & JS markers for progress bar, error state, and emerald completion state
        html = client.get("/admin/profils").text
        assert "art91UnclassifiedProgress" in html
        assert "art91Progress" in html
        assert "bg-emerald-500" in html
        assert "bg-rose-500" in html
        assert "Réessayer" in html

        js = client.get("/static/js/pages/admin_profiles.js").text
        assert "/api/profiles/art91-mappings/unclassified/stream" in js
        assert "_applyArt91UnclassifiedResult" in js
    finally:
        app.dependency_overrides.clear()
