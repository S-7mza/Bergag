import asyncio
import sys
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts.run_jal_archive_wave import (
    _AdaptivePortalGate,
    _is_rate_limit_signal,
    fast_native_pdf_text,
    run_wave,
)


def test_is_rate_limit_signal():
    assert _is_rate_limit_signal(status_code=403) is True
    assert _is_rate_limit_signal(status_code=429) is True
    assert _is_rate_limit_signal(status_code=503) is True
    assert _is_rate_limit_signal(status_code=200) is False
    assert _is_rate_limit_signal(error_text="ReadTimeout: timed out") is True
    assert _is_rate_limit_signal(error_text="F5 WAF challenge") is True
    assert _is_rate_limit_signal(error_text="ConnectionRefusedError") is False


@pytest.mark.asyncio
async def test_adaptive_portal_gate_clamps_and_backs_off():
    gate = _AdaptivePortalGate(initial_concurrency=10, initial_sleep_s=0.3, max_concurrency=4)
    assert gate.concurrency == 4

    # Fewer than 10 observations should not trigger backoff
    for _ in range(9):
        assert await gate.record(rate_limited=False) is None

    # 10th observation is rate-limited (1/10 = 10% > 2%) -> step down 4 -> 3, sleep 0.3 -> 0.6
    step = await gate.record(rate_limited=True)
    assert step == (4, 3, 0.6)
    assert gate.concurrency == 3
    assert gate.sleep_s == 0.6
    assert gate.backoff_events == 1

    # Next 10 clean responses keep concurrency stable
    for _ in range(10):
        assert await gate.record(rate_limited=False) is None
    assert gate.concurrency == 3


def test_fast_native_pdf_text_skips_pypdf_when_fitz_present():
    fake_fitz = MagicMock()
    fake_fitz.open.side_effect = RuntimeError("corrupt xref")
    fake_pypdf = MagicMock()

    with patch.dict(sys.modules, {"fitz": fake_fitz, "pypdf": fake_pypdf}):
        txt, usable = fast_native_pdf_text(b"%PDF-1.4 corrupt")

    assert txt == ""
    assert usable is False
    fake_pypdf.PdfReader.assert_not_called()


@pytest.mark.asyncio
async def test_streaming_pipeline_flushes_before_last_fetch_finishes(tmp_path):
    rows = [
        {
            "award_id": str(uuid.uuid4()),
            "tender_id": 10001070000 + i,
            "ref_consultation": 1070000 + i,
            "reference": f"REF-{i}/2026",
            "buyer_name": "MINISTERE TEST",
            "buyer_family": "ministere_test",
            "lots_count": 0,
            "portal_detail_url": f"https://example.test/{i}",
        }
        for i in range(4)
    ]

    last_fetch_finished = asyncio.Event()
    flushed_before_last_fetch = []
    persisted_no_pdf = []
    persisted_tids = []

    async def fake_fetch_one(client, hc, r, *, pdf_dir, gate):
        tid = r["tender_id"]
        if tid == 10001070003:
            # Delay the final fetch so earlier items must already extract & flush
            await asyncio.sleep(0.15)
            last_fetch_finished.set()
            return {**r, "has_pdf": False, "fetch_error": "HTTP 503", "native_text": "", "native_usable": False}
        if tid == 10001070002:
            return {**r, "has_pdf": False, "fetch_error": None, "native_text": "", "native_usable": False}
        return {
            **r,
            "has_pdf": True,
            "pdf_url": f"https://example.test/{tid}.pdf",
            "pdf_sha256": f"sha_{tid}",
            "pdf_bytes": b"%PDF-1.4 test",
            "pdf_local_path": None,
            "native_text": "",
            "native_usable": False,
            "fetch_error": None,
        }

    async def fake_vision(**kwargs):
        await asyncio.sleep(0.01)
        return {
            "record": {
                "doc_type": "resultat_definitif",
                "outcome": "attribue",
                "winner_names": ["ACME MAROC"],
                "amount_mad": 120000.0,
                "tax_basis": "ttc",
                "award_date": "2026-12-20",
            },
            "input_tokens": 100,
            "output_tokens": 20,
            "cost_usd": 0.001,
        }

    async def fake_persist(pending_ext, pending_np, *, model, prompt_version, apply_db, stats):
        flushed_before_last_fetch.append(not last_fetch_finished.is_set())
        for ar in pending_ext:
            persisted_tids.append(ar["item"]["tender_id"])
            stats["saved_to_ao_jal_extractions"] += 1
        for np_id in pending_np:
            persisted_no_pdf.append(np_id)
            stats["no_pdf_marked"] += 1
        return bool(pending_ext)

    fake_session = AsyncMock()
    ex_res = MagicMock()
    ex_res.all.return_value = []
    fake_session.execute = AsyncMock(return_value=ex_res)
    fake_session.commit = AsyncMock()
    fake_session.__aenter__ = AsyncMock(return_value=fake_session)
    fake_session.__aexit__ = AsyncMock(return_value=None)

    fake_client = MagicMock()
    fake_client._get_client = AsyncMock(return_value=MagicMock())
    fake_client.close = AsyncMock()

    report_file = tmp_path / "wave_report.json"
    with patch("scripts.run_jal_archive_wave._select_wave_rows", new=AsyncMock(return_value=rows)), \
         patch("scripts.run_jal_archive_wave.async_session_factory", return_value=fake_session), \
         patch("scripts.run_jal_archive_wave.PortalHttpClient", return_value=fake_client), \
         patch("scripts.run_jal_archive_wave._fetch_one_pdf", side_effect=fake_fetch_one), \
         patch("scripts.run_jal_archive_wave.ask_jal_enriched_vision", side_effect=fake_vision), \
         patch("scripts.run_jal_archive_wave._persist_micro_batch", side_effect=fake_persist), \
         patch("src.core.redis_bus.invalidate_radar_caches", new=AsyncMock()):
        stats = await run_wave(
            limit=4,
            save_pdfs=False,
            apply_db=True,
            fetch_concurrency=4,
            fetch_sleep=0.01,
            extract_concurrency=4,
            flush_every=2,
            report_path=str(report_file),
        )

    assert stats["pipeline"] == "streaming_3stage_v1"
    assert stats["fetch_errors"] == 1
    assert stats["no_pdf"] == 1
    assert stats["no_pdf_marked"] == 1
    assert stats["saved_to_ao_jal_extractions"] == 2
    assert set(persisted_tids) == {10001070000, 10001070001}
    assert persisted_no_pdf == [(rows[2]["award_id"], "jal_no_pdf")]
    # Key streaming invariant: at least one micro-batch flushed BEFORE the last fetch finished!
    assert any(flushed_before_last_fetch), f"expected streaming flush before final fetch, got {flushed_before_last_fetch}"
    assert report_file.exists()


@pytest.mark.asyncio
async def test_vision_retries_with_16384_minified_on_truncated_json():
    from types import SimpleNamespace
    from src.ingestion.ao.jal_teacher import ask_jal_enriched_vision

    calls = []

    async def fake_generate_content(*, model, contents, config):
        calls.append({"max_output_tokens": config.max_output_tokens, "prompt": contents[1]})
        if len(calls) == 1:
            return SimpleNamespace(
                text='{"results": [{"index": 1, "outcome": "attribue", "lots": [{"lot_no": 1',
                usage_metadata=SimpleNamespace(prompt_token_count=1200, candidates_token_count=8192),
            )
        return SimpleNamespace(
            text='{"results":[{"index":1,"outcome":"attribue","winner_names":["LABO TEST"],"amount_mad":250000.0,"tax_basis":"ttc"}]}',
            usage_metadata=SimpleNamespace(prompt_token_count=1250, candidates_token_count=1100),
        )

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_content)
    fake_genai = MagicMock()
    fake_genai.Client.return_value = fake_client
    fake_types = MagicMock()
    fake_types.Part.from_bytes.return_value = "pdf_part"
    fake_types.GenerateContentConfig.side_effect = lambda **kw: SimpleNamespace(**kw)
    fake_genai.types = fake_types

    with patch.dict(sys.modules, {"google": MagicMock(genai=fake_genai), "google.genai": fake_genai, "google.genai.types": fake_types}):
        res = await ask_jal_enriched_vision(
            tender_id=10001072372,
            reference="REF/CHU",
            pdf_bytes=b"%PDF-1.4 huge",
            api_key="test-key",
        )

    assert len(calls) == 2
    assert calls[0]["max_output_tokens"] == 8192
    assert calls[1]["max_output_tokens"] == 16384
    assert "MINIFIED" in calls[1]["prompt"]
    assert res["record"]["outcome"] == "attribue"
    assert res["record"]["winner_names"] == ["LABO TEST"]
    assert res["input_tokens"] == 2450
    assert res["output_tokens"] == 9292
