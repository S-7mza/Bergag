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

        admin_html = client.get("/admin/profils").text
        assert "art91Tab = 'review'" in admin_html
        assert "loadArt91Review()" in admin_html
        assert "confirmArt91ReviewItem(rv" in admin_html

        radar_html = client.get("/radar").text
        assert "⚖️ À vérifier" in radar_html
        assert "🔀 Multi-natures" in radar_html
    finally:
        app.dependency_overrides.clear()
