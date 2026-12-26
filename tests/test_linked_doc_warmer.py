"""Offline fault-injection tests for `linked_doc_warmer`."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
import zipfile

import pytest


def _make_fake_zip(name: str = "avis.pdf", body: bytes = b"%PDF-1.4 hello") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, body)
    return buf.getvalue()


class _FakeScalarResult:
    def __init__(self, val=None):
        self._val = val

    def scalar_one_or_none(self):
        return self._val

    def mappings(self):
        return self

    def first(self):
        return self._val

    def all(self):
        return self._val if isinstance(self._val, list) else []


class _FakeSession:
    def __init__(self, dup_chunks=None):
        self.sqls = []
        self.states = []
        self.dup_chunks = dup_chunks

    async def execute(self, stmt, params=None):
        s = str(stmt)
        self.sqls.append((s, params or {}))
        if "SET state =" in s and params and "state" in params:
            self.states.append(params["state"])
        if "SELECT chunks_indexed" in s:
            return _FakeScalarResult(self.dup_chunks)
        return _FakeScalarResult(None)

    async def commit(self):
        pass


def test_waf_or_captcha_payload_detection():
    from src.engine.linked_doc_warmer import is_waf_or_captcha_payload

    assert is_waf_or_captcha_payload(b"<!doctype html><html><body>Request Rejected by firewall</body></html>") is True
    assert is_waf_or_captcha_payload(b"<html><div class='g-recaptcha'></div></html>") is True
    assert is_waf_or_captcha_payload(b"%PDF-1.5 binary content captcha inside pdf") is False
    assert is_waf_or_captcha_payload(_make_fake_zip()) is False


@pytest.mark.asyncio
async def test_circuit_breaker_halts_subsequent_calls_on_403_and_captcha(tmp_path: Path):
    from src.engine.linked_doc_warmer import (
        STATE_WAF_PAUSED,
        clear_waf_circuit,
        is_waf_circuit_open,
        process_one_attachment_job,
    )

    await clear_waf_circuit()
    calls = {"n": 0}

    async def _dl_403(_url: str) -> bytes:
        calls["n"] += 1
        raise RuntimeError("HTTP 403 Forbidden")

    sess = _FakeSession()
    r1 = await process_one_attachment_job(
        sess,
        {"portal_id": 1001, "attachment_url": "/bdc/1001", "attempts": 1, "max_attempts": 3},
        downloader=_dl_403,
        cache_dir=tmp_path,
    )
    assert r1["state"] == STATE_WAF_PAUSED
    assert calls["n"] == 1
    assert (await is_waf_circuit_open())[0] is True

    # Second job MUST NOT hit the portal at all while circuit breaker is OPEN
    r2 = await process_one_attachment_job(
        sess,
        {"portal_id": 1002, "attachment_url": "/bdc/1002", "attempts": 1, "max_attempts": 3},
        downloader=_dl_403,
        cache_dir=tmp_path,
    )
    assert r2["state"] == STATE_WAF_PAUSED
    assert calls["n"] == 1  # ZERO additional HTTP calls!

    # CAPTCHA HTML also trips breaker
    await clear_waf_circuit()
    async def _dl_captcha(_url: str) -> bytes:
        return b"<html><body>Please verify you are human (hcaptcha)</body></html>"

    r3 = await process_one_attachment_job(
        sess,
        {"portal_id": 1003, "attachment_url": "/bdc/1003", "attempts": 1, "max_attempts": 3},
        downloader=_dl_captcha,
        cache_dir=tmp_path,
    )
    assert r3["state"] == STATE_WAF_PAUSED
    assert r3["reason"] == "captcha_html"
    assert (await is_waf_circuit_open())[0] is True
    await clear_waf_circuit()


@pytest.mark.asyncio
async def test_dead_link_tombstone_on_404(tmp_path: Path):
    from src.engine.linked_doc_warmer import (
        STATE_DEAD_LINK,
        clear_waf_circuit,
        process_one_attachment_job,
    )

    await clear_waf_circuit()

    async def _dl_404(_url: str) -> bytes:
        raise RuntimeError("HTTP 404 Not Found")

    sess = _FakeSession()
    res = await process_one_attachment_job(
        sess,
        {"portal_id": 432157, "attachment_url": "/bdc/432157", "attempts": 1, "max_attempts": 3},
        downloader=_dl_404,
        cache_dir=tmp_path,
    )
    assert res["state"] == STATE_DEAD_LINK
    assert res["reason"] == "http_404"


@pytest.mark.asyncio
async def test_sha256_dedupe_skips_re_ocr_and_happy_path_indexes(tmp_path: Path):
    from src.engine.linked_doc_warmer import (
        STATE_DOWNLOADED,
        STATE_EXTRACTING,
        STATE_INDEXED,
        clear_waf_circuit,
        process_one_attachment_job,
    )

    await clear_waf_circuit()
    zbytes = _make_fake_zip()

    async def _dl_ok(_url: str) -> bytes:
        return zbytes

    # 1. Duplicate SHA-256 skips extractor & indexer completely
    ext_mock = MagicMock()
    idx_mock = AsyncMock(return_value=4)
    sess_dup = _FakeSession(dup_chunks=5)
    r_dup = await process_one_attachment_job(
        sess_dup,
        {"portal_id": 2001, "attachment_url": "/bdc/2001", "attempts": 1, "max_attempts": 3},
        downloader=_dl_ok,
        extractor=ext_mock,
        indexer=idx_mock,
        cache_dir=tmp_path,
    )
    assert r_dup["state"] == STATE_INDEXED
    assert r_dup["deduped"] is True
    assert r_dup["chunks_indexed"] == 5
    ext_mock.assert_not_called()
    idx_mock.assert_not_awaited()

    # 2. Fresh file traverses DOWNLOADED -> EXTRACTING -> INDEXED_EMBEDDED
    sess_ok = _FakeSession(dup_chunks=None)
    r_ok = await process_one_attachment_job(
        sess_ok,
        {"portal_id": 2002, "attachment_url": "/bdc/2002", "attempts": 1, "max_attempts": 3},
        downloader=_dl_ok,
        extractor=ext_mock,
        indexer=idx_mock,
        cache_dir=tmp_path,
    )
    assert r_ok["state"] == STATE_INDEXED
    assert r_ok["chunks_indexed"] == 4
    assert STATE_DOWNLOADED in sess_ok.states
    assert STATE_EXTRACTING in sess_ok.states
    assert STATE_INDEXED in sess_ok.states
    ext_mock.assert_called_once()
    idx_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_claim_uses_skip_locked_and_reclaims_expired_leases():
    from src.engine.linked_doc_warmer import claim_next_attachment_job

    sess = _FakeSession()
    await claim_next_attachment_job(sess, worker_id="w1", lease_seconds=180)
    sql_text = sess.sqls[0][0]
    assert "FOR UPDATE SKIP LOCKED" in sql_text
    assert "lease_until < now()" in sql_text


def test_worker_and_jobs_route_registered():
    from pathlib import Path
    from src.api.routes.jobs import _TASK_META

    worker_src = Path("src/workers/arq_worker.py").read_text(encoding="utf-8")
    assert "task_warm_linked_documents" in worker_src
    assert "task_warm_linked_documents" in _TASK_META
