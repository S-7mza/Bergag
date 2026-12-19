"""Unit & API tests for Radar Tab 1 (« Où jouer ? ») Phases 1 & 2."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.api.auth import create_session_token
from src.api.main import app
from src.engine.radar_opportunities import (
    compute_viability,
    evaluate_opportunities_from_records,
    extract_unclassified_clusters,
    normalize_buyer_region,
)
from src.profiles.schema import (
    CatalogItem,
    CompanyProfileSchema,
    MacroFilters,
    NegativeConstraints,
    PricingDefaults,
    ScoringWeights,
)


def _sample_profile(
    *,
    profile_id: str = "software_data",
    keywords: list[str] | None = None,
    min_ticket: float = 10000.0,
    max_ticket: float = 500000.0,
    regions: list[str] | None = None,
) -> CompanyProfileSchema:
    return CompanyProfileSchema(
        tenant_id="test",
        profile_id=profile_id,
        profile_name="Software & Data",
        macro_filters=MacroFilters(
            categories=["Services", "Fournitures"],
            financial_bands={"min_amount_mad": min_ticket, "max_amount_mad": max_ticket},
            geographic_coverage={"preferred_regions": regions or ["Casablanca-Settat", "Rabat-Salé-Kénitra"]},
        ),
        catalog=[
            CatalogItem(
                id="dev",
                label="Dev Web & Data",
                weight=1.0,
                synonyms_fr=keywords or ["développement web", "plateforme", "logiciel", "données", "portail"],
                technical_keywords=["api", "bi", "data"],
            )
        ],
        negative_constraints=NegativeConstraints(keywords=["gardiennage", "nettoyage"]),
        scoring_weights=ScoringWeights(),
        pricing_defaults=PricingDefaults(),
    )


def _make_award(
    idx: int,
    *,
    sector: str = "software_data",
    source_type: str = "bdc",
    amount: float = 40000.0,
    devis: int | None = 12,
    buyer: str = "Commune de Casablanca",
    buyer_city: str | None = "Casablanca",
    winner: str = "TECH MAROC",
    title: str = "Développement plateforme web et portail données",
    days_ago: int = 30,
    anchor: datetime | None = None,
    ref: str | None = None,
    category: str | None = None,
) -> dict:
    base_now = anchor or datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    return {
        "id": f"aw-{idx}",
        "source_type": source_type,
        "compound_ref_key": ref or f"{buyer.lower()}:ref-{idx}:2026",
        "buyer_name_raw": buyer,
        "title_raw": title,
        "winner_name": f"{winner} {idx % 12}",
        "winner_key": f"w-{idx % 12}",
        "amount_ttc": Decimal(str(amount)) if amount is not None else None,
        "devis_received_count": devis,
        "status": "Attribué",
        "published_at": base_now - timedelta(days=days_ago),
        "sector_slug": sector,
        "category": category,
        "tax_basis": "ttc",
        "buyer_region": None,
        "buyer_city": buyer_city,
    }


def test_k14_viability_worked_example():
    """Exact worked example from Section 5 K14: Q50=12, P50_addr=40k, 15%, 2h*250 -> ratio=1.0, EV=0."""
    res = compute_viability(
        q50=12,
        p50_addr=40_000,
        margin=0.15,
        hours_per_bid=2.0,
        hourly_cost=250.0,
        fit_uplift=1.0,
    )
    assert abs(res["p0"] - (1.0 / 12.0)) < 1e-4
    assert res["profit_per_win"] == 6000.0
    assert res["cost_per_bid"] == 500.0
    assert res["ev_bid"] == 0.0
    assert res["ratio"] == 1.0
    assert res["bids_per_win"] == 12.0
    assert res["break_even_ticket"] == 40000.0
    assert res["label"] == "Limite"


def test_k14_viability_missing_quotes_or_addr_returns_null_never_zero():
    missing_q = compute_viability(q50=None, p50_addr=40_000)
    assert missing_q["p0"] is None
    assert missing_q["ratio"] is None
    assert missing_q["ev_bid"] is None
    assert missing_q["label"] is None

    missing_p50 = compute_viability(q50=10, p50_addr=None)
    assert missing_p50["p0"] == 0.1
    assert missing_p50["ratio"] is None
    assert missing_p50["break_even_ticket"] is not None


def test_hygiene_rules_dedup_strict_separation_sample_size_and_unclassified():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    prof = _sample_profile()
    records = []

    # Niche 1: software_data (40 BDC awards, + 1 duplicate notice, + 2 invalid <=0 amounts, + 5 AO that must NOT mix)
    for i in range(40):
        records.append(_make_award(i, sector="software_data", amount=80000.0, devis=6, days_ago=(i % 300) + 1, anchor=now))
    # Duplicate of idx=0 (same compound_ref_key + winner_name)
    dup = _make_award(0, sector="software_data", amount=80000.0, devis=6, days_ago=1, anchor=now)
    dup["id"] = "aw-dup"
    records.append(dup)
    # Invalid amount <= 0
    records.append(_make_award(901, sector="software_data", amount=0.0, devis=6, anchor=now))
    records.append(_make_award(902, sector="software_data", amount=-500.0, devis=6, anchor=now))
    # AO rows must NOT leak into BDC view
    for i in range(5):
        records.append(_make_award(910 + i, sector="software_data", source_type="ao", amount=900000.0, anchor=now))

    # Niche 2: small sample < 30 (only 12 awards) -> must be verdict "Données insuffisantes", unranked
    for i in range(12):
        records.append(_make_award(1000 + i, sector="medical_pharma", title="Achat réactifs labo", amount=30000.0, devis=8, anchor=now))

    # Niche 3: autre (Autre / Divers, 35 awards) -> never ranked as a niche
    for i in range(35):
        records.append(_make_award(2000 + i, sector="autre", title="Prestation specifique divers", amount=25000.0, devis=10, anchor=now))

    res = evaluate_opportunities_from_records(
        records,
        profile=prof,
        source_type="bdc",
        window_months=12,
        scope="all",
        now_utc=now,
    )

    assert res["meta"]["type"] == "bdc"
    assert res["meta"]["excluded_amount_count"] == 2
    assert res["meta"]["unclassified_count"] == 35
    # "autre" must NOT appear in niches list
    niche_ids = {n["id"] for n in res["niches"]}
    assert "autre" not in niche_ids
    assert "software_data" in niche_ids
    assert "medical_pharma" in niche_ids

    sw = next(n for n in res["niches"] if n["id"] == "software_data")
    assert sw["kpis"]["n"] == 40  # deduplicated and invalid excluded and AO excluded
    assert sw["kpis"]["v"] == 40 * 80000.0
    assert sw["ranked"] is True
    assert sw["verdict"] in ("Prioriser", "Explorer", "Surveiller")

    med = next(n for n in res["niches"] if n["id"] == "medical_pharma")
    assert med["ranked"] is False
    assert med["score"] is None
    assert med["verdict"] == "Données insuffisantes"


def test_growth_prev_window_zero_and_missing_region_and_quotes_gaps():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    prof = _sample_profile()
    records = []
    # Current 12m window: 35 awards in "it_hardware"
    for i in range(35):
        records.append(
            _make_award(
                i,
                sector="it_hardware",
                title="Logiciel et matériel serveur réseau",
                amount=120000.0,
                devis=None,  # quotes missing -> Q50 must be null!
                buyer="Etablissement X",
                buyer_city=None,  # region missing!
                days_ago=(i * 8) + 2,
                anchor=now,
            )
        )
    # 40 awards in another niche covering W_prev cleanly (starting ~710 days ago) -> full W_prev coverage, while it_hardware has V_prev=0
    for i in range(40):
        records.append(
            _make_award(
                500 + i,
                sector="cctv_security",
                title="Installation caméra surveillance",
                amount=50000.0,
                devis=None,
                buyer="Commune Rabat",
                buyer_city="Rabat",
                days_ago=370 + (i * 9),
                anchor=now,
            )
        )

    res = evaluate_opportunities_from_records(
        records,
        profile=prof,
        source_type="bdc",
        window_months=12,
        scope="all",
        now_utc=now,
    )
    it = next(n for n in res["niches"] if n["id"] == "it_hardware")
    assert it["kpis"]["q50"] is None
    assert it["kpis"]["p0"] is None
    assert it["kpis"]["viability"]["ratio"] is None
    assert it["kpis"]["growth_label"] == "nouveau"
    assert any("devis" in g.lower() for g in res["data_gaps"])


def test_decision_brief_generates_priority_and_trap_cards():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    prof = _sample_profile()
    records = []
    # Winning high-fit profitable niche: software_data
    for i in range(60):
        records.append(
            _make_award(
                i,
                sector="software_data",
                title="Développement plateforme web data",
                amount=180000.0,
                devis=4,
                buyer=f"Ministère {i % 10}",
                buyer_city="Rabat",
                winner="DEV CORP",
                days_ago=(i % 320) + 1,
                anchor=now,
            )
        )
    # Huge-volume trap niche: btp_construction (0% fit, high quotes, captive)
    for i in range(80):
        records.append(
            _make_award(
                1000 + i,
                sector="btp_construction",
                title="Travaux voirie route bitume assainissement",
                amount=350000.0,
                devis=25,
                buyer="Commune Captive",
                buyer_city="Casablanca",
                winner="MONOPOLE BTP",
                days_ago=(i % 320) + 1,
                anchor=now,
            )
        )

    res = evaluate_opportunities_from_records(
        records,
        profile=prof,
        source_type="bdc",
        window_months=12,
        scope="all",
        active_offers_by_niche={"software_data": 7, "btp_construction": 12},
        now_utc=now,
    )
    kinds = {b["kind"]: b for b in res["brief"]}
    assert "priority" in kinds
    assert kinds["priority"]["niche_id"] == "software_data"
    assert kinds["priority"]["cta"]["target"] == "/offres/bdc/secteur/software-data"
    assert "trap" in kinds
    assert kinds["trap"]["niche_id"] == "btp_construction"


def test_region_normalization_and_unclassified_clusters():
    assert normalize_buyer_region(None, "Casablanca") == "Casablanca-Settat"
    assert normalize_buyer_region(None, None, "Commune Urbaine de Tanger") == "Tanger-Tétouan-Al Hoceïma"
    assert normalize_buyer_region(None, None, "Office X") is None

    clusters = extract_unclassified_clusters(
        [
            "Location chapiteaux sonorisation événement",
            "Prestation sonorisation chapiteaux conférence",
            "Sonorisation chapiteaux cérémonie",
            "Autre truc",
        ]
    )
    assert clusters and clusters[0]["count"] >= 2


def test_api_radar_opportunities_endpoint_and_ignore_flow():
    from src.api.routes.auth import get_current_user
    from src.database.session import get_db_session
    from src.models.user import User

    mock_user = MagicMock(
        spec=User,
        id=1,
        email="sales@bergag.ma",
        role="analyst",
        full_name="Pre-Sales",
        is_active=True,
        tenant_id="00000000-0000-0000-0000-000000000001",
        default_profile="software_data",
        allowed_profiles=["*"],
    )
    app.dependency_overrides[get_current_user] = lambda: mock_user

    mock_sess = AsyncMock()
    cnt_res = MagicMock()
    cnt_res.all.return_value = [
        ("Développement logiciel web", "Services", "services", None, "Rabat", "Ministère Numérique")
        for _ in range(9)
    ]
    mock_sess.execute = AsyncMock(return_value=cnt_res)
    app.dependency_overrides[get_db_session] = lambda: mock_sess

    sample_payload = {
        "meta": {"type": "bdc", "window": 12, "level": "sector", "scope": "profile"},
        "brief": [],
        "niches": [{"id": "software_data", "label": "Software & Data", "ranked": True}],
        "unclassified_clusters": [],
        "data_gaps": [],
    }
    try:
        with patch("src.api.routes.radar_opportunities._load_ignored_niches", new=AsyncMock(return_value=[])), \
             patch("src.api.routes.radar_opportunities.get_radar_opportunities", new=AsyncMock(return_value=sample_payload)) as mock_get_opp:
            client = TestClient(app)
            res = client.get("/api/radar/opportunities?type=bdc&window=12&level=sector&scope=profile")
            assert res.status_code == 200
            data = res.json()
            assert data["meta"]["active_offers_total"] == 9
            assert mock_get_opp.await_args.kwargs["active_offers_by_niche"]["software_data"] == 9
            assert data["niches"][0]["id"] == "software_data"

        with patch("src.api.routes.radar_opportunities._load_ignored_niches", new=AsyncMock(return_value=[])), \
             patch("src.api.routes.radar_opportunities._save_ignored_niches", new=AsyncMock()) as mock_save, \
             patch("src.core.redis_bus.invalidate_radar_caches", new=AsyncMock()):
            res_ign = client.post(
                "/api/radar/opportunities/ignore-niche",
                json={"niche_id": "btp_construction", "niche_label": "BTP", "ignored": True},
            )
            assert res_ign.status_code == 200
            mock_save.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_refresh_radar_niche_stats_writes_precomputed_rows():
    from src.engine.radar_opportunities import refresh_radar_niche_stats
    from src.models.radar import RadarNicheStat

    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    fake_rows = [
        _make_award(i, sector="software_data", title="Logiciel web", amount=100000.0, devis=4, days_ago=(i % 200) + 1, anchor=now)
        for i in range(35)
    ]
    added = []
    mock_sess = AsyncMock()
    mock_sess.execute = AsyncMock()
    mock_sess.add = lambda obj: added.append(obj)
    mock_sess.commit = AsyncMock()

    with patch("src.engine.radar_opportunities._fetch_award_rows_for_opportunities", new=AsyncMock(return_value=fake_rows)):
        written = await refresh_radar_niche_stats(
            mock_sess,
            source_types=("bdc",),
            windows=(12,),
            levels=("sector",),
        )
    assert written == 1
    assert len(added) == 1
    assert isinstance(added[0], RadarNicheStat)
    assert added[0].niche_id == "software_data"
    assert added[0].n_awards == 35
    mock_sess.commit.assert_awaited_once()


def test_radar_tab1_and_mobile_shell_m1_to_m13_contract():
    """Verifies M1-M13 structural rules, French-only copy, unambiguous months, and no inline 1-letter labels."""
    from fastapi.testclient import TestClient
    from src.api.main import app

    client = TestClient(app)
    html = client.get("/radar").text
    js = client.get("/static/js/pages/radar.js").text
    css = client.get("/static/css/app.css").text

    # M1: single-row sticky <=56px bar, no redundant inline sector bar, brief visible early
    assert "radar-sticky-bar" in html
    assert "max-h-[56px]" in html
    assert 'id="radar-mobile-sector-btn"' not in html
    assert "Décision de la semaine" in html
    assert "Classement des niches" in html
    assert "Carte des niches" in html
    assert "nicheSheetOpen" in html

    # M5: 3-tab equal segmented CTA buttons, zero overflow tabs on mobile
    assert 'aria-label="Navigation Observatoire"' in html
    assert "grid-cols-3" in html
    assert "bergag-chip" in html

    # M6: Prefs bottom-nav uses sliders icon (not '+') & scroll-to-top button exists
    assert 'aria-label="Remonter en haut de la page"' in html
    assert "M4 7h16M4 12h16M4 17h16" in html

    # M7 & M8: zero 1-letter month truncation and pure French seasonality glossary
    assert ".slice(0, 1)" not in html
    assert "formatCompactMad" in js
    assert "formatPctFr" in js
    assert "formatCountFr" in js
    assert "liveViability(" in js
    assert "bergag_radar_opp_last_v2" in js
    assert "Mois record" in js
    assert "Pic moyen" not in js
    assert "Sweet Spot" not in js

    # M10: light theme sticky bar & tabular numbers styling present in app.css
    assert ".radar-num" in css
    assert "radar-sticky-bar" in css

    # Bubble chart must NEVER place <template x-for> inside <svg> (HTML5 foreign-content strips .content)
    import re
    for svg_body in re.findall(r"<svg\b[^>]*>(.*?)</svg>", html, re.S):
        assert not re.search(r"<template\s+x-for=", svg_body), (
            "Alpine <template x-for> inside <svg> breaks rendering in HTML5 browsers!"
        )


def test_compiled_profile_matcher_matches_lexical_matcher_exact_parity():
    from src.engine.radar_opportunities import _compile_profile_matcher, _profile_matches_award

    prof = _sample_profile()
    fast_fn = _compile_profile_matcher(prof)
    cases = [
        {"title_raw": "Développement application web et base de données", "prestation_type": "services", "amount_ttc": 120000.0, "region": "Rabat-Salé-Kénitra"},
        {"title_raw": "Fourniture de logiciels avec sauvegarde et restauration des données", "prestation_type": None, "amount_ttc": 90000.0, "region": "Rabat-Salé-Kénitra"},
        {"title_raw": "Prestations de gardiennage et sécurité", "prestation_type": None, "amount_ttc": 90000.0, "region": "Rabat-Salé-Kénitra"},
        {"title_raw": "Prestation de restauration collective traiteur", "prestation_type": None, "amount_ttc": 90000.0, "region": "Rabat-Salé-Kénitra"},
        {"title_raw": "", "prestation_type": None, "amount_ttc": 50000.0, "region": None},
    ]
    for aw in cases:
        assert fast_fn(aw) == _profile_matches_award(aw, prof), f"Mismatch for {aw}"


def test_segment_level_granularity_in_scope_trap_and_cta_filters():
    """Verify level='segment' breaks profile scope into Annexe 4 segments & prioritizes in-scope traps."""
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    prof = _sample_profile()
    records = []
    # In-scope Priority segment: software / licences (low devis, distributed buyers)
    for i in range(45):
        records.append(
            _make_award(
                i,
                sector="software_data",
                title="Acquisition de licences logiciel et progiciel de gestion",
                category="Fournitures",
                amount=180000.0,
                devis=3,
                buyer=f"Ministère {i % 15}",
                buyer_city="Rabat",
                winner=f"DEV CORP {i % 12}",
                days_ago=(i % 300) + 1,
                anchor=now,
            )
        )
    # In-scope Saturated Trap segment: maintenance portail/logiciel with negative bid ROI (small ticket + high devis)
    for i in range(55):
        records.append(
            _make_award(
                500 + i,
                sector="software_data",
                title="Entretien et maintenance portail web et logiciel applicatif",
                category="Services",
                amount=12000.0,
                devis=30,
                buyer="Office Captif National",
                buyer_city="Casablanca",
                winner="MONOPOLE IT",
                days_ago=(i % 300) + 1,
                anchor=now,
            )
        )
    # Out-of-scope BTP segment (should be filtered out under scope='profile', never shown as generic trap)
    for i in range(60):
        records.append(
            _make_award(
                1000 + i,
                sector="btp_construction",
                title="Travaux voirie route bitume assainissement",
                category="Travaux",
                amount=400000.0,
                devis=20,
                buyer="Commune BTP",
                buyer_city="Tanger",
                winner="ROUTE SARL",
                days_ago=(i % 300) + 1,
                anchor=now,
            )
        )

    res = evaluate_opportunities_from_records(
        records,
        profile=prof,
        source_type="bdc",
        window_months=12,
        level="segment",
        scope="profile",
        active_offers_by_niche={"annexe4_fourn_it_logiciels": 16, "annexe4_serv_entretien_it": 8},
        now_utc=now,
    )
    assert res["meta"]["level"] == "segment"
    niche_ids = [n["id"] for n in res["niches"]]
    assert "annexe4_fourn_it_logiciels" in niche_ids
    assert "annexe4_serv_entretien_it" in niche_ids
    assert "annexe4_trav_vrd_eau_genie_civil" not in niche_ids

    kinds = {b["kind"]: b for b in res["brief"]}
    assert kinds["priority"]["title"] == "Segment prioritaire"
    assert kinds["priority"]["niche_id"] == "annexe4_fourn_it_logiciels"
    assert kinds["priority"]["cta"]["label"] == "Voir les 16 offres actives"
    assert kinds["priority"]["cta"]["target"] == "/offres/bdc/segment/logiciels-progiciels"
    assert "?" not in kinds["priority"]["cta"]["target"]

    assert "trap" in kinds
    assert kinds["trap"]["title"] == "Segment saturé (Piège)"
    assert kinds["trap"]["niche_id"] == "annexe4_serv_entretien_it"
    assert "faible compatibilité profil" not in kinds["trap"]["text"]


def test_feed_filters_segment_region_and_url_deep_link():
    """Verify _filter_scored_pool supports Annexe 4 segment & normalized region aliases + frontend markers."""
    from src.api.routes.feed import _filter_scored_pool
    from src.api.schemas import TenderFeedItem

    it_soft = TenderFeedItem(
        portal_id=1001,
        source_type="bdc",
        reference="01/2026",
        title="Acquisition de licences logiciel et progiciel de gestion",
        buyer_name="Ministère Numérique",
        execution_location="Oujda",
        normalized_region="Oriental",
        main_category="Fournitures",
        published_at="10/12/2026 10:00",
        deadline_at="28/12/2026 12:00",
        status="active",
        match_score=82.0,
        decision_verdict="GO",
        line_item_count=3,
        portal_url="https://example.com/1001",
    )
    it_btp = TenderFeedItem(
        portal_id=1002,
        source_type="bdc",
        reference="02/2026",
        title="Travaux d'aménagement et peinture bâtiment administratif",
        buyer_name="Commune Rabat",
        execution_location="Rabat",
        normalized_region="Rabat-Salé-Kénitra",
        main_category="Travaux",
        published_at="10/12/2026 10:00",
        deadline_at="28/12/2026 12:00",
        status="active",
        match_score=30.0,
        decision_verdict="CONSIDER",
        line_item_count=5,
        portal_url="https://example.com/1002",
    )

    seg_out = _filter_scored_pool(
        [it_soft, it_btp],
        region="all",
        category="all",
        urgency="all",
        status_filter="open",
        exclude_closed=True,
        segment="annexe4_fourn_it_logiciels",
    )
    assert [x.portal_id for x in seg_out] == [1001]

    reg_out = _filter_scored_pool(
        [it_soft, it_btp],
        region="Oriental",
        category="all",
        urgency="all",
        status_filter="open",
        exclude_closed=True,
    )
    assert [x.portal_id for x in reg_out] == [1001]

    from pathlib import Path
    root_dir = Path(__file__).resolve().parents[1]
    feed_js = (root_dir / "src/api/static/js/pages/feed.js").read_text(encoding="utf-8")
    assert "applyUrlFilterParams(" in feed_js
    assert "_parseCleanOffersPath(" in feed_js
    assert "selectedSegment" in feed_js
    assert "&segment=" in feed_js
    index_html = (root_dir / "src/api/templates/index.html").read_text(encoding="utf-8")
    assert "/static/js/pages/feed.js?v=" in index_html


def test_prepared_award_records_exact_parity_across_levels_and_windows():
    """Verify prepared 48m award caching produces identical results to raw evaluate_opportunities_from_records."""
    from src.engine.radar_opportunities import prepare_award_records_for_opportunities

    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    prof = _sample_profile()
    raw_records = [
        _make_award(
            i,
            sector="software_data" if i % 2 == 0 else "btp_construction",
            title="Acquisition de licences logiciel et progiciel" if i % 2 == 0 else "Travaux de réfection voirie",
            category="Fournitures" if i % 2 == 0 else "Travaux",
            amount=150000.0 if i % 2 == 0 else 320000.0,
            devis=4 if i % 2 == 0 else 9,
            buyer=f"Organisme {i % 10}",
            buyer_city="Rabat" if i % 2 == 0 else "Casablanca",
            winner=f"SOCIETE {i % 8}",
            days_ago=(i * 11) % 700 + 1,
            anchor=now,
        )
        for i in range(60)
    ]
    prepared = prepare_award_records_for_opportunities(raw_records, source_type="bdc")

    for lvl in ("segment", "sector", "region"):
        for win in (6, 12, 24):
            res_raw = evaluate_opportunities_from_records(
                raw_records,
                profile=prof,
                source_type="bdc",
                window_months=win,
                level=lvl,
                scope="all",
                now_utc=now,
            )
            res_prep = evaluate_opportunities_from_records(
                prepared,
                profile=prof,
                source_type="bdc",
                window_months=win,
                level=lvl,
                scope="all",
                now_utc=now,
            )
            assert [(n["id"], n["kpis"]["n"], n["kpis"]["v"], n["score"]) for n in res_prep["niches"]] == [
                (n["id"], n["kpis"]["n"], n["kpis"]["v"], n["score"]) for n in res_raw["niches"]
            ]
            assert res_prep["meta"]["total_awards_window"] == res_raw["meta"]["total_awards_window"]


def test_radar_opportunities_shared_dataset_and_active_cache_plus_progress_ui():
    """Verify shared 48m dataset & active-offers caching plus compact step progress UI & abort guard."""
    import asyncio
    from pathlib import Path
    from unittest.mock import AsyncMock, MagicMock, patch
    from src.engine import radar_opportunities as engine_mod
    from src.api.routes import radar_opportunities as route_mod

    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    sample_raw = [
        _make_award(
            i,
            sector="software_data",
            title="Acquisition de licences logiciel de gestion",
            category="Fournitures",
            amount=120000.0,
            devis=4,
            buyer=f"Ministère {i % 6}",
            buyer_city="Rabat",
            winner=f"DEV {i % 5}",
            days_ago=(i * 7) % 300 + 1,
            anchor=now,
        )
        for i in range(30)
    ]

    async def _run():
        engine_mod.clear_radar_opportunities_process_cache()
        route_mod.clear_radar_opportunities_route_cache()

        fetch_mock = AsyncMock(return_value=sample_raw)
        with patch.object(engine_mod, "_fetch_award_rows_for_opportunities", fetch_mock):
            res_seg = await engine_mod.get_radar_opportunities(
                MagicMock(),
                profile=None,
                source_type="bdc",
                window_months=12,
                level="segment",
                scope="all",
                use_process_cache=True,
            )
            res_sec = await engine_mod.get_radar_opportunities(
                MagicMock(),
                profile=None,
                source_type="bdc",
                window_months=12,
                level="sector",
                scope="all",
                use_process_cache=True,
            )
            res_reg = await engine_mod.get_radar_opportunities(
                MagicMock(),
                profile=None,
                source_type="bdc",
                window_months=6,
                level="region",
                scope="all",
                use_process_cache=True,
            )
        assert fetch_mock.await_count == 1, "Shared 48m dataset cache must prevent repeated SQL queries across level/window switches!"
        assert res_seg["meta"]["level"] == "segment"
        assert res_sec["meta"]["level"] == "sector"
        assert res_reg["meta"]["level"] == "region"

        # Active offers snapshot cache must deduplicate repeated calls for same (source_type, level)
        fake_row = ("Acquisition de licences logiciel", "Fournitures", "Fourniture", "Rabat-Salé-Kénitra", "Rabat", "Rabat")
        fake_res = MagicMock()
        fake_res.all.return_value = [fake_row, fake_row]
        fake_session = AsyncMock()
        fake_session.execute = AsyncMock(return_value=fake_res)

        t1, m1 = await route_mod._count_active_offers_snapshot(fake_session, "bdc", "segment", use_cache=True)
        t2, m2 = await route_mod._count_active_offers_snapshot(fake_session, "bdc", "segment", use_cache=True)
        assert fake_session.execute.await_count == 1
        assert t1 == t2 == 2 and m1 == m2
        route_mod.clear_radar_opportunities_route_cache()
        engine_mod.clear_radar_opportunities_process_cache()

    asyncio.run(_run())

    root_dir = Path(__file__).resolve().parents[1]
    html = (root_dir / "src/api/templates/pages/radar.html").read_text(encoding="utf-8")
    js = (root_dir / "src/api/static/js/pages/radar.js").read_text(encoding="utf-8")

    # Compact step-by-step indicator & non-blocking interactive cards while loading
    assert 'x-show="oppProgress.active"' in html
    assert 'x-text="oppProgress.stepText"' in html
    assert 'x-text="oppProgress.label"' in html
    assert "opacity-55 pointer-events-none" not in html
    assert "oppRefreshingBg" in html
    assert "setOppGranularity('segment')" in html
    assert "setOppGranularity('sector')" in html
    assert "setOppGranularity('region')" in html
    assert "toggleOppScope()" in html
    # Sticky BDC/AO buttons should not invoke fetchOpportunities twice
    assert "setContractScope('bdc'); fetchOpportunities()" not in html
    assert "setContractScope('ao'); fetchOpportunities()" not in html

    # AbortController, sequence guard, and multi-step progress in JS
    assert "_oppAbortCtrl" in js
    assert "_oppRequestSeq" in js
    assert "_oppCache" in js
    assert "new AbortController()" in js
    assert "e.name === 'AbortError'" in js
    assert "Étape 1/3" in js and "Étape 2/3" in js and "Étape 3/3" in js
    assert "/static/js/pages/radar.js?v=20261219a" in html
    assert "art91InfoOpen" in html
    assert "selectedNiche.verdict_reason" in html


def test_calibrated_verdicts_across_profiles_and_levels():
    """Verify À éviter is reserved for toxic/weak markets while domain-aligned & healthy niches map to Explorer/Prioriser."""
    from src.profiles.loader import load_profile

    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    records = []
    specs = [
        ("annexe4_fourn_it_logiciels", "Fourniture de licences logiciels bureautiques et sécurité", "Fournitures", 85000, 7, "Rabat", 45),
        ("annexe4_fourn_bureau_papeterie", "Achat de fournitures de bureau et ramettes papier", "Fournitures", 24000, 24, "Fès", 120),
        ("annexe4_serv_etudes_conseil_formation", "Prestation d'étude technique conseil et formation", "Services", 120000, 6, "Rabat", 55),
        ("annexe4_fourn_equipements_techniques_industriels", "Fourniture de matériel hydraulique et pompes", "Fournitures", 190000, 5, "Casablanca", 45),
        ("annexe4_trav_vrd_eau_genie_civil", "Travaux de voirie réseaux assainissement et génie civil", "Travaux", 280000, 14, "Tanger", 80),
    ]
    idx = 0
    for seg, title, cat, amt, dev, city, count in specs:
        for i in range(count):
            idx += 1
            records.append({
                "id": f"cal-{idx}",
                "source_type": "bdc",
                "compound_ref_key": f"cal-{idx}:ref:2026",
                "buyer_name_raw": f"Organisme {city} {i % 12}",
                "title_raw": title,
                "prestation_type": cat,
                "category": cat,
                "winner_name": f"STE {idx % 16}",
                "amount_ttc": Decimal(str(amt * (0.85 + (i % 4) * 0.1))),
                "devis_received_count": dev + (i % 3) - 1,
                "status": "Attribué",
                "published_at": now - timedelta(days=(i * 7) % 340 + 1),
                "buyer_city": city,
                "legal_nature_code": seg,
            })

    sw_prof = load_profile("software_data")
    res_sw = evaluate_opportunities_from_records(
        records,
        profile=sw_prof,
        source_type="bdc",
        window_months=12,
        level="segment",
        scope="all",
        now_utc=now,
    )
    by_id = {n["id"]: n for n in res_sw["niches"]}
    # Core software segment aligned via prestation_types must NOT be stamped "À éviter"
    assert by_id["annexe4_fourn_it_logiciels"]["verdict"] in ("Explorer", "Prioriser")
    assert by_id["annexe4_fourn_it_logiciels"]["verdict_alignment"] == "core"
    assert by_id["annexe4_fourn_it_logiciels"]["verdict_reason"]
    # Overcrowded low-ticket paper segment (24k / 24 devis) MUST remain "À éviter"
    assert by_id["annexe4_fourn_bureau_papeterie"]["verdict"] == "À éviter"
    # Healthy open out-of-profile high-margin market (hydraulique/pompes) -> diversification ("Explorer"/"Surveiller"), not "À éviter"
    assert by_id["annexe4_fourn_equipements_techniques_industriels"]["verdict"] in ("Explorer", "Surveiller")

    # Region level for specialized profile must not condemn non-dominant healthy regions solely on total market share
    res_reg = evaluate_opportunities_from_records(
        records,
        profile=load_profile("etudes_conseil"),
        source_type="bdc",
        window_months=12,
        level="region",
        scope="all",
        now_utc=now,
    )
    non_avoid_regions = [n for n in res_reg["niches"] if n["verdict"] in ("Prioriser", "Explorer", "Surveiller")]
    assert len(non_avoid_regions) >= 2


def test_radar_glance_profile_scope_and_lazy_tab_prioritization():
    """Verify /opportunities/glance forwards scope/profile filtering and radar.js enforces strict active-tab lazy init."""
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from fastapi.testclient import TestClient
    from src.api.auth import User, get_current_user
    from src.api.main import app
    from src.database.session import get_db_session

    it_stat = SimpleNamespace(
        niche_id="annexe4_fourn_it_hardware_reseau",
        niche_label="Matériel informatique, logiciels et pièces de rechange",
        n_awards=120,
        v_mad=3_500_000.0,
        p25_mad=15_000.0,
        p50_mad=32_000.0,
        p75_mad=75_000.0,
        q50=6.0,
        q_mean=6.5,
        growth_v=0.12,
        growth_n=0.08,
        momentum=0.04,
        hhi=980.0,
        cr3=0.31,
        cr10=0.61,
        n_winners=40,
        captive_share=0.08,
        active_buyers=35,
        repeat_buyer_rate=0.22,
        top10_buyer_share=0.41,
        regularity=0.71,
        timing_state="Normal",
        payload_json={"monthly": [], "histogram": [], "top_buyers": [], "top_winners": [], "regions": []},
    )
    food_stat = SimpleNamespace(
        niche_id="annexe4_fourn_alimentation_restauration",
        niche_label="Denrées alimentaires et restauration",
        n_awards=180,
        v_mad=5_200_000.0,
        p25_mad=18_000.0,
        p50_mad=45_000.0,
        p75_mad=95_000.0,
        q50=7.0,
        q_mean=7.2,
        growth_v=0.05,
        growth_n=0.04,
        momentum=0.01,
        hhi=750.0,
        cr3=0.28,
        cr10=0.55,
        n_winners=55,
        captive_share=0.05,
        active_buyers=48,
        repeat_buyer_rate=0.30,
        top10_buyer_share=0.38,
        regularity=0.75,
        timing_state="Normal",
        payload_json={"monthly": [], "histogram": [], "top_buyers": [], "top_winners": [], "regions": []},
    )

    async def _override_db():
        mock_sess = AsyncMock()
        res_rows = MagicMock()
        res_rows.scalars.return_value.all.return_value = [food_stat, it_stat]
        res_empty = MagicMock()
        res_empty.all.return_value = []
        mock_sess.execute = AsyncMock(side_effect=[res_rows, res_empty])
        yield mock_sess

    def _override_user():
        return User(
            id="u-glance-scope",
            username="glance@test.ma",
            full_name="Glance Test",
            title="Admin",
            role="admin",
            avatar_color="#10b981",
            permissions=["radar:view_all"],
            email="glance@test.ma",
        )

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    try:
        client = TestClient(app)
        res = client.get("/api/radar/opportunities/glance?type=bdc&window=12&level=segment&scope=profile&profile_id=it_hardware")
        assert res.status_code == 200, res.text
        assert res.headers.get("X-Bergag-Radar-Epoch")
        body = res.json()
        assert body["meta"]["scope"] == "profile"
        assert body["meta"]["profile_id"] == "it_hardware"
        assert body["meta"].get("radar_epoch")
        assert len(body["niches"]) == 1
        assert body["niches"][0]["id"] == "annexe4_fourn_it_hardware_reseau"
        assert body["niches"][0]["verdict_alignment"] == "core"
    finally:
        app.dependency_overrides.clear()

    root = Path(__file__).resolve().parents[1]
    radar_js = (root / "src/api/static/js/pages/radar.js").read_text(encoding="utf-8")
    radar_html = (root / "src/api/templates/pages/radar.html").read_text(encoding="utf-8")
    pwa_js = (root / "src/api/static/js/core/pwa.js").read_text(encoding="utf-8")
    sw_js = (root / "src/api/static/sw.js").read_text(encoding="utf-8")
    base_html = (root / "src/api/templates/layouts/base.html").read_text(encoding="utf-8")

    # Lazy tab & active loading coordination
    assert "_beginActiveRadarLoad()" in radar_js
    assert "_scheduleSecondaryTabWarm()" in radar_js
    assert "activeTabOnly: this.mobileTab" in radar_js
    assert "scope: this.oppFilters.scope || 'profile'" in radar_js
    assert "__BERGAG_RADAR_ACTIVE_LOADING__" in radar_js and "__BERGAG_RADAR_ACTIVE_LOADING__" in pwa_js
    assert "/static/js/core/pwa.js?v=20261219a" in base_html

    # Zero-flash warm cache, 350ms cold delay, glance-safe step timer, and filter-switch glance
    assert "Prêt instantanément" not in radar_js
    assert "_oppShowDelayTimer" in radar_js
    assert "if (this.oppGlanceMode)" in radar_js
    assert "this._oppDisplayedKey !== cacheKey" in radar_js
    assert "loadMoreOppNiches()" in radar_js and "loadMoreOppNiches()" in radar_html

    # Non-blocking interactive UI & below-the-fold content-visibility
    assert "oppLoading ? 'opacity-55 pointer-events-none" not in radar_html
    assert "oppLoading ? 'opacity-60 pointer-events-none" not in radar_html
    assert "oppProgress.active && !oppGlanceMode && oppAllNiches().length === 0" in radar_html
    assert "content-visibility: auto" in radar_html

    # Cross-page SW persistence & CacheStorage
    assert "SW_CACHE_VERSION = 'bergag-pwa-v33'" in sw_js
    assert "RADAR_DATA_CACHE = 'bergag-radar-data-v1'" in sw_js
    assert "inflightRadarJobs" in sw_js
    assert "BERGAG_RADAR_FETCH" in sw_js and "BERGAG_RADAR_FETCH" in pwa_js
    assert "BERGAG_RADAR_STATUS" in sw_js and "BERGAG_RADAR_STATUS" in pwa_js
    assert "bergag-radar-sync" in sw_js and "bergag-radar-sync" in pwa_js and "bergag-radar-sync" in radar_js
    assert "requestRadarOpportunities(" in pwa_js and "requestRadarOpportunities(" in radar_js
    assert "queryRadarJobStatus(" in pwa_js and "queryRadarJobStatus(" in radar_js
