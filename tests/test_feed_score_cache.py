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
