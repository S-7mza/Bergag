from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.ingestion.ao.spider import AoIngestionSpider
from src.ingestion.awards.matcher import compute_compound_ref_key
from src.ingestion.awards.pipeline import AwardsIngestionPipeline


@pytest.mark.asyncio
async def test_ao_prado_early_stop_after_two_known_pages():
    mock_client = MagicMock()
    mock_client.base_url = "https://www.marchespublics.gov.ma"
    mock_client.rate_limit_seconds = 0
    mock_client.get = AsyncMock(return_value="<html>page1</html>")

    fake_resp = MagicMock(status_code=200, text="<html>next_page" + ("x" * 6000) + "</html>")
    mock_hc = MagicMock()
    mock_hc.post = AsyncMock(return_value=fake_resp)
    mock_client._get_client = AsyncMock(return_value=mock_hc)

    spider = AoIngestionSpider(mock_client)
    spider._extract_prado_form = MagicMock(return_value={"PRADO_PAGESTATE": "abc"})
    spider.parse_ao_listing = MagicMock(side_effect=[
        [{"portal_id": 1001, "ref_consultation": 1001, "reference": "1/2026", "title": "AO 1"}],
        [{"portal_id": 1002, "ref_consultation": 1002, "reference": "2/2026", "title": "AO 2"}],
        [{"portal_id": 1003, "ref_consultation": 1003, "reference": "3/2026", "title": "AO 3"}],
    ])

    cards = await spider._fetch_prado_pages(
        "/search",
        max_pages=10,
        known_ids={1001, 1002},
        early_stop_pages=2,
    )

    assert len(cards) == 2
    assert spider.last_prado_stats["pages_fetched"] == 2
    assert spider.last_prado_stats["stop_reason"] == "caught_up"
    assert mock_hc.post.await_count == 1  # only page 1 -> page 2, never page 3


@pytest.mark.asyncio
async def test_ao_prado_full_backfill_ignores_early_stop():
    mock_client = MagicMock()
    mock_client.base_url = "https://www.marchespublics.gov.ma"
    mock_client.rate_limit_seconds = 0
    mock_client.get = AsyncMock(return_value="<html>page1</html>")

    fake_resp = MagicMock(status_code=200, text="<html>next_page" + ("x" * 6000) + "</html>")
    mock_hc = MagicMock()
    mock_hc.post = AsyncMock(return_value=fake_resp)
    mock_client._get_client = AsyncMock(return_value=mock_hc)

    spider = AoIngestionSpider(mock_client)
    spider._extract_prado_form = MagicMock(return_value={"PRADO_PAGESTATE": "abc"})
    spider.parse_ao_listing = MagicMock(side_effect=[
        [{"portal_id": 1001, "ref_consultation": 1001, "reference": "1/2026", "title": "AO 1"}],
        [{"portal_id": 1002, "ref_consultation": 1002, "reference": "2/2026", "title": "AO 2"}],
        [{"portal_id": 1003, "ref_consultation": 1003, "reference": "3/2026", "title": "AO 3"}],
    ])

    cards = await spider._fetch_prado_pages(
        "/search",
        max_pages=3,
        known_ids={1001, 1002},
        early_stop_pages=0,
    )

    assert len(cards) == 3
    assert spider.last_prado_stats["pages_fetched"] == 3
    assert spider.last_prado_stats["stop_reason"] == "reached_max_pages"


@pytest.mark.asyncio
async def test_awards_pipeline_bulk_skips_known_and_early_stops():
    key1 = compute_compound_ref_key("Commune A", "01/2026")
    key2 = compute_compound_ref_key("Commune B", "02/2026")

    page1_cards = [
        {"reference": "01/2026", "buyer_name": "Commune A", "winner_name": "SARL A", "title": "T1", "amount_ttc": 1000.0},
    ]
    page2_cards = [
        {"reference": "02/2026", "buyer_name": "Commune B", "winner_name": "SARL B", "title": "T2", "amount_ttc": 2000.0},
    ]

    mock_session = AsyncMock()
    res_known_1 = MagicMock()
    res_known_1.all.return_value = [(key1, "SARL A")]
    res_known_2 = MagicMock()
    res_known_2.all.return_value = [(key2, "SARL B")]
    mock_session.execute.side_effect = [res_known_1, res_known_2]

    session_ctx = AsyncMock()
    session_ctx.__aenter__ = AsyncMock(return_value=mock_session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)

    mock_spider = MagicMock()
    mock_spider.fetch_results = AsyncMock(side_effect=[
        (MagicMock(), page1_cards, 200),
        (MagicMock(), page2_cards, 200),
        (MagicMock(), page2_cards, 200),  # should never be reached
    ])

    mock_service = MagicMock()
    mock_service.ingest_award = AsyncMock()

    with patch("src.ingestion.awards.pipeline.async_session_factory", return_value=session_ctx), \
         patch("src.ingestion.awards.pipeline.ResultsSpider", return_value=mock_spider), \
         patch("src.ingestion.awards.pipeline.AwardsIngestionService", return_value=mock_service), \
         patch.object(AwardsIngestionPipeline, "_persist_to_ledger"):
        pipeline = AwardsIngestionPipeline(client=MagicMock())
        summary = await pipeline.run(max_pages=10, page_size=50, full_backfill=False)

    assert mock_spider.fetch_results.await_count == 2
    assert mock_service.ingest_award.await_count == 0
    assert summary["awards_ingested"] == 0
    assert summary["errors_count"] == 0
