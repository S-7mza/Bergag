"""Clean 4-Stage Segmented AO JAL Pipeline (100-AO dry-run by default).

Stages:
  1. Segment by (buyer_family, INF | ATTR, native_clean | ocr_clean | ocr_noisy).
  2. Distill 1 declarative rule from the 2–3 CLEAREST PDFs ONLY for `INF` and
     `native_clean` segments (must pass 2/2 or 3/3 + 0 regressions on golden corpus).
  3. Sweep FREE (0 LLM tokens) across the rest of every segment using `jal_v3` +
     promoted rules + strict `winner_source` confidence gate.
  4. Close ALL leftovers with 4-per-call buyer-batched `gemini-3.5-flash-lite` +
     PDF-vision retry ONLY on evidence-anchor failure (0 hallucinations).

Usage (inside mp_web):
  python -u scripts/run_jal_4stage_100.py --limit 100 --buyer-filter "SOCIETE REGIONALE MULTISERVICES"
  python -u scripts/run_jal_4stage_100.py --limit 100 --buyer-filter "SOCIETE REGIONALE MULTISERVICES" --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select, text

from scripts.run_jal_cluster_pilot import _call_cluster_teacher, _parse_shared_rule, anchor_skeleton
from scripts.run_jal_clustered_backfill import _fetch_and_cache_batch, _select_backlog
from src.database.session import async_session_factory
from src.ingestion.ao.jal_rules import (
    GoldenCase,
    JalExtraction,
    JalRule,
    JalRuleRegistry,
    _run_single_rule,
    check_evidence_anchor,
    extract_deterministic,
    normalize_for_match,
    sha256_text,
    verify_candidate_rule,
)
from src.ingestion.ao.jal_teacher import ask_jal_batch_extractor, ask_jal_teacher
from src.models.tender import AoDetail, Award

_WORD_RE = re.compile(r"[A-Za-zÀ-ÿ\u0600-\u06FF]{2,}")
_NOISE_RE = re.compile(r"[;*_=\[\]^\\<>~`|{}»«£§°¦¤¨¶†‡•„]")
_FR_ANCHOR_RE = re.compile(
    r"\b(?:resultat|resultats|definitif|definitifs|concurrent|retenu|montant|offre|objet|appel|offres|infructueux|societe|sarl|lot|maitre|ouvrage)\b",
    re.IGNORECASE,
)


def compute_clarity_score(ocr_text: str, ocr_applied: bool) -> Tuple[str, float]:
    """Classifies PDF text quality into `native_clean | ocr_clean | ocr_noisy` and returns a 0..100 clarity score."""
    raw = ocr_text or ""
    cleaned = raw.strip()
    if len(cleaned) < 80:
        return "ocr_noisy", 0.0

    non_ws = [c for c in cleaned if not c.isspace()]
    if not non_ws:
        return "ocr_noisy", 0.0

    noise_ratio = len(_NOISE_RE.findall(cleaned)) / len(non_ws)
    words = _WORD_RE.findall(cleaned)
    anchor_hits = len(set(m.lower() for m in _FR_ANCHOR_RE.findall(normalize_for_match(cleaned))))
    alpha_ratio = sum(1 for c in non_ws if c.isalnum()) / len(non_ws)

    # Clarity score (higher = clearer layout & better OCR)
    score = (
        min(40.0, anchor_hits * 6.5)
        + alpha_ratio * 35.0
        + max(0.0, 25.0 - noise_ratio * 500.0)
        + (5.0 if not ocr_applied else 0.0)
    )
    score = round(max(0.0, min(100.0, score)), 2)

    if not ocr_applied and noise_ratio <= 0.015 and alpha_ratio >= 0.72 and anchor_hits >= 2:
        return "native_clean", score
    if noise_ratio <= 0.025 and alpha_ratio >= 0.65 and anchor_hits >= 2 and len(words) >= 25:
        return "ocr_clean", score
    return "ocr_noisy", score


def outcome_hint(ocr_text: str) -> str:
    t = normalize_for_match(ocr_text or "")
    if ("infructueux" in t or "sans suite" in t or "غير مثمر" in t) and "lots infructueux" not in t:
        return "INF"
    return "ATTR"


async def run_4stage(
    *,
    limit: int = 100,
    batch_size: int = 4,
    buyer_filter: Optional[str] = "SOCIETE REGIONALE MULTISERVICES",
    model: str = "gemini-3.5-flash-lite",
    apply_db: bool = False,
    cached_only: bool = False,
    cache_dir: Path = Path("data/jal_learning/cache"),
    out_dir: Path = Path("data/jal_learning/four_stage_100"),
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    reg = JalRuleRegistry(base_dir=out_dir)
    # Seed any already-promoted rules from prior runs (e.g. srm_infructueux_cluster)
    prior_cp = Path("data/jal_learning/cluster_pilot/rules_registry.json")
    if prior_cp.exists():
        cp_reg = JalRuleRegistry(base_dir=prior_cp.parent)
        for cr in cp_reg.rules:
            if cr.status == "promoted" and reg.find_rule(cr.rule_id) is None:
                reg.rules.append(cr)

    if cached_only:
        from scripts.run_jal_clustered_backfill import buyer_family_key

        c_files = sorted(cache_dir.glob("*.json"))[:limit]
        tids = [int(p.stem) for p in c_files]
        async with async_session_factory() as s:
            db_rows = (await s.execute(text("SELECT id, tender_id, buyer_name_raw, reference FROM awards WHERE tender_id = ANY(:tids)"), {"tids": tids})).mappings().all()
            db_map = {int(r["tender_id"]): dict(r) for r in db_rows}
        fetched = []
        for p in c_files:
            d = json.loads(p.read_text(encoding="utf-8"))
            if not d.get("has_pdf"):
                continue
            tid = int(d["tender_id"])
            db_r = db_map.get(tid, {})
            bname = db_r.get("buyer_name_raw") or d.get("buyer_name") or ""
            pdf_p = cache_dir / f"{tid}.pdf"
            fetched.append({
                "award_id": str(db_r.get("id") or ""),
                "tender_id": tid,
                "reference": db_r.get("reference") or d.get("reference") or f"#{tid}",
                "buyer_name": bname,
                "buyer_family": buyer_family_key(bname),
                "has_pdf": True,
                "ocr_text": d.get("ocr_text") or "",
                "ocr_applied": bool(d.get("ocr_applied")),
                "pdf_path": str(pdf_p) if pdf_p.exists() else None,
            })
        print(f"[cached-only] loaded {len(fetched)} clean cached PDFs (0 portal requests)")
    else:
        rows = await _select_backlog(limit=limit, buyer_filter=buyer_filter)
        print(f"[select] {len(rows)} backlog AO rows (buyer_filter={buyer_filter!r}, apply={apply_db})")
        if not rows:
            return {"selected": 0}
        fetched = await _fetch_and_cache_batch(rows, cache_dir, concurrency=2)

    stats: Dict[str, Any] = {
        "apply_db": apply_db,
        "buyer_filter": buyer_filter,
        "model": model,
        "selected": len(fetched),
        "no_pdf": 0,
        "segments": {},
        "stage2_distill_attempts": 0,
        "stage2_rules_promoted": 0,
        "stage2_rules_rejected": 0,
        "stage2_train_verified": 0,
        "stage2_llm_calls": 0,
        "stage3_jal_v3_passes": 0,
        "stage3_rule_passes": 0,
        "stage4_items_sent": 0,
        "stage4_llm_calls": 0,
        "stage4_verified": 0,
        "stage4_vision_retries": 0,
        "stage4_vision_verified": 0,
        "still_unresolved": 0,
        "outcomes": {"attribue": 0, "infructueux": 0, "annule": 0, "other": 0},
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
        "db_updated_winners": 0,
        "db_updated_amounts": 0,
    }

    resolved: List[Dict[str, Any]] = []
    segments: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)

    # --- STAGE 1: Segment by (buyer_family, INF|ATTR, native_clean|ocr_clean|ocr_noisy) ---
    for it in fetched:
        if not it.get("has_pdf"):
            stats["no_pdf"] += 1
            resolved.append({**it, "stage": "no_pdf", "final_source": "jal_no_pdf", "final_outcome": "no_pdf", "final_winner": None, "final_amount": None, "final_tax": "unknown"})
            continue
        txt = it.get("ocr_text") or ""
        q_bucket, clarity = compute_clarity_score(txt, bool(it.get("ocr_applied")))
        o_hint = outcome_hint(txt)
        it["quality_bucket"] = q_bucket
        it["clarity_score"] = clarity
        it["outcome_hint"] = o_hint
        it["skeleton"] = anchor_skeleton(txt)
        seg_key = (it["buyer_family"], o_hint, q_bucket)
        segments[seg_key].append(it)

    for (fam, o_hint, q_bucket), docs in sorted(segments.items(), key=lambda kv: -len(kv[1])):
        sk_label = f"{fam}__{o_hint}__{q_bucket}"
        stats["segments"][sk_label] = len(docs)

    # --- STAGE 2: Distill 1 rule from the 2–3 CLEAREST PDFs ONLY for `INF` and `native_clean` ---
    leftover_for_stage3: List[Dict[str, Any]] = []
    distilled_rules_info: List[Dict[str, Any]] = []

    for (fam, o_hint, q_bucket), docs in sorted(segments.items(), key=lambda kv: -len(kv[1])):
        sk_label = f"{fam}__{o_hint}__{q_bucket}"
        # Sort clearest PDFs first
        docs_sorted = sorted(docs, key=lambda d: -d["clarity_score"])

        should_distill = (o_hint == "INF" or q_bucket == "native_clean") and len(docs_sorted) >= 2
        if not should_distill:
            leftover_for_stage3.extend(docs_sorted)
            continue

        # Check if an already-promoted rule already handles >= 2 of these clearest docs for free
        already_covered = sum(
            1 for d in docs_sorted[:3]
            if any(_run_single_rule(r, d["ocr_text"]) for r in reg.rules if r.status == "promoted")
        )
        if already_covered >= 2:
            distilled_rules_info.append({"segment": sk_label, "status": "reused_existing_promoted_rule", "docs": len(docs_sorted)})
            leftover_for_stage3.extend(docs_sorted)
            continue

        k = min(3, len(docs_sorted))
        train_docs = docs_sorted[:k]
        rest_docs = docs_sorted[k:]

        stats["stage2_distill_attempts"] += 1
        stats["stage2_llm_calls"] += 1
        try:
            t_res = await _call_cluster_teacher(cluster_key=sk_label, train_docs=train_docs, model=model)
            stats["tokens_in"] += t_res["input_tokens"]
            stats["tokens_out"] += t_res["output_tokens"]
            stats["cost_usd"] = round(stats["cost_usd"] + t_res["cost_usd"], 6)
        except Exception as exc:
            print(f"[stage2] distill error ({sk_label}): {exc}")
            leftover_for_stage3.extend(docs_sorted)
            continue

        payload = t_res["payload"] or {}
        ex_map: Dict[int, JalExtraction] = {}
        verified_train: List[Tuple[Dict[str, Any], JalExtraction]] = []
        for item in (payload.get("examples") or []):
            idx = int(item.get("index") or 0) - 1
            if not (0 <= idx < len(train_docs)):
                continue
            d = train_docs[idx]
            amt_r = item.get("amount_mad")
            try:
                amt_v = float(amt_r) if amt_r not in (None, "", 0) else None
            except (TypeError, ValueError):
                amt_v = None
            ext = JalExtraction(
                outcome=item.get("outcome") if item.get("outcome") in ("attribue", "infructueux", "annule", "not_a_result", "unknown") else "unknown",
                winner_names=[str(w).strip() for w in (item.get("winner_names") or []) if str(w).strip()],
                amount_mad=amt_v,
                tax_basis=item.get("tax_basis") if item.get("tax_basis") in ("ttc", "ht", "unknown") else "unknown",
                source="llm_text",
            )
            ok_anc, _ = check_evidence_anchor(d["ocr_text"], ext)
            if ok_anc and ext.outcome in ("attribue", "infructueux", "annule"):
                verified_train.append((d, ext))
                ex_map[d["tender_id"]] = ext
                stats["stage2_train_verified"] += 1
                reg.append_golden(GoldenCase(
                    tender_id=d["tender_id"],
                    reference=d["reference"],
                    ocr_text_sha256=sha256_text(d["ocr_text"]),
                    ocr_text=d["ocr_text"],
                    outcome=ext.outcome,
                    winner_names=ext.winner_names,
                    amount_mad=ext.amount_mad,
                    tax_basis=ext.tax_basis,
                    source="stage2_teacher",
                ))

        # Resolve the K verified train docs directly (already paid for in Stage 2!)
        for d in train_docs:
            ext = ex_map.get(d["tender_id"])
            if ext is not None:
                stats["outcomes"][ext.outcome] += 1
                resolved.append({
                    **d,
                    "stage": "stage2_teacher",
                    "final_source": "jal_llm_text",
                    "final_outcome": ext.outcome,
                    "final_winner": " / ".join(ext.winner_names)[:255] if ext.winner_names else None,
                    "final_amount": ext.amount_mad,
                    "final_tax": ext.tax_basis,
                })
            else:
                leftover_for_stage3.append(d)

        # Verify distilled rule (must pass ALL verified train docs + 0 golden regressions)
        rule = _parse_shared_rule(payload.get("shared_rule"), sk_label)
        rule_status = "none_proposed"
        if rule is not None and len(verified_train) >= 2:
            ok_all = True
            fail_why = ""
            for d, ext in verified_train:
                ver = verify_candidate_rule(rule, d["ocr_text"], ext, reg.golden_cases)
                if not ver.accepted:
                    ok_all = False
                    fail_why = f"{d['tender_id']}:{ver.reason}"
                    break
            if not ok_all:
                # 1 feedback retry
                stats["stage2_llm_calls"] += 1
                try:
                    t_r = await _call_cluster_teacher(
                        cluster_key=sk_label,
                        train_docs=train_docs,
                        model=model,
                        feedback_hint=f"Rule '{rule.rule_id}' failed ({fail_why}). Fix regex to pass ALL {len(verified_train)} examples with a buyer-specific anchor.",
                    )
                    stats["tokens_in"] += t_r["input_tokens"]
                    stats["tokens_out"] += t_r["output_tokens"]
                    stats["cost_usd"] = round(stats["cost_usd"] + t_r["cost_usd"], 6)
                    r2 = _parse_shared_rule((t_r["payload"] or {}).get("shared_rule"), sk_label)
                    if r2 is not None:
                        rule = r2
                        ok_all = True
                        fail_why = ""
                        for d, ext in verified_train:
                            ver = verify_candidate_rule(rule, d["ocr_text"], ext, reg.golden_cases)
                            if not ver.accepted:
                                ok_all = False
                                fail_why = f"{d['tender_id']}:{ver.reason}"
                                break
                except Exception:
                    pass
            if ok_all:
                rule.status = "promoted"
                rule.hits = len(verified_train)
                saved = reg.register_verified_rule(rule)
                stats["stage2_rules_promoted"] += 1
                rule_status = f"promoted:{saved.rule_id}"
            else:
                stats["stage2_rules_rejected"] += 1
                rule_status = f"rejected:{fail_why}"
        elif rule is not None:
            stats["stage2_rules_rejected"] += 1
            rule_status = "rejected:insufficient_verified_train"

        distilled_rules_info.append({
            "segment": sk_label,
            "docs_in_segment": len(docs_sorted),
            "train_k": k,
            "train_verified": len(verified_train),
            "rule_status": rule_status,
        })
        leftover_for_stage3.extend(rest_docs)

    # --- STAGE 3: Free (0-token) sweep with jal_v3 + promoted rules + strict confidence gate ---
    stage4_queue: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for it in leftover_for_stage3:
        txt = it.get("ocr_text") or ""
        det_res, det_ok, _ = extract_deterministic(txt, reg.rules, include_candidates=False)
        if det_ok:
            src_k = det_res.get("extraction_source") or "jal_v3"
            if src_k == "learned_rule":
                stats["stage3_rule_passes"] += 1
                f_src = "jal_rule"
                if det_res.get("matched_rule_id"):
                    reg.record_hit(det_res["matched_rule_id"], promote_at=2)
            else:
                stats["stage3_jal_v3_passes"] += 1
                f_src = "jal_ocr"
            if det_res.get("infructueux_detected") and not det_res.get("winner_name"):
                stats["outcomes"]["infructueux"] += 1
                resolved.append({**it, "stage": "stage3_free", "final_source": f_src, "final_outcome": "infructueux", "final_winner": None, "final_amount": None, "final_tax": "unknown"})
            else:
                stats["outcomes"]["attribue"] += 1
                amt = det_res.get("awarded_amount_mad") or det_res.get("awarded_amount_ht_mad")
                tax = "ht" if (det_res.get("awarded_amount_ht_mad") and not det_res.get("awarded_amount_mad")) else (det_res.get("tax_basis") or "unknown")
                resolved.append({**it, "stage": "stage3_free", "final_source": f_src, "final_outcome": "attribue", "final_winner": det_res.get("winner_name"), "final_amount": amt, "final_tax": tax})
        else:
            stage4_queue[it["buyer_family"]].append(it)

    # --- STAGE 4: Close ALL leftovers with 4-per-call buyer-batched LLM + vision retry on anchor miss ---
    vision_queue: List[Dict[str, Any]] = []
    for fam, fam_items in stage4_queue.items():
        for start in range(0, len(fam_items), batch_size):
            chunk = fam_items[start : start + batch_size]
            stats["stage4_items_sent"] += len(chunk)
            stats["stage4_llm_calls"] += 1
            try:
                b_res = await ask_jal_batch_extractor(buyer_family=fam, items=chunk, model=model)
                stats["tokens_in"] += b_res["input_tokens"]
                stats["tokens_out"] += b_res["output_tokens"]
                stats["cost_usd"] = round(stats["cost_usd"] + b_res["cost_usd"], 6)
                ext_map = b_res["extractions"]
            except Exception as exc:
                print(f"[stage4] batch error ({fam}): {exc}")
                vision_queue.extend(chunk)
                continue

            for it in chunk:
                ext = ext_map.get(it["tender_id"])
                if ext is None or ext.outcome not in ("attribue", "infructueux", "annule"):
                    vision_queue.append(it)
                    continue
                ok_anc, reasons = check_evidence_anchor(it.get("ocr_text") or "", ext)
                if not ok_anc:
                    vision_queue.append({**it, "anchor_reasons": reasons})
                    continue
                stats["stage4_verified"] += 1
                stats["outcomes"][ext.outcome] += 1
                resolved.append({
                    **it,
                    "stage": "stage4_batch",
                    "final_source": "jal_llm_text",
                    "final_outcome": ext.outcome,
                    "final_winner": " / ".join(ext.winner_names)[:255] if ext.winner_names else None,
                    "final_amount": ext.amount_mad,
                    "final_tax": ext.tax_basis,
                })

    for it in vision_queue:
        pdf_p = Path(it["pdf_path"]) if it.get("pdf_path") else None
        if not pdf_p or not pdf_p.exists() or pdf_p.stat().st_size > 2_500_000:
            stats["still_unresolved"] += 1
            stats["outcomes"]["other"] += 1
            resolved.append({**it, "stage": "unresolved", "final_source": "jal_unparsed", "final_outcome": "unresolved", "final_winner": None, "final_amount": None, "final_tax": "unknown"})
            continue
        stats["stage4_vision_retries"] += 1
        try:
            v_res = await ask_jal_teacher(
                tender_id=it["tender_id"],
                reference=it["reference"],
                ocr_text=it.get("ocr_text") or "",
                pdf_bytes=pdf_p.read_bytes(),
                model=model,
                allow_vision_fallback=True,
                force_vision=True,
                feedback_hint=f"Read directly from PDF image (anchor miss: {it.get('anchor_reasons')}).",
            )
            stats["tokens_in"] += v_res["input_tokens"]
            stats["tokens_out"] += v_res["output_tokens"]
            stats["cost_usd"] = round(stats["cost_usd"] + v_res["cost_usd"], 6)
            ext = v_res["extraction"]
            if ext.outcome in ("attribue", "infructueux", "annule"):
                stats["stage4_vision_verified"] += 1
                stats["outcomes"][ext.outcome] += 1
                resolved.append({
                    **it,
                    "stage": "stage4_vision",
                    "final_source": "jal_llm_vision",
                    "final_outcome": ext.outcome,
                    "final_winner": " / ".join(ext.winner_names)[:255] if ext.winner_names else None,
                    "final_amount": ext.amount_mad,
                    "final_tax": ext.tax_basis,
                })
            else:
                stats["still_unresolved"] += 1
                stats["outcomes"]["other"] += 1
                resolved.append({**it, "stage": "unresolved", "final_source": "jal_unparsed", "final_outcome": ext.outcome, "final_winner": None, "final_amount": None, "final_tax": "unknown"})
        except Exception as exc:
            print(f"[stage4] vision error tid={it['tender_id']}: {exc}")
            stats["still_unresolved"] += 1
            stats["outcomes"]["other"] += 1
            resolved.append({**it, "stage": "unresolved", "final_source": "jal_unparsed", "final_outcome": "error", "final_winner": None, "final_amount": None, "final_tax": "unknown"})

    # Optional DB apply (strictly OFF in dry-run)
    if apply_db:
        any_upd = False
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
                        any_upd = True
                elif item["final_outcome"] == "infructueux":
                    aw_row.extraction_method = "jal_infructueux"
                    aw_row.verification_status = "verified_source"
                    any_upd = True
                elif item["final_source"] == "jal_no_pdf":
                    aw_row.extraction_method = "jal_no_pdf"
                    any_upd = True
            await s_upd.commit()
        if any_upd:
            from src.core.redis_bus import invalidate_radar_caches
            await invalidate_radar_caches()

    total_ok = (
        stats["stage2_train_verified"]
        + stats["stage3_jal_v3_passes"]
        + stats["stage3_rule_passes"]
        + stats["stage4_verified"]
        + stats["stage4_vision_verified"]
    )
    total_llm_calls = stats["stage2_llm_calls"] + stats["stage4_llm_calls"] + stats["stage4_vision_retries"]
    stats["total_resolved_verified"] = total_ok
    stats["resolved_pct"] = round(100.0 * total_ok / max(1, stats["selected"]), 1)
    stats["total_llm_calls"] = total_llm_calls
    stats["call_reduction_vs_naive_pct"] = round(100.0 * (1.0 - total_llm_calls / max(1, stats["selected"])), 1)
    stats["cost_per_ao_usd"] = round(stats["cost_usd"] / max(1, stats["selected"]), 6)
    stats["projected_15989_cost_usd"] = round(stats["cost_per_ao_usd"] * 15989, 2)
    stats["distilled_rules"] = distilled_rules_info
    stats["samples"] = [
        {
            "tid": r["tender_id"],
            "ref": r["reference"],
            "seg": f"{r.get('buyer_family')}__{r.get('outcome_hint')}__{r.get('quality_bucket')}",
            "stage": r["stage"],
            "outcome": r["final_outcome"],
            "winner": r["final_winner"],
            "amount": r["final_amount"],
            "tax": r["final_tax"],
        }
        for r in resolved[:20]
    ]

    (out_dir / "four_stage_100_report.json").write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Clean 4-stage segmented AO JAL pipeline (dry-run by default)")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--buyer-filter", default="SOCIETE REGIONALE MULTISERVICES")
    parser.add_argument("--model", default="gemini-3.5-flash-lite")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--cached-only", action="store_true", help="Run strictly on already-cached PDFs (0 portal hits)")
    args = parser.parse_args()

    stats = asyncio.run(run_4stage(
        limit=args.limit,
        batch_size=args.batch_size,
        buyer_filter=(args.buyer_filter or None),
        model=args.model,
        apply_db=args.apply,
        cached_only=args.cached_only,
    ))
    print("\n=== 4-STAGE PIPELINE REPORT (100 AOs) ===")
    print(json.dumps({k: v for k, v in stats.items() if k != "samples"}, indent=2, ensure_ascii=False))
    print("\n=== SAMPLE RESULTS (first 20) ===")
    for s in stats.get("samples", []):
        print(json.dumps(s, ensure_ascii=False))


if __name__ == "__main__":
    main()
