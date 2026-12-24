"""Cluster-guided multi-example rule distillation pilot on cached AO JAL PDFs.

Groups cached PDFs by (buyer_family, ocr_vs_native, anchor_skeleton), sends up to 3
train examples per cluster in ONE Gemini Flash-Lite call to distill a shared declarative
JSON rule, verifies against ALL train examples + golden corpus (with 1 feedback retry),
and scores blindly on reserved cluster holdout PDFs.

Zero portal requests, zero DB mutations (read-only buyer lookup).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

from src.database.session import async_session_factory
from src.ingestion.ao.jal_rules import (
    GoldenCase,
    JalExtraction,
    JalRule,
    JalRuleRegistry,
    _results_agree,
    _run_single_rule,
    check_evidence_anchor,
    normalize_for_match,
    sha256_text,
    verify_candidate_rule,
)
from src.ingestion.ao.jal_teacher import _estimate_cost, _safe_parse_json, ask_jal_teacher

_BIDI_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_ANCHORS = [
    "resultat definitif", "resultats definitifs", "cadre des resultats",
    "concurrent retenu", "soumissionnaire retenu", "montant de l'offre",
    "dh/ttc", "dhs ttc", "en dhs", "infructueux", "lots infructueux",
    "lot unique", "maitre d'ouvrage", "extrait du pv", "avis d'attribution",
]

_CLUSTER_SYSTEM_PROMPT = """You are a senior regex/template engineer distilling ONE reusable declarative extraction rule from multiple Moroccan public procurement PDFs that belong to the SAME buyer/template cluster.

You receive K OCR texts (Example 1..K) from the same buyer/template family.
Return STRICT JSON:
{
  "examples": [
    {
      "index": 1,
      "outcome": "attribue" | "infructueux" | "annule" | "not_a_result" | "unknown",
      "winner_names": ["EXACT company name(s) as written in Example 1"],
      "amount_mad": 123456.78 or null,
      "tax_basis": "ttc" | "ht" | "unknown"
    }
  ],
  "shared_rule": {
    "rule_id": "lowercase_snake_case_cluster_id",
    "buyer_hint": "buyer family name",
    "template_signature": {
      "must_contain_all": ["at least 2 lowercase literal phrases invariant across ALL examples, including buyer/org anchor"],
      "must_contain_any": []
    },
    "outcome_mode": "attribue" | "infructueux" | "annule",
    "extraction_strategy": "regex_table_rows" | "winner_pattern_only" | "amount_pattern_only" | "keyword_infructueux",
    "row_pattern": "safe regex with (?P<winner>...) and (?P<amount>...) groups matching ALL examples, or null",
    "winner_pattern": "safe regex with (?P<winner>...) group matching ALL examples, or null",
    "amount_pattern": "safe regex with (?P<amount>...) group matching ALL examples, or null",
    "tax_basis_from_header": "ttc" | "ht" | "unknown",
    "reject_winner_substrings": ["adjacent headers/labels NOT part of company names"]
  } or null
}

Strict rules:
- Use ONLY verbatim text from each Example for `winner_names` and `amount_mad`.
- Focus `shared_rule` on INVARIANT anchors shared across ALL K examples (ignore AO numbers, dates, and titles).
- If `extraction_strategy == "regex_table_rows"`, `row_pattern` MUST be non-null with BOTH `(?P<winner>...)` and `(?P<amount>...)`.
- No backreferences, no nested quantifiers like (.*)+ (use bounded quantifiers like {1,6} or [^\\n]{1,60} instead!), max 280 chars per regex.
- Never include words like "infructueux" unless ALL examples are infructueux. If the examples do NOT share a single safe pattern, set shared_rule=null.
"""


def canonical_buyer_family(buyer_raw: str) -> str:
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
    # Fallback: first 4 distinctive words
    toks = [w for w in re.split(r"[^a-z0-9]+", b) if len(w) >= 3 and w not in {"des", "les", "pour", "dans", "sur"}]
    return "_".join(toks[:4]).upper() or "UNKNOWN"


def anchor_skeleton(ocr_text: str) -> str:
    t = normalize_for_match(ocr_text or "")
    t = t.replace("é", "e").replace("è", "e").replace("ê", "e")
    present = [a for a in _ANCHORS if a in t]
    return "|".join(sorted(present)) or "NO_ANCHORS"


async def _call_cluster_teacher(
    *,
    cluster_key: str,
    train_docs: List[Dict[str, Any]],
    model: str = "gemini-3.5-flash-lite",
    feedback_hint: Optional[str] = None,
) -> Dict[str, Any]:
    from google import genai
    from google.genai import types

    key = os.getenv("GEMINI_API_KEY") or ""
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set")

    parts = [f"Cluster: {cluster_key} ({len(train_docs)} examples)"]
    if feedback_hint:
        parts.append(f"Previous rule feedback (fix this!): {feedback_hint}")
    for idx, d in enumerate(train_docs, 1):
        txt = _BIDI_RE.sub("", d.get("ocr_text") or "")[:5500]
        parts.append(f"\n=== EXAMPLE {idx} (ref={d.get('reference')}, tid={d['tender_id']}) ===\n{txt}")
    prompt = "\n".join(parts)

    cfg_kwargs: Dict[str, Any] = {
        "system_instruction": _CLUSTER_SYSTEM_PROMPT,
        "response_mime_type": "application/json",
        "temperature": 0.0,
        "max_output_tokens": 1400,
    }
    if "2.5" in model:
        try:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        except Exception:
            pass

    client = genai.Client(api_key=key)
    resp = await asyncio.wait_for(
        client.aio.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(**cfg_kwargs),
        ),
        timeout=45.0,
    )
    usage = getattr(resp, "usage_metadata", None)
    in_t = int(getattr(usage, "prompt_token_count", 0) or 0)
    out_t = int(getattr(usage, "candidates_token_count", 0) or 0)
    payload = _safe_parse_json(getattr(resp, "text", "") or "{}")
    return {
        "payload": payload,
        "input_tokens": in_t,
        "output_tokens": out_t,
        "cost_usd": _estimate_cost(model, in_t, out_t),
    }


def _parse_shared_rule(rp: Any, cluster_key: str) -> Optional[JalRule]:
    if not isinstance(rp, dict):
        return None
    try:
        rc = dict(rp)
        rid = re.sub(r"[^a-z0-9_]+", "_", str(rc.get("rule_id") or f"cluster_{cluster_key}").lower()).strip("_")[:60]
        rc["rule_id"] = rid if len(rid) >= 3 else "cluster_rule"
        return JalRule.model_validate(rc)
    except Exception:
        return None


async def run_cluster_pilot(
    *,
    cache_dir: Path = Path("data/jal_learning/cache"),
    out_dir: Path = Path("data/jal_learning/cluster_pilot"),
    model: str = "gemini-3.5-flash-lite",
    min_cluster_size: int = 3,
    max_train_per_cluster: int = 3,
    max_clusters: int = 10,
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    reg = JalRuleRegistry(base_dir=out_dir)

    files = sorted(cache_dir.glob("*.json"))
    tids = [int(p.stem) for p in files]
    async with async_session_factory() as s:
        rows = (await s.execute(text("SELECT tender_id, buyer_name_raw FROM awards WHERE tender_id = ANY(:tids)"), {"tids": tids})).mappings().all()
        buyer_map = {int(r["tender_id"]): (r["buyer_name_raw"] or "") for r in rows}

    # Group by (buyer_family, is_infructueux_hint, ocr_vs_native) so homogeneous templates stay together!
    clusters: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for p in files:
        c = json.loads(p.read_text(encoding="utf-8"))
        txt = (c.get("ocr_text") or "").strip()
        if not c.get("has_pdf") or len(txt) < 80:
            continue
        fam = canonical_buyer_family(buyer_map.get(int(c["tender_id"]), ""))
        t_norm = normalize_for_match(txt)
        is_inf = ("infructueux" in t_norm or "sans suite" in t_norm) and "lots infructueux" not in t_norm
        sub_kind = "INF" if is_inf else "ATTR"
        ckey = f"{fam}__{sub_kind}"
        c["buyer_family"] = ckey
        c["skeleton"] = anchor_skeleton(txt)
        clusters[ckey].append(c)

    # Pick largest homogeneous clusters (>= min_cluster_size)
    eligible = sorted(
        [(k, v) for k, v in clusters.items() if len(v) >= min_cluster_size],
        key=lambda kv: -len(kv[1]),
    )[:max_clusters]

    total_cost = 0.0
    total_in = 0
    total_out = 0
    total_teacher_calls = 0
    total_docs_in_clusters = 0
    total_holdout_docs = 0
    total_holdout_rule_fired = 0
    total_holdout_rule_correct = 0
    total_holdout_rule_wrong = 0
    per_cluster_results: List[Dict[str, Any]] = []

    for fam, docs in eligible:
        total_docs_in_clusters += len(docs)
        # Pick the MOST COMMON skeleton inside this cluster so train examples share one layout!
        from collections import Counter
        top_skel = Counter(d["skeleton"] for d in docs).most_common(1)[0][0]
        same_skel = [d for d in docs if d["skeleton"] == top_skel]
        other_skel = [d for d in docs if d["skeleton"] != top_skel]
        ordered = same_skel + other_skel
        n_tr = min(max_train_per_cluster, max(2, len(ordered) - 1))
        train_docs = ordered[:n_tr]
        holdout_docs = ordered[n_tr:]

        # Single multi-example teacher call for the whole cluster!
        res = await _call_cluster_teacher(cluster_key=fam, train_docs=train_docs, model=model)
        total_teacher_calls += 1
        total_in += res["input_tokens"]
        total_out += res["output_tokens"]
        total_cost = round(total_cost + res["cost_usd"], 6)

        payload = res["payload"]
        ex_list = payload.get("examples") or []
        parsed_ex: List[Tuple[Dict[str, Any], JalExtraction]] = []
        for item in ex_list:
            idx = int(item.get("index") or 0) - 1
            if not (0 <= idx < len(train_docs)):
                continue
            d = train_docs[idx]
            ext = JalExtraction(
                outcome=item.get("outcome") if item.get("outcome") in ("attribue", "infructueux", "annule", "not_a_result", "unknown") else "unknown",
                winner_names=[str(w).strip() for w in (item.get("winner_names") or []) if str(w).strip()],
                amount_mad=float(item["amount_mad"]) if item.get("amount_mad") not in (None, "", 0) else None,
                tax_basis=item.get("tax_basis") if item.get("tax_basis") in ("ttc", "ht", "unknown") else "unknown",
                source="llm_text",
            )
            ok_anc, _ = check_evidence_anchor(d["ocr_text"], ext)
            if ok_anc and ext.outcome in ("attribue", "infructueux", "annule"):
                parsed_ex.append((d, ext))

        rule = _parse_shared_rule(payload.get("shared_rule"), fam)
        rule_status = "none_proposed"
        train_rule_hits = 0

        def _verify_on_cluster(cand: JalRule) -> Tuple[bool, int, str]:
            hits = 0
            for d, ext in parsed_ex:
                ver = verify_candidate_rule(cand, d["ocr_text"], ext, reg.golden_cases)
                if not ver.accepted:
                    return False, hits, f"{d['tender_id']}:{ver.reason}"
                hits += 1
            return (hits == len(parsed_ex) and hits >= 1), hits, "ok"

        if rule is not None and parsed_ex:
            ok_cl, hits_cl, why_cl = _verify_on_cluster(rule)
            if not ok_cl:
                # 1 feedback retry showing exact failing example!
                res_r = await _call_cluster_teacher(
                    cluster_key=fam,
                    train_docs=train_docs,
                    model=model,
                    feedback_hint=f"Rule '{rule.rule_id}' failed verification ({why_cl}). Tighten regex to match ALL {len(parsed_ex)} examples cleanly.",
                )
                total_teacher_calls += 1
                total_in += res_r["input_tokens"]
                total_out += res_r["output_tokens"]
                total_cost = round(total_cost + res_r["cost_usd"], 6)
                rule_r = _parse_shared_rule((res_r["payload"] or {}).get("shared_rule"), fam)
                if rule_r is not None:
                    rule = rule_r
                    ok_cl, hits_cl, why_cl = _verify_on_cluster(rule)
            if ok_cl:
                rule.status = "promoted"
                rule.hits = hits_cl
                rule = reg.register_verified_rule(rule)
                rule_status = "verified_and_promoted"
                train_rule_hits = hits_cl
            else:
                rule_status = f"rejected:{why_cl}"

        # Evaluate distilled rule BLINDLY on reserved cluster holdout PDFs!
        c_ho_total = len(holdout_docs)
        c_ho_fired = 0
        c_ho_correct = 0
        c_ho_wrong = 0
        eval_cost = 0.0
        for hd in holdout_docs:
            total_holdout_docs += 1
            r_got = _run_single_rule(rule, hd["ocr_text"]) if (rule and rule_status == "verified_and_promoted") else None
            if r_got is not None:
                c_ho_fired += 1
                total_holdout_rule_fired += 1
                # Grade against teacher (cost counted separately as evaluation overhead, NOT distillation cost)
                gt_call = await ask_jal_teacher(
                    tender_id=int(hd["tender_id"]),
                    reference=hd.get("reference") or "",
                    ocr_text=hd["ocr_text"],
                    model=model,
                    allow_vision_fallback=False,
                )
                eval_cost += gt_call["cost_usd"]
                gt: JalExtraction = gt_call["extraction"]
                ok_ag, _ = _results_agree(r_got, gt.outcome, gt.winner_names, gt.amount_mad)
                if ok_ag:
                    c_ho_correct += 1
                    total_holdout_rule_correct += 1
                else:
                    c_ho_wrong += 1
                    total_holdout_rule_wrong += 1

        per_cluster_results.append({
            "buyer_family": fam,
            "total_docs": len(docs),
            "train_docs": len(train_docs),
            "holdout_docs": c_ho_total,
            "train_verified": len(parsed_ex),
            "rule_id": rule.rule_id if rule else None,
            "strategy": rule.extraction_strategy if rule else None,
            "rule_status": rule_status,
            "train_rule_hits": train_rule_hits,
            "holdout_fired": c_ho_fired,
            "holdout_correct": c_ho_correct,
            "holdout_wrong": c_ho_wrong,
            "holdout_precision_pct": round(100.0 * c_ho_correct / max(1, c_ho_fired), 1) if c_ho_fired else None,
            "eval_cost_usd_not_in_distill": round(eval_cost, 6),
        })

    # Compare distillation cost vs naive 1-call-per-PDF cost ($0.00136/AO measured earlier)
    naive_cost_est = round(total_docs_in_clusters * 0.00136, 4)
    summary = {
        "clusters_tested": len(eligible),
        "total_docs_in_clusters": total_docs_in_clusters,
        "distill_llm_calls": total_teacher_calls,
        "naive_llm_calls_would_be": total_docs_in_clusters,
        "call_reduction_pct": round(100.0 * (1.0 - total_teacher_calls / max(1, total_docs_in_clusters)), 1),
        "distill_cost_usd": total_cost,
        "naive_cost_est_usd": naive_cost_est,
        "cost_savings_pct": round(100.0 * (1.0 - total_cost / max(0.0001, naive_cost_est)), 1),
        "rules_promoted": sum(1 for r in per_cluster_results if r["rule_status"] == "verified_and_promoted"),
        "holdout_total": total_holdout_docs,
        "holdout_rule_fired": total_holdout_rule_fired,
        "holdout_rule_correct": total_holdout_rule_correct,
        "holdout_rule_wrong": total_holdout_rule_wrong,
        "holdout_precision_pct": round(100.0 * total_holdout_rule_correct / max(1, total_holdout_rule_fired), 1) if total_holdout_rule_fired else None,
        "clusters": per_cluster_results,
    }
    (out_dir / "cluster_pilot_report.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Cluster-guided multi-example AO JAL rule distillation pilot")
    parser.add_argument("--model", default="gemini-3.5-flash-lite")
    parser.add_argument("--min-size", type=int, default=3)
    parser.add_argument("--max-clusters", type=int, default=10)
    args = parser.parse_args()

    res = asyncio.run(run_cluster_pilot(
        model=args.model,
        min_cluster_size=args.min_size,
        max_clusters=args.max_clusters,
    ))
    print("\n=== CLUSTER DISTILLATION PILOT REPORT ===")
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
