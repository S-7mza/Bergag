"""100-case stratified shadow-mode pilot for the self-improving AO JAL OCR framework.

Runs strictly read-only against PostgreSQL (NEVER mutates `awards`).
Fetches & caches PDF bytes + Tesseract OCR text under `data/jal_learning/cache/` once,
so re-runs execute offline in seconds with 0 portal requests.

Split:
  - 70 online-learning cases (OCR+rules -> LLM teacher on miss -> verify & register rule)
  - 30 frozen blind holdout cases (run OCR+learned rules ALONE, then grade vs LLM teacher)

Usage (inside mp_web where Postgres, Tesseract, PortalHttpClient, and google-genai live):
    python scripts/run_jal_learning_pilot.py --count 100
    python scripts/run_jal_learning_pilot.py --count 100 --offline-only
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import text

from src.database.session import async_session_factory
from src.ingestion.ao.jal_rules import (
    GoldenCase,
    JalExtraction,
    JalRuleRegistry,
    _results_agree,
    check_evidence_anchor,
    extract_deterministic,
    sha256_text,
    verify_candidate_rule,
)
from src.ingestion.ao.jal_teacher import ask_jal_teacher
from src.ingestion.ao.spider import extract_jal_pdf_links
from src.scraper.attachment_worker import AttachmentWorker
from src.scraper.client import PortalHttpClient


async def _sample_cases(total: int) -> List[Dict[str, Any]]:
    """Pulls a stratified sample from prod Postgres covering real AO buckets."""
    # Proportional strata for total=100 (scales smoothly for smaller debug runs)
    n_unparsed = max(1, round(total * 0.40))
    n_untouched = max(1, round(total * 0.35))
    n_multilot = max(1, round(total * 0.10))
    n_infructueux = max(1, round(total * 0.10))
    n_anchor = max(1, total - (n_unparsed + n_untouched + n_multilot + n_infructueux))

    async with async_session_factory() as s:
        queries = [
            ("jal_unparsed", n_unparsed, """
                SELECT a.tender_id, a.reference, a.winner_name, a.amount_ttc, ad.portal_detail_url, ad.lots_count, 'jal_unparsed' AS bucket
                FROM awards a JOIN ao_details ad ON ad.tender_id = a.tender_id
                WHERE a.compound_ref_key LIKE 'AO:%' AND a.status = 'Attribué' AND a.extraction_method = 'jal_unparsed'
                ORDER BY a.published_at DESC NULLS LAST LIMIT :lim
            """),
            ("untouched_2026", n_untouched, """
                SELECT a.tender_id, a.reference, a.winner_name, a.amount_ttc, ad.portal_detail_url, ad.lots_count, 'untouched_2026' AS bucket
                FROM awards a JOIN ao_details ad ON ad.tender_id = a.tender_id
                WHERE a.compound_ref_key LIKE 'AO:%' AND a.status = 'Attribué' AND a.extraction_method IS NULL
                  AND a.winner_name = 'Attribué (Voir Avis AO)'
                ORDER BY a.published_at DESC NULLS LAST LIMIT :lim
            """),
            ("multi_lot", n_multilot, """
                SELECT a.tender_id, a.reference, a.winner_name, a.amount_ttc, ad.portal_detail_url, ad.lots_count, 'multi_lot' AS bucket
                FROM awards a JOIN ao_details ad ON ad.tender_id = a.tender_id
                WHERE a.compound_ref_key LIKE 'AO:%' AND a.status = 'Attribué' AND ad.lots_count > 1
                ORDER BY a.published_at DESC NULLS LAST LIMIT :lim
            """),
            ("jal_infructueux", n_infructueux, """
                SELECT a.tender_id, a.reference, a.winner_name, a.amount_ttc, ad.portal_detail_url, ad.lots_count, 'jal_infructueux' AS bucket
                FROM awards a JOIN ao_details ad ON ad.tender_id = a.tender_id
                WHERE a.compound_ref_key LIKE 'AO:%' AND a.extraction_method = 'jal_infructueux'
                ORDER BY a.published_at DESC NULLS LAST LIMIT :lim
            """),
            ("verified_anchor", n_anchor, """
                SELECT a.tender_id, a.reference, a.winner_name, a.amount_ttc, ad.portal_detail_url, ad.lots_count, 'verified_anchor' AS bucket
                FROM awards a JOIN ao_details ad ON ad.tender_id = a.tender_id
                WHERE a.compound_ref_key LIKE 'AO:%' AND a.extraction_method = 'jal_ocr' AND a.amount_ttc > 0
                  AND a.winner_name <> 'Attribué (Voir Avis AO)' AND POSITION(' / ' IN a.winner_name) = 0
                ORDER BY a.published_at DESC NULLS LAST LIMIT :lim
            """),
        ]
        seen: set[int] = set()
        cases: List[Dict[str, Any]] = []
        for _, lim, sql in queries:
            rows = (await s.execute(text(sql), {"lim": lim})).mappings().all()
            for r in rows:
                tid = int(r["tender_id"])
                if tid in seen:
                    continue
                seen.add(tid)
                cases.append({
                    "tender_id": tid,
                    "reference": r["reference"] or f"#{tid}",
                    "portal_detail_url": r["portal_detail_url"],
                    "bucket": r["bucket"],
                    "lots_count": int(r["lots_count"] or 0),
                    "db_winner": r["winner_name"],
                    "db_amount": float(r["amount_ttc"] or 0.0),
                })
    return cases[:total]


async def _fetch_and_cache(
    cases: List[Dict[str, Any]],
    cache_dir: Path,
    *,
    offline_only: bool = False,
) -> List[Dict[str, Any]]:
    """Downloads & OCRs each PDF once into local cache; reuses cached OCR text on subsequent runs."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    ready: List[Dict[str, Any]] = []
    client: Optional[PortalHttpClient] = None
    worker = AttachmentWorker()
    hc = None

    try:
        for i, c in enumerate(cases, 1):
            tid = c["tender_id"]
            meta_p = cache_dir / f"{tid}.json"
            pdf_p = cache_dir / f"{tid}.pdf"
            if meta_p.exists():
                cached = json.loads(meta_p.read_text(encoding="utf-8"))
                cached["pdf_path"] = str(pdf_p) if pdf_p.exists() else None
                ready.append(cached)
                continue
            if offline_only:
                continue

            if client is None:
                client = PortalHttpClient()
                hc = await client._get_client()

            entry = {**c, "has_pdf": False, "ocr_text": "", "ocr_applied": False, "pdf_url": None, "error": None}
            try:
                html = await client.get(c["portal_detail_url"])
                links = extract_jal_pdf_links(html, base_url=client.base_url)
                if links:
                    entry["pdf_url"] = links[0]
                    rj = await hc.get(links[0], timeout=30.0)
                    if rj.status_code == 200 and rj.content[:4] == b"%PDF":
                        entry["has_pdf"] = True
                        pdf_p.write_bytes(rj.content)
                        ef = await asyncio.to_thread(worker._extract_pdf, rj.content, f"pilot_{tid}.pdf")
                        entry["ocr_text"] = ef.text or ""
                        entry["ocr_applied"] = bool(getattr(ef, "ocr_applied", False))
            except Exception as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"

            meta_p.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
            entry["pdf_path"] = str(pdf_p) if pdf_p.exists() else None
            ready.append(entry)
            if i % 10 == 0 or i == len(cases):
                print(f"[fetch+ocr] {i}/{len(cases)} cached (last={tid}, pdf={entry['has_pdf']}, chars={len(entry['ocr_text'])})")
            await asyncio.sleep(0.8)
    finally:
        if client is not None:
            await client.close()
    return ready


async def run_pilot(
    *,
    count: int = 100,
    base_dir: Path = Path("data/jal_learning"),
    model: str = "gemini-3.5-flash-lite",
    allow_vision: bool = True,
    offline_only: bool = False,
    reset_state: bool = True,
) -> Dict[str, Any]:
    cache_dir = base_dir / "cache"
    if reset_state:
        for fn in ("rules_registry.json", "golden_corpus.jsonl", "learning_ledger.jsonl"):
            p = base_dir / fn
            if p.exists():
                p.unlink()

    reg = JalRuleRegistry(base_dir=base_dir)

    manifest_path = base_dir / "pilot_manifest.json"
    if offline_only and manifest_path.exists():
        cases = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        cases = await _sample_cases(count)
        base_dir.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(cases, indent=2, ensure_ascii=False), encoding="utf-8")

    # Fetch + OCR once into local cache
    fetched = await _fetch_and_cache(cases, cache_dir, offline_only=offline_only)
    pdf_cases = [c for c in fetched if c.get("has_pdf")]
    no_pdf_count = len(fetched) - len(pdf_cases)

    # Seed verified anchors into golden_corpus first, then deterministic shuffle split 70/30
    rng = random.Random(42)
    anchors = [c for c in pdf_cases if c["bucket"] == "verified_anchor"]
    others = [c for c in pdf_cases if c["bucket"] != "verified_anchor"]
    rng.shuffle(others)

    for ac in anchors:
        if ac["db_winner"] and ac["db_amount"] > 0 and ac["ocr_text"]:
            reg.append_golden(GoldenCase(
                tender_id=ac["tender_id"],
                reference=ac["reference"],
                ocr_text_sha256=sha256_text(ac["ocr_text"]),
                ocr_text=ac["ocr_text"],
                outcome="attribue",
                winner_names=[ac["db_winner"]],
                amount_mad=ac["db_amount"],
                source="seed_anchor",
            ))

    split_idx = max(1, int(round(len(others) * 0.70)))
    train_cases = others[:split_idx]
    holdout_cases = others[split_idx:]

    stats: Dict[str, Any] = {
        "total_sampled": len(fetched),
        "no_pdf_count": no_pdf_count,
        "with_pdf_count": len(pdf_cases),
        "seed_anchors": len(anchors),
        "train_count": len(train_cases),
        "holdout_count": len(holdout_cases),
        "model": model,
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
        "llm_calls_train": 0,
        "jal_v3_passes_train": 0,
        "learned_rule_passes_train": 0,
        "rules_proposed": 0,
        "rules_accepted": 0,
        "rules_rejected": 0,
        "rules_rejected_reasons": {},
        "evidence_anchor_failures": 0,
        "failure_stages": {},
        "train_windows": [],
        "holdout_eval": {},
        "vision_calls": 0,
    }

    # --- Stage A: Online Learning Pass (70 train cases) ---
    window_size = 14
    cur_win = {"start": 1, "end": 0, "total": 0, "llm_calls": 0, "learned_hits": 0, "jal_v3_hits": 0}
    for idx, c in enumerate(train_cases, 1):
        tid = c["tender_id"]
        txt = c.get("ocr_text") or ""
        pdf_bytes = Path(c["pdf_path"]).read_bytes() if (c.get("pdf_path") and Path(c["pdf_path"]).exists()) else None
        res, confident, reasons = extract_deterministic(txt, reg.rules, include_candidates=True)
        cur_win["total"] += 1
        cur_win["end"] = idx

        if confident:
            src = res.get("extraction_source") or "jal_v3"
            if src == "learned_rule":
                stats["learned_rule_passes_train"] += 1
                cur_win["learned_hits"] += 1
                if res.get("matched_rule_id"):
                    reg.record_hit(res["matched_rule_id"], promote_at=2)
            else:
                stats["jal_v3_passes_train"] += 1
                cur_win["jal_v3_hits"] += 1
            reg.append_ledger({"phase": "train", "idx": idx, "tender_id": tid, "event": f"{src}_pass", "rule_id": res.get("matched_rule_id")})
        else:
            stats["llm_calls_train"] += 1
            cur_win["llm_calls"] += 1
            try:
                teach = await ask_jal_teacher(
                    tender_id=tid,
                    reference=c["reference"],
                    ocr_text=txt,
                    pdf_bytes=pdf_bytes,
                    model=model,
                    allow_vision_fallback=allow_vision,
                )
            except Exception as exc:
                reg.append_ledger({"phase": "train", "idx": idx, "tender_id": tid, "event": "llm_error", "error": str(exc)[:200]})
                continue

            ext: JalExtraction = teach["extraction"]
            rule_prop = teach["rule_proposal"]
            stats["tokens_in"] += teach["input_tokens"]
            stats["tokens_out"] += teach["output_tokens"]
            stats["cost_usd"] = round(stats["cost_usd"] + teach["cost_usd"], 6)
            if teach["mode"] == "vision":
                stats["vision_calls"] += 1
            fs = ext.failure_stage or "other"
            stats["failure_stages"][fs] = stats["failure_stages"].get(fs, 0) + 1

            # Verify evidence anchor for text-mode extractions (anti-hallucination!)
            anchor_ok = True
            anchor_reasons: List[str] = []
            if teach["mode"] == "text" and ext.outcome in ("attribue", "infructueux", "annule"):
                anchor_ok, anchor_reasons = check_evidence_anchor(txt, ext)

            # Upgrade #3: If text-mode teacher couldn't anchor (e.g. infructueux without keyword or garbled scan), retry in PDF-vision mode!
            if not anchor_ok and allow_vision and pdf_bytes and len(pdf_bytes) <= 2_500_000:
                try:
                    teach_v = await ask_jal_teacher(
                        tender_id=tid,
                        reference=c["reference"],
                        ocr_text=txt,
                        pdf_bytes=pdf_bytes,
                        model=model,
                        allow_vision_fallback=True,
                        force_vision=True,
                        feedback_hint=f"Text OCR failed anchor check ({','.join(anchor_reasons)}); read directly from the PDF image.",
                    )
                    stats["tokens_in"] += teach_v["input_tokens"]
                    stats["tokens_out"] += teach_v["output_tokens"]
                    stats["cost_usd"] = round(stats["cost_usd"] + teach_v["cost_usd"], 6)
                    stats["vision_calls"] += 1
                    teach = teach_v
                    ext = teach_v["extraction"]
                    rule_prop = teach_v["rule_proposal"]
                    anchor_ok = ext.outcome in ("attribue", "infructueux", "annule")
                    reg.append_ledger({
                        "phase": "train", "idx": idx, "tender_id": tid,
                        "event": "vision_retry", "prev_reasons": anchor_reasons,
                        "outcome": ext.outcome, "winners": ext.winner_names[:3], "amount": ext.amount_mad,
                    })
                except Exception as exc_v:
                    reg.append_ledger({"phase": "train", "idx": idx, "tender_id": tid, "event": "vision_retry_error", "error": str(exc_v)[:160]})

            if not anchor_ok:
                stats["evidence_anchor_failures"] += 1
                reg.append_ledger({
                    "phase": "train", "idx": idx, "tender_id": tid,
                    "event": "evidence_anchor_failed", "reasons": anchor_reasons, "mode": teach["mode"],
                })
            elif ext.outcome in ("attribue", "infructueux", "annule") and txt:
                reg.append_golden(GoldenCase(
                    tender_id=tid,
                    reference=c["reference"],
                    ocr_text_sha256=sha256_text(txt),
                    ocr_text=txt,
                    outcome=ext.outcome,
                    winner_names=ext.winner_names,
                    amount_mad=ext.amount_mad,
                    tax_basis=ext.tax_basis,
                    source=ext.source,
                ))

                # Verify & register proposed declarative rule (with 1 self-test feedback retry!)
                if rule_prop is not None:
                    stats["rules_proposed"] += 1
                    ver = verify_candidate_rule(rule_prop, txt, ext, reg.golden_cases)
                    if not ver.accepted and ver.reason.split(":")[0] in (
                        "missing_row_pattern", "missing_winner_pattern", "missing_amount_pattern",
                        "self_test_no_match", "self_test_failed", "signature_too_generic",
                    ):
                        try:
                            teach_r = await ask_jal_teacher(
                                tender_id=tid,
                                reference=c["reference"],
                                ocr_text=txt,
                                pdf_bytes=None,
                                model=model,
                                allow_vision_fallback=False,
                                feedback_hint=(
                                    f"Your previous rule '{rule_prop.rule_id}' was rejected ({ver.reason}). "
                                    f"Fix the rule_proposal so it extracts winners={ext.winner_names}, amount={ext.amount_mad}, outcome={ext.outcome}, "
                                    f"with a buyer-specific phrase in template_signature.must_contain_all."
                                ),
                            )
                            stats["tokens_in"] += teach_r["input_tokens"]
                            stats["tokens_out"] += teach_r["output_tokens"]
                            stats["cost_usd"] = round(stats["cost_usd"] + teach_r["cost_usd"], 6)
                            if teach_r["rule_proposal"] is not None:
                                rule_prop = teach_r["rule_proposal"]
                                ver = verify_candidate_rule(rule_prop, txt, ext, reg.golden_cases)
                        except Exception:
                            pass

                    if ver.accepted:
                        saved = reg.register_verified_rule(rule_prop)
                        stats["rules_accepted"] += 1
                        reg.append_ledger({
                            "phase": "train", "idx": idx, "tender_id": tid,
                            "event": "rule_accepted", "rule_id": saved.rule_id, "strategy": saved.extraction_strategy,
                        })
                    else:
                        stats["rules_rejected"] += 1
                        rkey = ver.reason.split(":")[0]
                        stats["rules_rejected_reasons"][rkey] = stats["rules_rejected_reasons"].get(rkey, 0) + 1
                        reg.append_ledger({
                            "phase": "train", "idx": idx, "tender_id": tid,
                            "event": "rule_rejected", "rule_id": rule_prop.rule_id, "reason": ver.reason, "conflicts": ver.conflicts[:3],
                        })

            reg.append_ledger({
                "phase": "train", "idx": idx, "tender_id": tid, "event": "llm_teacher_called",
                "mode": teach["mode"], "outcome": ext.outcome, "failure_stage": fs,
                "winners": ext.winner_names[:3], "amount": ext.amount_mad, "tax": ext.tax_basis,
                "tokens_in": teach["input_tokens"], "tokens_out": teach["output_tokens"],
            })

        if cur_win["total"] >= window_size or idx == len(train_cases):
            cur_win["llm_rate_pct"] = round(100.0 * cur_win["llm_calls"] / max(1, cur_win["total"]), 1)
            stats["train_windows"].append(dict(cur_win))
            cur_win = {"start": idx + 1, "end": idx + 1, "total": 0, "llm_calls": 0, "learned_hits": 0, "jal_v3_hits": 0}

    # --- Stage B: Blind Holdout Evaluation (30 unseen cases, rules evaluated with LLM OFF) ---
    ho_total = len(holdout_cases)
    ho_v3_pass = 0
    ho_comb_pass = 0
    ho_v3_agree = 0
    ho_comb_agree = 0
    ho_llm_eval = 0
    ho_samples: List[Dict[str, Any]] = []

    for c in holdout_cases:
        tid = c["tender_id"]
        txt = c.get("ocr_text") or ""
        pdf_bytes = Path(c["pdf_path"]).read_bytes() if (c.get("pdf_path") and Path(c["pdf_path"]).exists()) else None

        # Baseline: jal_v3 alone (no learned rules)
        res_v3, ok_v3, _ = extract_deterministic(txt, [], include_candidates=False)
        # Combined: jal_v3 + learned rules (promoted + candidate)
        res_comb, ok_comb, _ = extract_deterministic(txt, reg.rules, include_candidates=True)
        if ok_v3:
            ho_v3_pass += 1
        if ok_comb:
            ho_comb_pass += 1

        # Grade against teacher ground truth (counted separately — NOT allowed to teach!)
        try:
            gt_call = await ask_jal_teacher(
                tender_id=tid,
                reference=c["reference"],
                ocr_text=txt,
                pdf_bytes=pdf_bytes,
                model=model,
                allow_vision_fallback=allow_vision,
            )
            stats["tokens_in"] += gt_call["input_tokens"]
            stats["tokens_out"] += gt_call["output_tokens"]
            stats["cost_usd"] = round(stats["cost_usd"] + gt_call["cost_usd"], 6)
            gt: JalExtraction = gt_call["extraction"]
            if gt.outcome in ("attribue", "infructueux", "annule"):
                ho_llm_eval += 1
                v3_ok, _ = _results_agree(res_v3, gt.outcome, gt.winner_names, gt.amount_mad)
                comb_ok, _ = _results_agree(res_comb, gt.outcome, gt.winner_names, gt.amount_mad)
                if ok_v3 and v3_ok:
                    ho_v3_agree += 1
                if ok_comb and comb_ok:
                    ho_comb_agree += 1
                if len(ho_samples) < 12:
                    ho_samples.append({
                        "tender_id": tid,
                        "bucket": c["bucket"],
                        "gt_outcome": gt.outcome,
                        "gt_winners": gt.winner_names[:2],
                        "gt_amount": gt.amount_mad,
                        "comb_source": res_comb.get("extraction_source") if ok_comb else "miss",
                        "comb_rule": res_comb.get("matched_rule_id"),
                        "comb_correct": bool(ok_comb and comb_ok),
                        "v3_correct": bool(ok_v3 and v3_ok),
                    })
        except Exception:
            pass

    stats["holdout_eval"] = {
        "total": ho_total,
        "graded_by_teacher": ho_llm_eval,
        "jal_v3_confident_count": ho_v3_pass,
        "combined_confident_count": ho_comb_pass,
        "jal_v3_exact_agree": ho_v3_agree,
        "combined_exact_agree": ho_comb_agree,
        "jal_v3_precision_pct": round(100.0 * ho_v3_agree / max(1, ho_v3_pass), 1),
        "combined_precision_pct": round(100.0 * ho_comb_agree / max(1, ho_comb_pass), 1),
        "jal_v3_recall_pct": round(100.0 * ho_v3_agree / max(1, ho_llm_eval), 1),
        "combined_recall_pct": round(100.0 * ho_comb_agree / max(1, ho_llm_eval), 1),
        "samples": ho_samples,
    }
    stats["rules_summary"] = {
        "total": len(reg.rules),
        "promoted": sum(1 for r in reg.rules if r.status == "promoted"),
        "candidate": sum(1 for r in reg.rules if r.status == "candidate"),
        "retired": sum(1 for r in reg.rules if r.status == "retired"),
        "rules": [
            {"rule_id": r.rule_id, "status": r.status, "hits": r.hits, "strategy": r.extraction_strategy, "buyer_hint": r.buyer_hint}
            for r in reg.rules
        ],
    }

    report_path = base_dir / "pilot_100_report.json"
    report_path.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="100-case shadow-mode self-learning AO JAL OCR pilot")
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--model", default="gemini-3.5-flash-lite")
    parser.add_argument("--no-vision", action="store_true")
    parser.add_argument("--offline-only", action="store_true")
    parser.add_argument("--keep-state", action="store_true")
    args = parser.parse_args()

    stats = asyncio.run(run_pilot(
        count=args.count,
        model=args.model,
        allow_vision=not args.no_vision,
        offline_only=args.offline_only,
        reset_state=not args.keep_state,
    ))
    print("\n=== SELF-LEARNING PILOT REPORT ===")
    print(json.dumps({
        "sampled": stats["total_sampled"],
        "with_pdf": stats["with_pdf_count"],
        "no_pdf": stats["no_pdf_count"],
        "train": stats["train_count"],
        "holdout": stats["holdout_count"],
        "tokens_in": stats["tokens_in"],
        "tokens_out": stats["tokens_out"],
        "cost_usd": stats["cost_usd"],
        "vision_calls": stats["vision_calls"],
        "llm_calls_train": stats["llm_calls_train"],
        "jal_v3_passes_train": stats["jal_v3_passes_train"],
        "learned_rule_passes_train": stats["learned_rule_passes_train"],
        "rules_proposed": stats["rules_proposed"],
        "rules_accepted": stats["rules_accepted"],
        "rules_rejected": stats["rules_rejected"],
        "rules_rejected_reasons": stats["rules_rejected_reasons"],
        "evidence_anchor_failures": stats["evidence_anchor_failures"],
        "failure_stages": stats["failure_stages"],
        "train_windows": stats["train_windows"],
        "holdout_eval": {k: v for k, v in stats["holdout_eval"].items() if k != "samples"},
        "rules_summary": stats["rules_summary"],
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
