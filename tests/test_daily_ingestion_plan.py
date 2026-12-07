from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.routes.auth import get_current_user
from src.database.session import get_db_session
from src.models.user import User


@pytest.mark.asyncio
async def test_daily_ingestion_plan_returns_calendar_slots_and_issues():
    mock_admin = MagicMock(spec=User)
    mock_admin.id = 1
    mock_admin.role = "admin"
    mock_admin.is_active = True
    mock_admin.email = "admin@bergag.ma"
    mock_admin.full_name = "Admin"

    mock_session = AsyncMock()
    empty_res = MagicMock()
    empty_res.scalars.return_value.all.return_value = []
    empty_res.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = empty_res

    fake_bdc_state = {
        "active_batch": None,
        "recent_batches": [
            {
                "batch_id": "BDC-DAILY-1",
                "status": "completed",
                "trigger_type": "active_sync_100_pct",
                "triggered_by": "Daemon ARQ (Sync Quotidien 100%)",
                "started_at": "2026-12-07T06:45:10+00:00",
                "completed_at": "2026-12-07T06:47:00+00:00",
                "tenders_ingested": 14,
                "cards_scraped": 150,
                "errors_count": 0,
            },
            {
                "batch_id": "BDC-HOURLY-9",
                "status": "failed",
                "trigger_type": "scheduled",
                "triggered_by": "Daemon ARQ (BDC Delta)",
                "started_at": "2026-12-07T09:15:02+00:00",
                "completed_at": "2026-12-07T09:15:20+00:00",
                "tenders_ingested": 0,
                "cards_scraped": 0,
                "errors_count": 1,
                "error_message": "HTTP 403 WAF sur page 1",
            },
        ],
    }

    fake_ao_state = {
        "is_running": False,
        "current_run": None,
        "history": [
            {
                "batch_id": "BATCH-AO-1",
                "status": "completed",
                "max_pages": 130,
                "triggered_by": "Daemon ARQ (AO Quotidien 100%)",
                "started_at": "2026-12-07T07:30:05+00:00",
                "finished_at": "2026-12-07T07:35:00+00:00",
                "ingested": 8,
                "awards_ingested": 0,
                "errors": 0,
            }
        ],
    }

    fake_aw_state = {"is_running": False, "active_job": None, "history": []}

    app.dependency_overrides[get_current_user] = lambda: mock_admin
    app.dependency_overrides[get_db_session] = lambda: mock_session
    client = TestClient(app)

    try:
        with patch("src.api.routes.batches.batch_manager.get_dashboard_state", new=AsyncMock(return_value=fake_bdc_state)), \
             patch("src.ingestion.ao.pipeline.ao_ingestion_manager.get_state", return_value=fake_ao_state), \
             patch("src.ingestion.batches.manager.awards_batch_manager.get_dashboard_state", return_value=fake_aw_state):
            res = client.get("/api/admin/ingestion/daily-plan?date=2026-12-07&days=14")

        assert res.status_code == 200
        data = res.json()
        assert data["selected_date"] == "2026-12-07"
        assert len(data["calendar_days"]) == 14
        assert any(s["status"] == "completed" for s in data["slots"])
        failed_slots = [s for s in data["slots"] if s["status"] == "failed"]
        assert len(failed_slots) >= 1
        assert "HTTP 403 WAF" in (failed_slots[0]["issue_summary"] or "")
        assert data["summary"]["completed_count"] >= 1
        assert data["summary"]["issues_count"] >= 1
    finally:
        app.dependency_overrides.clear()


def test_ingestion_template_has_daily_plan_and_calendar_ui():
    with open("src/api/templates/pages/admin/ingestion.html", "r", encoding="utf-8") as f:
        html = f.read()
    assert "Plan &amp; Calendrier" in html
    assert "filteredPlanSlots" in html
    assert "dailyPlan?.calendar_days" in html
    assert "batchFilter = 'auto'" in html
