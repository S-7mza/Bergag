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


def pick_bpde_pdf_from_zip(zip_path: Path, filename_hint: Optional[str] = None) -> Tuple[str, bytes]:
    """Select the most likely BPDE-bearing PDF inside a tender ZIP archive."""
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
            elif "rc" in bl or "reglement" in bl:
                prio = 20
            else:
                prio = 10
            candidates.append((prio, int(info.file_size or 0), base, zf.read(name)))
    if not candidates:
        raise ValueError("Aucun fichier PDF trouvé dans l'archive DCE.")
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return candidates[0][2], candidates[0][3]


def get_pdf_page_count(pdf_bytes: bytes) -> int:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        return len(doc)
    finally:
        doc.close()


def detect_bpde_pages(
    pdf_bytes: bytes,
    *,
    ocr_text: str = "",
    max_pages: int = 4,
) -> List[int]:
    """Auto-detect 1-based BPDE page numbers from native text layer or OCR TOC/page markers."""
    import pypdfium2 as pdfium

    cap = max(1, min(_MAX_VISION_PAGES, int(max_pages or 4)))
    doc = pdfium.PdfDocument(pdf_bytes)
    total = len(doc)
    found: List[int] = []
    try:
        for idx in range(total):
            txt = (doc[idx].get_textpage().get_text_range() or "").strip()
            if txt and re.search(
                r"bordereau\s+des\s+prix|d[ée]tail\s+estimatif|\bb\.?p\.?d\.?e\b",
                txt,
                re.IGNORECASE,
            ):
                # Prefer real table pages over table-of-contents pages
                if re.search(r"d[ée]signation|quantit[ée]|prix\s+unitaire|unit[ée]", txt, re.IGNORECASE):
                    found.append(idx + 1)
            if len(found) >= cap:
                return found
    finally:
        doc.close()

    if found:
        return found

    # Scanned PDF fallback: read TOC/page hints from OCR text (NEVER capture N°01/N°02 as page numbers!)
    ocr_s = str(ocr_text or "")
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
    """Render selected 1-based PDF pages to optimized PNG bytes."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(pdf_bytes)
    total = len(doc)
    scale = max(1.0, min(3.5, float(dpi) / 72.0))
    rendered: List[Tuple[int, bytes]] = []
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
    return rendered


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
