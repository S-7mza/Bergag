from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import MultipleResultsFound

from src.ingestion.awards.matcher import AwardMatcher
from src.ingestion.awards.pipeline import AwardsIngestionPipeline
from src.ingestion.awards.service import AwardsIngestionService
from src.ingestion.batches.manager import AwardsBatchManager
from src.models.tender import Award, Buyer


@pytest.mark.asyncio
async def test_ingest_award_handles_multiple_results_found_and_non_finite_amount():
    mock_session = AsyncMock()
    nested_ctx = AsyncMock()
    nested_ctx.__aenter__ = AsyncMock(return_value=None)
    nested_ctx.__aexit__ = AsyncMock(return_value=False)
    mock_session.begin_nested = MagicMock(return_value=nested_ctx)

    mock_buyer = MagicMock(spec=Buyer, slug="commune-test")
    buyer_res = MagicMock()
    buyer_res.scalar_one_or_none.return_value = mock_buyer

    tender_pass1_res = MagicMock()
    tender_pass1_res.scalars.return_value.first.return_value = None
    tender_pass2_res = MagicMock()
    tender_pass2_res.all.return_value = []
    tender_pass3_res = MagicMock()
    tender_pass3_res.scalar_one_or_none.return_value = None

    existing_award = MagicMock(spec=Award)
    existing_award.tender_id = None

    dup_award_res = MagicMock()
    dup_award_res.scalar_one_or_none.side_effect = MultipleResultsFound("2 rows found")

    fallback_award_res = MagicMock()
    fallback_award_res.scalars.return_value.first.return_value = existing_award

    mock_session.execute.side_effect = [
        buyer_res,
        tender_pass1_res,
        tender_pass2_res,
        tender_pass3_res,
        dup_award_res,
        fallback_award_res,
    ]

    service = AwardsIngestionService(mock_session)
    result = await service.ingest_award({
        "reference": "01/2026",
        "title": "Fourniture matériel informatique",
        "buyer_name": "Commune Test",
        "winner_name": "TECH SARL",
        "amount_ttc": "NaN",
        "status": "Attribué",
    })

    assert result is existing_award
    assert existing_award.amount_ttc == Decimal("0.00")


@pytest.mark.asyncio
async def test_award_matcher_uses_savepoint_for_pg_trgm():
    mock_session = AsyncMock()
    nested_ctx = AsyncMock()
    nested_ctx.__aenter__ = AsyncMock(return_value=None)
    nested_ctx.__aexit__ = AsyncMock(return_value=False)
    mock_session.begin_nested = MagicMock(return_value=nested_ctx)

    pass1_res = MagicMock()
    pass1_res.scalars.return_value.first.return_value = None
    pass2_res = MagicMock()
    pass2_res.all.return_value = []

    mock_session.execute.side_effect = [
        pass1_res,
        pass2_res,
        RuntimeError("function similarity(character varying, unknown) does not exist"),
    ]

    matcher = AwardMatcher(mock_session)
    matched = await matcher.find_matching_tender(
        buyer_name="Commune Test",
        reference="99/2026",
        title="Achat fournitures",
    )

    assert matched is None
    mock_session.begin_nested.assert_called_once()


@pytest.mark.asyncio
async def test_awards_pipeline_records_error_details_and_manager_propagates():
    fake_raw_log = MagicMock()
    fake_awards = [
        {"reference": "01/2026", "title": "Lot 1", "buyer_name": "Commune A", "winner_name": "SARL A", "amount_ttc": 1000.0},
        {"reference": "02/2026", "title": "Lot 2", "buyer_name": "Commune B", "winner_name": "SARL B", "amount_ttc": 2000.0},
    ]

    fake_award_obj = MagicMock(
        reference="02/2026",
        winner_name="SARL B",
        amount_ttc=Decimal("2000.00"),
        status="Attribué",
        buyer_name_raw="Commune B",
        tender_id=None,
    )

    mock_session = AsyncMock()
    session_ctx = AsyncMock()
    session_ctx.__aenter__ = AsyncMock(return_value=mock_session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)

    mock_spider = MagicMock()
    mock_spider.fetch_results = AsyncMock(return_value=(fake_raw_log, fake_awards, 2))

    mock_service = MagicMock()
    mock_service._buyer_cache = {"commune-a": MagicMock()}
    mock_service.ingest_award = AsyncMock(side_effect=[ValueError("bad card data"), fake_award_obj])

    with patch("src.ingestion.awards.pipeline.async_session_factory", return_value=session_ctx), \
         patch("src.ingestion.awards.pipeline.ResultsSpider", return_value=mock_spider), \
         patch("src.ingestion.awards.pipeline.AwardsIngestionService", return_value=mock_service), \
         patch.object(AwardsIngestionPipeline, "_persist_to_ledger"):
        pipeline = AwardsIngestionPipeline(client=MagicMock())
        summary = await pipeline.run(max_pages=1, page_size=50)

    assert summary["errors_count"] == 1
    assert summary["awards_ingested"] == 1
    assert summary["pages_completed"] == 1
    assert summary["error_details"] is not None
    assert "01/2026" in summary["error_details"]
    assert "ValueError" in summary["error_details"]
    assert mock_service._buyer_cache == {}

    with patch.object(AwardsBatchManager, "_load_initial_history", return_value=[]), \
         patch("src.ingestion.batches.manager.AwardsIngestionPipeline.run", new=AsyncMock(return_value=summary)):
        mgr = AwardsBatchManager()
        rec = await mgr.execute_sync(pages=1, page_size=50, user_name="Admin")

    assert rec["errors_count"] == 1
    assert rec["pages_completed"] == 1
    assert rec["error_details"] == summary["error_details"]


@pytest.mark.asyncio
async def test_award_matcher_buyer_cache_skips_redundant_queries():
    mock_session = AsyncMock()

    cached_rows = MagicMock()
    cached_rows.all.return_value = [(409807, "commune-test:01-2026:2026", "01/2026")]
    empty_buyer_rows = MagicMock()
    empty_buyer_rows.all.return_value = []

    mock_session.execute.side_effect = [cached_rows, empty_buyer_rows]

    matcher = AwardMatcher(mock_session, cache_buyers=True)
    hit1 = await matcher.find_matching_tender("Commune Test", "01/2026", "Fourniture")
    hit2 = await matcher.find_matching_tender("Commune Test", "N° 01/2026", "Fourniture")
    miss = await matcher.find_matching_tender("Commune Inconnue", "99/2026", "Autre titre")

    assert hit1 == 409807
    assert hit2 == 409807
    assert miss is None
    # Only 2 DB queries total across 3 calls (1 for Commune Test, 1 for Commune Inconnue; Pass 3 skipped when buyer has 0 tenders)
    assert mock_session.execute.await_count == 2
