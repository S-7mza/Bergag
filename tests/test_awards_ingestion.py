import pytest
from pathlib import Path
from decimal import Decimal
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient

from src.api.main import app
from src.models.tender import Award, Tender, Buyer
from src.scraper.results_spider import ResultsSpider
from src.ingestion.awards.matcher import AwardMatcher, compute_compound_ref_key, clean_procurement_reference
from src.ingestion.awards.service import AwardsIngestionService
from src.ingestion.awards.auditor import AwardsAuditor
from src.ingestion.batches.manager import AwardsBatchManager

FIXTURES_DIR = Path(__file__).parent / "fixtures"

@pytest.fixture
def client():
    return TestClient(app)

def test_clean_procurement_reference_normalization():
    ref, year = clean_procurement_reference("N° 06/2026")
    assert ref == "06-2026"
    assert year == 2026

    ref2, year2 = clean_procurement_reference("178/FONC/2026/UIT")
    assert ref2 == "178-fonc-2026-uit"
    assert year2 == 2026

    compound = compute_compound_ref_key("Commune Urbaine de Casablanca", "N° 06/2026")
    assert compound == "commune-urbaine-de-casablanca:06-2026:2026"

@pytest.mark.asyncio
async def test_results_spider_fetch_results_with_fixture():
    fixture_path = FIXTURES_DIR / "results_page1.html"
    assert fixture_path.exists(), "Results fixture must exist"

    with open(fixture_path, "r", encoding="utf-8") as f:
        html = f.read()

    mock_client = AsyncMock()
    mock_client.get.return_value = html

    spider = ResultsSpider(client=mock_client)
    raw_log, awards, total_archive = await spider.fetch_results(page=1, page_size=50)

    assert raw_log.page_type == "result"
    assert len(awards) == 10
    assert total_archive == 339934

    first = awards[0]
    assert first["reference"] == "178/FONC/2026/UIT"
    assert first["winner_name"] == "L'ATELIER DU VOYAGE"
    assert first["amount_ttc"] == 10040.0
    assert first["devis_received_count"] == 6

@pytest.mark.asyncio
async def test_awards_ingestion_service_create_new():
    mock_session = AsyncMock()
    
    # 1. Buyer check -> None (creates new)
    buyer_res = MagicMock()
    buyer_res.scalar_one_or_none.return_value = None
    
    # 2. Award check -> None (creates new)
    award_res = MagicMock()
    award_res.scalar_one_or_none.return_value = None

    mock_session.execute.side_effect = [buyer_res, award_res]

    service = AwardsIngestionService(mock_session)
    # Stub matcher to return None
    service.matcher.find_matching_tender = AsyncMock(return_value=None)

    award_data = {
        "reference": "21/BI/2026/MRK",
        "title": "Achat fournitures de nettoyage",
        "buyer_name": "CRRA MARRAKECH",
        "winner_name": "SORNECH",
        "amount_ttc": 36946.80,
        "devis_received_count": 4,
        "status": "Attribué",
        "published_at": "2026-11-19T15:22:00+01:00"
    }

    award = await service.ingest_award(award_data)

    assert award.reference == "21/BI/2026/MRK"
    assert award.winner_name == "SORNECH"
    assert award.amount_ttc == Decimal("36946.80")
    assert award.devis_received_count == 4
    assert award.status == "Attribué"
    assert "crra-marrakech" in award.compound_ref_key
    assert mock_session.add.called
    assert mock_session.flush.called

@pytest.mark.asyncio
async def test_awards_ingestion_service_idempotent_update():
    mock_session = AsyncMock()

    # 1. Buyer exists
    mock_buyer = MagicMock(spec=Buyer, slug="crra-marrakech")
    buyer_res = MagicMock()
    buyer_res.scalar_one_or_none.return_value = mock_buyer

    # 2. Award already exists
    existing_award = MagicMock(spec=Award)
    existing_award.compound_ref_key = "crra-marrakech:21-bi-2026-mrk:2026"
    existing_award.winner_name = "SORNECH"
    existing_award.tender_id = None
    award_res = MagicMock()
    award_res.scalar_one_or_none.return_value = existing_award

    mock_session.execute.side_effect = [buyer_res, award_res]

    service = AwardsIngestionService(mock_session)
    service.matcher.find_matching_tender = AsyncMock(return_value=None)

    award_data = {
        "reference": "21/BI/2026/MRK",
        "title": "Achat fournitures de nettoyage",
        "buyer_name": "CRRA MARRAKECH",
        "winner_name": "SORNECH",
        "amount_ttc": 36946.80,
        "devis_received_count": 4,
        "status": "Attribué"
    }

    award = await service.ingest_award(award_data)

    assert award == existing_award
    assert existing_award.amount_ttc == Decimal("36946.80")
    assert existing_award.devis_received_count == 4

@pytest.mark.asyncio
async def test_awards_ingestion_tender_linking_and_status_update():
    mock_session = AsyncMock()

    # Buyer exists
    mock_buyer = MagicMock(spec=Buyer, slug="commune-marrakech")
    buyer_res = MagicMock()
    buyer_res.scalar_one_or_none.return_value = mock_buyer

    # Tender exists for Pass 1 matching
    tender_id_res = MagicMock()
    tender_id_res.scalar_one_or_none.return_value = 409807

    # Existing award check -> None
    award_res = MagicMock()
    award_res.scalar_one_or_none.return_value = None

    # Tender model retrieval for status update
    mock_tender = MagicMock(spec=Tender, portal_id=409807, status="active")
    tender_model_res = MagicMock()
    tender_model_res.scalar_one_or_none.return_value = mock_tender

    mock_session.execute.side_effect = [buyer_res, tender_id_res, award_res, tender_model_res]

    service = AwardsIngestionService(mock_session)

    award_data = {
        "reference": "06/2026",
        "title": "Installation de vidéosurveillance",
        "buyer_name": "Commune Marrakech",
        "winner_name": "SECURITAS MAROC",
        "amount_ttc": 285000.0,
        "devis_received_count": 5,
        "status": "Attribué"
    }

    award = await service.ingest_award(award_data)

    assert award.tender_id == 409807
    assert mock_tender.status == "attribue"

@pytest.mark.asyncio
async def test_awards_auditor_empty_db():
    mock_session = AsyncMock()
    count_res = MagicMock()
    count_res.scalar.return_value = 0
    mock_session.execute.return_value = count_res

    auditor = AwardsAuditor(mock_session)
    stats = await auditor.get_stats()

    assert stats["total_awards"] == 0
    assert stats["is_fallback_active"] is True
    assert "Simulation" in stats["status_label"]

@pytest.mark.asyncio
async def test_awards_auditor_populated_db():
    mock_session = AsyncMock()
    
    # 1. Total count
    r1 = MagicMock()
    r1.scalar.return_value = 50

    # 2. Status breakdown
    row_attribue = MagicMock(status="Attribué", count=42, sum_amount=15400000.0, avg_amount=366666.6, avg_devis=3.4)
    row_infruct = MagicMock(status="Infructueux", count=8, sum_amount=0.0, avg_amount=0.0, avg_devis=0.0)
    r2 = MagicMock()
    r2.all.return_value = [row_attribue, row_infruct]

    # 3. Linked count
    r3 = MagicMock()
    r3.scalar.return_value = 15

    # 4. Unique winners
    r4 = MagicMock()
    r4.scalar.return_value = 28

    # 5. Unique buyers
    r5 = MagicMock()
    r5.scalar.return_value = 18

    # 6. Max published_at
    r6 = MagicMock()
    r6.scalar.return_value = datetime(2026, 11, 20, 14, 30, tzinfo=timezone.utc)

    mock_session.execute.side_effect = [r1, r2, r3, r4, r5, r6]

    auditor = AwardsAuditor(mock_session)
    stats = await auditor.get_stats()

    assert stats["total_awards"] == 50
    assert stats["total_awarded"] == 42
    assert stats["total_infructueux"] == 8
    assert stats["total_awarded_mad"] == 15400000.0
    assert stats["linked_tenders_count"] == 15
    assert stats["linkage_rate_pct"] == 30.0
    assert stats["unique_winners_count"] == 28
    assert stats["is_fallback_active"] is False

def test_awards_api_endpoints(client):
    # Test GET stats
    with patch("src.ingestion.awards.auditor.AwardsAuditor.get_stats") as mock_stats:
        mock_stats.return_value = {
            "total_awards": 120,
            "total_awarded": 100,
            "total_infructueux": 20,
            "total_awarded_mad": 42000000.0,
            "avg_contract_mad": 420000.0,
            "avg_competition_density": 3.1,
            "linked_tenders_count": 35,
            "linkage_rate_pct": 29.2,
            "unique_winners_count": 45,
            "unique_buyers_count": 30,
            "latest_award_date": "20/11/2026 15:00",
            "is_fallback_active": False,
            "status_label": "Données Réelles en direct",
            "status_badge_class": "bg-emerald-500/10 text-emerald-400"
        }
        res_stats = client.get("/api/admin/ingestion/awards/stats")
        assert res_stats.status_code == 200
        data = res_stats.json()
        assert data["total_awards"] == 120
        assert data["is_fallback_active"] is False

    # Test GET state
    res_state = client.get("/api/admin/ingestion/awards/state")
    assert res_state.status_code == 200
    state = res_state.json()
    assert "is_running" in state
    assert "history" in state

    # Test POST sync trigger
    with patch("src.ingestion.batches.manager.AwardsBatchManager.execute_sync", new_callable=AsyncMock) as mock_sync:
        mock_sync.return_value = {"status": "completed"}
        res_sync = client.post("/api/admin/ingestion/awards/sync", json={"pages": 3, "page_size": 50})
        assert res_sync.status_code == 200
        assert res_sync.json()["status"] == "sync_started"

    # Test POST abort
    res_abort = client.post("/api/admin/ingestion/awards/abort")
    assert res_abort.status_code == 200
    assert "status" in res_abort.json()


@pytest.mark.asyncio
async def test_awards_auditor_monthly_coverage():
    mock_session = AsyncMock()

    # 1. Available years query
    years_res = MagicMock()
    years_res.scalars.return_value.all.return_value = [2026, 2025]

    # 2. Monthly aggregation query (May partial, June complete)
    may_row = MagicMock(
        mo=5, cnt=2812,
        min_dt=datetime(2026, 5, 5, 9, 0, tzinfo=timezone.utc),
        max_dt=datetime(2026, 5, 31, 18, 0, tzinfo=timezone.utc),
        active_days=22, sum_mad=12500000.0
    )
    jun_row = MagicMock(
        mo=6, cnt=4415,
        min_dt=datetime(2026, 6, 1, 8, 30, tzinfo=timezone.utc),
        max_dt=datetime(2026, 6, 30, 17, 45, tzinfo=timezone.utc),
        active_days=26, sum_mad=22000000.0
    )
    monthly_res = MagicMock()
    monthly_res.all.return_value = [may_row, jun_row]

    mock_session.execute.side_effect = [years_res, monthly_res]

    auditor = AwardsAuditor(mock_session)
    cov = await auditor.get_monthly_coverage(year=2026)

    assert cov["year"] == 2026
    assert 2026 in cov["available_years"]
    assert 2025 in cov["available_years"]
    assert cov["total_awards_year"] == 2812 + 4415
    assert cov["covered_months_count"] == 2
    assert len(cov["months"]) == 12

    m_by_num = {m["month"]: m for m in cov["months"]}
    assert m_by_num[1]["status"] == "empty"
    assert m_by_num[5]["status"] == "partial"
    assert m_by_num[5]["min_day_label"] == "05/05"
    assert m_by_num[6]["status"] == "complete"
    assert m_by_num[12]["status"] == "future"


def test_awards_monthly_coverage_endpoint(client):
    from src.api.routes.auth import get_current_user
    from src.database.session import get_db_session
    from src.models.user import User

    mock_admin = MagicMock(spec=User, id=1, role="admin", full_name="Test Admin", is_active=True)
    app.dependency_overrides[get_current_user] = lambda: mock_admin
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()

    sample_cov = {
        "year": 2026,
        "available_years": [2026],
        "total_awards_year": 39662,
        "total_mad_year": 150000000.0,
        "covered_months_count": 11,
        "missing_months": [],
        "partial_months": [],
        "max_month_count": 6032,
        "months": []
    }
    try:
        with patch.object(AwardsAuditor, "get_monthly_coverage", new_callable=AsyncMock) as mock_cov:
            mock_cov.return_value = sample_cov
            res = client.get("/api/admin/ingestion/awards/monthly-coverage?year=2026")
            assert res.status_code == 200
            data = res.json()
            assert data["year"] == 2026
            assert data["total_awards_year"] == 39662
            mock_cov.assert_awaited_once_with(year=2026)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_awards_audit_resets_stuck_cursor_on_page1_missing_and_returns_full_pages(client):
    import time as _time
    from src.api.routes.auth import get_current_user
    from src.database.session import get_db_session
    from src.models.user import User

    mock_admin = MagicMock(spec=User, id=1, role="admin", full_name="Test Admin", is_active=True)
    app.dependency_overrides[get_current_user] = lambda: mock_admin

    total_res = MagicMock()
    total_res.scalar.return_value = 73879
    ao_res = MagicMock()
    ao_res.scalar.return_value = 16188
    mock_sess = AsyncMock()
    mock_sess.execute = AsyncMock(side_effect=[total_res, ao_res, total_res, ao_res])
    app.dependency_overrides[get_db_session] = lambda: mock_sess

    cached_audit = {
        "ts": _time.time(),
        "tgr_total_bdc_awards": 357483,
        "page1_total": 50,
        "page1_matched": 0,
        "page1_missing_count": 50,
        "page1_missing_samples": [{"reference": "27/2026", "winner_name": "ELITE DE SAISS"}],
        "fetch_error": None,
    }

    async def fake_cache_stuck(key: str):
        if key == "bergag:awards_tgr_audit_cache":
            return cached_audit
        if key == "bergag:awards_backfill_cursor":
            return {"next_page": 2}
        return None

    async def fake_cache_deep(key: str):
        if key == "bergag:awards_tgr_audit_cache":
            return cached_audit
        if key == "bergag:awards_backfill_cursor":
            return {"next_page": 2500}
        return None

    try:
        with patch("src.core.redis_bus.get_cached_json", side_effect=fake_cache_stuck):
            res1 = client.get("/api/admin/ingestion/awards/audit")
            assert res1.status_code == 200
            d1 = res1.json()
            assert d1["next_backfill_page"] == 1
            assert d1["pages_needed"] == 7150
            assert d1["include_page1_delta_needed"] is False

        with patch("src.core.redis_bus.get_cached_json", side_effect=fake_cache_deep):
            res2 = client.get("/api/admin/ingestion/awards/audit")
            assert res2.status_code == 200
            d2 = res2.json()
            assert d2["next_backfill_page"] == 2500
            assert d2["pages_needed"] == 7150 - 2500 + 1
            assert d2["include_page1_delta_needed"] is True
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_awards_pipeline_cursor_not_overwritten_on_all_errors_and_scans_page1_delta():
    from src.ingestion.awards.pipeline import AwardsIngestionPipeline

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    # Known check query returns empty except when checked on delta p.2/p.3
    empty_known = MagicMock()
    empty_known.all.return_value = []
    mock_session.execute = AsyncMock(return_value=empty_known)

    session_ctx = AsyncMock()
    session_ctx.__aenter__ = AsyncMock(return_value=mock_session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)

    # Case 1: all requested pages fail -> cursor must NOT be overwritten to next_page=2
    err_spider = MagicMock()
    err_spider.fetch_results = AsyncMock(side_effect=RuntimeError("Transient TGR error"))
    mock_set_cache = AsyncMock()

    with patch("src.ingestion.awards.pipeline.async_session_factory", return_value=session_ctx), \
         patch("src.ingestion.awards.pipeline.ResultsSpider", return_value=err_spider), \
         patch("src.core.redis_bus.get_batch_control", new=AsyncMock(return_value=None)), \
         patch("src.core.redis_bus.clear_batch_control", new=AsyncMock()), \
         patch("src.core.redis_bus.set_cached_json", new=mock_set_cache), \
         patch.object(AwardsIngestionPipeline, "_persist_to_ledger"):
        p_err = AwardsIngestionPipeline(client=MagicMock())
        s_err = await p_err.run(max_pages=2, start_page=2, full_backfill=True)

    assert s_err["errors_count"] == 2
    assert s_err["pages_completed"] == 0
    assert not any(c.args and c.args[0] == "bergag:awards_backfill_cursor" for c in mock_set_cache.await_args_list)

    # Case 2: include_page1_delta scans p.1 (new) -> p.2..3 (known -> stops delta) -> p.100..101 -> cursor=102
    fetched_pages = []
    new_card = {"reference": "01/2026", "buyer_name": "Commune Alpha", "winner_name": "SARL ONE", "amount_ttc": 1000.0}
    known_card = {"reference": "99/2026", "buyer_name": "Commune Known", "winner_name": "SARL KNOWN", "amount_ttc": 2000.0}

    async def fake_fetch(page=1, **kwargs):
        fetched_pages.append(page)
        if page == 1:
            return MagicMock(), [new_card], 5000
        if page in (2, 3):
            return MagicMock(), [known_card], 5000
        return MagicMock(), [new_card], 5000

    # Compute key for known_card so delta p.2 and p.3 treat it as already present in DB
    from src.ingestion.awards.matcher import compute_compound_ref_key
    known_key = compute_compound_ref_key("Commune Known", "99/2026")[:255]

    async def fake_exec(stmt, *args, **kwargs):
        res = MagicMock()
        if fetched_pages and fetched_pages[-1] in (2, 3):
            res.all.return_value = [(known_key, "SARL KNOWN")]
        else:
            res.all.return_value = []
        res.scalar_one_or_none.return_value = None
        return res

    mock_session2 = AsyncMock()
    mock_session2.add = MagicMock()
    mock_session2.execute = AsyncMock(side_effect=fake_exec)
    session_ctx2 = AsyncMock()
    session_ctx2.__aenter__ = AsyncMock(return_value=mock_session2)
    session_ctx2.__aexit__ = AsyncMock(return_value=False)

    spider2 = MagicMock()
    spider2.fetch_results = AsyncMock(side_effect=fake_fetch)

    fake_award_obj = MagicMock(
        reference="01/2026",
        winner_name="SARL ONE",
        amount_ttc=Decimal("1000.00"),
        status="Attribué",
        buyer_name_raw="Commune Alpha",
        tender_id=None,
    )
    mock_svc2 = MagicMock()
    mock_svc2._buyer_cache = {}
    mock_svc2.matcher = MagicMock()
    mock_svc2.ingest_award = AsyncMock(return_value=fake_award_obj)
    mock_set_cache2 = AsyncMock()

    with patch("src.ingestion.awards.pipeline.async_session_factory", return_value=session_ctx2), \
         patch("src.ingestion.awards.pipeline.ResultsSpider", return_value=spider2), \
         patch("src.ingestion.awards.pipeline.AwardsIngestionService", return_value=mock_svc2), \
         patch("src.core.redis_bus.get_batch_control", new=AsyncMock(return_value=None)), \
         patch("src.core.redis_bus.clear_batch_control", new=AsyncMock()), \
         patch("src.core.redis_bus.set_cached_json", new=mock_set_cache2), \
         patch("src.ingestion.awards.pipeline.reconcile_orphan_awards", new=AsyncMock(return_value=0)), \
         patch.object(AwardsIngestionPipeline, "_persist_to_ledger"):
        p_ok = AwardsIngestionPipeline(client=MagicMock())
        s_ok = await p_ok.run(max_pages=2, start_page=100, full_backfill=True, include_page1_delta=True)

    assert fetched_pages == [1, 2, 3, 100, 101]
    assert s_ok["next_start_page"] == 102
    cursor_calls = [c for c in mock_set_cache2.await_args_list if c.args and c.args[0] == "bergag:awards_backfill_cursor"]
    assert cursor_calls and cursor_calls[-1].args[1]["next_page"] == 102
