from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest

from src.api.auth import create_session_token
from src.api.main import app
from src.core.redis_bus import acquire_ingestion_lock, get_ingestion_lock, release_ingestion_lock
from src.ingestion.coordinator import IngestionCoordinator


@pytest.mark.asyncio
async def test_same_type_queue_waits_without_stopping_and_force_replaces():
    await release_ingestion_lock("bdc")
    await acquire_ingestion_lock("bdc", "active-bdc-worker", ttl_seconds=60)

    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}

    try:
        with patch("src.core.redis_bus.enqueue_job", new=AsyncMock(return_value={"job_id": "queued-bdc-1", "backend": "arq"})), \
             patch("src.core.redis_bus.register_deferred_job", new=AsyncMock()):
            res_q = client.post(
                "/api/admin/ingestion/batches/trigger",
                json={"pages": 5, "queue_if_running": True},
                headers=headers,
            )

        assert res_q.status_code == 202
        body_q = res_q.json()
        assert body_q["status"] == "queued_after_active"
        assert body_q["queued"] is True
        # Active lock MUST still belong to original active worker (was NOT stopped!)
        cur_lock = await get_ingestion_lock("bdc")
        assert cur_lock is not None and cur_lock.get("owner") == "active-bdc-worker"

        # Now force=True MUST abort active batch, release old lock, and start immediately
        with patch("src.api.routes.batches.batch_manager.abort_batch_async", new=AsyncMock(return_value={"status": "aborted"})) as mock_abort, \
             patch("src.core.redis_bus.enqueue_job", new=AsyncMock(return_value={"job_id": "forced-bdc-2", "backend": "arq"})):
            res_f = client.post(
                "/api/admin/ingestion/batches/trigger",
                json={"pages": 5, "force": True},
                headers=headers,
            )

        assert res_f.status_code == 202
        assert res_f.json()["status"] == "batch_started"
        mock_abort.assert_awaited_once()
    finally:
        await release_ingestion_lock("bdc")


@pytest.mark.asyncio
async def test_recover_stale_batches_on_boot_resumes_recent_and_paused_restart_batches():
    now = datetime.now(timezone.utc)
    recent_running = SimpleNamespace(
        batch_id="BATCH-ACTIVE-DEPLOY",
        status="in_progress",
        checkpoint_data={"mode": "active_sync", "discovered_ids": [1, 2, 3]},
        checkpoint_updated_at=now,
        started_at=now,
        completed_at=None,
        crawl_stop_reason=None,
        resume_eligible=True,
        auto_resume=True,
        current_phase="bdc_item",
        current_step="In progress",
        events_log=[],
    )
    shutdown_paused = SimpleNamespace(
        batch_id="BATCH-AO-SHUTDOWN",
        status="paused",
        checkpoint_data={"mode": "ao", "discovered_ids": [10]},
        checkpoint_updated_at=now,
        started_at=now,
        completed_at=now,
        crawl_stop_reason="server_restart",
        resume_eligible=True,
        auto_resume=True,
        current_phase="paused",
        current_step="Paused on shutdown",
        events_log=[],
    )

    res_stale = MagicMock()
    res_stale.scalars.return_value.all.return_value = [recent_running]
    res_paused = MagicMock()
    res_paused.scalars.return_value.all.return_value = [shutdown_paused]
    res_retry = MagicMock(rowcount=0)

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [res_stale, res_paused, res_retry]

    rep = await IngestionCoordinator.recover_stale_batches(mock_session, stale_minutes=0, on_boot=True)
    assert rep["batches_recovered"] == 1
    assert recent_running.status == "paused"
    assert recent_running.crawl_stop_reason == "server_restart"
    assert rep["auto_resume_batch_ids"] == ["BATCH-ACTIVE-DEPLOY", "BATCH-AO-SHUTDOWN"]
