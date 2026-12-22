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
