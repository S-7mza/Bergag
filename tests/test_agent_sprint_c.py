"""Unit tests for Mostachar AI Sprint C (#6 data-trust prompt, #7 Art. 91 headroom, #11 admin ops health)."""

from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from src.engine.agent.tools import (
    INTENT_TOOL_SUBSETS,
    Art91HeadroomArgs,
    OpsHealthArgs,
    ToolContext,
    _tool_check_art91_buyer_headroom,
    _tool_get_ops_health,
)


def _ctx(*, is_platform_admin: bool = False):
    return ToolContext(
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        role="admin" if is_platform_admin else "analyst",
        allowed_profiles=["it"],
        active_profile_slug="it",
        portal_id=None,
        lot_num=None,
        session=AsyncMock(),
        is_platform_admin=is_platform_admin,
    )


def test_sprint_c_tools_registered_in_intents():
    assert "check_art91_buyer_headroom" in INTENT_TOOL_SUBSETS["law_qa"]
    assert "check_art91_buyer_headroom" in INTENT_TOOL_SUBSETS["radar_qa"]
    assert "check_art91_buyer_headroom" in INTENT_TOOL_SUBSETS["mixed"]
    assert "get_ops_health" in INTENT_TOOL_SUBSETS["app_help"]


@pytest.mark.asyncio
async def test_check_art91_buyer_headroom_returns_trust_and_lines():
    fake_dossier = {
        "buyer_name": "ENSA BERRECHID",
        "active_year": 2026,
        "years_available": [2026, 2025],
        "total_bdc_count": 12,
        "total_bdc_mad": 410000.0,
        "priced_count": 10,
        "unpriced_count": 2,
        "priced_ratio_pct": 83.3,
        "art91_review_count": 1,
        "art91_hors_champ_items": [{"id": "hc1"}],
        "art91_yaml_lines": [
            {
                "legal_nature_code": "IT_HW",
                "ligne_label": "Matériel informatique",
                "macro_category": "Fournitures",
                "is_unresolved": False,
                "bdc_count": 5,
                "review_count": 0,
                "confirmed_spent_mad": 220000.0,
                "tentative_spent_mad": 40000.0,
                "total_spent_mad": 260000.0,
                "cap_mad": 500000.0,
                "remaining_mad": 240000.0,
                "exhaustion_pct": 52.0,
                "cap_status": "ok",
            },
            {
                "legal_nature_code": None,
                "ligne_label": "À mapper",
                "macro_category": "Indéterminé",
                "is_unresolved": True,
                "bdc_count": 2,
                "review_count": 1,
                "confirmed_spent_mad": 0.0,
                "tentative_spent_mad": 150000.0,
                "total_spent_mad": 150000.0,
                "cap_mad": None,
                "remaining_mad": None,
                "exhaustion_pct": None,
                "cap_status": "unclassified",
            },
        ],
        "matching_ligne": None,
        "art91_summary": {"saturated_count": 0},
    }
    ctx = _ctx()
    with patch("src.engine.buyer_radar.BuyerRadar.get_buyer_dossier", AsyncMock(return_value=fake_dossier)):
        res = await _tool_check_art91_buyer_headroom(ctx, Art91HeadroomArgs(buyer_name="ENSA BERRECHID", year=2026))
    assert res["ok"] is True
    assert res["buyer_name"] == "ENSA BERRECHID"
    assert res["data_trust"]["priced_ratio_pct"] == 83.3
    assert res["data_trust"]["hors_champ_count"] == 1
    assert res["art91_lines"][0]["remaining_mad"] == 240000.0
    assert res["art91_lines"][1]["is_unresolved"] is True
    assert res["art91_lines"][1]["cap_mad"] is None
    assert "art91:ENSA BERRECHID:2026" in ctx.retrieved_source_refs


@pytest.mark.asyncio
async def test_get_ops_health_blocks_non_admin_and_works_for_admin():
    non_admin = _ctx(is_platform_admin=False)
    denied = await _tool_get_ops_health(non_admin, OpsHealthArgs())
    assert denied["ok"] is False
    assert denied["error"] == "forbidden"

    admin = _ctx(is_platform_admin=True)
    r_batches = MagicMock()
    sc_b = MagicMock()
    sc_b.all.return_value = []
    r_batches.scalars.return_value = sc_b
    r_c1 = MagicMock(); r_c1.scalar.return_value = 12236
    r_c2 = MagicMock(); r_c2.scalar.return_value = 9800
    r_last = MagicMock(); r_last.scalar.return_value = None
    r_aw = MagicMock(); r_aw.scalar.return_value = 16472
    r_sz = MagicMock(); r_sz.all.return_value = [("tenders", 52206, "1200 MB")]
    admin.session.execute.side_effect = [r_batches, r_c1, r_c2, r_last, r_aw, r_sz]

    ok = await _tool_get_ops_health(admin, OpsHealthArgs(include_table_sizes=True))
    assert ok["ok"] is True
    assert ok["ao_jal_backfill"]["coverage_pct"] == 74.3
    assert ok["top_tables"][0]["table"] == "tenders"
