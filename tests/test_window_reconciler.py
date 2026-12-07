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
