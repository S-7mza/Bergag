import fnmatch
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.responses import Response

from src.api.auth import User, get_current_user
from src.api.main import app
from src.core import redis_bus
from src.core.redis_bus import (
    bump_feed_cache_epoch,
    bump_tuner_cache_epoch,
    get_cache_epochs_snapshot,
    get_feed_cache_epoch,
    get_radar_cache_epoch,
    get_tuner_cache_epoch,
    invalidate_all_scoring_caches,
    invalidate_radar_caches,
)
from src.database.session import get_db_session


class _FakeAsyncRedis:
    """Minimal async Redis test double supporting get/mget/set/delete/scan_iter/aclose."""

    def __init__(self, store: dict[str, str]):
        self.store = store
        self.deleted_batches: list[list[str]] = []

    async def get(self, key: str):
        return self.store.get(key)

    async def mget(self, keys: list[str]):
        return [self.store.get(k) for k in keys]

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def delete(self, *keys: str):
        count = 0
        self.deleted_batches.append(list(keys))
        for k in keys:
            if k in self.store:
                del self.store[k]
                count += 1
        return count

    async def scan_iter(self, match: str = "*", count: int = 200):
        for k in list(self.store.keys()):
            if fnmatch.fnmatch(k, match):
                yield k

    async def aclose(self):
        return None


def _patch_fake_redis(monkeypatch):
    store: dict[str, str] = {}

    async def _factory():
        return _FakeAsyncRedis(store)

    monkeypatch.setattr(redis_bus, "get_redis_client", _factory)
    monkeypatch.setenv("BERGAG_ENABLE_REDIS_CACHE_TEST", "1")
    return store


def _admin_user() -> User:
    return User(
        id="u-cache-admin",
        email="cache-admin@bergag.ma",
        full_name="Cache Admin",
        title="Admin",
        role="admin",
        avatar_color="emerald",
        permissions=["*"],
        tenant_id="default",
        default_profile="special_ai_hybrid",
        allowed_profiles=["*"],
    )


@pytest.mark.asyncio
async def test_shared_epochs_and_invalidate_all_scoring_caches(monkeypatch):
    store = _patch_fake_redis(monkeypatch)
    store["bergag:market_pulse"] = '{"active_bdc": 10}'
    store["bergag:awards_global_stats"] = '{"total_awards": 99}'
    store["bergag:radar:old_key"] = "stale"
    store["bergag:user_pref:radar_ignored:default:special_ai_hybrid"] = '["annexe4_test"]'

    e1 = await get_cache_epochs_snapshot("special_ai_hybrid", tenant_id="default")
    summary = await invalidate_all_scoring_caches("special_ai_hybrid", tenant_id="default", clear_local_feed=False)
    e2 = await get_cache_epochs_snapshot("special_ai_hybrid", tenant_id="default")

    assert summary["feed_epoch"]
    assert summary["radar_epoch"] != e1["radar_epoch"]
    assert summary["tuner_epoch"] != e1["tuner_epoch"]
    assert e2["feed_epoch"] != e1["feed_epoch"]
    assert e2["radar_epoch"] != e1["radar_epoch"]
    assert e2["tuner_epoch"] != e1["tuner_epoch"]
    # Ephemeral keys purged, user preferences preserved
    assert "bergag:market_pulse" not in store
    assert "bergag:awards_global_stats" not in store
    assert "bergag:radar:old_key" not in store
    assert "bergag:user_pref:radar_ignored:default:special_ai_hybrid" in store


@pytest.mark.asyncio
async def test_analytics_competitor_buyer_ao_caches_and_epoch_rotation(monkeypatch):
    store = _patch_fake_redis(monkeypatch)
    fake_session = AsyncMock()
    app.dependency_overrides[get_current_user] = _admin_user
    app.dependency_overrides[get_db_session] = lambda: fake_session

    call_counts = {"comp": 0, "buyer": 0, "ao": 0}

    async def _comp_profile(self, winner_name, **kwargs):
        call_counts["comp"] += 1
        return {
            "found": True,
            "winner_name": winner_name,
            "total_recorded_wins": 5 + call_counts["comp"],
            "total_awarded_mad": 120000.0 * call_counts["comp"],
            "avg_amount_mad": 24000.0,
            "nature_breakdown": [{"nature": "IT"}],
        }

    async def _buyer_dossier(self, buyer_name, **kwargs):
        call_counts["buyer"] += 1
        return {
            "found": True,
            "buyer_name": buyer_name,
            "total_contracts": call_counts["buyer"],
            "total_amount_mad": 50000.0,
        }

    async def _ao_awards(self, **kwargs):
        call_counts["ao"] += 1
        return {
            "items": [{"reference": f"AO-{call_counts['ao']}"}],
            "total_count": call_counts["ao"],
            "priced_count": 1,
            "total_amount_mad": 300000.0,
            "total_estimation_mad": 320000.0,
        }

    try:
        with (
            patch("src.api.routes.analytics.CompetitorRadar.get_competitor_profile", _comp_profile),
            patch("src.api.routes.analytics.BuyerRadar.get_buyer_dossier", _buyer_dossier),
            patch("src.api.routes.analytics.CompetitorRadar.get_ao_awards", _ao_awards),
            patch("src.api.routes.analytics.CompetitorRadar.get_sector_market_overview", AsyncMock(return_value={"sectors": []})),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 1. Warm Redis on first request
                r1 = await client.get("/api/analytics/competitors/ACME%20TECH?source_type=bdc")
                assert r1.status_code == 200
                ep1 = r1.headers.get("X-Bergag-Radar-Epoch")
                assert ep1
                assert r1.json()["total_recorded_wins"] == 6

                b1 = await client.get("/api/analytics/buyers/CHU%20RABAT?source_type=bdc")
                assert b1.status_code == 200
                assert b1.json()["total_contracts"] == 1

                a1 = await client.get("/api/analytics/ao-awards?limit=50")
                assert a1.status_code == 200
                assert a1.json()["total_count"] == 1

                # 2. Second request hits Redis (counts do not increase)
                r2 = await client.get("/api/analytics/competitors/ACME%20TECH?source_type=bdc")
                b2 = await client.get("/api/analytics/buyers/CHU%20RABAT?source_type=bdc")
                a2 = await client.get("/api/analytics/ao-awards?limit=50")
                assert r2.json()["total_recorded_wins"] == 6
                assert b2.json()["total_contracts"] == 1
                assert a2.json()["total_count"] == 1
                assert call_counts == {"comp": 1, "buyer": 1, "ao": 1}

                # 3. Rotate epoch -> bypass stale cache immediately without waiting for TTL
                await invalidate_all_scoring_caches(clear_local_feed=False)
                r3 = await client.get("/api/analytics/competitors/ACME%20TECH?source_type=bdc")
                b3 = await client.get("/api/analytics/buyers/CHU%20RABAT?source_type=bdc")
                a3 = await client.get("/api/analytics/ao-awards?limit=50")
                assert r3.headers.get("X-Bergag-Radar-Epoch") != ep1
                assert r3.json()["total_recorded_wins"] == 7
                assert b3.json()["total_contracts"] == 2
                assert a3.json()["total_count"] == 2
                assert any(":comp360:" in k for k in store.keys())
                assert any(":buyer360:" in k for k in store.keys())
                assert any(":ao-awards:" in k for k in store.keys())
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_market_pulse_exposes_and_honors_shared_epochs(monkeypatch):
    store = _patch_fake_redis(monkeypatch)
    from src.api.routes import analytics as analytics_mod

    analytics_mod._MARKET_PULSE_CACHE = None
    fake_session = AsyncMock()
    res_mock = MagicMock()
    res_mock.first.return_value = (12, 3, 2)
    res_mock.scalar.return_value = 450
    fake_session.execute = AsyncMock(return_value=res_mock)
    fake_session.get_bind = MagicMock(return_value=None)

    pulse1 = await analytics_mod.get_market_pulse(Response(), session=fake_session)
    assert "radar_epoch" in pulse1
    assert "feed_epoch" in pulse1
    assert "bergag:market_pulse" in store

    # External epoch change invalidates RAM _MARKET_PULSE_CACHE coherence check cleanly
    await invalidate_radar_caches()
    await bump_feed_cache_epoch("all", tenant_id="default")
    pulse2 = await analytics_mod.get_market_pulse(Response(), session=fake_session)
    assert pulse2["radar_epoch"] != pulse1["radar_epoch"]
    assert pulse2["feed_epoch"] != pulse1["feed_epoch"]


@pytest.mark.asyncio
async def test_ignore_niche_survives_invalidate_radar_caches(monkeypatch):
    store = _patch_fake_redis(monkeypatch)
    app.dependency_overrides[get_current_user] = _admin_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/radar/opportunities/ignore-niche",
                json={"niche_id": "annexe4_fourn_it_materiel", "niche_label": "IT", "ignored": True},
            )
            assert resp.status_code == 200
            # Key must be outside bergag:radar:* so invalidate_radar_caches did not delete it
            saved_key = "bergag:user_pref:radar_ignored:default:special_ai_hybrid"
            assert saved_key in store
            from src.api.routes.radar_opportunities import _load_ignored_niches
            loaded = await _load_ignored_niches("default", "special_ai_hybrid")
            assert "annexe4_fourn_it_materiel" in loaded
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_tuner_and_profile_mutations_bump_epochs_and_schedule_refresh(monkeypatch):
    _patch_fake_redis(monkeypatch)
    app.dependency_overrides[get_current_user] = _admin_user
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()

    ep_tuner_before = await get_tuner_cache_epoch()
    ep_feed_before = await get_feed_cache_epoch("special_ai_hybrid", tenant_id="default")

    try:
        with (
            patch("src.api.routes.tuner.active_tuner.confirm_rejection_rule", return_value={"status": "confirmed"}),
            patch("src.api.routes.tuner.active_tuner.save_logic_to_profile", return_value={"status": "saved"}),
            patch("src.workers.tasks.trigger_background_cache_refresh", new_callable=AsyncMock) as refresh_mock,
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                c_res = await client.post(
                    "/api/tuner/confirm-rule",
                    json={"profile_id": "special_ai_hybrid", "rule_type": "keyword", "rule_value": "ciment"},
                )
                assert c_res.status_code == 200
                s_res = await client.post(
                    "/api/tuner/save-logic",
                    json={"profile_id": "special_ai_hybrid"},
                )
                assert s_res.status_code == 200

            assert await get_tuner_cache_epoch() != ep_tuner_before
            assert await get_feed_cache_epoch("special_ai_hybrid", tenant_id="default") != ep_feed_before
            assert refresh_mock.await_count == 2
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_task_prewarm_platform_caches_runs_unified_flow(monkeypatch):
    _patch_fake_redis(monkeypatch)
    fake_sess = AsyncMock()
    fake_sess.get_bind = MagicMock(return_value=None)
    cm = AsyncMock()
    cm.__aenter__.return_value = fake_sess
    cm.__aexit__.return_value = False

    with (
        patch("src.database.session.async_session_factory", return_value=cm),
        patch("src.api.routes.analytics.get_market_pulse", new_callable=AsyncMock, return_value={"active_bdc": 5}) as m_pulse,
        patch("src.ingestion.awards.auditor.AwardsAuditor.get_stats", new_callable=AsyncMock, return_value={"total_awards": 100}),
        patch("src.api.routes.feed.prewarm_feed_caches", new_callable=AsyncMock) as m_feed,
        patch("src.api.routes.radar_opportunities.prewarm_radar_opportunities_cache", new_callable=AsyncMock, return_value=6) as m_opp,
        patch("src.api.routes.analytics.prewarm_radar_analytics_caches", new_callable=AsyncMock, return_value=14) as m_ana,
    ):
        from src.workers.tasks import task_prewarm_platform_caches

        res = await task_prewarm_platform_caches({}, scope="all", recompute_niche_stats=False)
        assert res["status"] == "ok"
        assert res["warmed_opp"] == 6
        assert res["warmed_analytics"] == 14
        m_pulse.assert_awaited()
        m_feed.assert_awaited_once()
        m_opp.assert_awaited_once()
        m_ana.assert_awaited_once()
        assert m_ana.call_args.kwargs["source_types"] == ("bdc", "ao")
        assert m_ana.call_args.kwargs["prewarm_dossiers"] is True
        assert m_ana.call_args.kwargs["prewarm_segmentation"] is True


def test_frontend_epoch_sync_and_tier2_prewarm_present():
    api_js = Path("src/api/static/js/core/api.js").read_text(encoding="utf-8")
    store_js = Path("src/api/static/js/core/store.js").read_text(encoding="utf-8")
    pwa_js = Path("src/api/static/js/core/pwa.js").read_text(encoding="utf-8")
    radar_js = Path("src/api/static/js/pages/radar.js").read_text(encoding="utf-8")
    feed_js = Path("src/api/static/js/pages/feed.js").read_text(encoding="utf-8")

    assert "syncServerEpochs" in api_js
    assert "X-Bergag-Radar-Epoch" in api_js
    assert "bergag_server_epochs_v1" in api_js
    assert "syncServerEpochs" in store_js
    assert "syncServerEpochs" in feed_js
    assert "scheduleTier2Prewarm" in pwa_js
    assert "prewarmTier2Data" in pwa_js
    assert "bergag_radar_seg_cache_v1" in pwa_js
    assert "bergag_radar_seg_cache_v1" in radar_js
    assert "getKnownRadarEpoch" in radar_js
