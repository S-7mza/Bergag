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
        assert "admin_profiles.js?v=20261214a" in html
    finally:
        app.dependency_overrides.clear()
        art91_mapping.load_art91_mappings.cache_clear()
