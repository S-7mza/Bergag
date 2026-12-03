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
