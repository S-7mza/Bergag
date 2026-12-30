"""Orchestrator for Mostachar Analysis Engine v3.0 (Stage 0 → 1 → 2 → 3 → 4 + free reassessment)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional

from src.config.settings import settings
from src.engine.agent.sanitizer import wrap_untrusted_dce
from src.engine.ai_runner import (
    _compute_days_left,
    _extract_usage_tokens,
    _filter_comparables_band,
    build_api_analysis_payload,
    estimate_cost_usd,
    parse_api_json,
)
from src.engine.v3.documentation import build_default_documentation_register
from src.engine.v3.economics import compute_v3_economics_and_decision
from src.engine.v3.legal_morocco import evaluate_moroccan_legal_compliance
from src.engine.v3.prompts import build_stage1_audit_system_prompt, build_stage2_pricing_system_prompt
from src.engine.v3.report_builder import build_v3_report, render_v3_brief_markdown

logger = logging.getLogger(__name__)


async def _call_gemini_stage(
    *,
    system_instruction: str,
    user_payload: str,
    model: str,
    max_output_tokens: int,
    temperature: float,
    timeout_s: int,
    config: Dict[str, Any],
    api_key: Optional[str] = None,
    response_schema: Optional[Any] = None,
) -> Dict[str, Any]:
    key = (api_key or settings.gemini_api_key or "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY non configurée.")
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=key)
    in_t = out_t = think_t = latency_ms = 0
    total_cost = 0.0
    last_exc: Optional[Exception] = None
    for attempt in range(2):
        # Gemini 3.x deprecates temperature/top_p in favor of thinking_level; omit unless explicitly legacy model.
        cfg_kwargs: Dict[str, Any] = {
            "system_instruction": system_instruction,
            "response_mime_type": "application/json",
            "max_output_tokens": max_output_tokens,
        }
        if response_schema is not None:
            cfg_kwargs["response_schema"] = response_schema
        if "gemini-2." in str(model or "").lower():
            cfg_kwargs["temperature"] = temperature if attempt == 0 else 0.0
        else:
            t_lvl = config.get("v3_thinking_level")
            if t_lvl:
                cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=str(t_lvl))
        gen_cfg = types.GenerateContentConfig(**cfg_kwargs)
        t0 = time.monotonic()
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(model=model, contents=user_payload, config=gen_cfg),
            timeout=timeout_s,
        )
        latency_ms += int((time.monotonic() - t0) * 1000)
        a_in, a_out, a_think = _extract_usage_tokens(resp)
        in_t += a_in
        out_t += a_out
        think_t += a_think
        total_cost += estimate_cost_usd(model, a_in, a_out, a_think, config)
        raw = getattr(resp, "text", "") or ""
        finish_reason = None
        try:
            cands = getattr(resp, "candidates", None) or []
            if cands:
                finish_reason = str(getattr(cands[0], "finish_reason", None) or "")
        except Exception:
            finish_reason = None
        try:
            parsed = parse_api_json(raw)
            return {
                "model": model,
                "parsed": parsed,
                "input_tokens": in_t,
                "output_tokens": out_t,
                "thinking_tokens": think_t,
                "cost_usd": total_cost,
                "latency_ms": latency_ms,
                "finish_reason": finish_reason,
                "payload_sha256": hashlib.sha256(user_payload.encode("utf-8", errors="replace")).hexdigest(),
                "payload_chars": len(user_payload),
            }
        except (json.JSONDecodeError, ValueError) as exc:
            last_exc = exc
            if attempt == 0:
                logger.warning("V3 Gemini stage returned invalid JSON (%s); retrying once at temp=0.0", exc)
    assert last_exc is not None
    raise last_exc


def build_v3_from_stage_outputs(
    *,
    tender: Any,
    source_type: str,
    buyer_name: str,
    dce_bundle: Optional[Dict[str, Any]],
    similarity_data: Optional[Dict[str, Any]],
    profile_name: Optional[str],
    stage1_parsed: Dict[str, Any],
    stage2_parsed: Dict[str, Any],
    config: Dict[str, Any],
    model_info: Dict[str, Any],
    payment_days: int = 90,
    delivery_days: Optional[int] = None,
    avg_bidders: float = 6.0,
    target_margin_pct: float = 25.0,
    art91_info: Optional[Dict[str, Any]] = None,
    evidence_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    hub_compliance_matrix: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Pure deterministic Stage 0/3/4 builder (used by both live runs and free evidence reassessment)."""
    files_inc = list((dce_bundle or {}).get("files_included") or [])
    dce_text_all = "\n".join(str(f.get("text") or "") for f in files_inc)
    line_texts = [str(getattr(it, "designation", None) or "") for it in (getattr(tender, "line_items", None) or [])]
    days_left = _compute_days_left(getattr(tender, "deadline_at", None))

    legal = evaluate_moroccan_legal_compliance(
        source_type=source_type,
        title=str(getattr(tender, "title", None) or ""),
        line_texts=line_texts,
        dce_text=dce_text_all,
        art91_info=art91_info,
        legal_verification_date=str(config.get("legal_verification_date") or "2026-12-20"),
    )
    merged_overrides = dict((hub_compliance_matrix or {}).get("v3_evidence_overrides") or {})
    if evidence_overrides:
        merged_overrides.update(evidence_overrides)
    documentation = build_default_documentation_register(
        source_type=source_type,
        procurement_compliance=legal,
        stage1_docs=list(stage1_parsed.get("conditional_docs") or []),
        evidence_overrides=merged_overrides or None,
    )
    econ = compute_v3_economics_and_decision(
        stage1=stage1_parsed,
        stage2=stage2_parsed,
        documentation=documentation,
        procurement_compliance=legal,
        config=config,
        tender=tender,
        payment_days=payment_days,
        avg_bidders=avg_bidders,
        days_left=days_left,
        target_margin_pct=target_margin_pct,
    )
    raw_sim = list((similarity_data or {}).get("similar_awards") or [])
    kept, discarded, band = _filter_comparables_band(raw_sim)
    kept_items = [
        {
            "reference": a.get("reference") or a.get("portal_id"),
            "title": a.get("title") or a.get("object") or a.get("object_raw") or "",
            "winner_name": a.get("winner_name") or a.get("winner") or a.get("awardee") or "",
            "winner": a.get("winner_name") or a.get("winner") or a.get("awardee") or "",
            "amount_ttc": a.get("amount_ttc") or a.get("amount") or a.get("award_amount_mad"),
            "devis_count": a.get("devis_received_count") if a.get("devis_received_count") is not None else a.get("devis_count"),
            "published_at": str(a.get("published_at") or "")[:10] or None,
            "same_buyer": bool(a.get("same_buyer")),
            "similarity_pct": a.get("similarity_pct"),
        }
        for a in kept
    ]
    pred_note = ""
    pred = next((k for k in kept_items if k.get("same_buyer") and float(k.get("similarity_pct") or 0.0) >= 80.0), None)
    if pred and pred.get("amount_ttc"):
        pred_note = (
            f" Précédent très similaire (même acheteur) : {pred.get('reference')} attribué à {pred.get('winner_name') or '—'} "
            f"({float(pred['amount_ttc']):,.0f} MAD TTC, {pred.get('devis_count') or '—'} devis) — plafond attribué ≠ paiement intégral prouvé."
        )
    comp_summary = {
        "kept": kept_items,
        "discarded_count": discarded,
        "summary": (
            f"{len(kept_items)} comparable(s) retenu(s), {discarded} écarté(s) hors échelle"
            + (f" (bande {band[0]:,.0f}–{band[1]:,.0f} MAD TTC)." if band else ".")
            + pred_note
        ),
    }
    source_inventory = [
        {
            "source_id": f"SRC-{i:02d}",
            "file_name": f.get("filename"),
            "document_type": f.get("role") or "piece",
            "issuer": buyer_name,
            "document_date": None,
            "page_count": None,
            "version": None,
            "readability": "EXTRACTED",
            "extraction_status": "PROVIDED",
            "completeness": "UNKNOWN",
            "source_authority": "BUYER_DOCUMENT",
            "notes": [],
        }
        for i, f in enumerate(files_inc, start=1)
    ]

    report = build_v3_report(
        portal_id=int(getattr(tender, "portal_id", 0)),
        reference=getattr(tender, "reference", None),
        title=str(getattr(tender, "title", None) or ""),
        buyer_name=buyer_name,
        source_type=source_type,
        deadline_str=str(getattr(tender, "deadline_at", None) or "") or None,
        delivery_location=getattr(tender, "execution_location", None),
        payment_days=payment_days,
        delivery_days=delivery_days,
        days_left=days_left,
        avg_bidders=avg_bidders,
        profile_name=profile_name,
        procurement_compliance=legal,
        documentation=documentation,
        economics=econ,
        stage1=stage1_parsed,
        stage2=stage2_parsed,
        source_inventory=source_inventory,
        comparables_summary=comp_summary,
        model_info=model_info,
    )
    return {
        "report": report,
        "brief_markdown": render_v3_brief_markdown(report),
        "stage1": stage1_parsed,
        "stage2": stage2_parsed,
        "document_compliance_matrix": hub_compliance_matrix,
    }


async def run_v3_analysis_pipeline(
    *,
    tender: Any,
    source_type: str,
    ao_detail: Optional[Any],
    buyer_name: str,
    dce_bundle: Optional[Dict[str, Any]],
    similarity_data: Optional[Dict[str, Any]],
    profile: Optional[Any],
    target_margin_pct: float,
    config: Dict[str, Any],
    payment_days: int = 90,
    delivery_days: Optional[int] = None,
    avg_bidders: float = 6.0,
    art91_info: Optional[Dict[str, Any]] = None,
    evidence_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    hub_compliance_matrix: Optional[Dict[str, Any]] = None,
    grounded_cost: Optional[Dict[str, Any]] = None,
    bpde_overrides: Optional[List[Dict[str, Any]]] = None,
    structured_tables: Optional[List[List[List[str]]]] = None,
    defer_bpde_reprice: bool = False,
    zip_path: Optional[Any] = None,
    auto_bpde_vision: bool = True,
    vision_caller: Optional[Callable[..., Any]] = None,
    stage_caller: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Execute full Stage 0 → 1 → 2 → 3 → 4 pipeline and return validated v3.0 report + token totals."""
    cfg_in = int(config.get("ao_input_chars" if source_type == "ao" else "bdc_input_chars") or (32000 if source_type == "ao" else 12000))
    input_budget = max(32000, cfg_in) if source_type == "ao" else max(4000, cfg_in)
    facts_payload, dce_digest = build_api_analysis_payload(
        tender=tender,
        source_type=source_type,
        ao_detail=ao_detail,
        buyer_name=buyer_name,
        dce_bundle=dce_bundle,
        similarity_data=similarity_data,
        profile=profile,
        target_margin_pct=target_margin_pct,
        max_input_chars=input_budget,
    )
    # Deterministic request-span provenance & untrusted DCE wrapping (Blueprint v3 C-4 / G8)
    _files_inc = list((dce_bundle or {}).get("files_included") or [])
    _doc_spans = []
    for _f in _files_inc:
        _ftxt = str(_f.get("text") or "")
        _tot_ch = int(_f.get("total_chars") or len(_ftxt) or 0)
        _sent_ch = len(_ftxt)
        _cov_pct = min(100, int(round((_sent_ch / max(1, _tot_ch)) * 100))) if _tot_ch > 0 else 0
        _doc_spans.append({
            "filename": str(_f.get("filename") or "unknown"),
            "role": str(_f.get("role") or "piece"),
            "chars_available": _sent_ch,
            "chars_total": _tot_ch,
            "coverage_pct": _cov_pct,
            "truncated": bool(_f.get("truncated")) or (_tot_ch > _sent_ch + 200),
            "sha256": hashlib.sha256(_ftxt.encode("utf-8", errors="replace")).hexdigest() if _ftxt else None,
            "included_in_payload": bool(_ftxt) and (str(_f.get("filename") or "") in facts_payload or _ftxt[:80] in facts_payload),
        })
    _skipped_spans = [str(s) for s in ((dce_bundle or {}).get("files_skipped") or [])][:20]
    _payload_sha = hashlib.sha256(facts_payload.encode("utf-8", errors="replace")).hexdigest()
    wrapped_facts_payload = wrap_untrusted_dce(
        facts_payload,
        chunk_id=f"bundle:{getattr(tender, 'portal_id', 'unknown')}",
        file_name=f"dce_bundle:{getattr(tender, 'portal_id', 'unknown')}",
        page=1,
        sha256=_payload_sha,
        max_chars=max(len(facts_payload) + 100, input_budget + 8000),
    )
    request_spans: Dict[str, Any] = {
        "payload_sha256": hashlib.sha256(wrapped_facts_payload.encode("utf-8", errors="replace")).hexdigest(),
        "payload_chars": len(wrapped_facts_payload),
        "input_budget_chars": input_budget,
        "documents": _doc_spans,
        "skipped_files": _skipped_spans,
    }
    m1 = str(config.get("v3_stage1_model") or config.get("default_model") or "gemini-3.5-flash-lite")
    m2 = str(config.get("v3_stage2_model") or config.get("default_model") or "gemini-3.5-flash-lite")
    caller = stage_caller or _call_gemini_stage
    temp = float(config.get("temperature") if config.get("temperature") is not None else 0.2)
    timeout_s = int(config.get("timeout_s") or 45)

    s1_res = await caller(
        system_instruction=build_stage1_audit_system_prompt(),
        user_payload=wrapped_facts_payload,
        model=m1,
        max_output_tokens=int(config.get("v3_max_output_tokens_stage1") or 3500),
        temperature=temp,
        timeout_s=timeout_s,
        config=config,
    )
    s1_parsed = dict(s1_res["parsed"] or {})
    # Never trust model-authored coverage.files_read as proof of reading (Blueprint v3 G3/C-4)
    _verified_files_read = [d["filename"] for d in _doc_spans if d["included_in_payload"]]
    _orig_cov = s1_parsed.get("coverage") if isinstance(s1_parsed.get("coverage"), dict) else {}
    s1_parsed["coverage"] = {
        "files_read": _verified_files_read,
        "model_claimed_files_read": list(_orig_cov.get("files_read") or []),
        "gaps": list(_orig_cov.get("gaps") or []),
        "source": "APPLICATION_REQUEST_SPANS",
    }

    # Feed normalized lines summary from Stage 1 (+ verified BPDE lines + optional grounded cost/WBS v3.1) into Stage 2 pricing
    norm_lines = json.dumps(s1_parsed.get("lines") or [], ensure_ascii=False)[:3000]
    s2_input = f"{wrapped_facts_payload}\n\nLIGNES_NORMALISEES_STAGE1:\n{norm_lines}"
    if bpde_overrides:
        bpde_compact = json.dumps(
            [
                {
                    "ref": b.get("ref"),
                    "designation": b.get("designation"),
                    "unit": b.get("unit"),
                    "qty": b.get("qty"),
                    "pu_ht_devis": b.get("pu_ht") if b.get("pu_source") == "manual_quote" else None,
                }
                for b in bpde_overrides[:40]
                if isinstance(b, dict)
            ],
            ensure_ascii=False,
        )[:4000]
        s2_input += f"\n\nBPDE_VERIFIE_LIGNES:\n{bpde_compact}"
    if isinstance(grounded_cost, dict) and grounded_cost:
        gc_compact = json.dumps(grounded_cost, ensure_ascii=False)[:3500]
        s2_input += f"\n\nCOUTS_SOURCES_ET_WBS_V31:\n{gc_compact}"
    s2_res = await caller(
        system_instruction=build_stage2_pricing_system_prompt(),
        user_payload=s2_input,
        model=m2,
        max_output_tokens=int(config.get("v3_max_output_tokens_stage2") or 2200),
        temperature=temp,
        timeout_s=timeout_s,
        config=config,
    )
    s2_parsed = s2_res["parsed"]

    total_in = int(s1_res["input_tokens"]) + int(s2_res["input_tokens"])
    total_out = int(s1_res["output_tokens"]) + int(s2_res["output_tokens"])
    total_think = int(s1_res["thinking_tokens"]) + int(s2_res["thinking_tokens"])
    total_cost = round(float(s1_res["cost_usd"]) + float(s2_res["cost_usd"]), 6)
    total_lat = int(s1_res["latency_ms"]) + int(s2_res["latency_ms"])

    built = build_v3_from_stage_outputs(
        tender=tender,
        source_type=source_type,
        buyer_name=buyer_name,
        dce_bundle=dce_bundle,
        similarity_data=similarity_data,
        profile_name=(getattr(profile, "name", None) or getattr(profile, "profile_id", None)) if profile else None,
        stage1_parsed=s1_parsed,
        stage2_parsed=s2_parsed,
        config=config,
        model_info={"stage1": m1, "stage2": m2},
        payment_days=payment_days,
        delivery_days=delivery_days,
        avg_bidders=avg_bidders,
        target_margin_pct=target_margin_pct,
        art91_info=art91_info,
        evidence_overrides=evidence_overrides,
        hub_compliance_matrix=hub_compliance_matrix,
    )
    if isinstance(grounded_cost, dict) and grounded_cost and isinstance(built.get("report"), dict):
        built["report"]["grounded_cost"] = grounded_cost
        # Never show top-level MEDIUM/HIGH confidence when our own cost engine flags LOW or DIVERGENT vs estimation MO
        if (
            grounded_cost.get("triangulation_status") in ("DIVERGENT_LOW", "DIVERGENT_HIGH")
            or grounded_cost.get("price_confidence_level") == "LOW"
        ):
            dec_obj = built["report"].get("decision")
            if isinstance(dec_obj, dict) and str(dec_obj.get("confidence") or "").upper() in ("HIGH", "MEDIUM"):
                dec_obj["confidence"] = "LOW"
            ca_obj = built["report"].get("commercial_analysis")
            if isinstance(ca_obj, dict) and str(ca_obj.get("price_confidence") or "").upper() in ("HIGH", "MEDIUM"):
                ca_obj["price_confidence"] = "LOW"
    # Attach deterministic 4-layer pricing_limits (merging Stage 1 LLM evidence -> DCE regex -> DB -> defaults)
    if isinstance(built.get("report"), dict):
        try:
            from pathlib import Path
            from src.engine.v3.pricing_limits import (
                compute_pricing_limits,
                sync_commercial_analysis_from_bpde,
                sync_grounded_cost_from_bpde,
            )
            _dce_txt_all = "\n".join(str(f.get("text") or "") for f in ((dce_bundle or {}).get("files_included") or []))
            _pid = getattr(tender, "portal_id", None)
            if _pid is not None:
                _full_txt_path = Path("data/attachments/extracted") / f"{int(_pid)}.txt"
                if _full_txt_path.exists():
                    try:
                        _full_txt = _full_txt_path.read_text(encoding="utf-8", errors="ignore")
                        if len(_full_txt) > len(_dce_txt_all):
                            _dce_txt_all = _full_txt
                    except OSError:
                        pass
            _eff_overrides = list(bpde_overrides or [])
            if not _eff_overrides and (source_type or "ao").lower() != "ao":
                from src.engine.v3.cost_orchestrator import extract_non_synthetic_portal_line_items
                _eff_overrides = extract_non_synthetic_portal_line_items(tender, source_type=source_type) or []
            _pl_out = compute_pricing_limits(
                source_type=source_type,
                title=str(getattr(tender, "title", None) or ""),
                main_category=str(getattr(tender, "main_category", None) or ""),
                ao_detail=ao_detail,
                dce_text=_dce_txt_all,
                llm_evidence=s1_parsed.get("pricing_limits_evidence"),
                bpde_overrides=_eff_overrides or None,
                structured_tables=structured_tables,
                grounded_cost=grounded_cost,
                similarity_data=similarity_data,
                is_closed_pending_award=(str(getattr(tender, "status", None) or "").lower() in ("closed", "cloture")),
                deadline_at=getattr(tender, "deadline_at", None),
                published_at=getattr(tender, "published_at", None),
                target_margin_pct=target_margin_pct,
            )
            if isinstance(s1_parsed.get("pricing_limits_evidence"), dict):
                built["report"]["_stage1_pricing_evidence"] = s1_parsed.get("pricing_limits_evidence")
            # Auto-run surgical BPDE Vision + Stage 2 Reprice when OCR missed/degraded BPDE rows
            _bpde_auto_meta: Optional[Dict[str, Any]] = None
            _bpde_overrides_merged: Optional[List[Dict[str, Any]]] = None
            _eff_zip = Path(zip_path) if zip_path is not None else (
                Path("data/attachments") / f"tender_{int(_pid)}.zip" if _pid is not None else None
            )
            if (
                auto_bpde_vision
                and (source_type or "ao").lower() == "ao"
                and (stage_caller is None or vision_caller is not None)
                and _eff_zip is not None
                and _eff_zip.exists()
            ):
                from src.engine.v3.bpde_vision import (
                    auto_verify_and_reprice_bpde,
                    needs_auto_bpde_reprice,
                    needs_auto_bpde_vision,
                )
                if needs_auto_bpde_vision(_pl_out, source_type=source_type) or needs_auto_bpde_reprice(_pl_out, source_type=source_type):
                    _ctx_parts = []
                    if _pl_out.get("payment_days"):
                        _ctx_parts.append(f"paiement {_pl_out['payment_days']}j")
                    if _pl_out.get("warranty_months"):
                        _ctx_parts.append(f"garantie {_pl_out['warranty_months']} mois")
                    if _pl_out.get("caution_definitive_pct"):
                        _ctx_parts.append(f"caution def. {_pl_out['caution_definitive_pct']}%")
                    if _pl_out.get("retenue_garantie_pct"):
                        _ctx_parts.append(f"retenue {_pl_out['retenue_garantie_pct']}%")
                    if _pl_out.get("penalty_per_day_mad"):
                        _ctx_parts.append(f"pénalité {_pl_out['penalty_per_day_mad']} DH/j")
                    _auto_res = await auto_verify_and_reprice_bpde(
                        portal_id=int(_pid or 0),
                        zip_path=_eff_zip,
                        ocr_text=_dce_txt_all,
                        title=str(getattr(tender, "title", None) or ""),
                        buyer_name=buyer_name,
                        estimation_mad_ttc=_pl_out.get("estimation_mad_ttc"),
                        contract_context=", ".join(_ctx_parts),
                        pricing_limits=_pl_out,
                        existing_overrides=_eff_overrides or None,
                        config=config,
                        source_type=source_type,
                        actor="auto_vision_ai",
                        vision_caller=vision_caller,
                        stage_caller=stage_caller,
                        reprice_with_stage2=not bool(defer_bpde_reprice),
                    )
                    _bpde_auto_meta = _auto_res.get("meta")
                    if _auto_res.get("ran") and _auto_res.get("overrides"):
                        _bpde_overrides_merged = _auto_res["overrides"]
                        _am = _auto_res.get("meta") or {}
                        total_in += int(_am.get("input_tokens") or 0)
                        total_out += int(_am.get("output_tokens") or 0)
                        total_cost = round(float(total_cost) + float(_am.get("cost_usd") or 0.0), 6)
                        total_lat += int(_am.get("latency_ms") or 0)
                        _pl_out = compute_pricing_limits(
                            source_type=source_type,
                            title=str(getattr(tender, "title", None) or ""),
                            main_category=str(getattr(tender, "main_category", None) or ""),
                            ao_detail=ao_detail,
                            dce_text=_dce_txt_all,
                            llm_evidence=s1_parsed.get("pricing_limits_evidence"),
                            bpde_overrides=_bpde_overrides_merged,
                            structured_tables=structured_tables,
                            grounded_cost=grounded_cost,
                            similarity_data=similarity_data,
                            is_closed_pending_award=(str(getattr(tender, "status", None) or "").lower() in ("closed", "cloture")),
                            deadline_at=getattr(tender, "deadline_at", None),
                            published_at=getattr(tender, "published_at", None),
                            target_margin_pct=target_margin_pct,
                        )
            built["report"]["pricing_limits"] = _pl_out
            # Anti-false-missing-BPDE guard: never let Stage 1 claim BPDE is absent if it exists in full OCR!
            if not (_pl_out.get("bpde_lines") or []) and _dce_txt_all:
                try:
                    from src.engine.v3.bpde_vision import find_bpde_pages_in_ocr_text
                    _found_bpde_pgs = find_bpde_pages_in_ocr_text(_dce_txt_all, max_pages=4)
                except Exception:
                    _found_bpde_pgs = []
                if _found_bpde_pgs:
                    _pl_out["bpde_present_but_unparsed_pages"] = _found_bpde_pgs
                    _dec_obj = built["report"].get("decision") if isinstance(built["report"].get("decision"), dict) else None
                    if _dec_obj is not None:
                        _pg_lbl = ", ".join(str(p) for p in _found_bpde_pgs)
                        _is_false_missing = lambda s: bool(
                            re.search(r"absence\s+du\s+bordereau|bpde\s+(?:absent|manquant|non\s+fourni)", str(s or ""), re.IGNORECASE)
                        )
                        _cbs = list(_dec_obj.get("critical_blockers") or [])
                        _new_cbs = []
                        for _cb in _cbs:
                            if isinstance(_cb, dict) and _is_false_missing(_cb.get("detail")):
                                _new_cbs.append({
                                    **_cb,
                                    "severity": "a_verifier",
                                    "source": "OCR_VERIFICATION_REQUIRED",
                                    "detail": (
                                        f"BPDE détecté dans le dossier (page(s) {_pg_lbl}) mais tableau OCR illisible — "
                                        "vérification visuelle requise (fausse alerte d'absence corrigée)."
                                    ),
                                })
                            else:
                                _new_cbs.append(_cb)
                        _dec_obj["critical_blockers"] = _new_cbs
                        _dec_obj["reasons_against_participation"] = [
                            r for r in (_dec_obj.get("reasons_against_participation") or []) if not _is_false_missing(r)
                        ]
            if (_pl_out.get("bpde_cost_rollup") or {}).get("complete"):
                built["report"]["commercial_analysis"] = sync_commercial_analysis_from_bpde(
                    built["report"].get("commercial_analysis"), _pl_out
                )
                built["report"]["grounded_cost"] = sync_grounded_cost_from_bpde(
                    built["report"].get("grounded_cost"), _pl_out
                )
            from src.engine.v3.reconcile import reconcile_v3_report
            built["report"] = reconcile_v3_report(built["report"], _pl_out)
        except Exception as _pl_exc:
            logger.exception("[v3.pipeline] pricing_limits / auto_bpde / reconcile failed: %s", _pl_exc)
            _bpde_auto_meta = None
            _bpde_overrides_merged = None
    # Deterministic G1–G10 release gates (Blueprint v3 Phase D — never auto-approved!)
    gate_results: Optional[Dict[str, Any]] = None
    if isinstance(built.get("report"), dict):
        try:
            from src.engine.v3.gates import evaluate_release_gates

            _skipped_files = list((dce_bundle or {}).get("files_skipped") or [])
            _unparsed_bpde_pgs = list((((built["report"].get("pricing_limits") or {}).get("bpde_present_but_unparsed_pages")) or []))
            _cov_for_gates = {
                "unread_zip_files": [d["filename"] for d in _doc_spans if not d["included_in_payload"]] + _skipped_files,
                "unsupported_files": [],
                "truncated_bpde_pages": _unparsed_bpde_pgs,
            }
            gate_results = evaluate_release_gates(
                built["report"],
                archive_coverage=_cov_for_gates,
                request_spans=request_spans,
                tenant_scoped=True,
                dce_wrapped_untrusted=True,
                human_approved=False,
            )
            built["report"]["release_gates"] = gate_results
        except Exception:
            gate_results = None

    return {
        **built,
        "dce_digest": dce_digest,
        "model": f"{m1}+{m2}" if m1 != m2 else m1,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "thinking_tokens": total_think,
        "cost_usd": total_cost,
        "latency_ms": total_lat,
        "bpde_overrides_merged": _bpde_overrides_merged,
        "bpde_auto_meta": _bpde_auto_meta,
        "request_spans": request_spans,
        "gate_results": gate_results,
        "publication_status": (gate_results or {}).get("publication_status", "DRAFT"),
        "snapshot_sha256": (gate_results or {}).get("snapshot_sha256"),
        "stage_metrics": {
            "stage1": {"model": m1, "in": s1_res["input_tokens"], "out": s1_res["output_tokens"], "cost_usd": s1_res["cost_usd"], "latency_ms": s1_res["latency_ms"], "finish_reason": s1_res.get("finish_reason")},
            "stage2": {"model": m2, "in": s2_res["input_tokens"], "out": s2_res["output_tokens"], "cost_usd": s2_res["cost_usd"], "latency_ms": s2_res["latency_ms"], "finish_reason": s2_res.get("finish_reason")},
            "request_spans": request_spans,
            **({"bpde_auto": _bpde_auto_meta} if _bpde_auto_meta else {}),
        },
    }


async def reprice_bpde_lines_with_stage2(
    *,
    bpde_lines: List[Dict[str, Any]],
    title: str,
    buyer_name: str,
    estimation_mad_ttc: Optional[float] = None,
    contract_context: str = "",
    config: Dict[str, Any],
    stage_caller: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Price ONLY unquoted verified BPDE rows using Stage 2 sourcing prompt (never overwrites user quotes)."""
    caller = stage_caller or _call_gemini_stage
    m2 = str(config.get("v3_stage2_model") or config.get("default_model") or "gemini-3.5-flash-lite")
    timeout_s = int(config.get("timeout_s") or 45)
    numbered = []
    for idx, bl in enumerate(bpde_lines, start=1):
        if not isinstance(bl, dict):
            continue
        numbered.append({
            "n": idx,
            "ref": bl.get("ref"),
            "designation": str(bl.get("designation") or "")[:160],
            "unit": bl.get("unit") or "U",
            "qty": bl.get("qty"),
            "existing_quote_pu_ht": bl.get("pu_ht") if bl.get("pu_source") == "manual_quote" else None,
        })
    to_price = [r for r in numbered if r["existing_quote_pu_ht"] is None and r.get("qty") is not None]
    if not to_price:
        return {"model": m2, "line_estimates": [], "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "latency_ms": 0}

    prompt_payload = (
        f"OBJET: {title}\n"
        f"ACHETEUR: {buyer_name}\n"
        f"CONTRAINTES: {contract_context[:800]}\n\n"
        f"LIGNES BPDE VERIFIEES A CHIFFRER (prix d'ACHAT unitaire HT marché marocain, hors marge, hors TVA, sans ancrage sur l'estimation MO):\n"
        f"{json.dumps(to_price, ensure_ascii=False)}"
    )
    res = await caller(
        system_instruction=build_stage2_pricing_system_prompt(),
        user_payload=prompt_payload,
        model=m2,
        max_output_tokens=int(config.get("v3_max_output_tokens_stage2") or 2200),
        temperature=0.1,
        timeout_s=timeout_s,
        config=config,
    )
    by_n = {r["n"]: r for r in to_price}
    estimates: List[Dict[str, Any]] = []
    for item in (res.get("parsed") or {}).get("lines") or []:
        if not isinstance(item, dict):
            continue
        n = item.get("n")
        if n not in by_n:
            continue
        likely = item.get("pu_ht_likely")
        if likely is None:
            continue
        try:
            pu_val = float(likely)
        except (TypeError, ValueError):
            continue
        if pu_val < 0:
            continue
        pu_min_raw = item.get("pu_ht_min")
        pu_max_raw = item.get("pu_ht_max")
        pu_min_v = round(float(pu_min_raw), 2) if isinstance(pu_min_raw, (int, float)) and pu_min_raw >= 0 else None
        pu_max_v = round(float(pu_max_raw), 2) if isinstance(pu_max_raw, (int, float)) and pu_max_raw >= 0 else None
        estimates.append({
            "ref": by_n[n]["ref"],
            "pu_ht": round(pu_val, 2),
            "pu_ht_min": pu_min_v,
            "pu_ht_max": pu_max_v,
            "pu_source": "ai_estimate",
            "basis": str(item.get("basis") or "")[:100],
            "confidence": str(item.get("confidence") or "faible"),
            "needs_quote": bool(item.get("needs_quote", True)),
        })
    return {
        "model": res.get("model") or m2,
        "line_estimates": estimates,
        "input_tokens": int(res.get("input_tokens") or 0),
        "output_tokens": int(res.get("output_tokens") or 0),
        "cost_usd": float(res.get("cost_usd") or 0.0),
        "latency_ms": int(res.get("latency_ms") or 0),
    }


async def run_v3_post_mortem_pipeline(
    *,
    ctx: Any,
    config: Dict[str, Any],
    session: Optional[Any] = None,
    tenant_id: Optional[Any] = None,
    user_email: Optional[str] = None,
    stage_caller: Optional[Callable[..., Any]] = None,
    search_caller: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Execute dedicated Post-Mortem Forensics pipeline (cost grounding/WBS + deterministic economics + single LLM synthesis)."""
    from src.engine.v3.cost_grounding import (
        compute_grounded_cost_scenarios,
        extract_cost_grounding_plan,
        ground_top_lines_via_web,
    )
    from src.engine.v3.post_mortem import (
        assemble_post_mortem_report,
        compute_post_mortem_economics,
        render_post_mortem_brief_markdown,
    )
    from src.engine.v3.prompts import build_post_mortem_system_prompt, build_post_mortem_user_payload

    caller = stage_caller or _call_gemini_stage
    cg_metrics: Dict[str, Any] = {}
    extra_in = extra_out = extra_lat = 0
    extra_cost = 0.0

    # Optional v3.1 Grounded Costing & WBS stage (runs automatically when enabled and not pre-populated)
    run_grounding = (
        getattr(ctx, "grounded_cost", None) is None
        and bool(config.get("cost_grounding_enabled", True))
        and session is not None
        and tenant_id is not None
    )
    if run_grounding:
        try:
            plan_res = await extract_cost_grounding_plan(
                title=str(getattr(ctx, "title", "") or ""),
                source_type=str(getattr(ctx, "source_type", "bdc") or "bdc"),
                line_items=list(getattr(ctx, "line_items", None) or []),
                dce_excerpts=list(getattr(ctx, "dce_excerpts", None) or []),
                config=config,
                stage_caller=caller,
            )
            plan = plan_res.get("plan") or {}
            extra_in += int(plan_res.get("input_tokens") or 0)
            extra_out += int(plan_res.get("output_tokens") or 0)
            extra_cost += float(plan_res.get("cost_usd") or 0.0)
            extra_lat += int(plan_res.get("latency_ms") or 0)

            ev_rows, web_exec, web_cached = await ground_top_lines_via_web(
                session,
                tenant_id=tenant_id,
                portal_id=int(getattr(ctx, "portal_id", 0)),
                plan=plan,
                line_items=list(getattr(ctx, "line_items", None) or []),
                config=config,
                created_by_email=user_email,
                search_caller=search_caller,
            )
            gc_summary = compute_grounded_cost_scenarios(
                line_items=list(getattr(ctx, "line_items", None) or []),
                plan=plan,
                evidence_rows=ev_rows,
                config=config,
                source_type=str(getattr(ctx, "source_type", "bdc") or "bdc"),
                title=str(getattr(ctx, "title", "") or ""),
                delivery_location=str(getattr(ctx, "buyer_city", None) or ""),
                tva_rate=float(getattr(ctx, "tva_rate", 20.0) or 20.0),
                comparable_p25_ttc=getattr(ctx, "comparable_p25_ttc", None),
                comparable_p50_ttc=getattr(ctx, "comparable_p50_ttc", None),
                comparable_p75_ttc=getattr(ctx, "comparable_p75_ttc", None),
                comparable_count=int(getattr(ctx, "comparable_count", 0) or 0),
                legacy_base_cost_ht=getattr(ctx, "our_total_cost_ht", None),
                legacy_estimation_source=str(getattr(ctx, "estimation_source", "none") or "none"),
                web_queries_executed=web_exec,
                web_queries_cached=web_cached,
                ao_estimation_mad=getattr(ctx, "ao_estimation_mad", None),
            )
            ctx = ctx.model_copy(update={"grounded_cost": gc_summary.model_dump()})
            cg_metrics = {
                "model": plan_res.get("model"),
                "in": extra_in,
                "out": extra_out,
                "cost_usd": round(extra_cost, 6),
                "latency_ms": extra_lat,
                "evidence_tier": gc_summary.overall_evidence_tier,
                "web_executed": web_exec,
                "web_cached": web_cached,
            }
        except Exception as cg_exc:
            logger.warning("[PostMortem] Cost grounding stage skipped: %s", cg_exc)

    econ = compute_post_mortem_economics(ctx)
    user_payload = build_post_mortem_user_payload(ctx, econ)
    model = str(config.get("v3_stage1_model") or config.get("default_model") or "gemini-3.5-flash-lite")
    temp = float(config.get("temperature") if config.get("temperature") is not None else 0.2)
    timeout_s = int(config.get("timeout_s") or 45)
    max_tokens = int(config.get("v3_max_output_tokens_stage1") or 2800)

    res = await caller(
        system_instruction=build_post_mortem_system_prompt(),
        user_payload=user_payload,
        model=model,
        max_output_tokens=max_tokens,
        temperature=temp,
        timeout_s=timeout_s,
        config=config,
    )
    llm_parsed = res.get("parsed") if isinstance(res.get("parsed"), dict) else {}
    report = assemble_post_mortem_report(
        ctx=ctx,
        econ=econ,
        llm_parsed=llm_parsed,
        model=model,
    )
    brief_md = render_post_mortem_brief_markdown(report)
    total_in = int(res.get("input_tokens") or 0) + extra_in
    total_out = int(res.get("output_tokens") or 0) + extra_out
    total_cost = round(float(res.get("cost_usd") or 0.0) + extra_cost, 6)
    total_lat = int(res.get("latency_ms") or 0) + extra_lat
    metrics: Dict[str, Any] = {
        "post_mortem": {
            "model": model,
            "in": int(res.get("input_tokens") or 0),
            "out": int(res.get("output_tokens") or 0),
            "cost_usd": round(float(res.get("cost_usd") or 0.0), 6),
            "latency_ms": int(res.get("latency_ms") or 0),
        }
    }
    if cg_metrics:
        metrics["cost_grounding"] = cg_metrics
    return {
        "report": report,
        "brief_markdown": brief_md,
        "economics": econ.model_dump(),
        "model": model,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "thinking_tokens": int(res.get("thinking_tokens") or 0),
        "cost_usd": total_cost,
        "latency_ms": total_lat,
        "stage_metrics": metrics,
    }
