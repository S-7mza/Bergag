from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.api.auth import User, get_current_user
from src.api.main import app
from src.database.session import get_db_session


def _company_admin() -> User:
    return User(
        id="cmp-adm-1",
        email="cactus@company.ma",
        full_name="Cactus Admin",
        title="Directeur",
        role="admin",
        is_platform_admin=False,
        tenant_id="11111111-1111-1111-1111-111111111111",
        avatar_color="emerald",
        permissions=["*"],
        allowed_profiles=["*"],
    )


def _platform_admin() -> User:
    return User(
        id="plat-adm-1",
        email="admin@bergag.ma",
        full_name="Super Admin",
        title="Platform Admin",
        role="admin",
        is_platform_admin=True,
        tenant_id="00000000-0000-0000-0000-000000000001",
        avatar_color="emerald",
        permissions=["*"],
        allowed_profiles=["*"],
    )


def test_company_admin_blocked_from_platform_ingestion_and_crawler_apis():
    client = TestClient(app)
    app.dependency_overrides[get_current_user] = _company_admin
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()

    forbidden_endpoints = [
        ("GET", "/api/admin/ingestion/dashboard", None),
        ("GET", "/api/admin/ingestion/live-progress", None),
        ("GET", "/api/admin/ingestion/daily-volume", None),
        ("GET", "/api/admin/ingestion/daily-plan", None),
        ("GET", "/api/admin/ingestion/seeker/status", None),
        ("POST", "/api/admin/ingestion/batches/trigger", {"pages": 2}),
        ("POST", "/api/admin/ingestion/batches/trigger-historical", {"start_date": "01/01/2025", "pages": 5}),
        ("POST", "/api/admin/ingestion/watchdog/recover", None),
        ("POST", "/api/admin/ingestion/service/restart", {}),
        ("GET", "/api/admin/ingestion/awards/audit", None),
        ("GET", "/api/admin/ingestion/awards/locate-first-missing?year=2025", None),
        ("GET", "/api/admin/ingestion/awards/state", None),
        ("POST", "/api/admin/ingestion/awards/sync", {"pages": 2}),
        ("POST", "/api/admin/ingestion/awards/abort", None),
        ("GET", "/api/admin/ingestion/offline/list", None),
        ("GET", "/api/admin/ao/status", None),
        ("GET", "/api/admin/ao/audit", None),
        ("POST", "/api/admin/ao/sync", None),
        ("POST", "/api/admin/ao/abort", None),
        ("GET", "/api/crawler/status", None),
        ("POST", "/api/crawler/run", {"pages": 1}),
        ("POST", "/api/agent/sync-db", None),
    ]
    try:
        for method, path, body in forbidden_endpoints:
            res = client.get(path) if method == "GET" else client.post(path, json=body)
            assert res.status_code == 403, f"Expected 403 for company admin on {method} {path}, got {res.status_code}"
    finally:
        app.dependency_overrides.clear()


def test_company_admin_keeps_tenant_features_and_filtered_jobs():
    client = TestClient(app)
    app.dependency_overrides[get_current_user] = _company_admin
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()

    fake_jobs = [
        {"job_id": "j-ing", "task_name": "task_run_bdc_historical", "status": "in_progress", "progress": 40, "message": "Page 2"},
        {"job_id": "j-att", "task_name": "task_attachment_fetch_and_extract", "status": "in_progress", "progress": 60, "message": "Extraction ZIP"},
    ]
    try:
        with patch("src.alerts.email_dispatcher.email_history_manager.list_history", new=AsyncMock(return_value=[])):
            r_mail = client.get("/api/admin/emails/history")
            assert r_mail.status_code == 200

        with patch("src.ingestion.awards.auditor.AwardsAuditor.get_stats", new=AsyncMock(return_value={"total_awards": 100})):
            r_stats = client.get("/api/admin/ingestion/awards/stats")
            assert r_stats.status_code == 200

        with patch("src.api.routes.jobs.list_active_jobs", new=AsyncMock(return_value=fake_jobs)):
            r_jobs = client.get("/api/jobs/active")
            assert r_jobs.status_code == 200
            ids = [j["job_id"] for j in r_jobs.json()["jobs"]]
            assert "j-att" in ids
            assert "j-ing" not in ids
    finally:
        app.dependency_overrides.clear()


def test_platform_admin_sees_platform_jobs_and_ingestion_dashboard():
    client = TestClient(app)
    app.dependency_overrides[get_current_user] = _platform_admin
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()

    fake_jobs = [
        {"job_id": "j-ing", "task_name": "task_run_bdc_historical", "status": "in_progress", "progress": 40, "message": "Page 2"},
    ]
    try:
        with patch("src.api.routes.jobs.list_active_jobs", new=AsyncMock(return_value=fake_jobs)), \
             patch("src.core.redis_bus.get_live_ingestion_state", new=AsyncMock(return_value=None)), \
             patch("src.api.routes.awards_ingestion.get_awards_sync_state", new=AsyncMock(return_value={"is_running": False})):
            r_jobs = client.get("/api/jobs/active")
            assert r_jobs.status_code == 200
            assert any(j["job_id"] == "j-ing" for j in r_jobs.json()["jobs"])
    finally:
        app.dependency_overrides.clear()


def test_ui_templates_gate_ingestion_popups_to_platform_admin():
    from pathlib import Path

    idx_html = Path("src/api/templates/index.html").read_text(encoding="utf-8")
    nav_html = Path("src/api/templates/partials/_navbar.html").read_text(encoding="utf-8")
    assert 'x-show="currentUser.is_platform_admin && ((ingestionData?.active_batch' in idx_html
    assert 'x-show="$store.app.currentUser?.is_platform_admin"' in nav_html
    assert "['admin', 'analyst'].includes($store.app.currentUser?.role)\" x-cloak class=\"flex items-center justify-between gap-2 pt-1" not in nav_html
