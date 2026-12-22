"""Tests for Prompt 5: pre-submission audit, voice-only fix/decision/reminder flow, pack builder & recap."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import uuid

from src.engine.agent.actions import apply_action, create_proposal, mark_spoken, undo_action
from src.engine.agent.live_voice import LIVE_VOICE_ALLOWED_TOOLS
from src.engine.agent.submission_audit import (
    apply_set_reminder,
    build_submission_pack_zip,
    build_three_sentence_session_recap,
    compute_default_reminder_time,
    run_pre_submission_audit,
)
from src.engine.agent.tools import INTENT_TOOL_SUBSETS, TOOL_REGISTRY
from src.models.agent import AgentThread, DossierReminder
from src.models.preparation import TenderPreparation
from tests.test_agent_runtime_api import _make_session

TEST_TENANT_ID = uuid.UUID("11111111-2222-3333-4444-5555555555dd")


def _run(coro):
    return asyncio.run(coro)


def test_audit_returns_exact_three_seeded_blockers_with_fixes():
    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    deadline = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    res = run_pre_submission_audit(
        portal_id=433843,
        deadline_at=deadline,
        now=now,
        totals_by_doc={"devis": 30600, "acte": 30600, "excel": 29800},
        bordereau_lines=[{"line_no": 1, "unit_cost_ht": 100}, {"line_no": 2, "unit_cost_ht": 0}],
        evidence_items=[{"name": "Attestation CNSS", "expires_at": "2026-12-22"}],
    )
    assert res["status_label"] == "indicatif"
    assert res["claims_compliance"] is False
    assert len(res["not_checked"]) >= 2
    assert res["blocker_count"] == 3
    ids = {i["check_id"] for i in res["issues"]}
    assert ids == {"totals_mismatch", "unpriced_line", "expired_attestation"}
    for issue in res["issues"]:
        assert issue["severity"] == "blocker"
        assert issue.get("fix_proposal")
    assert res["spoken_summary"].endswith("Je corrige la première ?")
    assert res["deadline_casablanca"]["timezone"] == "Africa/Casablanca"


def test_voice_only_flow_audit_fix_decision_reminder_and_undo():
    _, session = _make_session()
    thread = AgentThread(id=uuid.uuid4(), tenant_id=TEST_TENANT_ID, user_id=uuid.uuid4(), title="Audit")
    session.add(thread)

    async def _go():
        # Step 1: Audit flags expired attestation
        audit = run_pre_submission_audit(
            portal_id=433843,
            deadline_at=datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc),
            now=datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
            evidence_items=[{"name": "Attestation fiscale", "expires_at": "2026-12-21"}],
        )
        assert audit["blocker_count"] == 1

        # Step 2: Fix 1 — update_checklist (tier 1) -> mark_spoken -> apply -> visible & undoable
        a1 = await create_proposal(
            session, tenant_id=TEST_TENANT_ID, thread_id=thread.id, user_id=uuid.uuid4(),
            kind="update_checklist", risk_tier=1,
            payload={"portal_id": 433843, "item": "Renouveler Attestation fiscale", "done": False},
            diff={"item": "Renouveler Attestation fiscale", "done": False},
        )
        await mark_spoken(session, a1.id)
        r1 = await apply_action(session, tenant_id=TEST_TENANT_ID, action_id=a1.id)
        assert r1["ok"] is True
        assert r1["status"] == "applied"

        # Step 3: Decision (tier 2) -> apply -> undoable
        a2 = await create_proposal(
            session, tenant_id=TEST_TENANT_ID, thread_id=thread.id, user_id=uuid.uuid4(),
            kind="set_decision", risk_tier=2,
            payload={
                "portal_id": 433843,
                "decision": "à étudier",
                "reason": "Attestation fiscale à renouveler",
                "suggested_decision": "à étudier",
                "suggested_confidence": "medium",
            },
            diff={"decision": "à étudier", "reason": "Attestation fiscale à renouveler"},
        )
        await mark_spoken(session, a2.id)
        r2 = await apply_action(session, tenant_id=TEST_TENANT_ID, action_id=a2.id)
        assert r2["ok"] is True
        assert r2["status"] == "applied"

        # Step 4: Reminder (tier 1) -> apply -> undoable
        a3 = await create_proposal(
            session, tenant_id=TEST_TENANT_ID, thread_id=thread.id, user_id=uuid.uuid4(),
            kind="set_reminder", risk_tier=1,
            payload={"portal_id": 433843, "when": "2026-12-24T12:00:00+00:00", "text": "Déposer le dossier"},
            diff={"when": "2026-12-24T12:00:00+00:00", "text": "Déposer le dossier"},
        )
        await mark_spoken(session, a3.id)
        r3 = await apply_action(session, tenant_id=TEST_TENANT_ID, action_id=a3.id)
        assert r3["ok"] is True
        assert r3["status"] == "applied"

        # Undo reminder (tier 1 <= 2)
        u3 = await undo_action(session, tenant_id=TEST_TENANT_ID, action_id=a3.id)
        assert u3["ok"] is True
        assert u3["status"] == "undone"

    _run(_go())


def test_reminder_casablanca_default_and_no_duplicate_on_replay():
    _, session = _make_session()
    dl = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    default_t = compute_default_reminder_time(dl)
    assert str(default_t.tzinfo) == "Africa/Casablanca"
    assert (dl - default_t).total_seconds() == 24 * 3600

    async def _go():
        _, first = await apply_set_reminder(
            session, tenant_id=TEST_TENANT_ID, portal_id=433843, user_id=uuid.uuid4(),
            when=default_t.isoformat(), text="Vérifier signatures",
        )
        assert first["replayed"] is False
        _, second = await apply_set_reminder(
            session, tenant_id=TEST_TENANT_ID, portal_id=433843, user_id=uuid.uuid4(),
            when=default_t.isoformat(), text="Vérifier signatures",
        )
        assert second["replayed"] is True
        assert second["reminder_id"] == first["reminder_id"]

    _run(_go())


def test_build_submission_pack_and_three_sentence_recap():
    pack = build_submission_pack_zip(
        portal_id=433843,
        files=[
            {"file_name": "declaration_honneur.docx", "content_bytes": b"decl"},
            {"file_name": "acte_engagement.docx", "content_bytes": b"acte"},
            {"file_name": "devis_final.xlsx", "content_bytes": b"xlsx"},
        ],
    )
    assert pack["ok"] is True
    assert pack["ready_slots"] == 3
    assert pack["total_slots"] == 5
    assert pack["bytes_size"] > 100
    assert any(s["status"] == "missing" for s in pack["slots"])

    _, session = _make_session()

    async def _go():
        rec = await build_three_sentence_session_recap(
            session,
            tenant_id=TEST_TENANT_ID,
            portal_id=433843,
            decided="À étudier",
            changed=["ligne 3 à 1 250 DH HT"],
            remaining=["attestation fiscale", "signatures"],
        )
        assert rec["saved_to_journal"] is True
        sentences = [s for s in rec["recap"].split(".") if s.strip()]
        assert len(sentences) == 3

    _run(_go())


def test_prompt5_tools_registered_and_allowlisted():
    for intent, tools in INTENT_TOOL_SUBSETS.items():
        assert len(tools) <= 5
    for name in ("pre_submission_audit", "build_submission_pack", "set_decision", "update_checklist", "set_reminder"):
        assert name in TOOL_REGISTRY
        assert name in LIVE_VOICE_ALLOWED_TOOLS
