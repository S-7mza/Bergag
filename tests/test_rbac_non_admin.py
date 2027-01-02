from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient
import pytest

from src.api.auth import create_session_token
from src.api.main import app


@pytest.fixture
def client():
    return TestClient(app)


def _auth_header(email: str, role: str) -> dict:
    tok = create_session_token(email=email, role=role)
    return {"Authorization": f"Bearer {tok}"}


def test_unauthenticated_cannot_access_protected_routes(client):
    for path in (
        "/api/pipeline",
        "/api/analytics/competitors",
        "/api/analytics/buyers",
        "/api/analytics/seasonality",
        "/api/agent/diagnostics/report",
        "/api/auth/users",
    ):
        res = client.get(path)
        assert res.status_code == 401, f"Expected 401 on {path}, got {res.status_code}"


def test_viewer_excluded_from_non_viewer_features(client):
    hdrs = _auth_header("viewer@bergag.ma", "viewer")

    # Viewer cannot access pipeline, radar, tuner, feedback, diagnostics, or admin
    for method, path, body in (
        ("GET", "/api/pipeline", None),
        ("POST", "/api/actions", {"tender_id": 123, "action": "shortlisted"}),
        ("DELETE", "/api/pipeline/123", None),
        ("POST", "/api/pipeline/123/check-followup", None),
        ("GET", "/api/analytics/competitors", None),
        ("GET", "/api/analytics/buyers", None),
        ("GET", "/api/analytics/seasonality", None),
        ("GET", "/api/tuner/stats?profile_id=special_ai_hybrid", None),
        ("POST", "/api/feed/feedback", {"portal_id": 123, "profile_name": "special_ai_hybrid", "is_aligned": True}),
        ("GET", "/api/agent/diagnostics/report", None),
        ("GET", "/api/crawler/status", None),
        ("GET", "/api/auth/users", None),
    ):
        if method == "GET":
            res = client.get(path, headers=hdrs)
        elif method == "POST":
            res = client.post(path, json=body, headers=hdrs)
        else:
            res = client.delete(path, headers=hdrs)
        assert res.status_code == 403, f"Expected 403 for viewer on {method} {path}, got {res.status_code}"


def test_analyst_allowed_bid_features_but_excluded_from_admin_ops(client):
    hdrs = _auth_header("analyst@bergag.ma", "analyst")

    # Analyst is excluded from admin-only endpoints
    for method, path, body in (
        ("GET", "/api/auth/users", None),
        ("POST", "/api/crawler/run", {}),
        ("POST", "/api/profiles", {"profile_name": "x", "macro_filters": {}, "catalog": []}),
        ("POST", "/api/agent/sync-db", {}),
        ("POST", "/api/admin/ingestion/awards/sync", {"pages": 1}),
    ):
        res = client.get(path, headers=hdrs) if method == "GET" else client.post(path, json=body, headers=hdrs)
        assert res.status_code == 403, f"Expected 403 for analyst on {method} {path}, got {res.status_code}"

    # Analyst CAN access pipeline & radar
    with patch("src.api.routes.pipeline.pipeline_manager.get_pipeline_items", new=AsyncMock(return_value=[])):
        res_pipe = client.get("/api/pipeline", headers=hdrs)
        assert res_pipe.status_code == 200

    with patch("src.api.routes.analytics.CompetitorRadar.get_top_competitors", new=AsyncMock(return_value=[])):
        res_comp = client.get("/api/analytics/competitors", headers=hdrs)
        assert res_comp.status_code == 200


def test_tenant_admin_cannot_access_global_platform_or_ingestion_endpoints(client):
    from src.api.auth import User, get_current_user

    app.dependency_overrides[get_current_user] = lambda: User(
        id="ten-adm-1",
        email="owner@other-company.ma",
        full_name="Tenant Admin",
        title="Admin Entreprise",
        role="admin",
        avatar_color="emerald",
        permissions=["*"],
        is_active=True,
        tenant_id="10fabdc7-2e85-4693-9e91-bb0e3813c4e8",
        is_platform_admin=False,
    )
    try:
        for method, path, body in (
            ("GET", "/api/profiles/art91-mappings", None),
            ("PUT", "/api/profiles/art91-mappings", {"yaml_content": "version: 'x'"}),
            ("POST", "/api/profiles/art91-mappings/sync", {}),
            ("GET", "/api/profiles/art91-mappings/requests", None),
            ("DELETE", "/api/profiles/art91-mappings/requests/abc", None),
            ("GET", "/api/profiles/art91-mappings/unclassified", None),
            ("GET", "/api/profiles/art91-mappings/review", None),
            ("GET", "/api/profiles/sectors/unclassified", None),
            ("GET", "/api/profiles/sectors/review", None),
            ("POST", "/api/profiles/sectors/override", {"award_id": "x", "sector_slug": "btp"}),
            ("POST", "/api/profiles/sectors/sync", {}),
            ("GET", "/api/admin/ao/high-fit-dce-queue", None),
            ("POST", "/api/admin/ao/batch-download/start", {}),
            ("GET", "/api/admin/ao/batch-download/status", None),
        ):
            if method == "GET":
                res = client.get(path)
            elif method == "PUT":
                res = client.put(path, json=body)
            elif method == "DELETE":
                res = client.delete(path)
            else:
                res = client.post(path, json=body)
            assert res.status_code == 403, f"Expected 403 for tenant admin on {method} {path}, got {res.status_code}"
    finally:
        app.dependency_overrides.pop(get_current_user, None)
