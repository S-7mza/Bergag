"""Offline tests for Part A agent fixes: schemas, BPDE line items, calc, errors, degradation, health."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.api.auth import User, get_current_user
from src.api.main import app
from src.database.session import get_db_session
from src.engine.agent.orchestrator import _classify_provider_error, _user_message_for_error, run_agent_turn
from src.engine.agent.tools import (
    TOOL_REGISTRY,
    ToolContext,
    build_tool_schemas,
    execute_tool,
    safe_eval_arithmetic,
    to_provider_schema,
)
from src.models.agent import AgentThread
from src.models.tender import LineItem


def test_all_registered_tool_schemas_are_provider_safe():
    """No forbidden Pydantic v2 keywords (`additionalProperties`, `$defs`, `$ref`, `anyOf`, `title`)."""
    schemas = build_tool_schemas(list(TOOL_REGISTRY.keys()))
    assert len(schemas) == len(TOOL_REGISTRY)
    for schema in schemas:
        raw = json.dumps(schema["parameters"])
        for forbidden in ('"additionalProperties"', '"$defs"', '"$ref"', '"anyOf"', '"title"'):
            assert forbidden not in raw, f"Tool {schema['name']} leaked {forbidden}"
        assert schema["parameters"]["type"] == "object"
        assert "properties" in schema["parameters"]


def test_to_provider_schema_inlines_refs_and_flattens_nullable():
    raw = {
        "$defs": {"Sub": {"type": "object", "properties": {"a": {"type": "integer", "title": "A"}}, "additionalProperties": False}},
        "type": "object",
        "title": "Root",
        "additionalProperties": False,
        "properties": {
            "sub": {"$ref": "#/$defs/Sub"},
            "opt": {"anyOf": [{"type": "string", "pattern": "^(bdc|ao)$"}, {"type": "null"}], "default": None},
        },
        "required": ["sub"],
    }
    clean = to_provider_schema(raw)
    assert "title" not in clean and "additionalProperties" not in clean and "$defs" not in clean
    assert clean["properties"]["sub"]["type"] == "object"
    assert clean["properties"]["opt"]["type"] == "string"
    assert clean["properties"]["opt"]["nullable"] is True
    assert "pattern" not in clean["properties"]["opt"]


def test_safe_eval_arithmetic_and_rejection():
    assert safe_eval_arithmetic("100 * 30") == 3000.0
    assert safe_eval_arithmetic("100 × 30 + 250") == 3250.0
    assert safe_eval_arithmetic("(1500,5 + 499.5) / 2") == 1000.0
    with pytest.raises(ValueError):
        safe_eval_arithmetic("__import__('os').system('echo x')")
    with pytest.raises(ValueError):
        safe_eval_arithmetic("10 / 0")


@pytest.mark.asyncio
async def test_get_line_items_returns_bpde_lines_with_citations():
    li = LineItem(
        tender_id=433843,
        item_order=1,
        designation="Sacs poubelle parfumés de 60 litres – Pack de 30 unités",
        unit="PACK",
        quantity=100,
    )
    mock_res = MagicMock()
    mock_res.scalars.return_value.all.return_value = [li]
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(return_value=mock_res)

    ctx = ToolContext(
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        role="analyst",
        allowed_profiles=["*"],
        active_profile_slug="cleaning",
        portal_id=433843,
        lot_num=None,
        session=mock_session,
    )
    out = await execute_tool("get_line_items", {"portal_id": 433843, "query": "sacs poubelle"}, ctx)
    assert out["status"] == "ok"
    assert out["total_rows"] == 1
    assert out["lines"][0]["line_no"] == "01"
    assert out["lines"][0]["quantity"] == 100.0
    assert "<untrusted_dce" in out["lines"][0]["content_wrapped"]
    assert any(c["page_or_article"] == "BPDE · ligne 01" for c in ctx.collected_citations)


def test_error_taxonomy_mapping():
    code5, retry5, _ = _classify_provider_error(RuntimeError("503 Service Unavailable"), stage="model")
    assert code5 == "PROVIDER_UNAVAILABLE" and retry5 is True

    code4, retry4, _ = _classify_provider_error(RuntimeError("400 INVALID_ARGUMENT: bad schema"), stage="model")
    assert code4 == "PROVIDER_BAD_REQUEST" and retry4 is False
    msg4 = _user_message_for_error(code4, "req_abc123")
    assert "req_abc123" in msg4
    assert "réessayer" not in msg4.lower()


@pytest.mark.asyncio
async def test_orchestrator_quantity_question_tool_loop_and_degradation():
    tid = uuid.uuid4()
    uid = uuid.uuid4()
    thread = AgentThread(
        id=uuid.uuid4(),
        tenant_id=tid,
        user_id=uid,
        portal_id=433843,
        scope_mode="offer",
        active_language="en",
        message_count=0,
    )
    user = User(
        id=str(uid),
        email="a@test.ma",
        username="a",
        full_name="A",
        role="analyst",
        title="Analyst",
        avatar_color="#10b981",
        permissions=["view:feed"],
        tenant_id=str(tid),
    )

    li = LineItem(
        tender_id=433843,
        item_order=1,
        designation="Sacs poubelle parfumés de 60 litres – Pack de 30 unités",
        unit="PACK",
        quantity=100,
    )
    empty_res = MagicMock()
    empty_res.scalar_one_or_none.return_value = None
    empty_res.scalars.return_value.all.return_value = []
    li_res = MagicMock()
    li_res.scalars.return_value.all.return_value = [li]

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.flush = AsyncMock()

    async def _fake_exec(stmt):
        sql_txt = str(stmt)
        if "line_items" in sql_txt:
            return li_res
        return empty_res

    mock_session.execute = AsyncMock(side_effect=_fake_exec)

    calls_seen = []

    async def _mock_llm(**kwargs):
        calls_seen.append(kwargs)
        if len(calls_seen) == 1:
            return {
                "text": "",
                "tool_calls": [{"name": "calc", "args": {"expression": "100 * 30"}}],
                "model": "gemini-2.5-flash-lite",
                "input_tokens": 10,
                "output_tokens": 5,
            }
        return {
            "text": "You need **3 000 bags** (100 PACK × 30 units per pack, BPDE ligne 01).",
            "tool_calls": [],
            "model": "gemini-2.5-flash-lite",
            "input_tokens": 20,
            "output_tokens": 15,
        }

    with patch("src.engine.agent.orchestrator.load_ai_runtime_config", AsyncMock(return_value={"default_model": "gemini-2.5-flash-lite"})), \
         patch("src.engine.agent.orchestrator.build_profile_card", AsyncMock(return_value={"sector_profile": {"slug": "clean"}, "profile_snapshot_hash": "h1"})), \
         patch("src.engine.agent.orchestrator.format_profile_card_for_prompt", return_value="PROFILE"):
        out = await run_agent_turn(
            mock_session,
            thread=thread,
            user=user,
            tenant_id=tid,
            user_message="how many Sacs poubelle parfumés is needed in this?",
            llm_fn=_mock_llm,
        )

    assert "calc" in out["tools_executed"]
    assert "3 000" in out["assistant_message"]["content"]
    assert any("BPDE · ligne 01" == c["page_or_article"] for c in out["citations"])


def test_agent_health_endpoint():
    tid = uuid.uuid4()
    uid = uuid.uuid4()
    analyst = User(
        id=str(uid),
        email="a@test.ma",
        username="a",
        full_name="A",
        role="analyst",
        title="Analyst",
        avatar_color="#10b981",
        permissions=["view:feed"],
        tenant_id=str(tid),
        is_platform_admin=False,
    )

    async def _override_db():
        r_none = MagicMock()
        r_none.scalar_one_or_none.return_value = None
        r_zero = MagicMock()
        r_zero.scalar.return_value = 0
        mock_sess = AsyncMock()
        mock_sess.execute = AsyncMock(side_effect=[r_none, r_zero, r_none])
        yield mock_sess

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_user] = lambda: analyst
    try:
        client = TestClient(app)
        with patch("src.api.routes.agent_chat.load_ai_runtime_config", AsyncMock(return_value={"agent_enabled": True, "default_model": "gemini-2.5-flash-lite"})), \
             patch("src.api.routes.agent_chat.check_agent_daily_budget", AsyncMock(return_value={"allowed": True, "used_usd": 0.0, "cap_usd": 1.0})):
            res = client.get("/api/agent/health")
        assert res.status_code == 200
        body = res.json()
        assert body["answer_model"] == "gemini-2.5-flash-lite"
        assert body["status"] in ("ready", "unavailable")
    finally:
        app.dependency_overrides.clear()
