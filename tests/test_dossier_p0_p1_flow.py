"""Tests for P0/P1 Dossier Analyse -> Preparer -> Documents separation & fixes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from src.engine.compliance.reminder_dispatcher import (
    _render_reminder_email,
    dispatch_due_dossier_reminders,
)


def test_ai_auto_has_no_broken_tender_prep_import():
    src = Path("src/api/routes/ai_auto.py").read_text(encoding="utf-8")
    assert "src.models.tender_prep" not in src
    assert "from src.models.preparation import TenderPreparation" in src


def test_reminder_email_links_directly_to_preparer_with_return_to():
    subject, text_body, html_body = _render_reminder_email(
        company_name="Mostachar Demo",
        portal_id=436688,
        tender_title="Achat matériel",
        source_type="bdc",
        deadline_str="28/12/2026 à 15:30",
        reminder_text="Vérifier caution",
        document_type_code="attestation_fiscale",
        doc_already_ready=False,
    )
    assert "436688" in subject
    assert "/dossier/436688/preparer" in text_body
    assert "/dossier/436688/preparer" in html_body
    assert "return_to=/dossier/436688/preparer" in text_body


@pytest.mark.asyncio
async def test_reminder_dispatcher_cancels_when_tender_is_cancelled():
    tid = uuid.uuid4()
    now = datetime(2026, 12, 27, 14, 0, tzinfo=timezone.utc)
    rem = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=tid,
        user_id=None,
        portal_id=436688,
        status="scheduled",
        offset_days=None,
        remind_at=now - timedelta(minutes=5),
        last_deadline_at=now + timedelta(days=1),
        reminder_text="Préparer devis",
        document_type_code=None,
    )
    tenant = SimpleNamespace(id=tid, company_name="Mostachar SARL")
    cancelled_tender = SimpleNamespace(
        portal_id=436688,
        title="BDC annulé",
        source_type="bdc",
        status="annule",
        deadline_at=now + timedelta(days=1),
    )

    def _scalar_res(val):
        r = MagicMock()
        r.scalar_one_or_none.return_value = val
        return r

    def _scalars_res(vals):
        r = MagicMock()
        r.scalars.return_value.all.return_value = vals
        return r

    session = AsyncMock()
    session.get_bind = MagicMock(return_value=None)
    session.begin_nested = None
    session.execute = AsyncMock(
        side_effect=[
            _scalars_res([]),              # prorogation sync
            _scalars_res([rem]),           # due reminders
            _scalar_res(tenant),           # tenant lookup
            _scalar_res(cancelled_tender), # tender lookup
        ]
    )

    stats = await dispatch_due_dossier_reminders(session, now_utc=now, send_emails=False)
    assert stats["cancelled_terminal"] == 1
    assert stats["delivered"] == 0
    assert rem.status == "cancelled"


@pytest.mark.asyncio
async def test_load_or_init_preparation_auto_merges_v3_docs_on_existing_row():
    from src.api.routes.preparation import _load_or_init_preparation

    tid = uuid.uuid4()
    existing_rec = SimpleNamespace(
        portal_id=436688,
        source_type="bdc",
        checklist=[{"id": "chk_1", "title": "Devis", "status": "done", "category": "financier"}],
        sourcing_items=[],
        profiles_needed=[],
        equipment_needed=[],
        analysis_meta={},
        notes="",
    )
    res_mock = MagicMock()
    res_mock.scalar_one_or_none.return_value = existing_rec
    session = AsyncMock()
    session.execute = AsyncMock(return_value=res_mock)

    tender = SimpleNamespace(portal_id=436688, source_type="bdc", title="Test BDC", line_items=[])
    v3_docs = {
        "submission_documents": [
            {"document_name": "Attestation fiscale DGI", "evidence_status": "MISSING", "notes": "Obligatoire"}
        ]
    }
    persisted = {}

    async def _fake_persist(pid, state, sess, updated_by, tenant_id=None):
        persisted["state"] = state
        return state

    with patch("src.api.routes.preparation._load_latest_v3_documentation", AsyncMock(return_value=v3_docs)), \
         patch("src.api.routes.preparation._persist_preparation", side_effect=_fake_persist):
        state = await _load_or_init_preparation(tender, None, session, updated_by="u@test.ma", tenant_id=tid)

    titles = [c["title"] for c in state["checklist"]]
    assert "Devis" in titles
    assert "Attestation fiscale DGI" in titles
    assert "state" in persisted
