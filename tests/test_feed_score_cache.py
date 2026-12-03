from datetime import datetime, timedelta, timezone

from src.api.routes import feed as feed_mod
from src.api.schemas import TenderFeedItem


def _make_item(portal_id: int, loc: str, cat: str, hours_offset: int, verdict: str = "GO") -> TenderFeedItem:
    dl = (datetime.now(timezone.utc) + timedelta(hours=hours_offset)).strftime("%d/%m/%Y %H:%M")
    return TenderFeedItem(
        portal_id=portal_id,
        source_type="bdc",
        reference=f"REF-{portal_id}",
        title=f"Consultation {portal_id}",
        buyer_name="Ministère Test",
        execution_location=loc,
        main_category=cat,
        published_at="01/11/2026 09:00",
        deadline_at=dl,
        status="active",
        match_score=85.0,
        decision_verdict=verdict,
        line_item_count=2,
        portal_url=f"https://example.com/{portal_id}",
    )


def test_feed_cache_ttl_is_24_hours():
    assert feed_mod.FEED_CACHE_TTL_SECONDS == 86400.0


def test_disk_feed_cache_roundtrip_and_targeted_invalidation(tmp_path, monkeypatch):
    monkeypatch.setattr(feed_mod, "FEED_DISK_CACHE_DIR", tmp_path)
    feed_mod._FEED_SCORED_CACHE.clear()

    items_it = [_make_item(1, "RABAT", "Services", 48)]
    items_btp = [_make_item(2, "CASABLANCA", "Travaux", 72)]

    feed_mod._save_disk_feed_cache("it_hardware", "bdc", items_it)
    feed_mod._save_disk_feed_cache("btp_construction", "bdc", items_btp)
    feed_mod._FEED_SCORED_CACHE[("it_hardware", "bdc")] = (1e12, items_it)
    feed_mod._FEED_SCORED_CACHE[("btp_construction", "bdc")] = (1e12, items_btp)

    loaded = feed_mod._load_disk_feed_cache("it_hardware", "bdc")
    assert loaded is not None
    assert len(loaded) == 1
    assert loaded[0].portal_id == 1

    # Invalidating only it_hardware leaves btp_construction intact
    feed_mod.invalidate_feed_cache("it_hardware")
    assert ("it_hardware", "bdc") not in feed_mod._FEED_SCORED_CACHE
    assert feed_mod._load_disk_feed_cache("it_hardware", "bdc") is None
    assert ("btp_construction", "bdc") in feed_mod._FEED_SCORED_CACHE
    assert feed_mod._load_disk_feed_cache("btp_construction", "bdc") is not None

    # Full invalidation clears everything
    feed_mod.invalidate_feed_cache()
    assert len(feed_mod._FEED_SCORED_CACHE) == 0
    assert feed_mod._load_disk_feed_cache("btp_construction", "bdc") is None


def test_filter_scored_pool_in_memory():
    pool = [
        _make_item(1, "RABAT", "Services", 12, verdict="GO"),
        _make_item(2, "CASABLANCA", "Fournitures", 72, verdict="CONSIDER"),
        _make_item(3, "RABAT", "Services", -5, verdict="CLÔTURÉ"),
    ]

    open_rabat = feed_mod._filter_scored_pool(
        pool,
        region="rabat",
        category="services",
        urgency="all",
        status_filter="open",
        exclude_closed=True,
    )
    assert [i.portal_id for i in open_rabat] == [1]

    closed_only = feed_mod._filter_scored_pool(
        pool,
        region="all",
        category="all",
        urgency="all",
        status_filter="closed",
        exclude_closed=False,
    )
    assert [i.portal_id for i in closed_only] == [3]


def test_filter_scored_pool_published_within():
    now = datetime.now(timezone.utc)

    def _item_pub(pid: int, hours_ago: int) -> TenderFeedItem:
        it = _make_item(pid, "RABAT", "Services", 72, verdict="GO")
        it.published_at = (now - timedelta(hours=hours_ago)).strftime("%d/%m/%Y %H:%M")
        return it

    pool = [
        _item_pub(1, 6),     # 6h ago -> in 24h, 48h, 7d
        _item_pub(2, 36),    # 36h ago -> in 48h, 7d
        _item_pub(3, 96),    # 4d ago -> in 7d
        _item_pub(4, 240),   # 10d ago -> none
    ]

    res_24h = feed_mod._filter_scored_pool(pool, "all", "all", "all", "open", False, published_within="24h")
    res_48h = feed_mod._filter_scored_pool(pool, "all", "all", "all", "open", False, published_within="48h")
    res_7d = feed_mod._filter_scored_pool(pool, "all", "all", "all", "open", False, published_within="7d")

    assert [i.portal_id for i in res_24h] == [1]
    assert [i.portal_id for i in res_48h] == [1, 2]
    assert [i.portal_id for i in res_7d] == [1, 2, 3]


def test_recalculate_scores_endpoint_constructs_user_and_prewarms(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from src.api.auth import User

    enqueued_jobs = []

    async def fake_enqueue_job(fn_name, **kwargs):
        enqueued_jobs.append({"fn_name": fn_name, **kwargs})
        return {"job_id": "job-test-123", "queue_name": kwargs.get("queue_name", "fast"), "backend": "test"}

    import src.core.redis_bus as redis_bus
    monkeypatch.setattr(redis_bus, "enqueue_job", fake_enqueue_job)
    monkeypatch.setattr(feed_mod, "invalidate_feed_cache", lambda *a, **kw: None)
    monkeypatch.setattr(feed_mod.ai_matching_agent, "invalidate_diagnosis", lambda *a, **kw: None)
    monkeypatch.setattr(feed_mod.ai_matching_agent, "_persist_ledger", lambda: None)

    admin_user = User(
        id="u1",
        email="admin@bergag.ma",
        full_name="Admin",
        title="Admin",
        role="admin",
        avatar_color="emerald",
        permissions=["*"],
        allowed_profiles=["*"],
    )
    out = asyncio.run(
        feed_mod.recalculate_scores_endpoint(
            profile_name="special_ai_hybrid",
            source_type="all",
            user=admin_user,
        )
    )
    assert out["status"] == "queued"
    assert out["job_id"] == "job-test-123"
    assert enqueued_jobs and enqueued_jobs[0]["fn_name"] == "task_recalculate_scores"
    assert enqueued_jobs[0]["profile_name"] == "special_ai_hybrid"
