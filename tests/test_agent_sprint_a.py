"""Unit tests for Mostachar AI Sprint A (#1 multi-winner/JAL, #2 P0-P3 pricing parity, #3 canonical/consortium)."""

from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from src.engine.agent.actions import _apply_update_pricing_handler
from src.engine.agent.tools import (
    OfferIdArgs,
    QuoteLineUpdate,
    ToolContext,
    UpdateQuotePricingArgs,
    _create_pricing_proposal,
    _tool_get_offer_summary,
)


def _mock_scalar_result(val):
    r = MagicMock()
    r.scalar_one_or_none.return_value = val
    return r


def _mock_scalars_result(vals):
    r = MagicMock()
    sc = MagicMock()
    sc.all.return_value = vals
    r.scalars.return_value = sc
    return r


def _mock_rows_result(rows):
    r = MagicMock()
    r.all.return_value = rows
    return r


@pytest.mark.asyncio
async def test_offer_summary_exposes_canonical_lots_consortium_and_jal():
    now = datetime.now(timezone.utc)
    notice = SimpleNamespace(
        portal_id=10001074421,
        source_type="ao",
        reference="12/2026/CHU",
        title="Achat de produits pharmaceutiques",
        buyer_id=None,
        main_category="sante",
        prestation_type="fournitures",
        execution_location="Al Hoceima",
        normalized_city="Al Hoceima",
        normalized_region="Tanger-Tétouan-Al Hoceima",
        published_at=now,
        deadline_at=now,
        status="closed",
        attachment_available=True,
        attachment_url="https://example.com/avis.pdf",
        record_role="result_notice",
        canonical_tender_id=10001064209,
    )
    aw = SimpleNamespace(
        status="Attribué",
        winner_name="STE H2SS MED / STERIFIL / ZENITH PHARMA",
        amount_ttc=Decimal("1250000.00"),
        devis_received_count=None,
        published_at=now,
        extraction_method="ao_jal_llm",
    )
    lot1 = SimpleNamespace(
        lot_no=1,
        lot_title="Antiseptiques",
        lot_status="attribue",
        winner_name="STE H2SS MED",
        is_groupement=False,
        groupement_members=None,
        amount_mad=Decimal("450000.00"),
        tax_basis="ttc",
        award_date=date(2026, 12, 20),
        source_url="https://example.com/jal.pdf",
    )
    lot2 = SimpleNamespace(
        lot_no=2,
        lot_title="Consommables stériles",
        lot_status="attribue",
        winner_name="STERIFIL",
        is_groupement=True,
        groupement_members=["STERIFIL", "ZENITH PHARMA"],
        amount_mad=Decimal("800000.00"),
        tax_basis="ttc",
        award_date=date(2026, 12, 20),
        source_url="https://example.com/jal.pdf",
    )
    jal = SimpleNamespace(
        tender_id=10001064209,
        extractor_kind="llm",
        prompt_version="jal_extract_v3",
        outcome="attribue",
        winner_names=["STE H2SS MED", "STERIFIL", "ZENITH PHARMA"],
        amount_mad=Decimal("1250000.00"),
        tax_basis="ttc",
        award_date=date(2026, 12, 20),
        opening_date=date(2026, 11, 25),
        anchor_verified=True,
        ocr_text="Extrait JAL vérifié Lot 1: STE H2SS MED 450 000 DH TTC; Lot 2: STERIFIL / ZENITH PHARMA 800 000 DH TTC.",
        source_url="https://example.com/jal.pdf",
    )

    sess = AsyncMock()
    sess.execute.side_effect = [
        _mock_scalar_result(notice),  # Tender
        _mock_scalar_result(None),    # AoDetail
        _mock_scalar_result(aw),      # Award
        _mock_scalars_result([]),     # LineItems
        _mock_scalars_result([]),     # TenderChangeLog
        _mock_rows_result([(10001064209, "12/2026/CHU", "consultation")]),  # linked canonical tenders
        _mock_scalars_result([lot1, lot2]),  # AoAwardLot
        _mock_scalar_result(jal),     # AoJalExtraction
    ]
    ctx = ToolContext(
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        role="admin",
        allowed_profiles=["sante"],
        active_profile_slug="sante",
        portal_id=10001074421,
        lot_num=None,
        session=sess,
    )
    res = await _tool_get_offer_summary(ctx, OfferIdArgs(portal_id=10001074421))
    assert res["canonical_link"]["is_result_notice"] is True
    assert res["canonical_link"]["canonical_tender_id"] == 10001064209
    assert res["canonical_link"]["related_notice_ids"][0]["portal_id"] == 10001064209
    assert res["award"]["is_multi_winner"] is True
    assert res["award"]["member_winners"] == ["STE H2SS MED", "STERIFIL", "ZENITH PHARMA"]
    assert res["award"]["verification_source"] == "verified_jal"
    assert res["award"]["lots_count"] == 2
    assert res["award"]["lots"][1]["groupement_members"] == ["STERIFIL", "ZENITH PHARMA"]
    assert res["jal_extraction"]["anchor_verified"] is True
    assert "Extrait JAL vérifié" in res["jal_extraction"]["ocr_excerpt"]


@pytest.mark.asyncio
async def test_update_quote_pricing_supports_evidence_components_and_margin_basis():
    sess = AsyncMock()
    sess.execute.return_value = _mock_scalars_result([
        SimpleNamespace(item_order=1, designation="PC Portable"),
    ])
    ctx = ToolContext(
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        role="admin",
        allowed_profiles=["it"],
        active_profile_slug="it",
        portal_id=436267,
        lot_num=None,
        session=sess,
    )
    args = UpdateQuotePricingArgs(
        portal_id=436267,
        lines=[
            QuoteLineUpdate(
                line_no=1,
                unit_cost_ht=8200.0,
                source_type="supplier_quote",
                source_reference="DEV-DISWAY-2026-114",
                observed_at="2026-12-25",
            )
        ],
        cost_components_ht={"transport_ht": 1200.0, "guarantee_fees_ht": 350.0, "bad_key": 999.0},
        target_margin_pct=20.0,
        margin_basis="margin",
    )
    res = await _create_pricing_proposal(ctx, args)
    assert res["ok"] is True
    assert res["status"] == "pending_confirmation"
    assert "DEV-DISWAY-2026-114" in res["summary"]
    assert "marge/prix → 20.0%" in res["summary"]
    assert res["diff"]["cost_components_ht"] == {"transport_ht": 1200.0, "guarantee_fees_ht": 350.0}
    assert res["diff"]["margin_basis"] == {"before": None, "after": "margin"}
    assert res["diff"]["line_evidence"]["1"]["source_reference"] == "DEV-DISWAY-2026-114"


@pytest.mark.asyncio
async def test_apply_update_pricing_persists_p2_fields():
    prep = SimpleNamespace(
        source_type="bdc",
        checklist=[],
        sourcing_items=[],
        profiles_needed=[],
        equipment_needed=[],
        analysis_meta={},
        updated_by="user",
    )
    sess = AsyncMock()
    sess.execute.return_value = _mock_scalar_result(prep)
    action = SimpleNamespace(
        tenant_id=uuid.uuid4(),
        payload_json={
            "portal_id": 436267,
            "line_costs_ht": {"1": 8200.0},
            "line_evidence": {"1": {"source_type": "supplier_quote", "source_reference": "DEV-DISWAY-2026-114"}},
            "cost_components_ht": {"transport_ht": 1200.0, "guarantee_fees_ht": 350.0},
            "target_margin_pct": 20.0,
            "margin_basis": "gross_margin",
        },
    )
    await _apply_update_pricing_handler(sess, action)
    ov = prep.analysis_meta["pricing_override"]
    assert ov["line_costs_ht"]["1"] == 8200.0
    assert ov["line_evidence"]["1"]["source_reference"] == "DEV-DISWAY-2026-114"
    assert ov["cost_components_ht"] == {"transport_ht": 1200.0, "guarantee_fees_ht": 350.0}
    assert ov["logistics_cost_mad"] == 1550.0
    assert ov["margin_basis"] == "margin"
