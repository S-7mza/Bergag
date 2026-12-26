"""Comprehensive tests for Agent notification programming, Voice tools, and hidden-first /app Agent."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.engine.agent.actions import ACTION_HANDLERS, UNDO_HANDLERS, build_spoken_summary
from src.engine.agent.gate import evaluate_tier0
from src.engine.agent.live_voice import LIVE_VOICE_ALLOWED_TOOLS, LIVE_VOICE_CORE_TOOLS
from src.engine.agent.notification_tools import (
    apply_cancel_reminder,
    apply_create_notification_rule,
    apply_update_notification_prefs,
    apply_watch_entity,
    compute_reminder_time_from_hours,
    undo_cancel_reminder,
    undo_create_notification_rule,
    undo_update_notification_prefs,
    undo_watch_entity,
)
from src.engine.agent.submission_audit import apply_set_reminder
from src.engine.agent.tools import INTENT_TOOL_SUBSETS, TOOL_REGISTRY
from src.models.agent import DossierReminder
from src.models.base import Base
from src.models.notification import EntityWatch, NotificationPreference, NotificationRule
from src.models.tenant import Tenant
from src.models.user import User


@pytest.mark.parametrize(
    "msg",
    [
        "Préviens-moi dès que cet AO est attribué et dis-moi qui a gagné",
        "اش هذه الصفقه هادي دوز يجيني شكون شكون داها بالضبط صيفط لي نوتيفيكاسيون فسيستيم شكون داها",
        "Programme un rappel 48h avant la date limite de ce BDC",
        "Rappelle-moi 2 semaines avant la clôture de renouveler mon attestation CNSS",
        "Crée une alerte pour tous les BDC cybersécurité à Rabat sous 400 000 DH",
        "Alerte-moi dès que le CHU Ibn Sina publie un nouveau marché",
        "Préviens-moi quand ETAFAT gagne un AO",
        "Montre mes rappels programmés et annule le rappel #435037",
        "fakkerni 9bel deadline b nhar",
        "Notify me when this tender closes",
    ],
)
def test_tier0_routes_all_multilingual_notification_prompts(msg: str) -> None:
    d = evaluate_tier0(msg)
    assert d is not None, f"Expected Tier 0 match for {msg!r}"
    assert d.scope == "in"
    assert d.intent == "notifications", f"Expected notifications for {msg!r}, got {d.intent}"


def test_tool_reachability_text_and_voice_no_dupes() -> None:
    notif_tools = (
        "watch_entity",
        "set_reminder",
        "cancel_reminder",
        "list_dossier_reminders",
        "list_notification_watches",
        "propose_notification_watch",
        "update_notification_preferences",
    )
    for tn in notif_tools:
        assert tn in TOOL_REGISTRY, f"{tn} missing from TOOL_REGISTRY"
        assert tn in INTENT_TOOL_SUBSETS["notifications"], f"{tn} missing from notifications subset"
        assert tn in LIVE_VOICE_ALLOWED_TOOLS, f"{tn} missing from LIVE_VOICE_ALLOWED_TOOLS"
        assert tn in LIVE_VOICE_CORE_TOOLS, f"{tn} missing from LIVE_VOICE_CORE_TOOLS"

    assert len(LIVE_VOICE_ALLOWED_TOOLS) == len(set(LIVE_VOICE_ALLOWED_TOOLS))
    assert len(LIVE_VOICE_CORE_TOOLS) == len(set(LIVE_VOICE_CORE_TOOLS))
    assert "set_reminder" in INTENT_TOOL_SUBSETS["documents_qa"]

    for kind in (
        "set_reminder",
        "cancel_reminder",
        "watch_entity",
        "create_notification_rule",
        "update_notification_prefs",
    ):
        assert kind in ACTION_HANDLERS
        assert kind in UNDO_HANDLERS
        s = build_spoken_summary(kind, {"text": "test", "entity_label": "AO #1", "name": "Alerte X", "portal_id": 123})
        assert s and "Annexe A" not in s


def test_compute_reminder_time_from_hours() -> None:
    now = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    dl = now + timedelta(days=5)
    target, clamped = compute_reminder_time_from_hours(dl, 48, now=now)
    assert clamped is False
    assert abs((dl - target).total_seconds() - 48 * 3600) < 2

    past_dl = now + timedelta(hours=1)
    target2, clamped2 = compute_reminder_time_from_hours(past_dl, 48, now=now)
    assert clamped2 is True
    assert target2 > now


@pytest.mark.asyncio
async def test_notification_action_handlers_apply_and_undo_lifecycle() -> None:
    from unittest.mock import AsyncMock, MagicMock

    def _res(val):
        m = MagicMock()
        m.scalar_one_or_none.return_value = val
        m.scalars.return_value.all.return_value = val if isinstance(val, list) else ([] if val is None else [val])
        return m

    tid = uuid.uuid4()
    uid = uuid.uuid4()
    user_obj = User(id=uid, tenant_id=tid, email="buyer@test.ma", full_name="Buyer", role="admin")

    # 1. set_reminder with offset_hours=48 -> cancel_reminder -> undo
    added: list = []
    s = AsyncMock()
    s.add = MagicMock(side_effect=lambda obj: added.append(obj))
    s.delete = AsyncMock()
    s.flush = AsyncMock()
    s.execute.side_effect = [_res(None)]
    dl = (datetime.now(timezone.utc) + timedelta(days=4)).isoformat()
    _b, after_r = await apply_set_reminder(
        s,
        tenant_id=tid,
        portal_id=436726,
        user_id=uid,
        when=None,
        text="Vérifier BPDE",
        deadline_at=dl,
        offset_hours=48,
    )
    assert after_r["portal_id"] == 436726
    rem_row = added[-1]
    assert isinstance(rem_row, DossierReminder)
    assert rem_row.status == "scheduled"

    s.execute.side_effect = [_res(rem_row), _res(rem_row)]
    bef_c, after_c = await apply_cancel_reminder(s, tenant_id=tid, reminder_id=after_r["reminder_id"])
    assert after_c["cancelled_count"] == 1
    assert rem_row.status == "cancelled"
    await undo_cancel_reminder(s, before_snapshot=bef_c)
    assert rem_row.status == "scheduled"

    # 2. watch_entity (tender) -> undo deletes
    added.clear()
    s.execute.side_effect = [_res(user_obj), _res(None)]
    bef_w, after_w = await apply_watch_entity(
        s,
        tenant_id=tid,
        user_id=uid,
        entity_type="tender",
        entity_key="436726",
        entity_label="AO #436726",
        watch_action="follow",
    )
    assert after_w["entity_key"] == "436726"
    w_row = added[-1]
    assert isinstance(w_row, EntityWatch)
    s.execute.side_effect = [_res(w_row)]
    await undo_watch_entity(s, before_snapshot=bef_w)
    s.delete.assert_awaited_with(w_row)

    # 3. create_notification_rule -> undo deletes
    added.clear()
    s.execute.side_effect = [_res(user_obj)]
    bef_n, after_n = await apply_create_notification_rule(
        s,
        tenant_id=tid,
        user_id=uid,
        rule_payload={
            "name": "Cyber Rabat",
            "source_types": ["bdc"],
            "include_keywords": ["cyber"],
            "regions": ["Rabat"],
            "max_estimation_mad": 400000,
            "grouping_mode": "instant",
        },
    )
    assert after_n["name"] == "Cyber Rabat"
    r_row = added[-1]
    assert isinstance(r_row, NotificationRule)
    s.execute.side_effect = [_res(r_row)]
    await undo_create_notification_rule(s, before_snapshot=bef_n)
    s.delete.assert_awaited_with(r_row)

    # 4. update_notification_prefs -> undo deletes newly created pref
    added.clear()
    s.execute.side_effect = [_res(user_obj), _res(None)]
    bef_p, after_p = await apply_update_notification_prefs(
        s,
        tenant_id=tid,
        user_id=uid,
        updates={"quiet_start": "21:00", "digest_hour": 9, "email_instant_enabled": False},
    )
    assert after_p["updated"]["digest_hour"] == 9
    p_row = added[-1]
    assert isinstance(p_row, NotificationPreference)
    s.execute.side_effect = [_res(p_row)]
    await undo_update_notification_prefs(s, before_snapshot=bef_p)
    s.delete.assert_awaited_with(p_row)


def test_agent_chat_js_and_home_default_closed_markers() -> None:
    js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    assert "Rappel programmé — Confirmation" in js
    assert "Veille & alertes — Confirmation" in js
    assert "Nouvelle règle d'alerte — Confirmation" in js
    assert "ui.action_proposals" in js
    assert 'root.dataset.defaultClosed === "1"' in js

    drawer = Path("src/api/templates/partials/agent_chat_drawer.html").read_text(encoding="utf-8")
    assert "data-default-closed=" in drawer

    idx = Path("src/api/templates/index.html").read_text(encoding="utf-8")
    assert "<!-- AGENT_DRAWER_PLACEHOLDER -->" in idx

    main_py = Path("src/api/main.py").read_text(encoding="utf-8")
    assert "agent_default_closed=True" in main_py
