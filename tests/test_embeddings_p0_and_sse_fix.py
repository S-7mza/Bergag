"""Targeted unit tests for P0 vectorisation upgrades & SSE/ledger blockage fixes."""

from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.engine import embeddings


def test_get_genai_client_reuses_singleton():
    import sys

    embeddings._CLIENT_CACHE.clear()
    fake_client_a = object()
    fake_client_b = object()
    mock_client_cls = MagicMock(side_effect=[fake_client_a, fake_client_b])
    fake_genai = SimpleNamespace(Client=mock_client_cls)
    fake_google = SimpleNamespace(genai=fake_genai)
    with patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_genai}):
        c1 = embeddings._get_genai_client("key-1")
        c2 = embeddings._get_genai_client("key-1")
        c3 = embeddings._get_genai_client("key-2")
    assert c1 is fake_client_a
    assert c2 is fake_client_a
    assert c3 is fake_client_b
    assert mock_client_cls.call_count == 2
    embeddings._CLIENT_CACHE.clear()


@pytest.mark.asyncio
async def test_embed_query_cached_async_hits_redis_and_caches_miss():
    store: dict[str, str] = {}

    class _FakeRedis:
        async def get(self, k):
            return store.get(k)

        async def set(self, k, v, ex=None):
            store[k] = v

        async def aclose(self):
            return None

    fake_vec = [0.0] * embeddings.EMBEDDING_DIM
    fake_vec[0] = 1.0

    with patch("src.core.redis_bus.get_redis_client", new=AsyncMock(return_value=_FakeRedis())), \
         patch.object(embeddings, "embed_texts_async", new=AsyncMock(return_value=[fake_vec])) as mock_emb:
        v1 = await embeddings.embed_query_cached_async("Licences Claude Pro")
        v2 = await embeddings.embed_query_cached_async("  licences claude   pro ")

    assert v1 is not None and len(v1) == embeddings.EMBEDDING_DIM
    assert v2 is not None and v2[0] == 1.0
    assert mock_emb.await_count == 1
    assert len(store) == 1


@pytest.mark.asyncio
async def test_bulk_upsert_uses_single_unnest_statement_on_postgres():
    class _FakePgSession:
        def __init__(self):
            self.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
            self.calls = []

        async def execute(self, stmt, params):
            self.calls.append((str(stmt), params))

    vec = [0.0] * embeddings.EMBEDDING_DIM
    vec[0] = 1.0
    sess = _FakePgSession()
    n_t = await embeddings.bulk_upsert_tender_embeddings(sess, [(101, vec), (102, vec)])
    n_a = await embeddings.bulk_upsert_award_embeddings(sess, [("00000000-0000-0000-0000-000000000001", vec), ("00000000-0000-0000-0000-000000000002", vec)])

    assert n_t == 2 and n_a == 2
    assert len(sess.calls) == 2
    assert "unnest" in sess.calls[0][0].lower() and "update tenders" in sess.calls[0][0].lower()
    assert "unnest" in sess.calls[1][0].lower() and "update awards" in sess.calls[1][0].lower()


@pytest.mark.asyncio
async def test_task_sync_embeddings_respects_redis_lock():
    from src.workers import tasks

    class _BusyRedis:
        async def set(self, k, v, nx=False, ex=None):
            return False

        async def aclose(self):
            return None

    with patch("src.core.redis_bus.get_redis_client", new=AsyncMock(return_value=_BusyRedis())), \
         patch("src.engine.embeddings.embed_missing_offers_incremental", new=AsyncMock()) as mock_inc:
        res = await tasks.task_sync_embeddings({"job_id": "j1"})

    assert res == {"tenders": 0, "awards": 0, "skipped": "lock_busy"}
    assert mock_inc.await_count == 0


def test_send_agent_message_sse_does_not_hold_outer_db_dependency():
    from src.api.routes.agent_chat import send_agent_message_sse

    sig = inspect.signature(send_agent_message_sse)
    assert "session" not in sig.parameters


def test_ai_matching_persist_ledger_snapshots_dict(tmp_path):
    from src.engine.ai_matching_agent import AIAvisMatchingAgent

    agent = AIAvisMatchingAgent.__new__(AIAvisMatchingAgent)
    tid = "test-tenant"
    out_file = tmp_path / "ai_diagnoses.json"
    agent._tenant_caches = {tid: {"p:1": {"score": 80}}}
    agent._resolve_tid_str = MagicMock(return_value=tid)
    agent._ledger_path = MagicMock(return_value=out_file)

    agent._persist_ledger(tid)
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data == {"p:1": {"score": 80}}
    assert list(tmp_path.glob("*.tmp")) == []
