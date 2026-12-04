from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient
import pytest

from src.api.auth import create_session_token
from src.api.main import app


def test_recalculate_scores_returns_202_and_tracks_job():
    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}

    res = client.post(
        "/api/recalculate-scores?profile_name=bascule_mondial&source_type=all",
        headers=headers,
    )
    assert res.status_code == 202
    payload = res.json()
    assert payload["status"] == "queued"
    assert payload["background"] is True
    assert payload["job_id"]
    assert "bascule_mondial:bdc" in payload["recalculated"]

    job_res = client.get(f"/api/jobs/{payload['job_id']}", headers=headers)
    assert job_res.status_code == 200
    assert job_res.json()["job_id"] == payload["job_id"]

    partial_res = client.get(f"/api/jobs/{payload['job_id']}/partial", headers=headers)
    assert partial_res.status_code == 200
    assert "hx-get=" in partial_res.text or "%" in partial_res.text


@pytest.mark.asyncio
async def test_task_sync_all_profiles_covers_bascule_mondial_and_others():
    from src.workers.tasks import task_sync_all_profiles

    called_profiles = []

    async def fake_sync(session, profile_name="software_data", limit=2500, force_refresh=False):
        called_profiles.append(profile_name)
        return {"total_scanned": 10, "matches_created": 2, "matches_updated": 1}

    mock_session = AsyncMock()
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_cm.__aexit__ = AsyncMock(return_value=False)

    with patch("src.database.session.async_session_factory", return_value=mock_cm), \
         patch("src.engine.ai_matching_agent.ai_matching_agent.sync_avis_diagnoses_to_db", side_effect=fake_sync):
        res = await task_sync_all_profiles({}, profile_name=None, limit=100)

    assert res["profiles_synced"] >= 2
    assert "bascule_mondial" in called_profiles
    assert "software_data" in called_profiles


@pytest.mark.asyncio
async def test_active_jobs_discovery_endpoint():
    from src.core.redis_bus import update_job_state

    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}

    await update_job_state(
        "test-active-job-001",
        status="in_progress",
        progress=42,
        message="Diagnostic IA (software_data) : 42/100 avis...",
        result={"task_name": "task_sync_ai_db"},
    )
    res = client.get("/api/jobs/active", headers=headers)
    assert res.status_code == 200
    data = res.json()
    assert data["count"] >= 1
    found = [j for j in data["jobs"] if j.get("job_id") == "test-active-job-001"]
    assert len(found) == 1
    assert found[0]["title"] == "Diagnostic IA Base de Données"
    assert found[0]["progress"] == 42
