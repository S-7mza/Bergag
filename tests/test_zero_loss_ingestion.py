from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient
import pytest

from src.api.auth import create_session_token
from src.api.main import app
from src.core.redis_bus import acquire_ingestion_lock, release_ingestion_lock
from src.database.session import get_db_session
from src.ingestion.coordinator import IngestionCoordinator
from src.models.batch import IngestionRetryItem


def test_alembic_008_revision_chain_and_length():
    src = Path("alembic/versions/008_zero_loss_ingestion.py").read_text(encoding="utf-8")
    assert 'revision: str = "008_zero_loss_ingestion"' in src
    assert 'down_revision: Union[str, None] = "007_single_source_search"' in src
    assert len("008_zero_loss_ingestion") <= 32


@pytest.mark.asyncio
async def test_coordinator_exponential_backoff_and_dead_letter():
    item = IngestionRetryItem(
        id=1,
        source_type="bdc",
        portal_id=419001,
        reason="crawl_error",
        status="pending",
        retry_count=4,
        max_retries=5,
    )
    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = item
    session = AsyncMock()
    session.execute.return_value = mock_res

    status = await IngestionCoordinator.mark_retry_result(
        session, source_type="bdc", portal_id=419001, success=False, error="HTTP 502 from TGR"
    )
    assert status == "dead_letter"
    assert item.retry_count == 5
    assert "502" in (item.last_error or "")


@pytest.mark.asyncio
async def test_distributed_lock_prevents_duplicate_batch_trigger():
    await release_ingestion_lock("bdc")
    acquired = await acquire_ingestion_lock("bdc", "test-worker-1", ttl_seconds=60)
    assert acquired is True

    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    try:
        res = client.post(
            "/api/admin/ingestion/batches/trigger",
            json={"pages": 5},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert res.status_code == 409
        body = res.json()
        assert body["status"] == "conflict"
        assert body["conflict"]["domain"] == "bdc"
        assert body["conflict"]["lock_owner"] == "test-worker-1"
        assert body["conflict"]["can_abort"] is True
    finally:
        await release_ingestion_lock("bdc")


def test_admin_ingestion_5_tabs_and_retry_endpoints():
    mock_res = MagicMock()
    mock_res.all.return_value = []
    mock_res.scalar.return_value = 0
    mock_res.scalars.return_value = MagicMock(all=MagicMock(return_value=[]))
    mock_res.rowcount = 1
    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_res
    app.dependency_overrides[get_db_session] = lambda: mock_session

    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}
    try:
        page = client.get("/admin/ingestion")
        assert page.status_code == 200
        assert "ingestionDomain = 'dashboard'" in page.text
        assert "ingestionDomain = 'bdc'" in page.text
        assert "ingestionDomain = 'ao'" in page.text
        assert "File Zéro-Perte" in page.text

        rq = client.get("/api/admin/ingestion/retry-queue", headers=headers)
        assert rq.status_code == 200
        assert "pending_count" in rq.json()

        wd = client.post("/api/admin/ingestion/watchdog/recover", headers=headers)
        assert wd.status_code == 200
        assert wd.json()["status"] == "ok"
    finally:
        app.dependency_overrides.pop(get_db_session, None)


@pytest.mark.asyncio
async def test_recent_profile_includes_ao_alongside_bdc_and_reports_progress(monkeypatch):
    from datetime import datetime, timezone
    from src.api.routes import batches as batches_mod
    from src.core import redis_bus
    import src.database.session as db_sess

    fake_bdc = SimpleNamespace(
        portal_id=880001,
        source_type="bdc",
        reference="10/2026/BDC",
        title="Développement application web IA",
        buyer=SimpleNamespace(name_raw="Ministère A"),
        main_category="Services",
        execution_location="Rabat",
        created_at=datetime.now(timezone.utc),
        deadline_at=datetime.now(timezone.utc),
        line_items=[SimpleNamespace(designation="Portail web", technical_specs="", quantity=1, unit="F")],
    )
    fake_ao = SimpleNamespace(
        portal_id=880002,
        source_type="ao",
        reference="22/2026/AO",
        title="Plateforme data et intelligence artificielle",
        buyer=SimpleNamespace(name_raw="Ministère B"),
        main_category="Services",
        execution_location="Casablanca",
        created_at=datetime.now(timezone.utc),
        deadline_at=datetime.now(timezone.utc),
        line_items=[SimpleNamespace(designation="Système data IA", technical_specs="", quantity=1, unit="F")],
    )

    res_bdc = MagicMock()
    res_bdc.scalars.return_value = MagicMock(all=MagicMock(return_value=[fake_bdc]))
    res_ao = MagicMock()
    res_ao.scalars.return_value = MagicMock(all=MagicMock(return_value=[fake_ao]))

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=[res_bdc, res_ao])
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(db_sess, "async_session_factory", lambda: mock_cm)

    job_id = "test_recent_profile_progress"
    await redis_bus.update_job_state(job_id, status="queued", progress=0, message="init")

    out = await batches_mod._compute_recent_ingested_profile(
        days=2,
        profile_name="special_ai_hybrid",
        source_type="all",
        job_id=job_id,
    )
    assert out["success"] is True
    assert out["summary"]["bdc_count"] >= 1
    assert out["summary"]["ao_count"] >= 1
    assert out["summary"]["total_ingested"] == 2
    assert {item["source_type"] for item in out["important_items"]} == {"bdc", "ao"}

    state = await redis_bus.get_job_status(job_id)
    assert state is not None
    assert state.get("progress") == 100
    assert state.get("status") == "complete"


def test_recent_profile_start_job_endpoint_and_status(monkeypatch):
    from src.api.routes import batches as batches_mod

    async def fake_compute(days=2, profile_name="special_ai_hybrid", source_type="all", job_id=None):
        from src.core.redis_bus import update_job_state

        payload = {
            "success": True,
            "summary": {"total_ingested": 2, "bdc_count": 1, "ao_count": 1},
            "important_items": [],
        }
        if job_id:
            await update_job_state(
                job_id,
                status="complete",
                progress=100,
                message="done",
                result=payload,
            )
        return payload

    monkeypatch.setattr(batches_mod, "_compute_recent_ingested_profile", fake_compute)

    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}

    start_res = client.post(
        "/api/admin/ingestion/recent-profile/start?days=2&profile_name=special_ai_hybrid&source_type=all",
        headers=headers,
    )
    assert start_res.status_code == 202
    body = start_res.json()
    assert body["status"] == "queued"
    job_id = body["job_id"]

    job_res = client.get(f"/api/jobs/{job_id}", headers=headers)
    assert job_res.status_code == 200
    job_data = job_res.json()
    assert "progress" in job_data
    assert job_data["status"] in {"queued", "running", "complete"}


@pytest.mark.asyncio
async def test_sync_batches_with_db_does_not_revert_completed_to_stale_in_progress(monkeypatch):
    from datetime import datetime, timezone
    from src.engine import batch_manager as bm_mod
    from src.engine.batch_manager import IngestionBatchManager, IngestionBatchRecord

    bm = IngestionBatchManager.__new__(IngestionBatchManager)
    bm.active_batch = None
    bm._save_to_storage = MagicMock()
    bm.batches = [
        IngestionBatchRecord(
            batch_id="BATCH-MULTI-1",
            trigger_type="scheduled",
            status="in_progress",
            started_at=datetime.now(timezone.utc),
            cards_scraped=0,
            tenders_ingested=0,
        )
    ]

    db_row = SimpleNamespace(
        batch_id="BATCH-MULTI-1",
        trigger_type="scheduled",
        status="completed",
        started_at=datetime.now(timezone.utc),
        completed_at=datetime.now(timezone.utc),
        duration_seconds=12.5,
        pages_requested=5,
        pages_completed=5,
        cards_scraped=250,
        tenders_ingested=14,
        line_items_extracted=42,
        alerts_dispatched=0,
        quality_score=98.8,
        errors_count=0,
        error_details=None,
        created_by="worker-crawl",
        first_bdc_id=420001,
        last_bdc_id=420014,
        current_step="Terminé",
        current_phase="completed",
        progress_pct=100,
    )

    mock_res = MagicMock()
    mock_res.scalars.return_value = MagicMock(all=MagicMock(return_value=[db_row]))
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(return_value=mock_res)
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(bm_mod, "async_session_factory", lambda: mock_cm)

    await bm._sync_batches_with_db()
    assert len(bm.batches) == 1
    assert bm.batches[0].status == "completed"
    assert bm.batches[0].cards_scraped == 250
    assert bm.batches[0].tenders_ingested == 14


@pytest.mark.asyncio
async def test_mirror_bdc_progress_propagates_abort_and_cancels_task(monkeypatch):
    import asyncio
    from src.core import redis_bus
    from src.workers import tasks as workers_tasks

    monkeypatch.setattr(redis_bus, "get_batch_control", AsyncMock(return_value={"mode": "abort", "batch_id": "BATCH-STUCK"}))
    monkeypatch.setattr(redis_bus, "clear_batch_control", AsyncMock())
    monkeypatch.setattr(workers_tasks, "publish_live_ingestion_state", AsyncMock())

    bm = SimpleNamespace(
        active_batch=SimpleNamespace(batch_id="BATCH-STUCK", to_dict=lambda: {"batch_id": "BATCH-STUCK"}),
        _abort_requested=False,
        _pause_requested=False,
    )

    async def slow_worker():
        await asyncio.sleep(30)

    target_task = asyncio.create_task(slow_worker())
    stop_evt = asyncio.Event()
    await workers_tasks._mirror_bdc_progress(stop_evt, bm, target_task=target_task)
    await asyncio.sleep(0)

    assert bm._abort_requested is True
    assert target_task.cancelled()


@pytest.mark.asyncio
async def test_restart_ingestion_service_clears_locks_and_requeues(monkeypatch):
    from src.api.routes import batches as batches_route
    from src.core import redis_bus

    ctrl_calls = []
    released_locks = []
    cleared_states = []
    enqueued = []

    async def fake_ctrl(domain, batch_id="", mode="abort", requested_by="admin"):
        ctrl_calls.append((domain, mode))
        return True

    async def fake_release(domain, owner=None):
        released_locks.append(domain)
        return True

    async def fake_publish(domain, payload, ttl_seconds=120):
        cleared_states.append((domain, payload))
        return True

    async def fake_enqueue(task_name, *args, **kwargs):
        enqueued.append(task_name)
        return f"job-{task_name}"

    monkeypatch.setattr(redis_bus, "request_batch_control", fake_ctrl)
    monkeypatch.setattr(redis_bus, "release_ingestion_lock", fake_release)
    monkeypatch.setattr(redis_bus, "publish_live_ingestion_state", fake_publish)
    monkeypatch.setattr(redis_bus, "clear_batch_control", AsyncMock())
    monkeypatch.setattr(redis_bus, "clear_all_deferred_jobs", AsyncMock(return_value=2))
    monkeypatch.setattr(redis_bus, "set_cached_json", AsyncMock())
    monkeypatch.setattr(redis_bus, "enqueue_job", fake_enqueue)
    monkeypatch.setattr(batches_route.batch_manager, "abort_batch_async", AsyncMock())
    monkeypatch.setattr(batches_route.batch_manager, "_reconcile_stale_batches", MagicMock())
    monkeypatch.setattr(batches_route.batch_manager, "_save_to_storage", MagicMock())

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=[SimpleNamespace(rowcount=2), SimpleNamespace(rowcount=3)])
    mock_session.commit = AsyncMock()

    res = await batches_route.restart_ingestion_service(
        payload=batches_route.RestartIngestionServiceRequest(requeue_bdc=True, requeue_ao=True, reason="unit_test"),
        user=SimpleNamespace(email="admin@bergag.ma"),
        session=mock_session,
    )

    assert res["status"] == "restarted"
    assert res["batches_closed"] == 2
    assert res["retries_reset"] == 3
    assert res["deferred_cleared"] == 2
    assert ("bdc", "abort") in ctrl_calls
    assert "bdc" in released_locks
    assert ("bdc", None) in cleared_states
    assert res["requeued_jobs"]["bdc"] == "job-task_run_bdc_active_sync"
    assert res["requeued_jobs"]["ao"] == "job-task_run_ao_sync"


@pytest.mark.asyncio
async def test_resume_ingestion_batch_transitions_status_clears_control_and_publishes_live(monkeypatch):
    from src.api.routes import batches as batches_route
    from src.core import redis_bus

    cleared_ctrls = []
    published_states = []
    enqueued_tasks = []

    async def fake_clear_ctrl(domain):
        cleared_ctrls.append(domain)

    async def fake_publish(domain, payload, ttl_seconds=120):
        published_states.append((domain, payload))
        return True

    async def fake_enqueue(task_name, *args, **kwargs):
        enqueued_tasks.append((task_name, kwargs.get("batch_id")))
        return {"job_id": "job-resume-1", "status": "queued"}

    monkeypatch.setattr(redis_bus, "get_ingestion_lock", AsyncMock(return_value=None))
    monkeypatch.setattr(redis_bus, "clear_batch_control", fake_clear_ctrl)
    monkeypatch.setattr(redis_bus, "set_cached_json", AsyncMock())
    monkeypatch.setattr(redis_bus, "publish_live_ingestion_state", fake_publish)
    monkeypatch.setattr(redis_bus, "enqueue_job", fake_enqueue)

    batch_row = SimpleNamespace(
        batch_id="BATCH-PAUSED-1",
        domain="bdc",
        trigger_type="active_sync_100_pct",
        status="paused",
        pause_requested=True,
        current_phase="bdc_item",
        current_step="En pause",
        progress_pct=42,
        pages_requested=35,
        pages_completed=35,
        cards_scraped=120,
        tenders_ingested=50,
        errors_count=0,
    )
    mock_scalar = MagicMock(scalar_one_or_none=MagicMock(return_value=batch_row))
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(return_value=mock_scalar)
    mock_session.commit = AsyncMock()

    res = await batches_route.resume_ingestion_batch(
        batch_id="BATCH-PAUSED-1",
        user=SimpleNamespace(full_name="Admin Test"),
        session=mock_session,
    )

    assert res["status"] == "resume_started"
    assert batch_row.status == "in_progress"
    assert batch_row.pause_requested is False
    assert "bdc" in cleared_ctrls
    assert len(published_states) == 1
    assert published_states[0][0] == "bdc"
    assert published_states[0][1]["status"] == "in_progress"
    assert ("task_resume_batch", "BATCH-PAUSED-1") in enqueued_tasks


@pytest.mark.asyncio
async def test_live_ingestion_progress_endpoint_returns_active_batches(monkeypatch):
    from src.api.routes import batches as batches_route
    from src.core import redis_bus

    async def fake_live(domain):
        if domain == "bdc":
            return {
                "batch_id": "BATCH-ACTIF-77",
                "status": "in_progress",
                "progress_pct": 64,
                "current_step": "Phase 2 : 185/290 traités",
                "tenders_ingested": 185,
            }
        return None

    monkeypatch.setattr(redis_bus, "get_live_ingestion_state", fake_live)
    res = await batches_route.get_live_ingestion_progress(user=SimpleNamespace(email="admin@bergag.ma"))
    assert res["has_active"] is True
    assert res["primary"]["batch_id"] == "BATCH-ACTIF-77"
    assert res["primary"]["domain"] == "bdc"
    assert res["primary"]["progress_pct"] == 64


@pytest.mark.asyncio
async def test_ao_catchup_missing_tracks_achievement_rate_and_converges_to_100(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    from src.ingestion.ao.pipeline import AoIngestionPipeline

    pipeline = AoIngestionPipeline(ledger_path=tmp_path / "ao_cu.json")
    now_utc = datetime.now(timezone.utc)

    def _mk_card(i: int):
        return {
            "portal_id": 10000000000 + i,
            "ref_consultation": i,
            "org_acronyme": "tst",
            "source_type": "ao",
            "reference": f"AO-{i}/2026",
            "title": f"Projet IA {i}",
            "buyer_name": "Organisme Public",
            "main_category": "Services",
            "procedure_type": "AOO",
            "deadline_at": now_utc + timedelta(days=20),
            "published_at": now_utc,
            "published_at_verified": True,
            "portal_detail_url": f"https://www.marchespublics.gov.ma/test/{i}",
            "status": "active",
        }

    # Portal has 150 active, DB starts with 50 -> missing_target = 100.
    # Stage 1 yields first 5 missing cards -> must report 5/100 = 5.0% progress!
    stage1_cards = [_mk_card(i) for i in range(1, 6)]
    stage2_cards = [_mk_card(i) for i in range(6, 101)]
    observed_progress = []

    db_count_val = 50

    async def fake_upsert(self_svc, card, batch_id=None):
        nonlocal db_count_val
        db_count_val += 1
        if pipeline.current_run:
            observed_progress.append((
                pipeline.current_run.get("missing_reached"),
                pipeline.current_run.get("missing_target"),
                pipeline.current_run.get("missing_achievement_pct"),
            ))

    async def fake_fetch_window(self_sp, ws, we, mode="deadline", max_pages=10, **kwargs):
        if ws.isoformat() == "2026-12-07":
            return stage1_cards
        return stage2_cards

    async def fake_audit_windows(max_days=365, leaf_threshold=150, strict_recheck=False, mode="deadline", **kwargs):
        if not strict_recheck and mode == "deadline":
            return {"incomplete_windows": [{"start_date": "2026-12-07", "end_date": "2026-12-14", "pages_needed": 1, "deficit": 5}], "pages_to_crawl": 1}
        if strict_recheck and mode == "deadline":
            return {"incomplete_windows": [{"start_date": "2026-12-15", "end_date": "2026-12-31", "pages_needed": 2, "deficit": 95}], "pages_to_crawl": 2}
        return {"incomplete_windows": [], "pages_to_crawl": 0}

    fake_res = MagicMock()
    fake_res.scalars.return_value.all.return_value = []
    fake_res.all.return_value = []
    fake_res.scalar.side_effect = lambda: db_count_val
    fake_res.scalar_one_or_none.return_value = None

    mock_sess = AsyncMock()
    mock_sess.execute = AsyncMock(return_value=fake_res)
    mock_sess.commit = AsyncMock()
    mock_sess.rollback = AsyncMock()
    mock_sess.add = MagicMock()
    mock_factory = MagicMock()
    mock_factory.return_value.__aenter__ = AsyncMock(return_value=mock_sess)
    mock_factory.return_value.__aexit__ = AsyncMock(return_value=False)

    monkeypatch.setattr(pipeline, "audit_ao_windows", fake_audit_windows)

    with patch("src.ingestion.ao.pipeline.async_session_factory", mock_factory), \
         patch("src.ingestion.ao.spider.AoIngestionSpider.probe_portal_total_active", AsyncMock(return_value=150)), \
         patch("src.ingestion.ao.spider.AoIngestionSpider.fetch_ao_window_cards", side_effect=fake_fetch_window, autospec=True), \
         patch("src.ingestion.ao.spider.AoIngestionSpider.fetch_ao_card_detail", AsyncMock(side_effect=lambda c: c)), \
         patch("src.ingestion.ao.service.AoIngestionService.upsert_ao", side_effect=fake_upsert, autospec=True), \
         patch("src.ingestion.coordinator.IngestionCoordinator.save_batch_checkpoint", AsyncMock()), \
         patch("src.core.redis_bus.get_batch_control", AsyncMock(return_value=None)), \
         patch("src.core.redis_bus.clear_batch_control", AsyncMock()):
        res = await pipeline.run(
            max_pages=60,
            include_awards=False,
            include_active=True,
            full_backfill=True,
            catchup_missing=True,
            triggered_by="Test",
        )

    assert res["status"] == "completed"
    assert res["missing_only"] is True
    assert res["missing_target"] == 100
    assert res["missing_reached"] == 100
    assert res["missing_achievement_pct"] == 100.0
    # Wait: verify after the 5th missing AO, achievement was 5 / 100 = 5.0%!
    assert (5, 100, 5.0) in observed_progress


@pytest.mark.asyncio
async def test_trigger_ao_catchup_missing_endpoint_queues_job(monkeypatch):
    from src.api.routes import batches as batches_route
    from src.core import redis_bus

    enqueued = []

    async def fake_enqueue(task_name, *args, **kwargs):
        enqueued.append((task_name, kwargs))
        return {"job_id": "job-cu-1", "backend": "arq"}

    monkeypatch.setattr(redis_bus, "get_ingestion_lock", AsyncMock(return_value=None))
    monkeypatch.setattr(redis_bus, "enqueue_job", fake_enqueue)
    monkeypatch.setattr(redis_bus, "publish_live_ingestion_state", AsyncMock())

    res = await batches_route.trigger_ao_catchup_missing(
        include_awards=False,
        user=SimpleNamespace(full_name="Admin Test"),
    )

    assert res["success"] is True
    assert res["status"] == "started"
    assert enqueued[0][0] == "task_run_ao_sync"
    assert enqueued[0][1]["catchup_missing"] is True
    assert enqueued[0][1]["windowed"] is True
    assert enqueued[0][1]["full_backfill"] is True


@pytest.mark.asyncio
async def test_dashboard_excludes_completed_active_batch_from_live_banner(monkeypatch):
    from src.api.routes import batches as batches_route
    from src.core import redis_bus
    from src.ingestion.coordinator import IngestionCoordinator

    monkeypatch.setattr(
        batches_route.batch_manager,
        "get_dashboard_state",
        AsyncMock(return_value={
            "active_batch": {
                "batch_id": "BATCH-DONE-1",
                "status": "completed",
                "progress_pct": 100,
                "current_step": "Phase 4 : Lot terminé avec succès ! 250 BDC intégrés",
            },
            "batches": [],
        }),
    )
    monkeypatch.setattr(
        redis_bus,
        "get_live_ingestion_state",
        AsyncMock(side_effect=lambda dom: {
            "batch_id": "BATCH-DONE-1",
            "status": "completed",
            "progress_pct": 100,
        } if dom == "bdc" else None),
    )
    monkeypatch.setattr(redis_bus, "get_ingestion_lock", AsyncMock(return_value=None))
    monkeypatch.setattr(redis_bus, "list_deferred_jobs", AsyncMock(return_value=[]))
    monkeypatch.setattr(IngestionCoordinator, "get_retry_queue_summary", AsyncMock(return_value={"pending_count": 0, "dead_letter_count": 0, "resolved_count": 0, "due_now_count": 0, "items": []}))
    monkeypatch.setattr(IngestionCoordinator, "list_resumable_batches", AsyncMock(return_value=[]))

    res = await batches_route.get_ingestion_dashboard(
        user=SimpleNamespace(email="admin@bergag.ma"),
        session=AsyncMock(),
    )
    assert res["active_batch"] is None
    assert res["live_pipelines"]["bdc"] is None


