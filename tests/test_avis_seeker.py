from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.asyncio
async def test_seek_bdc_first_missing_skips_when_count_complete(tmp_path):
    from src.ingestion import seeker

    # 100 items on portal (2 pages), all 100 in DB
    db_ids = set(range(1000, 1100))

    db_res = MagicMock()
    db_res.scalars.return_value.all.return_value = list(db_ids)
    cov_res = MagicMock()
    cov_res.scalar_one_or_none.return_value = None

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute = AsyncMock(side_effect=[db_res, cov_res])

    spider = MagicMock()
    p1_cards = [{"portal_id": pid} for pid in range(1099, 1049, -1)]
    spider.fetch_by_date = AsyncMock(return_value=(MagicMock(), p1_cards, 100))

    with patch.object(seeker, "SEEKER_LEDGER_FILE", tmp_path / "seeker.json"):
        res = await seeker.seek_bdc_first_missing(
            "01/01/2025",
            "31/12/2025",
            spider=spider,
            page_size=50,
            session=mock_session,
        )

    assert res["status"] == "complete"
    assert res["found"] is False
    assert res["probes"] == 1
    assert res["db_count"] == 100
    assert res["portal_total"] == 100
    assert spider.fetch_by_date.await_count == 1


@pytest.mark.asyncio
async def test_seek_bdc_first_missing_jumps_in_log_p_past_existing_pages(tmp_path):
    from src.ingestion import seeker

    # 100 pages * 50 = 5,000 items (portal_id 5000 down to 1).
    # First 70 pages (5000 down to 1501 -> 3500 items) already in DB; pages 71..100 missing.
    db_ids = set(range(1501, 5001))

    db_res = MagicMock()
    db_res.scalars.return_value.all.return_value = list(db_ids)
    cov_res = MagicMock()
    cov_res.scalar_one_or_none.return_value = None

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute = AsyncMock(side_effect=[db_res, cov_res])

    async def fake_fetch_by_date(start_str, end_date_str=None, page=1, page_size=50):
        hi = 5000 - (page - 1) * page_size
        lo = max(1, hi - page_size + 1)
        cards = [{"portal_id": pid} for pid in range(hi, lo - 1, -1)]
        return MagicMock(), cards, 5000

    spider = MagicMock()
    spider.fetch_by_date = AsyncMock(side_effect=fake_fetch_by_date)

    with patch.object(seeker, "SEEKER_LEDGER_FILE", tmp_path / "seeker.json"):
        res = await seeker.seek_bdc_first_missing(
            "01/01/2025",
            "31/12/2025",
            spider=spider,
            page_size=50,
            session=mock_session,
        )

    assert res["found"] is True
    assert res["status"] == "partial"
    assert res["start_page"] == 71
    assert res["total_pages"] == 100
    assert res["probes"] <= 12  # O(log2 100) << 70 sequential pages
    assert res["seeker"]["next_start_page"] == 71


@pytest.mark.asyncio
async def test_seek_awards_start_page_jumps_to_target_year_and_first_missing(tmp_path):
    from src.ingestion import seeker
    from src.ingestion.awards.matcher import compute_compound_ref_key

    # 30 pages total (1500 items):
    # - pages 1..10: 2026
    # - pages 11..20: 2025
    # - pages 21..30: 2024 (pages 21..25 known in DB; pages 26..30 missing!)
    def cards_for_page(page: int):
        if page <= 10:
            yr = 2026
            day = max(1, 28 - page)
        elif page <= 20:
            yr = 2025
            day = max(1, 28 - (page - 10))
        else:
            yr = 2024
            day = max(1, 28 - (page - 20))
        return [
            {
                "reference": f"{page:02d}-{i:02d}/{yr}",
                "buyer_name": "Commune Rabat",
                "winner_name": f"STE {page}-{i}",
                "published_at": f"{yr}-06-{day:02d}T10:00:00+00:00",
                "amount_ttc": 10000.0,
            }
            for i in range(50)
        ]

    # DB knows all of pages 21..25 in 2024 (250 items)
    known_2024 = {}
    for pg in range(21, 26):
        for c in cards_for_page(pg):
            ck = compute_compound_ref_key(c["buyer_name"], c["reference"])[:255]
            known_2024[ck] = (ck, c["winner_name"], datetime.fromisoformat(c["published_at"]))

    last_fetched_pages = []

    async def fake_fetch_results(page=1, page_size=50, **kwargs):
        last_fetched_pages.append(page)
        return MagicMock(), cards_for_page(page), 1500

    spider = MagicMock()
    spider.fetch_results = AsyncMock(side_effect=fake_fetch_results)

    async def fake_execute(stmt, *args, **kwargs):
        res = MagicMock()
        sql_txt = str(stmt)
        if "source_coverage_ledger" in sql_txt.lower():
            res.scalar_one_or_none.return_value = None
            return res
        if "count(" in sql_txt.lower():
            # For 2024 scope count or `db_above` count
            params = stmt.compile().params
            dts = [v for v in params.values() if isinstance(v, datetime)]
            if len(dts) == 2:
                lo_dt, hi_dt = min(dts), max(dts)
                cnt = sum(1 for _, _, dt in known_2024.values() if lo_dt <= dt <= hi_dt)
            else:
                cnt = len(known_2024)
            res.scalar.return_value = cnt
            return res
        # Known pairs query
        params = stmt.compile().params
        in_vals = []
        for v in params.values():
            if isinstance(v, (list, tuple, set)):
                in_vals.extend(v)
        res.all.return_value = [
            (ck, w) for ck, w, _ in known_2024.values() if not in_vals or ck in in_vals
        ]
        return res

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute = AsyncMock(side_effect=fake_execute)

    with patch.object(seeker, "SEEKER_LEDGER_FILE", tmp_path / "seeker.json"):
        rep = await seeker.seek_awards_start_page(
            year=2024,
            spider=spider,
            page_size=50,
            session=mock_session,
        )

    assert rep["status"] == "partial"
    assert rep["start_page_for_year"] == 21
    assert rep["end_page_for_year"] == 30
    assert rep["start_page"] == 26
    assert rep["probes"] < 20  # O(log P), did not walk pages 1..25 sequentially
    assert rep["seeker"]["year"] == 2024
    assert rep["seeker"]["next_start_page"] == 26


@pytest.mark.asyncio
async def test_seek_awards_respects_time_budget(tmp_path):
    import asyncio as _asyncio
    from src.ingestion import seeker

    async def slow_fetch(page=1, page_size=50, **kwargs):
        if page == 1:
            return MagicMock(), [{"reference": "01/2026", "buyer_name": "B", "winner_name": "W", "published_at": "2026-12-01"}], 350000
        await _asyncio.sleep(0.25)
        return MagicMock(), [{"reference": "01/2025", "buyer_name": "B", "winner_name": "W", "published_at": "2025-06-01"}], 350000

    spider = MagicMock()
    spider.fetch_results = AsyncMock(side_effect=slow_fetch)

    cnt_res = MagicMock()
    cnt_res.scalar.return_value = 0
    cov_res = MagicMock()
    cov_res.scalar_one_or_none.return_value = None

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute = AsyncMock(side_effect=[cnt_res, cov_res])

    with patch.object(seeker, "SEEKER_LEDGER_FILE", tmp_path / "seeker.json"):
        rep = await seeker.seek_awards_start_page(
            year=2025,
            spider=spider,
            page_size=50,
            session=mock_session,
            max_duration_seconds=0.35,
        )

    assert rep["success"] is True
    assert rep["timed_out"] is True
    assert rep["probes"] <= 3


@pytest.mark.asyncio
async def test_run_historical_crawl_cycle_starts_at_seeker_page(tmp_path):
    from src.ingestion import seeker
    from src.scheduler.jobs import run_historical_crawl_cycle

    crawled_pages = []

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    existing_res = MagicMock()
    existing_res.scalars.return_value.all.return_value = [2001, 2002]
    mock_session.execute = AsyncMock(return_value=existing_res)
    session_ctx = AsyncMock()
    session_ctx.__aenter__ = AsyncMock(return_value=mock_session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)

    mock_spider = MagicMock()

    async def fake_fetch_by_date(date_str, end_date_str=None, page=1, page_size=50):
        crawled_pages.append(page)
        return MagicMock(), [{"portal_id": 2001, "reference": "01/2025", "title": "A", "buyer_name": "B", "published_at": "2025-05-10"}], 5000

    mock_spider.fetch_by_date = AsyncMock(side_effect=fake_fetch_by_date)
    mock_service = MagicMock()
    mock_service.listing_spider = mock_spider
    mock_service.tender_exists = AsyncMock(return_value=True)

    fake_seek = AsyncMock(return_value={
        "status": "partial",
        "start_page": 71,
        "total_pages": 100,
        "db_count": 3500,
        "portal_total": 5000,
        "probes": 7,
    })

    mock_client = MagicMock()
    mock_client.close = AsyncMock()

    with patch("src.scheduler.jobs.async_session_factory", return_value=session_ctx), \
         patch("src.scheduler.jobs.PortalHttpClient", return_value=mock_client), \
         patch("src.scheduler.jobs.IngestionService", return_value=mock_service), \
         patch("src.scheduler.jobs.load_all_profiles", return_value=[]), \
         patch("src.ingestion.seeker.seek_bdc_first_missing", new=fake_seek), \
         patch("src.ingestion.seeker.save_seeker_position", new=AsyncMock()) as mock_save, \
         patch.object(seeker, "SEEKER_LEDGER_FILE", tmp_path / "seeker.json"):
        await run_historical_crawl_cycle(
            start_date="01/01/2025",
            end_date="31/12/2025",
            max_pages=2,
            send_emails=False,
        )

    fake_seek.assert_awaited_once()
    assert crawled_pages == [71, 72]  # Jumped directly to 71, never touched pages 1..70
    mock_save.assert_awaited_once()
    saved_payload = mock_save.await_args.args[0]
    assert saved_payload["last_page_scanned"] == 72
    assert saved_payload["next_start_page"] == 73
    assert saved_payload["last_date_reached"] == "2025-05-10"


@pytest.mark.asyncio
async def test_awards_pipeline_auto_seek_starts_from_seeker_page(tmp_path):
    from src.ingestion.awards.pipeline import AwardsIngestionPipeline

    fetched_pages = []
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    known_res = MagicMock()
    known_res.all.return_value = []
    mock_session.execute = AsyncMock(return_value=known_res)
    session_ctx = AsyncMock()
    session_ctx.__aenter__ = AsyncMock(return_value=mock_session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)

    async def fake_fetch(page=1, **kwargs):
        fetched_pages.append(page)
        return MagicMock(), [
            {
                "reference": "05/2024",
                "buyer_name": "Commune Fes",
                "winner_name": "STE ALPHA",
                "amount_ttc": 5000.0,
                "published_at": "2024-04-12",
            }
        ], 70000

    spider = MagicMock()
    spider.fetch_results = AsyncMock(side_effect=fake_fetch)
    mock_svc = MagicMock()
    mock_svc.matcher = MagicMock()
    mock_svc.ingest_award = AsyncMock(
        return_value=MagicMock(
            reference="05/2024",
            winner_name="STE ALPHA",
            amount_ttc=Decimal("5000.00"),
            status="Attribué",
            buyer_name_raw="Commune Fes",
            tender_id=None,
        )
    )

    fake_seek = AsyncMock(return_value={
        "status": "partial",
        "year": 2024,
        "start_page": 920,
        "start_page_for_year": 850,
        "end_page_for_year": 1400,
        "total_pages": 1400,
        "db_count": 3500,
        "portal_total": 27500,
        "portal_total_archive": 70000,
        "last_date_reached": "2024-04-12",
        "probes": 11,
    })

    with patch("src.ingestion.awards.pipeline.async_session_factory", return_value=session_ctx), \
         patch("src.ingestion.awards.pipeline.ResultsSpider", return_value=spider), \
         patch("src.ingestion.awards.pipeline.AwardsIngestionService", return_value=mock_svc), \
         patch("src.core.redis_bus.get_batch_control", new=AsyncMock(return_value=None)), \
         patch("src.core.redis_bus.clear_batch_control", new=AsyncMock()), \
         patch("src.core.redis_bus.set_cached_json", new=AsyncMock()), \
         patch("src.ingestion.awards.pipeline.reconcile_orphan_awards", new=AsyncMock(return_value=0)), \
         patch("src.ingestion.seeker.seek_awards_start_page", new=fake_seek), \
         patch("src.ingestion.seeker.save_seeker_position", new=AsyncMock()) as mock_save, \
         patch.object(AwardsIngestionPipeline, "_persist_to_ledger"):
        pipe = AwardsIngestionPipeline(client=MagicMock())
        summary = await pipe.run(max_pages=2, year=2024, start_page=None, full_backfill=True, auto_seek=True)

    assert fetched_pages == [920, 921]
    assert summary["start_page"] == 920
    assert summary["next_start_page"] == 922
    assert summary["last_date_reached"] == "2024-04-12"
    mock_save.assert_awaited_once()


def test_seeker_api_endpoints():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.routes.auth import get_current_user
    from src.database.session import get_db_session
    from src.models.user import User

    client = TestClient(app)
    mock_admin = MagicMock(spec=User, id=1, role="admin", full_name="Test Admin", is_active=True)
    app.dependency_overrides[get_current_user] = lambda: mock_admin
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()

    try:
        with patch("src.ingestion.seeker.list_seeker_overview", new=AsyncMock(return_value={
            "bdc": [{"year": 2025, "db_count": 35000, "next_start_page": 701, "status": "partial"}],
            "awards": [{"year": 2024, "db_count": 12000, "next_start_page": 920, "status": "partial"}],
        })):
            r1 = client.get("/api/admin/ingestion/seeker/status")
            assert r1.status_code == 200
            d1 = r1.json()
            assert d1["success"] is True
            assert d1["seeker"]["bdc"][0]["next_start_page"] == 701

        with patch("src.ingestion.seeker.seek_bdc_first_missing", new=AsyncMock(return_value={
            "success": True, "domain": "bdc", "status": "partial", "start_page": 412, "total_pages": 600, "db_count": 20500, "portal_total": 30000, "probes": 9
        })):
            r2 = client.post("/api/admin/ingestion/bdc/seek?year=2025")
            assert r2.status_code == 200
            assert r2.json()["start_page"] == 412

        with patch("src.ingestion.seeker.seek_awards_start_page", new=AsyncMock(return_value={
            "success": True, "domain": "awards", "status": "partial", "year": 2024, "start_page": 920, "total_pages": 1400, "probes": 11
        })):
            r3 = client.get("/api/admin/ingestion/awards/locate-first-missing?year=2024")
            assert r3.status_code == 200
            assert r3.json()["start_page"] == 920
    finally:
        app.dependency_overrides.clear()
