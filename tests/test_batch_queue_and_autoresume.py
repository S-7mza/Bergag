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


@pytest.mark.asyncio
async def test_recover_stale_batches_skips_live_batch_with_fresh_redis_heartbeat():
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    running_35m = SimpleNamespace(
        batch_id="BATCH-AO-LONG-RUN",
        domain="ao",
        status="in_progress",
        checkpoint_data={"mode": "ao"},
        checkpoint_updated_at=now - timedelta(minutes=35),
        started_at=now - timedelta(minutes=35),
        completed_at=None,
        crawl_stop_reason=None,
        resume_eligible=True,
        auto_resume=True,
        current_phase="catchup_missing",
        current_step="Running 90%",
        events_log=[],
    )
    res_stale = MagicMock()
    res_stale.scalars.return_value.all.return_value = [running_35m]
    res_retry = MagicMock(rowcount=0)

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [res_stale, res_retry]

    async def _fake_live(dom: str):
        if dom == "ao":
            return {"batch_id": "BATCH-AO-LONG-RUN", "status": "in_progress", "updated_at": now.isoformat()}
        return None

    with patch("src.core.redis_bus.get_live_ingestion_state", side_effect=_fake_live), \
         patch("src.core.redis_bus.get_ingestion_lock", new=AsyncMock(return_value=None)), \
         patch("src.ingestion.coordinator.release_ingestion_lock", new=AsyncMock()) as mock_rel:
        rep = await IngestionCoordinator.recover_stale_batches(mock_session, stale_minutes=30, on_boot=False)
        assert rep["batches_recovered"] == 0
        assert running_35m.status == "in_progress"
        mock_rel.assert_not_awaited()


@pytest.mark.asyncio
async def test_different_domains_run_in_parallel_while_same_domain_waits():
    await release_ingestion_lock("bdc")
    await release_ingestion_lock("ao")
    await acquire_ingestion_lock("bdc", "active-bdc-worker", ttl_seconds=60)

    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}

    try:
        # 1) BDC lock held -> AO catchup MUST still start immediately in parallel!
        with patch("src.core.redis_bus.enqueue_job", new=AsyncMock(return_value={"job_id": "ao-parallel-1", "backend": "arq"})), \
             patch("src.core.redis_bus.publish_live_ingestion_state", new=AsyncMock()):
            res_ao = client.post(
                "/api/admin/ao/catchup-missing?include_awards=false&queue_if_running=true",
                headers=headers,
            )
        assert res_ao.status_code == 202
        assert res_ao.json()["status"] == "started"

        # 2) Once AO lock is ALSO held -> a second AO batch queues behind instead of stopping the 90% one!
        await acquire_ingestion_lock("ao", "active-ao-worker", ttl_seconds=60)
        with patch("src.core.redis_bus.enqueue_job", new=AsyncMock(return_value={"job_id": "ao-queued-2", "backend": "arq"})), \
             patch("src.core.redis_bus.register_deferred_job", new=AsyncMock()):
            res_ao2 = client.post(
                "/api/admin/ao/catchup-missing?include_awards=false&queue_if_running=true",
                headers=headers,
            )
        assert res_ao2.status_code == 202
        assert res_ao2.json()["status"] == "queued_after_active"
        assert (await get_ingestion_lock("ao"))["owner"] == "active-ao-worker"
    finally:
        await release_ingestion_lock("bdc")
        await release_ingestion_lock("ao")


@pytest.mark.asyncio
async def test_pause_bdc_does_not_pause_ao_and_inprocess_overlap_is_blocked():
    from src.engine.batch_manager import IngestionBatchManager
    from src.ingestion.ao.pipeline import ao_ingestion_manager

    bm = IngestionBatchManager()
    orig_active = bm.active_batch
    orig_ao_pause = ao_ingestion_manager.pause_requested
    try:
        existing_rec = SimpleNamespace(batch_id="BATCH-ACTIVE-90", status="in_progress")
        bm.active_batch = existing_rec
        ret = await bm.execute_batch(pages=5, user_name="Test")
        assert ret is existing_rec

        client = TestClient(app)
        token = create_session_token("admin@bergag.ma", "admin")
        headers = {"Authorization": f"Bearer {token}"}

        ao_ingestion_manager.pause_requested = False

        class _FakeSess:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def execute(self, *args, **kwargs):
                r = MagicMock()
                r.scalar_one_or_none.return_value = None
                return r

            async def commit(self):
                return None

            async def rollback(self):
                return None

        with patch("src.api.routes.batches.batch_manager.pause_batch_async", new=AsyncMock(return_value={"status": "pausing"})), \
             patch("src.database.session.async_session_factory", side_effect=lambda: _FakeSess()):
            res = client.post("/api/admin/ingestion/batches/BATCH-ACTIVE-90/pause", headers=headers)
            assert res.status_code == 200
            assert ao_ingestion_manager.pause_requested is False
    finally:
        bm.active_batch = orig_active
        ao_ingestion_manager.pause_requested = orig_ao_pause


@pytest.mark.asyncio
async def test_awards_mirror_and_resume_callback_publish_live_state_without_name_error():
    import asyncio
    from src.workers.tasks import _make_awards_resume_callback, _mirror_awards_progress

    published = []

    async def fake_publish(domain, payload, ttl_seconds=120):
        published.append((domain, payload))

    snap, cb = _make_awards_resume_callback("AW-TEST-1", max_pages=100, start_page=4, ingested=150, progress_pct=15)
    assert snap["batch_id"] == "AW-TEST-1"
    assert snap["domain"] == "awards"

    with patch("src.workers.tasks.publish_live_ingestion_state", side_effect=fake_publish):
        await cb("page_discovery", {"page": 10, "max_pages": 100, "processed_count": 300, "step_description": "Page 10/100"})
        assert published[-1][0] == "awards"
        assert published[-1][1]["pages_completed"] == 10
        assert published[-1][1]["awards_ingested"] == 300

        fake_mgr = SimpleNamespace(
            is_sync_running=lambda: True,
            active_job=SimpleNamespace(to_dict=lambda: {"batch_id": "AW-TEST-2", "status": "in_progress", "awards_ingested": 42, "pages_completed": 2, "pages_requested": 50}),
        )
        stop_evt = asyncio.Event()
        with patch("src.core.redis_bus.get_batch_control", new=AsyncMock(return_value=None)):
            t = asyncio.create_task(_mirror_awards_progress(stop_evt, fake_mgr))
            await asyncio.sleep(0.05)
            stop_evt.set()
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        assert any(p[1] and p[1].get("batch_id") == "AW-TEST-2" for p in published)


@pytest.mark.asyncio
async def test_list_deferred_and_clear_include_awards_bdc():
    from src.core.redis_bus import clear_all_deferred_jobs, list_deferred_jobs, register_deferred_job

    await clear_all_deferred_jobs()
    await register_deferred_job(
        "awards:bdc",
        "task_run_awards_sync:awards:bdc",
        task_name="task_run_awards_sync",
        label="Attributions (7150p)",
        defer_seconds=20,
    )
    items = await list_deferred_jobs()
    assert any(i.get("task_name") == "task_run_awards_sync" and i.get("domain") == "awards:bdc" for i in items)
    cleared = await clear_all_deferred_jobs()
    assert cleared >= 1


@pytest.mark.asyncio
async def test_task_run_awards_sync_updates_job_state_and_forwards_delta():
    from src.workers.tasks import task_run_awards_sync

    await release_ingestion_lock("awards:bdc")
    job_updates = []

    async def fake_update_job(job_id, **kwargs):
        job_updates.append((job_id, kwargs))

    mock_exec = AsyncMock(return_value={"status": "completed", "awards_ingested": 150, "pages_completed": 3})
    with patch("src.workers.tasks.update_job_state", side_effect=fake_update_job), \
         patch("src.ingestion.batches.manager.awards_batch_manager.execute_sync", new=mock_exec), \
         patch("src.workers.tasks.enqueue_job", new=AsyncMock()), \
         patch("src.workers.tasks.publish_live_ingestion_state", new=AsyncMock()), \
         patch("src.core.redis_bus.get_batch_control", new=AsyncMock(return_value=None)):
        res = await task_run_awards_sync(
            {"job_id": "job-aw-1"},
            pages=100,
            start_page=20,
            full_backfill=True,
            include_page1_delta=True,
        )

    assert res["awards_ingested"] == 150
    mock_exec.assert_awaited_once()
    assert mock_exec.await_args.kwargs["include_page1_delta"] is True
    statuses = [kw.get("status") for _, kw in job_updates]
    assert "in_progress" in statuses
    assert statuses[-1] == "complete"


@pytest.mark.asyncio
async def test_task_drain_retry_queue_processes_awards_units():
    from src.workers.tasks import task_drain_retry_queue

    await release_ingestion_lock("awards:bdc")
    due_unit = SimpleNamespace(
        unit_type="page",
        unit_key="awards_p42",
        params={"page": 42, "page_size": 50, "date_start": None, "date_end": None},
    )

    mock_sess = AsyncMock()
    mock_sess.add = MagicMock()
    empty_res = MagicMock()
    empty_res.all.return_value = []
    mock_sess.execute = AsyncMock(return_value=empty_res)
    sess_ctx = AsyncMock()
    sess_ctx.__aenter__ = AsyncMock(return_value=mock_sess)
    sess_ctx.__aexit__ = AsyncMock(return_value=False)

    mock_spider = MagicMock()
    mock_spider.fetch_results = AsyncMock(
        return_value=(MagicMock(), [{"reference": "42/2026", "buyer_name": "Commune X", "winner_name": "SARL X", "amount_ttc": 5000.0}], 1000)
    )
    mock_client = MagicMock()
    mock_client.close = AsyncMock()
    mock_svc = MagicMock()
    mock_svc._buyer_cache = {}
    mock_svc.ingest_award = AsyncMock(return_value=MagicMock())
    mock_mark = AsyncMock()

    with patch("src.database.session.async_session_factory", return_value=sess_ctx), \
         patch.object(IngestionCoordinator, "get_due_retry_ids", new=AsyncMock(return_value=[])), \
         patch.object(IngestionCoordinator, "get_due_retry_units", new=AsyncMock(return_value=[due_unit])), \
         patch.object(IngestionCoordinator, "mark_retry_result", new=mock_mark), \
         patch("src.scraper.client.PortalHttpClient", return_value=mock_client), \
         patch("src.scraper.results_spider.ResultsSpider", return_value=mock_spider), \
         patch("src.ingestion.awards.service.AwardsIngestionService", return_value=mock_svc), \
         patch("src.workers.tasks._post_ingestion_sync_and_cache", new=AsyncMock()), \
         patch("src.workers.tasks.update_job_state", new=AsyncMock()):
        res = await task_drain_retry_queue({"job_id": "job-retry-aw"}, source_type="awards")

    assert res["units_recovered"] == 1
    assert res["resolved"] == 1
    mock_svc.ingest_award.assert_awaited_once()
    mock_mark.assert_awaited_once()
    assert mock_mark.await_args.kwargs["success"] is True

