"""Phase 1 tests: single-flight SHA-256 PDF cache, Gemini native PDF batches + fallback,
document_grounder JSON retry, INCOMPLETE gate on mandatory doc failure, and mobile UX honesty guards.
"""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pypdf
import pytest

from src.api.routes.ao_brief import classify_dce_file_priority, slice_extracted_result_for_prompt
from src.engine.v3.document_grounder import ground_required_documents_from_pdfs
from src.engine.v3.gates import evaluate_release_gates
from src.scraper import attachment_worker as aw
from src.scraper.gemini_pdf_reader import extract_scanned_pdf_with_gemini, needs_scanned_pdf_reader


def _make_blank_pdf(pages: int) -> bytes:
    w = pypdf.PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=595, height=842)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_needs_scanned_pdf_reader_detects_blank_scan():
    pdf = _make_blank_pdf(3)
    is_scan, n_pg = needs_scanned_pdf_reader(pdf)
    assert is_scan is True
    assert n_pg == 3


def test_gemini_pdf_batches_progress_and_tesseract_fallback():
    pdf = _make_blank_pdf(7)
    progress_events = []
    calls = []

    async def fake_batch_caller(batch_bytes, start_0, end_0, attempt):
        calls.append((start_0, end_0, attempt))
        if start_0 == 5:
            # Force empty response on both attempts -> must trigger fallback OCR
            return {"text": "", "in_tokens": 500, "out_tokens": 0, "think_tokens": 0, "finish_reason": "STOP"}
        return {
            "text": json.dumps({
                "doc_type": "rc",
                "pages": [
                    {"page_in_batch": i + 1, "text": f"Contenu page {start_0 + i + 1}"}
                    for i in range(end_0 - start_0)
                ],
            }),
            "in_tokens": 2800,
            "out_tokens": 600,
            "think_tokens": 0,
            "finish_reason": "STOP",
        }

    def fake_fallback(batch_bytes, fname, start_0, end_0):
        return f"--- Page {start_0 + 1} ---\nOCR fallback {start_0 + 1}-{end_0}"

    res = asyncio.run(
        extract_scanned_pdf_with_gemini(
            pdf,
            "scan.pdf",
            batch_size=5,
            concurrency=2,
            progress_cb=lambda f, d, t: progress_events.append((d, t)),
            batch_caller=fake_batch_caller,
            fallback_ocr_fn=fake_fallback,
        )
    )
    assert res["pages_total"] == 7
    assert res["doc_type"] == "rc"
    assert res["fallback_batches"] == 1
    assert res["reader"] == "gemini_pdf+tesseract_fallback"
    assert "Contenu page 1" in res["text"]
    assert "OCR fallback 6-7" in res["text"]
    assert progress_events[-1][0] == 7
    assert progress_events[-1][1] == 7
    # Batch 5-7 retried twice before fallback
    assert len([c for c in calls if c[0] == 5]) == 2


def test_attachment_worker_single_flight_pdf_cache(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(aw, "PDF_TEXT_CACHE_DIR", tmp_path)
    pdf = _make_blank_pdf(2)
    worker = aw.AttachmentWorker()
    unlock_calls = []

    def slow_extract(pdf_bytes, filename, use_cache=True, allow_ocr=True):
        unlock_calls.append(filename)
        time.sleep(0.08)
        ef = aw.ExtractedFile(
            filename=filename,
            extension="pdf",
            text="--- Page 1 ---\nRC cached text",
            is_scanned=True,
            ocr_applied=True,
            pages_total=2,
            pages_read=2,
            doc_type="rc",
            reader="gemini_pdf",
        )
        worker._write_pdf_cache(pdf_bytes, ef)
        return ef

    monkeypatch.setattr(worker, "_extract_pdf_unlocked", slow_extract)
    results = []

    def run_one():
        results.append(worker._extract_pdf(pdf, "scan.pdf", use_cache=True, allow_ocr=True))

    t1 = threading.Thread(target=run_one)
    t2 = threading.Thread(target=run_one)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(unlock_calls) == 1
    assert len(results) == 2
    assert results[0].doc_type == "rc"
    assert results[1].reader == "gemini_pdf"


def test_slice_extracted_result_respects_doc_type_for_generic_filename():
    prio, role = classify_dce_file_priority(
        "Numérisation couleur rapide vers un fichier PDF_4_20261215.PDF",
        source_type="ao",
        doc_type="rc",
    )
    assert prio == 1
    assert role == "RC / Avis"

    fake_result = SimpleNamespace(
        files=[
            aw.ExtractedFile(
                filename="Numérisation_4.PDF",
                extension="pdf",
                text="Article 9 : Dossier administratif. Caution provisoire 24 000 DH.",
                doc_type="rc",
                reader="gemini_pdf",
                pages_total=17,
                pages_read=17,
            )
        ]
    )
    bundle = slice_extracted_result_for_prompt(fake_result, zip_name="t.zip", max_chars=20000, source_type="ao")
    assert len(bundle["files_included"]) == 1
    assert bundle["files_included"][0]["doc_type"] == "rc"
    assert bundle["files_included"][0]["pages_total"] == 17


def test_document_grounder_retries_on_json_error_and_gates_mark_incomplete():
    dce_bundle = {
        "files_included": [
            {
                "filename": "Numérisation_4.PDF",
                "doc_type": "rc",
                "text": "Article 9 : Dossier administratif. Déclaration sur l'honneur. Cautionnement provisoire.",
            }
        ]
    }
    attempts = []

    async def fail_then_ok(**kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise json.JSONDecodeError("Expecting ',' delimiter", "{", 1)
        return {
            "parsed": {
                "documents": [
                    {
                        "document_name": "Déclaration sur l'honneur",
                        "document_category": "submission",
                        "requirement_status": "MANDATORY_AT_SUBMISSION",
                        "mandatory_reason": "Exigé par RC Art. 9",
                        "responsible_party": "BIDDER",
                        "source_document": "Numérisation_4.PDF",
                        "legal_article": "RC Art. 9",
                        "elimination_risk": True,
                        "evidence_quote": "Déclaration sur l'honneur",
                    }
                ]
            },
            "cost_usd": 0.001,
            "latency_ms": 1200,
            "model": "gemini-3.5-flash-lite",
        }

    ok_res = asyncio.run(
        ground_required_documents_from_pdfs(
            source_type="ao",
            title="Plateforme IA",
            dce_bundle=dce_bundle,
            stage_caller=fail_then_ok,
        )
    )
    assert ok_res["status"] == "ok"
    assert len(ok_res["documents"]) == 1
    assert len(attempts) == 2

    async def always_fail(**kwargs):
        raise json.JSONDecodeError("Expecting ',' delimiter", "{", 1)

    err_res = asyncio.run(
        ground_required_documents_from_pdfs(
            source_type="ao",
            title="Plateforme IA",
            dce_bundle=dce_bundle,
            stage_caller=always_fail,
        )
    )
    assert err_res["status"] == "error"

    base_report = {
        "meta": {"portal_id": 10001073457},
        "opportunity": {"submission_deadline": "2027-01-12T10:00:00+00:00"},
        "pricing_limits": {
            "regulation_regime": "decree_2_22_431",
            "award_mode": "mieux_disante",
            "legal_low_ttc": 900000.0,
            "hard_ceiling_ttc": 1440000.0,
            "estimation_mad_ttc": 1200000.0,
            "bpde_lines": [{"ref": "1", "qty": 1, "pu_ht": 800000, "pu_source": "manual_quote"}],
            "bpde_cost_rollup": {"complete": True, "all_user_quoted": True},
        },
        "commercial_analysis": {
            "recommended_price": {"selling_price_ht": 950000.0, "selling_price_ttc": 1140000.0, "full_cost_ht": 800000.0},
        },
        "decision": {"verdict": "GO_WITH_CONDITIONS", "conditions_to_go": []},
    }
    gates = evaluate_release_gates(
        base_report,
        archive_coverage={"unread_zip_files": [], "unsupported_files": []},
        request_spans={"payload_sha256": "abc"},
        doc_verification_status="FAILED",
        doc_verification_error=err_res["error"],
    )
    assert gates["publication_status"] == "INCOMPLETE"
    assert gates["gates"]["G3"]["status"] == "FAIL"
    assert "doc_verification_failed" in gates["gates"]["G3"]["assertions_failed"]


def test_mobile_wizard_honesty_and_single_poller_guards():
    js = Path("src/api/static/js/components/radar_dossiers.js").read_text(encoding="utf-8")
    tpl = Path("src/api/templates/partials/expert_prompt_tools.html").read_text(encoding="utf-8")

    # Single poller in uploadDceZip
    upload_idx = js.index("async uploadDceZip(")
    upload_chunk = js[upload_idx : upload_idx + 2400]
    assert "else if (this.pollOcrStatus)" in upload_chunk

    # Failed auto run never marked complete
    assert "const ok = await this.runAutoAnalysis();" in js
    assert "this.fullAnalysisStep = 'failed';" in js

    # Honest Step 1 checkmark & no internal jargon / truncation in Step 2
    assert "ocrStatus?.status === 'ready'" in tpl
    assert "4+1" not in tpl
    assert "Mostachar v3.0" not in tpl
    assert "Mode manuel (Admin)" in tpl
    assert "$store.app.user?.role === 'admin' && manualModeOpen && !aiAutoRunning" in tpl


def test_ai_auto_route_signature_uses_background_tasks():
    from src.api.routes.ai_auto import router

    route = next(r for r in router.routes if getattr(r, "path", "") == "/api/tenders/{portal_id}/ai-auto/run")
    dep_names = [d.name for d in route.dependant.query_params]
    assert "background_tasks" not in dep_names
