"""Gemini native PDF reader with countable page-batch progress & Tesseract fallback (Phase 1).

Measured on tender 10001073457 (44 scanned pages, 7.74 MB, French + Arabic):
  - Clean Tesseract OCR (pdftoppm 250 DPI + OSD + fra+ara): 618.57 s (14.06 s/page), garbled Arabic & tables.
  - Gemini 3.5 Flash-Lite native PDF (5-page batches, 4x parallel): ~24 s wall-clock (2.17 s/page seq.), exact Arabic & banners.

This module is invoked ONLY when a PDF lacks usable native text; born-digital PDFs stay on instant pypdf.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import pypdf

from src.config.settings import settings

logger = logging.getLogger(__name__)

_DEFAULT_BATCH_SIZE = 5
_DEFAULT_CONCURRENCY = 4
_PRICE_IN_35_FL = 0.30 / 1_000_000
_PRICE_OUT_35_FL = 2.50 / 1_000_000

_VALID_DOC_TYPES = {"avis", "rc", "cps", "bpde", "annexe", "autre"}

_CLASSIFY_PROMPT = (
    "Classe la première page de ce document d'appel d'offres marocain. "
    "Retourne UNIQUEMENT du JSON valide : "
    '{"doc_type":"avis|rc|cps|bpde|annexe|autre","title":"<=160 car.","ref":"<=60 car.","has_arabic":bool}'
)

_BATCH_EXTRACT_PROMPT = (
    "Transcris de manière structurée et fidèle le contenu utile de chaque page de ce PDF "
    "(français et arabe exacts, montants, tableaux en Markdown simple, numéros d'articles). "
    "Ne résume pas les clauses, n'invente rien. "
    "Identifie aussi le type de document (avis | rc | cps | bpde | annexe | autre). "
    "Évite les guillemets doubles non échappés dans les textes (utilise « »). "
    "Retourne UNIQUEMENT du JSON valide : "
    '{"doc_type":"avis|rc|cps|bpde|annexe|autre","pages":[{"page_in_batch":1,"text":"..."}]}'
)


def needs_scanned_pdf_reader(pdf_bytes: bytes, *, min_chars_per_page: int = 40) -> Tuple[bool, int]:
    """Return `(is_scanned, total_pages)` using a fast native-text sample across pages."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        total = len(reader.pages)
        if total == 0:
            return False, 0
        sample_idxs = sorted({0, min(1, total - 1), total // 2, total - 1})
        usable_chars = 0
        for idx in sample_idxs:
            try:
                txt = (reader.pages[idx].extract_text() or "").strip()
                usable_chars += len(txt)
            except Exception:
                continue
        avg = usable_chars / max(1, len(sample_idxs))
        return avg < min_chars_per_page, total
    except Exception:
        return False, 0


def slice_pdf_pages(pdf_bytes: bytes, start_0: int, end_0: int) -> bytes:
    """Slice `[start_0, end_0)` (0-indexed) pages into a standalone PDF byte buffer."""
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    writer = pypdf.PdfWriter()
    for i in range(max(0, start_0), min(end_0, len(reader.pages))):
        writer.add_page(reader.pages[i])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _parse_json_safe(raw: str) -> Optional[Dict[str, Any]]:
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        # Attempt gentle extraction of outer JSON object
        s, e = text.find("{"), text.rfind("}")
        if s >= 0 and e > s:
            try:
                obj = json.loads(text[s : e + 1])
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
        return None


def _estimate_cost(in_tok: int, out_tok: int, think_tok: int, model: str, config: Optional[Dict[str, Any]]) -> float:
    if config:
        try:
            from src.engine.ai_runner import estimate_cost_usd
            return float(estimate_cost_usd(model, in_tok, out_tok, think_tok, config))
        except Exception:
            pass
    return round(in_tok * _PRICE_IN_35_FL + (out_tok + think_tok) * _PRICE_OUT_35_FL, 6)


def _normalize_doc_type(raw: Any) -> Optional[str]:
    val = str(raw or "").strip().lower()
    return val if val in _VALID_DOC_TYPES else None


async def classify_pdf_page1(
    pdf_bytes: bytes,
    filename: str,
    *,
    model: str = "gemini-3.5-flash-lite",
    api_key: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    timeout_s: int = 20,
) -> Dict[str, Any]:
    """Fast ~1.4s page-1 classifier for generic scanner filenames (avis/rc/cps/bpde/annexe)."""
    key = (api_key or getattr(settings, "gemini_api_key", None) or os.environ.get("GEMINI_API_KEY") or "").strip()
    if not key:
        return {"doc_type": None, "error": "no_api_key", "latency_ms": 0, "cost_usd": 0.0}
    try:
        p1_bytes = await asyncio.to_thread(slice_pdf_pages, pdf_bytes, 0, 1)
    except Exception as exc:
        return {"doc_type": None, "error": f"slice_failed:{exc}", "latency_ms": 0, "cost_usd": 0.0}

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=key)
    t0 = time.monotonic()
    try:
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=model,
                contents=[
                    types.Part.from_bytes(data=p1_bytes, mime_type="application/pdf"),
                    f"Fichier : « {filename} ». {_CLASSIFY_PROMPT}",
                ],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    max_output_tokens=256,
                ),
            ),
            timeout=timeout_s,
        )
        lat_ms = int((time.monotonic() - t0) * 1000)
        um = getattr(resp, "usage_metadata", None)
        pin = int(getattr(um, "prompt_token_count", 0) or 0)
        pout = int(getattr(um, "candidates_token_count", 0) or 0)
        pthk = int(getattr(um, "thoughts_token_count", 0) or 0)
        parsed = _parse_json_safe(getattr(resp, "text", "") or "")
        if isinstance(parsed, dict):
            return {
                "doc_type": _normalize_doc_type(parsed.get("doc_type")),
                "title": str(parsed.get("title") or "")[:160] or None,
                "ref": str(parsed.get("ref") or "")[:60] or None,
                "has_arabic": bool(parsed.get("has_arabic", False)),
                "latency_ms": lat_ms,
                "cost_usd": _estimate_cost(pin, pout, pthk, model, config),
                "in_tokens": pin,
                "out_tokens": pout,
            }
        # Some responses wrap a single object in a list
        try:
            arr = json.loads((getattr(resp, "text", "") or "").strip())
            if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                return {
                    "doc_type": _normalize_doc_type(arr[0].get("doc_type")),
                    "title": str(arr[0].get("title") or "")[:160] or None,
                    "ref": str(arr[0].get("ref") or "")[:60] or None,
                    "has_arabic": bool(arr[0].get("has_arabic", False)),
                    "latency_ms": lat_ms,
                    "cost_usd": _estimate_cost(pin, pout, pthk, model, config),
                    "in_tokens": pin,
                    "out_tokens": pout,
                }
        except Exception:
            pass
        return {"doc_type": None, "error": "invalid_json", "latency_ms": lat_ms, "cost_usd": _estimate_cost(pin, pout, pthk, model, config)}
    except Exception as exc:
        return {"doc_type": None, "error": str(exc)[:180], "latency_ms": int((time.monotonic() - t0) * 1000), "cost_usd": 0.0}


async def extract_scanned_pdf_with_gemini(
    pdf_bytes: bytes,
    filename: str,
    *,
    model: str = "gemini-3.5-flash-lite",
    api_key: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    batch_size: int = _DEFAULT_BATCH_SIZE,
    concurrency: int = _DEFAULT_CONCURRENCY,
    timeout_s: int = 45,
    progress_cb: Optional[Callable[[str, int, int], None]] = None,
    batch_caller: Optional[Callable[..., Any]] = None,
    fallback_ocr_fn: Optional[Callable[[bytes, str, int, int], str]] = None,
) -> Dict[str, Any]:
    """Read a scanned PDF via Gemini native PDF input in countable page batches with Tesseract fallback."""
    t_all = time.monotonic()
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    total_pages = len(reader.pages)
    if total_pages == 0:
        return {
            "text": "",
            "pages_total": 0,
            "pages_read": 0,
            "doc_type": None,
            "reader": "gemini_pdf",
            "elapsed_ms": 0,
            "cost_usd": 0.0,
            "in_tokens": 0,
            "out_tokens": 0,
            "think_tokens": 0,
            "fallback_batches": 0,
        }

    key = (api_key or getattr(settings, "gemini_api_key", None) or os.environ.get("GEMINI_API_KEY") or "").strip()
    if not key and batch_caller is None:
        raise RuntimeError("GEMINI_API_KEY non configurée pour la lecture PDF native.")

    eff_batch = max(1, min(int(batch_size or _DEFAULT_BATCH_SIZE), 10))
    ranges: List[Tuple[int, int]] = [
        (s, min(s + eff_batch, total_pages)) for s in range(0, total_pages, eff_batch)
    ]
    sem = asyncio.Semaphore(max(1, int(concurrency or _DEFAULT_CONCURRENCY)))
    pages_done = 0
    done_lock = asyncio.Lock()

    client = None
    if batch_caller is None:
        from google import genai
        client = genai.Client(api_key=key)

    async def _default_call(batch_bytes: bytes, start_0: int, end_0: int, attempt: int) -> Dict[str, Any]:
        from google.genai import types

        assert client is not None
        extra = " Réponds en JSON compact strict sans markdown." if attempt > 0 else ""
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=model,
                contents=[
                    types.Part.from_bytes(data=batch_bytes, mime_type="application/pdf"),
                    f"Pages originales {start_0 + 1} à {end_0} de « {filename} ». {_BATCH_EXTRACT_PROMPT}{extra}",
                ],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    max_output_tokens=8192,
                ),
            ),
            timeout=timeout_s,
        )
        um = getattr(resp, "usage_metadata", None)
        cands = getattr(resp, "candidates", None) or []
        finish_reason = str(getattr(cands[0], "finish_reason", "") or "") if cands else ""
        return {
            "text": getattr(resp, "text", "") or "",
            "in_tokens": int(getattr(um, "prompt_token_count", 0) or 0),
            "out_tokens": int(getattr(um, "candidates_token_count", 0) or 0),
            "think_tokens": int(getattr(um, "thoughts_token_count", 0) or 0),
            "finish_reason": finish_reason,
        }

    caller = batch_caller or _default_call

    async def _process_batch(start_0: int, end_0: int) -> Dict[str, Any]:
        nonlocal pages_done
        n_pg = end_0 - start_0
        batch_bytes = await asyncio.to_thread(slice_pdf_pages, pdf_bytes, start_0, end_0)
        tot_in = tot_out = tot_thk = 0
        used_fallback = False
        extracted_pages: List[Tuple[int, str]] = []
        detected_type: Optional[str] = None

        async with sem:
            for attempt in range(2):
                try:
                    raw_res = await caller(batch_bytes, start_0, end_0, attempt)
                    tot_in += int(raw_res.get("in_tokens") or 0)
                    tot_out += int(raw_res.get("out_tokens") or 0)
                    tot_thk += int(raw_res.get("think_tokens") or 0)
                    raw_txt = str(raw_res.get("text") or "").strip()
                    if not raw_txt or int(raw_res.get("out_tokens") or 0) == 0:
                        logger.warning(
                            "Gemini PDF batch empty (%s p.%d-%d attempt %d finish=%s)",
                            filename, start_0 + 1, end_0, attempt + 1, raw_res.get("finish_reason"),
                        )
                        continue
                    parsed = _parse_json_safe(raw_txt)
                    if not parsed or not isinstance(parsed.get("pages"), list) or not parsed["pages"]:
                        logger.warning(
                            "Gemini PDF batch invalid JSON (%s p.%d-%d attempt %d)",
                            filename, start_0 + 1, end_0, attempt + 1,
                        )
                        continue
                    if start_0 == 0:
                        detected_type = _normalize_doc_type(parsed.get("doc_type"))
                    for item in parsed["pages"]:
                        if not isinstance(item, dict):
                            continue
                        p_rel = int(item.get("page_in_batch") or 0)
                        if p_rel < 1 or p_rel > n_pg:
                            p_rel = len(extracted_pages) + 1
                        p_abs = start_0 + p_rel
                        p_txt = str(item.get("text") or "").strip()
                        if p_txt:
                            extracted_pages.append((p_abs, p_txt))
                    if extracted_pages:
                        break
                except Exception as exc:
                    logger.warning(
                        "Gemini PDF batch error (%s p.%d-%d attempt %d): %s",
                        filename, start_0 + 1, end_0, attempt + 1, exc,
                    )

            if not extracted_pages and fallback_ocr_fn is not None:
                used_fallback = True
                try:
                    fb_txt = await asyncio.to_thread(fallback_ocr_fn, batch_bytes, filename, start_0, end_0)
                    if (fb_txt or "").strip():
                        # Preserve exact original page offsets when fallback emits "--- Page K ---"
                        extracted_pages.append((start_0 + 1, fb_txt.strip()))
                except Exception as fb_exc:
                    logger.warning(
                        "Fallback OCR failed for %s p.%d-%d: %s", filename, start_0 + 1, end_0, fb_exc
                    )

        async with done_lock:
            pages_done += n_pg
            if progress_cb is not None:
                try:
                    progress_cb(filename, pages_done, total_pages)
                except Exception:
                    pass

        return {
            "start_0": start_0,
            "pages": extracted_pages,
            "doc_type": detected_type,
            "in_tokens": tot_in,
            "out_tokens": tot_out,
            "think_tokens": tot_thk,
            "fallback": used_fallback,
        }

    batch_results = await asyncio.gather(*(_process_batch(s, e) for s, e in ranges))
    batch_results.sort(key=lambda r: r["start_0"])

    merged_pages: List[str] = []
    tot_in = tot_out = tot_thk = fallback_batches = 0
    doc_type: Optional[str] = None
    seen_page_nums: set[int] = set()

    for br in batch_results:
        tot_in += br["in_tokens"]
        tot_out += br["out_tokens"]
        tot_thk += br["think_tokens"]
        if br["fallback"]:
            fallback_batches += 1
        if doc_type is None and br["doc_type"]:
            doc_type = br["doc_type"]
        for p_abs, p_txt in br["pages"]:
            if p_txt.startswith("--- Page "):
                merged_pages.append(p_txt)
                seen_page_nums.add(p_abs)
            else:
                merged_pages.append(f"--- Page {p_abs} ---\n{p_txt}")
                seen_page_nums.add(p_abs)

    pages_read = len(seen_page_nums)
    elapsed_ms = int((time.monotonic() - t_all) * 1000)
    cost_usd = _estimate_cost(tot_in, tot_out, tot_thk, model, config)
    reader_lbl = "gemini_pdf+tesseract_fallback" if fallback_batches > 0 else "gemini_pdf"
    return {
        "text": "\n".join(merged_pages),
        "pages_total": total_pages,
        "pages_read": pages_read,
        "doc_type": doc_type,
        "reader": reader_lbl,
        "elapsed_ms": elapsed_ms,
        "cost_usd": cost_usd,
        "in_tokens": tot_in,
        "out_tokens": tot_out,
        "think_tokens": tot_thk,
        "fallback_batches": fallback_batches,
    }
