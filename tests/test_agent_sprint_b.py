"""Unit tests for Mostachar AI Sprint B (#4 tender-vs-vault readiness, #5 relaunch chain, #9 reminders)."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from src.engine.agent.tools import (
    INTENT_TOOL_SUBSETS,
    ListRemindersArgs,
    OfferIdArgs,
    ToolContext,
    _tool_check_tender_document_readiness,
    _tool_list_dossier_reminders,
)


def _mock_scalar(val):
    r = MagicMock()
    r.scalar_one_or_none.return_value = val
    return r


def _mock_scalars(vals):
    r = MagicMock()
    sc = MagicMock()
    sc.all.return_value = vals
    r.scalars.return_value = sc
    return r


def test_sprint_b_tools_registered_in_intents():
    assert "check_tender_document_readiness" in INTENT_TOOL_SUBSETS["offer_qa"]
    assert "check_tender_document_readiness" in INTENT_TOOL_SUBSETS["validator"]
    assert "check_tender_document_readiness" in INTENT_TOOL_SUBSETS["documents_qa"]
    assert "list_dossier_reminders" in INTENT_TOOL_SUBSETS["documents_qa"]
    assert "list_dossier_reminders" in INTENT_TOOL_SUBSETS["app_help"]


@pytest.mark.asyncio
async def test_check_tender_document_readiness_returns_action_modes():
    tender = SimpleNamespace(
        portal_id=436726,
        source_type="bdc",
        title="Fourniture de matériel informatique",
        deadline_at=datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc),
    )
    sess = AsyncMock()
    sess.execute.return_value = _mock_scalar(tender)
    ctx = ToolContext(
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        role="admin",
        allowed_profiles=["it"],
        active_profile_slug="it",
        portal_id=436726,
        lot_num=None,
        session=sess,
    )
    fake_matrix = {
        "summary": {"compliant": 1, "missing_from_hub": 1},
        "stage_dates": {"bid_submission": "2026-12-29"},
        "rows": [
            {
                "requirement_label": "Certificat de signature électronique",
                "document_type_code": "esign_certificate_meta",
                "required_stage": "bid_submission",
                "mandatory": True,
                "target_date": "2026-12-29",
                "compliance_result": "missing_from_hub",
                "risk_level": "critical",
                "matched_document_title": None,
                "matched_document_expiry": None,
                "required_action": "Déposer un certificat valide",
            }
        ],
    }
    with patch("src.engine.compliance.tender_matcher.match_tender_against_hub", AsyncMock(return_value=fake_matrix)):
        res = await _tool_check_tender_document_readiness(ctx, OfferIdArgs(portal_id=436726))
    assert res["ok"] is True
    assert res["portal_id"] == 436726
    assert res["prepare_url"] == "/dossier/436726/preparer"
    assert res["rows"][0]["result"] == "missing_from_hub"
    assert res["rows"][0]["action_mode"] is not None
    assert "doc_readiness:436726" in ctx.retrieved_source_refs


@pytest.mark.asyncio
async def test_list_dossier_reminders_formats_casablanca_and_prorogation():
    rem = SimpleNamespace(
        id=uuid.uuid4(),
        portal_id=425550,
        remind_at=datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc),
        last_deadline_at=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        offset_days=3,
        document_type_code="attestation_cnss",
        text="Vérifier CNSS avant dépôt",
        status="scheduled",
        channel="in_app_and_digest",
    )
    sess = AsyncMock()
    sess.execute.return_value = _mock_scalars([rem])
    ctx = ToolContext(
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        role="admin",
        allowed_profiles=["it"],
        active_profile_slug="it",
        portal_id=None,
        lot_num=None,
        session=sess,
    )
    res = await _tool_list_dossier_reminders(ctx, ListRemindersArgs(portal_id=425550))
    assert res["ok"] is True
    assert res["count"] == 1
    item = res["reminders"][0]
    assert item["portal_id"] == 425550
    assert item["auto_sync_prorogation"] is True
    assert item["document_type_code"] == "attestation_cnss"
    assert item["offset_days"] == 3
    assert item["remind_at_casablanca"] is not None
