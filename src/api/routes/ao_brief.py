import asyncio
import io
import json
import logging
import re
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.auth import User, get_current_user, require_role, user_can_access_profile
from src.database.session import get_db_session
from src.engine.award_similarity import AwardSimilarityEngine
from src.models.tender import AoDetail, Award, Buyer, Tender
from src.profiles.loader import load_profile
from src.scraper.attachment_worker import AttachmentWorker

logger = logging.getLogger(__name__)

router = APIRouter(tags=["AO AI Brief"])

ATTACHMENTS_CACHE_DIR = Path("data/attachments")
AO_BRIEFS_DIR = Path("data/ao_briefs")
VALID_DECISIONS = {"", "GO", "STUDY", "NO-GO"}


def _brief_path(portal_id: int, tenant_id: Optional[object] = None) -> Path:
    from src.core.tenant_context import tenant_scoped_dir

    target_dir = tenant_scoped_dir(AO_BRIEFS_DIR, tenant_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir / f"ao_brief_{portal_id}.json"


def _brief_images_dir(tenant_id: Optional[object] = None) -> Path:
    from src.core.tenant_context import tenant_scoped_dir

    return tenant_scoped_dir(AI_BRIEF_IMAGES_DIR, tenant_id)


def load_ao_brief(portal_id: int, tenant_id: Optional[object] = None) -> Dict[str, Any]:
    from src.core.tenant_context import tenant_scoped_dir

    path = tenant_scoped_dir(AO_BRIEFS_DIR, tenant_id) / f"ao_brief_{portal_id}.json"
    if not path.exists():
        return {
            "portal_id": portal_id,
            "decision": "",
            "summary": "",
            "updated_at": None,
            "updated_by": None,
            "validation_history": None,
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            "portal_id": portal_id,
            "decision": data.get("decision", ""),
            "summary": data.get("summary", ""),
            "updated_at": data.get("updated_at"),
            "updated_by": data.get("updated_by"),
            "validation_history": data.get("validation_history"),
        }
    except Exception:
        return {
            "portal_id": portal_id,
            "decision": "",
            "summary": "",
            "updated_at": None,
            "updated_by": None,
            "validation_history": None,
        }


def save_ao_brief(
    portal_id: int,
    decision: str,
    summary: str,
    updated_by: str,
    validation_history: Optional[Dict[str, Any]] = None,
    tenant_id: Optional[object] = None,
) -> Dict[str, Any]:
    existing = load_ao_brief(portal_id, tenant_id=tenant_id)
    eff_hist = validation_history if validation_history is not None else existing.get("validation_history")
    payload = {
        "portal_id": portal_id,
        "decision": decision,
        "summary": summary,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "updated_by": updated_by,
        "validation_history": eff_hist,
    }
    _brief_path(portal_id, tenant_id=tenant_id).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return payload


def classify_dce_file_priority(
    filename: str,
    source_type: str = "ao",
    doc_type: Optional[str] = None,
) -> Tuple[int, str]:
    """Ranks attachment files cleanly across Additifs, RC, BPDE, CPS, and Annexes."""
    name = (filename or "").lower()
    dt = (doc_type or "").strip().lower()
    is_additif = bool(re.search(r"(?:^|[^a-z0-9])(additif|rectificatif|modificatif|erratum)(?:$|[^a-z0-9])", name))
    is_cps = dt == "cps" or bool(re.search(r"(?:^|[^a-z0-9])(cps|cctp|tdr|termes|cahier|charge|prescription|technique|descriptif|specification|spécification|fiche)(?:$|[^a-z0-9])", name))
    is_bpde = dt == "bpde" or bool(re.search(r"(?:^|[^a-z0-9])(bpde|bpu|dqe|bordereau|detail[\s_-]*estimatif|détail[\s_-]*estimatif|prix)(?:$|[^a-z0-9])", name))
    is_rc = dt in ("rc", "avis") or bool(re.search(r"(?:^|[^a-z0-9])(rc|reglement|règlement|avis)(?:$|[^a-z0-9])", name))

    if is_additif:
        return (0, "Additif / Rectificatif")
    if source_type == "bdc":
        if is_cps:
            return (1, "CPS / Technique")
        if is_bpde:
            return (2, "BPDE / Prix")
        if is_rc:
            return (3, "RC / Avis")
        return (4, "Annexe")

    if is_rc:
        return (1, "RC / Avis")
    if is_bpde:
        return (2, "BPDE / Prix")
    if is_cps:
        return (3, "CPS / Technique")
    return (4, "Annexe")


_BPDE_PRIORITY_RE = re.compile(
    r"(?:bordereau\s+des\s+prix|d[ée]tail\s+estimatif|\bb\.?p\.?d\.?e\b|\bb\.?p\.?u\.?\b|\bd\.?q\.?e\b|"
    r"consistance\s+de\s+la\s+prestation)",
    re.IGNORECASE,
)
_BPDE_TABLE_COL_RE = re.compile(
    r"(?:d[ée]signation|quantit[ée]|qt[ée]|prix\s+unitaire|total\s*(?:h\.?t|ttc)|hors\s+tva|taux\s+tva|unit[ée]\s+de\s+mesure)",
    re.IGNORECASE,
)
_CRITICAL_CLAUSE_RE = re.compile(
    r"(?:caution|d[ée]lai|p[ée]nalit[ée]|garantie|retenue|r[ée]vision\s+des\s+prix|"
    r"qualification|classification|agr[ée]ment|chiffre\s+d['’]affaires|capacit[ée]|"
    r"[ée]chantillon|d[ée]monstration|visite\s+des\s+lieux|crit[èe]re|notation|"
    r"mieux[\s\-]?disant|jugement\s+des\s+offres|dossier\s+administratif|dossier\s+technique|"
    r"offre\s+technique|modalit[ée]s?\s+de\s+r[èe]glement|sous[\s\-]?traitance|"
    r"reconduct|tous\s+les\s+(?:six|6|trois|3)\s+mois|[ée]talonnage|organisme\s+agr[ée][ée]|lot\s+\d+)",
    re.IGNORECASE,
)
_GENERAL_CLAUSE_RE = re.compile(
    r"(?:r[èe]glement\s+des\s+march[ée]s|annexe|acte\s+d['’]engagement|d[ée]claration\s+sur\s+l['’]honneur|article\s+\d+)",
    re.IGNORECASE,
)


def _smart_slice_procurement_text(text: str, slice_limit: int) -> Tuple[str, bool]:
    """Priority-tiered procurement slicer: ALWAYS reserves space for BPDE/DQE tables even on late pages.

    - Tier 0 (BPDE/BPU/DQE tables with column/total signals): picked FIRST across the whole document
      (so a BPDE on Page 33 of a 34-page CPS is NEVER evicted by `Article 1..10` boilerplate!).
    - Tier 1 (eliminatory/financial/evaluation clauses): fills next budget.
    - Tier 2 (general `Article N` / administrative text): fills leftover budget only.
    - Selected blocks are re-ordered into original document order before joining.
    """
    if len(text) <= slice_limit:
        return text, False

    head_budget = max(600, int(slice_limit * 0.20))
    tail_budget = max(800, slice_limit - head_budget - 140)
    head = text[:head_budget].rstrip()

    remainder = text[head_budget:]
    raw_blocks = [p.strip() for p in re.split(r"\n{2,}", remainder) if p.strip()]
    paragraphs: List[str] = []
    for blk in raw_blocks:
        if len(blk) <= 1200:
            paragraphs.append(blk)
        else:
            paragraphs.extend([ln.strip() for ln in blk.splitlines() if ln.strip()])

    tier0: List[Tuple[int, str]] = []
    tier1: List[Tuple[int, str]] = []
    tier2: List[Tuple[int, str]] = []
    for idx, p in enumerate(paragraphs):
        if _BPDE_PRIORITY_RE.search(p) and _BPDE_TABLE_COL_RE.search(p):
            tier0.append((idx, p if len(p) <= 1600 else (p[:1600].rstrip() + "...")))
        elif _CRITICAL_CLAUSE_RE.search(p):
            tier1.append((idx, p if len(p) <= 950 else (p[:950].rstrip() + "...")))
        elif _GENERAL_CLAUSE_RE.search(p):
            tier2.append((idx, p if len(p) <= 850 else (p[:850].rstrip() + "...")))

    picked_indexed: List[Tuple[int, str]] = []
    used = 0
    # Guarantee BPDE/price schedule gets first claim (up to 40% of tail budget, or full if small)
    t0_cap = max(1600, int(tail_budget * 0.40))
    t0_used = 0
    for idx, chunk in tier0:
        if used + len(chunk) + 2 > tail_budget or t0_used + len(chunk) + 2 > t0_cap:
            continue
        picked_indexed.append((idx, chunk))
        used += len(chunk) + 2
        t0_used += len(chunk) + 2

    for bucket in (tier1, tier2):
        for idx, chunk in bucket:
            if used + len(chunk) + 2 > tail_budget:
                continue
            picked_indexed.append((idx, chunk))
            used += len(chunk) + 2

    if picked_indexed:
        picked_indexed.sort(key=lambda t: t[0])
        combined = (
            f"{head}\n\n[... Extraits ciblés des clauses clés (BPDE, qualifications, délais, notation, prix) ...]\n\n"
            + "\n\n".join(ch for _, ch in picked_indexed)
            + "\n[... tronqué pour respecter la limite de contexte ...]"
        )
        return combined[: slice_limit + 160], True

    return head + "\n[... tronqué pour respecter la limite de contexte ...]", True


def slice_extracted_result_for_prompt(
    result: Any,
    *,
    zip_name: str = "",
    max_chars: int = 45000,
    source_type: str = "ao",
) -> Dict[str, Any]:
    """Pure in-memory slicing of an already-extracted `ArchiveExtractionResult` to any char budget."""
    ranked = sorted(
        list(getattr(result, "files", None) or []),
        key=lambda f: (
            classify_dce_file_priority(f.filename, source_type=source_type, doc_type=getattr(f, "doc_type", None))[0],
            f.filename.lower(),
        ),
    )

    files_included: List[Dict[str, Any]] = []
    files_skipped: List[str] = []
    files_manifest: List[str] = []
    sections: List[str] = []
    remaining = max(4000, int(max_chars))

    for idx, ef in enumerate(ranked):
        prio, role_label = classify_dce_file_priority(
            ef.filename,
            source_type=source_type,
            doc_type=getattr(ef, "doc_type", None),
        )
        raw_lines = [re.sub(r"[ \t]{3,}", "  ", ln).rstrip() for ln in (ef.text or "").splitlines()]
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(raw_lines)).strip()
        orig_len = len(text)
        if not text:
            files_skipped.append(f"{ef.filename} (aucun texte extractible / scan)")
            files_manifest.append(f"- {ef.filename} [{role_label}] : NON LU (PDF scanné / binaire sans texte)")
            continue
        if remaining <= 400:
            files_skipped.append(f"{ef.filename} (budget caractères atteint)")
            files_manifest.append(f"- {ef.filename} [{role_label}] : NON INCLUS ({orig_len} car. — budget atteint)")
            continue

        files_left = max(1, len(ranked) - idx)
        fair_share = max(2500, remaining // files_left)
        if source_type == "bdc" and prio in (0, 1):
            top_share_ratio = 0.55
        elif source_type == "ao" and prio in (0, 2, 3):
            top_share_ratio = 0.50
        else:
            top_share_ratio = 0.42
        slice_limit = min(remaining, max(fair_share, int(max_chars * top_share_ratio)))

        sliced_text, truncated = _smart_slice_procurement_text(text, slice_limit)
        remaining -= len(sliced_text)
        sections.append(f"### Fichier : {ef.filename} [{role_label}]\n{sliced_text}")
        pct_cov = min(100, int(round((len(sliced_text) / max(1, orig_len)) * 100)))
        status_lbl = f"Extrait ciblé (~{pct_cov}% sur {orig_len:,} car.)" if truncated else f"Complet ({orig_len:,} car.)"
        files_manifest.append(f"- {ef.filename} [{role_label}] : {status_lbl}")
        files_included.append({
            "filename": ef.filename,
            "role": role_label,
            "doc_type": getattr(ef, "doc_type", None),
            "reader": getattr(ef, "reader", None),
            "pages_total": int(getattr(ef, "pages_total", 0) or 0),
            "pages_read": int(getattr(ef, "pages_read", 0) or 0),
            "text": sliced_text,
            "chars": len(sliced_text),
            "total_chars": orig_len,
            "truncated": truncated,
        })

    return {
        "has_zip": True,
        "files_included": files_included,
        "files_skipped": files_skipped,
        "files_manifest": files_manifest,
        "sections": sections,
    }


def extract_dce_texts_for_prompt(
    zip_path: Path,
    max_chars: int = 45000,
    source_type: str = "ao",
) -> Dict[str, Any]:
    """Extracts and prioritizes text from a cached DCE/BDC .zip with smart clause slicing and manifest."""
    if not zip_path.exists() or zip_path.stat().st_size == 0:
        return {
            "has_zip": False,
            "files_included": [],
            "files_skipped": [],
            "files_manifest": [],
            "sections": [],
        }

    worker = AttachmentWorker()
    try:
        result = worker.extract_from_zip_bytes(zip_path.read_bytes(), archive_name=zip_path.name)
    except Exception as e:
        logger.warning(f"DCE zip extraction failed for {zip_path.name}: {e}")
        return {
            "has_zip": True,
            "files_included": [],
            "files_skipped": [f"{zip_path.name} (erreur lecture archive: {e})"],
            "files_manifest": [f"- {zip_path.name} : Erreur lecture ({e})"],
            "sections": [],
        }

    return slice_extracted_result_for_prompt(result, zip_name=zip_path.name, max_chars=max_chars, source_type=source_type)


async def extract_archive_once_async(
    zip_path: Path,
    *,
    source_type: str = "ao",
    use_gemini_pdf: bool = True,
    model: str = "gemini-3.5-flash-lite",
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Any], Dict[str, Any]]:
    """Extract a tender ZIP exactly ONCE, preferring cached SHA-256 text & Gemini native PDF for uncached scans."""
    import asyncio as _asyncio
    import os as _os
    import time as _time
    import zipfile as _zf
    from src.config.settings import settings as _settings
    from src.scraper.attachment_worker import ArchiveExtractionResult, ExtractedFile
    from src.scraper.gemini_pdf_reader import (
        classify_pdf_page1,
        extract_scanned_pdf_with_gemini,
        needs_scanned_pdf_reader,
    )

    t0 = _time.monotonic()
    meta: Dict[str, Any] = {
        "pages_total": 0,
        "pages_read": 0,
        "files_total": 0,
        "files_cached": 0,
        "readers_used": [],
        "gemini_pdf_cost_usd": 0.0,
        "fallback_batches": 0,
        "extract_ms": 0,
    }
    if not zip_path.exists() or zip_path.stat().st_size == 0:
        return None, meta

    worker = AttachmentWorker()
    gemini_ok = bool(
        use_gemini_pdf
        and not _os.environ.get("PYTEST_CURRENT_TEST")
        and (getattr(_settings, "gemini_api_key", None) or "").strip()
    )

    # Fast path: only use Gemini pre-pass for uncached scanned PDFs in a valid ZIP.
    if gemini_ok and _zf.is_zipfile(zip_path):
        try:
            def _read_zip_members() -> List[Tuple[str, bytes]]:
                out: List[Tuple[str, bytes]] = []
                with _zf.ZipFile(zip_path) as z:
                    for info in z.infolist():
                        if info.is_dir():
                            continue
                        nm = info.filename
                        if nm.startswith("__MACOSX/") or "/." in nm:
                            continue
                        out.append((nm, z.read(nm)))
                return out

            members = await _asyncio.to_thread(_read_zip_members)
            extracted_files: List[ExtractedFile] = []
            readers_seen: set[str] = set()
            for nm, raw in members:
                if not nm.lower().endswith(".pdf"):
                    continue
                meta["files_total"] += 1
                cached = await _asyncio.to_thread(worker._read_pdf_cache, raw, nm)
                if cached is not None:
                    meta["files_cached"] += 1
                    meta["pages_total"] += cached.pages_total
                    meta["pages_read"] += cached.pages_read
                    readers_seen.add(cached.reader or "cache")
                    extracted_files.append(cached)
                    continue
                is_scan, n_pg = await _asyncio.to_thread(needs_scanned_pdf_reader, raw)
                if not is_scan:
                    continue
                # Scanned uncached PDF -> read via Gemini native PDF (5-page batches, 4x parallel) + Tesseract fallback
                def _fb_ocr(batch_bytes: bytes, fname: str, s0: int, e0: int) -> str:
                    ef_fb = worker._extract_pdf_unlocked(batch_bytes, fname, use_cache=False, allow_ocr=True)
                    return ef_fb.text or ""

                cls_info = await classify_pdf_page1(raw, nm, model=model, config=config)
                g_res = await extract_scanned_pdf_with_gemini(
                    raw,
                    nm,
                    model=model,
                    config=config,
                    fallback_ocr_fn=_fb_ocr,
                )
                doc_type = g_res.get("doc_type") or cls_info.get("doc_type")
                ef = ExtractedFile(
                    filename=nm,
                    extension="pdf",
                    text=g_res.get("text") or "",
                    is_scanned=True,
                    ocr_applied=True,
                    pages_total=int(g_res.get("pages_total") or n_pg),
                    pages_read=int(g_res.get("pages_read") or 0),
                    doc_type=doc_type,
                    reader=g_res.get("reader") or "gemini_pdf",
                )
                if ef.text.strip():
                    await _asyncio.to_thread(worker._write_pdf_cache, raw, ef)
                meta["pages_total"] += ef.pages_total
                meta["pages_read"] += ef.pages_read
                meta["gemini_pdf_cost_usd"] += float(g_res.get("cost_usd") or 0.0) + float(cls_info.get("cost_usd") or 0.0)
                meta["fallback_batches"] += int(g_res.get("fallback_batches") or 0)
                readers_seen.add(ef.reader or "gemini_pdf")
                extracted_files.append(ef)
            # Now extract entire archive once via AttachmentWorker — every scanned PDF hits the SHA-256 cache instantly!
            result = await _asyncio.to_thread(
                lambda: worker.extract_from_zip_bytes(zip_path.read_bytes(), archive_name=zip_path.name)
            )
            # Compute full totals across all files (including native PDFs & xlsx)
            meta["files_total"] = len(result.files)
            meta["pages_total"] = sum(int(getattr(f, "pages_total", 0) or 0) for f in result.files)
            meta["pages_read"] = sum(int(getattr(f, "pages_read", 0) or 0) for f in result.files)
            for f in result.files:
                if getattr(f, "reader", None):
                    readers_seen.add(str(f.reader))
            meta["readers_used"] = sorted(readers_seen)
            meta["gemini_pdf_cost_usd"] = round(meta["gemini_pdf_cost_usd"], 6)
            meta["extract_ms"] = int((_time.monotonic() - t0) * 1000)
            return result, meta
        except Exception as gem_exc:
            logger.warning("Gemini native PDF pre-pass failed for %s (%s); falling back to standard extractor", zip_path.name, gem_exc)

    result = await _asyncio.to_thread(
        lambda: worker.extract_from_zip_bytes(zip_path.read_bytes(), archive_name=zip_path.name)
    )
    meta["files_total"] = len(result.files)
    meta["pages_total"] = sum(int(getattr(f, "pages_total", 0) or 0) for f in result.files)
    meta["pages_read"] = sum(int(getattr(f, "pages_read", 0) or 0) for f in result.files)
    meta["readers_used"] = sorted({str(f.reader) for f in result.files if getattr(f, "reader", None)})
    meta["extract_ms"] = int((_time.monotonic() - t0) * 1000)
    return result, meta


def _format_profile_block(profile: Optional[Any]) -> str:
    if profile is None:
        return "- Profil générique Marchés Publics Maroc (aucun filtre sectoriel spécifique)."
    p_name = getattr(profile, "profile_name", "") or getattr(profile, "profile_id", "")
    p_desc = (getattr(profile, "description", "") or "").strip()
    catalog_items = [getattr(c, "category", "") or getattr(c, "name", "") for c in (getattr(profile, "catalog", None) or [])][:8]
    neg_kws = list(getattr(getattr(profile, "negative_constraints", None), "keywords", None) or [])[:12]
    return "\n".join([
        f"- Entreprise / Profil actif : {p_name}",
        f"- Positionnement : {p_desc or 'Spécialiste métier'}",
        f"- Domaines catalogue : {', '.join(k for k in catalog_items if k) or 'Voir description'}",
        f"- Exclusions / Hors périmètre : {', '.join(neg_kws) or 'Aucune'}",
    ])


def _format_similarity_corridor(similarity_data: Optional[Dict[str, Any]], *, is_ao: bool = False) -> str:
    sim = similarity_data or {}
    pe = sim.get("price_estimation") or {}
    lines: List[str] = []
    if pe.get("sample_size"):
        disp_note = ""
        if pe.get("spread_ratio"):
            disp_note = f" | écart min/max : ×{pe['spread_ratio']:g} ({pe.get('reliability_label', '')})"
        lines.extend([
            f"- Échantillon attribué similaire : {pe.get('sample_size')} marché(s) chiffrés (confiance : {pe.get('confidence', 'N/A')}{disp_note})",
            f"- ATTENTION ÉCHELLE : ces montants sont des totaux globaux de marchés (non normalisés par quantité unitaire) — vérifier les prix unitaires × quantités du présent dossier.",
            f"- P25 (agressif) : {float(pe.get('p25_mad', 0)):,.2f} MAD TTC | Médiane : {float(pe.get('median_mad', 0)):,.2f} MAD TTC | P75 (confort) : {float(pe.get('p75_mad', 0)):,.2f} MAD TTC",
        ])
        if pe.get("avg_devis_count"):
            lines.append(f"- Concurrence historique : moy. {pe['avg_devis_count']} devis reçus ({pe.get('competition_level', 'N/A')})")
    else:
        lines.append("- Aucun corridor chiffré similaire disponible (ou montants AO non encore publiés).")

    if pe.get("unpriced_matched_count"):
        lines.append(f"- Note transparence : {pe['unpriced_matched_count']} attribution(s) similaire(s) sans montant publié (JAL en attente).")

    top_comps = sim.get("top_competitors") or []
    if top_comps:
        comp_strs = []
        for c in top_comps[:5]:
            wins_n = int(c.get("wins_count") or 1)
            priced_n = int(c.get("priced_wins_count") or (1 if float(c.get("avg_amount_mad") or 0) > 0 else 0))
            amt_lbl = f"moy. {float(c['avg_amount_mad']):,.0f} MAD ({priced_n} chiffré(s))" if priced_n > 0 and float(c.get("avg_amount_mad") or 0) > 0 else "montant n.c."
            comp_strs.append(f"{c.get('winner_name') or c.get('name') or 'Concurrent'} ({wins_n} gain(s), {amt_lbl})")
        lines.append("- Concurrents récurrents sur ce segment : " + " | ".join(comp_strs))

    sim_awards = sim.get("similar_awards") or []
    if sim_awards:
        lines.append("- Top références similaires attribuées :")
        for aw in sim_awards[:5]:
            amt_v = float(aw.get("amount_ttc") or 0)
            amt = f"{amt_v:,.2f} MAD" if amt_v > 0 else "Montant n.c."
            devis_n = aw.get("devis_received_count") or "?"
            lines.append(
                f"  * [{str(aw.get('published_at', ''))[:10]}] {aw.get('winner_name', 'N/A')} — {amt} "
                f"({devis_n} devis) | {str(aw.get('title') or aw.get('title_raw') or '')[:90]}"
            )

    if is_ao and (sim.get("estimation_comparables") or []):
        lines.append("- Estimations AO comparables (Atexo) :")
        for est in (sim.get("estimation_comparables") or [])[:4]:
            lines.append(
                f"  * [{est.get('reference', 'AO')}] Est. {float(est.get('estimation_mad') or 0):,.0f} MAD — {est.get('buyer_name', '')} | {str(est.get('title', ''))[:80]}"
            )
    return "\n".join(lines)


def build_ao_ai_prompt(
    tender: Tender,
    ao_detail: Optional[AoDetail],
    buyer_name: str,
    radar_awards: List[Award],
    dce_bundle: Dict[str, Any],
    *,
    profile: Optional[Any] = None,
    similarity_data: Optional[Dict[str, Any]] = None,
    pricing_data: Optional[Dict[str, Any]] = None,
    buyer_dossier: Optional[Dict[str, Any]] = None,
    cps_findings: Optional[Any] = None,
    target_margin_pct: float = 20.0,
    tjm_mad: float = 1500.0,
) -> str:
    """Builds a deep due-diligence & costing/pricing AI prompt for an Appel d'Offres."""
    estimation = getattr(ao_detail, "estimation_mad", None)
    caution = getattr(ao_detail, "caution_provisoire_mad", None)
    procedure_type = getattr(ao_detail, "procedure_type", None) or "AOO"
    procedure_label = getattr(ao_detail, "procedure_label", None)
    contract_form = getattr(ao_detail, "contract_form", None) or "non_determine"
    ao_type_meta = getattr(ao_detail, "ao_type_meta", None) or {}
    form_display = ao_type_meta.get("form_display") or contract_form
    is_offre_spontanee = bool(getattr(ao_detail, "is_offre_spontanee", False))
    attribution_mode = getattr(ao_detail, "attribution_mode", None) or "Mieux-disante (Art. 43–44)"
    visite_oblig = getattr(ao_detail, "visite_obligatoire", False)
    visite_date = getattr(ao_detail, "visite_date", None)
    lots = getattr(ao_detail, "lots", None) or []
    refs_req = getattr(ao_detail, "references_requises", None) or []

    deadline_str = tender.deadline_at.strftime("%Y-%m-%d %H:%M") if getattr(tender, "deadline_at", None) else "Non précisée"
    est_line = f"{float(estimation):,.2f} MAD TTC" if estimation is not None else "Non renseignée"
    caution_line = f"{float(caution):,.2f} MAD" if caution is not None else "À vérifier dans le RC"

    threshold_notes = "Estimation non disponible — vérifier les seuils dans l'Avis/RC."
    if estimation is not None and float(estimation) > 0:
        est_val = float(estimation)
        threshold_notes = (
            f"Estimation Administration = {est_val:,.2f} MAD TTC. "
            f"Rappel Décret 2-22-431 : offre excessive (> +20% soit {est_val * 1.20:,.2f} MAD) ; "
            f"offre anormalement basse (< -20% Travaux soit {est_val * 0.80:,.2f} MAD ; < -25% Fournitures/Services soit {est_val * 0.75:,.2f} MAD)."
        )

    pricing_note = f"- Paramètres internes : Marge cible = {target_margin_pct:.1f}% | TJM Ingénierie = {tjm_mad:,.0f} MAD HT/j"
    if isinstance(pricing_data, dict) and pricing_data.get("base_cost_ht"):
        pricing_note += f" | Baseline Mostachar : Coût base HT ~{float(pricing_data['base_cost_ht']):,.0f} DH -> Offre cible TTC ~{float(pricing_data.get('recommended_bid_ttc') or 0):,.0f} DH"

    radar_lines: List[str] = []
    if buyer_dossier and buyer_dossier.get("found"):
        ao_c = buyer_dossier.get("ao_concentration") or {}
        if buyer_dossier.get("total_ao_count"):
            radar_lines.append(
                f"- Historique AO chez cet acheteur : {buyer_dossier['total_ao_count']} AO attribué(s), "
                f"{ao_c.get('distinct_winners_count', 0)} titulaire(s) distinct(s) (verdict : {ao_c.get('competition_verdict', 'N/A')})"
            )
        seg = buyer_dossier.get("matching_ligne")
        if seg:
            radar_lines.append(
                f"- Concentration acheteur sur ce secteur BDC ({seg.get('ligne_label')}) : "
                f"{seg.get('distinct_winners_count', 0)} titulaire(s) sur {seg.get('bdc_count', 0)} BDC "
                f"(leader : {seg.get('top_winner_name', 'N/A')} {seg.get('top_winner_share_pct', 0)}%)"
            )
    if radar_awards:
        for aw in radar_awards[:6]:
            amt = f"{float(aw.amount_ttc):,.2f} MAD" if getattr(aw, "amount_ttc", None) and float(aw.amount_ttc) > 0 else "Montant n.c."
            dt = aw.published_at.strftime("%Y-%m-%d") if getattr(aw, "published_at", None) else ""
            radar_lines.append(f"- [{dt}] {aw.reference} | Attributaire: {aw.winner_name} | {amt} | {aw.title_raw[:100]}")
    elif not radar_lines:
        radar_lines.append("- Aucun historique d'attribution trouvé pour cet acheteur dans la base.")

    corridor_block = _format_similarity_corridor(similarity_data, is_ao=True)

    # Automated multi-file audit summary
    alerts_block = ""
    if cps_findings is not None:
        al_list = list(getattr(cps_findings, "blocking_alerts", None) or [])
        un_list = list(getattr(cps_findings, "unreadable_files", None) or [])
        if al_list or un_list:
            parts = []
            if al_list:
                parts.append("- Clauses détectées automatiquement (multi-fichiers) : " + " ; ".join(al_list))
            if un_list:
                parts.append("- ⚠️ Fichiers non lus (scannés sans couche texte) : " + ", ".join(un_list))
            alerts_block = "\n" + "\n".join(parts)

    manifest_block = "\n".join(dce_bundle.get("files_manifest") or [])
    dce_text_block = "\n\n".join(dce_bundle.get("sections") or [])
    if not dce_text_block:
        dce_text_block = "(Aucun fichier DCE .zip extrait pour le moment — base-toi sur les métadonnées ci-dessus et signale les pièces à vérifier manuellement.)"

    skipped_note = ""
    if dce_bundle.get("files_skipped"):
        skipped_note = "\nFichiers non inclus ou sans texte : " + ", ".join(dce_bundle["files_skipped"])

    return f"""Tu es un expert senior en marchés publics marocains (Décret n° 2-22-431), ingénieur chiffrage et auditeur avant-vente.
Réalise un audit approfondi de cet Appel d'Offres (AO) et de TOUTES les pièces disponibles du DCE (Avis, Additifs, RC, BPDE, CPS) afin de valider la décision **GO / NO-GO**, vérifier si l'estimation de l'Administration est réaliste, et chiffrer les coûts directs et indirects cachés.

================================================================
0. PROFIL ENTREPRISE & BASELINE CHIFFRAGE
================================================================
{_format_profile_block(profile)}
{pricing_note}

================================================================
1. MÉTADONNÉES DE L'APPEL D'OFFRES
================================================================
- Référence : {tender.reference} (ID Bergag: {tender.portal_id})
- Objet : {tender.title}
- Acheteur public : {buyer_name}
- Procédure / Mode d'attribution : {procedure_type}{f" ({procedure_label})" if procedure_label else ""} / {attribution_mode}
- Type / Forme du marché (Décret 2-22-431) : {form_display}{" · Offre spontanée" if is_offre_spontanee else ""}
- Date limite de remise des plis : {deadline_str}
- Lieu d'exécution : {getattr(tender, "execution_location", None) or "Non précisé"}
- Estimation de l'Administration : {est_line}
- Caution provisoire : {caution_line}
- Visite des lieux obligatoire : {"OUI" if visite_oblig else "À vérifier dans le RC"}{f" ({visite_date})" if visite_date else ""}
- Lots connus : {json.dumps(lots, ensure_ascii=False, default=str) if lots else "Unique / à vérifier dans le RC"}
- Qualifications / Références connues : {json.dumps(refs_req, ensure_ascii=False, default=str) if refs_req else "À vérifier dans le RC"}
- Seuils Décret 2-22-431 : {threshold_notes}{alerts_block}

================================================================
2. RADAR ACHETEUR, CONCURRENCE & CORRIDOR PRIX
================================================================
Historique chez cet acheteur :
{chr(10).join(radar_lines)}

Corridor marché & concurrents similaires :
{corridor_block}

================================================================
3. COUVERTURE DES PIÈCES DU DCE & CONTENU EXTRAIT (ADDITIFS · RC · BPDE · CPS)
================================================================
Inventaire des fichiers du dossier :
{manifest_block or "- Aucun fichier .zip disponible en cache."}

{dce_text_block}{skipped_note}

================================================================
4. FORMAT DE SYNTHÈSE DÉCISIONNELLE ATTENDU (MARKDOWN STRICT)
================================================================
Cite les articles/fichiers précis lorsque disponibles et signale **explicitement** toute donnée manquante ou fichier non lu. Réponds exactement selon ces 6 sections :

## 1. Verdict Go / No-Go, Éligibilité Multi-Pièces & Contradictions
- **Décision recommandée** : `GO` / `GO SOUS RÉSERVE` / `NO-GO` + **Indice de confiance** (`Élevée` / `Moyenne` / `Insuffisante — pièces manquantes`).
- **Critères Éliminatoires (Avis + Additifs + RC)** : date limite & visite obligatoire, caution provisoire exacte par lot, **CA minimum / capacité financière**, **agréments / qualifications / ISO**, **attestations de référence similaires (confirme dans le RC/CPS si elles sont réellement exigées ou non, et corrige `system_updates.references_requises`)**, **CVs & profils exigés**, **échantillons ou démo obligatoires**.
- **Contradictions inter-documents & Additifs** : écarts éventuels entre Avis, RC, CPS, BPDE ou Additifs + pièces scannées à relire manuellement.

## 2. Analyse Technique & Clauses du CPS
- **Périmètre technique clé** : livrables, normes, marques/équivalences, licences ou matériel imposé.
- **Délai d'exécution, Planning & Lieux de déploiement** : faisabilité terrain réelle.
- **Pièges contractuels** : pénalités de retard (taux/plafond), **retenue de garantie (7–10%)**, **prix fermes vs révisables**, sous-traitance, clause de transfert IP / code source.

## 3. Validation de l'Estimation, Charges Externes & Stratégie Prix (Décret 2-22-431)
- **L'estimation Administration ({est_line}) est-elle réaliste ?** Estime poste par poste les coûts réels au Maroc : matériel/licences HT + effort J/H (× {tjm_mad:,.0f} DH/j).
- **Décomposition obligatoire du coût de chaque ligne / lot (prestations de services comme études, topographie, formation, maintenance, développement, installation… ET fournitures)** : pour **chaque ligne du bordereau**, ventile le coût réel en composantes séparées dont la somme est **exactement égale au total HT de la ligne** (Qté × coût unitaire). Types : `produit` (matériel/licences/fournitures), `main_oeuvre` (jours × TJM par profil), `sous_traitance`, `frais_administratifs` (timbres, redevances, dépôts plateformes, légalisations), `deplacement`, `reproduction` (tirages, impressions, supports numériques), `autre`. Pour chaque composante donne la **base de calcul** (ex. « 4 j × 1 500 DH »).
- **Tableau obligatoire des Charges Externes & Indirectes (HT)** — **sépare chaque charge externe sur sa propre ligne** (hors coût d'achat produits/services) avec total :
  | Poste de Charge Externe | Justification terrain / RC-CPS | Montant HT (MAD) |
  |---|---|---:|
  | Transport, livraison & déplacements sur site | ... | ... |
  | Import, dédouanement, transit / homologation ANRT (si applicable) | ... | ... |
  | Installation, petits accessoires & mise en service | ... | ... |
  | Garantie, SAV & maintenance (12–36 mois) | ... | ... |
  | Frais financiers (cautions, retenue de garantie, timbre, BFR 60–90j) | ... | ... |
  | Imprévus & aléas fournisseur / change | ... | ... |
  | **TOTAL CHARGES EXTERNES (HT)** | | **<somme exacte>** |
- **Positionnement Prix & Seuils légaux** : calcul d'une offre cible compétitive (globale et par lot) en vérifiant les bornes d'offre excessive (`+20%`) et anormalement basse (`-20% / -25%`).
- **Barème d'évaluation (si Mieux-disant)** : pondération exacte `Note Technique / Note Financière` et note technique éliminatoire.

## 4. Intelligence Acheteur & Concurrence
- **Profil acheteur & concurrents probables** : analyse sectorielle vs globale (attention aux titulaires multi-secteurs non IT).
- **Leviers de différenciation technique ou financière**.

## 5. Checklist Dossier Avant Dépôt (`marchespublics.gov.ma`)
- Liste `- [ ] ...` complète : **Dossier Administratif**, **Dossier Technique (& Additif)** et **Offre Financière**.

## 6. Résumé JSON & Synchronisation Système (Obligatoire pour validation automatique)
Fournis ce bloc JSON complet à la fin de ta réponse en **remplaçant chaque valeur par tes vrais montants calculés en Sections 2–5** (ne laisse aucun `0` ni libellé générique d'exemple) :
```json
{{"verdict":"GO","priority_tier":"P1","opportunity_score":75,"technical_fit_x":80,"commercial_value_y":75,"win_probability_z":70,"why_reasons":["X: raison technique précise","Y: raison financière précise","Z: raison concurrence/délai"],"bid_strategy":"Stratégie synthétique en 1 phrase","system_updates":{{"line_costs_ht":{{"1":"<coût_unitaire_réel_HT>"}},"line_breakdown":{{"1":[{{"component":"<composante>","kind":"main_oeuvre","amount_ht":"<mad_total_ligne>","basis":"<ex: 4 j x 1500>","rationale":"<detail>"}}]}},"external_charges":[{{"category":"transport","label":"Transport & Livraison sur site","amount_ht":"<mad>","rationale":"<detail>"}},{{"category":"import","label":"Import / Dédouanement / ANRT","amount_ht":"<mad>","rationale":"<detail>"}},{{"category":"sav","label":"Garantie & SAV","amount_ht":"<mad>","rationale":"<detail>"}},{{"category":"finance","label":"Cautions, timbre & BFR","amount_ht":"<mad>","rationale":"<detail>"}},{{"category":"imprevus","label":"Imprévus & aléas","amount_ht":"<mad>","rationale":"<detail>"}}],"logistics_ht":"<total_exact_charges_externes_HT>","effort_jh":"<jours_homme>","target_margin_pct":"<marge_cible_pct>","scenario_name":"Équilibré","logistics_rationale":"Synthèse charges externes + effort J/H","references_requises":["<exigence réelle vérifiée dans RC/CPS, ou [] si aucune>"],"checklist":["<vérification concrète issue du DCE>"],"sourcing_specs":[{{"line":1,"spec":"<composant critique à sourcer>","estimated_pu_ht":"<pu_ht>"}}]}}}}
```
"""


def build_bdc_ai_prompt(
    tender: Tender,
    buyer_name: str,
    radar_awards: List[Award],
    similarity_data: Dict[str, Any],
    dce_bundle: Dict[str, Any],
    target_margin_pct: float = 25.0,
    tjm_mad: float = 1500.0,
    profile: Optional[Any] = None,
    fetch_warning: Optional[str] = None,
    *,
    pricing_data: Optional[Dict[str, Any]] = None,
    buyer_dossier: Optional[Dict[str, Any]] = None,
    cps_findings: Optional[Any] = None,
) -> str:
    """Builds a local-AI-friendly Go/No-Go + Detailed Devis & Effort Costing prompt for a BDC."""
    deadline_str = tender.deadline_at.strftime("%Y-%m-%d %H:%M") if getattr(tender, "deadline_at", None) else "Non précisée"
    line_items = list(getattr(tender, "line_items", None) or [])

    if line_items:
        spec_limit = 3800 if len(line_items) <= 4 else 1400
        item_rows = ["| N° | Désignation | Spécifications techniques | Unité | Qté | TVA % | Garantie | Marque |",
                     "|---:|---|---|---|---:|---:|---|---|"]
        for it in line_items:
            qty_str = f"{float(it.quantity):g}" if getattr(it, "quantity", None) is not None else "1"
            tva_str = f"{float(it.tva_rate):g}%" if getattr(it, "tva_rate", None) is not None else "20%"
            des = (getattr(it, "designation", None) or "").replace("\n", " ").replace("|", "/")[:400]
            specs = (getattr(it, "technical_specs", None) or "—").replace("\n", " ").replace("|", "/")[:spec_limit]
            unit = (getattr(it, "unit", None) or "U").replace("|", "/")
            warr = (getattr(it, "warranty_required", None) or "—").replace("|", "/")[:80]
            brand = (getattr(it, "extracted_brand", None) or "—").replace("|", "/")[:80]
            item_rows.append(f"| {it.item_order} | {des} | {specs} | {unit} | {qty_str} | {tva_str} | {warr} | {brand} |")
        items_block = "\n".join(item_rows)
    else:
        items_block = "(Aucune ligne structurée en base — analyser à partir de l'objet et des pièces jointes.)"

    corridor_block = _format_similarity_corridor(similarity_data, is_ao=False)

    art91_note = "- Plafond légal BDC (Art. 91) : 500 000,00 MAD TTC maximum (vérifier cumul annuel acheteur sur cette ligne)."
    buyer_hist_lines: List[str] = []
    if buyer_dossier and buyer_dossier.get("found"):
        seg = buyer_dossier.get("matching_art91_line") or (
            None if buyer_dossier.get("matching_art91_label") else buyer_dossier.get("matching_ligne")
        )
        if seg:
            rem_mad = float(seg.get("remaining_mad") or 0)
            art91_note = (
                f"- Plafond Art. 91 (ligne '{seg.get('ligne_label')}') : {seg.get('exhaustion_pct', 0)}% consommé "
                f"({float(seg.get('total_spent_mad') or 0):,.0f} / 500 000 DH — reste estimé : {rem_mad:,.0f} DH TTC). "
                f"Concurrence sur cette ligne : {seg.get('distinct_winners_count', 0)} titulaire(s) sur {seg.get('bdc_count', 0)} BDC "
                f"(leader : {seg.get('top_winner_name', 'N/A')} {seg.get('top_winner_share_pct', 0)}%)."
            )
        elif buyer_dossier.get("matching_art91_label"):
            art91_note = (
                f"- Plafond Art. 91 (Annexe 4 : '{buyer_dossier['matching_art91_label']}') : "
                "0 BDC attribué recensé sur cette ligne sur l'exercice en cours (reste estimé : 500 000 DH TTC)."
            )
    if radar_awards:
        for aw in radar_awards[:5]:
            amt = f"{float(aw.amount_ttc):,.2f} MAD" if getattr(aw, "amount_ttc", None) is not None else "N/A"
            dt = aw.published_at.strftime("%Y-%m-%d") if getattr(aw, "published_at", None) else ""
            buyer_hist_lines.append(f"- [{dt}] {aw.winner_name} — {amt} | {aw.title_raw[:90]}")
    else:
        buyer_hist_lines.append("- Aucune attribution antérieure trouvée pour cet acheteur.")

    pricing_line = f"- Paramètres internes de chiffrage : Marge nette cible = {target_margin_pct:.1f}% | TJM = {tjm_mad:,.0f} MAD HT/jour"
    if isinstance(pricing_data, dict) and pricing_data.get("base_cost_ht"):
        pricing_line += (
            f" | Estimation auto Mostachar : Base HT ~{float(pricing_data['base_cost_ht']):,.0f} DH"
            f", Plancher TTC ~{float(pricing_data.get('floor_price_ttc') or 0):,.0f} DH"
            f", Devis cible TTC ~{float(pricing_data.get('recommended_bid_ttc') or 0):,.0f} DH"
        )

    alerts_block = ""
    if cps_findings is not None:
        al_list = list(getattr(cps_findings, "blocking_alerts", None) or [])
        un_list = list(getattr(cps_findings, "unreadable_files", None) or [])
        if al_list or un_list:
            parts = []
            if al_list:
                parts.append("- Clauses détectées automatiquement (multi-fichiers) : " + " ; ".join(al_list))
            if un_list:
                parts.append("- ⚠️ Fichiers non lus (scannés sans couche texte) : " + ", ".join(un_list))
            alerts_block = "\n" + "\n".join(parts)

    manifest_block = "\n".join(dce_bundle.get("files_manifest") or [])
    dce_text_block = "\n\n".join(dce_bundle.get("sections") or [])
    skipped_files = dce_bundle.get("files_skipped") or []
    if not dce_text_block:
        if dce_bundle.get("has_zip") and skipped_files:
            listed = "\n".join(f"- {s}" for s in skipped_files)
            dce_text_block = (
                "⚠️ Pièce(s) jointe(s) présente(s) dans le dossier .zip mais sans couche texte extractible "
                "(PDF scanné / image — OCR indisponible sur ce nœud) :\n"
                f"{listed}\n"
                "→ Téléchargez ce PDF depuis Mostachar et joignez-le directement à votre IA pour lecture visuelle complète."
            )
        else:
            warn_suffix = f" ({fetch_warning})" if fetch_warning else ""
            dce_text_block = f"(Aucune pièce jointe .zip extraite{warn_suffix} — chiffrer sur la base du bordereau et des spécifications ci-dessus.)"
    elif skipped_files:
        dce_text_block += "\n\n[Pièces non extraites / scannées : " + ", ".join(skipped_files) + "]"

    profile_block = _format_profile_block(profile)

    return f"""Tu es un ingénieur avant-vente & expert achats publics marocains (Décret n° 2-22-431, Article 91 — Bons de Commande ≤ 500 000 MAD TTC).
Analyse ce Bon de Commande (BDC) et l'ensemble des pièces jointes pour valider la décision **GO / NO-GO**, vérifier la faisabilité budgétaire Art. 91 et produire une **proposition complète de Devis chiffré** (coûts unitaires réels, effort jours-homme, frais cachés, marge et positionnement marché).

================================================================
0. PROFIL ENTREPRISE & CAPACITÉS
================================================================
{profile_block}

================================================================
1. FICHE BDC, PLAFOND ART. 91 & PARAMÈTRES INTERNES
================================================================
- Référence : {tender.reference} (ID Bergag: {tender.portal_id})
- Objet : {tender.title}
- Catégorie / Prestation : {getattr(tender, "main_category", "Fournitures")} / {getattr(tender, "prestation_type", None) or "Standard"}
- Acheteur public : {buyer_name}
- Lieu d'exécution : {getattr(tender, "execution_location", None) or "Non précisé"}
- Date limite de remise des devis : {deadline_str}
{art91_note}
{pricing_line}{alerts_block}

================================================================
2. ARTICLES AU BORDEREAU ({len(line_items)} LIGNE(S))
================================================================
{items_block}

================================================================
3. CORRIDOR EMPIRIQUE & RADAR CONCURRENCE
================================================================
{corridor_block}

Historique récent de cet acheteur :
{chr(10).join(buyer_hist_lines)}

================================================================
4. COUVERTURE DES PIÈCES & EXTRAITS (ADDITIF · CPS · BPDE · RC)
================================================================
Inventaire des fichiers :
{manifest_block or "- Aucune archive .zip extraite."}

{dce_text_block}

================================================================
5. FORMAT DE RÉPONSE ATTENDU (EN MARKDOWN STRICT)
================================================================
Réponds directement de façon concise, chiffrée et réaliste pour le marché marocain selon exactement ces 6 sections (signale explicitement toute incertitude de spécification ou pièce scannée non lue) :

## 1. Verdict Go / No-Go BDC & Audit Multi-Pièces
- **Décision recommandée** : `GO` / `GO SOUS RÉSERVE` / `NO-GO` + **Indice de confiance** (`Élevée` / `Moyenne` / `Insuffisante`) en lien avec le profil entreprise.
- **Audit CPS / RC / Additifs & Exigences Cachées** : délais d'exécution, garantie exigée, certifications/agréments, **échantillon / démo**, livraison/installation sur site, pénalités et écarts bloquants.
- **Risque Plafond Art. 91 & Concurrence** : compatibilité du devis avec le reste disponible sur la ligne acheteur ci-dessus + intensité concurrentielle sur ce secteur.

## 2. Estimation Effort, Coûts Unitaires Réels & Frais Cachés
Détaille le coût de revient réel (HT) :
- **Prix d'achat matériel / fournitures / licences au Maroc (HT)** : estimation unitaire réaliste vérifiée (attention : le corridor marché ci-dessus indique des montants globaux, pas unitaires).
- **Décomposition obligatoire du coût de chaque ligne (prestations de services comme études, topographie, formation, maintenance, développement, installation… ET fournitures)** : pour **chaque ligne du bordereau**, ventile le coût unitaire réel en composantes séparées dont la somme est **exactement égale au total HT de la ligne** (Qté × coût unitaire). Types de composantes à considérer : `produit` (matériel/licences/fournitures), `main_oeuvre` (jours × TJM par profil : ingénieur, technicien, dessinateur…), `sous_traitance`, `frais_administratifs` (timbres, redevances, dépôts plateformes type Rokhas/cadastre, légalisations), `deplacement` (déplacements, hébergement), `reproduction` (tirages, impressions, clés USB), `autre`. Pour chaque composante donne la **base de calcul** (ex. « 4 j × 1 500 DH »).
- **Effort mise en œuvre (Jours/Homme)** : jours × {tjm_mad:,.0f} MAD HT/j (étude, paramétrage, installation, tests, recette).
- **Tableau obligatoire des Charges Externes & Indirectes (HT)** — **sépare chaque charge externe sur sa propre ligne** (transport/livraison `{getattr(tender, "execution_location", None) or "site"}`, frais d'import/dédouanement, installation/petits accessoires, garantie/SAV 12–36 mois, frais financiers/timbre/BFR, imprévus) suivi du **Total Charges Externes (HT)** :
  | Poste de Charge Externe | Justification | Montant HT (MAD) |
  |---|---|---:|
  | Transport & livraison sur site | ... | ... |
  | Import / dédouanement (si applicable) | ... | ... |
  | Garantie & SAV | ... | ... |
  | Frais financiers & BFR | ... | ... |
  | Imprévus & aléas | ... | ... |
  | **TOTAL CHARGES EXTERNES (HT)** | | **<somme exacte>** |
- **Total Prix Plancher (Seuil 0%)** : Total HT et Total TTC.

## 3. Proposition de Devis Client Détaillé
Produis obligatoirement ce tableau en reprenant **chaque ligne du bordereau** :
| N° | Désignation | Unité | Qté | Coût Revient HT | Marge % | PU Proposé HT | Total HT | Total TTC |
|---:|---|---|---:|---:|---:|---:|---:|---:|

Suivi du récapitulatif :
- **Total HT Proposé**
- **TVA (20%)**
- **Total TTC Proposé** (confirmer qu'il reste `≤ 500 000 MAD TTC` et compatible avec le reste Art. 91 acheteur)

## 4. 3 Scénarios de Positionnement Prix
Compare avec le corridor historique ci-dessus :
- **Scénario Agressif (P25)** : montant TTC, marge estimée %, probabilité de gain
- **Scénario Équilibré (Médiane)** : montant TTC, marge estimée %, arbitrage recommandé
- **Scénario Confort (P75)** : montant TTC, marge estimée %, quand l'utiliser

## 5. Checklist Avant Dépôt TGR & Questions à Valider
- Liste `- [ ] ...` des vérifications immédiates (fiches techniques/catalogues, attestation fiscale & CNSS, validité offre, pièces scannées éventuelles, délai livraison engageant).

## 6. Résumé JSON & Synchronisation Système (Obligatoire pour validation automatique)
Fournis ce bloc JSON complet à la fin de ta réponse en **remplaçant chaque valeur par tes vrais montants calculés en Sections 2–5** (ne laisse aucun `0` ni libellé générique d'exemple) :
```json
{{"verdict":"GO","priority_tier":"P1","opportunity_score":75,"technical_fit_x":80,"commercial_value_y":75,"win_probability_z":70,"why_reasons":["X: raison technique précise","Y: raison financière précise","Z: raison concurrence/délai"],"bid_strategy":"Stratégie synthétique en 1 phrase","system_updates":{{"line_costs_ht":{{"1":"<coût_unitaire_réel_HT>"}},"line_breakdown":{{"1":[{{"component":"<composante>","kind":"main_oeuvre","amount_ht":"<mad_total_ligne>","basis":"<ex: 4 j x 1500>","rationale":"<detail>"}}]}},"external_charges":[{{"category":"transport","label":"Transport & Livraison sur site","amount_ht":"<mad>","rationale":"<detail>"}},{{"category":"import","label":"Import / Dédouanement / ANRT","amount_ht":"<mad>","rationale":"<detail>"}},{{"category":"sav","label":"Garantie & SAV","amount_ht":"<mad>","rationale":"<detail>"}},{{"category":"finance","label":"Cautions, timbre & BFR","amount_ht":"<mad>","rationale":"<detail>"}},{{"category":"imprevus","label":"Imprévus & aléas","amount_ht":"<mad>","rationale":"<detail>"}}],"logistics_ht":"<total_exact_charges_externes_HT>","effort_jh":"<jours_homme>","target_margin_pct":"<marge_cible_pct>","scenario_name":"Équilibré","logistics_rationale":"Synthèse charges externes + effort J/H","references_requises":["<exigence réelle vérifiée dans RC/CPS, ou [] si aucune>"],"checklist":["<vérification concrète issue du DCE>"],"sourcing_specs":[{{"line":1,"spec":"<composant critique à sourcer>","estimated_pu_ht":"<pu_ht>"}}]}}}}
```
"""


class AoBriefSaveRequest(BaseModel):
    decision: str = ""
    summary: str = ""


class ApplyAiProposalsRequest(BaseModel):
    apply_line_costs: bool = False
    line_costs_ht: Dict[str, float] = {}
    apply_logistics: bool = False
    logistics_cost_mad: Optional[float] = None
    external_charges: Optional[List[Dict[str, Any]]] = None
    line_breakdowns: Optional[Dict[str, List[Dict[str, Any]]]] = None
    apply_margin: bool = False
    target_margin_pct: Optional[float] = None
    tva_rate: float = 20.0
    apply_study: bool = False
    study: Optional[Dict[str, Any]] = None
    apply_checklist: bool = False
    checklist_items: List[str] = []
    apply_sourcing: bool = False
    sourcing_items: List[Dict[str, Any]] = []
    apply_references: bool = False
    references_requises: Optional[List[str]] = None
    apply_contract_type: bool = False
    contract_form: Optional[str] = None
    is_offre_spontanee: Optional[bool] = None


async def _ensure_bdc_zip_cached(
    tender: Tender,
    zip_path: Path,
    session: AsyncSession,
) -> Tuple[bool, Optional[str]]:
    """Auto-fetches and caches a BDC attachment .zip from TGR if missing locally."""
    if zip_path.exists() and zip_path.stat().st_size > 0:
        return False, None

    from src.scraper.client import PortalHttpClient
    from src.scraper.detail_spider import DetailSpider

    ATTACHMENTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    client = PortalHttpClient()
    try:
        attachment_url = getattr(tender, "attachment_url", None)
        if not attachment_url:
            _, detail_data = await asyncio.wait_for(
                DetailSpider(client).fetch_detail(tender.portal_id),
                timeout=10.0,
            )
            attachment_url = detail_data.get("attachment_url")
            if attachment_url:
                tender.attachment_url = attachment_url

        if not attachment_url:
            return False, "aucune pièce jointe publiée sur TGR"

        zip_bytes = await asyncio.wait_for(client.download_binary(attachment_url), timeout=12.0)
        if not zip_bytes or not zipfile.is_zipfile(io.BytesIO(zip_bytes)):
            return False, "fichier TGR non-ZIP ou inaccessible"

        zip_path.write_bytes(zip_bytes)
        tender.attachment_available = True
        await session.commit()
        return True, None
    except Exception as e:
        logger.debug(f"Auto-fetch BDC ZIP skipped for #{tender.portal_id}: {e}")
        return False, f"téléchargement TGR différé ({type(e).__name__})"
    finally:
        await client.close()


@router.get("/api/tenders/{portal_id}/ai-prompt")
@router.get("/api/ao/{portal_id}/ai-prompt")
async def generate_ao_ai_prompt(
    portal_id: int,
    max_chars: int = Query(32000, ge=3000, le=150000),
    include_radar: bool = Query(True),
    target_margin_pct: float = Query(25.0, ge=0.0, le=100.0),
    tjm_mad: float = Query(1500.0, ge=0.0, le=50000.0),
    profile_name: Optional[str] = Query(None, description="Optional sector profile ID"),
    engine_version: Optional[str] = Query(None, description="Optional override: v2 or v3"),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Generates a complete Go/No-Go + Technical/Pricing/Devis AI prompt for either an AO or a BDC."""
    stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == portal_id)
    )
    t = (await session.execute(stmt)).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    resolved_profile_id = profile_name or getattr(user, "default_profile", None)
    if resolved_profile_id and not user_can_access_profile(user, resolved_profile_id):
        resolved_profile_id = getattr(user, "default_profile", None)
    active_profile = None
    if resolved_profile_id and resolved_profile_id not in ("all", "*"):
        try:
            active_profile = load_profile(resolved_profile_id)
        except FileNotFoundError:
            active_profile = None

    source_type = (getattr(t, "source_type", None) or "bdc").lower()
    buyer_name = "Administration publique"
    if getattr(t, "buyer", None):
        buyer_name = getattr(t.buyer, "official_name", None) or buyer_name
    elif getattr(t, "buyer_id", None):
        buyer = (await session.execute(select(Buyer).where(Buyer.id == t.buyer_id))).scalar_one_or_none()
        if buyer:
            buyer_name = getattr(buyer, "official_name", None) or buyer_name

    radar_awards: List[Award] = []
    if include_radar:
        try:
            search_term = (buyer_name or "").split("(")[0].strip()[:40]
            if search_term and search_term != "Administration publique":
                aw_stmt = (
                    select(Award)
                    .where(Award.buyer_name_raw.ilike(f"%{search_term}%"))
                    .order_by(desc(Award.published_at))
                    .limit(8)
                )
                radar_awards = list((await session.execute(aw_stmt)).scalars().all())
        except Exception as e:
            logger.debug(f"Radar lookup skipped for #{portal_id}: {e}")

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"
    auto_fetched_zip = False
    fetch_warning: Optional[str] = None

    from src.api.routes.feed import await_background_attachment_extraction
    from src.engine.cps_extractor import CPSDeterministicExtractor

    buyer_dossier: Optional[Dict[str, Any]] = None
    similarity_data: Dict[str, Any] = {}
    pricing_data: Optional[Dict[str, Any]] = None

    if include_radar:
        try:
            similarity_data = await AwardSimilarityEngine.find_similar_awards(
                session=session,
                tender=t,
                min_similarity=28.0,
                limit=8,
            )
        except Exception as e:
            logger.debug(f"Similarity lookup skipped for #{portal_id}: {e}")
        if buyer_name and buyer_name != "Administration publique":
            try:
                from src.engine.buyer_radar import BuyerRadar
                buyer_dossier = await BuyerRadar(session).get_buyer_dossier(
                    buyer_name=buyer_name,
                    title_hint=getattr(t, "title", None),
                    prestation_type=getattr(t, "prestation_type", None),
                    main_category=getattr(t, "main_category", None),
                )
            except Exception:
                buyer_dossier = None

    try:
        from src.api.routes.feed import get_tender_pricing_intelligence
        pricing_data = await get_tender_pricing_intelligence(
            portal_id=portal_id,
            target_margin_pct=max(10.0, min(60.0, float(target_margin_pct))),
            profile_name=None,
            session=session,
        )
    except Exception:
        pricing_data = None

    tender_snapshot = {
        "portal_id": portal_id,
        "title": getattr(t, "title", "") or "",
        "prestation_type": getattr(t, "prestation_type", "") or "",
        "line_items": [
            {
                "designation": getattr(it, "designation", ""),
                "technical_specs": getattr(it, "technical_specs", ""),
                "warranty_required": getattr(it, "warranty_required", None),
            }
            for it in (getattr(t, "line_items", None) or [])
        ],
    }

    if source_type == "ao":
        ao_detail = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        await await_background_attachment_extraction(portal_id)
        dce_bundle = await asyncio.to_thread(
            extract_dce_texts_for_prompt, zip_path, max_chars=max_chars, source_type="ao"
        )
        cps_findings = CPSDeterministicExtractor.extract_multi_file_findings(tender_snapshot, zip_path=zip_path)
        prompt = build_ao_ai_prompt(
            t,
            ao_detail,
            buyer_name,
            radar_awards,
            dce_bundle,
            profile=active_profile,
            similarity_data=similarity_data,
            pricing_data=pricing_data,
            buyer_dossier=buyer_dossier,
            cps_findings=cps_findings,
            target_margin_pct=target_margin_pct,
            tjm_mad=tjm_mad,
        )
    else:
        auto_fetched_zip, fetch_warning = await _ensure_bdc_zip_cached(t, zip_path, session)
        await await_background_attachment_extraction(portal_id)

        # Reserve budget for BDC line-item table + corridor so prompts keep full specifications
        dce_budget = max(2500, max_chars - 3500)
        dce_bundle = await asyncio.to_thread(
            extract_dce_texts_for_prompt, zip_path, max_chars=dce_budget, source_type="bdc"
        )
        cps_findings = CPSDeterministicExtractor.extract_multi_file_findings(tender_snapshot, zip_path=zip_path)
        prompt = build_bdc_ai_prompt(
            tender=t,
            buyer_name=buyer_name,
            radar_awards=radar_awards,
            similarity_data=similarity_data,
            dce_bundle=dce_bundle,
            target_margin_pct=target_margin_pct,
            tjm_mad=tjm_mad,
            profile=active_profile,
            fetch_warning=fetch_warning,
            pricing_data=pricing_data,
            buyer_dossier=buyer_dossier,
            cps_findings=cps_findings,
        )

    cps_included = any(
        "cps" in (f.get("role") or "").lower() or "cps" in (f.get("filename") or "").lower()
        for f in (dce_bundle.get("files_included") or [])
    )

    # Route manual prompt to Mostachar Analysis Engine v3.0 when enabled for tenant or globally
    resolved_engine = "v2"
    try:
        from src.engine.ai_runner import load_ai_runtime_config
        from src.engine.v3.prompts import build_manual_v3_context_block, build_manual_v3_prompt

        ai_cfg = await load_ai_runtime_config(session)
        req_ev = (engine_version or "").strip().lower()
        tenant_str = str(getattr(user, "tenant_id", "") or "")
        enabled_tenants = [str(x) for x in (ai_cfg.get("v3_enabled_tenants") or [])]
        if req_ev in ("v2", "v3"):
            resolved_engine = req_ev
        elif tenant_str and tenant_str in enabled_tenants:
            resolved_engine = "v3"
        elif str(ai_cfg.get("engine_version") or "v2").strip().lower() == "v3":
            resolved_engine = "v3"

        if resolved_engine == "v3":
            ao_det = (
                (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
                if source_type == "ao"
                else None
            )
            facts_payload = build_manual_v3_context_block(
                tender=t,
                source_type=source_type,
                buyer_name=buyer_name,
                ao_detail=ao_det,
                dce_bundle=dce_bundle,
                similarity_data=similarity_data,
                buyer_dossier=buyer_dossier,
                radar_awards=radar_awards,
                cps_findings=locals().get("cps_findings"),
                profile=active_profile,
                target_margin_pct=target_margin_pct,
                tjm_mad=tjm_mad,
                max_dce_chars=max(6000, max_chars - 5000),
            )
            prompt = build_manual_v3_prompt(facts_payload)
    except Exception as exc:
        logger.warning(f"v3 manual prompt fallback to v2 for #{portal_id}: {exc}")
        resolved_engine = "v2"

    return {
        "portal_id": portal_id,
        "source_type": source_type,
        "engine_version": resolved_engine,
        "reference": t.reference,
        "profile_id": resolved_profile_id,
        "prompt": prompt,
        "char_count": len(prompt),
        "approx_tokens": max(1, len(prompt) // 4),
        "has_zip": dce_bundle["has_zip"],
        "cps_included": cps_included,
        "auto_fetched_zip": auto_fetched_zip,
        "fetch_warning": fetch_warning,
        "files_included": dce_bundle["files_included"],
        "files_skipped": dce_bundle["files_skipped"],
        "radar_awards_count": len(radar_awards),
    }


async def _build_brief_proposals_safe(
    portal_id: int,
    summary: str,
    session: AsyncSession,
) -> Optional[Dict[str, Any]]:
    """Extracts structured AI diff proposals against current tender/pricing/study safely."""
    if not (summary or "").strip():
        return None
    from src.engine.ai_proposals import extract_ai_proposals
    from src.engine.antigravity_study import antigravity_study_manager

    cur_pricing: Dict[str, Any] = {}
    cur_tender: Dict[str, Any] = {}
    try:
        from src.api.routes.feed import get_tender_pricing_intelligence
        cur_pricing = await get_tender_pricing_intelligence(
            portal_id=portal_id,
            target_margin_pct=None,
            profile_name=None,
            session=session,
        )
    except Exception:
        cur_pricing = {}
    try:
        res_t = await session.execute(select(Tender).where(Tender.portal_id == portal_id))
        t_row = res_t.scalar_one_or_none()
        if t_row is not None:
            ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
            cur_tender = {
                "portal_id": portal_id,
                "match_score": getattr(t_row, "match_score", 0.0) or 0.0,
                "decision_verdict": getattr(t_row, "decision_verdict", "") or "",
                "references_requises": (getattr(ao_row, "references_requises", None) or []) if ao_row is not None else [],
            }
    except Exception:
        pass
    st = antigravity_study_manager.get_study(portal_id)
    cur_study = st.model_dump() if st is not None else {}
    return extract_ai_proposals(
        summary=summary,
        current_pricing=cur_pricing,
        current_study=cur_study,
        current_tender=cur_tender,
    )


@router.get("/api/tenders/{portal_id}/ai-brief")
@router.get("/api/ao/{portal_id}/ai-brief")
async def get_ao_ai_brief(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Returns the saved AI summary, Go/No-Go decision, validation audit, and pending proposals."""
    from src.core.tenant_context import use_tenant_context

    with use_tenant_context(user.tenant_id):
        saved = load_ao_brief(portal_id)
        proposals = await _build_brief_proposals_safe(portal_id, saved.get("summary") or "", session)
        return {**saved, "proposals": proposals}


@router.post("/api/tenders/{portal_id}/ai-brief")
@router.post("/api/ao/{portal_id}/ai-brief")
async def save_ao_ai_brief(
    portal_id: int,
    payload: AoBriefSaveRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Saves the AI-generated summary and extracts reviewable system improvement diffs."""
    decision = (payload.decision or "").strip().upper()
    if decision not in VALID_DECISIONS:
        raise HTTPException(status_code=400, detail="Décision invalide (GO, STUDY, NO-GO ou vide).")
    summary_clean = (payload.summary or "").strip()
    from src.core.entitlements import check_and_increment_usage

    await check_and_increment_usage(session, user.tenant_id, "ai_diagnoses_count")
    saved = save_ao_brief(
        portal_id=portal_id,
        decision=decision,
        summary=summary_clean,
        updated_by=user.email,
    )
    proposals = await _build_brief_proposals_safe(portal_id, summary_clean, session)
    return {"success": True, **saved, "proposals": proposals}


@router.post("/api/tenders/{portal_id}/ai-brief/apply-proposals")
@router.post("/api/ao/{portal_id}/ai-brief/apply-proposals")
async def apply_ao_ai_proposals(
    portal_id: int,
    payload: ApplyAiProposalsRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Applies user-confirmed point-by-point AI improvements (line costs, hidden/logistics costs,
    target margin, X/Y/Z study, checklist, and sourcing specs) into system storage.
    """
    from src.api.routes.feed import _compute_tender_pricing_payload, _load_pricing_override
    from src.engine.antigravity_study import AntigravityStudyRecord, antigravity_study_manager
    from src.engine.bid_prep import (
        _new_id,
        build_initial_preparation,
        build_supplier_search_links,
        load_prep_fallback,
        normalize_financials,
        save_prep_fallback,
    )
    from src.models.preparation import TenderPreparation

    applied_sections: List[str] = []
    updated_pricing: Optional[Dict[str, Any]] = None
    updated_study: Optional[Dict[str, Any]] = None

    need_prep_update = bool(
        payload.apply_line_costs
        or payload.apply_logistics
        or payload.apply_margin
        or (payload.apply_checklist and payload.checklist_items)
        or (payload.apply_sourcing and payload.sourcing_items)
    )

    if need_prep_update:
        stmt = (
            select(Tender)
            .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
            .where(Tender.portal_id == portal_id)
        )
        t = (await session.execute(stmt)).scalar_one_or_none()
        if not t:
            raise HTTPException(status_code=404, detail=f"Tender #{portal_id} not found")

        t_source = getattr(t, "source_type", "bdc") or "bdc"
        ao_row = None
        ao_estimation_mad = None
        if t_source == "ao":
            ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
            if ao_row and getattr(ao_row, "estimation_mad", None) is not None and float(ao_row.estimation_mad) > 0:
                ao_estimation_mad = float(ao_row.estimation_mad)

        prep = None
        try:
            prep = (
                await session.execute(select(TenderPreparation).where(TenderPreparation.portal_id == portal_id))
            ).scalar_one_or_none()
        except Exception:
            prep = None

        if prep is None:
            fb = load_prep_fallback(portal_id) or {}
            init_payload = fb if fb.get("portal_id") else build_initial_preparation(tender=t, ao_detail=ao_row, dce_text_blob="")
            prep_state = {
                "portal_id": portal_id,
                "source_type": init_payload.get("source_type") or t_source,
                "checklist": list(init_payload.get("checklist") or []),
                "sourcing_items": list(init_payload.get("sourcing_items") or []),
                "profiles_needed": list(init_payload.get("profiles_needed") or []),
                "equipment_needed": list(init_payload.get("equipment_needed") or []),
                "analysis_meta": dict(init_payload.get("analysis_meta") or {}),
                "notes": init_payload.get("notes") or "",
            }
        else:
            prep_state = {
                "portal_id": portal_id,
                "source_type": prep.source_type or t_source,
                "checklist": list(prep.checklist or []),
                "sourcing_items": list(prep.sourcing_items or []),
                "profiles_needed": list(prep.profiles_needed or []),
                "equipment_needed": list(prep.equipment_needed or []),
                "analysis_meta": dict(prep.analysis_meta or {}),
                "notes": prep.notes or "",
            }

        # Apply Pricing Deltas (Line Costs / Logistics / Margin) preserving unedited fields
        if payload.apply_line_costs or payload.apply_logistics or payload.apply_margin:
            existing_ov = dict(prep_state["analysis_meta"].get("pricing_override") or await _load_pricing_override(portal_id, session) or {})
            line_costs = dict(existing_ov.get("line_costs_ht") or {})
            line_breakdowns = dict(existing_ov.get("line_breakdowns") or {})
            if payload.apply_line_costs and payload.line_breakdowns:
                for bk, comps in payload.line_breakdowns.items():
                    clean_comps = [
                        {
                            "component": str(c.get("component") or "").strip()[:140],
                            "kind": str(c.get("kind") or "autre").strip()[:30],
                            "amount_ht": round(max(0.0, float(c.get("amount_ht") or 0.0)), 2),
                            "basis": str(c.get("basis") or "").strip()[:140],
                            "rationale": str(c.get("rationale") or "").strip()[:220],
                        }
                        for c in (comps or [])
                        if isinstance(c, dict) and str(c.get("component") or "").strip()
                    ]
                    if clean_comps:
                        line_breakdowns[str(bk)] = clean_comps
            if payload.apply_line_costs and payload.line_costs_ht:
                for k, v in payload.line_costs_ht.items():
                    if v is not None and float(v) >= 0:
                        line_costs[str(k)] = round(float(v), 2)
                applied_sections.append("line_costs")

            eff_logistics = existing_ov.get("logistics_cost_mad")
            eff_ext_charges = existing_ov.get("external_charges")
            if payload.apply_logistics:
                if payload.external_charges is not None:
                    eff_ext_charges = [
                        {
                            "category": str(c.get("category") or "autre").strip()[:40],
                            "label": str(c.get("label") or "Charge externe").strip()[:140],
                            "amount_ht": round(max(0.0, float(c.get("amount_ht") or 0.0)), 2),
                            "rationale": str(c.get("rationale") or "").strip()[:220],
                        }
                        for c in payload.external_charges
                        if isinstance(c, dict)
                    ]
                    sum_ext = round(sum(c["amount_ht"] for c in eff_ext_charges), 2)
                    if sum_ext > 0 or eff_logistics is None:
                        eff_logistics = sum_ext
                if payload.logistics_cost_mad is not None and float(payload.logistics_cost_mad) >= 0:
                    if not eff_ext_charges:
                        eff_logistics = round(float(payload.logistics_cost_mad), 2)
                if eff_logistics is not None:
                    applied_sections.append("logistics")

            eff_margin = existing_ov.get("target_margin_pct")
            if payload.apply_margin and payload.target_margin_pct is not None:
                eff_margin = round(max(0.0, min(80.0, float(payload.target_margin_pct))), 2)
                applied_sections.append("margin")

            ov_obj = {
                "line_costs_ht": line_costs,
                "line_breakdowns": line_breakdowns,
                "logistics_cost_mad": eff_logistics,
                "external_charges": eff_ext_charges,
                "target_margin_pct": eff_margin,
                "tva_rate": round(float(payload.tva_rate or existing_ov.get("tva_rate") or 20.0), 2),
                "updated_by": user.email,
                "source": "ai_validation",
            }
            from src.engine.bid_prep import sync_pricing_override_to_sourcing

            prep_state["analysis_meta"]["pricing_override"] = ov_obj
            prep_state["sourcing_items"] = sync_pricing_override_to_sourcing(
                prep_state.get("sourcing_items") or [],
                ov_obj,
            )

            updated_pricing = _compute_tender_pricing_payload(
                t=t,
                ao_estimation_mad=ao_estimation_mad,
                target_margin_pct=eff_margin if eff_margin is not None else 25.0,
                default_logistics_mad=1500.0,
                default_tva_rate=float(payload.tva_rate or 20.0),
                saved_override=ov_obj,
            )
            prep_state["analysis_meta"]["ai_pricing_snapshot"] = {
                "source_label": "Reco IA (Étude)",
                "base_cost_ht": updated_pricing.get("base_cost_ht"),
                "logistics_cost_mad": updated_pricing.get("logistics_cost_mad"),
                "target_margin_pct": updated_pricing.get("target_margin_pct"),
                "tva_rate": updated_pricing.get("tva_rate"),
                "floor_price_ttc": updated_pricing.get("floor_price_ttc"),
                "recommended_bid_ttc": updated_pricing.get("recommended_bid_ttc"),
                "line_costs_ht": {
                    str(ln.get("key")): ln.get("unit_cost_ht")
                    for ln in (updated_pricing.get("line_estimates") or [])
                },
                "line_breakdowns": line_breakdowns,
                "external_charges": eff_ext_charges,
                "updated_by": user.email,
                "applied_at": datetime.now(timezone.utc).isoformat(),
            }

        # Apply AI Checklist items (deduplicated, matching bid_prep.py Prep Studio schema)
        if payload.apply_checklist and payload.checklist_items:
            chk_list = list(prep_state["checklist"])
            seen_lbl = {
                re.sub(r"\W+", "", (c.get("title") or c.get("label") or "").lower())[:40]
                for c in chk_list
            }
            added_chk = 0
            for txt in payload.checklist_items:
                clean_txt = (txt or "").strip()
                if not clean_txt:
                    continue
                norm_k = re.sub(r"\W+", "", clean_txt.lower())[:40]
                if norm_k not in seen_lbl:
                    seen_lbl.add(norm_k)
                    chk_list.append({
                        "id": _new_id("chk"),
                        "category": "technique",
                        "title": clean_txt[:220],
                        "description": "Exigence identifiée par l'analyse pré-vente IA",
                        "blocking": True,
                        "status": "todo",
                        "owner": "",
                        "notes": "",
                        "source": "ai_validation",
                    })
                    added_chk += 1
            prep_state["checklist"] = chk_list
            if added_chk > 0 or payload.checklist_items:
                applied_sections.append("checklist")

        # Apply AI Sourcing Specs into sourcing_items
        if payload.apply_sourcing and payload.sourcing_items:
            s_items = list(prep_state["sourcing_items"])
            by_key = {str(si.get("item_order") or (idx + 1)): si for idx, si in enumerate(s_items)}
            for sr in payload.sourcing_items:
                lk = str(sr.get("line_key") or sr.get("line") or "")
                spec_txt = str(sr.get("specs") or sr.get("spec") or "").strip()
                des_txt = str(sr.get("designation") or "").strip()
                pu_est = sr.get("estimated_pu_ht")
                if lk and lk in by_key:
                    if spec_txt and spec_txt.lower() not in (by_key[lk].get("specs") or "").lower():
                        by_key[lk]["specs"] = f"{by_key[lk].get('specs', '')} | {spec_txt}".strip(" |")[:500]
                    if pu_est is not None and float(pu_est) > 0 and not by_key[lk].get("buy_price_ht"):
                        by_key[lk]["buy_price_ht"] = round(float(pu_est), 2)
                elif des_txt or spec_txt:
                    s_items.append({
                        "id": _new_id("src"),
                        "item_order": len(s_items) + 1,
                        "designation": des_txt or spec_txt[:100],
                        "specs": spec_txt[:400],
                        "quantity": 1.0,
                        "unit": "U",
                        "buy_price_ht": round(float(pu_est), 2) if pu_est is not None else 0.0,
                        "margin_pct": payload.target_margin_pct or 25.0,
                        "search_links": build_supplier_search_links(des_txt or spec_txt[:80], spec_txt),
                        "source": "ai_validation",
                    })
            normalize_financials(s_items)
            prep_state["sourcing_items"] = s_items
            applied_sections.append("sourcing")

        # Dual-persist TenderPreparation + JSON fallback
        save_prep_fallback(portal_id, {**prep_state, "updated_by": user.email})
        try:
            if prep is None:
                prep = TenderPreparation(
                    portal_id=portal_id,
                    source_type=prep_state["source_type"],
                    checklist=prep_state["checklist"],
                    sourcing_items=prep_state["sourcing_items"],
                    profiles_needed=prep_state["profiles_needed"],
                    equipment_needed=prep_state["equipment_needed"],
                    analysis_meta=prep_state["analysis_meta"],
                    notes=prep_state["notes"],
                    updated_by=user.email,
                )
                session.add(prep)
            else:
                prep.checklist = prep_state["checklist"]
                prep.sourcing_items = prep_state["sourcing_items"]
                prep.analysis_meta = prep_state["analysis_meta"]
                prep.updated_by = user.email
            await session.commit()
        except Exception as exc:
            logger.debug(f"Prep DB sync fallback for #{portal_id}: {exc}")
            try:
                await session.rollback()
            except Exception:
                pass

    # Apply Calibrated Expert X/Y/Z Study
    if payload.apply_study and isinstance(payload.study, dict):
        st_in = payload.study
        verdict_val = str(st_in.get("verdict") or "CONSIDER").upper().strip()
        if verdict_val not in {"GO", "CONSIDER", "NO-GO"}:
            verdict_val = "CONSIDER"
        tier_val = str(st_in.get("priority_tier") or ("P1" if verdict_val == "GO" else "P2")).upper().strip()
        if tier_val not in {"P1", "P2", "P3", "ARCHIVE"}:
            tier_val = "P2"
        rec = AntigravityStudyRecord(
            portal_id=portal_id,
            verdict=verdict_val,
            priority_tier=tier_val,
            opportunity_score=float(st_in.get("opportunity_score") or 50.0),
            technical_fit_x=float(st_in.get("technical_fit_x") or 0.0),
            commercial_value_y=float(st_in.get("commercial_value_y") or 0.0),
            win_probability_z=float(st_in.get("win_probability_z") or 0.0),
            why_reasons=[str(r) for r in (st_in.get("why_reasons") or [])][:6],
            bid_strategy=str(st_in.get("bid_strategy") or ""),
            studied_by=f"ai_validation:{user.email}",
        )
        saved_study = antigravity_study_manager.save_study(rec)
        updated_study = saved_study.model_dump()
        applied_sections.append("study")

    updated_references: Optional[List[str]] = None
    if payload.apply_references and payload.references_requises is not None:
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        if ao_row is not None:
            cleaned_refs = [str(r).strip()[:220] for r in payload.references_requises if str(r).strip()]
            ao_row.references_requises = cleaned_refs
            await session.commit()
            updated_references = cleaned_refs
            applied_sections.append("references")

    if payload.apply_contract_type and (payload.contract_form or payload.is_offre_spontanee is not None):
        from src.engine.ao_classifier import CONTRACT_FORM_LABELS
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        if ao_row is not None:
            if payload.contract_form in CONTRACT_FORM_LABELS:
                ao_row.contract_form = payload.contract_form
            if payload.is_offre_spontanee is not None:
                ao_row.is_offre_spontanee = bool(payload.is_offre_spontanee)
            meta = dict(ao_row.ao_type_meta or {})
            meta["confidence"] = "ai_verified"
            meta["form_display"] = CONTRACT_FORM_LABELS.get(ao_row.contract_form, ao_row.contract_form)
            meta["form_short"] = meta["form_display"]
            ao_row.ao_type_meta = meta
            tags = [t for t in (ao_row.ao_type_tags or []) if t not in ("non_determine", "ordinaire")]
            form_tag_map = {
                "cadre": "marche_cadre",
                "reconductible": "marche_reconductible",
                "tranches_conditionnelles": "tranches_conditionnelles",
                "conception_realisation": "conception_realisation",
                "ordinaire": "ordinaire",
            }
            mapped_tag = form_tag_map.get(ao_row.contract_form)
            if mapped_tag and mapped_tag not in tags:
                tags.append(mapped_tag)
            if ao_row.is_offre_spontanee and "offre_spontanee" not in tags:
                tags.append("offre_spontanee")
            ao_row.ao_type_tags = tags
            await session.commit()
            applied_sections.append("contract_type")

    # Record validation audit history onto ao_brief_{portal_id}.json
    existing_brief = load_ao_brief(portal_id)
    brief_decision = existing_brief.get("decision") or ""
    if payload.apply_study and updated_study:
        brief_decision = "GO" if updated_study["verdict"] == "GO" else ("NO-GO" if updated_study["verdict"] == "NO-GO" else "STUDY")
    val_hist = {
        "applied_sections": applied_sections,
        "applied_at": datetime.now(timezone.utc).isoformat(),
        "applied_by": user.email,
    }
    save_ao_brief(
        portal_id=portal_id,
        decision=brief_decision,
        summary=existing_brief.get("summary") or "",
        updated_by=user.email,
        validation_history=val_hist,
    )

    return {
        "success": True,
        "portal_id": portal_id,
        "applied_sections": applied_sections,
        "validation_history": val_hist,
        "updated_pricing": updated_pricing,
        "updated_study": updated_study,
        "updated_references": updated_references,
    }


AI_BRIEF_IMAGES_DIR = Path("data/ai_brief_images")
_ALLOWED_IMG_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}


@router.post("/api/tenders/{portal_id}/ai-brief/image")
@router.post("/api/ao/{portal_id}/ai-brief/image")
async def upload_ai_brief_image(
    portal_id: int,
    file: UploadFile = File(...),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Stores a pasted screenshot/image from an AI brief and returns its renderable URL."""
    ctype = (file.content_type or "").lower().split(";")[0].strip()
    ext = _ALLOWED_IMG_EXT.get(ctype)
    if not ext:
        raise HTTPException(status_code=400, detail="Format image non supporté (PNG, JPG, WEBP, GIF).")
    raw = await file.read()
    if not raw or len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Image vide ou > 5 Mo.")
    target_dir = _brief_images_dir(user.tenant_id) / str(portal_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{uuid.uuid4().hex[:16]}.{ext}"
    (target_dir / fname).write_bytes(raw)
    return {"url": f"/api/tenders/{portal_id}/ai-brief/image/{fname}", "filename": fname}


@router.get("/api/tenders/{portal_id}/ai-brief/image/{filename}")
async def get_ai_brief_image(
    portal_id: int,
    filename: str,
    user: User = Depends(get_current_user),
):
    """Serves a stored AI brief screenshot/image strictly from the authenticated tenant workspace."""
    if not re.fullmatch(r"[a-f0-9]+\.(?:png|jpg|jpeg|webp|gif)", filename):
        raise HTTPException(status_code=400, detail="Nom de fichier invalide.")
    fpath = _brief_images_dir(user.tenant_id) / str(portal_id) / filename
    if not fpath.is_file():
        raise HTTPException(status_code=404, detail="Image introuvable.")
    return FileResponse(fpath)

