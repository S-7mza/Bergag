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
import uuid
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select, text

from scripts.run_jal_clustered_backfill import buyer_family_key
from src.database.session import async_session_factory
from src.ingestion.ao.award_lots import sync_ao_award_lots
from src.ingestion.ao.jal_rules import JalExtraction, check_evidence_anchor
from src.ingestion.ao.jal_teacher import (
    JAL_ENRICHED_PROMPT_VERSION,
    ask_jal_enriched_batch,
    ask_jal_enriched_vision,
)
from src.ingestion.ao.spider import extract_jal_pdf_links
from src.models.tender import AoDetail, AoJalExtraction, Award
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


def fast_native_pdf_text(pdf_bytes: bytes) -> Tuple[str, bool]:
    """Extracts native text in <20ms via PyMuPDF/pypdf WITHOUT running slow Tesseract OCR."""
    text_out = ""
    try:
        import fitz  # PyMuPDF

        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            pages = [doc[i].get_text("text") or "" for i in range(min(len(doc), 8))]
            text_out = "\n".join(pages).strip()
    except Exception:
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(pdf_bytes))
            pages = [(reader.pages[i].extract_text() or "") for i in range(min(len(reader.pages), 8))]
            text_out = "\n".join(pages).strip()
        except Exception:
            text_out = ""
    return text_out, _is_usable_native_text(text_out)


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


async def _select_wave_rows(
    *,
    limit: int,
    min_ref: Optional[int],
    max_ref: Optional[int],
    buyer_filter: Optional[str],
    prompt_version: str,
) -> List[Dict[str, Any]]:
    conds = [
        "a.compound_ref_key LIKE 'AO:%'",
        "a.status = 'Attribué'",
        "(a.winner_name = 'Attribué (Voir Avis AO)' OR a.amount_ttc <= 0)",
        "COALESCE(a.extraction_method, '') <> 'jal_no_pdf'",
        # Skip AOs already archived under this exact prompt_version (idempotent resume!)
        "NOT EXISTS (SELECT 1 FROM ao_jal_extractions e WHERE e.tender_id = a.tender_id AND e.prompt_version = :pv)",
    ]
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
            "portal_detail_url": r["portal_detail_url"] or (
                f"https://www.marchespublics.gov.ma/?page=entreprise.EntrepriseDetailsConsultation"
                f"&refConsultation={r['ref_consultation']}&orgAcronyme={r['org_acronyme'] or ''}"
            ),
        }
        for r in rows
    ]


async def _fetch_pdfs(
    rows: List[Dict[str, Any]],
    *,
    pdf_dir: Optional[Path],
    concurrency: int = 2,
) -> List[Dict[str, Any]]:
    if pdf_dir is not None:
        pdf_dir.mkdir(parents=True, exist_ok=True)
    client = PortalHttpClient()
    sem = asyncio.Semaphore(max(1, min(concurrency, 3)))
    done = 0
    total = len(rows)

    try:
        hc = await client._get_client()

        async def _one(r: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal done
            res = {**r, "has_pdf": False, "pdf_url": None, "pdf_sha256": None, "pdf_bytes": None, "pdf_local_path": None, "native_text": "", "native_usable": False, "fetch_error": None}
            async with sem:
                try:
                    html = await client.get(r["portal_detail_url"])
                    links = extract_jal_pdf_links(html, base_url=client.base_url)
                    if links:
                        res["pdf_url"] = links[0]
                        rj = await hc.get(links[0], timeout=30.0)
                        if rj.status_code == 200 and rj.content[:4] == b"%PDF":
                            sha = hashlib.sha256(rj.content).hexdigest()
                            res["has_pdf"] = True
                            res["pdf_sha256"] = sha
                            res["pdf_bytes"] = rj.content
                            if pdf_dir is not None:
                                p_out = pdf_dir / f"{sha}.pdf"
                                if not p_out.exists():
                                    p_out.write_bytes(rj.content)
                                res["pdf_local_path"] = str(p_out)
                            ntxt, usable = fast_native_pdf_text(rj.content)
                            res["native_text"] = ntxt
                            res["native_usable"] = usable
                except Exception as exc:
                    res["fetch_error"] = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(0.5)
            done += 1
            if done % 10 == 0 or done == total:
                print(f"[fetch] {done}/{total} done (last ref={r['ref_consultation']}, pdf={res['has_pdf']}, native={res['native_usable']})")
            return res

        return list(await asyncio.gather(*[_one(r) for r in rows]))
    finally:
        await client.close()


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
) -> Dict[str, Any]:
    pv = JAL_ENRICHED_PROMPT_VERSION
    pdf_dir = Path("data/jal_pdfs") if save_pdfs else None

    rows = await _select_wave_rows(
        limit=limit, min_ref=min_ref, max_ref=max_ref, buyer_filter=buyer_filter, prompt_version=pv,
    )
    print(f"[wave] selected {len(rows)} rows (ORDER BY ref_consultation DESC, apply={apply_db}, pv={pv})")
    if not rows:
        return {"selected": 0, "apply_db": apply_db}

    fetched = await _fetch_pdfs(rows, pdf_dir=pdf_dir, concurrency=2)

    stats: Dict[str, Any] = {
        "apply_db": apply_db,
        "prompt_version": pv,
        "model": model,
        "selected": len(fetched),
        "ref_min": min(r["ref_consultation"] for r in fetched),
        "ref_max": max(r["ref_consultation"] for r in fetched),
        "no_pdf": 0,
        "no_pdf_marked": 0,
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
        "outcomes": {"attribue": 0, "infructueux": 0, "annule": 0, "other": 0},
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
    }

    # Route crisp single-lot native PDFs to 4-per-call text batch; scans/corrupt/multi-lot straight to direct PDF-vision!
    text_by_family: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    vision_queue: List[Dict[str, Any]] = []
    archive_rows: List[Dict[str, Any]] = []
    no_pdf_award_ids: List[str] = []

    for it in fetched:
        if it.get("fetch_error"):
            stats["fetch_errors"] += 1
            continue
        if not it.get("has_pdf"):
            stats["no_pdf"] += 1
            no_pdf_award_ids.append(it["award_id"])
            continue
        if it.get("native_usable") and it.get("lots_count", 0) <= 1:
            text_by_family[it["buyer_family"]].append({**it, "ocr_text": it["native_text"]})
        else:
            vision_queue.append(it)

    # Check deduplication strictly per (tender_id, pdf_sha256, prompt_version).
    # Do NOT blindly skip a different tender_id sharing the same pdf_sha256 because
    # buyers sometimes publish combined multi-AO PV PDFs covering several tenders.
    candidate_tids = list({it["tender_id"] for it in fetched if it.get("pdf_sha256")})
    existing_pairs: set[Tuple[int, str]] = set()
    if candidate_tids:
        async with async_session_factory() as s:
            ex_rows = (await s.execute(
                select(AoJalExtraction.tender_id, AoJalExtraction.pdf_sha256).where(
                    AoJalExtraction.tender_id.in_(candidate_tids),
                    AoJalExtraction.prompt_version == pv,
                )
            )).all()
            existing_pairs = {(int(tid), str(sha)) for tid, sha in ex_rows}

    # --- Tier 2: 4-per-call buyer-batched Gemini on crisp native PDFs ---
    for fam, fam_items in text_by_family.items():
        for start in range(0, len(fam_items), max(2, min(batch_size, 5))):
            chunk = fam_items[start : start + max(2, min(batch_size, 5))]
            to_call = []
            for it in chunk:
                if (it["tender_id"], it["pdf_sha256"]) in existing_pairs:
                    stats["skipped_existing_sha"] += 1
                else:
                    to_call.append(it)
            if not to_call:
                continue
            stats["batch_text_calls"] += 1
            try:
                bres = await ask_jal_enriched_batch(buyer_family=fam, items=to_call, model=model)
                stats["tokens_in"] += bres["input_tokens"]
                stats["tokens_out"] += bres["output_tokens"]
                stats["cost_usd"] = round(stats["cost_usd"] + bres["cost_usd"], 6)
                recs = bres["records"]
                per_in = bres["input_tokens"] // max(1, len(to_call))
                per_out = bres["output_tokens"] // max(1, len(to_call))
                per_cost = round(bres["cost_usd"] / max(1, len(to_call)), 6)
            except Exception as exc:
                print(f"[batch] error ({fam}): {exc}")
                vision_queue.extend(to_call)
                continue

            for it in to_call:
                rec = recs.get(it["tender_id"])
                if not rec:
                    vision_queue.append(it)
                    continue
                ext = _record_to_extraction(rec, "llm_text")
                ok_anc, reasons = check_evidence_anchor(it["native_text"], ext)
                if not ok_anc or ext.outcome not in ("attribue", "infructueux", "annule"):
                    vision_queue.append({**it, "anchor_reasons": reasons})
                    continue
                stats["batch_text_verified"] += 1
                stats["outcomes"][ext.outcome] += 1
                archive_rows.append({
                    "item": it, "rec": rec, "ext": ext,
                    "extractor_kind": "llm_text", "ocr_text": it["native_text"],
                    "ocr_applied": False, "anchor_verified": True,
                    "tokens_in": per_in, "tokens_out": per_out, "cost_usd": per_cost,
                })

    # --- Tier 3: Direct PDF-vision (parallel sem=8) for scans, rotations, multi-lot & anchor misses ---
    v_sem = asyncio.Semaphore(8)

    async def _run_vis(it: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if (it["tender_id"], it["pdf_sha256"]) in existing_pairs:
            stats["skipped_existing_sha"] += 1
            return None
        pdf_b = it.get("pdf_bytes")
        if not pdf_b or len(pdf_b) > 4_000_000:
            return None
        async with v_sem:
            stats["vision_calls"] += 1
            try:
                vres = await ask_jal_enriched_vision(
                    tender_id=it["tender_id"],
                    reference=it["reference"],
                    pdf_bytes=pdf_b,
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
                return {
                    "item": it, "rec": rec, "ext": ext,
                    "extractor_kind": "llm_vision", "ocr_text": it.get("native_text") or None,
                    "ocr_applied": False, "anchor_verified": True,
                    "tokens_in": vres["input_tokens"], "tokens_out": vres["output_tokens"], "cost_usd": vres["cost_usd"],
                }
            except Exception as exc:
                print(f"[vision] error tid={it['tender_id']}: {exc}")
                return None

    vis_results = await asyncio.gather(*[_run_vis(it) for it in vision_queue])
    for vr in vis_results:
        if vr is not None:
            archive_rows.append(vr)

    # --- Persist ALL verified extractions append-only into `ao_jal_extractions` ---
    any_award_update = False
    async with async_session_factory() as s_db:
        for ar in archive_rows:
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
                model_name=model,
                prompt_version=pv,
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
                changed = False

                def _record_meta_dates() -> None:
                    if det_row is None or aw_dt is None:
                        return
                    meta = dict(det_row.ao_type_meta or {}) if isinstance(det_row.ao_type_meta, dict) else {}
                    if "orig_published_at" not in meta and aw_row.published_at is not None:
                        meta["orig_published_at"] = aw_row.published_at.isoformat()
                    if op_dt is not None:
                        meta["opening_date"] = op_dt.isoformat()
                    meta["award_date"] = aw_dt.isoformat()
                    det_row.ao_type_meta = meta

                if ext.outcome == "attribue":
                    if ext.winner_names and (aw_row.winner_name or "").strip() in ("", "—", "Attribué (Voir Avis AO)"):
                        aw_row.winner_name = " / ".join(ext.winner_names)[:255]
                        stats["awards_updated_winners"] += 1
                        changed = True
                    if ext.amount_mad and ext.amount_mad > 0 and float(aw_row.amount_ttc or 0) <= 0:
                        if ext.tax_basis == "ht":
                            aw_row.tax_basis = "ht"
                        else:
                            aw_row.amount_ttc = Decimal(str(round(ext.amount_mad, 2)))
                            aw_row.amount_status = "published"
                            aw_row.tax_basis = ext.tax_basis if ext.tax_basis in ("ttc", "unknown") else "unknown"
                            stats["awards_updated_amounts"] += 1
                        changed = True
                    # Heal fake ingestion published_at with real PDF award_date!
                    if aw_dt is not None:
                        _record_meta_dates()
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
                    if (aw_row.winner_name or "").strip() in ("", "—", "Attribué (Voir Avis AO)"):
                        aw_row.winner_name = "Infructueux (Voir Avis AO)"
                    if aw_dt is not None:
                        _record_meta_dates()
                        aw_row.published_at = datetime(aw_dt.year, aw_dt.month, aw_dt.day, 12, 0, tzinfo=timezone.utc)
                        stats["awards_healed_dates"] += 1
                    any_award_update = True

        if apply_db and no_pdf_award_ids:
            for np_aid in no_pdf_award_ids:
                aw_np = (await s_db.execute(select(Award).where(Award.id == uuid.UUID(np_aid)))).scalar_one_or_none()
                if aw_np is not None and not aw_np.extraction_method:
                    aw_np.extraction_method = "jal_no_pdf"
                    stats["no_pdf_marked"] += 1
                elif aw_np is not None and aw_np.extraction_method not in ("jal_no_pdf", "jal_llm_text", "jal_llm_vision", "jal_infructueux", "jal_ocr"):
                    aw_np.extraction_method = "jal_no_pdf"
                    stats["no_pdf_marked"] += 1

        await s_db.commit()

        if apply_db and any_award_update:
            try:
                await s_db.execute(text("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_entity_search_index"))
                await s_db.commit()
            except Exception as exc:
                print(f"[warn] matview concurrent refresh fallback: {exc}")
                await s_db.rollback()
                try:
                    await s_db.execute(text("REFRESH MATERIALIZED VIEW mv_entity_search_index"))
                    await s_db.commit()
                except Exception as exc2:
                    print(f"[warn] matview refresh failed: {exc2}")

    if any_award_update:
        from src.core.redis_bus import invalidate_radar_caches
        await invalidate_radar_caches()

    stats["cost_per_saved_usd"] = round(stats["cost_usd"] / max(1, stats["saved_to_ao_jal_extractions"]), 6)
    stats["projected_15992_cost_usd"] = round(stats["cost_per_saved_usd"] * 15992, 2)
    stats["samples"] = [
        {
            "tid": ar["item"]["tender_id"],
            "ref_c": ar["item"]["ref_consultation"],
            "kind": ar["extractor_kind"],
            "doc_type": ar["rec"].get("doc_type"),
            "outcome": ar["ext"].outcome,
            "winners": ar["ext"].winner_names[:3],
            "amount": ar["ext"].amount_mad,
            "tax": ar["ext"].tax_basis,
            "opening_date": ar["rec"].get("opening_date"),
            "award_date": ar["rec"].get("award_date"),
            "price_adj": ar["rec"].get("price_adjustment"),
            "inf_lots": ar["rec"].get("infructueux_lots"),
        }
        for ar in archive_rows[:15]
    ]
    out_p = Path("data/jal_learning/archive_wave_report.json")
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Resumable AO JAL archive wave runner (Option B)")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--min-ref", type=int, default=None)
    parser.add_argument("--max-ref", type=int, default=None)
    parser.add_argument("--buyer-filter", default=None)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--model", default="gemini-3.5-flash-lite")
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
    ))
    print("\n=== ARCHIVE WAVE REPORT ===")
    print(json.dumps({k: v for k, v in stats.items() if k != "samples"}, indent=2, ensure_ascii=False))
    print("\n=== SAMPLE SAVED ROWS (first 15) ===")
    for s in stats.get("samples", []):
        print(json.dumps(s, ensure_ascii=False))


if __name__ == "__main__":
    main()
