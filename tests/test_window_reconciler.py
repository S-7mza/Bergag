from datetime import date

import pytest

from src.ingestion.window_reconciler import (
    build_deadline_horizons,
    build_pub_day_horizons,
    probe_and_bisect_windows,
)


@pytest.mark.asyncio
async def test_probe_and_bisect_windows_skips_clean_and_splits_oversized_deficits():
    buckets = [
        (date(2026, 12, 8), date(2026, 12, 11)),   # clean (portal == db) -> skip
        (date(2026, 12, 12), date(2026, 12, 19)),  # oversized deficit (300 > 200) -> bisect
    ]

    async def probe_portal(s: date, e: date) -> int:
        if s == date(2026, 12, 8) and e == date(2026, 12, 11):
            return 40
        if s == date(2026, 12, 12) and e == date(2026, 12, 19):
            return 300
        if s == date(2026, 12, 12) and e == date(2026, 12, 15):
            return 140
        if s == date(2026, 12, 16) and e == date(2026, 12, 19):
            return 160
        return 0

    async def count_db(s: date, e: date) -> int:
        if s == date(2026, 12, 8) and e == date(2026, 12, 11):
            return 40
        if s == date(2026, 12, 12) and e == date(2026, 12, 15):
            return 140  # first half is clean -> skipped!
        if s == date(2026, 12, 16) and e == date(2026, 12, 19):
            return 60   # second half has 100 missing!
        return 200

    report = await probe_and_bisect_windows(
        buckets,
        probe_portal,
        count_db,
        leaf_threshold=200,
    )

    assert report["windows_skipped"] == 2
    assert report["incomplete_count"] == 1
    assert report["earliest_start"] == "2026-12-16"
    assert report["latest_end"] == "2026-12-19"
    assert report["total_deficit"] == 100
    assert report["pages_to_crawl"] == 4


def test_horizon_builders_produce_ordered_non_empty_buckets():
    today = date(2026, 12, 7)
    dl = build_deadline_horizons(today, max_days=185)
    pub = build_pub_day_horizons(today, days_back=30)
    assert len(dl) == 6
    assert dl[0][0] == today
    assert len(pub) >= 4
    assert pub[-1][1] == today


def test_pull_to_refresh_syncs_jobs_and_ingestion_state():
    with open("src/api/static/js/core/pwa.js", "r", encoding="utf-8") as f:
        pwa_js = f.read()
    with open("src/api/static/js/pages/admin_ingestion.js", "r", encoding="utf-8") as f:
        admin_js = f.read()
    with open("src/api/static/js/pages/feed.js", "r", encoding="utf-8") as f:
        feed_js = f.read()

    assert "jobsStore.syncActiveFromServer()" in pwa_js
    assert "pwaState.checkActiveBatchProgress" in pwa_js
    assert "window.__bergagPullRefreshHandler" in admin_js
    assert "fetchIngestionDashboard" in feed_js.split("window.__bergagPullRefreshHandler")[1].split("if (!window.__bergagFetchWrapped)")[0]


@pytest.mark.asyncio
async def test_binary_locate_first_missing_page_finds_middle_gap_in_log_p():
    from src.ingestion.window_reconciler import binary_locate_first_missing_page

    # 16 pages x 50 descending IDs: 800 down to 1.
    # Page 10 (IDs 350..301) is missing 345 & 344 in DB.
    pages = {
        p: list(range(800 - (p - 1) * 50, 800 - p * 50, -1))
        for p in range(1, 17)
    }
    db_ids = set(range(1, 801)) - {345, 344}
    probed = []

    async def fetch_ids(p: int):
        probed.append(p)
        return pages[p]

    res = await binary_locate_first_missing_page(16, fetch_ids, db_ids, page_size=50)
    assert res["found"] is True
    assert res["first_missing_page"] == 10
    assert 345 in res["missing_ids_sample"]
    assert 344 in res["missing_ids_sample"]
    # O(log2(16)) <= 5 probes (started at midpoint page 8!)
    assert res["probes"] <= 5
    assert probed[0] == 8


@pytest.mark.asyncio
async def test_probe_and_bisect_windows_detects_id_swap_in_equal_count_bucket():
    buckets = [(date(2026, 12, 8), date(2026, 12, 15))]
    db_active_ids = set(range(100, 150))  # 50 items

    async def probe_with_ids(s: date, e: date):
        # Portal count == 50 == DB count, yet ID 999999 is missing from DB!
        if (e - s).days > 3:
            return 250, [999999, 100, 101]
        return 50, [999999, 100, 101]

    async def count_db(s: date, e: date) -> int:
        return 50 if (e - s).days <= 3 else 250

    report = await probe_and_bisect_windows(
        buckets,
        None,
        count_db,
        leaf_threshold=150,
        probe_portal_with_ids=probe_with_ids,
        db_active_ids=db_active_ids,
        stop_on_first_leaf=True,
    )
    assert report["incomplete_count"] == 1
    first_w = report["incomplete_windows"][0]
    assert first_w["has_id_swap"] is True
    assert 999999 in first_w["missing_sample_ids"]


@pytest.mark.asyncio
async def test_locate_first_missing_ao_uses_root_split_and_stops_on_first_leaf(monkeypatch):
    from src.ingestion.ao.pipeline import AoIngestionPipeline

    calls = []

    async def fake_audit_windows(**kwargs):
        calls.append(kwargs)
        return {
            "success": True,
            "windows_probed": 5,
            "incomplete_windows": [
                {
                    "start_date": "2027-01-10",
                    "end_date": "2027-01-17",
                    "deficit": 12,
                    "missing_sample_ids": [10000123456],
                }
            ],
        }

    p = AoIngestionPipeline()
    monkeypatch.setattr(p, "audit_ao_windows", fake_audit_windows)

    res = await p.locate_first_missing_ao(max_days=365)
    assert res["found"] is True
    assert res["method"] == "binary_deadline_split"
    assert res["first_missing_window"]["start_date"] == "2027-01-10"
    assert res["probes"] == 5
    assert calls[0]["root_split"] is True
    assert calls[0]["stop_on_first_leaf"] is True


@pytest.mark.asyncio
async def test_audit_ao_windows_root_split_runs_without_name_error():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch
    from src.ingestion.ao.pipeline import AoIngestionPipeline

    p = AoIngestionPipeline()
    fake_res = MagicMock()
    fake_res.scalars.return_value.all.return_value = []
    fake_res.scalar.return_value = 0

    mock_sess = AsyncMock()
    mock_sess.execute = AsyncMock(return_value=fake_res)
    mock_factory = MagicMock()
    mock_factory.return_value.__aenter__ = AsyncMock(return_value=mock_sess)
    mock_factory.return_value.__aexit__ = AsyncMock(return_value=False)

    async def fake_probe_with_ids(self_sp, s, e, mode="deadline"):
        span = (e - s).days
        return (500 if span > 15 else 25), [10000000001]

    with patch("src.ingestion.ao.pipeline.async_session_factory", mock_factory), \
         patch("src.ingestion.ao.spider.AoIngestionSpider.probe_ao_window_with_ids", side_effect=fake_probe_with_ids, autospec=True), \
         patch("src.scraper.client.PortalHttpClient.close", AsyncMock()):
        res = await p.locate_first_missing_ao(max_days=60)

    assert res["found"] is True
    assert res["method"] == "binary_deadline_split"
    assert res["first_missing_window"]["deficit"] >= 1


@pytest.mark.asyncio
async def test_probe_and_bisect_windows_retries_and_bisects_on_probe_failure():
    buckets = [(date(2026, 12, 8), date(2026, 12, 15))]
    attempts = {}

    async def flaky_probe(s: date, e: date):
        key = (s.isoformat(), e.isoformat())
        attempts[key] = attempts.get(key, 0) + 1
        # Root range always fails (e.g. oversized WAF block), left half is clean, right half has missing!
        if s == date(2026, 12, 8) and e == date(2026, 12, 15):
            raise RuntimeError("Atexo timeout")
        if s == date(2026, 12, 12) and e == date(2026, 12, 15):
            return 80, [10000000001]
        return 20, []

    async def count_db(s: date, e: date) -> int:
        if s == date(2026, 12, 12) and e == date(2026, 12, 15):
            return 10
        return 20

    report = await probe_and_bisect_windows(
        buckets,
        None,
        count_db,
        leaf_threshold=150,
        probe_portal_with_ids=flaky_probe,
        db_active_ids=set(),
    )

    assert attempts[("2026-12-08", "2026-12-15")] == 2
    assert report["incomplete_count"] == 1
    assert report["incomplete_windows"][0]["start_date"] == "2026-12-12"
    assert report["incomplete_windows"][0]["deficit"] == 70


@pytest.mark.asyncio
async def test_ao_catchup_stage4_scales_pages_beyond_60_for_large_portal(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock, patch
    from src.ingestion.ao.pipeline import AoIngestionPipeline

    p = AoIngestionPipeline(ledger_path=tmp_path / "ao_s4.json")
    seen_max_pages = []

    async def fake_audit_windows(**kwargs):
        return {"incomplete_windows": [], "pages_to_crawl": 0}

    async def fake_discover(self_sp, max_pages=5, **kwargs):
        seen_max_pages.append(max_pages)
        return []

    fake_res = MagicMock()
    fake_res.scalars.return_value.all.return_value = []
    fake_res.all.return_value = []
    fake_res.scalar.return_value = 4575
    fake_res.scalar_one_or_none.return_value = None

    mock_sess = AsyncMock()
    mock_sess.execute = AsyncMock(return_value=fake_res)
    mock_sess.commit = AsyncMock()
    mock_sess.rollback = AsyncMock()
    mock_sess.add = MagicMock()
    mock_factory = MagicMock()
    mock_factory.return_value.__aenter__ = AsyncMock(return_value=mock_sess)
    mock_factory.return_value.__aexit__ = AsyncMock(return_value=False)

    monkeypatch.setattr(p, "audit_ao_windows", fake_audit_windows)

    with patch("src.ingestion.ao.pipeline.async_session_factory", mock_factory), \
         patch("src.ingestion.ao.spider.AoIngestionSpider.probe_portal_total_active", AsyncMock(return_value=5243)), \
         patch("src.ingestion.ao.spider.AoIngestionSpider.discover_active_ao_cards", side_effect=fake_discover, autospec=True), \
         patch("src.ingestion.coordinator.IngestionCoordinator.save_batch_checkpoint", AsyncMock()), \
         patch("src.core.redis_bus.get_batch_control", AsyncMock(return_value=None)), \
         patch("src.core.redis_bus.clear_batch_control", AsyncMock()):
        await p.run(
            max_pages=150,
            include_awards=False,
            include_active=True,
            full_backfill=True,
            catchup_missing=True,
            triggered_by="Test",
        )

    assert seen_max_pages and seen_max_pages[0] >= 110
