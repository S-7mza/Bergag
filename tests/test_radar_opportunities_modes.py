"""Tests for Radar « Où jouer ? » overall, full-year, and live active Avis/AO modes."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.api.auth import User, get_current_user
from src.api.main import app
from src.database.session import get_db_session
from src.engine.radar_opportunities import evaluate_opportunities_from_records


def _make_award(idx: int, year: int, month: int, title: str, amt: float, buyer: str = "CHU Rabat", winner: str = "SOLVACHIM"):
    return {
        "id": f"aw-{year}-{idx}",
        "source_type": "bdc",
        "compound_ref_key": f"chu:{idx}:{year}",
        "buyer_name_raw": buyer,
        "title_raw": title,
        "winner_name": f"{winner} {idx % 5}",
        "amount_ttc": Decimal(str(amt)),
        "devis_received_count": 5 + (idx % 4),
        "status": "Attribué",
        "published_at": datetime(year, month, 10, 10, 0, tzinfo=timezone.utc),
        "legal_nature_code": "annexe4_fourn_medicaments_reactifs",
        "buyer_region": "Rabat-Salé-Kénitra",
        "buyer_city": "Rabat",
    }


def test_overall_and_year_modes_aggregate_and_compare_cleanly():
    records = []
    # 2024: 32 awards of 10,000 MAD = 320,000 MAD
    for i in range(32):
        records.append(_make_award(i, 2024, (i % 12) + 1, "Achat réactifs laboratoire médicaux", 10_000.0))
    # 2025: 35 awards of 20,000 MAD = 700,000 MAD
    for i in range(35):
        records.append(_make_award(100 + i, 2025, (i % 12) + 1, "Achat réactifs laboratoire médicaux", 20_000.0))
    # 2026: 36 awards of 30,000 MAD = 1,080,000 MAD
    for i in range(36):
        records.append(_make_award(200 + i, 2026, (i % 11) + 1, "Achat réactifs laboratoire médicaux", 30_000.0))

    now_utc = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    overall_res = evaluate_opportunities_from_records(
        records,
        source_type="bdc",
        mode="overall",
        level="segment",
        scope="all",
        now_utc=now_utc,
    )
    assert overall_res["meta"]["mode"] == "overall"
    assert overall_res["meta"]["available_years"] == [2026, 2025, 2024]
    assert not any("Historique N-1 incomplet" in g for g in overall_res["data_gaps"])
    niche_ov = next(n for n in overall_res["niches"] if n["id"] == "annexe4_fourn_medicaments_reactifs")
    assert niche_ov["kpis"]["n"] == 103
    assert round(niche_ov["kpis"]["v"]) == 2_100_000

    yr2026_res = evaluate_opportunities_from_records(
        records,
        source_type="bdc",
        mode="year",
        year=2026,
        level="segment",
        scope="all",
        now_utc=now_utc,
    )
    assert yr2026_res["meta"]["mode"] == "year"
    assert yr2026_res["meta"]["year"] == 2026
    niche_26 = next(n for n in yr2026_res["niches"] if n["id"] == "annexe4_fourn_medicaments_reactifs")
    assert niche_26["kpis"]["n"] == 36
    assert round(niche_26["kpis"]["v"]) == 1_080_000
    # Growth compares 2026 (1,080,000) vs 2025 (700,000)
    assert niche_26["kpis"]["growth_v"] is not None
    assert round(niche_26["kpis"]["growth_v"], 3) == round((1_080_000 - 700_000) / 700_000, 3)

    yr2025_res = evaluate_opportunities_from_records(
        records,
        source_type="bdc",
        mode="year",
        year=2025,
        level="segment",
        scope="all",
        now_utc=now_utc,
    )
    niche_25 = next(n for n in yr2025_res["niches"] if n["id"] == "annexe4_fourn_medicaments_reactifs")
    assert niche_25["kpis"]["n"] == 35
    assert round(niche_25["kpis"]["v"]) == 700_000


def test_active_mode_ranks_by_live_potential_and_estimates_bdc_from_p50():
    records = [_make_award(i, 2026, (i % 11) + 1, "Achat réactifs laboratoire médicaux", 25_000.0) for i in range(32)]
    now_utc = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    active_summaries = {
        "annexe4_fourn_medicaments_reactifs": {
            "count": 12,
            "niche_label": "Produits pharmaceutiques, consommables médicaux, matériel scientifique et réactifs",
            "urgent_72h_count": 3,
            "go_count": 5,
            "consider_count": 4,
            "avg_score": 82.0,
            "estimated_volume_mad": None,
            "estimation_source": "none",
            "active_buyers_count": 7,
        },
        "annexe4_fourn_it_materiel": {
            "count": 4,
            "niche_label": "Matériel informatique, terminaux et consommables",
            "urgent_72h_count": 0,
            "go_count": 0,
            "consider_count": 1,
            "avg_score": 45.0,
            "estimated_volume_mad": None,
            "estimation_source": "none",
            "active_buyers_count": 3,
        },
    }

    res = evaluate_opportunities_from_records(
        records,
        source_type="bdc",
        mode="active",
        level="segment",
        scope="all",
        active_offers_summary_by_niche=active_summaries,
        now_utc=now_utc,
    )
    assert res["meta"]["mode"] == "active"
    assert len(res["niches"]) == 2
    # Higher active potential niche ranks #1, and even zero-award active niche stays ranked!
    top = res["niches"][0]
    second = res["niches"][1]
    assert top["id"] == "annexe4_fourn_medicaments_reactifs"
    assert top["active_summary"]["count"] == 12
    assert top["active_summary"]["estimated_volume_mad"] == 300_000.0  # 12 * 25,000 p50
    assert top["active_summary"]["estimation_source"] == "bdc_p50_estimate"
    assert top["verdict"] == "Prioriser"
    assert second["id"] == "annexe4_fourn_it_materiel"
    assert second["ranked"] is True
    assert second["score"] < top["score"]


def test_radar_opportunities_active_offers_endpoint_and_ui_wiring():
    now_utc = datetime.now(timezone.utc)
    fake_rows = [
        SimpleNamespace(
            portal_id=430101,
            source_type="bdc",
            reference="99/2026/CHU",
            title="Achat de réactifs de laboratoire et consommables médicaux",
            main_category="Fournitures",
            prestation_type="Fourniture de réactifs",
            normalized_region="Rabat-Salé-Kénitra",
            normalized_city="Rabat",
            execution_location="Rabat",
            published_at=now_utc - timedelta(days=2),
            deadline_at=now_utc + timedelta(hours=18),
            line_item_count=14,
            attachment_available=True,
            buyer_name="CHU IBN SINA RABAT",
            estimation_mad=None,
            caution_provisoire_mad=None,
            procedure_type=None,
            visite_obligatoire=False,
            portal_detail_url=None,
        ),
        SimpleNamespace(
            portal_id=430102,
            source_type="bdc",
            reference="100/2026/CHU",
            title="Acquisition de médicaments et réactifs biologiques",
            main_category="Fournitures",
            prestation_type="Produits pharmaceutiques",
            normalized_region="Casablanca-Settat",
            normalized_city="Casablanca",
            execution_location="Casablanca",
            published_at=now_utc - timedelta(days=1),
            deadline_at=now_utc + timedelta(days=6),
            line_item_count=8,
            attachment_available=False,
            buyer_name="CHU IBN ROCHD CASABLANCA",
            estimation_mad=None,
            caution_provisoire_mad=None,
            procedure_type=None,
            visite_obligatoire=False,
            portal_detail_url=None,
        ),
    ]

    async def _override_db():
        mock_sess = AsyncMock()
        res_rows = MagicMock()
        res_rows.all.return_value = fake_rows
        res_empty = MagicMock()
        res_empty.all.return_value = []
        res_scalar = MagicMock()
        res_scalar.scalar_one_or_none.return_value = None
        mock_sess.execute = AsyncMock(side_effect=[res_rows, res_empty, res_empty, res_scalar])
        yield mock_sess

    def _override_user():
        return User(
            id="u-analyst-1",
            username="analyst@test.ma",
            full_name="Analyst Test",
            title="Ingénieur Avant-Vente",
            role="analyst",
            avatar_color="#10b981",
            permissions=["radar:view_all", "radar:view_competitors"],
            email="analyst@test.ma",
        )

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    try:
        client = TestClient(app)
        res = client.get(
            "/api/radar/opportunities/active-offers"
            "?type=bdc&level=segment&niche_id=annexe4_fourn_medicaments_reactifs&sort=deadline_asc"
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["meta"]["niche_id"] == "annexe4_fourn_medicaments_reactifs"
        assert data["meta"]["total"] >= 1
        assert data["meta"]["urgent_72h_count"] == 1
        assert data["offers"][0]["portal_id"] == 430101
        assert data["offers"][0]["is_urgent_72h"] is True
        assert data["offers"][0]["detail_url"] == "/avis/430101"
        assert data["offers"][0]["prep_url"] == "/dossier/430101/preparer"
    finally:
        app.dependency_overrides.clear()

    # Check UI wiring in radar.html & partial
    root = Path(__file__).resolve().parents[1]
    radar_html = (root / "src/api/templates/pages/radar.html").read_text(encoding="utf-8")
    cockpit_html = (root / "src/api/templates/partials/_radar_active_offers_cockpit.html").read_text(encoding="utf-8")
    assert "setOppMode('overall')" in radar_html
    assert "setOppMode('year')" in radar_html
    assert "setOppMode('active')" in radar_html
    assert "_radar_active_offers_cockpit.html" in radar_html
    assert "filteredNicheActiveOffers()" in cockpit_html
    assert "shortlistActiveOffer(of)" in cockpit_html


@pytest.mark.asyncio
async def test_cross_worker_redis_opp_dataset_sharing_and_pwa_key_alignment(monkeypatch):
    """Verifies prepared dataset sharing across cleared worker RAM, full->48m reuse, and pwa.js key alignment."""
    from src.core import redis_bus
    from src.engine import radar_opportunities as engine_mod
    from tests.test_redis_cache_architecture import _FakeAsyncRedis

    store: dict[str, str] = {}

    async def _redis_factory():
        return _FakeAsyncRedis(store)

    monkeypatch.setattr(redis_bus, "get_redis_client", _redis_factory)
    monkeypatch.setenv("BERGAG_ENABLE_REDIS_CACHE_TEST", "1")
    engine_mod.clear_radar_opportunities_process_cache()

    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    sample_raw = [
        {
            "id": str(i),
            "source_type": "bdc",
            "compound_ref_key": f"min{i}:ref{i}:2026",
            "buyer_name_raw": f"MIN TEST {i % 3}",
            "title_raw": f"Acquisition de logiciels serveur et licences {i % 5}",
            "winner_name": f"STE TEST {i % 4} SARL",
            "winner_key": f"stetest{i % 4}",
            "amount_ttc": 40000.0 + i * 1000.0,
            "devis_received_count": 4,
            "status": "Attribué",
            "published_at": now - timedelta(days=10 + i),
            "sector_slug": "it_software",
            "tax_basis": "ttc",
            "legal_nature_code": "annexe4_fourn_it_logiciels",
            "prestation_type": "Fournitures",
            "category": "Fournitures",
            "buyer_region": "Rabat-Salé-Kénitra",
            "buyer_city": "Rabat",
        }
        for i in range(12)
    ]

    fetch_mock = AsyncMock(return_value=sample_raw)
    with patch.object(engine_mod, "_fetch_award_rows_for_opportunities", fetch_mock):
        # Worker 1 loads `overall` at `sector` level -> skips heavy segment scan initially
        res_overall_sec = await engine_mod.get_radar_opportunities(
            MagicMock(),
            profile=None,
            source_type="bdc",
            mode="overall",
            window_months=12,
            level="sector",
            scope="all",
            use_process_cache=True,
        )
        assert fetch_mock.await_count == 1
        assert any(k.startswith("bergag:radar:e:") and ":opp_ds:v2:bdc:" in k and k.endswith(":full") for k in store)
        assert res_overall_sec["meta"]["level"] == "sector"

        # Simulate Worker 2 (fresh in-process RAM!) querying `rolling` at `segment` level ->
        # must reuse Redis `full` dataset without re-hitting Postgres, and resolve `_seg_identity` on demand.
        engine_mod.clear_radar_opportunities_process_cache()
        res_rolling_seg = await engine_mod.get_radar_opportunities(
            MagicMock(),
            profile=None,
            source_type="bdc",
            mode="rolling",
            window_months=12,
            level="segment",
            scope="all",
            use_process_cache=True,
        )
        assert fetch_mock.await_count == 1
        assert res_rolling_seg["meta"]["level"] == "segment"
        assert any(n["id"] == "annexe4_fourn_it_logiciels" for n in res_rolling_seg["niches"])

    engine_mod.clear_radar_opportunities_process_cache()

    root = Path(__file__).resolve().parents[1]
    pwa_js = (root / "src/api/static/js/core/pwa.js").read_text(encoding="utf-8")
    assert "['bdc', 'rolling', 'd', '12', 'segment', scope, pid, ''].join('|')" in pwa_js
    assert "['ao', 'rolling', 'd', '12', 'segment', scope, pid, ''].join('|')" in pwa_js
    assert "mode=rolling&window=12&level=segment" in pwa_js


def test_radar_glance_endpoint_and_parallel_first_load_wiring():
    """Verifies `/api/radar/opportunities/glance` reads RadarNicheStat cleanly and UI runs glance + full in parallel."""
    fake_stat = SimpleNamespace(
        niche_id="annexe4_fourn_it_logiciels",
        niche_label="Logiciels & Licences",
        n_awards=42,
        v_mad=2_450_000.0,
        p25_mad=20_000.0,
        p50_mad=48_000.0,
        p75_mad=95_000.0,
        q50=5.0,
        q_mean=5.6,
        growth_v=0.18,
        growth_n=0.12,
        momentum=0.05,
        hhi=1120.0,
        cr3=0.38,
        cr10=0.69,
        n_winners=19,
        captive_share=0.11,
        active_buyers=14,
        repeat_buyer_rate=0.28,
        top10_buyer_share=0.52,
        regularity=0.67,
        timing_state="Normal",
        payload_json={
            "monthly": [{"month": "2026-12", "label": "Déc", "n": 6, "v": 300000.0}],
            "histogram": [],
            "top_buyers": [{"id": "chu-rabat", "name": "CHU Rabat", "v": 410000.0, "n": 4}],
            "top_winners": [{"id": "stetest", "name": "STE TEST", "v": 350000.0, "n": 3}],
            "regions": [],
        },
    )

    async def _override_db():
        mock_sess = AsyncMock()
        res_rows = MagicMock()
        res_rows.scalars.return_value.all.return_value = [fake_stat]
        res_empty = MagicMock()
        res_empty.all.return_value = []
        mock_sess.execute = AsyncMock(side_effect=[res_rows, res_empty])
        yield mock_sess

    def _override_user():
        return User(
            id="u-analyst-glance",
            username="analyst@test.ma",
            full_name="Analyst Glance",
            title="Ingénieur Avant-Vente",
            role="analyst",
            avatar_color="#10b981",
            permissions=["radar:view_all"],
            email="analyst@test.ma",
        )

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    try:
        client = TestClient(app)
        res = client.get("/api/radar/opportunities/glance?type=bdc&window=12&level=segment")
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["meta"]["glance"] is True
        assert len(data["niches"]) == 1
        assert data["niches"][0]["id"] == "annexe4_fourn_it_logiciels"
        assert data["niches"][0]["kpis"]["v"] == 2_450_000.0
        assert len(data["brief"]) == 1
    finally:
        app.dependency_overrides.clear()

    root = Path(__file__).resolve().parents[1]
    feed_js = (root / "src/api/static/js/pages/feed.js").read_text(encoding="utf-8")
    radar_js = (root / "src/api/static/js/pages/radar.js").read_text(encoding="utf-8")
    radar_html = (root / "src/api/templates/pages/radar.html").read_text(encoding="utf-8")
    base_html = (root / "src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    index_html = (root / "src/api/templates/index.html").read_text(encoding="utf-8")
    pwa_js = (root / "src/api/static/js/core/pwa.js").read_text(encoding="utf-8")

    assert "postUpdateReload || !hydratedInstant" in feed_js
    assert "fullFetchPromise" in feed_js
    assert "/api/radar/opportunities/glance?" in radar_js
    assert "oppGlanceMode" in radar_js and "oppGlanceMode" in radar_html
    assert "prewarmStatus" in pwa_js
    assert "prewarmStatus.active" in base_html and "prewarmStatus.active" in index_html


@pytest.mark.asyncio
async def test_split_prewarm_and_redis_feed_pool_roundtrip(monkeypatch):
    """Verifies split_secondary phase-1 prewarm enqueues phase-2 and Redis feed pool round-trips cleanly."""
    from src.api.routes.feed import TenderFeedItem, _load_redis_feed_cache, _save_redis_feed_cache
    from src.core import redis_bus
    from tests.test_redis_cache_architecture import _FakeAsyncRedis

    store: dict[str, str] = {}

    async def _redis_factory():
        return _FakeAsyncRedis(store)

    monkeypatch.setattr(redis_bus, "get_redis_client", _redis_factory)

    item = TenderFeedItem(
        portal_id=499001,
        source_type="bdc",
        reference="01/2026",
        title="Fourniture de matériel informatique",
        buyer_name="CHU Rabat",
        region="Rabat-Salé-Kénitra",
        category="Fournitures",
        main_category="Fournitures",
        status="active",
        portal_url="https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/499001",
        published_at="18/12/2026 09:00",
        deadline_at="28/12/2026 12:00",
        match_score=88.5,
        decision_verdict="GO",
        matching_reasons=["Mot-clé"],
        hours_left=240.0,
        is_urgent=False,
        attachment_available=False,
    )
    ok_save = await _save_redis_feed_cache("ep-1", "special_ai_hybrid", "bdc", [item], tenant_id="default")
    assert ok_save is True
    loaded = await _load_redis_feed_cache("ep-1", "special_ai_hybrid", "bdc", tenant_id="default")
    assert loaded is not None and len(loaded) == 1 and loaded[0].portal_id == 499001

    fake_sess = AsyncMock()
    fake_sess.get_bind = MagicMock(return_value=None)
    fake_sess.execute = AsyncMock(return_value=MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))))
    cm = AsyncMock()
    cm.__aenter__.return_value = fake_sess
    cm.__aexit__.return_value = False

    with (
        patch("src.database.session.async_session_factory", return_value=cm),
        patch("src.api.routes.analytics.get_market_pulse", new_callable=AsyncMock, return_value={"active_bdc": 5}),
        patch("src.ingestion.awards.auditor.AwardsAuditor.get_stats", new_callable=AsyncMock, return_value={"total_awards": 100}),
        patch("src.api.routes.feed.prewarm_feed_caches", new_callable=AsyncMock),
        patch("src.api.routes.radar_opportunities.prewarm_radar_opportunities_cache", new_callable=AsyncMock, return_value=4) as m_opp,
        patch("src.api.routes.analytics.prewarm_radar_analytics_caches", new_callable=AsyncMock, return_value=5) as m_ana,
        patch("src.core.redis_bus.enqueue_job", new_callable=AsyncMock, return_value={"job_id": "sec-1"}) as m_enq,
    ):
        from src.workers.tasks import task_prewarm_platform_caches

        res = await task_prewarm_platform_caches({}, scope="all", recompute_niche_stats=True, split_secondary=True)
        assert res["status"] == "ok"
        assert m_opp.call_args.kwargs["modes"] == ("overall", "rolling")
        assert m_ana.call_args.kwargs["prewarm_dossiers"] is False
        assert m_ana.call_args.kwargs["prewarm_segmentation"] is False
        m_enq.assert_awaited()
        assert m_enq.call_args.args[0] == "task_prewarm_secondary_caches"


@pytest.mark.asyncio
async def test_opp_dataset_redis_hit_does_not_reupload_blob(monkeypatch):
    """Verifies cold-worker Redis hits with `_seg_identity` already present do not re-compress/re-upload `opp_ds`."""
    from datetime import datetime, timezone
    from src.engine import radar_opportunities as ro

    ro.clear_radar_opportunities_process_cache()
    prepared_sample = [
        {
            "_prepared": True,
            "source_type": "bdc",
            "dt_local": datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc),
            "amount_ttc": 120000.0,
            "devis_received_count": 3,
            "buyer_key": "chu rabat",
            "buyer_name_raw": "CHU Rabat",
            "winner_canon": "disway",
            "winner_name": "DISWAY",
            "region": "Rabat-Sale-Kenitra",
            "category": "Fournitures",
            "legal_nature_code": "fourniture_materiel_informatique",
            "sector_slug": "it_hardware",
            "title_raw": "Achat ordinateurs portables",
            "prestation_type": "Fournitures",
            "_sec_identity": ("it_hardware", "Informatique & Réseaux", False),
            "_seg_identity": ("fourniture_materiel_informatique", "Matériel Informatique", False),
        }
    ]
    monkeypatch.setenv("BERGAG_ENABLE_REDIS_CACHE_TEST", "1")
    with (
        patch("src.core.redis_bus.get_radar_cache_epoch", new_callable=AsyncMock, return_value="ep-hit"),
        patch.object(ro, "_load_opp_dataset_from_redis", new_callable=AsyncMock, return_value=prepared_sample) as m_load,
        patch.object(ro, "_save_opp_dataset_to_redis", new_callable=AsyncMock, return_value=True) as m_save,
    ):
        rows = await ro._get_prepared_dataset_for_opportunities(
            AsyncMock(),
            source_type="bdc",
            window_months=12,
            level="segment",
            include_full_history=False,
            use_process_cache=True,
        )
        assert len(rows) == 1
        m_load.assert_awaited_once()
        m_save.assert_not_awaited()
    ro.clear_radar_opportunities_process_cache()
