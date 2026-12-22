"""Unified read-only Radar & BDC/AO dossier query tools for Moustashar AI.

Keeps Live Voice lean (~15 tools total instead of 34) while giving BOTH Live Voice and
Text Chat full access to:
- Every Radar/Analytics page (`market_pulse`, `opportunities`, `buyers_ranking`, `active_buyers`,
  `buyer_detail` with year/Art. 91 cap, `competitors_ranking`, `competitor_detail`,
  `seasonality`, `sector_overview`, `ao_awards`, `data_quality`, `award_detail`).
- Every BDC/AO dossier surface (`overview`, `ai_analysis`, `preparation`, `ao_detail`,
  `deliverables`, `search_tenders`).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, func, or_, select

from src.models.preparation import TenderPreparation
from src.models.tender import AoDetail, Buyer, LineItem, Tender

logger = logging.getLogger(__name__)

_PLACEHOLDER_WINNERS = {
    "infructueux",
    "-",
    "none",
    "non précisé",
    "non precise",
    "attribué (voir avis ao)",
    "attribue (voir avis ao)",
}


def _is_real_winner(name: Any) -> bool:
    s = str(name or "").strip().lower()
    return bool(s) and s not in _PLACEHOLDER_WINNERS and "voir avis" not in s


def _trim_dict_list(items: Any, limit: int, keys: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for raw in (items or [])[: max(1, limit)]:
        if not isinstance(raw, dict):
            continue
        if keys:
            out.append({k: raw[k] for k in keys if k in raw and raw[k] is not None})
        else:
            out.append({k: v for k, v in raw.items() if v is not None})
    return out


class QueryRadarDataArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view: Literal[
        "market_pulse",
        "opportunities",
        "buyers_ranking",
        "active_buyers",
        "buyer_detail",
        "competitors_ranking",
        "competitor_detail",
        "seasonality",
        "sector_overview",
        "ao_awards",
        "data_quality",
        "award_detail",
    ] = Field(description="Which Radar / Analytics view to read.")
    source_type: Literal["all", "bdc", "ao"] = Field(default="all")
    query: Optional[str] = Field(
        default=None,
        max_length=200,
        description="Buyer name, competitor name, keyword, or award_id depending on view.",
    )
    year: Optional[int] = Field(default=None, ge=2020, le=2035, description="Filter by calendar year (e.g. 2023).")
    months: Optional[int] = Field(default=None, ge=1, le=60)
    window_months: int = Field(default=12, ge=6, le=24)
    mode: Optional[Literal["rolling", "overall", "year", "active"]] = None
    level: Optional[Literal["segment", "sector", "category", "region"]] = None
    nature: Optional[str] = Field(default=None, max_length=64)
    limit: int = Field(default=8, ge=1, le=20)


class GetDossierDataArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view: Literal[
        "overview",
        "ai_analysis",
        "preparation",
        "ao_detail",
        "deliverables",
        "search_tenders",
    ] = Field(description="Which BDC/AO dossier section or search view to read.")
    portal_id: Optional[int] = Field(default=None, description="Defaults to active tender when omitted.")
    query: Optional[str] = Field(default=None, max_length=200, description="Keyword/buyer/city for search_tenders.")
    source_type: Literal["all", "bdc", "ao"] = Field(default="all")
    status: Literal["active", "closed", "all"] = Field(default="active")
    section: Optional[str] = Field(
        default=None,
        max_length=64,
        description="Optional AI analysis section (verdict, pricing, risks, documents, qa, executive_summary).",
    )
    limit: int = Field(default=6, ge=1, le=15)


async def tool_query_radar_data(ctx: Any, args: QueryRadarDataArgs) -> Dict[str, Any]:
    """Unified read-only gateway to all Bergag Radar & Analytics engines (indicatif)."""
    from src.engine.buyer_radar import BuyerRadar
    from src.engine.competitor_radar import CompetitorRadar

    view = args.view
    st = args.source_type or "all"
    q = (args.query or "").strip() or None
    lim = max(1, min(20, int(args.limit)))
    ref = f"radar:{view}:{st}:{args.year or 'all'}:{(q or '')[:40]}"
    ctx.retrieved_source_refs.add(ref)

    buyer_radar = BuyerRadar(ctx.session)
    comp_radar = CompetitorRadar(ctx.session)

    try:
        if view == "market_pulse":
            from src.core.redis_bus import get_cached_json
            cached = await get_cached_json("bergag:market_pulse")
            if isinstance(cached, dict):
                return {"found": True, "view": view, "source": "cache", "data": cached, "label": "indicatif"}
            act_bdc = int((await ctx.session.execute(select(func.count(Tender.portal_id)).where(Tender.status == "active", Tender.source_type == "bdc"))).scalar() or 0)
            act_ao = int((await ctx.session.execute(select(func.count(Tender.portal_id)).where(Tender.status == "active", Tender.source_type == "ao"))).scalar() or 0)
            from src.models.tender import Award
            aw_cnt = int((await ctx.session.execute(select(func.count(Award.id)))).scalar() or 0)
            return {
                "found": True,
                "view": view,
                "active_bdc": act_bdc,
                "active_ao": act_ao,
                "total_awards": aw_cnt,
                "label": "indicatif",
            }

        if view == "opportunities":
            from src.engine.radar_opportunities import get_radar_opportunities
            eff_st = "ao" if st == "ao" else "bdc"
            eff_mode = args.mode or ("year" if args.year else "rolling")
            eff_level = args.level or "sector"
            win_m = 6 if args.window_months <= 6 else (24 if args.window_months >= 24 else 12)
            # Load active profile if available
            active_profile = None
            if getattr(ctx, "active_profile_slug", None):
                try:
                    from src.engine.profile_loader import load_profile
                    active_profile = load_profile(ctx.active_profile_slug, tenant_id=ctx.tenant_id)
                except Exception:
                    active_profile = None
            res = await asyncio.wait_for(
                get_radar_opportunities(
                    ctx.session,
                    profile=active_profile,
                    source_type=eff_st,
                    window_months=win_m,
                    mode=eff_mode,
                    year=args.year,
                    level=eff_level,
                    scope="profile" if active_profile is not None else "all",
                    search_query=q,
                ),
                timeout=12.0,
            )
            niches = []
            for n in (res.get("niches") or [])[:lim]:
                k = n.get("kpis") or {}
                niches.append({
                    "id": n.get("id"),
                    "label": n.get("label"),
                    "verdict": n.get("verdict"),
                    "score": n.get("score"),
                    "n_awards": k.get("n"),
                    "volume_mad": k.get("v"),
                    "median_mad": k.get("p50"),
                    "avg_bidders": k.get("q_mean"),
                    "growth_v": k.get("growth_v"),
                    "hhi": k.get("hhi"),
                    "timing": n.get("timing"),
                })
            return {
                "found": bool(niches),
                "view": view,
                "source_type": eff_st,
                "mode": eff_mode,
                "year": args.year,
                "level": eff_level,
                "niches": niches,
                "meta": {k: (res.get("meta") or {}).get(k) for k in ("total_awards", "window_months", "scope", "computed_at")},
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "active_buyers":
            rows = await buyer_radar.get_active_target_buyers(
                source_type=st,
                nature=args.nature,
                buyer_keyword=q,
                limit=lim,
            )
            return {
                "found": bool(rows),
                "view": view,
                "source_type": st,
                "buyers": _trim_dict_list(rows, lim, ["buyer_name", "active_count", "historical_count", "historical_total_mad", "latest_deadline", "art91_status"]),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "buyers_ranking":
            eff_st = st if st in ("bdc", "ao") else "bdc"
            res = await buyer_radar.get_buyer_spending_velocity(
                year=args.year,
                months=args.months,
                buyer_keyword=q,
                nature=args.nature,
                limit=lim,
                source_type=eff_st,
            )
            items = res if isinstance(res, list) else (res.get("buyers") or res.get("items") or [])
            return {
                "found": bool(items),
                "view": view,
                "source_type": eff_st,
                "year": args.year,
                "buyers": _trim_dict_list(items, lim, ["buyer_name", "total_mad", "bdc_count", "contracts_count", "ytd_spend_mad", "cap_pct", "remaining_cap_mad", "alert_level", "avg_devis"]),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "buyer_detail":
            if not q:
                return {"found": False, "view": view, "error": "Précisez le nom de l'acheteur dans `query`."}
            dossier = await buyer_radar.get_buyer_dossier(
                buyer_name=q,
                year=args.year,
                source_type=st,
            )
            top_w_clean = [
                w for w in (dossier.get("top_winners") or [])
                if _is_real_winner(w.get("winner_name") or w.get("name"))
            ][:6]
            ctx.collected_citations.append({
                "source_type": "radar",
                "source_ref": ref,
                "page_or_article": f"Radar Acheteur · {q[:48]}" + (f" ({args.year})" if args.year else ""),
                "excerpt_preview": f"Dossier acheteur {dossier.get('buyer_name') or q} (type={st}, année={args.year or 'toutes'}).",
                "verification_status": "INDICATIF",
                "verified": False,
            })
            return {
                "found": bool(dossier.get("found", True)),
                "view": view,
                "buyer_name": dossier.get("buyer_name") or q,
                "source_type": st,
                "year": args.year,
                "summary": dossier.get("summary") or dossier.get("kpis"),
                "art91_cap": dossier.get("art91") or dossier.get("art91_status") or dossier.get("cap_status"),
                "concentration": dossier.get("concentration"),
                "yearly_breakdown": _trim_dict_list(dossier.get("yearly_breakdown") or dossier.get("by_year"), 6),
                "monthly_breakdown": _trim_dict_list(dossier.get("monthly_breakdown") or dossier.get("monthly"), 12),
                "top_winners_named": _trim_dict_list(top_w_clean, 6),
                "top_sectors": _trim_dict_list(dossier.get("top_sectors") or dossier.get("sectors"), 5),
                "active_tenders_count": dossier.get("active_tenders_count") or dossier.get("active_count"),
                "recent_awards": _trim_dict_list(dossier.get("recent_awards") or dossier.get("awards"), lim, ["reference", "title_raw", "winner_name", "amount_ttc", "published_at", "devis_received_count", "status"]),
                "radar_url": f"/radar/acheteur/{quote(str(dossier.get('buyer_name') or q), safe='')}",
                "label": "indicatif",
            }

        if view == "competitors_ranking":
            rows = await comp_radar.get_top_competitors(
                limit=lim,
                title_keyword=q,
                year=args.year,
                months=args.months,
                nature=args.nature,
                source_type=st,
            )
            items = rows if isinstance(rows, list) else (rows.get("competitors") or rows.get("items") or [])
            return {
                "found": bool(items),
                "view": view,
                "source_type": st,
                "year": args.year,
                "competitors": _trim_dict_list(items, lim, ["winner_name", "total_wins", "wins_count", "total_mad", "avg_mad", "avg_devis", "distinct_buyers", "top_sector"]),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "competitor_detail":
            if not q:
                return {"found": False, "view": view, "error": "Précisez le nom du concurrent dans `query`."}
            prof = await comp_radar.get_competitor_profile(
                winner_name=q,
                year=args.year,
                months=args.months,
                nature=args.nature,
                source_type=st,
            )
            return {
                "found": bool(prof.get("found", True)),
                "view": view,
                "winner_name": prof.get("winner_name") or q,
                "source_type": st,
                "year": args.year,
                "kpis": prof.get("kpis") or prof.get("summary"),
                "yearly_breakdown": _trim_dict_list(prof.get("yearly_breakdown") or prof.get("by_year"), 6),
                "top_buyers": _trim_dict_list(prof.get("top_buyers") or prof.get("buyers"), 6),
                "top_sectors": _trim_dict_list(prof.get("top_sectors") or prof.get("sectors"), 5),
                "recent_awards": _trim_dict_list(prof.get("recent_awards") or prof.get("awards"), lim, ["reference", "title_raw", "buyer_name_raw", "amount_ttc", "published_at", "devis_received_count"]),
                "radar_url": f"/radar/concurrent/{quote(str(prof.get('winner_name') or q), safe='')}",
                "label": "indicatif",
            }

        if view == "seasonality":
            res = await buyer_radar.get_seasonality_radar(
                nature=args.nature,
                title_keyword=q,
                year=args.year,
                months=args.months,
                source_type=st,
                date_basis="award",
            )
            return {
                "found": bool(res),
                "view": view,
                "source_type": st,
                "year": args.year,
                "peak_months": res.get("peak_months") if isinstance(res, dict) else None,
                "monthly": _trim_dict_list((res.get("monthly") if isinstance(res, dict) else []) or [], 12),
                "by_year": _trim_dict_list((res.get("by_year") if isinstance(res, dict) else []) or [], 6),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "sector_overview":
            eff_st = st if st in ("bdc", "ao") else "bdc"
            res = await comp_radar.get_sector_market_overview(
                title_keyword=q,
                year=args.year,
                months=args.months,
                source_type=eff_st,
            )
            sectors = (res.get("sectors") if isinstance(res, dict) else res) or []
            return {
                "found": bool(sectors),
                "view": view,
                "source_type": eff_st,
                "year": args.year,
                "sectors": _trim_dict_list(sectors, lim, ["sector", "label", "count", "total_mad", "avg_ticket", "median_mad", "avg_devis"]),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "ao_awards":
            res = await comp_radar.get_ao_awards(
                title_keyword=q,
                year=args.year,
                months=args.months,
                nature=args.nature,
                limit=lim,
            )
            items = (res.get("awards") or res.get("items") or []) if isinstance(res, dict) else (res or [])
            return {
                "found": bool(items),
                "view": view,
                "year": args.year,
                "summary": (res.get("summary") if isinstance(res, dict) else None),
                "awards": _trim_dict_list(items, lim, ["id", "reference", "title_raw", "buyer_name_raw", "winner_name", "amount_ttc", "published_at", "sector_slug"]),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "data_quality":
            eff_st = st if st in ("bdc", "ao") else "bdc"
            res = await comp_radar.get_data_quality(source_type=eff_st, top_unclassified=min(lim, 8))
            return {
                "found": bool(res),
                "view": view,
                "source_type": eff_st,
                "data": res,
                "label": "indicatif",
            }

        if view == "award_detail":
            if not q:
                return {"found": False, "view": view, "error": "Précisez l'UUID `award_id` dans `query`."}
            res = await comp_radar.get_award_detail(q)
            return {"found": bool(res), "view": view, "award": res, "label": "indicatif"}

        return {"found": False, "error": f"Vue Radar non supportée : {view}"}
    except asyncio.TimeoutError:
        return {"found": False, "view": view, "error": "Le calcul Radar a dépassé le délai (12s) — précisez un filtre (acheteur, année ou mot-clé)."}
    except Exception as exc:
        logger.warning("[query_radar_data] view=%s err=%s:%s", view, type(exc).__name__, str(exc)[:200])
        return {"found": False, "view": view, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


async def tool_get_dossier_data(ctx: Any, args: GetDossierDataArgs) -> Dict[str, Any]:
    """Unified read-only gateway to all BDC/AO dossier data (AI analysis, Prep, AO details, Deliverables, Search)."""
    view = args.view
    pid = int(ctx.portal_id) if (ctx.portal_id is not None and args.portal_id is None) else (int(args.portal_id) if args.portal_id is not None else None)
    lim = max(1, min(15, int(args.limit)))

    if view == "search_tenders":
        stmt = select(Tender, Buyer.official_name).outerjoin(Buyer, Tender.buyer_id == Buyer.id)
        if args.source_type in ("bdc", "ao"):
            stmt = stmt.where(Tender.source_type == args.source_type)
        if args.status == "active":
            stmt = stmt.where(Tender.status == "active")
        elif args.status == "closed":
            stmt = stmt.where(Tender.status != "active")
        q = (args.query or "").strip()
        if q:
            pat = f"%{q}%"
            stmt = stmt.where(or_(Tender.title.ilike(pat), Tender.reference.ilike(pat), Tender.execution_location.ilike(pat), Buyer.official_name.ilike(pat)))
        stmt = stmt.order_by(desc(Tender.published_at)).limit(lim)
        rows = (await ctx.session.execute(stmt)).all()
        results = [
            {
                "portal_id": int(t.portal_id),
                "source_type": t.source_type,
                "reference": t.reference,
                "title": (t.title or "")[:140],
                "buyer_name": bname,
                "location": t.execution_location,
                "status": t.status,
                "deadline_at": t.deadline_at.isoformat() if t.deadline_at else None,
                "url": f"/{'ao' if (t.source_type or '').lower() == 'ao' else 'avis'}/{int(t.portal_id)}",
            }
            for t, bname in rows
        ]
        return {"found": bool(results), "view": view, "count": len(results), "offers": results}

    if pid is None:
        return {"found": False, "view": view, "error": "Aucune offre active (`portal_id` manquant)."}

    async def _load_ai_summary() -> Optional[Dict[str, Any]]:
        try:
            from src.models.ai_auto import AiAnalysisRun
            run = (
                await ctx.session.execute(
                    select(AiAnalysisRun)
                    .where(AiAnalysisRun.tenant_id == ctx.tenant_id, AiAnalysisRun.portal_id == pid)
                    .order_by(desc(AiAnalysisRun.created_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if run is None:
                return None
            # Try loading latest v3 report payload via existing helper if available
            from src.engine.agent.orchestrator import load_latest_analysis_digest
            _cta, digest = await load_latest_analysis_digest(ctx.session, tenant_id=ctx.tenant_id, portal_id=pid)
            return {
                "run_id": str(run.id),
                "status": getattr(run, "status", None),
                "model": getattr(run, "model", None),
                "created_at": run.created_at.isoformat() if getattr(run, "created_at", None) else None,
                "digest": digest,
            }
        except Exception as exc:
            logger.debug("[get_dossier_data] ai_analysis lookup failed: %s", type(exc).__name__)
            return None

    async def _load_annexe_a_sim(saved_override: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        try:
            from src.engine.cost_estimator import CostEstimator
            from src.models.tender import LineItem

            t = (await ctx.session.execute(select(Tender).where(Tender.portal_id == pid))).scalar_one_or_none()
            if t is None:
                return None
            li_rows = list(
                (
                    await ctx.session.execute(
                        select(LineItem).where(LineItem.tender_id == pid).order_by(LineItem.item_order)
                    )
                ).scalars().all()
            )
            t_source = getattr(t, "source_type", "bdc") or "bdc"
            ao_est = None
            if t_source == "ao":
                ao_row = (await ctx.session.execute(select(AoDetail).where(AoDetail.tender_id == pid))).scalar_one_or_none()
                if ao_row and ao_row.estimation_mad is not None and float(ao_row.estimation_mad) > 0:
                    ao_est = float(ao_row.estimation_mad)
            est = CostEstimator.estimate_tender(
                portal_id=pid,
                source_type=t_source,
                title=t.title or "",
                line_items=li_rows,
                ao_estimation_mad=ao_est,
                target_margin_pct=25.0,
                default_logistics_mad=1500.0,
                default_tva_rate=20.0,
                saved_override=saved_override,
            )
            return {
                "estimation_source": est.get("estimation_source"),
                "is_sourced": est.get("is_sourced"),
                "confidence": est.get("confidence"),
                "cost_min_ht": est.get("cost_min_ht"),
                "base_cost_ht": est.get("base_cost_ht"),
                "cost_max_ht": est.get("cost_max_ht"),
                "logistics_cost_mad": est.get("logistics_cost_mad"),
                "cost_total_ht": round(float(est.get("base_cost_ht") or 0) + float(est.get("logistics_cost_mad") or 0), 2),
                "target_margin_pct": est.get("target_margin_pct"),
                "tva_rate": est.get("tva_rate"),
                "floor_price_ttc": est.get("floor_price_ttc"),
                "selling_price_ht": est.get("selling_price_ht"),
                "recommended_bid_ttc": est.get("recommended_bid_ttc"),
                "gross_margin_mad": est.get("gross_margin_mad"),
                "line_estimates": [
                    {
                        "item_order": le.get("item_order"),
                        "designation": (le.get("designation") or "")[:120],
                        "unit": le.get("unit"),
                        "quantity": le.get("quantity"),
                        "unit_min_ht": le.get("unit_min_ht"),
                        "unit_cost_ht": le.get("unit_cost_ht"),
                        "unit_max_ht": le.get("unit_max_ht"),
                        "line_total_ht": le.get("line_total_ht"),
                        "category": le.get("category"),
                        "rationale": le.get("rationale"),
                        "is_overridden": le.get("is_overridden"),
                    }
                    for le in (est.get("line_estimates") or [])[:15]
                ],
                "warnings": est.get("warnings") or [],
            }
        except Exception as exc:
            logger.debug("[get_dossier_data] annexe_a simulation failed: %s", type(exc).__name__)
            return None

    async def _load_prep() -> Optional[Dict[str, Any]]:
        prep = (
            await ctx.session.execute(
                select(TenderPreparation)
                .where(TenderPreparation.tenant_id == ctx.tenant_id, TenderPreparation.portal_id == pid)
            )
        ).scalar_one_or_none()
        meta = dict(prep.analysis_meta or {}) if prep is not None else {}
        annexe_a = await _load_annexe_a_sim(meta.get("pricing_override"))
        if prep is None:
            if annexe_a is None:
                return None
            return {
                "source_type": annexe_a.get("source_type") or "bdc",
                "pricing_override": None,
                "annexe_a_simulation": annexe_a,
                "checklist_total": 0,
                "checklist_done": 0,
                "checklist_preview": [],
                "sourcing_items": [],
                "profiles_count": 0,
                "equipment_count": 0,
                "notes": "",
                "updated_by": None,
            }
        chk = list(prep.checklist or [])
        done_cnt = sum(1 for c in chk if isinstance(c, dict) and c.get("status") == "done")
        return {
            "source_type": prep.source_type,
            "pricing_override": meta.get("pricing_override"),
            "annexe_a_simulation": annexe_a,
            "checklist_total": len(chk),
            "checklist_done": done_cnt,
            "checklist_preview": [
                {"title": c.get("title"), "status": c.get("status"), "blocking": bool(c.get("blocking"))}
                for c in chk[:8]
                if isinstance(c, dict)
            ],
            "sourcing_items": [
                {
                    "item_order": s.get("item_order"),
                    "designation": (s.get("designation") or "")[:90],
                    "qty": s.get("quantity"),
                    "buy_price_ht": s.get("buy_price_ht"),
                    "margin_pct": s.get("margin_pct"),
                    "sell_price_ht": s.get("sell_price_ht"),
                    "supplier_name": s.get("supplier_name"),
                }
                for s in (prep.sourcing_items or [])[:10]
                if isinstance(s, dict)
            ],
            "profiles_count": len(prep.profiles_needed or []),
            "equipment_count": len(prep.equipment_needed or []),
            "notes": (prep.notes or "")[:300],
            "updated_by": prep.updated_by,
        }

    async def _load_ao() -> Optional[Dict[str, Any]]:
        ao = (await ctx.session.execute(select(AoDetail).where(AoDetail.tender_id == pid))).scalar_one_or_none()
        if ao is None:
            return None
        return {
            "procedure_type": ao.procedure_type,
            "procedure_label": ao.procedure_label,
            "attribution_mode": ao.attribution_mode,
            "contract_form": ao.contract_form,
            "is_alloti": ao.is_alloti,
            "lots_count": ao.lots_count,
            "lots": _trim_dict_list(ao.lots or [], 10),
            "estimation_mad": float(ao.estimation_mad) if ao.estimation_mad is not None else None,
            "caution_provisoire_mad": float(ao.caution_provisoire_mad) if ao.caution_provisoire_mad is not None else None,
            "visite_obligatoire": bool(ao.visite_obligatoire),
            "visite_date": ao.visite_date,
            "references_requises": list(ao.references_requises or [])[:6],
            "dce_status": ao.dce_status,
            "dce_url": ao.dce_url,
        }

    if view == "ai_analysis":
        ai = await _load_ai_summary()
        if ai is None:
            return {"found": False, "view": view, "portal_id": pid, "status": "not_run_yet", "results_url": f"/dossier/{pid}/analyse"}
        if args.section and isinstance(ai.get("digest"), dict):
            sec = args.section.strip().lower()
            d = ai["digest"]
            matched = {k: v for k, v in d.items() if sec in k.lower()}
            if matched:
                return {"found": True, "view": view, "portal_id": pid, "section": sec, "data": matched}
        ctx.retrieved_source_refs.add(f"v3:{pid}:digest")
        return {"found": True, "view": view, "portal_id": pid, "ai_analysis": ai, "results_url": f"/dossier/{pid}/analyse"}

    if view == "preparation":
        prep = await _load_prep()
        if prep is None:
            return {"found": False, "view": view, "portal_id": pid, "status": "not_initialized", "prep_url": f"/dossier/{pid}/preparer"}
        return {"found": True, "view": view, "portal_id": pid, "preparation": prep, "prep_url": f"/dossier/{pid}/preparer"}

    if view == "ao_detail":
        ao = await _load_ao()
        return {"found": ao is not None, "view": view, "portal_id": pid, "ao_detail": ao}

    if view == "deliverables":
        from src.engine.agent.tools import OfferIdArgs, _tool_get_available_deliverables
        return await _tool_get_available_deliverables(ctx, OfferIdArgs(portal_id=pid))

    # overview bundle
    ai = await _load_ai_summary()
    prep = await _load_prep()
    ao = await _load_ao()
    li_cnt = int((await ctx.session.execute(select(func.count(LineItem.id)).where(LineItem.tender_id == pid))).scalar() or 0)
    return {
        "found": True,
        "view": "overview",
        "portal_id": pid,
        "line_items_count": li_cnt,
        "has_ai_analysis": ai is not None,
        "ai_digest": (ai or {}).get("digest"),
        "has_preparation": prep is not None,
        "preparation_summary": (
            {
                "checklist_done": prep["checklist_done"],
                "checklist_total": prep["checklist_total"],
                "pricing_override": prep["pricing_override"],
                "sourcing_count": len(prep["sourcing_items"]),
            }
            if prep
            else None
        ),
        "ao_detail": ao,
    }
