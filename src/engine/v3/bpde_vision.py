"""Surgical on-demand Gemini Vision verifier for scanned BPDE PDF pages.

Renders ONLY the targeted BPDE pages (typically 1-4 pages) via `pypdfium2` to PNG,
calls Gemini Vision with a strict anti-hallucination JSON schema, and returns a
side-by-side diff against existing OCR/regex `bpde_lines` without mutating DB state.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.config.settings import settings
from src.engine.ai_runner import _extract_usage_tokens, estimate_cost_usd, parse_api_json

logger = logging.getLogger(__name__)

_MAX_VISION_PAGES = 6


def parse_pages_spec(raw: Optional[str], total_pages: int) -> List[int]:
    """Parse user-entered page spec like '10,11' or '10-12' into sorted unique 1-based page numbers."""
    if not raw or not str(raw).strip():
        return []
    pages: List[int] = []
    for part in re.split(r"[,;\s]+", str(raw).strip()):
        if not part:
            continue
        m_range = re.match(r"^(\d{1,3})\s*[-–]\s*(\d{1,3})$", part)
        if m_range:
            a, b = int(m_range.group(1)), int(m_range.group(2))
            if a > b:
                a, b = b, a
            for p in range(a, b + 1):
                if 1 <= p <= total_pages and p not in pages:
                    pages.append(p)
        elif re.match(r"^\d{1,3}$", part):
            p = int(part)
            if 1 <= p <= total_pages and p not in pages:
                pages.append(p)
        if len(pages) >= _MAX_VISION_PAGES:
            break
    return sorted(pages[:_MAX_VISION_PAGES])


def pick_all_bpde_pdfs_from_zip(zip_path: Path, filename_hint: Optional[str] = None) -> List[Tuple[str, bytes]]:
    """Return ALL candidate PDFs inside a tender ZIP archive ordered by BPDE likelihood."""
    if not zip_path.exists():
        raise FileNotFoundError(f"Archive DCE introuvable : {zip_path.name}")
    hint_l = (filename_hint or "").strip().lower()
    candidates: List[Tuple[int, int, str, bytes]] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename
            if name.startswith("__MACOSX") or info.is_dir() or not name.lower().endswith(".pdf"):
                continue
            base = Path(name).name
            bl = base.lower()
            if hint_l and hint_l in bl:
                prio = 100
            elif "bpde" in bl or "bordereau" in bl or "bpu" in bl or "dqe" in bl:
                prio = 80
            elif "cps" in bl or "cahier" in bl:
                prio = 60
            elif "avis" in bl:
                prio = 50
            elif "rc" in bl or "reglement" in bl:
                prio = 20
            else:
                prio = 10
            candidates.append((prio, int(info.file_size or 0), base, zf.read(name)))
    if not candidates:
        raise ValueError("Aucun fichier PDF trouvé dans l'archive DCE.")
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [(c[2], c[3]) for c in candidates]


def pick_bpde_pdf_from_zip(zip_path: Path, filename_hint: Optional[str] = None) -> Tuple[str, bytes]:
    """Select the most likely BPDE-bearing PDF inside a tender ZIP archive."""
    return pick_all_bpde_pdfs_from_zip(zip_path, filename_hint=filename_hint)[0]


def get_pdf_page_count(pdf_bytes: bytes) -> int:
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(pdf_bytes)
        try:
            return len(doc)
        finally:
            doc.close()
    except ImportError:
        import fitz

        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            return len(doc)
        finally:
            doc.close()


def find_bpde_pages_in_ocr_text(
    ocr_text: str,
    *,
    pdf_filename: Optional[str] = None,
    total_pages: Optional[int] = None,
    max_pages: int = 4,
) -> List[int]:
    """Parse `--- File: ... ---` and `--- Page N ---` markers in Tesseract/OCR text to find actual BPDE table pages."""
    ocr_s = str(ocr_text or "")
    if not ocr_s:
        return []
    cap = max(1, min(_MAX_VISION_PAGES, int(max_pages or 4)))

    # If a specific PDF filename is provided, narrow strictly to its `--- File: ... ---` section when present
    scoped_txt = ocr_s
    if pdf_filename:
        target_base = pdf_filename.rsplit("/", 1)[-1].strip().lower()
        file_sections = re.split(r"(?=^---\s*File:\s*)", ocr_s, flags=re.IGNORECASE | re.MULTILINE)
        for sec in file_sections:
            m_f = re.match(r"^---\s*File:\s*(.+?)\s*---", sec, flags=re.IGNORECASE)
            if not m_f:
                continue
            sec_name = m_f.group(1).strip().lower()
            sec_base = sec_name.rsplit("/", 1)[-1]
            if sec_name == pdf_filename.strip().lower() or (target_base and sec_base == target_base):
                scoped_txt = sec
                break

    page_parts = re.split(r"---\s*Page\s+(\d+)\s*---", scoped_txt, flags=re.IGNORECASE)
    if len(page_parts) < 3:
        return []

    _hdr_re = re.compile(
        r"bordereau\s+des\s+prix|d[eé]tail\s+estimatif|\bb\.?p\.?d\.?e\b|\bb\.?p\.?u\.?\b|\bd\.?q\.?e\b|consistance\s+de\s+la\s+prestation",
        re.IGNORECASE,
    )
    _col_res = (
        re.compile(r"d[eé]signation", re.IGNORECASE),
        re.compile(r"quantit[eé]|qt[eé]", re.IGNORECASE),
        re.compile(r"prix\s+unitaire|p\.?\s*u\.?\s*h\.?t", re.IGNORECASE),
        re.compile(r"unit[eé]\s+de\s+mesure|\bunite\b|\bunit[eé]\b", re.IGNORECASE),
        re.compile(r"total\s*(?:h\.?t|ttc)|hors\s+tva|taux\s+tva|\btva\s*\(", re.IGNORECASE),
        re.compile(r"n[°oº]\s*(?:de\s*)?prix", re.IGNORECASE),
    )

    scored: List[Tuple[int, int]] = []
    for i in range(1, len(page_parts) - 1, 2):
        try:
            pnum = int(page_parts[i])
        except ValueError:
            continue
        if pnum < 1 or (total_pages and pnum > total_pages):
            continue
        ptxt = page_parts[i + 1] or ""
        hdr_hits = len(_hdr_re.findall(ptxt))
        if hdr_hits == 0:
            continue
        col_hits = sum(1 for rx in _col_res if rx.search(ptxt))
        # Require strong table evidence (at least 2 column/total signals) so prose clauses never false-positive
        if col_hits < 2:
            continue
        score = hdr_hits * 5 + col_hits * 3
        scored.append((score, pnum))

    if not scored:
        return []
    scored.sort(key=lambda t: (-t[0], t[1]))
    picked = [p for _, p in scored[:cap]]
    # Include immediate continuation page if multi-page BPDE has room
    if total_pages and len(picked) < cap:
        nxt = max(picked) + 1
        if nxt <= total_pages and nxt not in picked:
            picked.append(nxt)
    return sorted(picked[:cap])


def detect_bpde_pages(
    pdf_bytes: bytes,
    *,
    ocr_text: str = "",
    pdf_filename: Optional[str] = None,
    max_pages: int = 4,
) -> List[int]:
    """Auto-detect 1-based BPDE page numbers from native text layer, OCR `--- Page N ---` markers, or TOC hints."""
    cap = max(1, min(_MAX_VISION_PAGES, int(max_pages or 4)))
    found: List[int] = []
    total = 0
    _bpde_hdr_pat = r"bordereau\s+des\s+prix|d[ée]tail\s+estimatif|\bb\.?p\.?d\.?e\b|avis\s+d['’]achat|consistance\s+de\s+la\s+prestation"
    _bpde_col_pat = r"d[ée]signation|quantit[ée]|qt[ée]|prix\s+unitaire|unit[ée]"
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(pdf_bytes)
        total = len(doc)
        try:
            for idx in range(total):
                txt = (doc[idx].get_textpage().get_text_range() or "").strip()
                if txt and re.search(_bpde_hdr_pat, txt, re.IGNORECASE) and re.search(_bpde_col_pat, txt, re.IGNORECASE):
                    found.append(idx + 1)
                if len(found) >= cap:
                    return found
        finally:
            doc.close()
    except ImportError:
        import fitz

        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        total = len(doc)
        try:
            for idx in range(total):
                txt = (doc[idx].get_text("text") or "").strip()
                if txt and re.search(_bpde_hdr_pat, txt, re.IGNORECASE) and re.search(_bpde_col_pat, txt, re.IGNORECASE):
                    found.append(idx + 1)
                if len(found) >= cap:
                    return found
        finally:
            doc.close()

    if found:
        return found

    # Scanned PDF fallback #1 (highest accuracy): parse `--- File: ... ---` & `--- Page N ---` OCR markers!
    ocr_s = str(ocr_text or "")
    if ocr_s:
        marker_pages = find_bpde_pages_in_ocr_text(
            ocr_s,
            pdf_filename=pdf_filename,
            total_pages=total or None,
            max_pages=cap,
        )
        if marker_pages:
            return marker_pages

    # Scanned PDF fallback #2: read TOC/page hints from OCR text (NEVER capture N°01/N°02 as page numbers!)
    if ocr_s:
        # 1. Trailing printed page number right after "(Signature et cachet ...)" following a BPDE heading
        for m in re.finditer(
            r"bordereau\s+des\s+prix.{0,2200}?\(\s*signature\s+et\s+cachet[^)]*\)\s*(\d{1,2})\b",
            ocr_s,
            re.IGNORECASE | re.DOTALL,
        ):
            p = int(m.group(1))
            if 2 <= p <= total and p not in found:
                found.append(p)
        # 2. TOC entries (multi-line allowed), stripping "N°01" tokens before reading trailing page number
        if not found:
            for m in re.finditer(
                r"bordereau\s+des\s+prix[^\n]*\n(?:[^\n]{4,180}\n)?[^\n]{4,180}",
                ocr_s,
                re.IGNORECASE,
            ):
                block = re.sub(r"\bn[°oº]\s*\d{1,2}\b", "", m.group(0), flags=re.IGNORECASE)
                m_pg = re.search(r"(?:\.{2,}|\"|''|\s)(\d{1,2})\s*$", block)
                if m_pg:
                    p = int(m_pg.group(1))
                    if 2 <= p <= total and p not in found:
                        found.append(p)
        # Expand +1 page offset (scanned Moroccan CPS often has a cover sheet so printed p.10 -> PDF p.11)
        if found:
            lo = max(1, min(found))
            hi = min(total, max(found) + 1)
            expanded = [p for p in range(lo, hi + 1)]
            if len(expanded) <= cap:
                found = expanded
            elif max(found) + 1 <= total and max(found) + 1 not in found:
                found.append(max(found) + 1)

    return sorted(found[:cap])


def render_pdf_pages_png(
    pdf_bytes: bytes,
    pages: Sequence[int],
    *,
    dpi: int = 180,
) -> List[Tuple[int, bytes]]:
    """Render selected 1-based PDF pages to optimized PNG bytes (pypdfium2 with PyMuPDF fallback)."""
    scale = max(1.0, min(3.5, float(dpi) / 72.0))
    rendered: List[Tuple[int, bytes]] = []
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(pdf_bytes)
        total = len(doc)
        try:
            for p in pages[:_MAX_VISION_PAGES]:
                if 1 <= int(p) <= total:
                    page = doc[int(p) - 1]
                    bitmap = page.render(scale=scale)
                    pil_img = bitmap.to_pil().convert("RGB")
                    buf = io.BytesIO()
                    pil_img.save(buf, format="PNG", optimize=True)
                    rendered.append((int(p), buf.getvalue()))
        finally:
            doc.close()
    except ImportError:
        import fitz

        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        total = len(doc)
        try:
            for p in pages[:_MAX_VISION_PAGES]:
                if 1 <= int(p) <= total:
                    pix = doc[int(p) - 1].get_pixmap(dpi=int(dpi))
                    rendered.append((int(p), pix.tobytes("png")))
        finally:
            doc.close()
    return rendered


def compare_portal_vs_pdf_bpde(
    portal_lines: Sequence[Dict[str, Any]],
    pdf_lines: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Cross-check BDC portal HTML lines against signed Avis/BPDE PDF rows and flag PORTAL_PDF_CONFLICT."""
    p_rows = [r for r in (portal_lines or []) if isinstance(r, dict)]
    d_rows = [r for r in (pdf_lines or []) if isinstance(r, dict)]
    if not p_rows or not d_rows:
        return []
    conflicts: List[Dict[str, Any]] = []
    if len(p_rows) != len(d_rows):
        conflicts.append({
            "type": "PORTAL_PDF_CONFLICT",
            "field": "row_count",
            "portal_value": len(p_rows),
            "pdf_value": len(d_rows),
            "detail": f"Nombre de lignes divergent : portail={len(p_rows)} vs PDF signé={len(d_rows)}.",
        })
    for idx in range(min(len(p_rows), len(d_rows))):
        pr, dr = p_rows[idx], d_rows[idx]
        pq = pr.get("quantity") if pr.get("quantity") is not None else pr.get("qty")
        dq = dr.get("qty") if dr.get("qty") is not None else dr.get("quantity")
        try:
            pq_f = float(pq) if pq is not None else None
            dq_f = float(dq) if dq is not None else None
        except (TypeError, ValueError):
            pq_f = dq_f = None
        if pq_f is not None and dq_f is not None and abs(pq_f - dq_f) > 1e-6:
            conflicts.append({
                "type": "PORTAL_PDF_CONFLICT",
                "line_order": idx + 1,
                "field": "quantity",
                "designation": str(pr.get("designation") or dr.get("designation") or "")[:120],
                "portal_value": pq_f,
                "pdf_value": dq_f,
                "detail": f"Ligne #{idx + 1} : quantité portail ({pq_f:g}) ≠ PDF signé ({dq_f:g}).",
            })
    return conflicts


_VISION_SYSTEM_PROMPT = (
    "Rôle : expert lecture de Bordereaux des Prix - Détail Estimatif (BPDE) sur scans de marchés publics marocains.\n"
    "Tâche : transcris EXACTEMENT les lignes visibles sur les images de pages PDF fournies.\n"
    "Règles strictes :\n"
    "1. ZERO invention, ZERO déduction : si une quantité ou unité est vide, coupée, masquée par un tampon ou illisible, "
    "retourne null et status='illegible'.\n"
    "2. Si le bordereau est numéroté (ex. BPDE N°01, N°02), utilise 'ref' = '<tableau>-P<N° de prix>' "
    "(ex. BPDE01-P1, BPDE01-P2, ..., BPDE02-P7). IMPORTANT : P<num> est le N° de LIGNE/PRIX dans le tableau, "
    "JAMAIS le numéro de page PDF !\n"
    "3. Respecte exactement la colonne 'Quantité' (ne confonds jamais avec '6 fois par an' dans le texte de la désignation).\n"
    "4. Indique le numéro de page réel (tel que fourni dans la légende avant chaque image).\n"
    "Réponds UNIQUEMENT en JSON valide conforme au schéma :\n"
    '{"tables":[{"label":"string","page":int}],"rows":[{"ref":"string","page":int,"designation":"<=160 car.",'
    '"unit":"string ou null","qty":number_or_null,"status":"ok|illegible|empty_cell",'
    '"confidence":"high|medium|low","note":"<=100 car. ou null"}]}'
)


def _norm_ref(val: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(val or "").upper())


def _token_overlap(a: str, b: str) -> float:
    ta = {w for w in re.findall(r"[a-z0-9]{3,}", (a or "").lower())}
    tb = {w for w in re.findall(r"[a-z0-9]{3,}", (b or "").lower())}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(1, min(len(ta), len(tb)))


def _normalize_vision_refs(vision_rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Repair Vision refs if the model accidentally put the PDF page number (e.g. BPDE01-P11) on every row."""
    rows = [dict(r) for r in (vision_rows or []) if isinstance(r, dict)]
    if not rows:
        return []
    # Group by prefix (e.g. BPDE01, BPDE02)
    groups: Dict[str, List[int]] = {}
    for idx, r in enumerate(rows):
        ref = str(r.get("ref") or "").strip().upper()
        m = re.match(r"^(BPDE\d*)-P?(\d+)$", ref)
        prefix = m.group(1) if m else "BPDE"
        groups.setdefault(prefix, []).append(idx)
    for prefix, idxs in groups.items():
        if len(idxs) >= 2:
            raw_refs = {str(rows[i].get("ref") or "").strip().upper() for i in idxs}
            # Duplicate ref across multiple rows (e.g. all BPDE01-P11) -> re-index sequentially P1..Pn
            if len(raw_refs) < len(idxs):
                for seq, i in enumerate(idxs, start=1):
                    rows[i]["ref"] = f"{prefix}-P{seq}"
    return rows


def build_bpde_diff(
    current_lines: Sequence[Dict[str, Any]],
    vision_rows: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Build a transparent row-by-row diff comparing current OCR/regex lines vs Gemini Vision rows."""
    cur_list = [c for c in (current_lines or []) if isinstance(c, dict)]
    cur_by_ref = {_norm_ref(c.get("ref")): c for c in cur_list if c.get("ref")}
    diff: List[Dict[str, Any]] = []

    for vr in _normalize_vision_refs(vision_rows):
        if not isinstance(vr, dict):
            continue
        v_ref = str(vr.get("ref") or "").strip()
        v_des = str(vr.get("designation") or "").strip()
        v_qty_raw = vr.get("qty")
        v_qty: Optional[float] = None
        if v_qty_raw is not None and v_qty_raw != "":
            try:
                v_qty = float(v_qty_raw)
            except (TypeError, ValueError):
                v_qty = None
        v_unit = str(vr.get("unit") or "").strip() or None
        v_status = str(vr.get("status") or ("ok" if v_qty is not None else "illegible")).strip().lower()
        v_page = int(vr["page"]) if str(vr.get("page") or "").isdigit() else None

        matched = cur_by_ref.get(_norm_ref(v_ref))
        if matched is None and v_des:
            best_score = 0.0
            for c in cur_list:
                sc = _token_overlap(str(c.get("designation") or ""), v_des)
                if sc > best_score:
                    best_score = sc
                    matched = c
            if best_score < 0.45:
                matched = None

        old_qty = None
        if matched is not None and matched.get("qty") is not None:
            try:
                old_qty = float(matched.get("qty"))
            except (TypeError, ValueError):
                old_qty = None
        old_status = str(matched.get("qty_ocr_status") or "") if matched else None

        if matched is None:
            change_type = "new_row"
        elif old_qty is None and v_qty is not None:
            change_type = "fill_missing"
        elif old_qty is not None and v_qty is not None and abs(old_qty - v_qty) > 1e-6:
            change_type = "update_qty"
        elif v_qty is None and old_qty is None:
            change_type = "still_missing"
        else:
            change_type = "match"

        diff.append({
            "ref": v_ref or (str(matched.get("ref") or "") if matched else "BPDE"),
            "page": v_page,
            "designation": v_des or (str(matched.get("designation") or "") if matched else ""),
            "old_qty": old_qty,
            "old_status": old_status,
            "vision_qty": v_qty,
            "vision_unit": v_unit,
            "vision_status": v_status,
            "confidence": str(vr.get("confidence") or "medium"),
            "note": str(vr.get("note") or "").strip() or None,
            "change_type": change_type,
        })
    return diff


async def extract_bpde_via_gemini_vision(
    *,
    page_images: Sequence[Tuple[int, bytes]],
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout_s: int = 45,
    config: Optional[Dict[str, Any]] = None,
    vision_caller: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Run Gemini Vision on rendered BPDE PNG pages and return structured rows + usage metrics."""
    if not page_images:
        raise ValueError("Aucune page PDF à analyser.")
    if vision_caller is not None:
        return await vision_caller(page_images=page_images, model=model, config=config)

    key = (api_key or settings.gemini_api_key or "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY non configurée.")
    cfg = config or {}
    chosen_model = str(model or cfg.get("v3_stage1_model") or cfg.get("default_model") or "gemini-2.5-flash-lite")

    from google import genai
    from google.genai import types

    contents: List[Any] = [
        "Voici les pages du BPDE à transcrire exactement. Ne déduis aucune quantité absente."
    ]
    for page_num, png_bytes in page_images:
        contents.append(f"--- PAGE PDF {int(page_num)} ---")
        contents.append(types.Part.from_bytes(data=png_bytes, mime_type="image/png"))

    client = genai.Client(api_key=key)
    in_t = out_t = think_t = latency_ms = 0
    cost_usd = 0.0
    last_exc: Optional[Exception] = None
    for attempt in range(2):
        gen_cfg = types.GenerateContentConfig(
            system_instruction=_VISION_SYSTEM_PROMPT,
            response_mime_type="application/json",
            temperature=0.0,
            max_output_tokens=2500,
        )
        t0 = time.monotonic()
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(model=chosen_model, contents=contents, config=gen_cfg),
            timeout=timeout_s,
        )
        latency_ms += int((time.monotonic() - t0) * 1000)
        a_in, a_out, a_think = _extract_usage_tokens(resp)
        in_t += a_in
        out_t += a_out
        think_t += a_think
        cost_usd += estimate_cost_usd(chosen_model, a_in, a_out, a_think, cfg)
        raw = getattr(resp, "text", "") or ""
        try:
            parsed = parse_api_json(raw)
            rows = [r for r in (parsed.get("rows") or []) if isinstance(r, dict)]
            tables = [t for t in (parsed.get("tables") or []) if isinstance(t, dict)]
            return {
                "model": chosen_model,
                "pages_scanned": [int(p) for p, _ in page_images],
                "tables": tables,
                "rows": rows,
                "input_tokens": in_t,
                "output_tokens": out_t,
                "thinking_tokens": think_t,
                "cost_usd": round(cost_usd, 6),
                "latency_ms": latency_ms,
            }
        except (ValueError, Exception) as exc:
            last_exc = exc
            if attempt == 0:
                logger.warning("BPDE Vision returned invalid JSON (%s); retrying once.", exc)
    assert last_exc is not None
    raise last_exc


def pick_avis_rc_pdf_from_zip(zip_path: Path) -> Tuple[str, bytes]:
    """Select the French Avis (preferred) or RC cover PDF inside a tender ZIP archive."""
    if not zip_path.exists():
        raise FileNotFoundError(f"Archive DCE introuvable : {zip_path.name}")
    candidates: List[Tuple[int, int, str, bytes]] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename
            if name.startswith("__MACOSX") or info.is_dir() or not name.lower().endswith(".pdf"):
                continue
            base = Path(name).name
            bl = base.lower()
            if "avis" in bl and ("fr" in bl or "ar" not in bl):
                prio = 100
            elif "avis" in bl:
                prio = 80
            elif "rc" in bl or "reglement" in bl:
                prio = 60
            elif "cps" in bl:
                prio = 40
            else:
                prio = 10
            candidates.append((prio, -int(info.file_size or 0), base, zf.read(name)))
    if not candidates:
        raise ValueError("Aucun fichier PDF trouvé dans l'archive DCE.")
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return candidates[0][2], candidates[0][3]


_AVIS_VISION_SYSTEM_PROMPT = (
    "Rôle : analyste DCE marchés publics marocains.\n"
    "Tâche : lis les images de l'AVIS d'appel d'offres / page de garde fournies et extrais UNIQUEMENT ce qui est écrit.\n"
    "Règles strictes :\n"
    "1. ZERO invention : si un champ est absent ou illisible, retourne null.\n"
    "2. Ne confonds jamais le prix d'achat du dossier ou la caution provisoire avec l'estimation du coût des prestations.\n"
    "3. Pour visite_obligatoire : true uniquement si le texte mentionne une visite obligatoire / exigée, false si explicitement non obligatoire, sinon null.\n"
    "4. Pour regulation_regime : 'internal_sdl' si un règlement interne d'une SDL / société de développement local est cité, "
    "'decree_2_22_431' si le Décret n° 2-22-431 est cité, sinon 'unknown'.\n"
    "Réponds UNIQUEMENT en JSON valide conforme au schéma :\n"
    '{"estimation_mad_ttc":number_or_null,"caution_provisoire_mad":number_or_null,'
    '"visite_obligatoire":bool_or_null,"visite_date":"<=60 car. ou null",'
    '"deadline_str":"<=60 car. ou null","regulation_regime":"decree_2_22_431|internal_sdl|special_other|unknown",'
    '"regulation_source_quote":"<=140 car. ou null","award_mode":"mieux_disante|moins_disante|unknown",'
    '"site_location":"<=100 car. ou null","confidence":"high|medium|low","notes":["<=100 car."]}'
)


def build_avis_diff(
    extracted: Dict[str, Any],
    *,
    ao_detail: Optional[Any] = None,
    tender: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Compare Vision-extracted Avis/RC facts against DB `ao_details`/`tenders` values."""
    def _num(v: Any) -> Optional[float]:
        if v is None or v == "":
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    rows: List[Dict[str, Any]] = []
    # Estimation TTC
    v_est = _num(extracted.get("estimation_mad_ttc"))
    db_est = _num(getattr(ao_detail, "estimation_mad", None)) if ao_detail else None
    rows.append({
        "field": "estimation_mad",
        "label": "Estimation MO TTC",
        "db_value": f"{int(round(db_est)):,} DH".replace(",", " ") if db_est is not None else "—",
        "vision_value": f"{int(round(v_est)):,} DH".replace(",", " ") if v_est is not None else "—",
        "status": "match" if (v_est is not None and db_est is not None and abs(v_est - db_est) <= 1.0) else ("mismatch" if (v_est is not None and db_est is not None) else ("vision_only" if v_est is not None else "missing")),
    })
    # Caution provisoire
    v_cau = _num(extracted.get("caution_provisoire_mad"))
    db_cau = _num(getattr(ao_detail, "caution_provisoire_mad", None)) if ao_detail else None
    rows.append({
        "field": "caution_provisoire_mad",
        "label": "Caution provisoire",
        "db_value": f"{int(round(db_cau)):,} DH".replace(",", " ") if db_cau is not None else "—",
        "vision_value": f"{int(round(v_cau)):,} DH".replace(",", " ") if v_cau is not None else "—",
        "status": "match" if (v_cau is not None and db_cau is not None and abs(v_cau - db_cau) <= 1.0) else ("mismatch" if (v_cau is not None and db_cau is not None) else ("vision_only" if v_cau is not None else "missing")),
    })
    # Visite obligatoire
    v_vis = extracted.get("visite_obligatoire")
    db_vis = bool(getattr(ao_detail, "visite_obligatoire", False)) if ao_detail is not None else None
    rows.append({
        "field": "visite_obligatoire",
        "label": "Visite obligatoire",
        "db_value": ("Oui" if db_vis else "Non") if db_vis is not None else "—",
        "vision_value": ("Oui" if v_vis is True else ("Non" if v_vis is False else "—")) + (f" ({extracted.get('visite_date')})" if extracted.get("visite_date") else ""),
        "status": "match" if (v_vis is not None and db_vis is not None and bool(v_vis) == db_vis) else ("mismatch" if (v_vis is not None and db_vis is not None) else "missing"),
    })
    # Deadline
    db_dl = str(getattr(tender, "deadline_at", None) or "")[:16] if tender is not None else ""
    v_dl = str(extracted.get("deadline_str") or "")
    rows.append({
        "field": "deadline_at",
        "label": "Date limite",
        "db_value": db_dl or "—",
        "vision_value": v_dl or "—",
        "status": "info" if v_dl else "missing",
    })
    # Regulation regime
    v_reg = str(extracted.get("regulation_regime") or "unknown")
    v_q = str(extracted.get("regulation_source_quote") or "")
    rows.append({
        "field": "regulation_regime",
        "label": "Régime juridique",
        "db_value": "—",
        "vision_value": f"{v_reg}" + (f" ({v_q})" if v_q else ""),
        "status": "info" if v_reg != "unknown" else "missing",
    })
    return rows


async def verify_avis_rc_via_gemini_vision(
    *,
    page_images: Sequence[Tuple[int, bytes]],
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout_s: int = 45,
    config: Optional[Dict[str, Any]] = None,
    vision_caller: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Run Gemini Vision on AVIS / RC cover pages (typically 1-2 pages) to verify key bid terms."""
    if not page_images:
        raise ValueError("Aucune page Avis/RC à analyser.")
    if vision_caller is not None:
        return await vision_caller(page_images=page_images, model=model, config=config)

    key = (api_key or settings.gemini_api_key or "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY non configurée.")
    cfg = config or {}
    chosen_model = str(model or cfg.get("v3_stage1_model") or cfg.get("default_model") or "gemini-2.5-flash-lite")

    from google import genai
    from google.genai import types

    contents: List[Any] = [
        "Extrais exactement les champs demandés depuis cette page d'Avis / Règlement de Consultation."
    ]
    for page_num, png_bytes in page_images:
        contents.append(f"--- PAGE PDF {int(page_num)} ---")
        contents.append(types.Part.from_bytes(data=png_bytes, mime_type="image/png"))

    client = genai.Client(api_key=key)
    gen_cfg = types.GenerateContentConfig(
        system_instruction=_AVIS_VISION_SYSTEM_PROMPT,
        response_mime_type="application/json",
        temperature=0.0,
        max_output_tokens=1500,
    )
    t0 = time.monotonic()
    resp = await asyncio.wait_for(
        client.aio.models.generate_content(model=chosen_model, contents=contents, config=gen_cfg),
        timeout=timeout_s,
    )
    latency_ms = int((time.monotonic() - t0) * 1000)
    in_t, out_t, think_t = _extract_usage_tokens(resp)
    cost_usd = estimate_cost_usd(chosen_model, in_t, out_t, think_t, cfg)
    parsed = parse_api_json(getattr(resp, "text", "") or "")
    return {
        "model": chosen_model,
        "pages_scanned": [int(p) for p, _ in page_images],
        "extracted": parsed,
        "cost_usd": round(cost_usd, 6),
        "latency_ms": latency_ms,
    }


def _norm_bpde_key(val: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(val or "").upper())


def needs_auto_bpde_vision(
    pricing_limits: Optional[Dict[str, Any]],
    *,
    source_type: str = "ao",
) -> bool:
    """Return True when an AO has missing, empty, or OCR-ambiguous BPDE rows needing Vision verification."""
    if (source_type or "ao").lower() != "ao":
        return False
    pl = pricing_limits if isinstance(pricing_limits, dict) else {}
    lines = [b for b in (pl.get("bpde_lines") or []) if isinstance(b, dict)]
    if not lines:
        return True
    for b in lines:
        st = str(b.get("qty_ocr_status") or "").lower()
        if st in ("verified_vision", "verified_manual") and b.get("qty") is not None:
            continue
        if b.get("qty") is None or st in ("missing_verify_pdf", "missing", "ambiguous", "illegible"):
            return True
    return False


def needs_auto_bpde_reprice(
    pricing_limits: Optional[Dict[str, Any]],
    *,
    source_type: str = "ao",
) -> bool:
    """Return True when an AO has usable BPDE lines (with quantities) that are not yet priced."""
    if (source_type or "ao").lower() != "ao":
        return False
    pl = pricing_limits if isinstance(pricing_limits, dict) else {}
    lines = [b for b in (pl.get("bpde_lines") or []) if isinstance(b, dict)]
    if not lines:
        return False
    rollup = pl.get("bpde_cost_rollup") if isinstance(pl.get("bpde_cost_rollup"), dict) else {}
    if rollup.get("complete"):
        return False
    return any(b.get("qty") is not None and b.get("pu_ht") is None for b in lines)


def merge_vision_rows_into_overrides(
    existing_overrides: Optional[List[Dict[str, Any]]],
    current_lines: Optional[List[Dict[str, Any]]],
    vision_rows: Optional[List[Dict[str, Any]]],
    *,
    actor: str = "auto_vision_ai",
) -> List[Dict[str, Any]]:
    """Merge Vision-extracted BPDE rows into overrides while NEVER overwriting manual_user / manual_quote entries."""
    from datetime import datetime, timezone

    now_iso = datetime.now(timezone.utc).isoformat()
    by_key: Dict[str, Dict[str, Any]] = {}
    for ov in (existing_overrides or []):
        if isinstance(ov, dict) and ov.get("ref"):
            by_key[_norm_bpde_key(ov["ref"])] = dict(ov)

    diff = build_bpde_diff(list(current_lines or []), list(vision_rows or []))
    for d in diff:
        ref = str(d.get("ref") or "").strip()
        if not ref:
            continue
        k = _norm_bpde_key(ref)
        prev = by_key.get(k) or {}
        if str(prev.get("source") or "").lower() == "manual_user" and prev.get("qty") is not None:
            continue  # Preserve user-edited quantity/unit
        v_qty = d.get("vision_qty")
        if v_qty is None and prev.get("qty") is None:
            continue  # Nothing actionable to apply
        row = dict(prev)
        row.update({
            "ref": ref,
            "designation": str(d.get("designation") or prev.get("designation") or "")[:160],
            "unit": d.get("vision_unit") or prev.get("unit"),
            "qty": v_qty if v_qty is not None else prev.get("qty"),
            "page": d.get("page") if d.get("page") is not None else prev.get("page"),
            "source": "vision_ai",
            "note": d.get("note") or prev.get("note"),
            "verified_by": actor,
            "verified_at": now_iso,
        })
        by_key[k] = row
    return list(by_key.values())


async def auto_verify_and_reprice_bpde(
    *,
    portal_id: int,
    zip_path: Path,
    ocr_text: str,
    title: str,
    buyer_name: str,
    estimation_mad_ttc: Optional[float],
    contract_context: str,
    pricing_limits: Dict[str, Any],
    existing_overrides: Optional[List[Dict[str, Any]]],
    config: Dict[str, Any],
    source_type: str = "ao",
    actor: str = "auto_vision_ai",
    vision_caller: Optional[Callable[..., Any]] = None,
    stage_caller: Optional[Callable[..., Any]] = None,
    max_pages: int = 4,
    reprice_with_stage2: bool = True,
) -> Dict[str, Any]:
    """Automatically run BPDE Vision verification (when OCR missed/degraded rows) followed by Stage 2 re-pricing.

    Never overwrites `manual_user` quantities or `manual_quote` supplier unit prices.
    When `reprice_with_stage2=False`, Vision extracts authoritative BPDE rows and defers
    per-line pricing to the Unified Cost Orchestrator (avoiding blind `flash-lite` guesses).
    Gracefully returns a structured status dict if the ZIP, pages, or provider are unavailable.
    """
    from datetime import datetime, timezone

    want_vision = needs_auto_bpde_vision(pricing_limits, source_type=source_type)
    want_reprice = bool(reprice_with_stage2) and needs_auto_bpde_reprice(pricing_limits, source_type=source_type)
    merged = [dict(x) for x in (existing_overrides or []) if isinstance(x, dict)]
    meta: Dict[str, Any] = {
        "attempted_at": datetime.now(timezone.utc).isoformat(),
        "zip_sig": f"{zip_path.stat().st_size}:{int(zip_path.stat().st_mtime)}" if zip_path.exists() else None,
        "vision_triggered": False,
        "reprice_triggered": False,
        "vision_status": "skipped",
        "reprice_status": "skipped",
        "pages_scanned": [],
        "rows_extracted": 0,
        "lines_priced": 0,
        "cost_usd": 0.0,
        "latency_ms": 0,
        "input_tokens": 0,
        "output_tokens": 0,
    }
    if not want_vision and not want_reprice:
        return {"ran": False, "overrides": merged, "meta": meta}

    # Step 1: Automatic surgical Vision verification when OCR missed/ambiguous BPDE
    vision_lines_candidate = [dict(b) for b in (pricing_limits.get("bpde_lines") or []) if isinstance(b, dict)]
    if want_vision and zip_path.exists():
        meta["vision_triggered"] = True
        try:
            pdf_name, pdf_bytes = await asyncio.to_thread(pick_bpde_pdf_from_zip, zip_path, None)
            pages = await asyncio.to_thread(detect_bpde_pages, pdf_bytes, ocr_text=ocr_text, pdf_filename=pdf_name, max_pages=max_pages)
            if not pages:
                try:
                    all_pdfs = await asyncio.to_thread(pick_all_bpde_pdfs_from_zip, zip_path, None)
                    for cand_name, cand_bytes in all_pdfs:
                        if cand_name == pdf_name:
                            continue
                        cand_pages = await asyncio.to_thread(detect_bpde_pages, cand_bytes, ocr_text=ocr_text, pdf_filename=cand_name, max_pages=max_pages)
                        if cand_pages:
                            pdf_name, pdf_bytes, pages = cand_name, cand_bytes, cand_pages
                            break
                except Exception:
                    pass
            meta["pdf_file"] = pdf_name
            if not pages:
                meta["vision_status"] = "pages_not_found"
            else:
                page_images = await asyncio.to_thread(render_pdf_pages_png, pdf_bytes, pages, dpi=180)
                vision_res = await extract_bpde_via_gemini_vision(
                    page_images=page_images,
                    model=str(config.get("v3_stage1_model") or config.get("default_model") or "gemini-2.5-flash-lite"),
                    config=config,
                    timeout_s=int(config.get("timeout_s") or 45),
                    vision_caller=vision_caller,
                )
                v_rows = list(vision_res.get("rows") or [])
                meta["pages_scanned"] = list(vision_res.get("pages_scanned") or pages)
                meta["rows_extracted"] = len(v_rows)
                meta["cost_usd"] = round(float(meta["cost_usd"]) + float(vision_res.get("cost_usd") or 0.0), 6)
                meta["latency_ms"] += int(vision_res.get("latency_ms") or 0)
                if v_rows:
                    merged = merge_vision_rows_into_overrides(
                        merged, vision_lines_candidate, v_rows, actor=actor
                    )
                    # Build updated line list for immediate Stage 2 repricing
                    by_k = {_norm_bpde_key(x.get("ref")): dict(x) for x in merged if x.get("ref")}
                    reconciled_lines: List[Dict[str, Any]] = []
                    seen_k = set()
                    for bl in vision_lines_candidate:
                        k = _norm_bpde_key(bl.get("ref"))
                        if k and k in by_k:
                            reconciled_lines.append(by_k[k])
                            seen_k.add(k)
                        elif bl.get("qty") is not None and str(bl.get("qty_ocr_status") or "").lower() not in ("missing_verify_pdf", "missing", "ambiguous", "illegible"):
                            reconciled_lines.append(bl)
                            if k:
                                seen_k.add(k)
                    for k, ov_r in by_k.items():
                        if k not in seen_k:
                            reconciled_lines.append(ov_r)
                    vision_lines_candidate = reconciled_lines
                    meta["vision_status"] = "ok"
                    want_reprice = bool(reprice_with_stage2) and any(
                        r.get("qty") is not None and not (str(r.get("pu_source") or "").lower() == "manual_quote" and r.get("pu_ht") is not None)
                        for r in vision_lines_candidate
                    )
                else:
                    meta["vision_status"] = "empty"
        except Exception as exc:
            logger.warning("Auto BPDE Vision failed for #%s: %s", portal_id, exc)
            meta["vision_status"] = f"error:{type(exc).__name__}"
    elif want_vision and not zip_path.exists():
        meta["vision_status"] = "no_zip"

    # Step 2: Automatic Stage 2 re-pricing once we have BPDE lines with quantities
    if want_reprice and vision_lines_candidate:
        priced_candidates = [b for b in vision_lines_candidate if b.get("qty") is not None]
        if priced_candidates:
            meta["reprice_triggered"] = True
            try:
                from src.engine.v3.pipeline import reprice_bpde_lines_with_stage2

                rp_res = await reprice_bpde_lines_with_stage2(
                    bpde_lines=priced_candidates,
                    title=title,
                    buyer_name=buyer_name,
                    estimation_mad_ttc=estimation_mad_ttc,
                    contract_context=contract_context,
                    config=config,
                    stage_caller=stage_caller,
                )
                now_iso = datetime.now(timezone.utc).isoformat()
                by_key: Dict[str, Dict[str, Any]] = {_norm_bpde_key(x.get("ref")): dict(x) for x in merged if x.get("ref")}
                line_map = {_norm_bpde_key(b.get("ref")): b for b in priced_candidates if b.get("ref")}
                priced_cnt = 0
                for est in (rp_res.get("line_estimates") or []):
                    k = _norm_bpde_key(est.get("ref"))
                    if k in by_key and str(by_key[k].get("pu_source") or "").lower() == "manual_quote" and by_key[k].get("pu_ht") is not None:
                        continue  # Never overwrite a real supplier quote
                    base = by_key.get(k) or line_map.get(k) or {}
                    by_key[k] = {
                        "ref": base.get("ref") or est["ref"],
                        "designation": str(base.get("designation") or "")[:160],
                        "unit": base.get("unit"),
                        "qty": base.get("qty"),
                        "page": base.get("page"),
                        "source": base.get("verified_source") or base.get("source") or "ai_estimate",
                        "pu_ht": est["pu_ht"],
                        "pu_ht_min": est.get("pu_ht_min"),
                        "pu_ht_max": est.get("pu_ht_max"),
                        "pu_source": "ai_estimate",
                        "note": est.get("basis") or base.get("note") or None,
                        "verified_by": actor,
                        "verified_at": now_iso,
                    }
                    priced_cnt += 1
                merged = list(by_key.values())
                meta["lines_priced"] = priced_cnt
                meta["reprice_status"] = "ok" if priced_cnt > 0 else "empty"
                meta["cost_usd"] = round(float(meta["cost_usd"]) + float(rp_res.get("cost_usd") or 0.0), 6)
                meta["latency_ms"] += int(rp_res.get("latency_ms") or 0)
                meta["input_tokens"] += int(rp_res.get("input_tokens") or 0)
                meta["output_tokens"] += int(rp_res.get("output_tokens") or 0)
            except Exception as exc:
                logger.warning("Auto BPDE reprice failed for #%s: %s", portal_id, exc)
                meta["reprice_status"] = f"error:{type(exc).__name__}"

    ran = bool(meta["vision_triggered"] or meta["reprice_triggered"])
    return {"ran": ran, "overrides": merged, "meta": meta}
