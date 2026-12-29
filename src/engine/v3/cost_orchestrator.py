"""Unified Cost Calculation Orchestrator (v3.2) — Single Source of Truth for AO & BDC Costing.

Eliminates the split-brain between `ai_auto.py`, `server_run.py`, `pipeline.py`,
`cost_grounding.py`, and `bpde_line_grounder.py` by enforcing a single deterministic order:

1. Authoritative BPDE resolution FIRST (structured tables, BDC portal lines, AO Vision OCR)
   — never running cost grounding on a 1-line synthetic AO placeholder.
2. Enriched cost context assembly (active_profile.pricing_defaults + CPS staffing excerpts + scale tier).
3. Multi-tier per-line evidence resolution:
      Tier 1: manual_quote (this tender — IMMUTABLE)
      Tier 2: tenant_catalog_quote (cross-tender verified quote / catalog match)
      Tier 3A: web_wholesale_grounded (2-pass web search + wholesale/import channel bridge)
      Tier 3B: pdf_wbs_3d (PDF-grounded 3D WBS: Role x Seniority x Sourcing + scale tier)
      Tier 4: web_snippet_fallback (international/unverified snippet)
      Tier 5: ai_estimate (fallback — capped LOW confidence <= 35, flagged in Gate G2)
4. Authoritative write-back into `bpde_lines`, canonical Decimal rollup & indirects,
   one-way sync into `commercial_analysis` + `grounded_cost`, and final `reconcile_v3_report()`.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


# Authority rank (higher = stronger authority; manual_quote is strictly immutable)
PU_SOURCE_AUTHORITY: Dict[str, int] = {
    "manual_quote": 100,
    "tenant_catalog_quote": 85,
    "web_wholesale_grounded": 75,
    "pdf_wbs_3d": 72,
    "web_snippet_fallback": 45,
    "ai_estimate": 20,
    "": 0,
}

GROUNDED_PU_SOURCES = frozenset({
    "manual_quote",
    "tenant_catalog_quote",
    "web_wholesale_grounded",
    "pdf_wbs_3d",
})


def _norm_ref(ref: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(ref or "").upper())


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def build_cost_runtime_config(
    base_cfg: Optional[Dict[str, Any]],
    *,
    active_profile: Optional[Any] = None,
    tender: Optional[Any] = None,
    ao_detail: Optional[Any] = None,
    source_type: str = "ao",
) -> Dict[str, Any]:
    """Merge `active_profile.pricing_defaults` and tender metadata into a fresh cost config dict."""
    cfg: Dict[str, Any] = dict(base_cfg or {})

    # Default wholesale channel bridge ON unless explicitly disabled
    if "apply_wholesale_channel_bridge" not in cfg:
        cfg["apply_wholesale_channel_bridge"] = True

    # Merge active_profile.pricing_defaults (supports Pydantic BaseModel or dict)
    if active_profile is not None:
        pd = getattr(active_profile, "pricing_defaults", None)
        if pd is None and isinstance(active_profile, dict):
            pd = active_profile.get("pricing_defaults")
        pd_dict: Dict[str, Any] = {}
        if pd is not None:
            if hasattr(pd, "model_dump"):
                pd_dict = pd.model_dump(exclude_none=True)
            elif isinstance(pd, dict):
                pd_dict = {k: v for k, v in pd.items() if v is not None}
            elif hasattr(pd, "__dict__"):
                pd_dict = {k: v for k, v in vars(pd).items() if v is not None}

        for key in (
            "internal_roles",
            "certifications",
            "role_rate_card_ht",
            "tjm_utilization_rate",
            "tjm_overhead_pct",
            "wholesale_discount_overrides",
            "apply_wholesale_channel_bridge",
            "logistics_pct",
            "logistics_min_mad",
            "default_margin_pct",
        ):
            if key in pd_dict and pd_dict[key] not in (None, [], {}):
                if key not in cfg or cfg.get(key) in (None, [], {}):
                    cfg[key] = pd_dict[key]

        # Sector resolution: explicit cfg > profile.pricing_defaults.sector > profile.sector > tender.main_category
        if not cfg.get("sector"):
            prof_sector = (
                pd_dict.get("sector")
                or getattr(active_profile, "sector", None)
                or (active_profile.get("sector") if isinstance(active_profile, dict) else None)
            )
            if prof_sector:
                cfg["sector"] = str(prof_sector)

    if not cfg.get("sector") and tender is not None:
        mc = getattr(tender, "main_category", None)
        if mc:
            cfg["sector"] = str(mc)

    if ao_detail is not None and not cfg.get("ao_estimation_mad"):
        est = _safe_float(getattr(ao_detail, "estimation_mad", None))
        if est and est > 0:
            cfg["ao_estimation_mad"] = est

    cfg["source_type"] = str(source_type or "ao").lower()
    return cfg


def extract_structured_tables_from_archive(
    raw_archive_result: Optional[Any] = None,
    dce_bundle: Optional[Dict[str, Any]] = None,
) -> List[List[List[str]]]:
    """Collect structured tables (from Excel/DOCX/PDF extractors) for deterministic BPDE parsing."""
    tables: List[List[List[str]]] = []
    if raw_archive_result is not None:
        for fobj in (getattr(raw_archive_result, "files", None) or []):
            ftables = getattr(fobj, "tables", None)
            if isinstance(ftables, list):
                for tbl in ftables:
                    if isinstance(tbl, list) and tbl:
                        tables.append(tbl)
    if not tables and isinstance(dce_bundle, dict):
        for finc in (dce_bundle.get("files_included") or []):
            if isinstance(finc, dict) and isinstance(finc.get("tables"), list):
                for tbl in finc["tables"]:
                    if isinstance(tbl, list) and tbl:
                        tables.append(tbl)
    return tables


def extract_non_synthetic_portal_line_items(
    tender: Optional[Any],
    *,
    source_type: str = "ao",
) -> List[Dict[str, Any]]:
    """Return portal `tender.line_items` ONLY when they are real lines (never a 1-row AO placeholder)."""
    from src.engine.v3.pricing_limits import is_synthetic_ao_placeholder_line_items

    raw_items = list(getattr(tender, "line_items", None) or []) if tender is not None else []
    if not raw_items:
        return []
    title = str(getattr(tender, "title", None) or "")
    if str(source_type or "ao").lower() == "ao" and is_synthetic_ao_placeholder_line_items(raw_items, title=title):
        return []

    out: List[Dict[str, Any]] = []
    for i, it in enumerate(raw_items, start=1):
        if isinstance(it, dict):
            out.append({
                "ref": str(it.get("ref") or it.get("item_order") or i),
                "item_order": int(it.get("item_order") or i),
                "designation": str(it.get("designation") or ""),
                "technical_specs": str(it.get("technical_specs") or it.get("description") or "").strip()[:240] or None,
                "qty": _safe_float(it.get("qty") if it.get("qty") is not None else it.get("quantity")),
                "quantity": _safe_float(it.get("quantity") if it.get("quantity") is not None else it.get("qty")),
                "unit": it.get("unit"),
            })
        else:
            q = _safe_float(getattr(it, "quantity", None))
            out.append({
                "ref": str(getattr(it, "item_order", None) or i),
                "item_order": int(getattr(it, "item_order", None) or i),
                "designation": str(getattr(it, "designation", None) or ""),
                "technical_specs": str(
                    getattr(it, "technical_specs", None) or getattr(it, "description", None) or ""
                ).strip()[:240] or None,
                "qty": q,
                "quantity": q,
                "unit": getattr(it, "unit", None),
            })
    return out


def apply_grounded_line_costs_to_bpde(
    bpde_lines: List[Dict[str, Any]],
    *,
    grounded_cost: Optional[Dict[str, Any]] = None,
    bpde_line_plans: Optional[Dict[str, Any]] = None,
    existing_overrides: Optional[List[Dict[str, Any]]] = None,
    actor: str = "cost_orchestrator",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Promote Tier 1..4 grounded unit prices directly into authoritative BPDE overrides.

    Guarantees:
    - `manual_quote` (Tier 1) is strictly immutable and never overwritten.
    - Tier 2 (`tenant_catalog_quote`), Tier 3A (`web_wholesale_grounded`), and Tier 3B (`pdf_wbs_3d`)
      overwrite blind `ai_estimate` guesses and feed directly into `bpde_cost_rollup`.
    - Returns `(merged_overrides, stats_dict)`.
    """
    from datetime import datetime, timezone

    now_iso = datetime.now(timezone.utc).isoformat()

    # Index existing overrides (especially immutable manual_quote & manual_user)
    ov_by_key: Dict[str, Dict[str, Any]] = {}
    for ov in (existing_overrides or []):
        if isinstance(ov, dict) and ov.get("ref") is not None:
            k = _norm_ref(ov.get("ref"))
            if k:
                ov_by_key[k] = dict(ov)

    # Index grounded_cost lines by ref AND by item_order
    gc_by_ref: Dict[str, Dict[str, Any]] = {}
    gc_by_order: Dict[int, Dict[str, Any]] = {}
    for gl in ((grounded_cost or {}).get("lines") or []):
        if not isinstance(gl, dict):
            continue
        rk = _norm_ref(gl.get("ref"))
        if rk:
            gc_by_ref[rk] = gl
        io = gl.get("item_order")
        if io is not None:
            try:
                gc_by_order[int(io)] = gl
            except (TypeError, ValueError):
                pass

    # Index PDF-grounded 3D WBS line plans by normalized ref
    plans_by_ref: Dict[str, Dict[str, Any]] = {}
    for pk, pv in (bpde_line_plans or {}).items():
        if isinstance(pv, dict):
            nk = _norm_ref(pk or pv.get("ref"))
            if nk:
                plans_by_ref[nk] = pv

    merged: List[Dict[str, Any]] = []
    seen_keys = set()
    counts_by_source: Dict[str, int] = {}

    for idx, bl in enumerate(bpde_lines or [], start=1):
        if not isinstance(bl, dict):
            continue
        ref = str(bl.get("ref") or idx)
        k = _norm_ref(ref) or str(idx)
        seen_keys.add(k)
        prev_ov = ov_by_key.get(k) or {}
        qty = _safe_float(prev_ov.get("qty") if prev_ov.get("qty") is not None else bl.get("qty"))

        row: Dict[str, Any] = dict(prev_ov)
        row.setdefault("ref", ref)
        row["designation"] = str(prev_ov.get("designation") or bl.get("designation") or "")[:240]
        row["unit"] = prev_ov.get("unit") or bl.get("unit")
        if qty is not None:
            row["qty"] = qty
        if bl.get("page") is not None and row.get("page") is None:
            row["page"] = bl.get("page")
        if bl.get("tva_rate") is not None and row.get("tva_rate") is None:
            row["tva_rate"] = bl.get("tva_rate")

        # Tier 1: Immutable manual supplier quote
        cur_src = str(row.get("pu_source") or bl.get("pu_source") or "").lower()
        cur_pu = _safe_float(row.get("pu_ht") if row.get("pu_ht") is not None else bl.get("pu_ht"))
        if cur_src == "manual_quote" and cur_pu is not None and cur_pu >= 0:
            row["pu_ht"] = cur_pu
            row["pu_source"] = "manual_quote"
            counts_by_source["manual_quote"] = counts_by_source.get("manual_quote", 0) + 1
            merged.append(row)
            continue

        # Collect candidate unit prices from grounded_cost & bpde_line_plans
        candidates: List[Tuple[int, str, float, Optional[float], Optional[float], str]] = []
        eff_qty = qty if (qty is not None and qty > 0) else 1.0

        gl = gc_by_ref.get(k) or gc_by_order.get(idx)
        if isinstance(gl, dict):
            g_base = _safe_float(gl.get("base_cost_ht"))
            g_low = _safe_float(gl.get("low_cost_ht"))
            g_high = _safe_float(gl.get("high_cost_ht"))
            g_tier = str(gl.get("evidence_tier") or "").upper()
            g_note = str(gl.get("formula_note") or "")
            g_web = list(gl.get("web_sources") or [])
            if g_base is not None and g_base > 0:
                pu_g = round(g_base / eff_qty, 2)
                pu_lo = round(g_low / eff_qty, 2) if (g_low is not None and g_low > 0) else None
                pu_hi = round(g_high / eff_qty, 2) if (g_high is not None and g_high > 0) else None
                has_verified_catalog = any(
                    isinstance(ws, dict) and str(ws.get("verification_status") or "").upper() in ("VERIFIED_QUOTE", "USER_QUOTE")
                    for ws in g_web
                )
                has_grounded_web = any(
                    isinstance(ws, dict) and str(ws.get("verification_status") or "").upper() == "GROUNDED_WEB"
                    for ws in g_web
                )
                if g_tier == "TENANT_CATALOG_QUOTE" or has_verified_catalog:
                    candidates.append((PU_SOURCE_AUTHORITY["tenant_catalog_quote"], "tenant_catalog_quote", pu_g, pu_lo, pu_hi, g_note or "Catalogue devis vérifié (inter-dossiers)"))
                elif g_tier in ("SUPPLIER_QUOTE", "GROUNDED_WEB", "WEB_WHOLESALE") or has_grounded_web:
                    candidates.append((PU_SOURCE_AUTHORITY["web_wholesale_grounded"], "web_wholesale_grounded", pu_g, pu_lo, pu_hi, g_note or "Prix web gros/import vérifié"))
                elif g_tier in ("WEB_SNIPPET", "INTERNATIONAL_FALLBACK") or g_web:
                    candidates.append((PU_SOURCE_AUTHORITY["web_snippet_fallback"], "web_snippet_fallback", pu_g, pu_lo, pu_hi, g_note or "Référence web indicative"))
                elif g_tier not in ("", "AI_BPDE_ESTIMATE") and gl.get("wbs_tasks"):
                    candidates.append((PU_SOURCE_AUTHORITY["pdf_wbs_3d"] - 2, "pdf_wbs_3d", pu_g, pu_lo, pu_hi, g_note or "WBS 3D estimé"))

        # Tier 3B: PDF-grounded 3D WBS line plan (from analyze_all_bpde_lines_from_pdfs)
        pl = plans_by_ref.get(k)
        if isinstance(pl, dict):
            p_pu = _safe_float(pl.get("pu_ht_base"))
            if p_pu is None:
                p_tot = _safe_float(pl.get("line_total_base_ht"))
                if p_tot is not None and p_tot > 0:
                    p_pu = round(p_tot / eff_qty, 2)
            if p_pu is not None and p_pu > 0:
                p_lo = _safe_float(pl.get("pu_ht_low"))
                p_hi = _safe_float(pl.get("pu_ht_high"))
                if p_lo is None and _safe_float(pl.get("line_total_low_ht")):
                    p_lo = round(float(pl["line_total_low_ht"]) / eff_qty, 2)
                if p_hi is None and _safe_float(pl.get("line_total_high_ht")):
                    p_hi = round(float(pl["line_total_high_ht"]) / eff_qty, 2)
                jh = _safe_float(pl.get("total_jh_base"))
                p_note = f"WBS PDF 3D ({jh:g} JH)" if jh else "WBS PDF 3D (CPS)"
                candidates.append((PU_SOURCE_AUTHORITY["pdf_wbs_3d"], "pdf_wbs_3d", round(p_pu, 2), p_lo, p_hi, p_note))

        # Existing non-manual estimate fallback (Tier 5)
        if cur_pu is not None and cur_pu > 0:
            eff_src = cur_src if cur_src in PU_SOURCE_AUTHORITY else "ai_estimate"
            candidates.append((
                PU_SOURCE_AUTHORITY.get(eff_src, 20),
                eff_src,
                cur_pu,
                _safe_float(row.get("pu_ht_min") if row.get("pu_ht_min") is not None else bl.get("pu_ht_min")),
                _safe_float(row.get("pu_ht_max") if row.get("pu_ht_max") is not None else bl.get("pu_ht_max")),
                str(row.get("note") or bl.get("note") or "Estimation IA à confirmer"),
            ))

        if candidates:
            candidates.sort(key=lambda c: c[0], reverse=True)
            _, win_src, win_pu, win_lo, win_hi, win_note = candidates[0]
            row["pu_ht"] = win_pu
            if win_lo is not None:
                row["pu_ht_min"] = win_lo
            if win_hi is not None:
                row["pu_ht_max"] = win_hi
            row["pu_source"] = win_src
            row["note"] = win_note[:240]
            row["verified_by"] = row.get("verified_by") or actor
            row["verified_at"] = now_iso
            counts_by_source[win_src] = counts_by_source.get(win_src, 0) + 1
        else:
            counts_by_source["unpriced"] = counts_by_source.get("unpriced", 0) + 1

        merged.append(row)

    # Preserve any extra manual overrides whose refs were not in bpde_lines
    for k, ov in ov_by_key.items():
        if k not in seen_keys:
            merged.append(ov)

    stats = {
        "total_lines": len(bpde_lines or []),
        "by_source": counts_by_source,
        "grounded_lines": sum(counts_by_source.get(s, 0) for s in GROUNDED_PU_SOURCES),
    }
    return merged, stats


async def run_unified_cost_orchestration(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    tender: Any,
    source_type: str,
    ao_detail: Optional[Any],
    dce_bundle: Optional[Dict[str, Any]],
    report_v3: Dict[str, Any],
    similarity_data: Optional[Dict[str, Any]] = None,
    active_profile: Optional[Any] = None,
    base_cfg: Optional[Dict[str, Any]] = None,
    existing_overrides: Optional[List[Dict[str, Any]]] = None,
    existing_line_plans: Optional[Dict[str, Any]] = None,
    raw_archive_result: Optional[Any] = None,
    target_margin_pct: Optional[float] = None,
    created_by_email: Optional[str] = None,
    stage_caller: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
    search_caller: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Run the unified post-BPDE cost calculation pipeline and synchronize `report_v3` in-place.

    Called identically by both `ai_auto.py` and `server_run.py` so every run gets:
    - Authoritative BPDE lines (never a 1-line synthetic AO placeholder)
    - Active tenant profile 3D rate cards + CPS staffing excerpts + scale tier
    - Cross-tender Tier-2 quote lookup + 2-pass wholesale web grounding + PDF 3D WBS
    - Authoritative write-back into `bpde_lines` -> `compute_pricing_limits` -> `reconcile_v3_report`
    """
    from src.engine.v3.bpde_line_grounder import (
        analyze_all_bpde_lines_from_pdfs,
        attach_bpde_line_plans_to_grounded_cost,
    )
    from src.engine.v3.cost_grounding import (
        compute_grounded_cost_scenarios,
        extract_cost_grounding_plan,
        ground_top_lines_via_web,
        select_high_signal_dce_excerpts,
    )
    from src.engine.v3.pricing_limits import (
        compute_pricing_limits,
        sync_commercial_analysis_from_bpde,
        sync_grounded_cost_from_bpde,
    )
    from src.engine.v3.rate_cards import extract_cps_staffing_excerpts
    from src.engine.v3.reconcile import reconcile_v3_report

    t0 = time.perf_counter()
    cost_cfg = build_cost_runtime_config(
        base_cfg,
        active_profile=active_profile,
        tender=tender,
        ao_detail=ao_detail,
        source_type=source_type,
    )
    structured_tables = extract_structured_tables_from_archive(raw_archive_result, dce_bundle)

    # 1. Resolve authoritative BPDE lines (already extracted by pipeline/tables/Vision, or BDC portal lines)
    pl_cur = report_v3.get("pricing_limits") if isinstance(report_v3.get("pricing_limits"), dict) else {}
    auth_bpde: List[Dict[str, Any]] = [
        dict(b) for b in (pl_cur.get("bpde_lines") or []) if isinstance(b, dict)
    ]
    if not auth_bpde:
        auth_bpde = extract_non_synthetic_portal_line_items(tender, source_type=source_type)

    if not auth_bpde:
        return {
            "report": report_v3,
            "bpde_overrides_merged": list(existing_overrides or []),
            "bpde_line_plans": dict(existing_line_plans or {}),
            "metrics": {"status": "skipped_no_bpde_lines", "latency_ms": 0},
        }

    # Build normalized line items for cost_grounding
    li_dicts = [
        {
            "item_order": i,
            "ref": str(b.get("ref") or i),
            "designation": str(b.get("designation") or ""),
            "technical_specs": str(b.get("technical_specs") or b.get("note") or "").strip()[:240] or None,
            "quantity": float(_safe_float(b.get("qty") if b.get("qty") is not None else b.get("quantity")) or 1.0),
            "unit": b.get("unit"),
        }
        for i, b in enumerate(auth_bpde, start=1)
    ]

    # 2. Gather high-signal DCE + CPS staffing excerpts
    dce_excerpts = select_high_signal_dce_excerpts(dce_bundle, max_excerpts=8, snippet_chars=900)
    staffing_excerpts = extract_cps_staffing_excerpts(dce_bundle, max_excerpts=4, snippet_chars=900)
    combined_excerpts = list(dce_excerpts) + [s for s in staffing_excerpts if s not in dce_excerpts]
    dce_all_txt = "\n".join(str(f.get("text") or "") for f in ((dce_bundle or {}).get("files_included") or []))

    # 3. Run cost_grounding plan + Tier-2 cross-tender catalog / Tier-3A live web search
    cg_metrics: Dict[str, Any] = {}
    grounded_cost_pre: Optional[Dict[str, Any]] = None
    if bool(cost_cfg.get("cost_grounding_enabled", True)):
        try:
            plan_res = await extract_cost_grounding_plan(
                title=str(getattr(tender, "title", None) or ""),
                source_type=source_type,
                line_items=li_dicts,
                dce_excerpts=combined_excerpts,
                config=cost_cfg,
                stage_caller=stage_caller,
            )
            plan = plan_res.get("plan") or {"lines": []}
            ev_rows, w_exec, w_cached = await ground_top_lines_via_web(
                session,
                tenant_id=tenant_id,
                portal_id=int(portal_id),
                plan=plan,
                line_items=li_dicts,
                config=cost_cfg,
                created_by_email=created_by_email,
                search_caller=search_caller,
            )
            sim_amts = sorted(
                float(a.get("amount_ttc") or a.get("amount") or 0)
                for a in ((similarity_data or {}).get("similar_awards") or [])
                if float(a.get("amount_ttc") or a.get("amount") or 0) > 0
            )
            p25 = sim_amts[len(sim_amts) // 4] if len(sim_amts) >= 3 else None
            p50 = sim_amts[len(sim_amts) // 2] if len(sim_amts) >= 3 else None
            p75 = sim_amts[(len(sim_amts) * 3) // 4] if len(sim_amts) >= 3 else None
            grounded_cost_pre = compute_grounded_cost_scenarios(
                line_items=li_dicts,
                plan=plan,
                evidence_rows=ev_rows,
                config=cost_cfg,
                source_type=source_type,
                title=str(getattr(tender, "title", None) or ""),
                delivery_location=str(
                    getattr(tender, "execution_place", None) or getattr(tender, "delivery_location", None) or ""
                ),
                comparable_count=len(sim_amts),
                comparable_p25_ttc=p25,
                comparable_p50_ttc=p50,
                comparable_p75_ttc=p75,
                web_queries_executed=w_exec,
                web_queries_cached=w_cached,
                ao_estimation_mad=_safe_float(getattr(ao_detail, "estimation_mad", None)) if ao_detail else None,
                ao_caution_provisoire_mad=_safe_float(getattr(ao_detail, "caution_provisoire_mad", None)) if ao_detail else None,
                dce_text=dce_all_txt,
            ).model_dump()
            cg_metrics = {
                "model": plan_res.get("model"),
                "in": int(plan_res.get("input_tokens") or 0),
                "out": int(plan_res.get("output_tokens") or 0),
                "cost_usd": round(float(plan_res.get("cost_usd") or 0.0), 6),
                "latency_ms": int(plan_res.get("latency_ms") or 0),
                "web_executed": w_exec,
                "web_cached": w_cached,
            }
        except Exception as exc:
            logger.warning("[cost_orchestrator] cost_grounding failed for #%s: %s", portal_id, exc)

    # 4. Run Tier-3B PDF-grounded 3D WBS across BPDE lines (forwarding source_type, sector, estimation_mad)
    bpde_line_plans_merged: Dict[str, Any] = dict(existing_line_plans or {})
    blp_metrics: Dict[str, Any] = {}
    if dce_bundle and ((dce_bundle.get("files_included") or [])):
        try:
            bpde_line_plans_merged, blp_metrics = await analyze_all_bpde_lines_from_pdfs(
                dce_bundle=dce_bundle,
                bpde_lines=auth_bpde,
                existing_plans=bpde_line_plans_merged,
                title=str(getattr(tender, "title", None) or ""),
                config=cost_cfg,
                source_type=source_type,
                sector=str(cost_cfg.get("sector") or ""),
                estimation_mad=_safe_float(cost_cfg.get("ao_estimation_mad")),
                staffing_excerpts=staffing_excerpts,
                max_lines=int(cost_cfg.get("bpde_pdf_max_lines") or 20),
                stage_caller=stage_caller,
            )
        except Exception as exc:
            logger.warning("[cost_orchestrator] bpde_line_grounder failed for #%s: %s", portal_id, exc)

    # 5. Promote grounded per-line unit prices directly into authoritative bpde_overrides (Tier 1..5)
    bpde_overrides_merged, merge_stats = apply_grounded_line_costs_to_bpde(
        auth_bpde,
        grounded_cost=grounded_cost_pre,
        bpde_line_plans=bpde_line_plans_merged,
        existing_overrides=existing_overrides,
    )

    # 6. Recompute canonical pricing_limits (exact Decimal + canonical indirects + mixed TVA + Art. 44)
    new_pl = compute_pricing_limits(
        source_type=source_type,
        title=str(getattr(tender, "title", None) or ""),
        main_category=str(getattr(tender, "main_category", None) or ""),
        ao_detail=ao_detail,
        dce_text=dce_all_txt,
        llm_evidence=(report_v3.get("_stage1_pricing_evidence") if isinstance(report_v3.get("_stage1_pricing_evidence"), dict) else None),
        bpde_overrides=bpde_overrides_merged,
        structured_tables=structured_tables or None,
        grounded_cost=grounded_cost_pre,
        similarity_data=similarity_data,
        is_closed_pending_award=(str(getattr(tender, "status", None) or "").lower() in ("closed", "cloture")),
        deadline_at=getattr(tender, "deadline_at", None),
        published_at=getattr(tender, "published_at", None),
        target_margin_pct=target_margin_pct,
        logistics_pct=_safe_float(cost_cfg.get("logistics_pct") or cost_cfg.get("transport_pct")),
        logistics_min_mad=_safe_float(cost_cfg.get("logistics_min_mad") or cost_cfg.get("transport_min_mad")),
    )

    # 7. Single-source sync: pricing_limits -> commercial_analysis -> grounded_cost -> reconcile
    report_v3["pricing_limits"] = new_pl
    if grounded_cost_pre is not None:
        report_v3["grounded_cost"] = grounded_cost_pre

    if (new_pl.get("bpde_cost_rollup") or {}).get("complete"):
        report_v3["commercial_analysis"] = sync_commercial_analysis_from_bpde(
            report_v3.get("commercial_analysis"), new_pl
        )
        report_v3["grounded_cost"] = sync_grounded_cost_from_bpde(
            report_v3.get("grounded_cost"), new_pl
        )

    if bpde_line_plans_merged:
        report_v3["grounded_cost"] = attach_bpde_line_plans_to_grounded_cost(
            report_v3.get("grounded_cost"), bpde_line_plans_merged
        )

    report_v3 = reconcile_v3_report(report_v3, new_pl)

    return {
        "report": report_v3,
        "bpde_overrides_merged": bpde_overrides_merged,
        "bpde_line_plans": bpde_line_plans_merged,
        "metrics": {
            "status": "ok",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "cost_grounding": cg_metrics,
            "bpde_line_pdf": blp_metrics,
            "merge_stats": merge_stats,
        },
    }
