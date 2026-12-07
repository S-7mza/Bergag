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

