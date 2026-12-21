"""Regression tests for SSE message persistence, UI card replay, and cross-page drawer state."""

from pathlib import Path
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.engine.agent.orchestrator import _serialize_message, run_agent_turn
from src.models import AgentMessage, AgentThread, Base, DBUser, Tenant


class _CountingAsyncSession:
    def __init__(self, s: Session):
        self._s = s
        self.commit_count = 0

    async def execute(self, stmt):
        return self._s.execute(stmt)

    def add(self, obj):
        self._s.add(obj)

    async def flush(self):
        self._s.flush()

    async def commit(self):
        self._s.commit()
        self.commit_count += 1

    async def rollback(self):
        self._s.rollback()


def _setup():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    raw = Session(engine)
    sess = _CountingAsyncSession(raw)
    tenant = Tenant(id=uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"), slug="t1", company_name="Test Co")
    user = DBUser(
        id=uuid.UUID("bbbbbbbb-1111-2222-3333-444444444444"),
        tenant_id=tenant.id,
        email="u@test.ma",
        username="utest",
        full_name="Test User",
        password_hash="x",
        role="admin",
    )
    thread = AgentThread(tenant_id=tenant.id, user_id=user.id, scope_mode="general", title="T")
    raw.add_all([tenant, user, thread])
    raw.commit()
    return engine, raw, sess, tenant, user, thread


@pytest.mark.asyncio
async def test_orchestrator_commits_assistant_reply_and_ui_cards():
    engine, raw, sess, tenant, user, thread = _setup()
    try:
        async def _cls(_s, _u):
            return {"scope": "in", "intent": "app_help", "language": "fr", "script": "latin", "confidence": 0.95}

        async def _llm(**_kw):
            return {"text": "Voici votre réponse.", "model": "gemini-2.5-flash-lite", "input_tokens": 10, "output_tokens": 5}

        res = await run_agent_turn(
            sess,
            thread=thread,
            user=user,
            tenant_id=tenant.id,
            user_message="comment fonctionne Bergag ?",
            classifier_fn=_cls,
            llm_fn=_llm,
        )
        # Must commit BOTH user_row AND final assistant reply (>= 2 commits!)
        assert sess.commit_count >= 2
        assert res["assistant_message"]["status"] == "done"
        assert "ui_cards" in res["assistant_message"]

        reloaded = raw.query(AgentMessage).filter_by(thread_id=thread.id, role="assistant").one()
        ser = _serialize_message(reloaded)
        assert ser["content"] == "Voici votre réponse."
        assert isinstance(ser.get("ui_cards"), dict)
    finally:
        raw.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_orchestrator_commits_refusal_and_error_turns():
    engine, raw, sess, tenant, user, thread = _setup()
    try:
        async def _out(_s, _u):
            return {"scope": "out", "intent": "other", "language": "fr", "script": "latin", "confidence": 0.99}

        res_ref = await run_agent_turn(
            sess,
            thread=thread,
            user=user,
            tenant_id=tenant.id,
            user_message="recette de couscous",
            classifier_fn=_out,
        )
        assert sess.commit_count >= 2
        assert res_ref["assistant_message"]["status"] == "refused"

        prev_commits = sess.commit_count

        async def _in(_s, _u):
            return {"scope": "in", "intent": "app_help", "language": "fr", "script": "latin", "confidence": 0.95}

        async def _boom(**_kw):
            raise RuntimeError("simulated provider outage")

        res_err = await run_agent_turn(
            sess,
            thread=thread,
            user=user,
            tenant_id=tenant.id,
            user_message="aide moi sur Bergag",
            classifier_fn=_in,
            llm_fn=_boom,
        )
        assert sess.commit_count >= prev_commits + 2
        assert res_err["assistant_message"]["status"] == "error"
    finally:
        raw.close()
        engine.dispose()


def test_agent_chat_js_persists_open_state_and_context_switch_and_ui_replay():
    js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    assert 'OPEN_STATE_KEY = "bergag_agent_open"' in js
    assert 'LAST_PORTAL_KEY = "bergag_agent_last_portal_id"' in js
    assert "showContextSwitchBanner" in js
    assert "readOpenState" in js and "persistOpenState" in js
    assert "restoreOpenStateIfNeeded" in js and 'addEventListener("pageshow"' in js
    assert "pushHistory: false" in js
    assert "m.ui_cards" in js

    route_src = Path("src/api/routes/agent_chat.py").read_text(encoding="utf-8")
    assert "tenant_db_session(tenant_id" in route_src
    assert 'case((AgentMessage.role == "user", 0), else_=1)' in route_src
