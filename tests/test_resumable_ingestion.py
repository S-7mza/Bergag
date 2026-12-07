import pytest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from src.core import redis_bus
from src.engine.batch_manager import IngestionBatchManager
from src.ingestion.ao.pipeline import AoIngestionPipeline
from src.ingestion.coordinator import IngestionCoordinator
from src.models.batch import IngestionBatch
from src.workers.tasks import crawl_worker_on_startup, task_run_ao_sync


def _make_fake_session_factory(execute_handler=None):
    session = AsyncMock()
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.flush = AsyncMock()
    if execute_handler is not None:
        session.execute = AsyncMock(side_effect=execute_handler)
    else:
        empty_res = MagicMock()
        empty_res.scalar_one_or_none.return_value = None
        empty_res.scalars.return_value.all.return_value = []
        empty_res.all.return_value = []
        empty_res.rowcount = 0
        session.execute = AsyncMock(return_value=empty_res)

    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    factory.return_value.__aexit__.return_value = False
    return factory, session


@pytest.mark.asyncio
async def test_ao_chunked_pause_and_true_resume(tmp_path):
    pipeline = AoIngestionPipeline(ledger_path=tmp_path / "ao_ledger.json")
    now_utc = datetime.now(timezone.utc)
    cards = [
        {
            "portal_id": 10000000000 + i,
            "ref_consultation": i,
            "org_acronyme": "tst",
            "source_type": "ao",
            "reference": f"AO-{i}/2026",
            "title": f"Plateforme Data {i}",
            "buyer_name": "Ministère Test",
            "main_category": "Services",
            "procedure_type": "AOO",
            "deadline_at": now_utc + timedelta(days=15),
            "published_at": now_utc,
            "published_at_verified": True,
            "portal_detail_url": f"https://www.marchespublics.gov.ma/test/{i}",
            "status": "active",
        }
        for i in range(1, 16)
    ]

    saved_checkpoints = []
    paused_calls = []

    async def fake_save_cp(sess, batch_id, cp_data, **kwargs):
        saved_checkpoints.append((batch_id, dict(cp_data)))

    async def fake_mark_paused(sess, batch_id, **kwargs):
        paused_calls.append((batch_id, dict(kwargs)))

    fetched_run1 = []

    async def fake_fetch_detail_run1(card):
        pid = int(card["portal_id"])
        fetched_run1.append(pid)
        if len(fetched_run1) == 10:
            # Request clean pause after first 10-card chunk
            pipeline.request_pause()
        return {**card, "lots": [{"lot_num": 1, "title": "Lot 1"}]}

    factory1, _ = _make_fake_session_factory()
    with patch("src.ingestion.ao.pipeline.async_session_factory", factory1), \
         patch("src.ingestion.ao.spider.AoIngestionSpider.discover_active_ao_cards", AsyncMock(return_value=cards)), \
         patch("src.ingestion.ao.spider.AoIngestionSpider.fetch_ao_card_detail", side_effect=fake_fetch_detail_run1), \
         patch("src.ingestion.ao.service.AoIngestionService.upsert_ao", AsyncMock()), \
         patch("src.ingestion.coordinator.IngestionCoordinator.save_batch_checkpoint", side_effect=fake_save_cp), \
         patch("src.ingestion.coordinator.IngestionCoordinator.mark_batch_paused", side_effect=fake_mark_paused), \
         patch("src.core.redis_bus.get_batch_control", AsyncMock(return_value=None)):
        res1 = await pipeline.run(max_pages=5, include_awards=False, triggered_by="Test", full_backfill=True)

    assert res1["status"] == "paused"
    assert len(fetched_run1) == 10
    assert len(paused_calls) == 1
    cp_after_pause = paused_calls[0][1]["checkpoint_data"]
    assert len(cp_after_pause["discovered_cards"]) == 15
    assert len(cp_after_pause["processed_ids"]) == 10

    # Now resume from the saved checkpoint and confirm Discovery is skipped & only remaining 5 IDs run
    paused_row = IngestionBatch(
        batch_id=res1["batch_id"],
        domain="ao",
        trigger_type="ao",
        status="paused",
        started_at=now_utc,
        tenders_ingested=10,
        errors_count=0,
        resume_eligible=True,
        auto_resume=True,
        checkpoint_data=cp_after_pause,
    )

    def _resume_exec(stmt):
        res = MagicMock()
        s_txt = str(stmt)
        if "SELECT ingestion_batches.pause_requested" in s_txt and "checkpoint_data" not in s_txt:
            res.scalar_one_or_none.return_value = False
        elif "FROM ingestion_batches" in s_txt:
            res.scalar_one_or_none.return_value = paused_row
        else:
            res.scalar_one_or_none.return_value = None
            res.scalars.return_value.all.return_value = []
            res.all.return_value = []
        return res

    fetched_run2 = []

    async def fake_fetch_detail_run2(card):
        fetched_run2.append(int(card["portal_id"]))
        return {**card, "lots": [{"lot_num": 1, "title": "Lot 1"}]}

    mock_discover = AsyncMock()
    factory2, _ = _make_fake_session_factory(_resume_exec)
    with patch("src.ingestion.ao.pipeline.async_session_factory", factory2), \
         patch("src.ingestion.ao.spider.AoIngestionSpider.discover_active_ao_cards", mock_discover), \
         patch("src.ingestion.ao.spider.AoIngestionSpider.fetch_ao_card_detail", side_effect=fake_fetch_detail_run2), \
         patch("src.ingestion.ao.service.AoIngestionService.upsert_ao", AsyncMock()), \
         patch("src.ingestion.coordinator.IngestionCoordinator.save_batch_checkpoint", AsyncMock()), \
         patch("src.core.redis_bus.get_batch_control", AsyncMock(return_value=None)):
        res2 = await pipeline.run(resume_batch_id=res1["batch_id"], triggered_by="Resume Test")

    mock_discover.assert_not_awaited()
    assert fetched_run2 == [10000000011, 10000000012, 10000000013, 10000000014, 10000000015]
    assert res2["status"] == "completed"
    assert res2["ingested"] == 15


@pytest.mark.asyncio
async def test_bdc_active_sync_pause_and_resume(tmp_path):
    bm = IngestionBatchManager()
    bm.STORAGE_FILE = tmp_path / "bdc_batches.json"
    bm.BACKFILL_QUEUE_FILE = tmp_path / "backfill.json"
    bm.batches = []

    now_utc = datetime.now(timezone.utc)
    portal_cards = [
        {"portal_id": pid, "reference": f"BDC-{pid}", "title": f"BDC Test {pid}", "buyer_name": "Buyer", "deadline_at": (now_utc + timedelta(days=5)).isoformat()}
        for pid in (401, 402, 403, 404)
    ]

    fetched_p1 = []
    paused_calls = []

    async def fake_fetch_detail_1(pid):
        fetched_p1.append(pid)
        if len(fetched_p1) == 2:
            bm._pause_requested = True
        return MagicMock(), {"portal_id": pid, "reference": f"BDC-{pid}", "title": f"BDC {pid}", "buyer_name": "Buyer", "line_items": []}

    async def fake_mark_paused(sess, batch_id, **kwargs):
        paused_calls.append((batch_id, dict(kwargs)))

    factory1, _ = _make_fake_session_factory()
    with patch("src.engine.batch_manager.async_session_factory", factory1), \
         patch("src.scraper.listing_spider.ListingSpider.fetch_all_active_cards", AsyncMock(return_value=(4, portal_cards))), \
         patch("src.scraper.detail_spider.DetailSpider.fetch_detail", side_effect=fake_fetch_detail_1), \
         patch("src.scraper.ingestion_service.IngestionService.ingest_tender_detail", AsyncMock()), \
         patch("src.ingestion.coordinator.IngestionCoordinator.save_batch_checkpoint", AsyncMock()), \
         patch("src.ingestion.coordinator.IngestionCoordinator.mark_batch_paused", side_effect=fake_mark_paused), \
         patch("src.ingestion.coordinator.IngestionCoordinator.mark_retry_result", AsyncMock()), \
         patch("src.core.redis_bus.get_batch_control", AsyncMock(return_value=None)):
        rec1 = await bm.execute_active_sync_batch(user_name="Admin")

    assert rec1.status == "paused"
    assert sorted(fetched_p1) == [403, 404]  # reverse sorted missing_pids -> 404, 403 processed first!
    assert len(paused_calls) == 1
    cp_bdc = paused_calls[0][1]["checkpoint_data"]
    assert cp_bdc["processed_ids"] == [403, 404]

    paused_db = IngestionBatch(
        batch_id=rec1.batch_id,
        domain="bdc",
        trigger_type="active_sync_100_pct",
        status="paused",
        started_at=now_utc,
        tenders_ingested=2,
        errors_count=0,
        resume_eligible=True,
        auto_resume=True,
        checkpoint_data=cp_bdc,
    )

    def _exec_resume(stmt):
        res = MagicMock()
        s_txt = str(stmt)
        if "SELECT ingestion_batches.pause_requested" in s_txt and "checkpoint_data" not in s_txt:
            res.scalar_one_or_none.return_value = False
        elif "FROM ingestion_batches" in str(stmt):
            res.scalar_one_or_none.return_value = paused_db
        else:
            res.scalar_one_or_none.return_value = None
            res.scalars.return_value.all.return_value = []
            res.all.return_value = []
            res.rowcount = 0
        return res

    fetched_p2 = []

    async def fake_fetch_detail_2(pid):
        fetched_p2.append(pid)
        return MagicMock(), {"portal_id": pid, "reference": f"BDC-{pid}", "title": f"BDC {pid}", "buyer_name": "Buyer", "line_items": []}

    mock_disc = AsyncMock()
    factory2, _ = _make_fake_session_factory(_exec_resume)
    with patch("src.engine.batch_manager.async_session_factory", factory2), \
         patch("src.scraper.listing_spider.ListingSpider.fetch_all_active_cards", mock_disc), \
         patch("src.scraper.detail_spider.DetailSpider.fetch_detail", side_effect=fake_fetch_detail_2), \
         patch("src.scraper.ingestion_service.IngestionService.ingest_tender_detail", AsyncMock()), \
         patch("src.ingestion.coordinator.IngestionCoordinator.save_batch_checkpoint", AsyncMock()), \
         patch("src.ingestion.coordinator.IngestionCoordinator.mark_retry_result", AsyncMock()), \
         patch.object(bm, "_run_post_ingestion_scoring", AsyncMock()), \
         patch.object(bm, "audit_active_tenders_coverage", AsyncMock(return_value={})), \
         patch("src.core.redis_bus.get_batch_control", AsyncMock(return_value=None)):
        rec2 = await bm.execute_active_sync_batch(user_name="Resume Admin", resume_batch_id=rec1.batch_id)

    mock_disc.assert_not_awaited()
    assert sorted(fetched_p2) == [401, 402]
    assert rec2.status == "completed"


@pytest.mark.asyncio
async def test_worker_startup_recovery_and_auto_resume():
    old_hb = datetime.now(timezone.utc) - timedelta(minutes=10)
    orphaned_batch = IngestionBatch(
        batch_id="BATCH-AO-CRASH-1",
        domain="ao",
        trigger_type="ao",
        status="in_progress",
        started_at=old_hb,
        checkpoint_updated_at=old_hb,
        resume_eligible=True,
        auto_resume=True,
        checkpoint_data={"discovered_cards": [{"portal_id": 1}], "processed_ids": []},
        events_log=[],
    )

    def _exec_boot(stmt):
        res = MagicMock()
        s = str(stmt)
        if "FROM ingestion_batches" in s:
            res.scalars.return_value.all.return_value = [orphaned_batch]
        else:
            res.rowcount = 0
        return res

    factory, _ = _make_fake_session_factory(_exec_boot)
    mock_enq = AsyncMock(return_value={"job_id": "auto-res-1"})
    with patch("src.database.session.async_session_factory", factory), \
         patch("src.workers.tasks.enqueue_job", mock_enq), \
         patch("src.ingestion.coordinator.release_ingestion_lock", AsyncMock()):
        await crawl_worker_on_startup({})

    assert orphaned_batch.status == "paused"
    assert orphaned_batch.crawl_stop_reason == "server_restart"
    mock_enq.assert_awaited_once()
    call_kwargs = mock_enq.call_args.kwargs
    assert call_kwargs["batch_id"] == "BATCH-AO-CRASH-1"
    assert isinstance(call_kwargs["_defer_by"], timedelta)


@pytest.mark.asyncio
async def test_lock_collision_defers_instead_of_dropping():
    redis_bus._LOCAL_LOCKS.clear()
    redis_bus._LOCAL_PENDING_JOBS.clear()

    with patch.object(redis_bus, "get_redis_client", AsyncMock(return_value=None)):
        acquired = await redis_bus.acquire_ingestion_lock("ao", "manual-run", ttl_seconds=3600)
        assert acquired is True

        mock_enq = AsyncMock(return_value={"job_id": "def-1"})
        with patch("src.workers.tasks.enqueue_job", mock_enq):
            res = await task_run_ao_sync(
                {"job_id": "sched-ao-1"},
                max_pages=10,
                include_awards=False,
                pub_window_days=2,
            )

        assert res["status"] == "deferred"
        mock_enq.assert_awaited_once()
        assert mock_enq.call_args.kwargs["defer_attempt"] == 1
        assert isinstance(mock_enq.call_args.kwargs["_defer_by"], timedelta)

        pending = await redis_bus.list_deferred_jobs()
        assert len(pending) == 1
        assert pending[0]["domain"] == "ao"
        assert pending[0]["task_name"] == "task_run_ao_sync"
        await redis_bus.release_ingestion_lock("ao", owner="manual-run")


def test_admin_ingestion_resumable_api_and_ui():
    from src.api.main import app
    from src.api.auth import User, get_current_user
    from src.database.session import get_db_session

    admin_user = User(
        id="u1",
        email="admin@bergag.ma",
        full_name="Admin Test",
        title="Admin",
        role="admin",
        avatar_color="emerald",
        permissions=["*"],
        allowed_profiles=["*"],
    )
    fake_paused = IngestionBatch(
        batch_id="BATCH-AO-PAUSED-99",
        domain="ao",
        trigger_type="ao",
        status="paused",
        started_at=datetime.now(timezone.utc),
        tenders_ingested=120,
        errors_count=0,
        resume_eligible=True,
        auto_resume=True,
        pause_requested=False,
        checkpoint_data={"discovered_ids": list(range(1, 201)), "processed_ids": list(range(1, 121))},
    )

    mock_sess = AsyncMock()
    mock_sess.commit = AsyncMock()
    mock_sess.rollback = AsyncMock()

    async def fake_execute(stmt):
        r = MagicMock()
        r.scalar_one_or_none.return_value = fake_paused
        r.scalars.return_value.all.return_value = [fake_paused]
        r.all.return_value = []
        r.scalar.return_value = 0
        return r

    mock_sess.execute = AsyncMock(side_effect=fake_execute)

    async def _override_db():
        yield mock_sess

    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[get_db_session] = _override_db
    try:
        client = TestClient(app)

        # 1. Page HTML contains Recovery Banner, 4-stage Stepper, and Pause/Resume controls
        page_resp = client.get("/admin/ingestion")
        assert page_resp.status_code == 200
        assert "1. Discovery" in page_resp.text
        assert "Pause propre" in page_resp.text
        assert "Continuer" in page_resp.text

        # 2. Dashboard returns resumable_batches, queued_jobs, live_pipelines
        dash_resp = client.get("/api/admin/ingestion/dashboard")
        assert dash_resp.status_code == 200
        dash = dash_resp.json()
        assert "resumable_batches" in dash
        assert "queued_jobs" in dash
        assert "live_pipelines" in dash
        assert len(dash["resumable_batches"]) == 1
        assert dash["resumable_batches"][0]["remaining_count"] == 80

        # 3. Pause / Resume / Dismiss endpoints work cleanly
        with patch("src.engine.batch_manager.batch_manager.pause_batch_async", AsyncMock(return_value={"status": "pause_requested"})):
            p_resp = client.post("/api/admin/ingestion/batches/BATCH-AO-PAUSED-99/pause")
            assert p_resp.status_code == 200
            assert p_resp.json()["status"] == "pause_requested"

        with patch("src.core.redis_bus.get_ingestion_lock", AsyncMock(return_value=None)), \
             patch("src.core.redis_bus.enqueue_job", AsyncMock(return_value={"job_id": "res-99"})):
            r_resp = client.post("/api/admin/ingestion/batches/BATCH-AO-PAUSED-99/resume")
            assert r_resp.status_code == 202
            assert r_resp.json()["status"] == "resume_started"
            assert r_resp.json()["domain"] == "ao"

        d_resp = client.post("/api/admin/ingestion/batches/BATCH-AO-PAUSED-99/dismiss")
        assert d_resp.status_code == 200
        assert d_resp.json()["status"] == "dismissed"
        assert fake_paused.resume_eligible is False
    finally:
        app.dependency_overrides.clear()
