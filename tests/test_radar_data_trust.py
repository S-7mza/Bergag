"""Radar data-trust tests: single sector definition, canonical company keys, honest aggregates."""
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.engine.award_enrichment import compute_award_enrichment, enrich_award
from src.engine.competitor_radar import (
    CompetitorRadar,
    UNCLASSIFIED_SECTOR_SLUG,
    build_nature_filter_expr,
    classify_award_nature,
    classify_award_sector,
    get_radar_sector_catalog,
    sector_catalog_version,
)
from src.ingestion.utils import company_group_key, normalize_company_key
from src.models.tender import Award


def test_company_group_key_merges_spelling_variants():
    assert company_group_key("OMNI DATA SARL") == company_group_key("STE OMNIDATA SA") == "omnidata"
    assert company_group_key("EL AMRANI") == company_group_key("Ets. ElAmrani")
    assert normalize_company_key("ATLAS INFORMATIQUE S.A.R.L") == "atlas informatique"
    # existing contract preserved
    assert normalize_company_key("STE TERA.MA SARL") == "tera ma"
    # genuinely different companies must stay apart
    assert company_group_key("OMNIDATA MAROC") != company_group_key("OMNIDATA")


def test_classify_award_sector_returns_single_slug_with_confidence():
    res = classify_award_sector("Acquisition de matériel informatique : ordinateurs portables et switches réseau")
    slugs = {s["slug"] for s in get_radar_sector_catalog()}
    assert res["slug"] in slugs
    assert res["label"] == classify_award_nature("Acquisition de matériel informatique : ordinateurs portables et switches réseau")
    assert 0.0 < res["confidence"] <= 1.0

    nothing = classify_award_sector("zzz qqq xxx")
    assert nothing["slug"] == UNCLASSIFIED_SECTOR_SLUG
    assert nothing["confidence"] == 0.0
    assert classify_award_sector(None)["slug"] == UNCLASSIFIED_SECTOR_SLUG


def test_compute_award_enrichment_and_named_winner_rules():
    vals = compute_award_enrichment("Fourniture de serveurs et ordinateurs", "STE OMNI DATA SARL")
    assert vals["winner_key"] == "omnidata"
    assert vals["sector_version"] == sector_catalog_version()
    assert vals["sector_slug"] != UNCLASSIFIED_SECTOR_SLUG

    placeholder = compute_award_enrichment("x", "Attribué (Voir Avis AO)")
    assert placeholder["winner_key"] is None

    aw = Award(
        compound_ref_key="K:1", reference="1/2026", buyer_name_raw="B", title_raw="Achat de caméras de vidéosurveillance",
        winner_name="SECU PRO SARL", amount_ttc=Decimal("1000"), status="Attribué",
        published_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    enrich_award(aw)
    assert aw.winner_key == "secupro"
    assert aw.sector_slug and aw.sector_version == sector_catalog_version()


def test_nature_filter_uses_persisted_slug_with_legacy_fallback():
    sec = next(s for s in get_radar_sector_catalog() if "Software" in s["label"])
    expr = build_nature_filter_expr(sec["label"])
    sql = str(expr.compile()).lower()
    assert "sector_slug" in sql
    assert "is null" in sql  # legacy fallback only for rows not enriched yet
    assert sec["slug"].lower() in [str(v).lower() for v in expr.compile().params.values()]

    unclassified = build_nature_filter_expr("Autre / Divers")
    assert UNCLASSIFIED_SECTOR_SLUG in [str(v) for v in unclassified.compile().params.values()]
    assert build_nature_filter_expr("all") is None


def test_like_wildcards_are_escaped_in_nature_fallback():
    expr = build_nature_filter_expr("100%_custom")
    assert "\\%" in [str(v) for v in expr.compile().params.values()][0]


def test_is_ao_award_expr_is_null_safe_for_unlinked_bdcs():
    from src.engine.competitor_radar import _is_ao_award_expr

    negated_sql = str((~_is_ao_award_expr()).compile()).lower()
    assert "coalesce" in negated_sql


@pytest.mark.asyncio
async def test_top_competitors_merge_spacing_variants():
    def _row(name, wins, amt):
        return MagicMock(
            winner_name=name, total_wins=wins, ao_wins=0, bdc_wins=wins,
            total_awarded_mad=amt, ao_total_mad=0.0, bdc_total_mad=amt,
            avg_contract_mad=amt / wins, total_devis=wins * 3,
        )

    res = MagicMock()
    res.all.return_value = [_row("OMNI DATA SARL", 4, 400000.0), _row("OMNIDATA SA", 6, 500000.0), _row("DISWAY", 2, 100000.0)]
    session = AsyncMock()
    session.execute.return_value = res
    top = await CompetitorRadar(session).get_top_competitors(limit=10)
    names = {t["winner_name"]: t for t in top}
    assert len(top) == 2
    merged = next(t for t in top if t["total_wins"] == 10)
    assert merged["total_awarded_mad"] == 900000.0


@pytest.mark.asyncio
async def test_sector_overview_prefers_persisted_slug_and_averages_priced_only():
    it_sec = next(s for s in get_radar_sector_catalog() if "IT" in s["short_label"] or "Matériel" in s["label"])
    rows = [
        ("Achat sans rapport", Decimal("300000"), "A SARL", "Buyer 1", datetime(2026, 11, 5, tzinfo=timezone.utc), 2, it_sec["slug"]),
        ("Achat sans rapport 2", Decimal("100000"), "B SARL", "Buyer 2", datetime(2026, 11, 6, tzinfo=timezone.utc), 3, it_sec["slug"]),
        ("Achat sans montant", Decimal("0"), "C SARL", "Buyer 3", datetime(2026, 11, 7, tzinfo=timezone.utc), None, it_sec["slug"]),
    ]
    res = MagicMock()
    res.all.return_value = rows
    session = AsyncMock()
    session.execute.return_value = res
    ov = await CompetitorRadar(session).get_sector_market_overview(source_type="bdc")

    assert ov["total_awards"] == 3
    assert ov["priced_awards"] == 2 and ov["unpriced_awards"] == 1
    assert ov["avg_ticket_mad"] == 200000.0  # 400k / 2 priced, not / 3
    assert len(ov["sectors"]) == 1
    sec = ov["sectors"][0]
    assert sec["nature"] == it_sec["label"]  # taken from stored slug, titles are irrelevant
    assert sec["awards_count"] == 3 and sec["priced_count"] == 2
    assert sec["avg_ticket_mad"] == 200000.0


@pytest.mark.asyncio
async def test_ao_sector_overview_retains_placeholder_attributions_without_polluting_winners():
    from src.engine.competitor_radar import AO_PLACEHOLDER_WINNER
    it_sec = next(s for s in get_radar_sector_catalog() if "IT" in s["short_label"] or "Matériel" in s["label"])
    rows = [
        ("Achat serveurs", Decimal("900000"), "NAMED SARL", "Buyer 1", datetime(2026, 11, 5, tzinfo=timezone.utc), None, it_sec["slug"]),
        ("Fourniture PC", Decimal("0"), AO_PLACEHOLDER_WINNER, "Buyer 2", datetime(2026, 6, 5, tzinfo=timezone.utc), None, it_sec["slug"]),
        ("Fourniture réseau", Decimal("0"), AO_PLACEHOLDER_WINNER, "Buyer 3", datetime(2026, 4, 5, tzinfo=timezone.utc), None, it_sec["slug"]),
    ]
    res = MagicMock()
    res.all.return_value = rows
    session = AsyncMock()
    session.execute.return_value = res
    ov = await CompetitorRadar(session).get_sector_market_overview(source_type="ao")

    assert ov["total_awards"] == 3
    assert ov["priced_awards"] == 1
    assert ov["distinct_winners"] == 1  # placeholder excluded from distinct companies
    assert ov["avg_ticket_mad"] == 900000.0


@pytest.mark.asyncio
async def test_data_quality_reports_trust_indicators():
    row = MagicMock(
        total=200, not_enriched=10, unclassified=40, stale=0, priced=180, named=190,
        low_confidence=20, raw_winners=120, canonical_winners=100, bdc_over_cap=3,
    )
    res_main = MagicMock()
    res_main.first.return_value = row
    res_unc = MagicMock()
    res_unc.all.return_value = [MagicMock(title_raw="Fourniture de divers articles", n=12)]
    session = AsyncMock()
    session.execute.side_effect = [res_main, res_unc]

    dq = await CompetitorRadar(session).get_data_quality(source_type="bdc")
    assert dq["total_awards"] == 200
    assert dq["unclassified_pct"] == 20.0
    assert dq["not_enriched_pct"] == 5.0
    assert dq["classified_pct"] == 75.0
    assert dq["priced_pct"] == 90.0
    assert dq["merged_name_variants"] == 20
    assert dq["bdc_over_cap"] == 3
    assert 0 < dq["trust_score"] < 100
    assert any("backfill" in i for i in dq["issues"])
    assert dq["top_unclassified_titles"][0] == {"title": "Fourniture de divers articles", "count": 12}


def test_data_quality_endpoint_and_ui_markers():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.auth import User, get_current_user
    from src.database.session import get_db_session

    class _Fake:
        async def execute(self, stmt):
            r = MagicMock()
            r.first.return_value = MagicMock(
                total=10, not_enriched=0, unclassified=1, stale=0, priced=10, named=10,
                low_confidence=0, raw_winners=5, canonical_winners=5, bdc_over_cap=0,
            )
            r.all.return_value = []
            return r

    user = User(
        id="1", email="a@b.ma", full_name="A", title="Analyst", role="analyst",
        avatar_color="#6366f1", permissions=["view:radar"], is_active=True,
    )
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: _Fake()
    try:
        client = TestClient(app)
        res = client.get("/api/analytics/data-quality?source_type=bdc")
        assert res.status_code == 200
        assert res.json()["total_awards"] == 10
        assert "Fiabilité" in client.get("/radar").text
        assert "/api/analytics/data-quality" in client.get("/static/js/pages/radar.js").text

        dossiers_js = client.get("/static/js/components/radar_dossiers.js").text
        assert "lignes_budgetaires?.[0]" not in dossiers_js
        assert "(0 BDC)" in dossiers_js
        assert "formatOcrBadge()" in dossiers_js
        assert "awaiting_dce" in dossiers_js

        avis_html = client.get("/avis/1").text
        assert "Consulter Étude IA" in avis_html
        assert "⚡ Ré-analyser" in avis_html
        assert "Ingestion DCE" in avis_html
    finally:
        app.dependency_overrides.clear()


def test_ao_spider_references_regex_avoids_boilerplate_and_ai_proposals_updates_it():
    from src.ingestion.ao.spider import AoIngestionSpider
    from src.engine.ai_proposals import extract_ai_proposals

    spider = AoIngestionSpider(MagicMock())
    boilerplate_html = """
    <html><body>
        <div id="ctl0_CONTENU_PAGE_panelObjet">Fourniture de serveurs et switches</div>
        <div>Référence de l'avis : AO-10/2026 · Attestation fiscale et attestation CNSS exigées</div>
    </body></html>
    """
    parsed_clean = spider.parse_ao_detail(boilerplate_html, ref_consultation=1001, org_acronyme="mef")
    assert parsed_clean.get("references_requises") == []

    real_ref_html = """
    <html><body>
        <div id="ctl0_CONTENU_PAGE_panelObjet">Développement plateforme</div>
        <div>Le soumissionnaire doit fournir des attestations de référence similaires.</div>
    </body></html>
    """
    parsed_ref = spider.parse_ao_detail(real_ref_html, ref_consultation=1002, org_acronyme="mef")
    assert "Attestations de référence similaires exigées" in (parsed_ref.get("references_requises") or [])

    ai_summary = """
## 1. Synthèse
Pas d'attestation de référence exigée dans le RC.
```json
{"verdict":"GO","priority_tier":"P1","opportunity_score":80,"technical_fit_x":80,"commercial_value_y":80,"win_probability_z":80,"why_reasons":["X: OK"],"bid_strategy":"GO","system_updates":{"references_requises":[]}}
```
"""
    props = extract_ai_proposals(
        summary=ai_summary,
        current_pricing={},
        current_study={},
        current_tender={"references_requises": ["Attestations de référence similaires exigées"]},
    )
    assert props["references_requises"]["available"] is True
    assert props["references_requises"]["changed"] is True
    assert props["references_requises"]["proposed"] == []


def test_ai_brief_image_upload_and_rich_paste_markers():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.auth import User, get_current_user

    user = User(
        id="1", email="a@b.ma", full_name="A", title="Analyst", role="analyst",
        avatar_color="#6366f1", permissions=["view:radar"], is_active=True,
    )
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        client = TestClient(app)
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
        up = client.post(
            "/api/tenders/999001/ai-brief/image",
            files={"file": ("shot.png", png_bytes, "image/png")},
        )
        assert up.status_code == 200
        url = up.json()["url"]
        assert url.startswith("/api/tenders/999001/ai-brief/image/")
        got = client.get(url)
        assert got.status_code == 200
        assert got.content == png_bytes

        md_js = client.get("/static/js/core/markdown.js").text
        assert "htmlToMarkdown" in md_js
        assert "sanitizeImageUrl" in md_js

        dossiers_js = client.get("/static/js/components/radar_dossiers.js").text
        assert "handleRichBriefPaste" in dossiers_js
        assert "briefPreviewMode" in client.get("/avis/1").text
    finally:
        app.dependency_overrides.clear()


def test_ai_proposals_itemized_external_charges_sum_and_prompt_markers():
    from src.engine.ai_proposals import extract_ai_proposals
    from src.api.routes.ao_brief import build_ao_ai_prompt
    from src.models.tender import Tender
    from datetime import datetime, timezone

    t = Tender(
        portal_id=12345,
        reference="AO-12/2026",
        title="Fourniture serveurs",
        status="Ouvert",
        published_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    prompt = build_ao_ai_prompt(tender=t, ao_detail=None, buyer_name="Buyer Test", radar_awards=[], dce_bundle={})
    assert "TOTAL CHARGES EXTERNES (HT)" in prompt
    assert "external_charges" in prompt

    summary = """
```json
{"verdict":"GO","priority_tier":"P1","opportunity_score":80,"technical_fit_x":80,"commercial_value_y":80,"win_probability_z":80,"why_reasons":["X: OK"],"bid_strategy":"GO","system_updates":{"external_charges":[{"category":"transport","label":"Transport & Livraison","amount_ht":2500,"rationale":"Camion Rabat-Oujda"},{"category":"sav","label":"Garantie & SAV","amount_ht":3000,"rationale":"Support 24 mois"},{"category":"finance","label":"Cautions & BFR","amount_ht":1500,"rationale":"Retenue 7%"}],"logistics_ht":0}}
```
"""
    props = extract_ai_proposals(summary=summary, current_pricing={"logistics_cost_mad": 1500.0}, current_study={}, current_tender={})
    assert props["logistics"]["available"] is True
    assert props["logistics"]["proposed_mad"] == 7000.0
    assert len(props["logistics"]["external_charges"]) == 3
    assert props["logistics"]["external_charges"][0]["label"] == "Transport & Livraison"


def test_line_cost_breakdown_prompt_parse_and_ui():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.auth import User, get_current_user
    from src.api.routes.ao_brief import build_bdc_ai_prompt
    from src.engine.ai_proposals import extract_ai_proposals
    from src.engine.cost_estimator import CostEstimator
    from src.models.tender import Tender
    from datetime import datetime, timezone

    t = Tender(
        portal_id=425681,
        reference="BDC-62/2026",
        title="Morcellement et mise en concordance de terrain",
        status="Ouvert",
        published_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    prompt = build_bdc_ai_prompt(tender=t, buyer_name="Commune Test", radar_awards=[], similarity_data={}, dce_bundle={})
    assert "line_breakdown" in prompt

    summary = """
```json
{"verdict":"GO","priority_tier":"P1","opportunity_score":80,"technical_fit_x":80,"commercial_value_y":80,"win_probability_z":80,"why_reasons":["X: OK"],"bid_strategy":"GO","system_updates":{"line_costs_ht":{"1":15400},"line_breakdown":{"1":[{"component":"Ingénieur Géomètre Topographe","kind":"main_oeuvre","amount_ht":9000,"basis":"6 j × 1 500 DH/j","rationale":"Levé, bornage et dossier Rokhas"},{"component":"Dépôt Rokhas & Cadastre","kind":"frais_administratifs","amount_ht":4400,"basis":"Forfait dossier","rationale":"Frais de dépôt et suivi"},{"component":"Tirages & Clé USB","kind":"reproduction","amount_ht":2000,"basis":"10 ex + 3 tirages","rationale":"DWG/DXF/PDF"}]}}}
```
"""
    current_pricing = {
        "line_estimates": [
            {"key": "1", "item_order": 1, "designation": "Morcellement Z62", "unit": "F", "quantity": 1, "unit_cost_ht": 480.0}
        ]
    }
    props = extract_ai_proposals(summary=summary, current_pricing=current_pricing, current_study={}, current_tender={})
    rows = props["line_costs"]["rows"]
    assert len(rows) == 1
    assert rows[0]["proposed_unit_ht"] == 15400.0
    assert len(rows[0]["breakdown"]) == 3
    assert rows[0]["breakdown"][0]["kind"] == "main_oeuvre"
    assert rows[0]["breakdown_total_ht"] == 15400.0

    from types import SimpleNamespace
    est = CostEstimator.estimate_tender(
        portal_id=425681,
        source_type="BDC",
        title="Morcellement Z62",
        line_items=[
            SimpleNamespace(item_order=1, designation="Morcellement Z62", technical_specs="", unit="F", quantity=1.0)
        ],
        saved_override={
            "line_costs_ht": {"1": 15400.0},
            "line_breakdowns": {"1": rows[0]["breakdown"]},
        },
    )
    assert est["line_estimates"][0]["unit_cost_ht"] == 15400.0
    assert len(est["line_estimates"][0]["breakdown"]) == 3

    user = User(
        id="1", email="a@b.ma", full_name="A", title="Analyst", role="analyst",
        avatar_color="#6366f1", permissions=["view:radar"], is_active=True,
    )
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        client = TestClient(app)
        html = client.get("/avis/1").text
        assert "Détail du prix" in html
        assert "lineBreakdown(ln)" in html
    finally:
        app.dependency_overrides.clear()


def test_medical_repair_not_hijacked_by_nettoyage_maintenance():
    title = (
        "Réparation en échange standard d’optique Panoview plus HD au profit de la "
        "polyclinique CNSS DERB GHALLEF."
    )
    res = classify_award_sector(title)
    assert res["slug"] == "medical_pharma"
    assert res["label"] == "Médical & Pharmacie"

    generic_rep = classify_award_sector("Réparation d'un appareil spécifique non listé")
    assert generic_rep["slug"] != "nettoyage_gardiennage"


@pytest.mark.asyncio
async def test_buyer_dossier_returns_360_analytics_and_insights():
    from src.engine.buyer_radar import BuyerRadar

    now = datetime.now(timezone.utc)
    a1 = Award(
        compound_ref_key="B:1:2026", reference="01/2026", buyer_name_raw="CHU TEST",
        title_raw="Fourniture de matériel médical", winner_name="MEDTECH SARL",
        amount_ttc=Decimal("120000"), devis_received_count=2, status="Attribué",
        published_at=now, sector_slug="medical_pharma",
    )
    a2 = Award(
        compound_ref_key="B:2:2026", reference="02/2026", buyer_name_raw="CHU TEST",
        title_raw="Acquisition de réactifs laboratoire", winner_name="LABO PRO SARL",
        amount_ttc=Decimal("240000"), devis_received_count=6, status="Attribué",
        published_at=now, sector_slug="medical_pharma",
    )

    years_res = MagicMock()
    years_res.all.return_value = [MagicMock(yr=now.year)]
    awards_res = MagicMock()
    awards_res.all.return_value = [(a1, "bdc"), (a2, "bdc")]
    other_res = MagicMock()
    other_res.all.return_value = []
    active_cnt_res = MagicMock()
    active_cnt_res.scalar.return_value = 0

    session = AsyncMock()
    session.execute.side_effect = [years_res, awards_res, other_res, active_cnt_res]

    dossier = await BuyerRadar(session).get_buyer_dossier("CHU TEST", year=0)
    assert dossier["found"] is True
    assert dossier["price_corridor"]["sample_size"] == 2
    assert dossier["price_corridor"]["median_mad"] == 180000.0
    assert any(b["count"] > 0 for b in dossier["ticket_distribution"])
    assert dossier["monthly_trend"]["wins_90d"] == 2
    assert dossier["monthly_trend"]["mad_90d"] == 360000.0
    assert dossier["monthly_trend"]["peak_label"] is not None
    assert any(b["count"] > 0 for b in dossier["devis_price_brackets"])
    assert dossier["price_compression_pct"] == 100.0
    assert len(dossier["before_sales_insights"]) >= 3


@pytest.mark.asyncio
async def test_buyer_dossier_3_modes_bdc_ao_consolidated():
    from types import SimpleNamespace
    from src.engine.buyer_radar import BuyerRadar

    now = datetime.now(timezone.utc)
    bdc1 = Award(
        compound_ref_key="B:10:2026", reference="10/2026", buyer_name_raw="MINISTERE TEST",
        title_raw="Achat matériel informatique", winner_name="IT PRO SARL",
        amount_ttc=Decimal("150000"), devis_received_count=3, status="Attribué",
        published_at=now, sector_slug="it_hardware",
    )
    ao1 = Award(
        compound_ref_key="A:101:2026", reference="AO-101/2026", buyer_name_raw="MINISTERE TEST",
        title_raw="Fourniture serveurs datacenter", winner_name="ENTERPRISE SYS",
        amount_ttc=Decimal("1800000"), tender_id=900101, status="Attribué",
        published_at=now, sector_slug="it_hardware",
    )
    ao2 = Award(
        compound_ref_key="A:102:2026", reference="AO-102/2026", buyer_name_raw="MINISTERE TEST",
        title_raw="Infrastructure réseau campus", winner_name="NETCORP SA",
        amount_ttc=Decimal("4500000"), tender_id=900102, status="Attribué",
        published_at=now, sector_slug="it_hardware",
    )
    ao_details = [
        SimpleNamespace(
            tender_id=900101, estimation_mad=Decimal("2000000"),
            caution_provisoire_mad=Decimal("40000"), procedure_type="AOO",
            attribution_mode="Mieux-disant", lots=[{"num": 1}, {"num": 2}], visite_obligatoire=True,
        ),
        SimpleNamespace(
            tender_id=900102, estimation_mad=Decimal("5000000"),
            caution_provisoire_mad=Decimal("80000"), procedure_type="AOO",
            attribution_mode="Moins-disant", lots=[{"num": 1}], visite_obligatoire=False,
        ),
    ]

    def _make_session():
        years_res = MagicMock()
        years_res.all.return_value = [MagicMock(yr=now.year)]
        awards_res = MagicMock()
        awards_res.all.return_value = [(bdc1, "bdc"), (ao1, "ao"), (ao2, "ao")]
        other_res = MagicMock()
        other_res.all.return_value = []
        active_cnt_res = MagicMock()
        active_cnt_res.scalar.return_value = 0
        ao_meta_res = MagicMock()
        ao_meta_scalars = MagicMock()
        ao_meta_scalars.all.return_value = ao_details
        ao_meta_res.scalars.return_value = ao_meta_scalars
        sess = AsyncMock()
        sess.execute.side_effect = [years_res, awards_res, other_res, active_cnt_res, ao_meta_res]
        return sess

    # 1. AO seuls
    ao_dossier = await BuyerRadar(_make_session()).get_buyer_dossier("MINISTERE TEST", year=0, source_type="ao")
    assert ao_dossier["source_type"] == "ao"
    assert ao_dossier["summary_kpis"]["total_contracts"] == 2
    assert ao_dossier["ao_analytics"]["discount_stats"]["median_discount_pct"] == -10.0
    assert ao_dossier["ao_analytics"]["caution_stats"]["median_caution_mad"] == 60000.0
    assert ao_dossier["ao_analytics"]["multi_lot_count"] == 1
    assert any(b["label"] == "2M–5M DH" and b["count"] == 1 for b in ao_dossier["ticket_distribution"])
    assert ao_dossier["lignes_budgetaires"] == []
    assert any("Décote AO" in i["title"] for i in ao_dossier["before_sales_insights"])

    # 2. BDC seuls
    bdc_dossier = await BuyerRadar(_make_session()).get_buyer_dossier("MINISTERE TEST", year=0, source_type="bdc")
    assert bdc_dossier["source_type"] == "bdc"
    assert bdc_dossier["summary_kpis"]["total_contracts"] == 1
    assert len(bdc_dossier["lignes_budgetaires"]) == 1
    assert any(b["label"] == "150k–300k DH" and b["count"] == 1 for b in bdc_dossier["ticket_distribution"])

    # 3. Consolidated BDC + AO
    all_dossier = await BuyerRadar(_make_session()).get_buyer_dossier("MINISTERE TEST", year=0, source_type="all")
    assert all_dossier["source_type"] == "all"
    assert all_dossier["summary_kpis"]["total_contracts"] == 3
    assert all_dossier["channel_mix"]["ao_count"] == 2
    assert all_dossier["channel_mix"]["bdc_count"] == 1
    assert any("Mix consolidé" in i["title"] for i in all_dossier["before_sales_insights"])


def test_competitor_analytics_3_modes_ao_and_consolidated():
    from src.engine.competitor_radar import _compute_ao_analytics, _compute_company_dashboard_analytics

    now = datetime.now(timezone.utc)
    wins = [
        {
            "source_type": "ao", "amount_ttc": 1700000.0, "estimation_mad": 2000000.0,
            "discount_vs_est_pct": -15.0, "caution_provisoire_mad": 30000.0,
            "procedure_type": "AOO", "attribution_mode": "Mieux-disant", "lots_count": 2,
            "devis_count": None, "_pub_dt": now, "award_year": now.year,
        },
        {
            "source_type": "bdc", "amount_ttc": 120000.0, "estimation_mad": None,
            "discount_vs_est_pct": None, "caution_provisoire_mad": None,
            "procedure_type": None, "attribution_mode": None, "lots_count": 0,
            "devis_count": 4, "_pub_dt": now, "award_year": now.year,
        },
    ]
    ao_wins = [wins[0]]
    ao_an = _compute_ao_analytics(ao_wins)
    assert ao_an["discount_stats"]["median_discount_pct"] == -15.0
    assert ao_an["multi_lot_count"] == 1

    ao_dash = _compute_company_dashboard_analytics(
        wins=ao_wins, raw_dates=[now], total_mad=1700000.0,
        nature_breakdown=[{"nature": "IT", "count": 1, "total_mad": 1700000.0}],
        top_client_buyers_detail=[{"buyer_name": "CHU", "wins_count": 1, "total_mad": 1700000.0}],
        source_type="ao", ao_analytics=ao_an,
    )
    assert any("Profil AO" in i["title"] for i in ao_dash["before_sales_insights"])
    assert any(b["label"] == "500k–2M DH" and b["count"] == 1 for b in ao_dash["ticket_distribution"])

    all_dash = _compute_company_dashboard_analytics(
        wins=wins, raw_dates=[now, now], total_mad=1820000.0,
        nature_breakdown=[{"nature": "IT", "count": 2, "total_mad": 1820000.0}],
        top_client_buyers_detail=[{"buyer_name": "CHU", "wins_count": 2, "total_mad": 1820000.0}],
        source_type="all", ao_analytics=ao_an,
        channel_mix={"ao_count": 1, "bdc_count": 1, "ao_share_pct": 93.4, "bdc_share_pct": 6.6, "ao_bdc_ticket_ratio": 14.2, "shared_channel_buyers": 1},
    )
    assert any("Mix consolidé" in i["title"] for i in all_dash["before_sales_insights"])


def test_ao_unpriced_awards_and_count_vs_value_in_company_360():
    from src.engine.competitor_radar import (
        _compute_ao_analytics,
        _compute_company_dashboard_analytics,
        _summarize_split,
    )

    dt_mar = datetime(2026, 3, 10, tzinfo=timezone.utc)
    dt_nov = datetime(2026, 11, 15, tzinfo=timezone.utc)
    dt_dec = datetime(2026, 12, 2, tzinfo=timezone.utc)
    # 1 priced AO (2M DH in March) + 4 unpriced AOs (0 DH; 3 in Q4, 2 with MO estimation = 600k each)
    ao_wins = [
        {
            "source_type": "ao", "nature": "Software, Web & Data / IA", "buyer": "Ministère A",
            "amount_ttc": 2000000.0, "estimation_mad": 2200000.0, "discount_vs_est_pct": -9.1,
            "caution_provisoire_mad": 40000.0, "procedure_type": "AOO", "attribution_mode": "Mieux-disant",
            "lots_count": 2, "devis_count": None, "_pub_dt": dt_mar, "award_year": 2026,
        },
        {
            "source_type": "ao", "nature": "Software, Web & Data / IA", "buyer": "Ministère B",
            "amount_ttc": 0.0, "estimation_mad": 600000.0, "discount_vs_est_pct": None,
            "caution_provisoire_mad": None, "procedure_type": "AOO", "attribution_mode": "Moins-disant",
            "lots_count": 1, "devis_count": None, "_pub_dt": dt_nov, "award_year": 2026,
        },
        {
            "source_type": "ao", "nature": "Software, Web & Data / IA", "buyer": "Ministère B",
            "amount_ttc": 0.0, "estimation_mad": 600000.0, "discount_vs_est_pct": None,
            "caution_provisoire_mad": None, "procedure_type": "AOO", "attribution_mode": "Moins-disant",
            "lots_count": 1, "devis_count": None, "_pub_dt": dt_nov, "award_year": 2026,
        },
        {
            "source_type": "ao", "nature": "Matériel IT & Réseaux", "buyer": "CHU C",
            "amount_ttc": 0.0, "estimation_mad": None, "discount_vs_est_pct": None,
            "caution_provisoire_mad": None, "procedure_type": "AOO", "attribution_mode": "Moins-disant",
            "lots_count": 1, "devis_count": None, "_pub_dt": dt_dec, "award_year": 2026,
        },
        {
            "source_type": "ao", "nature": "Matériel IT & Réseaux", "buyer": "CHU C",
            "amount_ttc": 0.0, "estimation_mad": None, "discount_vs_est_pct": None,
            "caution_provisoire_mad": None, "procedure_type": "AOO", "attribution_mode": "Moins-disant",
            "lots_count": 1, "devis_count": None, "_pub_dt": dt_mar, "award_year": 2026,
        },
    ]

    ao_split = _summarize_split(ao_wins)
    assert ao_split["count"] == 5
    assert ao_split["priced_count"] == 1
    assert ao_split["unpriced_count"] == 4
    assert ao_split["avg_mad"] == 2000000.0  # averaged over 1 priced AO, never / 5
    assert ao_split["estimated_total_mad"] == 3400000.0

    ao_an = _compute_ao_analytics(ao_wins)
    assert ao_an["unpriced_ao_count"] == 4
    assert ao_an["unpriced_with_est_count"] == 2

    nature_breakdown = [
        {"nature": "Software, Web & Data / IA", "count": 3, "priced_count": 1, "ao_count": 3, "bdc_count": 0, "total_mad": 2000000.0},
        {"nature": "Matériel IT & Réseaux", "count": 2, "priced_count": 0, "ao_count": 2, "bdc_count": 0, "total_mad": 0.0},
    ]
    top_buyers = [
        {"buyer_name": "Ministère B", "wins_count": 2, "priced_count": 0, "ao_count": 2, "bdc_count": 0, "total_mad": 0.0},
        {"buyer_name": "CHU C", "wins_count": 2, "priced_count": 0, "ao_count": 2, "bdc_count": 0, "total_mad": 0.0},
        {"buyer_name": "Ministère A", "wins_count": 1, "priced_count": 1, "ao_count": 1, "bdc_count": 0, "total_mad": 2000000.0},
    ]
    dash = _compute_company_dashboard_analytics(
        wins=ao_wins,
        raw_dates=[w["_pub_dt"] for w in ao_wins],
        total_mad=2000000.0,
        nature_breakdown=nature_breakdown,
        top_client_buyers_detail=top_buyers,
        source_type="ao",
        ao_analytics=ao_an,
    )

    assert dash["default_metric"] == "count"
    assert dash["priced_count"] == 1 and dash["unpriced_count"] == 4
    # Second sector (unpriced) must NOT collapse to 0% share in count-first AO mode
    it_nat = next(n for n in nature_breakdown if n["nature"] == "Matériel IT & Réseaux")
    assert it_nat["share_count_pct"] == 40.0
    assert it_nat["share_pct"] == 40.0
    assert nature_breakdown[0]["avg_mad"] == 2000000.0  # priced-only average

    # Q4 holds 3/5 unpriced contracts (60%)
    assert dash["monthly_trend"]["q4_count_pct"] == 60.0
    assert dash["monthly_trend"]["q4_share_pct"] == 60.0
    # Ticket distribution exposes unpriced bucket cleanly
    unpriced_tb = next(b for b in dash["ticket_distribution"] if b["label"] == "Montant non publié")
    assert unpriced_tb["is_unpriced"] is True
    assert unpriced_tb["count"] == 4
    assert unpriced_tb["share_pct"] == 80.0
    assert unpriced_tb["estimated_mad"] == 1200000.0
    assert any("Couverture prix" in i["title"] for i in dash["before_sales_insights"])


@pytest.mark.asyncio
async def test_buyer_radar_ao_velocity_and_dossier_count_mode():
    from fastapi.testclient import TestClient
    from src.api.auth import User, get_current_user
    from src.api.main import app
    from src.database.session import get_db_session
    from src.engine.buyer_radar import BuyerRadar
    from src.engine.competitor_radar import AO_PLACEHOLDER_WINNER

    # 1) get_buyer_spending_velocity(source_type='ao') returns real AO buyer cards
    agg_res = MagicMock()
    agg_res.all.return_value = [
        MagicMock(
            buyer_name_raw="MINISTERE EQUIPEMENT",
            ao_count=6,
            ao_priced_count=2,
            ao_total_mad=1200000.0,
            ao_estimated_mad=4500000.0,
            named_ao_count=3,
        )
    ]
    detail_res = MagicMock()
    detail_res.all.return_value = [
        ("MINISTERE EQUIPEMENT", "Travaux route régionale", "BUILD MAROC", Decimal("700000"), "btp_travaux"),
        ("MINISTERE EQUIPEMENT", "Réhabilitation ouvrage", "ROAD PRO", Decimal("500000"), "btp_travaux"),
        ("MINISTERE EQUIPEMENT", "Étude voirie urbaine", AO_PLACEHOLDER_WINNER, Decimal("0"), "etudes_conseil"),
    ]
    open_res = MagicMock()
    open_res.all.return_value = [MagicMock(official_name="MINISTERE EQUIPEMENT", open_ao_cnt=2)]

    sess_vel = AsyncMock()
    sess_vel.execute.side_effect = [agg_res, detail_res, open_res, MagicMock(all=MagicMock(return_value=[]))]
    ao_buyers = await BuyerRadar(sess_vel).get_buyer_spending_velocity(source_type="ao", limit=10)
    assert len(ao_buyers) == 1
    assert ao_buyers[0]["source_type"] == "ao"
    assert ao_buyers[0]["ao_count"] == 6
    assert ao_buyers[0]["ao_priced_count"] == 2
    assert ao_buyers[0]["ao_unpriced_count"] == 4
    assert ao_buyers[0]["open_ao_count"] == 2
    assert ao_buyers[0]["unnamed_ao_count"] == 3
    assert ao_buyers[0]["ao_estimated_mad"] == 4500000.0
    assert ao_buyers[0]["top_ligne"]["contracts_count"] == 2

    # 2) Route /api/analytics/buyers?source_type=ao works for analyst role
    app.dependency_overrides[get_current_user] = lambda: User(
        id="u-1", email="analyst@bergag.ma", full_name="Analyst",
        title="BS", role="analyst", avatar_color="#6366f1", permissions=["view:radar"], is_active=True,
    )
    sess_route = AsyncMock()
    sess_route.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=agg_res.all.return_value)),
        MagicMock(all=MagicMock(return_value=detail_res.all.return_value)),
        MagicMock(all=MagicMock(return_value=open_res.all.return_value)),
        MagicMock(all=MagicMock(return_value=[])),
    ]
    app.dependency_overrides[get_db_session] = lambda: sess_route
    try:
        r = TestClient(app).get("/api/analytics/buyers?source_type=ao")
        assert r.status_code == 200
        assert r.json()[0]["source_type"] == "ao"
        assert r.json()[0]["ao_count"] == 6
    finally:
        app.dependency_overrides.clear()

    # 3) Buyer dossier in AO mode handles placeholder winners & unpriced contracts cleanly
    now = datetime(2026, 11, 10, tzinfo=timezone.utc)
    ao_rows = [
        (Award(compound_ref_key="AO:1", reference="AO-1/2026", buyer_name_raw="CHU AO", title_raw="Serveurs", winner_name="IT CORP", amount_ttc=Decimal("0"), tender_id=1000100001, status="Attribué", published_at=now, sector_slug="it_hardware"), "ao"),
        (Award(compound_ref_key="AO:2", reference="AO-2/2026", buyer_name_raw="CHU AO", title_raw="Réseaux", winner_name="IT CORP", amount_ttc=Decimal("1500000"), tender_id=1000100002, status="Attribué", published_at=now, sector_slug="it_hardware"), "ao"),
        (Award(compound_ref_key="AO:3", reference="AO-3/2026", buyer_name_raw="CHU AO", title_raw="Cloud", winner_name=AO_PLACEHOLDER_WINNER, amount_ttc=Decimal("0"), tender_id=1000100003, status="Attribué", published_at=now, sector_slug="software_data"), "ao"),
        (Award(compound_ref_key="AO:4", reference="AO-4/2026", buyer_name_raw="CHU AO", title_raw="ERP", winner_name=AO_PLACEHOLDER_WINNER, amount_ttc=Decimal("0"), tender_id=1000100004, status="Attribué", published_at=now, sector_slug="software_data"), "ao"),
    ]
    sess_dos = AsyncMock()
    sess_dos.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=[MagicMock(yr=2026)])),
        MagicMock(all=MagicMock(return_value=ao_rows)),
        MagicMock(all=MagicMock(return_value=[])),
        MagicMock(scalar=MagicMock(return_value=0)),
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))),
    ]
    dossier = await BuyerRadar(sess_dos).get_buyer_dossier("CHU AO", year=2026, source_type="ao")
    assert dossier["default_metric"] == "count"
    assert dossier["summary_kpis"]["priced_count"] == 1
    assert dossier["summary_kpis"]["unpriced_count"] == 3
    assert dossier["supplier_concentration"]["unnamed_ao_count"] == 2
    assert dossier["supplier_concentration"]["unnamed_ao_pct"] == 50.0
    assert dossier["top_winners"][0]["share_count_pct"] == 50.0  # 2 / 4 AO contracts
    assert any(b["label"] == "Montant non publié" and b["count"] == 3 for b in dossier["ticket_distribution"])


def test_pdf_export_and_radar_count_vs_value_ui_markers():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.engine.pdf_radar import build_radar_entity_pdf_bytes

    zero_mad_ao_profile = {
        "winner_name": "AO COUNT ONLY SA",
        "source_type": "ao",
        "default_metric": "count",
        "total_recorded_wins": 5,
        "priced_wins_count": 0,
        "unpriced_wins_count": 5,
        "total_awarded_mad": 0.0,
        "estimated_total_mad": 1500000.0,
        "avg_amount_mad": 0.0,
        "unique_buyers_count": 2,
        "bdc_summary": {"count": 0},
        "ao_summary": {"count": 5},
        "buyer_concentration": {"top1_share_pct": 60.0, "top3_share_pct": 100.0},
        "ao_analytics": {"discount_stats": {}, "caution_stats": {}, "priced_ratio_pct": 0.0, "procedure_split": [], "multi_lot_count": 0},
        "nature_breakdown": [{"nature": "Software, Web & Data / IA", "count": 5, "share_pct": 100.0, "avg_mad": 0.0}],
        "top_client_buyers_detail": [{"buyer_name": "MINISTERE X", "wins_count": 3, "share_pct": 60.0, "total_mad": 0.0}],
        "recent_wins": [{"awarded_at": "10/11/2026", "reference": "AO-1/2026", "title": "Portail IA", "buyer": "MINISTERE X", "amount_ttc": 0.0, "estimation_mad": 500000.0}],
    }
    pdf_bytes = build_radar_entity_pdf_bytes(
        entity_type="company", entity_name="AO COUNT ONLY SA", profile_data=zero_mad_ao_profile, year=2026,
    )
    assert pdf_bytes.startswith(b"%PDF")

    client = TestClient(app)
    html = client.get("/radar").text
    assert "oppBubbleChartItems" in html
    assert "companyChartMetric" in html
    assert "buyerChartMetric" in html
    assert "companyMonthlyBarHeight(" in html
    assert "buyerMonthlyBarHeight(" in html
    assert "selectedBuyer.unnamed_ao_count" in html

    js = client.get("/static/js/pages/radar.js").text
    assert "Montant non publié" in js
    assert "buyerChartMetric" in js
    assert "companyChartMetric" in js
    assert "marketSectorMetric" in js


@pytest.mark.asyncio
async def test_data_quality_structured_findings_and_amount_status_isolation():
    from src.engine.competitor_radar import CompetitorRadar, summarize_amount_statuses

    # Task 4: estimated-only rows never inflate published totals/averages
    items = [
        {"amount_ttc": 120000.0, "amount_status": "published", "estimation_mad": 130000.0},
        {"amount_ttc": 900000.0, "amount_status": "estimated", "estimation_mad": 900000.0},
        {"amount_ttc": 0.0, "amount_status": "unpublished", "estimation_mad": None},
        {"amount_ttc": None, "estimation_mad": None},
    ]
    amt_summary = summarize_amount_statuses(items)
    assert amt_summary["published_amount_count"] == 1
    assert amt_summary["estimated_amount_count"] == 1
    assert amt_summary["unpublished_amount_count"] == 1
    assert amt_summary["unknown_amount_count"] == 1
    assert amt_summary["total_mad"] == 120000.0
    assert amt_summary["avg_mad"] == 120000.0

    # Task 5: structured findings with neutral wording
    base_row = MagicMock(
        total=100,
        not_enriched=4,
        unclassified=10,
        stale=2,
        priced=80,
        named=90,
        low_confidence=5,
        raw_winners=42,
        canonical_winners=40,
        bdc_over_cap=1,
        missing_required=2,
        negative_amounts=1,
        estimated_only=3,
        future_dated=1,
        classification_conflict=1,
        distinct_refs=97,
    )
    session = AsyncMock()
    session.execute.side_effect = [
        MagicMock(first=MagicMock(return_value=base_row)),
        MagicMock(all=MagicMock(return_value=[("Matériel divers", 6)])),
    ]
    dq = await CompetitorRadar(session).get_data_quality("bdc")
    assert "findings" in dq and "findings_summary" in dq
    codes = {f["rule_code"] for f in dq["findings"]}
    assert {
        "DQ_MISSING_REQUIRED",
        "DQ_NEGATIVE_AMOUNT",
        "DQ_BDC_OVER_CAP",
        "DQ_UNPUBLISHED_AMOUNTS",
        "DQ_FUTURE_DATE",
        "DQ_CLASSIFICATION_CONFLICT",
        "DQ_POSSIBLE_DUPLICATE_REF",
        "DQ_WINNER_VARIANTS",
        "DQ_NOT_ENRICHED",
        "DQ_STALE_CATALOG",
    }.issubset(codes)
    for f in dq["findings"]:
        msg_lower = f["message"].lower()
        assert "fraude" not in msg_lower and "fraud" not in msg_lower
        assert "fractionnement" not in msg_lower
        assert "detected_at" in f and "evidence" in f
    assert dq["findings_summary"]["total"] == len(dq["findings"])
    assert dq["findings_summary"]["high"] == 2


@pytest.mark.asyncio
async def test_top_competitors_main_sector_enrichment_and_filter():
    def _agg_row(name, wins, amt):
        return MagicMock(
            winner_name=name, total_wins=wins, ao_wins=wins, bdc_wins=0,
            total_awarded_mad=amt, ao_total_mad=amt, bdc_total_mad=0.0,
            avg_contract_mad=amt / wins, total_devis=0,
        )

    def _sec_row(gkey, sec_slug, cnt, amt):
        return MagicMock(gkey=gkey, sec_slug=sec_slug, cnt=cnt, amt=amt)

    res_agg = MagicMock()
    res_agg.all.return_value = [
        _agg_row("DISWAY TEST", 4, 650000.0),
        _agg_row("BTP GIANT TEST", 4, 3500000.0),
    ]
    res_sec = MagicMock()
    res_sec.all.return_value = [
        _sec_row("DISWAY TEST", "it_hardware", 3, 600000.0),
        _sec_row("DISWAY TEST", "btp_construction", 1, 50000.0),
        _sec_row("BTP GIANT TEST", "btp_construction", 3, 3000000.0),
        _sec_row("BTP GIANT TEST", "it_hardware", 1, 500000.0),
    ]
    session = AsyncMock()
    session.execute.side_effect = [res_agg, res_sec]

    core = await CompetitorRadar(session).get_top_competitors(
        nature="it_hardware", main_sector_only=True, limit=10
    )
    assert [r["winner_name"] for r in core] == ["DISWAY TEST"]
    assert core[0]["main_sector_slug"] == "it_hardware"
    assert core[0]["main_sector_share_pct"] == 75
    assert core[0]["sectors_count"] == 2


@pytest.mark.asyncio
async def test_buyer_radar_main_sector_enrichment_and_sort():
    from src.engine.buyer_radar import BuyerRadar

    agg_rows = [
        MagicMock(buyer_name_raw="BUYER IT", ao_count=4, ao_priced_count=4, ao_unpriced_count=0, ao_total_mad=800000.0, ao_estimated_mad=0.0, named_count=4),
        MagicMock(buyer_name_raw="BUYER BTP", ao_count=10, ao_priced_count=10, ao_unpriced_count=0, ao_total_mad=5000000.0, ao_estimated_mad=0.0, named_count=10),
    ]
    res_agg = MagicMock()
    res_agg.all.return_value = agg_rows
    res_det = MagicMock()
    res_det.all.return_value = []
    res_open = MagicMock()
    res_open.all.return_value = []
    res_sec = MagicMock()
    res_sec.all.return_value = [
        MagicMock(bkey="BUYER IT", sec_slug="it_hardware", cnt=3, amt=700000.0),
        MagicMock(bkey="BUYER IT", sec_slug="btp_construction", cnt=1, amt=100000.0),
        MagicMock(bkey="BUYER BTP", sec_slug="btp_construction", cnt=9, amt=4800000.0),
        MagicMock(bkey="BUYER BTP", sec_slug="it_hardware", cnt=1, amt=200000.0),
    ]
    res_cnt = MagicMock()
    res_cnt.scalar.return_value = 2
    session = AsyncMock()
    session.execute.side_effect = [res_agg, res_det, res_open, res_sec]

    core = await BuyerRadar(session).get_buyer_spending_velocity(
        source_type="ao",
        nature="it_hardware",
        main_sector_only=True,
        sort_by="wins",
        limit=10,
    )
    assert [r["buyer_name"] for r in core] == ["BUYER IT"]
    assert core[0]["main_sector_slug"] == "it_hardware"
    assert core[0]["main_sector_share_pct"] == 75
    assert core[0]["rank"] == 1


