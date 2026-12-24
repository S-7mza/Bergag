"""Buyer-clustered multi-PDF batched AO JAL backfill runner (dry-run by default).

Pipeline:
  Tier 1 ($0):      jal_v3 + promoted rules (incl. buyer-clustered INF rules)
  Tier 2 (~$0.0005): Packs 4 OCR texts from the same buyer family into ONE gemini-3.5-flash-lite call
  Tier 3 (rare):    PDF-vision retry ONLY when an extracted item fails evidence-anchor check

Usage (inside mp_web):
  python -u scripts/run_jal_clustered_backfill.py --limit 100 --buyer-filter "SOCIETE REGIONALE MULTISERVICES"
  python -u scripts/run_jal_clustered_backfill.py --limit 100 --buyer-filter "SOCIETE REGIONALE MULTISERVICES" --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import select, text

from src.database.session import async_session_factory
from src.ingestion.ao.jal_rules import (
    JalExtraction,
    JalRuleRegistry,
    check_evidence_anchor,
    extract_deterministic,
    normalize_for_match,
)
from src.ingestion.ao.jal_teacher import ask_jal_batch_extractor, ask_jal_teacher
from src.ingestion.ao.spider import JAL_PARSER_VERSION, extract_jal_pdf_links
from src.models.tender import AoDetail, Award
from src.scraper.attachment_worker import AttachmentWorker
from src.scraper.client import PortalHttpClient


def buyer_family_key(buyer_raw: str) -> str:
    b = normalize_for_match(buyer_raw or "unknown")
    if "societe regionale multiservices" in b or re.search(r"\bsrm[\s\-]", b):
        return "SRM"
    if "al omrane" in b:
        return "AL_OMRANE"
    if "agence regionale d'execution des projets" in b or "arep" in b:
        return "AREP"
    if "centre hospitalier" in b or "chu " in b:
        return "CHU"
    if "groupement sanitaire territorial" in b or "gst " in b:
        return "GST"
    if "office national de l'electricite" in b or "onee" in b or "onep" in b:
        return "ONEE"
    if "rabat region amenagement" in b:
        return "RRA"
    if "narsa" in b or "securite routiere" in b:
        return "NARSA"
    if "ofppt" in b:
        return "OFPPT"
    toks = [w for w in re.split(r"[^a-z0-9]+", b) if len(w) >= 3 and w not in {"des", "les", "pour", "dans", "sur"}]
    return "_".join(toks[:4]).upper() or "UNKNOWN"


async def _select_backlog(limit: int, buyer_filter: Optional[str]) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {"lim": limit}
    where_buyer = ""
    if buyer_filter and buyer_filter.strip():
        where_buyer = "AND a.buyer_name_raw ILIKE :bf"
        params["bf"] = f"%{buyer_filter.strip()}%"

    sql = f"""
        SELECT a.id AS award_id, a.tender_id, a.reference, a.buyer_name_raw, a.winner_name,
               a.amount_ttc, a.extraction_method, ad.portal_detail_url, ad.ref_consultation, ad.org_acronyme
        FROM awards a
        JOIN ao_details ad ON ad.tender_id = a.tender_id
        WHERE a.compound_ref_key LIKE 'AO:%'
          AND a.status = 'Attribué'
          AND (a.winner_name = 'Attribué (Voir Avis AO)' OR a.amount_ttc <= 0)
          AND COALESCE(a.extraction_method, '') NOT IN ('jal_infructueux', 'jal_llm_text', 'jal_llm_vision')
          {where_buyer}
        ORDER BY a.published_at DESC NULLS LAST
        LIMIT :lim
    """
    async with async_session_factory() as s:
        rows = (await s.execute(text(sql), params)).mappings().all()
    return [
        {
            "award_id": str(r["award_id"]),
            "tender_id": int(r["tender_id"]),
            "reference": r["reference"] or f"#{r['tender_id']}",
            "buyer_name": r["buyer_name_raw"] or "",
            "buyer_family": buyer_family_key(r["buyer_name_raw"] or ""),
            "portal_detail_url": r["portal_detail_url"] or (
                f"https://www.marchespublics.gov.ma/?page=entreprise.EntrepriseDetailsConsultation"
                f"&refConsultation={r['ref_consultation'] or (int(r['tender_id']) - 10_000_000_000)}"
                f"&orgAcronyme={r['org_acronyme'] or ''}"
            ),
            "db_winner": r["winner_name"],
            "db_amount": float(r["amount_ttc"] or 0.0),
        }
        for r in rows
    ]


async def _fetch_and_cache_batch(rows: List[Dict[str, Any]], cache_dir: Path, *, concurrency: int = 2) -> List[Dict[str, Any]]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    client = PortalHttpClient()
    worker = AttachmentWorker()
    sem = asyncio.Semaphore(concurrency)
    done = 0
    total = len(rows)

    try:
        hc = await client._get_client()

        async def _one(r: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal done
            tid = r["tender_id"]
            meta_p = cache_dir / f"{tid}.json"
            pdf_p = cache_dir / f"{tid}.pdf"
            if meta_p.exists():
                cached = json.loads(meta_p.read_text(encoding="utf-8"))
                merged = {**r, **{k: cached.get(k) for k in ("has_pdf", "ocr_text", "ocr_applied", "pdf_url", "error")}}
                merged["pdf_path"] = str(pdf_p) if pdf_p.exists() else None
                done += 1
                if done % 20 == 0 or done == total:
                    print(f"[fetch+ocr] {done}/{total} ready (cached hit tid={tid})")
                return merged

            entry = {**r, "has_pdf": False, "ocr_text": "", "ocr_applied": False, "pdf_url": None, "error": None}
            async with sem:
                try:
                    html = await client.get(r["portal_detail_url"])
                    links = extract_jal_pdf_links(html, base_url=client.base_url)
                    if links:
                        entry["pdf_url"] = links[0]
                        rj = await hc.get(links[0], timeout=30.0)
                        if rj.status_code == 200 and rj.content[:4] == b"%PDF":
                            entry["has_pdf"] = True
                            pdf_p.write_bytes(rj.content)
                            ef = await asyncio.to_thread(worker._extract_pdf, rj.content, f"cb_{tid}.pdf")
                            entry["ocr_text"] = ef.text or ""
                            entry["ocr_applied"] = bool(getattr(ef, "ocr_applied", False))
                except Exception as exc:
                    entry["error"] = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(0.5)

            # Never poison the cache with transient HTTP/503/RetryError failures
            if not entry.get("error"):
                meta_p.write_text(json.dumps({
                    "tender_id": tid,
                    "reference": r["reference"],
                    "buyer_name": r["buyer_name"],
                    "buyer_family": r["buyer_family"],
                    "has_pdf": entry["has_pdf"],
                    "ocr_text": entry["ocr_text"],
                    "ocr_applied": entry["ocr_applied"],
                    "pdf_url": entry["pdf_url"],
                    "error": entry["error"],
                }, ensure_ascii=False), encoding="utf-8")
            entry["pdf_path"] = str(pdf_p) if pdf_p.exists() else None
            done += 1
            if done % 10 == 0 or done == total:
                print(f"[fetch+ocr] {done}/{total} ready (last={tid}, pdf={entry['has_pdf']}, chars={len(entry['ocr_text'])})")
            return entry

        return list(await asyncio.gather(*[_one(r) for r in rows]))
    finally:
        await client.close()


async def run_clustered_backfill(
    *,
    limit: int = 100,
    batch_size: int = 4,
    buyer_filter: Optional[str] = "SOCIETE REGIONALE MULTISERVICES",
    model: str = "gemini-3.5-flash-lite",
    apply_db: bool = False,
    cache_dir: Path = Path("data/jal_learning/cache"),
    out_path: Path = Path("data/jal_learning/clustered_backfill_report.json"),
) -> Dict[str, Any]:
    batch_size = max(2, min(batch_size, 5))
    reg = JalRuleRegistry(base_dir=Path("data/jal_learning"))
    # Also include promoted rules from cluster_pilot if present (e.g. srm_infructueux_cluster)
    cp_rules_path = Path("data/jal_learning/cluster_pilot/rules_registry.json")
    all_rules = list(reg.rules)
    if cp_rules_path.exists():
        cp_reg = JalRuleRegistry(base_dir=cp_rules_path.parent)
        known_ids = {r.rule_id for r in all_rules}
        for cr in cp_reg.rules:
            if cr.status == "promoted" and cr.rule_id not in known_ids:
                all_rules.append(cr)

    rows = await _select_backlog(limit=limit, buyer_filter=buyer_filter)
    print(f"[select] {len(rows)} backlog AO rows selected (buyer_filter={buyer_filter!r}, apply={apply_db}, batch_size={batch_size})")
    if not rows:
        return {"selected": 0, "apply_db": apply_db}

    fetched = await _fetch_and_cache_batch(rows, cache_dir)

    stats: Dict[str, Any] = {
        "apply_db": apply_db,
        "buyer_filter": buyer_filter,
        "batch_size": batch_size,
        "model": model,
        "selected": len(fetched),
        "no_pdf": 0,
        "tier1_jal_v3_passes": 0,
        "tier1_rule_passes": 0,
        "tier2_items_sent": 0,
        "tier2_llm_calls": 0,
        "tier2_verified": 0,
        "tier3_vision_retries": 0,
        "tier3_vision_verified": 0,
        "still_unresolved": 0,
        "outcomes": {"attribue": 0, "infructueux": 0, "annule": 0, "other": 0},
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
        "db_updated_winners": 0,
        "db_updated_amounts": 0,
    }

    resolved: List[Dict[str, Any]] = []
    misses_by_family: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    # --- Tier 1: jal_v3 + promoted rules ($0) ---
    for it in fetched:
        if not it.get("has_pdf"):
            stats["no_pdf"] += 1
            resolved.append({**it, "final_source": "jal_no_pdf", "final_outcome": "no_pdf", "final_winner": None, "final_amount": None, "final_tax": "unknown"})
            continue
        txt = it.get("ocr_text") or ""
        det_res, det_ok, _ = extract_deterministic(txt, all_rules, include_candidates=False)
        if det_ok:
            src_k = det_res.get("extraction_source") or "jal_v3"
            if src_k == "learned_rule":
                stats["tier1_rule_passes"] += 1
                f_src = "jal_rule"
            else:
                stats["tier1_jal_v3_passes"] += 1
                f_src = "jal_ocr"
            if det_res.get("infructueux_detected") and not det_res.get("winner_name"):
                stats["outcomes"]["infructueux"] += 1
                resolved.append({**it, "final_source": f_src, "final_outcome": "infructueux", "final_winner": None, "final_amount": None, "final_tax": "unknown"})
            else:
                stats["outcomes"]["attribue"] += 1
                amt = det_res.get("awarded_amount_mad") or det_res.get("awarded_amount_ht_mad")
                tax = "ht" if (det_res.get("awarded_amount_ht_mad") and not det_res.get("awarded_amount_mad")) else (det_res.get("tax_basis") or "unknown")
                resolved.append({**it, "final_source": f_src, "final_outcome": "attribue", "final_winner": det_res.get("winner_name"), "final_amount": amt, "final_tax": tax})
        else:
            misses_by_family[it["buyer_family"]].append(it)

    # --- Tier 2: Buyer-clustered multi-PDF batching (3–5 OCR texts per Gemini call) ---
    anchor_failures: List[Dict[str, Any]] = []
    for fam, fam_items in misses_by_family.items():
        for start in range(0, len(fam_items), batch_size):
            chunk = fam_items[start : start + batch_size]
            stats["tier2_items_sent"] += len(chunk)
            stats["tier2_llm_calls"] += 1
            try:
                batch_res = await ask_jal_batch_extractor(buyer_family=fam, items=chunk, model=model)
                stats["tokens_in"] += batch_res["input_tokens"]
                stats["tokens_out"] += batch_res["output_tokens"]
                stats["cost_usd"] = round(stats["cost_usd"] + batch_res["cost_usd"], 6)
                ext_map: Dict[int, JalExtraction] = batch_res["extractions"]
            except Exception as exc:
                print(f"[tier2] batch error ({fam}, n={len(chunk)}): {exc}")
                anchor_failures.extend(chunk)
                continue

            for it in chunk:
                tid = it["tender_id"]
                ext = ext_map.get(tid)
                if ext is None or ext.outcome not in ("attribue", "infructueux", "annule"):
                    anchor_failures.append(it)
                    continue
                ok_anc, reasons = check_evidence_anchor(it.get("ocr_text") or "", ext)
                if not ok_anc:
                    anchor_failures.append({**it, "anchor_reasons": reasons})
                    continue
                stats["tier2_verified"] += 1
                stats["outcomes"][ext.outcome] += 1
                resolved.append({
                    **it,
                    "final_source": "jal_llm_text",
                    "final_outcome": ext.outcome,
                    "final_winner": " / ".join(ext.winner_names)[:255] if ext.winner_names else None,
                    "final_amount": ext.amount_mad,
                    "final_tax": ext.tax_basis,
                })

    # --- Tier 3: PDF-vision retry ONLY for anchor failures / illegible OCR ---
    for it in anchor_failures:
        pdf_p = Path(it["pdf_path"]) if it.get("pdf_path") else None
        if not pdf_p or not pdf_p.exists() or pdf_p.stat().st_size > 2_500_000:
            stats["still_unresolved"] += 1
            stats["outcomes"]["other"] += 1
            resolved.append({**it, "final_source": "jal_unparsed", "final_outcome": "unresolved", "final_winner": None, "final_amount": None, "final_tax": "unknown"})
            continue
        stats["tier3_vision_retries"] += 1
        try:
            v_res = await ask_jal_teacher(
                tender_id=it["tender_id"],
                reference=it["reference"],
                ocr_text=it.get("ocr_text") or "",
                pdf_bytes=pdf_p.read_bytes(),
                model=model,
                allow_vision_fallback=True,
                force_vision=True,
                feedback_hint=f"Read directly from PDF image (previous check failed: {it.get('anchor_reasons')}).",
            )
            stats["tokens_in"] += v_res["input_tokens"]
            stats["tokens_out"] += v_res["output_tokens"]
            stats["cost_usd"] = round(stats["cost_usd"] + v_res["cost_usd"], 6)
            ext = v_res["extraction"]
            if ext.outcome in ("attribue", "infructueux", "annule"):
                stats["tier3_vision_verified"] += 1
                stats["outcomes"][ext.outcome] += 1
                resolved.append({
                    **it,
                    "final_source": "jal_llm_vision",
                    "final_outcome": ext.outcome,
                    "final_winner": " / ".join(ext.winner_names)[:255] if ext.winner_names else None,
                    "final_amount": ext.amount_mad,
                    "final_tax": ext.tax_basis,
                })
            else:
                stats["still_unresolved"] += 1
                stats["outcomes"]["other"] += 1
                resolved.append({**it, "final_source": "jal_unparsed", "final_outcome": ext.outcome, "final_winner": None, "final_amount": None, "final_tax": "unknown"})
        except Exception as exc:
            print(f"[tier3] vision error tid={it['tender_id']}: {exc}")
            stats["still_unresolved"] += 1
            stats["outcomes"]["other"] += 1
            resolved.append({**it, "final_source": "jal_unparsed", "final_outcome": "error", "final_winner": None, "final_amount": None, "final_tax": "unknown"})

    # Optional DB apply (STRICTLY off in --dry-run mode)
    if apply_db:
        any_update = False
        async with async_session_factory() as s_upd:
            for item in resolved:
                aw_row = (await s_upd.execute(select(Award).where(Award.id == item["award_id"]))).scalar_one_or_none()
                if not aw_row:
                    continue
                changed = False
                if item["final_outcome"] == "attribue":
                    fw = (item.get("final_winner") or "").strip()
                    if fw and (aw_row.winner_name or "").strip() in ("", "—", "Attribué (Voir Avis AO)"):
                        aw_row.winner_name = fw
                        stats["db_updated_winners"] += 1
                        changed = True
                    fa = item.get("final_amount")
                    ft = (item.get("final_tax") or "unknown").lower()
                    if fa and float(fa) > 0 and float(aw_row.amount_ttc or 0) <= 0:
                        if ft == "ht":
                            aw_row.tax_basis = "ht"
                            det_row = (await s_upd.execute(select(AoDetail).where(AoDetail.tender_id == item["tender_id"]))).scalar_one_or_none()
                            if det_row is not None:
                                meta = dict(det_row.ao_type_meta or {}) if isinstance(det_row.ao_type_meta, dict) else {}
                                meta["jal_amount_ht_mad"] = round(float(fa), 2)
                                det_row.ao_type_meta = meta
                        else:
                            aw_row.amount_ttc = Decimal(str(round(float(fa), 2)))
                            aw_row.amount_status = "published"
                            aw_row.tax_basis = ft if ft in ("ttc", "unknown") else "unknown"
                            stats["db_updated_amounts"] += 1
                        changed = True
                    if changed:
                        aw_row.extraction_method = item["final_source"]
                        aw_row.verification_status = "verified_source"
                        any_update = True
                elif item["final_outcome"] == "infructueux":
                    aw_row.extraction_method = "jal_infructueux"
                    aw_row.verification_status = "verified_source"
                    any_update = True
                elif item["final_source"] == "jal_no_pdf":
                    aw_row.extraction_method = "jal_no_pdf"
                    any_update = True
            await s_upd.commit()
        if any_update:
            from src.core.redis_bus import invalidate_radar_caches
            await invalidate_radar_caches()

    total_resolved_ok = stats["tier1_jal_v3_passes"] + stats["tier1_rule_passes"] + stats["tier2_verified"] + stats["tier3_vision_verified"]
    stats["total_resolved_verified"] = total_resolved_ok
    stats["resolved_pct"] = round(100.0 * total_resolved_ok / max(1, stats["selected"]), 1)
    stats["cost_per_ao_usd"] = round(stats["cost_usd"] / max(1, stats["selected"]), 6)
    stats["cost_per_resolved_usd"] = round(stats["cost_usd"] / max(1, total_resolved_ok), 6)
    stats["projected_15989_cost_usd"] = round(stats["cost_per_ao_usd"] * 15989, 2)
    stats["batch_call_reduction_pct"] = round(
        100.0 * (1.0 - stats["tier2_llm_calls"] / max(1, stats["tier2_items_sent"])), 1
    ) if stats["tier2_items_sent"] else 0.0
    stats["samples"] = [
        {
            "tid": r["tender_id"],
            "ref": r["reference"],
            "src": r["final_source"],
            "outcome": r["final_outcome"],
            "winner": r["final_winner"],
            "amount": r["final_amount"],
            "tax": r["final_tax"],
        }
        for r in resolved[:18]
    ]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Buyer-clustered multi-PDF AO JAL backfill (dry-run by default)")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--buyer-filter", default="SOCIETE REGIONALE MULTISERVICES")
    parser.add_argument("--model", default="gemini-3.5-flash-lite")
    parser.add_argument("--apply", action="store_true", help="Actually write verified results to PostgreSQL (default: dry-run)")
    args = parser.parse_args()

    stats = asyncio.run(run_clustered_backfill(
        limit=args.limit,
        batch_size=args.batch_size,
        buyer_filter=(args.buyer_filter or None),
        model=args.model,
        apply_db=args.apply,
    ))
    print("\n=== CLUSTERED BACKFILL REPORT ===")
    print(json.dumps({k: v for k, v in stats.items() if k != "samples"}, indent=2, ensure_ascii=False))
    print("\n=== SAMPLE RESULTS (first 18) ===")
    for s in stats.get("samples", []):
        print(json.dumps(s, ensure_ascii=False))


if __name__ == "__main__":
    main()
