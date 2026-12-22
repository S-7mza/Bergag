"""Offline tests for unified Radar & BDC/AO dossier tools and OCR disk fallback."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from src.engine.agent.live_voice import (
    LIVE_VOICE_ALLOWED_TOOLS,
    LIVE_VOICE_CORE_TOOLS,
    build_live_tool_declarations,
    build_live_voice_system_prompt,
)
from src.engine.agent.tools import INTENT_TOOL_SUBSETS, TOOL_REGISTRY, ToolContext
from src.engine.agent.unified_tools import (
    GetDossierDataArgs,
    QueryRadarDataArgs,
    tool_get_dossier_data,
    tool_query_radar_data,
)


def _make_ctx(portal_id: int | None = 435206) -> ToolContext:
    sess = MagicMock()
    sess.execute = AsyncMock()
    return ToolContext(
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        role="admin",
        allowed_profiles=["*"],
        active_profile_slug="software_data",
        portal_id=portal_id,
        lot_num=None,
        session=sess,
        is_platform_admin=True,
    )


def test_unified_tools_registered_lean_and_hide_tenant():
    assert "query_radar_data" in TOOL_REGISTRY
    assert "get_dossier_data" in TOOL_REGISTRY
    assert "query_radar_data" in LIVE_VOICE_ALLOWED_TOOLS
    assert "get_dossier_data" in LIVE_VOICE_ALLOWED_TOOLS
    assert "query_radar_data" in LIVE_VOICE_CORE_TOOLS
    assert "get_dossier_data" in LIVE_VOICE_CORE_TOOLS
    assert len(LIVE_VOICE_CORE_TOOLS) <= 15

    decls = {d["name"]: d for d in build_live_tool_declarations()}
    for name in ("query_radar_data", "get_dossier_data"):
        props = (decls[name].get("parameters") or {}).get("properties") or {}
        assert "tenant_id" not in props
        assert "user_id" not in props

    assert "query_radar_data" in INTENT_TOOL_SUBSETS["radar_qa"]
    assert "get_dossier_data" in INTENT_TOOL_SUBSETS["offer_qa"]
    assert "query_radar_data" in INTENT_TOOL_SUBSETS["pricing"]

    prompt = build_live_voice_system_prompt(
        portal_id=435206,
        lot_num=None,
        active_profile_slug="software_data",
        page_ctx="/radar/acheteur/EACCE",
    )
    assert "query_radar_data" in prompt
    assert "get_dossier_data" in prompt
    assert "/radar/acheteur/EACCE" in prompt


@pytest.mark.asyncio
async def test_query_radar_data_buyer_detail_year_filters_placeholders():
    ctx = _make_ctx()
    fake_dossier = {
        "found": True,
        "buyer_name": "EACCE",
        "summary": {"total_awards": 12},
        "art91": {"ytd_mad": 120000, "cap_pct": 24.0},
        "concentration": {"competition_verdict": "competitive"},
        "yearly_breakdown": [{"year": 2023, "count": 5}, {"year": 2024, "count": 7}],
        "top_winners": [
            {"winner_name": "Attribué (Voir Avis AO)", "count": 10},
            {"winner_name": "CONFO EPI", "count": 2},
        ],
    }
    with patch("src.engine.buyer_radar.BuyerRadar.get_buyer_dossier", new=AsyncMock(return_value=fake_dossier)) as m:
        res = await tool_query_radar_data(
            ctx,
            QueryRadarDataArgs(view="buyer_detail", query="EACCE", year=2023, source_type="bdc"),
        )
    m.assert_awaited_once_with(buyer_name="EACCE", year=2023, source_type="bdc")
    assert res["found"] is True
    assert res["year"] == 2023
    assert res["art91_cap"]["cap_pct"] == 24.0
    assert [w["winner_name"] for w in res["top_winners_named"]] == ["CONFO EPI"]
    assert res["yearly_breakdown"][0]["year"] == 2023
    assert any(c["source_type"] == "radar" for c in ctx.collected_citations)


@pytest.mark.asyncio
async def test_get_dossier_data_search_and_preparation():
    ctx = _make_ctx(portal_id=435206)
    fake_tender = MagicMock(
        portal_id=435206,
        source_type="bdc",
        reference="58/2026/EACCE",
        title="Maintenance Sage 1000",
        execution_location="Casablanca",
        status="active",
        deadline_at=datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc),
    )
    res_mock = MagicMock()
    res_mock.all.return_value = [(fake_tender, "EACCE")]
    ctx.session.execute = AsyncMock(return_value=res_mock)

    out = await tool_get_dossier_data(ctx, GetDossierDataArgs(view="search_tenders", query="Sage"))
    assert out["found"] is True
    assert out["offers"][0]["portal_id"] == 435206
    assert out["offers"][0]["url"] == "/avis/435206"

    fake_prep = MagicMock(
        source_type="bdc",
        checklist=[{"title": "Devis", "status": "done", "blocking": True}, {"title": "CNSS", "status": "todo", "blocking": False}],
        sourcing_items=[{"item_order": 1, "designation": "Licence Sage", "quantity": 1, "buy_price_ht": 40000, "margin_pct": 20, "sell_price_ht": 50000}],
        analysis_meta={"pricing_override": {"target_margin_pct": 20.0}},
        profiles_needed=[],
        equipment_needed=[],
        notes="Test",
        updated_by="agent_action",
    )
    prep_res = MagicMock()
    prep_res.scalar_one_or_none.return_value = fake_prep
    ctx.session.execute = AsyncMock(return_value=prep_res)

    out_prep = await tool_get_dossier_data(ctx, GetDossierDataArgs(view="preparation"))
    assert out_prep["found"] is True
    assert out_prep["preparation"]["checklist_done"] == 1
    assert out_prep["preparation"]["checklist_total"] == 2
    assert out_prep["preparation"]["pricing_override"]["target_margin_pct"] == 20.0


@pytest.mark.asyncio
async def test_get_indexed_dce_chunks_falls_back_to_disk_ocr():
    from src.engine.agent.dce_store import get_indexed_dce_chunks

    sess = MagicMock()
    empty_res = MagicMock()
    empty_res.scalars.return_value.all.return_value = []
    sess.execute = AsyncMock(return_value=empty_res)

    fake_disk = {
        "matches": [
            {"file_name": "avis.pdf", "page": 1, "content": "<untrusted_dce>Chunk A</untrusted_dce>", "ocr_confidence": 0.9},
            {"file_name": "avis.pdf", "page": 1, "content": "<untrusted_dce>Chunk B</untrusted_dce>", "ocr_confidence": 0.9},
            {"file_name": "avis.pdf", "page": 2, "content": "<untrusted_dce>Delai 10 jours</untrusted_dce>", "ocr_confidence": 0.95},
        ]
    }
    with patch("src.engine.agent.tools._read_offer_documents_sync", return_value=fake_disk):
        chunks = await get_indexed_dce_chunks(sess, tenant_id=uuid.uuid4(), portal_id=435206)

    assert len(chunks) == 3
    assert [(c["page"], c["chunk_idx"]) for c in chunks] == [(1, 0), (1, 1), (2, 0)]
    assert chunks[2]["text"] == "Delai 10 jours"


def test_chunk_idx_fix_and_backfill_script_present():
    tools_src = Path("src/engine/agent/tools.py").read_text(encoding="utf-8")
    assert "_per_page_idx" in tools_src
    assert Path("scripts/backfill_dce_chunks.py").exists()
