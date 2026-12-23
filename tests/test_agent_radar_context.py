"""Offline tests for Dual-Context Radar parsing, unified tool auto-defaulting,
new live DB views, and enriched get_offer_summary (#1, #2, #3)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.engine.agent.live_voice import (
    LIVE_VOICE_CORE_TOOLS,
    build_live_voice_system_prompt,
    build_opening_greeting_prompt,
)
from src.engine.agent.radar_context import (
    format_radar_context_for_prompt,
    parse_radar_page_context,
)
from src.engine.agent.tools import INTENT_TOOL_SUBSETS, OfferIdArgs, _tool_get_offer_summary
from src.engine.agent.unified_tools import (
    GetDossierDataArgs,
    QueryRadarDataArgs,
    tool_get_dossier_data,
    tool_query_radar_data,
)


def _mock_ctx(**overrides):
    defaults = {
        "tenant_id": uuid.UUID("00000000-0000-0000-0000-000000000001"),
        "user_id": uuid.UUID("00000000-0000-0000-0000-000000000001"),
        "user_email": "admin@bergag.ma",
        "role": "admin",
        "allowed_profiles": ["*"],
        "active_profile_slug": "software_data",
        "portal_id": None,
        "lot_num": None,
        "session": AsyncMock(),
        "retrieved_source_refs": set(),
        "collected_citations": [],
        "radar_context": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_parse_buyer_radar_url_with_year_and_filters():
    url = (
        "/radar/acheteur/ETABLISSEMENT%20AUTONOME%20DE%20CONTROLE%20ET%20DE%20COORDINATION%20DES%20EXPORTATIONS"
        "?b_year=2023&b_sec=it_hardware&b_mo=6&source_type=bdc"
    )
    ctx = parse_radar_page_context(url)
    assert ctx is not None
    assert ctx["page_kind"] == "radar_buyer"
    assert ctx["entity_name"] == "ETABLISSEMENT AUTONOME DE CONTROLE ET DE COORDINATION DES EXPORTATIONS"
    assert ctx["year"] == 2023
    assert ctx["sector"] == "it_hardware"
    assert ctx["month"] == 6
    assert ctx["source_type"] == "bdc"


def test_parse_competitor_radar_url():
    ctx = parse_radar_page_context("/radar/concurrent/CONFO%20EPI?c_year=2024&c_src=bdc&c_nat=fournitures")
    assert ctx is not None
    assert ctx["page_kind"] == "radar_competitor"
    assert ctx["entity_name"] == "CONFO EPI"
    assert ctx["year"] == 2024
    assert ctx["source_type"] == "bdc"
    assert ctx["nature"] == "fournitures"


def test_parse_ignores_non_relative_or_empty():
    assert parse_radar_page_context("") is None
    assert parse_radar_page_context(None) is None
    assert parse_radar_page_context("https://evil.example/radar/acheteur/X") is None


def test_dual_context_prompt_warns_when_buyer_differs_from_pinned_offer():
    rc = parse_radar_page_context("/radar/acheteur/CHU%20RABAT?b_year=2023")
    block = format_radar_context_for_prompt(
        rc,
        pinned_portal_id=435206,
        pinned_buyer_name="EACCE",
    )
    assert "CHU RABAT" in block
    assert "year=2023" in block
    assert "#435206" in block
    assert "EACCE" in block

    live_prompt = build_live_voice_system_prompt(
        portal_id=435206,
        lot_num=None,
        active_profile_slug="software_data",
        page_ctx="/radar/acheteur/CHU%20RABAT?b_year=2023",
        radar_context=rc,
    )
    assert "Active buyer on screen" in live_prompt
    assert "CHU RABAT" in live_prompt

    greet = build_opening_greeting_prompt(portal_id=435206, hour_casa=10, radar_context=rc)
    assert "CHU RABAT" in greet
    assert "2023" in greet


def test_tool_budget_invariants():
    assert len(LIVE_VOICE_CORE_TOOLS) <= 15
    for intent, subset in INTENT_TOOL_SUBSETS.items():
        assert len(subset) <= 5, f"Intent {intent} exceeds 5 tools: {subset}"


@pytest.mark.asyncio
async def test_query_radar_data_auto_defaults_and_allows_explicit_override():
    rc = parse_radar_page_context("/radar/acheteur/EACCE?b_year=2023&source_type=bdc")
    ctx = _mock_ctx(radar_context=rc)

    fake_dossier = {
        "found": True,
        "buyer_name": "EACCE",
        "summary": {"total_mad": 120000},
        "top_winners": [{"winner_name": "MOPRESTA", "wins": 2}],
    }
    mock_br = MagicMock()
    mock_br.get_buyer_dossier = AsyncMock(return_value=fake_dossier)

    with patch("src.engine.buyer_radar.BuyerRadar", return_value=mock_br), patch(
        "src.engine.competitor_radar.CompetitorRadar", return_value=MagicMock()
    ):
        # Omitted query/year/source_type -> auto-defaults from radar_context
        res1 = await tool_query_radar_data(ctx, QueryRadarDataArgs(view="buyer_detail"))
        assert res1["found"] is True
        assert res1["year"] == 2023
        assert res1["source_type"] == "bdc"
        mock_br.get_buyer_dossier.assert_awaited_with(buyer_name="EACCE", year=2023, source_type="bdc")

        # Pronoun query -> resolves to active buyer
        await tool_query_radar_data(ctx, QueryRadarDataArgs(view="buyer_detail", query="ce client"))
        mock_br.get_buyer_dossier.assert_awaited_with(buyer_name="EACCE", year=2023, source_type="bdc")

        # Explicit year & source_type override screen defaults
        res3 = await tool_query_radar_data(
            ctx,
            QueryRadarDataArgs(view="buyer_detail", query="ONEE", year=2025, source_type="ao"),
        )
        assert res3["year"] == 2025
        assert res3["source_type"] == "ao"
        mock_br.get_buyer_dossier.assert_awaited_with(buyer_name="ONEE", year=2025, source_type="ao")


@pytest.mark.asyncio
async def test_get_dossier_data_new_live_views():
    ctx = _mock_ctx(portal_id=435206)

    # Empty result mocks verify SQLAlchemy statement construction & serialization contract
    empty_result = MagicMock()
    empty_result.scalars.return_value.all.return_value = []
    empty_result.all.return_value = []
    ctx.session.execute = AsyncMock(return_value=empty_result)

    for view in (
        "profile_matches",
        "studies",
        "pipeline",
        "outcomes",
        "notifications",
        "recent_changes",
        "company_profiles",
    ):
        res = await tool_get_dossier_data(ctx, GetDossierDataArgs(view=view))
        assert res["view"] == view
        assert res["found"] is False
        assert res["count"] == 0


@pytest.mark.asyncio
async def test_get_offer_summary_uses_real_attachment_columns():
    tender = SimpleNamespace(
        portal_id=435206,
        source_type="bdc",
        reference="58/2026/EACCE",
        title="Maintenance Sage 1000",
        status="active",
        main_category="services",
        prestation_type="Maintenance",
        execution_location="CASABLANCA",
        normalized_city="Casablanca",
        normalized_region="Casablanca-Settat",
        published_at=None,
        deadline_at=None,
        attachment_available=True,
        attachment_url="https://www.marchespublics.gov.ma/test.zip",
        buyer_id=uuid.uuid4(),
        buyer=SimpleNamespace(official_name="EACCE", city="Casablanca", slug="eacce"),
        line_items=[],
        ao_detail=None,
    )
    res_tender = MagicMock()
    res_tender.scalar_one_or_none.return_value = tender
    res_buyer = MagicMock()
    res_buyer.scalar_one_or_none.return_value = tender.buyer
    res_ao = MagicMock()
    res_ao.scalar_one_or_none.return_value = None
    res_award = MagicMock()
    res_award.scalar_one_or_none.return_value = None
    res_items = MagicMock()
    res_items.scalars.return_value.all.return_value = []

    ctx = _mock_ctx(portal_id=435206)
    ctx.session.execute = AsyncMock(side_effect=[res_tender, res_buyer, res_ao, res_award, res_items])

    out = await _tool_get_offer_summary(ctx, OfferIdArgs(portal_id=435206))
    assert out["found"] is True
    assert out["attachment_available"] is True
    assert out["attachment_url"] == "https://www.marchespublics.gov.ma/test.zip"
    assert out["buyer_slug"] == "eacce"
    assert out["offer_url"] == "/avis/435206"
    assert "document_inventory" in out
    assert out["document_inventory"]["avis_achat"] == "AVAILABLE"
    assert "local_archive_ready" in out["document_inventory"]


def test_parse_radar_subtabs_and_all_years_flag():
    comp_wins = parse_radar_page_context("/radar/concurrent/ISOMED/marches?c_src=bdc")
    assert comp_wins is not None
    assert comp_wins["page_kind"] == "radar_competitor"
    assert comp_wins["entity_name"] == "ISOMED"
    assert comp_wins["sub_tab"] == "wins"
    assert comp_wins["source_type"] == "bdc"

    comp_rivals = parse_radar_page_context("/radar/concurrent/ISOMED/rivaux?c_year=2023")
    assert comp_rivals is not None
    assert comp_rivals["entity_name"] == "ISOMED"
    assert comp_rivals["sub_tab"] == "rivals"
    assert comp_rivals["year"] == 2023

    buyer_art91 = parse_radar_page_context("/radar/acheteur/CHU%20RABAT/art91?b_year=0&b_src=bdc")
    assert buyer_art91 is not None
    assert buyer_art91["page_kind"] == "radar_buyer"
    assert buyer_art91["entity_name"] == "CHU RABAT"
    assert buyer_art91["sub_tab"] == "art91"
    assert buyer_art91["year"] == 0
    assert buyer_art91["all_years"] is True
    assert buyer_art91["source_type"] == "bdc"


@pytest.mark.asyncio
async def test_query_radar_data_competitor_detail_real_keys_and_asr_sticky():
    rc = parse_radar_page_context("/radar/concurrent/ISOMED/marches")
    ctx = _mock_ctx(radar_context=rc)

    fake_profile = {
        "found": True,
        "winner_name": "ISOMED",
        "active_year": None,
        "years_available": [2026, 2025, 2024, 2023],
        "total_recorded_wins": 42,
        "priced_wins_count": 40,
        "unpriced_wins_count": 2,
        "total_awarded_mad": 1250000.0,
        "avg_amount_mad": 31250.0,
        "unique_buyers_count": 14,
        "price_corridor": {"median_mad": 28000.0, "p25_mad": 15000.0, "p75_mad": 45000.0},
        "competition_profile": {"avg_devis_count": 4.2},
        "yearly_trend": {"years": [{"year": 2023, "count": 10, "total_mad": 300000.0}], "momentum_label": "En croissance"},
        "top_client_buyers_detail": [{"buyer_name": "CHU RABAT", "wins_count": 12, "total_mad": 400000.0}],
        "nature_breakdown": [{"nature": "Médical & Pharmacie", "count": 35, "total_mad": 1100000.0}],
        "product_families": [{"family": "Réactifs", "count": 20}],
        "rivals_summary": [{"winner_name": "SOLVACHIM", "wins_count": 9, "same_sector_wins": 7, "total_mad": 310000.0, "same_sector": True}],
        "recent_wins": [
            {
                "award_id": "uuid-1",
                "tender_id": 435206,
                "reference": "12/2023/CHU",
                "title": "Fourniture réactifs hématologie",
                "nature": "Médical & Pharmacie",
                "source_type": "bdc",
                "buyer": "CHU RABAT",
                "amount_ttc": 48000.0,
                "devis_count": 5,
                "awarded_at": "12/06/2023",
                "award_year": 2023,
            }
        ],
    }
    mock_cr = MagicMock()
    mock_cr.get_competitor_profile = AsyncMock(return_value=fake_profile)

    with patch("src.engine.buyer_radar.BuyerRadar", return_value=MagicMock()), patch(
        "src.engine.competitor_radar.CompetitorRadar", return_value=mock_cr
    ):
        # ASR says 'izod' or Arabic 'ايزو' while viewing ISOMED -> stays locked onto ISOMED
        res = await tool_query_radar_data(ctx, QueryRadarDataArgs(view="competitor_detail", query="izod"))
        mock_cr.get_competitor_profile.assert_awaited_with(
            winner_name="ISOMED", year=None, months=None, nature=None, source_type="all"
        )
        assert res["found"] is True
        assert res["kpis"]["total_recorded_wins"] == 42
        assert res["top_sectors"][0]["nature"] == "Médical & Pharmacie"
        assert res["top_buyers"][0]["buyer_name"] == "CHU RABAT"
        assert res["direct_rivals"][0]["winner_name"] == "SOLVACHIM"
        assert res["recent_awards"][0]["title"] == "Fourniture réactifs hématologie"
        assert res["recent_awards"][0]["amount_ttc"] == 48000.0
        assert res["yearly_breakdown"][0]["year"] == 2023

        res_ar = await tool_query_radar_data(ctx, QueryRadarDataArgs(view="competitor_detail", query="ايزو"))
        mock_cr.get_competitor_profile.assert_awaited_with(
            winner_name="ISOMED", year=None, months=None, nature=None, source_type="all"
        )
        assert res_ar["winner_name"] == "ISOMED"

        from src.engine.agent.live_voice import build_visual_card_from_tool
        card = build_visual_card_from_tool("query_radar_data", res)
        assert card is not None
        assert card["kind"] == "radar"
        assert card["sample_count"] == 42
        assert card["top_sectors"][0]["sector"] == "Médical & Pharmacie"


@pytest.mark.asyncio
async def test_query_radar_data_buyer_detail_real_keys_and_all_years():
    rc = parse_radar_page_context("/radar/acheteur/EACCE/contrats?b_year=0&b_src=bdc")
    ctx = _mock_ctx(radar_context=rc)

    fake_dossier = {
        "found": True,
        "buyer_name": "EACCE",
        "active_year": None,
        "years_available": [2025, 2024, 2023],
        "summary_kpis": {"total_contracts": 18, "total_volume_mad": 640000.0, "avg_ticket_mad": 35555.0},
        "art91_summary": {"total_bdc_count": 18, "classified_confirmed_mad": 500000.0},
        "art91_yaml_lines": [{"legal_nature_code": "annexe4_it", "ligne_label": "Matériel IT", "bdc_count": 5, "total_spent_mad": 220000.0}],
        "supplier_concentration": {"competition_verdict": "competitive", "top_winner_share_pct": 22.0, "hhi_index": 1400},
        "sector_breakdown": [{"label": "Matériel IT", "contracts_count": 5, "total_mad": 220000.0}],
        "monthly_seasonality": [{"month": 12, "label": "Déc", "count": 6, "total_mad": 250000.0}],
        "reconciliation": {"active_tenders_count": 2},
        "active_tenders": [{"portal_id": 999, "reference": "1/2026", "title": "Serveur"}],
        "top_winners": [{"winner_name": "DISWAY", "wins_count": 4, "total_mad": 150000.0}],
        "recent_awards": [
            {
                "award_id": "aw-1",
                "tender_id": 435206,
                "reference": "04/2023",
                "title": "Acquisition licences",
                "winner_name": "DISWAY",
                "amount_ttc": 90000.0,
                "awarded_at": "10/05/2023",
                "devis_count": 6,
                "source_type": "bdc",
            }
        ],
    }
    mock_br = MagicMock()
    mock_br.get_buyer_dossier = AsyncMock(return_value=fake_dossier)

    with patch("src.engine.buyer_radar.BuyerRadar", return_value=mock_br), patch(
        "src.engine.competitor_radar.CompetitorRadar", return_value=MagicMock()
    ):
        res = await tool_query_radar_data(ctx, QueryRadarDataArgs(view="buyer_detail"))
        mock_br.get_buyer_dossier.assert_awaited_with(buyer_name="EACCE", year=0, source_type="bdc")
        assert res["found"] is True
        assert res["summary"]["total_contracts"] == 18
        assert res["art91_lines"][0]["ligne_label"] == "Matériel IT"
        assert res["top_sectors"][0]["label"] == "Matériel IT"
        assert res["monthly_breakdown"][0]["month"] == 12
        assert res["active_tenders_count"] == 2
        assert res["recent_awards"][0]["title"] == "Acquisition licences"
        assert res["recent_awards"][0]["devis_count"] == 6
