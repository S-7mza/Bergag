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


def test_p2_ao_timeline_backward_schedules_business_days_and_separates_art43():
    from src.engine.compliance.timeline_builder import build_preparation_timeline

    dl = datetime(2027, 1, 15, 10, 0, tzinfo=timezone.utc)  # Friday
    now = datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)
    tl = build_preparation_timeline(
        portal_id=10001069661,
        source_type="ao",
        deadline_at=dl,
        caution_provisoire_mad=25000.0,
        visite_obligatoire=True,
        v3_milestones=[{"type": "samples", "date_iso": "2027-01-13", "mandatory": True, "detail": "Dépôt échantillons"}],
        now_utc=now,
    )
    keys = [s["key"] for s in tl["steps"]]
    assert "ao_caution" in keys
    assert "ao_site_visit" in keys
    assert "ao_samples" in keys
    assert "ao_esign_upload" in keys
    assert keys[-1] == "ao_art43_award"

    # Every pre-submission step must be <= deadline_at and never on weekend
    for st in tl["steps"]:
        if not st["is_post_award"]:
            dt = datetime.fromisoformat(st["target_at"])
            assert dt <= dl
            if st["key"] in ("ao_caution", "ao_sourcing_tech", "ao_esign_upload"):
                assert dt.weekday() < 5
        else:
            assert st["lifecycle_stage"] == "provisional_award"
            assert st["remind"] is False


def test_p2_bdc_timeline_uses_fast_cycle_and_24h_confirm():
    from src.engine.compliance.timeline_builder import build_preparation_timeline

    dl = datetime(2026, 12, 28, 15, 30, tzinfo=timezone.utc)
    now = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    tl = build_preparation_timeline(
        portal_id=436688,
        source_type="bdc",
        deadline_at=dl,
        now_utc=now,
    )
    keys = [s["key"] for s in tl["steps"]]
    assert keys == ["bdc_sourcing", "bdc_devis_upload", "bdc_deadline", "bdc_confirm_24h"]
    assert tl["steps"][-1]["lifecycle_stage"] == "provisional_award"
    assert tl["steps"][-1]["is_post_award"] is True


@pytest.mark.asyncio
async def test_p2_arm_reminders_is_idempotent_and_skips_terminal():
    from src.engine.compliance.timeline_builder import arm_dossier_timeline_reminders, build_preparation_timeline

    tid = uuid.uuid4()
    dl = datetime(2027, 1, 15, 10, 0, tzinfo=timezone.utc)
    now = datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)
    tl = build_preparation_timeline(portal_id=436688, source_type="bdc", deadline_at=dl, now_utc=now)

    # Terminal tender skips cleanly
    sess_term = AsyncMock()
    res_term = await arm_dossier_timeline_reminders(
        sess_term, tenant_id=tid, portal_id=436688, user_id=None, timeline=tl, tender_status="annule", now_utc=now
    )
    assert res_term["skipped_terminal"] is True
    assert res_term["created"] == 0

    # Active tender creates 2 reminders (bdc_sourcing + bdc_devis_upload)
    def _none_res():
        m = MagicMock()
        m.scalar_one_or_none.return_value = None
        return m

    def _list_res(rows):
        m = MagicMock()
        m.scalars.return_value.all.return_value = rows
        return m

    added_rows = []
    sess = AsyncMock()
    sess.add = MagicMock(side_effect=lambda r: added_rows.append(r))
    sess.execute = AsyncMock(side_effect=[_none_res(), _none_res(), _list_res(added_rows)])
    res = await arm_dossier_timeline_reminders(
        sess, tenant_id=tid, portal_id=436688, user_id=None, timeline=tl, tender_status="active", now_utc=now
    )
    assert res["created"] == 2
    assert len(added_rows) == 2
    assert all(r.idempotency_key.startswith(f"prep_tl:{tid}:436688:") for r in added_rows)


def test_p3_stage1_prompt_and_documentation_preserve_stage_and_source_category():
    from src.engine.v3.documentation import build_default_documentation_register
    from src.engine.v3.prompts import build_stage1_audit_system_prompt

    prompt = build_stage1_audit_system_prompt()
    assert '"milestones":' in prompt
    assert '"source_category":' in prompt
    assert '"stage":"bid_submission|provisional_award|pre_mobilisation|execution"' in prompt

    reg = build_default_documentation_register(
        source_type="ao",
        procurement_compliance={"applicable_procedure": "AO_OUVERT"},
        stage1_docs=[
            {"name": "Attestation visite des lieux", "reason": "RC Art. 7", "stage": "bid_submission", "source_category": "tender_specific", "responsible": "BIDDER"},
            {"name": "Attestation fiscale DGI", "reason": "Art. 43", "stage": "provisional_award", "source_category": "legal_rule", "responsible": "BIDDER"},
        ],
    )
    cond_names = {d["document_name"]: d for d in reg["conditional_eligibility_documents"]}
    awd_names = {d["document_name"]: d for d in reg["after_award_documents"]}
    assert "Attestation visite des lieux" in cond_names
    assert cond_names["Attestation visite des lieux"]["lifecycle_stage"] == "bid_submission"
    assert cond_names["Attestation visite des lieux"]["source_category"] == "tender_specific"
    assert "Attestation fiscale DGI" in awd_names
    assert awd_names["Attestation fiscale DGI"]["lifecycle_stage"] == "provisional_award"
    assert awd_names["Attestation fiscale DGI"]["source_category"] == "legal_rule"
