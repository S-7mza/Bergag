"""Resumable, append-only AO JAL archive wave runner (Option B).

- Orders strictly by `ao_details.ref_consultation DESC` (TRUE portal publication order,
  NOT synthetic ingestion `published_at`!).
- Deduplicates & optionally saves raw PDFs at `data/jal_pdfs/{sha256}.pdf`.
- Persists EVERY raw OCR text + FULL untouched LLM JSON into PostgreSQL table
  `ao_jal_extractions` (append-only, indexed with GIN on `raw_json`) so data is
  permanently reusable for local self-learning & AI agent follow-up Q&A.
- Idempotent: skips any AO where `(pdf_sha256, prompt_version)` already exists.
- Uses fast PyMuPDF native text check (<20ms); sends crisp digital notices through
  4-per-call buyer-batched `gemini-3.5-flash-lite` + evidence-anchor check, and routes
  scanned/corrupt/anchor-missed/multi-lot PDFs straight to direct PDF-vision!
- With `--apply`: updates `awards` safely (never overwrites verified winners/prices,
  keeps HT-only out of `amount_ttc`) and HEALS `awards.published_at` from real PDF
  `award_date` (preserving original timestamp in `ao_details.ao_type_meta["orig_published_at"]`).

Usage (inside mp_web):
  python -u scripts/run_jal_archive_wave.py --limit 50 --save-pdfs --apply
  python -u scripts/run_jal_archive_wave.py --min-ref 1038220 --max-ref 1076257 --limit 200 --save-pdfs --apply
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import re
import time
import uuid
from collections import defaultdict, deque
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from sqlalchemy import select, text

from scripts.run_jal_clustered_backfill import buyer_family_key
from src.database.session import async_session_factory
from src.ingestion.ao.award_lots import sync_ao_award_lots
from src.ingestion.ao.jal_media import (
    extract_doc_text,
    extract_docx_text,
    sniff_jal_attachment,
    unwrap_jal_rar,
    unwrap_jal_zip,
)
from src.ingestion.ao.extrait_pv import extract_extrait_pv_url, parse_extrait_pv_html
from src.ingestion.ao.jal_rules import JalExtraction, check_evidence_anchor
from src.ingestion.ao.jal_teacher import (
    JAL_ENRICHED_PROMPT_VERSION,
    ask_jal_enriched_batch,
    ask_jal_enriched_vision,
)
from src.ingestion.ao.spider import extract_jal_pdf_links
from src.models.tender import AoDetail, AoJalExtraction, Award, TenderOutcome
from src.scraper.attachment_worker import _is_usable_native_text
from src.scraper.client import PortalHttpClient


def parse_safe_iso_date(raw: Any) -> Optional[date]:
    """Parses YYYY-MM-DD strictly within realistic Moroccan procurement bounds (2015..today+1d)."""
    if not raw or not isinstance(raw, str):
        return None
    m = re.match(r"^\s*(20[12]\d)-(\d{2})-(\d{2})", raw.strip())
    if not m:
        return None
    try:
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    today = datetime.now(timezone.utc).date()
    if d < date(2015, 1, 1) or (d - today).days > 1:
        return None
    return d


def is_plausible_award_date(award_dt: Optional[date], opening_dt: Optional[date]) -> bool:
    """Chronological guard: award_date cannot precede opening_date by more than 1 day."""
    if award_dt is None:
        return False
    if opening_dt is not None and (opening_dt - award_dt).days > 1:
        return False
    return True


def fast_native_pdf_text(pdf_bytes: bytes) -> Tuple[str, bool]:
    """Extracts native text in <20ms via PyMuPDF WITHOUT slow Tesseract OCR or noisy pypdf fallbacks."""
    text_out = ""
    try:
        import fitz  # PyMuPDF
    except ImportError:
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(pdf_bytes))
            pages = [(reader.pages[i].extract_text() or "") for i in range(min(len(reader.pages), 8))]
            text_out = "\n".join(pages).strip()
        except Exception:
            text_out = ""
        return text_out, _is_usable_native_text(text_out)

    try:
        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            pages = [doc[i].get_text("text") or "" for i in range(min(len(doc), 8))]
            text_out = "\n".join(pages).strip()
    except Exception:
        text_out = ""
    return text_out, _is_usable_native_text(text_out)


def _is_rate_limit_signal(status_code: Optional[int] = None, error_text: Optional[str] = None) -> bool:
    """Detects WAF throttling / transient portal overload signals (403/429/503/timeout)."""
    if status_code in (403, 429, 503, 502, 504):
        return True
    if error_text:
        low = error_text.lower()
        return any(tok in low for tok in ("403", "429", "503", "waf", "captcha", "timed out", "timeout"))
    return False


class _AdaptivePortalGate:
    """Polite adaptive concurrency & delay controller protecting marchespublics.gov.ma from WAF throttling."""

    def __init__(
        self,
        initial_concurrency: int = 3,
        initial_sleep_s: float = 0.3,
        min_concurrency: int = 1,
        max_concurrency: int = 4,
        max_sleep_s: float = 2.0,
        window_size: int = 25,
        backoff_threshold: float = 0.02,
    ) -> None:
        self.concurrency = max(min_concurrency, min(int(initial_concurrency), max_concurrency))
        self.initial_concurrency = self.concurrency
        self.sleep_s = max(0.05, float(initial_sleep_s))
        self.min_concurrency = min_concurrency
        self.max_sleep_s = max_sleep_s
        self.backoff_threshold = backoff_threshold
        self._window: Deque[bool] = deque(maxlen=max(10, window_size))
        self._active = 0
        self._cond = asyncio.Condition()
        self.backoff_events = 0

    async def __aenter__(self) -> "_AdaptivePortalGate":
        async with self._cond:
            await self._cond.wait_for(lambda: self._active < self.concurrency)
            self._active += 1
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        async with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()

    async def record(self, *, rate_limited: bool) -> Optional[Tuple[int, int, float]]:
        """Records a fetch outcome and steps down concurrency/sleep if rate-limit ratio exceeds threshold."""
        self._window.append(bool(rate_limited))
        if not rate_limited or len(self._window) < 10:
            return None
        ratio = sum(1 for x in self._window if x) / len(self._window)
        if ratio <= self.backoff_threshold:
            return None
        async with self._cond:
            old_c = self.concurrency
            new_c = max(self.min_concurrency, old_c - 1)
            new_sleep = min(self.max_sleep_s, round(self.sleep_s * 2.0, 2))
            if new_c == old_c and new_sleep == self.sleep_s:
                return None
            self.concurrency = new_c
            self.sleep_s = new_sleep
            self._window.clear()
            self.backoff_events += 1
            self._cond.notify_all()
            return old_c, new_c, new_sleep


def _record_to_extraction(rec: Dict[str, Any], source: str) -> JalExtraction:
    outcome = rec.get("outcome") if rec.get("outcome") in ("attribue", "infructueux", "annule", "not_a_result", "unknown") else "unknown"
    tax = rec.get("tax_basis") if rec.get("tax_basis") in ("ttc", "ht", "unknown") else "unknown"
    amt_raw = rec.get("amount_mad")
    try:
        amt_val = float(amt_raw) if amt_raw not in (None, "", 0) else None
    except (TypeError, ValueError):
        amt_val = None
    if amt_val is not None and (amt_val < 1000.0 or amt_val > 500_000_000.0):
        amt_val = None
    winners = [str(w).strip() for w in (rec.get("winner_names") or []) if str(w).strip()]

    # Deterministic Python sum across awarded lots[]: never trust LLM mental arithmetic
    # (e.g. AO #10001076252 where 88,994,170.80 + 101,773,692.00 was returned as 19,076,862.80).
    raw_lots = rec.get("lots")
    if outcome == "attribue" and isinstance(raw_lots, list) and raw_lots:
        awarded_amts: List[float] = []
        lot_winners: List[str] = []
        lot_taxes: set[str] = set()
        for lot in raw_lots:
            if not isinstance(lot, dict):
                continue
            lot_title = str(lot.get("title") or "").strip().lower()
            if re.match(r"^total\b", lot_title):
                continue
            lot_status = str(lot.get("status") or "").strip().lower()
            lot_w = str(lot.get("winner_name") or "").strip()
            if lot_status in ("infructueux", "annule", "sans_suite"):
                continue
            if lot_w:
                lot_winners.append(lot_w)
            l_tax = str(lot.get("tax_basis") or "").strip().lower()
            if l_tax in ("ttc", "ht"):
                lot_taxes.add(l_tax)
            l_raw_amt = lot.get("amount_mad")
            try:
                l_amt = float(l_raw_amt) if l_raw_amt not in (None, "", 0) else None
            except (TypeError, ValueError):
                l_amt = None
            if l_amt is not None and 1000.0 <= l_amt <= 500_000_000.0:
                awarded_amts.append(l_amt)
        if awarded_amts:
            computed_sum = round(sum(awarded_amts), 2)
            if 1000.0 <= computed_sum <= 500_000_000.0:
                amt_val = computed_sum
        if lot_winners:
            seen_w = {w.lower() for w in winners}
            for lw in lot_winners:
                if lw.lower() not in seen_w:
                    winners.append(lw)
                    seen_w.add(lw.lower())
        if tax == "unknown" and len(lot_taxes) == 1:
            tax = next(iter(lot_taxes))

    return JalExtraction(
        outcome=outcome,
        winner_names=winners,
        amount_mad=amt_val,
        tax_basis=tax,
        is_multi_lot=bool(rec.get("is_multi_lot", False)),
        source="llm_vision" if source == "llm_vision" else "llm_text",
    )


def is_tgr_homepage_shell(html: str) -> bool:
    """Detects TGR's ~50KB generic homepage returned (HTTP 200) for removed/superseded consultations."""
    if not html or len(html) >= 75_000:
        return False
    if "entreprisedownloadavisjal" in html.lower():
        return False
    plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).lower()
    return "0 consultations en ligne" in plain and "0 entit" in plain


async def find_newer_replacement_tender(
    session: Any,
    *,
    tender_id: int,
    org_acronyme: str,
    reference: str,
) -> Optional[int]:
    """Finds a newer AO tender_id sharing the exact same (org_acronyme, reference)."""
    org_clean = (org_acronyme or "").strip().lower()
    ref_clean = (reference or "").strip().lower()
    if not org_clean or not ref_clean or ref_clean.startswith("#"):
        return None
    row = (
        await session.execute(
            text(
                """
                SELECT ad.tender_id
                FROM ao_details ad
                JOIN tenders t ON t.portal_id = ad.tender_id
                WHERE LOWER(COALESCE(ad.org_acronyme, '')) = :org
                  AND LOWER(TRIM(COALESCE(t.reference, ''))) = :ref
                  AND ad.tender_id > :tid
                ORDER BY ad.ref_consultation DESC NULLS LAST, ad.tender_id DESC
                LIMIT 1
                """
            ),
            {"org": org_clean, "ref": ref_clean, "tid": int(tender_id)},
        )
    ).first()
    return int(row[0]) if row and row[0] is not None else None


def _shrink_large_pdf_for_vision(pdf_bytes: bytes, *, max_bytes: int = 3_900_000, max_pages: int = 4) -> Optional[bytes]:
    """Rasterizes pages 1..max_pages of an oversized scanned PDF (>4 MB) to compact JPEG-in-PDF for Gemini vision.

    Uses PyMuPDF (`fitz`) when installed, otherwise falls back to `pdftoppm` + `Pillow` (both present in prod).
    """
    if not pdf_bytes or len(pdf_bytes) > 35_000_000:
        return None
    # Fast path: PyMuPDF
    try:
        import fitz  # PyMuPDF

        with fitz.open(stream=pdf_bytes, filetype="pdf") as src:
            for dpi, jpg_q in ((130, 72), (100, 58), (85, 48)):
                out_doc = fitz.open()
                mat = fitz.Matrix(dpi / 72.0, dpi / 72.0)
                for i in range(min(len(src), max_pages)):
                    pix = src[i].get_pixmap(matrix=mat, colorspace=fitz.csRGB, alpha=False)
                    img_bytes = pix.tobytes("jpeg", jpg_quality=jpg_q)
                    pg = out_doc.new_page(width=src[i].rect.width, height=src[i].rect.height)
                    pg.insert_image(pg.rect, stream=img_bytes)
                compact = out_doc.tobytes(garbage=4, deflate=True)
                out_doc.close()
                if len(compact) <= max_bytes:
                    return compact
    except Exception:
        pass

    # Fallback path: pdftoppm + Pillow (no PyMuPDF needed!)
    try:
        import shutil
        import subprocess
        import tempfile
        from PIL import Image

        if not shutil.which("pdftoppm"):
            return None
        with tempfile.TemporaryDirectory() as tmpd:
            tmp_p = Path(tmpd)
            in_pdf = tmp_p / "in.pdf"
            in_pdf.write_bytes(pdf_bytes)
            for dpi, jpg_q in ((130, 72), (100, 58), (85, 48)):
                prefix = tmp_p / f"pg_{dpi}"
                proc = subprocess.run(
                    ["pdftoppm", "-jpeg", "-r", str(dpi), "-f", "1", "-l", str(max_pages), "-jpegopt", f"quality={jpg_q}", str(in_pdf), str(prefix)],
                    capture_output=True,
                    timeout=35,
                )
                if proc.returncode != 0:
                    continue
                imgs_p = sorted(tmp_p.glob(f"pg_{dpi}-*.jpg"))
                if not imgs_p:
                    continue
                pil_imgs = []
                for ip in imgs_p:
                    with Image.open(ip) as im:
                        pil_imgs.append(im.convert("RGB"))
                buf = io.BytesIO()
                pil_imgs[0].save(
                    buf,
                    format="PDF",
                    save_all=True,
                    append_images=pil_imgs[1:],
                    resolution=float(dpi),
                    optimize=True,
                    quality=jpg_q,
                )
                compact = buf.getvalue()
                if len(compact) <= max_bytes:
                    return compact
    except Exception:
        return None
    return None


async def _select_wave_rows(
    *,
    limit: int,
    min_ref: Optional[int],
    max_ref: Optional[int],
    buyer_filter: Optional[str],
    prompt_version: str,
    include_no_pdf: bool = False,
    include_non_pdf: bool = False,
    include_pdf_too_large: bool = False,
    include_legacy_ocr: bool = False,
) -> List[Dict[str, Any]]:
    if include_legacy_ocr:
        conds = [
            "a.compound_ref_key LIKE 'AO:%'",
            "a.status = 'Attribué'",
            "a.extraction_method IN ('ao_result_card', 'jal_ocr')",
            "NOT EXISTS (SELECT 1 FROM ao_jal_extractions e WHERE e.tender_id = a.tender_id AND e.prompt_version = :pv)",
        ]
    else:
        conds = [
            "a.compound_ref_key LIKE 'AO:%'",
            "a.status = 'Attribué'",
            "(a.winner_name = 'Attribué (Voir Avis AO)' OR a.amount_ttc <= 0)",
            # Skip AOs already archived under this exact prompt_version (idempotent resume!)
            "NOT EXISTS (SELECT 1 FROM ao_jal_extractions e WHERE e.tender_id = a.tender_id AND e.prompt_version = :pv)",
        ]
        if include_pdf_too_large:
            conds.append("a.extraction_method = 'jal_pdf_too_large'")
        elif include_non_pdf:
            conds.append("a.extraction_method = 'jal_non_pdf_unsupported'")
        elif include_no_pdf:
            conds.append("a.extraction_method = 'jal_no_pdf'")
        else:
            conds.append("COALESCE(a.extraction_method, '') NOT IN ('jal_no_pdf', 'jal_non_pdf_unsupported', 'jal_replaced', 'jal_pdf_too_large', 'jal_blank_pdf', 'jal_not_a_result')")
    params: Dict[str, Any] = {"lim": limit, "pv": prompt_version}
    if min_ref is not None:
        conds.append("ad.ref_consultation >= :min_ref")
        params["min_ref"] = int(min_ref)
    if max_ref is not None:
        conds.append("ad.ref_consultation <= :max_ref")
        params["max_ref"] = int(max_ref)
    if buyer_filter and buyer_filter.strip():
        conds.append("a.buyer_name_raw ILIKE :bf")
        params["bf"] = f"%{buyer_filter.strip()}%"

    sql = f"""
        SELECT a.id AS award_id, a.tender_id, a.reference, a.buyer_name_raw,
               ad.ref_consultation, ad.org_acronyme, ad.portal_detail_url, ad.lots_count
        FROM awards a
        JOIN ao_details ad ON ad.tender_id = a.tender_id
        WHERE {' AND '.join(conds)}
        ORDER BY ad.ref_consultation DESC NULLS LAST
        LIMIT :lim
    """
    async with async_session_factory() as s:
        rows = (await s.execute(text(sql), params)).mappings().all()
    return [
        {
            "award_id": str(r["award_id"]),
            "tender_id": int(r["tender_id"]),
            "ref_consultation": int(r["ref_consultation"] or 0),
            "reference": r["reference"] or f"#{r['tender_id']}",
            "buyer_name": r["buyer_name_raw"] or "",
            "buyer_family": buyer_family_key(r["buyer_name_raw"] or ""),
            "lots_count": int(r["lots_count"] or 0),
            "org_acronyme": r["org_acronyme"] or "",
            "portal_detail_url": r["portal_detail_url"] or (
                f"https://www.marchespublics.gov.ma/?page=entreprise.EntrepriseDetailsConsultation"
                f"&refConsultation={r['ref_consultation']}&orgAcronyme={r['org_acronyme'] or ''}"
            ),
        }
        for r in rows
    ]


async def _fetch_one_pdf(
    client: PortalHttpClient,
    hc: Any,
    r: Dict[str, Any],
    *,
    pdf_dir: Optional[Path],
    gate: _AdaptivePortalGate,
) -> Dict[str, Any]:
    """Fetches a single AO detail HTML + official result attachment (PDF, image, DOC/DOCX, ZIP)."""
    res = {
        **r,
        "has_pdf": False,
        "has_link": False,
        "homepage_shell": False,
        "unsupported_format": False,
        "media_kind": None,
        "media_ext": None,
        "mime_type": "application/pdf",
        "filename": "",
        "pdf_url": None,
        "pdf_sha256": None,
        "pdf_bytes": None,
        "pdf_local_path": None,
        "native_text": "",
        "native_usable": False,
        "extrait_pv": None,
        "extrait_pv_url": None,
        "fetch_error": None,
        "http_status": None,
    }
    rate_limited = False
    async with gate:
        try:
            html = await client.get(r["portal_detail_url"])
            links = extract_jal_pdf_links(html, base_url=client.base_url)
            if links:
                res["has_link"] = True
                res["pdf_url"] = links[0]
                rj = await hc.get(links[0], timeout=30.0)
                res["http_status"] = int(getattr(rj, "status_code", 0) or 0)
                if _is_rate_limit_signal(status_code=res["http_status"]):
                    rate_limited = True
                    res["fetch_error"] = f"HTTP {res['http_status']}"
                elif rj.status_code == 200 and rj.content:
                    raw_bytes = rj.content
                    ct = str(rj.headers.get("content-type") or "")
                    cd = str(rj.headers.get("content-disposition") or "")
                    info = sniff_jal_attachment(raw_bytes, content_type=ct, content_disposition=cd)

                    # Unwrap ZIP or RAR archives containing a PDF/DOCX/DOC/image notice
                    if info["kind"] in ("zip", "rar"):
                        unwrapped = unwrap_jal_zip(raw_bytes) if info["kind"] == "zip" else unwrap_jal_rar(raw_bytes)
                        if unwrapped is not None:
                            raw_bytes, inner_name = unwrapped
                            info = sniff_jal_attachment(raw_bytes, content_disposition=f'filename="{inner_name}"')

                    res["media_kind"] = info["kind"]
                    res["media_ext"] = info["ext"]
                    res["mime_type"] = info["mime_type"]
                    res["filename"] = info.get("filename") or ""

                    if info["kind"] in ("pdf", "image", "docx", "doc"):
                        sha = hashlib.sha256(raw_bytes).hexdigest()
                        res["pdf_sha256"] = sha
                        if pdf_dir is not None:
                            p_out = pdf_dir / f"{sha}{info['ext']}"
                            if not p_out.exists():
                                p_out.write_bytes(raw_bytes)
                            res["pdf_local_path"] = str(p_out)

                        if info["kind"] == "pdf":
                            res["has_pdf"] = True
                            res["pdf_bytes"] = raw_bytes
                            ntxt, usable = fast_native_pdf_text(raw_bytes)
                            res["native_text"] = ntxt
                            res["native_usable"] = usable
                        elif info["kind"] == "image":
                            res["has_pdf"] = True
                            res["pdf_bytes"] = raw_bytes
                            res["native_text"] = ""
                            res["native_usable"] = False
                        elif info["kind"] in ("docx", "doc"):
                            ntxt = extract_docx_text(raw_bytes) if info["kind"] == "docx" else extract_doc_text(raw_bytes)
                            res["native_text"] = ntxt
                            if len(ntxt.strip()) >= 80:
                                res["has_pdf"] = True
                                res["pdf_bytes"] = None  # Never pass raw Word bytes to PDF vision!
                                res["native_usable"] = True
                            else:
                                res["unsupported_format"] = True
                    else:
                        res["unsupported_format"] = True
                elif rj.status_code != 200:
                    res["fetch_error"] = f"HTTP {res['http_status']}"
            elif is_tgr_homepage_shell(html):
                res["homepage_shell"] = True

            # Zero-LLM-cost fallback: if no JAL document (missing or empty HTML shell), check `?page=entreprise.ExtraitPV`
            if not res["has_pdf"] and not res["homepage_shell"] and not res["fetch_error"]:
                pv_url = extract_extrait_pv_url(html, base_url=client.base_url)
                if pv_url:
                    res["extrait_pv_url"] = pv_url
                    try:
                        rpv = await hc.get(pv_url, timeout=25.0)
                        if _is_rate_limit_signal(status_code=int(getattr(rpv, "status_code", 0) or 0)):
                            rate_limited = True
                        elif rpv.status_code == 200 and rpv.text:
                            pv_parsed = parse_extrait_pv_html(rpv.text)
                            if pv_parsed is not None and pv_parsed.outcome in ("infructueux", "attribue"):
                                res["extrait_pv"] = pv_parsed
                                res["unsupported_format"] = False
                                res["pdf_url"] = pv_url
                                res["pdf_sha256"] = pv_parsed.sha256
                    except Exception:
                        pass
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            res["fetch_error"] = err_msg
            rate_limited = _is_rate_limit_signal(error_text=err_msg)
        step = await gate.record(rate_limited=rate_limited)
        if step is not None:
            old_c, new_c, new_sleep = step
            print(f"[gate] backoff triggered: conc {old_c}->{new_c}, sleep={new_sleep:.2f}s (403/429/503/timeout >2%)")
        await asyncio.sleep(gate.sleep_s)
    return res


async def _fetch_pdfs(
    rows: List[Dict[str, Any]],
    *,
    pdf_dir: Optional[Path],
    concurrency: int = 2,
    sleep_s: float = 0.3,
) -> List[Dict[str, Any]]:
    """Backward-compatible batch fetch helper (reuses _AdaptivePortalGate)."""
    if pdf_dir is not None:
        pdf_dir.mkdir(parents=True, exist_ok=True)
    client = PortalHttpClient()
    gate = _AdaptivePortalGate(initial_concurrency=concurrency, initial_sleep_s=sleep_s)
    done = 0
    total = len(rows)
    try:
        hc = await client._get_client()

        async def _one(r: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal done
            res = await _fetch_one_pdf(client, hc, r, pdf_dir=pdf_dir, gate=gate)
            done += 1
            if done % 10 == 0 or done == total:
                print(f"[fetch] {done}/{total} done (last ref={r['ref_consultation']}, pdf={res['has_pdf']}, native={res['native_usable']}, conc={gate.concurrency})")
            return res

        return list(await asyncio.gather(*[_one(r) for r in rows]))
    finally:
        await client.close()


async def _persist_micro_batch(
    pending_extractions: List[Dict[str, Any]],
    pending_no_pdf_ids: List[str],
    *,
    model: str,
    prompt_version: str,
    apply_db: bool,
    stats: Dict[str, Any],
) -> bool:
    """Commits one micro-batch of verified extractions + jal_no_pdf markers. Returns True if awards/lots changed."""
    if not pending_extractions and not (apply_db and pending_no_pdf_ids):
        return False

    any_award_update = False
    async with async_session_factory() as s_db:
        for ar in pending_extractions:
            it = ar["item"]
            rec = ar["rec"]
            ext: JalExtraction = ar["ext"]
            op_dt = parse_safe_iso_date(rec.get("opening_date"))
            aw_dt = parse_safe_iso_date(rec.get("award_date"))

            ext_row = AoJalExtraction(
                tender_id=it["tender_id"],
                ref_consultation=it["ref_consultation"],
                source_url=it.get("pdf_url"),
                pdf_sha256=it["pdf_sha256"],
                pdf_local_path=it.get("pdf_local_path"),
                doc_type=(str(rec.get("doc_type") or "")[:32] or None),
                ocr_text=ar.get("ocr_text"),
                ocr_applied=bool(ar.get("ocr_applied", False)),
                extractor_kind=ar["extractor_kind"],
                model_name=str(ar.get("model_name") or model),
                prompt_version=prompt_version,
                raw_json=rec,
                outcome=ext.outcome,
                winner_names=ext.winner_names or None,
                amount_mad=(Decimal(str(round(ext.amount_mad, 2))) if ext.amount_mad else None),
                tax_basis=ext.tax_basis,
                opening_date=op_dt,
                award_date=aw_dt,
                anchor_verified=bool(ar["anchor_verified"]),
                tokens_in=int(ar["tokens_in"]),
                tokens_out=int(ar["tokens_out"]),
                cost_usd=Decimal(str(round(float(ar["cost_usd"]), 6))),
            )
            s_db.add(ext_row)
            await s_db.flush()
            stats["saved_to_ao_jal_extractions"] += 1

            if apply_db:
                aw_row = (await s_db.execute(select(Award).where(Award.id == uuid.UUID(it["award_id"])))).scalar_one_or_none()
                if not aw_row:
                    continue
                synced_lots = await sync_ao_award_lots(
                    s_db,
                    award_id=aw_row.id,
                    tender_id=it["tender_id"],
                    jal_extraction_id=ext_row.id,
                    raw_json=rec,
                    source_url=it.get("pdf_url"),
                    award_date=aw_dt,
                )
                if synced_lots:
                    stats["award_lots_synced"] += synced_lots
                    any_award_update = True
                det_row = (await s_db.execute(select(AoDetail).where(AoDetail.tender_id == it["tender_id"]))).scalar_one_or_none()
                if synced_lots and det_row is not None:
                    det_meta = det_row.ao_type_meta if isinstance(det_row.ao_type_meta, dict) else {}
                    if (det_meta.get("confidence") or "") != "dce_verified" and (
                        det_row.is_alloti is None or int(det_row.lots_count or 0) == 0
                    ):
                        det_row.is_alloti = synced_lots > 1
                        det_row.lots_count = int(synced_lots)
                changed = False

                def _record_meta_dates(*, include_award_date: bool = True) -> None:
                    if det_row is None:
                        return
                    meta = dict(det_row.ao_type_meta or {}) if isinstance(det_row.ao_type_meta, dict) else {}
                    if include_award_date and "orig_published_at" not in meta and aw_row.published_at is not None:
                        meta["orig_published_at"] = aw_row.published_at.isoformat()
                    if op_dt is not None:
                        meta["opening_date"] = op_dt.isoformat()
                    if include_award_date and aw_dt is not None:
                        meta["award_date"] = aw_dt.isoformat()
                    elif aw_dt is not None:
                        meta["date_guard_skipped"] = True
                    det_row.ao_type_meta = meta

                plausible_aw_dt = is_plausible_award_date(aw_dt, op_dt)
                if aw_dt is not None and not plausible_aw_dt:
                    stats["date_guard_skipped"] += 1
                    _record_meta_dates(include_award_date=False)

                is_legacy_ocr = (aw_row.extraction_method or "").strip().lower() in ("ao_result_card", "jal_ocr")
                if ext.outcome == "attribue":
                    if ext.winner_names and (
                        is_legacy_ocr or (aw_row.winner_name or "").strip() in ("", "—", "Attribué (Voir Avis AO)")
                    ):
                        _seen_wn: set[str] = set()
                        _uniq_wn: List[str] = []
                        for _wn in ext.winner_names:
                            _wc = str(_wn or "").strip()
                            _wk = re.sub(r"\s+", " ", _wc.lower()).strip()
                            if _wc and _wk not in _seen_wn:
                                _seen_wn.add(_wk)
                                _uniq_wn.append(_wc)
                        if _uniq_wn:
                            aw_row.winner_name = " / ".join(_uniq_wn)[:255]
                            stats["awards_updated_winners"] += 1
                            changed = True
                    if ext.amount_mad and ext.amount_mad > 0 and (
                        is_legacy_ocr or float(aw_row.amount_ttc or 0) <= 0
                    ):
                        if ext.tax_basis == "ht":
                            if is_legacy_ocr:
                                aw_row.amount_ttc = Decimal("0.00")
                            aw_row.tax_basis = "ht"
                        else:
                            aw_row.amount_ttc = Decimal(str(round(ext.amount_mad, 2)))
                            aw_row.amount_status = "published"
                            aw_row.tax_basis = ext.tax_basis if ext.tax_basis in ("ttc", "unknown") else "unknown"
                            stats["awards_updated_amounts"] += 1
                        changed = True
                    if plausible_aw_dt and aw_dt is not None:
                        _record_meta_dates(include_award_date=True)
                        aw_row.published_at = datetime(aw_dt.year, aw_dt.month, aw_dt.day, 12, 0, tzinfo=timezone.utc)
                        stats["awards_healed_dates"] += 1
                        changed = True
                    if changed:
                        aw_row.extraction_method = f"jal_{ar['extractor_kind']}"
                        aw_row.verification_status = "verified_source"
                        any_award_update = True
                elif ext.outcome == "infructueux":
                    aw_row.extraction_method = "jal_infructueux"
                    aw_row.verification_status = "verified_source"
                    if is_legacy_ocr or (aw_row.winner_name or "").strip() in ("", "—", "Attribué (Voir Avis AO)"):
                        aw_row.winner_name = "Infructueux (Voir Avis AO)"
                        if is_legacy_ocr:
                            aw_row.amount_ttc = Decimal("0.00")
                    if plausible_aw_dt and aw_dt is not None:
                        _record_meta_dates(include_award_date=True)
                        aw_row.published_at = datetime(aw_dt.year, aw_dt.month, aw_dt.day, 12, 0, tzinfo=timezone.utc)
                        stats["awards_healed_dates"] += 1
                    if ar.get("extractor_kind") == "extrait_pv":
                        cancel_reason = (str(rec.get("cancellation_reason") or "").strip() or None)
                        out_row = (await s_db.execute(select(TenderOutcome).where(TenderOutcome.tender_id == it["tender_id"]))).scalar_one_or_none()
                        if out_row is None:
                            s_db.add(TenderOutcome(
                                tender_id=it["tender_id"],
                                outcome_status="infructueux",
                                award_id=aw_row.id,
                                cancellation_mode="extrait_pv",
                                cancellation_reason=cancel_reason,
                                check_source="tgr_extrait_pv",
                            ))
                        elif (out_row.check_source or "") != "manual_pdf_verified":
                            out_row.outcome_status = "infructueux"
                            out_row.cancellation_mode = out_row.cancellation_mode or "extrait_pv"
                            if cancel_reason:
                                out_row.cancellation_reason = cancel_reason
                            out_row.check_source = "tgr_extrait_pv"
                    any_award_update = True
                elif ext.outcome == "annule":
                    aw_row.extraction_method = "jal_annule"
                    aw_row.verification_status = "verified_source"
                    if (aw_row.winner_name or "").strip() in ("", "—", "Attribué (Voir Avis AO)"):
                        aw_row.winner_name = "Annulé (Voir Avis AO)"
                    if plausible_aw_dt and aw_dt is not None:
                        _record_meta_dates(include_award_date=True)
                        aw_row.published_at = datetime(aw_dt.year, aw_dt.month, aw_dt.day, 12, 0, tzinfo=timezone.utc)
                        stats["awards_healed_dates"] += 1
                    cancel_reason = (str(rec.get("cancellation_reason") or "").strip() or None)
                    out_row = (await s_db.execute(select(TenderOutcome).where(TenderOutcome.tender_id == it["tender_id"]))).scalar_one_or_none()
                    if out_row is None:
                        s_db.add(TenderOutcome(
                            tender_id=it["tender_id"],
                            outcome_status="annule",
                            award_id=aw_row.id,
                            cancellation_mode="in_place",
                            cancellation_reason=cancel_reason,
                            check_source="jal_llm_verified",
                        ))
                    elif (out_row.check_source or "") != "manual_pdf_verified":
                        out_row.outcome_status = "annule"
                        out_row.cancellation_mode = out_row.cancellation_mode or "in_place"
                        if cancel_reason:
                            out_row.cancellation_reason = cancel_reason
                        out_row.check_source = "jal_llm_verified"
                    any_award_update = True
                elif ext.outcome in ("unknown", "not_a_result"):
                    if (aw_row.extraction_method or "") not in ("jal_llm_text", "jal_llm_vision", "jal_infructueux", "jal_annule", "jal_ocr", "jal_replaced", "jal_extrait_pv"):
                        aw_row.extraction_method = "jal_not_a_result" if ext.outcome == "not_a_result" else "jal_blank_pdf"
                        any_award_update = True

        if apply_db and pending_no_pdf_ids:
            for item_np in pending_no_pdf_ids:
                if isinstance(item_np, tuple) and item_np[0] == "replaced_check":
                    _, np_aid, np_tid, np_org, np_ref = item_np
                    aw_np = (await s_db.execute(select(Award).where(Award.id == uuid.UUID(np_aid)))).scalar_one_or_none()
                    if aw_np is None or (aw_np.extraction_method or "") in ("jal_llm_text", "jal_llm_vision", "jal_infructueux", "jal_annule", "jal_ocr", "jal_extrait_pv"):
                        continue
                    rep_tid = await find_newer_replacement_tender(
                        s_db,
                        tender_id=int(np_tid),
                        org_acronyme=np_org,
                        reference=np_ref,
                    )
                    if rep_tid is not None:
                        out_row = (
                            await s_db.execute(select(TenderOutcome).where(TenderOutcome.tender_id == int(np_tid)))
                        ).scalar_one_or_none()
                        reason = f"Consultation retirée du portail TGR et remplacée par #{rep_tid} ({np_ref})."
                        if out_row is None:
                            s_db.add(TenderOutcome(
                                tender_id=int(np_tid),
                                outcome_status="replaced",
                                award_id=aw_np.id,
                                cancellation_mode="in_place",
                                superseded_by_portal_id=rep_tid,
                                cancellation_reason=reason,
                                check_source="jal_homepage_dedup",
                            ))
                        elif (out_row.check_source or "") != "manual_pdf_verified":
                            out_row.outcome_status = "replaced"
                            out_row.superseded_by_portal_id = rep_tid
                            out_row.cancellation_reason = reason
                            out_row.check_source = "jal_homepage_dedup"
                        aw_np.extraction_method = "jal_replaced"
                        stats["replaced_linked"] += 1
                        any_award_update = True
                        print(f"[replaced] tid={np_tid} -> superseded_by={rep_tid} (ref={np_ref}, org={np_org})")
                    else:
                        aw_np.extraction_method = "jal_no_pdf"
                        stats["no_pdf_marked"] += 1
                    continue
                if isinstance(item_np, tuple):
                    np_aid, target_method = item_np
                else:
                    np_aid, target_method = item_np, "jal_no_pdf"
                aw_np = (await s_db.execute(select(Award).where(Award.id == uuid.UUID(np_aid)))).scalar_one_or_none()
                if aw_np is not None and (
                    not aw_np.extraction_method
                    or aw_np.extraction_method not in ("jal_llm_text", "jal_llm_vision", "jal_infructueux", "jal_annule", "jal_ocr", "jal_replaced", "jal_extrait_pv")
                ):
                    aw_np.extraction_method = target_method
                    if target_method == "jal_no_pdf":
                        stats["no_pdf_marked"] += 1
                    else:
                        stats["non_pdf_unsupported_marked"] += 1

        await s_db.commit()
    return any_award_update


async def run_wave(
    *,
    limit: int = 50,
    min_ref: Optional[int] = None,
    max_ref: Optional[int] = None,
    buyer_filter: Optional[str] = None,
    batch_size: int = 4,
    model: str = "gemini-3.5-flash-lite",
    save_pdfs: bool = True,
    apply_db: bool = False,
    fetch_concurrency: int = 3,
    fetch_sleep: float = 0.3,
    extract_concurrency: int = 12,
    flush_every: int = 10,
    report_path: Optional[str] = None,
    include_no_pdf: bool = False,
    include_non_pdf: bool = False,
    include_pdf_too_large: bool = False,
    include_legacy_ocr: bool = False,
) -> Dict[str, Any]:
    """Streaming 3-stage pipeline: Fetcher (adaptive polite sem) -> Extractor (overlapped Gemini) -> Micro-batch Writer."""
    t_start = time.monotonic()
    pv = JAL_ENRICHED_PROMPT_VERSION
    pdf_dir = Path("data/jal_pdfs") if save_pdfs else None
    if pdf_dir is not None:
        pdf_dir.mkdir(parents=True, exist_ok=True)
    eff_batch = max(2, min(int(batch_size), 5))
    eff_extract_conc = max(1, min(int(extract_concurrency), 20))
    eff_flush = max(1, int(flush_every))

    rows = await _select_wave_rows(
        limit=limit,
        min_ref=min_ref,
        max_ref=max_ref,
        buyer_filter=buyer_filter,
        prompt_version=pv,
        include_no_pdf=include_no_pdf,
        include_non_pdf=include_non_pdf,
        include_pdf_too_large=include_pdf_too_large,
        include_legacy_ocr=include_legacy_ocr,
    )
    print(
        f"[wave] selected {len(rows)} rows (ORDER BY ref_consultation DESC, apply={apply_db}, "
        f"pv={pv}, fetch_conc={max(1, min(fetch_concurrency, 4))}, extract_conc={eff_extract_conc}, flush_every={eff_flush})"
    )
    if not rows:
        return {"selected": 0, "apply_db": apply_db}

    # Pre-load existing (tender_id, pdf_sha256) pairs once up front for idempotency.
    candidate_tids = list({r["tender_id"] for r in rows})
    existing_pairs: set[Tuple[int, str]] = set()
    async with async_session_factory() as s:
        ex_rows = (await s.execute(
            select(AoJalExtraction.tender_id, AoJalExtraction.pdf_sha256).where(
                AoJalExtraction.tender_id.in_(candidate_tids),
                AoJalExtraction.prompt_version == pv,
            )
        )).all()
        existing_pairs = {(int(tid), str(sha)) for tid, sha in ex_rows}

    gate = _AdaptivePortalGate(initial_concurrency=fetch_concurrency, initial_sleep_s=fetch_sleep)
    stats: Dict[str, Any] = {
        "apply_db": apply_db,
        "pipeline": "streaming_3stage_v1",
        "prompt_version": pv,
        "model": model,
        "selected": len(rows),
        "ref_min": min(r["ref_consultation"] for r in rows),
        "ref_max": max(r["ref_consultation"] for r in rows),
        "no_pdf": 0,
        "no_pdf_marked": 0,
        "extrait_pv_recovered": 0,
        "replaced_linked": 0,
        "non_pdf_unsupported": 0,
        "non_pdf_unsupported_marked": 0,
        "pdf_too_large": 0,
        "fetch_errors": 0,
        "skipped_existing_sha": 0,
        "batch_text_calls": 0,
        "batch_text_verified": 0,
        "vision_calls": 0,
        "vision_verified": 0,
        "saved_to_ao_jal_extractions": 0,
        "award_lots_synced": 0,
        "awards_updated_winners": 0,
        "awards_updated_amounts": 0,
        "awards_healed_dates": 0,
        "date_guard_skipped": 0,
        "outcomes": {"attribue": 0, "infructueux": 0, "annule": 0, "other": 0},
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
        "flush_count": 0,
        "initial_fetch_concurrency": gate.initial_concurrency,
        "final_fetch_concurrency": gate.concurrency,
        "backoff_events": 0,
    }

    extract_q: asyncio.Queue[Optional[Dict[str, Any]]] = asyncio.Queue(maxsize=max(16, eff_extract_conc * 4))
    write_q: asyncio.Queue[Optional[Tuple[str, Any]]] = asyncio.Queue()
    samples: List[Dict[str, Any]] = []
    any_award_update = False
    v_sem = asyncio.Semaphore(eff_extract_conc)
    active_extract_tasks: set[asyncio.Task[None]] = set()
    text_buffers: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    def _spawn_extract(coro: Any) -> None:
        task = asyncio.create_task(coro)
        active_extract_tasks.add(task)
        task.add_done_callback(active_extract_tasks.discard)

    async def _run_vision_item(it: Dict[str, Any]) -> None:
        pdf_b = it.get("pdf_bytes")
        if not pdf_b:
            return
        if len(pdf_b) > 4_000_000:
            mime_t = it.get("mime_type") or "application/pdf"
            shrunk = _shrink_large_pdf_for_vision(pdf_b) if mime_t == "application/pdf" else None
            if shrunk:
                print(f"[vision] shrunk oversized PDF tid={it['tender_id']} {len(pdf_b)} -> {len(shrunk)} bytes")
                pdf_b = shrunk
            else:
                stats["pdf_too_large"] += 1
                print(f"[vision] pdf_too_large tid={it['tender_id']} bytes={len(pdf_b)} (marked jal_pdf_too_large)")
                await write_q.put(("non_pdf_unsupported", (it["award_id"], "jal_pdf_too_large")))
                return
        async with v_sem:
            stats["vision_calls"] += 1
            try:
                vres = await ask_jal_enriched_vision(
                    tender_id=it["tender_id"],
                    reference=it["reference"],
                    pdf_bytes=pdf_b,
                    mime_type=it.get("mime_type") or "application/pdf",
                    model=model,
                    feedback_hint=(f"Anchor check missed: {it.get('anchor_reasons')}" if it.get("anchor_reasons") else None),
                )
                stats["tokens_in"] += vres["input_tokens"]
                stats["tokens_out"] += vres["output_tokens"]
                stats["cost_usd"] = round(stats["cost_usd"] + vres["cost_usd"], 6)
                rec = vres["record"] or {}
                ext = _record_to_extraction(rec, "llm_vision")
                if ext.outcome in ("attribue", "infructueux", "annule"):
                    stats["vision_verified"] += 1
                    stats["outcomes"][ext.outcome] += 1
                else:
                    stats["outcomes"]["other"] += 1
                await write_q.put(("extraction", {
                    "item": it, "rec": rec, "ext": ext,
                    "extractor_kind": "llm_vision", "ocr_text": it.get("native_text") or None,
                    "ocr_applied": False, "anchor_verified": True,
                    "tokens_in": vres["input_tokens"], "tokens_out": vres["output_tokens"], "cost_usd": vres["cost_usd"],
                }))
            except Exception as exc:
                print(f"[vision] error tid={it['tender_id']}: {exc}")

    async def _run_text_batch(fam: str, chunk: List[Dict[str, Any]]) -> None:
        async with v_sem:
            stats["batch_text_calls"] += 1
            try:
                bres = await ask_jal_enriched_batch(buyer_family=fam, items=chunk, model=model)
                stats["tokens_in"] += bres["input_tokens"]
                stats["tokens_out"] += bres["output_tokens"]
                stats["cost_usd"] = round(stats["cost_usd"] + bres["cost_usd"], 6)
                recs = bres["records"]
                per_in = bres["input_tokens"] // max(1, len(chunk))
                per_out = bres["output_tokens"] // max(1, len(chunk))
                per_cost = round(bres["cost_usd"] / max(1, len(chunk)), 6)
            except Exception as exc:
                print(f"[batch] error ({fam}): {exc}")
                for it in chunk:
                    _spawn_extract(_run_vision_item(it))
                return

        for it in chunk:
            rec = recs.get(it["tender_id"])
            if not rec:
                _spawn_extract(_run_vision_item(it))
                continue
            ext = _record_to_extraction(rec, "llm_text")
            ok_anc, reasons = check_evidence_anchor(it["native_text"], ext)
            if not ok_anc or ext.outcome not in ("attribue", "infructueux", "annule"):
                if it.get("pdf_bytes"):
                    _spawn_extract(_run_vision_item({**it, "anchor_reasons": reasons}))
                    continue
                if ext.outcome not in ("attribue", "infructueux", "annule"):
                    print(f"[doc] unresolved tid={it['tender_id']} kind={it.get('media_kind')} reasons={reasons}")
                    continue
                # Word doc/docx without binary vision fallback: persist with anchor_verified=False for audit
                stats["batch_text_verified"] += 1
                stats["outcomes"][ext.outcome] += 1
                await write_q.put(("extraction", {
                    "item": it, "rec": rec, "ext": ext,
                    "extractor_kind": "llm_text", "ocr_text": it["native_text"],
                    "ocr_applied": False, "anchor_verified": False,
                    "tokens_in": per_in, "tokens_out": per_out, "cost_usd": per_cost,
                }))
                continue
            stats["batch_text_verified"] += 1
            stats["outcomes"][ext.outcome] += 1
            await write_q.put(("extraction", {
                "item": it, "rec": rec, "ext": ext,
                "extractor_kind": "llm_text", "ocr_text": it["native_text"],
                "ocr_applied": False, "anchor_verified": True,
                "tokens_in": per_in, "tokens_out": per_out, "cost_usd": per_cost,
            }))

    # --- Stage 1: Fetcher (streams immediately into extract_q / write_q) ---
    async def _fetcher() -> None:
        client = PortalHttpClient()
        done = 0
        total = len(rows)
        try:
            hc = await client._get_client()

            async def _fetch_and_push(r: Dict[str, Any]) -> None:
                nonlocal done
                it = await _fetch_one_pdf(client, hc, r, pdf_dir=pdf_dir, gate=gate)
                done += 1
                if done % 10 == 0 or done == total:
                    elapsed = max(0.001, time.monotonic() - t_start)
                    rate_pm = (done / elapsed) * 60.0
                    print(
                        f"[fetch] {done}/{total} | {rate_pm:.1f} AO/min | conc={gate.concurrency} "
                        f"| ref={r['ref_consultation']} | pdf={it['has_pdf']} | native={it['native_usable']}"
                    )
                if it.get("fetch_error"):
                    stats["fetch_errors"] += 1
                    return
                if it.get("extrait_pv") is not None:
                    pv_p = it["extrait_pv"]
                    if (it["tender_id"], it["pdf_sha256"]) in existing_pairs:
                        stats["skipped_existing_sha"] += 1
                        return
                    rec_pv = pv_p.to_jal_record()
                    ext_pv = JalExtraction(
                        outcome=str(pv_p.outcome),
                        winner_names=list(pv_p.winner_names),
                        amount_mad=pv_p.amount_mad,
                        tax_basis="unknown",
                        confidence=0.9 if not pv_p.inferred_from_empty_pv else 0.75,
                    )
                    stats["extrait_pv_recovered"] += 1
                    stats["outcomes"][ext_pv.outcome if ext_pv.outcome in stats["outcomes"] else "other"] += 1
                    await write_q.put(("extraction", {
                        "item": it,
                        "rec": rec_pv,
                        "ext": ext_pv,
                        "extractor_kind": "extrait_pv",
                        "model_name": "deterministic_html",
                        "ocr_text": pv_p.raw_excerpt or None,
                        "ocr_applied": False,
                        "anchor_verified": True,
                        "tokens_in": 0,
                        "tokens_out": 0,
                        "cost_usd": 0.0,
                    }))
                    return
                if it.get("unsupported_format"):
                    stats["non_pdf_unsupported"] += 1
                    print(
                        f"[non_pdf] tid={it['tender_id']} ref={it['ref_consultation']} "
                        f"kind={it.get('media_kind')} ext={it.get('media_ext')} file=\"{it.get('filename') or ''}\""
                    )
                    await write_q.put(("non_pdf_unsupported", (it["award_id"], "jal_non_pdf_unsupported")))
                    return
                if not it.get("has_pdf"):
                    if it.get("homepage_shell"):
                        print(f"[no_pdf/homepage] tid={it['tender_id']} ref={it['ref_consultation']} org={it.get('org_acronyme')} ref_ao={it.get('reference')}")
                        await write_q.put((
                            "no_pdf",
                            ("replaced_check", it["award_id"], it["tender_id"], it.get("org_acronyme") or "", it.get("reference") or ""),
                        ))
                        return
                    stats["no_pdf"] += 1
                    print(f"[no_pdf] tid={it['tender_id']} ref={it['ref_consultation']} ref_ao={it.get('reference')}")
                    await write_q.put(("no_pdf", (it["award_id"], "jal_no_pdf")))
                    return
                if (it["tender_id"], it["pdf_sha256"]) in existing_pairs:
                    stats["skipped_existing_sha"] += 1
                    return
                await extract_q.put(it)

            await asyncio.gather(*[_fetch_and_push(r) for r in rows])
        finally:
            await client.close()
            await extract_q.put(None)

    # --- Stage 2: Extractor (overlaps Gemini 100% behind fetcher) ---
    async def _extractor() -> None:
        try:
            while True:
                it = await extract_q.get()
                if it is None:
                    break
                if it.get("native_usable") and it.get("lots_count", 0) <= 1:
                    fam = it["buyer_family"]
                    text_buffers[fam].append({**it, "ocr_text": it["native_text"]})
                    if len(text_buffers[fam]) >= eff_batch:
                        chunk = text_buffers[fam][:eff_batch]
                        del text_buffers[fam][:eff_batch]
                        _spawn_extract(_run_text_batch(fam, chunk))
                else:
                    _spawn_extract(_run_vision_item(it))

            # Drain remaining partial buyer buffers
            for fam, rem in list(text_buffers.items()):
                if not rem:
                    continue
                if len(rem) >= 2:
                    for i in range(0, len(rem), eff_batch):
                        sub = rem[i : i + eff_batch]
                        if len(sub) >= 2:
                            _spawn_extract(_run_text_batch(fam, sub))
                        else:
                            _spawn_extract(_run_vision_item(sub[0]))
                else:
                    _spawn_extract(_run_vision_item(rem[0]))
            text_buffers.clear()

            # Wait for all spawned extraction tasks (including any anchor-miss vision fallbacks!)
            while active_extract_tasks:
                await asyncio.gather(*list(active_extract_tasks))
        finally:
            await write_q.put(None)

    # --- Stage 3: Micro-batch DB Writer (live persistence, zero lost work on crash) ---
    async def _writer() -> None:
        nonlocal any_award_update
        pending_ext: List[Dict[str, Any]] = []
        pending_np: List[str] = []

        async def _flush() -> None:
            nonlocal any_award_update
            if not pending_ext and not pending_np:
                return
            changed = await _persist_micro_batch(
                pending_ext,
                pending_np,
                model=model,
                prompt_version=pv,
                apply_db=apply_db,
                stats=stats,
            )
            any_award_update = any_award_update or changed
            stats["flush_count"] += 1
            for ar in pending_ext:
                it_p = ar["item"]
                ext_p = ar["ext"]
                w_short = (" / ".join(ext_p.winner_names[:2]))[:40] if ext_p.winner_names else "-"
                amt_short = f"{ext_p.amount_mad:,.2f}".replace(",", " ") if ext_p.amount_mad else "-"
                print(
                    f"[done] tid={it_p['tender_id']} ref={it_p['ref_consultation']} "
                    f"kind={ar['extractor_kind']} outcome={ext_p.outcome} "
                    f"winner=\"{w_short}\" amount={amt_short} tax={ext_p.tax_basis}"
                )
                if len(samples) < 15:
                    samples.append({
                        "tid": it_p["tender_id"],
                        "ref_c": it_p["ref_consultation"],
                        "kind": ar["extractor_kind"],
                        "doc_type": ar["rec"].get("doc_type"),
                        "outcome": ext_p.outcome,
                        "winners": ext_p.winner_names[:3],
                        "amount": ext_p.amount_mad,
                        "tax": ext_p.tax_basis,
                        "opening_date": ar["rec"].get("opening_date"),
                        "award_date": ar["rec"].get("award_date"),
                        "price_adj": ar["rec"].get("price_adjustment"),
                        "inf_lots": ar["rec"].get("infructueux_lots"),
                    })
            print(
                f"[flush #{stats['flush_count']}] saved={stats['saved_to_ao_jal_extractions']} "
                f"| winners=+{stats['awards_updated_winners']} | amounts=+{stats['awards_updated_amounts']} "
                f"| dates=+{stats['awards_healed_dates']} | no_pdf={stats['no_pdf_marked']} | cost=${stats['cost_usd']:.4f}"
            )
            pending_ext.clear()
            pending_np.clear()

        while True:
            msg = await write_q.get()
            if msg is None:
                await _flush()
                break
            kind, payload = msg
            if kind == "extraction":
                pending_ext.append(payload)
            elif kind in ("no_pdf", "non_pdf_unsupported"):
                pending_np.append(payload)
            if len(pending_ext) + len(pending_np) >= eff_flush:
                await _flush()

    await asyncio.gather(_fetcher(), _extractor(), _writer())

    if apply_db and any_award_update:
        async with async_session_factory() as s_mv:
            try:
                await s_mv.execute(text("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_entity_search_index"))
                await s_mv.commit()
            except Exception as exc:
                print(f"[warn] matview concurrent refresh fallback: {exc}")
                await s_mv.rollback()
                try:
                    await s_mv.execute(text("REFRESH MATERIALIZED VIEW mv_entity_search_index"))
                    await s_mv.commit()
                except Exception as exc2:
                    print(f"[warn] matview refresh failed: {exc2}")
        from src.core.redis_bus import invalidate_radar_caches
        await invalidate_radar_caches()

    elapsed_s = round(time.monotonic() - t_start, 2)
    stats["elapsed_s"] = elapsed_s
    stats["aos_per_min"] = round((len(rows) / max(elapsed_s, 0.001)) * 60.0, 2)
    stats["final_fetch_concurrency"] = gate.concurrency
    stats["backoff_events"] = gate.backoff_events
    stats["cost_per_saved_usd"] = round(stats["cost_usd"] / max(1, stats["saved_to_ao_jal_extractions"]), 6)
    stats["projected_15992_cost_usd"] = round(stats["cost_per_saved_usd"] * 15992, 2)
    stats["samples"] = samples
    out_p = Path(report_path) if report_path else Path("data/jal_learning/archive_wave_report.json")
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Resumable streaming 3-stage AO JAL archive wave runner")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--min-ref", type=int, default=None)
    parser.add_argument("--max-ref", type=int, default=None)
    parser.add_argument("--buyer-filter", default=None)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--model", default="gemini-3.5-flash-lite")
    parser.add_argument("--fetch-concurrency", type=int, default=2, help="Polite portal concurrency (clamped 1..4)")
    parser.add_argument("--fetch-sleep", type=float, default=0.5, help="Base delay between portal requests in seconds")
    parser.add_argument("--extract-concurrency", type=int, default=12, help="Parallel Gemini calls behind fetcher (1..20)")
    parser.add_argument("--flush-every", type=int, default=10, help="Commit to PostgreSQL every N completed items")
    parser.add_argument("--report-path", default="data/jal_learning/archive_wave_report.json")
    parser.add_argument("--include-no-pdf", action="store_true", help="Re-scan previously marked jal_no_pdf rows for .doc/.docx/image/zip/rar attachments")
    parser.add_argument("--include-non-pdf", action="store_true", help="Re-scan previously marked jal_non_pdf_unsupported rows (e.g. .rar after installing bsdtar)")
    parser.add_argument("--include-pdf-too-large", action="store_true", help="Re-scan previously marked jal_pdf_too_large rows using pdftoppm/Pillow compression")
    parser.add_argument("--include-legacy-ocr", action="store_true", help="Re-extract legacy ao_result_card and jal_ocr rows via official PDF + LLM")
    parser.add_argument("--no-save-pdfs", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    stats = asyncio.run(run_wave(
        limit=args.limit,
        min_ref=args.min_ref,
        max_ref=args.max_ref,
        buyer_filter=args.buyer_filter,
        batch_size=args.batch_size,
        model=args.model,
        save_pdfs=not args.no_save_pdfs,
        apply_db=args.apply,
        fetch_concurrency=args.fetch_concurrency,
        fetch_sleep=args.fetch_sleep,
        extract_concurrency=args.extract_concurrency,
        flush_every=args.flush_every,
        report_path=args.report_path,
        include_no_pdf=args.include_no_pdf,
        include_non_pdf=args.include_non_pdf,
        include_pdf_too_large=args.include_pdf_too_large,
        include_legacy_ocr=args.include_legacy_ocr,
    ))
    print("\n=== ARCHIVE WAVE REPORT ===")
    print(json.dumps({k: v for k, v in stats.items() if k != "samples"}, indent=2, ensure_ascii=False))
    print("\n=== SAMPLE SAVED ROWS (first 15) ===")
    for s in stats.get("samples", []):
        print(json.dumps(s, ensure_ascii=False))


if __name__ == "__main__":
    main()
