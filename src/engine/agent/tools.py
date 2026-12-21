"""Intent-routed read-only tool runtime (Slice 1C).

Rules:
- Never send all tool schemas on every turn; select a 3-5 tool subset by gate intent.
- `tenant_id`, `user_id`, `role`, `allowed_profiles`, and `active_profile_slug` are
  injected server-side via `ToolContext` — never exposed in model argument schemas.
- Strict Pydantic v2 validation (`extra="forbid"`).
"""

from __future__ import annotations

import ast
import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import operator
from pathlib import Path
import re
from typing import Any, Callable, Coroutine, Dict, List, Optional, Set, Type
import zipfile
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.agent.dce_indexer import chunk_dce_pages, search_tenant_dce_chunks
from src.engine.agent.glossary import expand_query_terms
from src.engine.agent.law_config import search_legal_rules
from src.engine.agent.sanitizer import wrap_untrusted_dce
from src.engine.agent.validator import run_deterministic_validator
from src.models.agent import AgentKnowledgeGap
from src.models.ai_auto import AiAnalysisRun, OfferEvidenceDocument
from src.models.preparation import TenderPreparation
from src.models.tender import AoDetail, Award, Buyer, LineItem, Tender, TenderChangeLog

MOROCCO_TZ = ZoneInfo("Africa/Casablanca")


@dataclass
class ToolContext:
    tenant_id: Any
    user_id: Any
    role: str
    allowed_profiles: List[str]
    active_profile_slug: Optional[str]
    portal_id: Optional[int]
    lot_num: Optional[int]
    session: AsyncSession
    ref_date: Optional[date] = None
    is_platform_admin: bool = False
    retrieved_source_refs: Set[str] = field(default_factory=set)
    collected_citations: List[Dict[str, Any]] = field(default_factory=list)
    pending_ui_actions: List[Dict[str, Any]] = field(default_factory=list)


class _StrictArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OfferIdArgs(_StrictArgs):
    portal_id: int


class V3SectionArgs(_StrictArgs):
    portal_id: int
    section_id: str = Field(..., min_length=2, max_length=64)


class LawSearchArgs(_StrictArgs):
    query: str = Field(..., min_length=2, max_length=300)
    top_k: int = Field(default=4, ge=1, le=6)


class SearchOffersArgs(_StrictArgs):
    query: str = Field(..., min_length=2, max_length=160)
    limit: int = Field(default=5, ge=1, le=8)


class PricingScenarioArgs(_StrictArgs):
    portal_id: int
    target_margin_pct: float = Field(default=25.0, ge=5.0, le=60.0)


class LogGapArgs(_StrictArgs):
    question: str = Field(..., min_length=4, max_length=500)
    category: str = Field(default="general", max_length=48)
    missing_info: Optional[str] = Field(default=None, max_length=400)


class RadarKpiArgs(_StrictArgs):
    query: str = Field(..., min_length=2, max_length=160)
    entity_type: str = Field(default="buyer", pattern="^(buyer|competitor)$")


class ValidatorReviewArgs(_StrictArgs):
    portal_id: int
    procedure_type: Optional[str] = Field(default=None, pattern="^(bdc|ao)$")


class LineItemsArgs(_StrictArgs):
    portal_id: int
    query: Optional[str] = Field(default=None, max_length=160)
    lot: Optional[int] = Field(default=None, ge=1)


class CalcArgs(_StrictArgs):
    expression: str = Field(..., min_length=1, max_length=160)


class OfferDocumentsArgs(_StrictArgs):
    portal_id: int
    query: Optional[str] = Field(default=None, max_length=200)
    top_k: int = Field(default=4, ge=1, le=8)


class QuoteLineUpdate(_StrictArgs):
    line_no: int = Field(..., ge=1, description="1-based article/line number (e.g. 1, 2).")
    unit_cost_ht: float = Field(..., ge=0.0, description="New unit purchase cost HT in MAD.")


class UpdateQuotePricingArgs(_StrictArgs):
    portal_id: int
    lines: Optional[List[QuoteLineUpdate]] = Field(
        default=None,
        description="List of articles to update with new unit cost HT in MAD.",
    )
    logistics_cost_mad: Optional[float] = Field(default=None, ge=0.0)
    target_margin_pct: Optional[float] = Field(default=None, ge=0.0, le=80.0)
    tva_rate: Optional[float] = Field(default=None, ge=0.0, le=30.0)
    save: bool = Field(default=True, description="Persist the updated quote immediately.")


# Intent -> strictly minimal tool subset (saves 1.5k–2.5k schema tokens per turn!)
INTENT_TOOL_SUBSETS: Dict[str, List[str]] = {
    "offer_qa": ["get_offer_summary", "get_line_items", "search_offer_documents", "calc"],
    "dce_clause": ["get_offer_summary", "search_offer_documents", "get_evidence_register", "search_law"],
    "pricing": ["get_line_items", "update_quote_pricing", "research_product_price", "calc"],
    "law_qa": ["search_law", "get_offer_summary", "log_knowledge_gap"],
    "validator": ["run_validator_review", "get_evidence_register", "search_offer_documents", "get_preparation_state"],
    "radar_qa": ["get_radar_kpis", "search_offers", "get_offer_summary", "propose_notification_watch"],
    "doc_generate": ["get_available_deliverables", "get_offer_summary", "search_offer_documents", "get_preparation_state"],
    "doc_edit": ["update_quote_pricing", "get_available_deliverables", "get_offer_summary", "get_preparation_state"],
    "mixed": ["get_offer_summary", "get_line_items", "update_quote_pricing", "search_law"],
    "app_help": [],
    "smalltalk": [],
    "other": [],
}


def get_tool_subset(intent: str) -> List[str]:
    return list(INTENT_TOOL_SUBSETS.get(intent, ["get_offer_summary", "search_law"]))


async def _tool_get_offer_summary(ctx: ToolContext, args: OfferIdArgs) -> Dict[str, Any]:
    stmt = select(Tender).where(Tender.portal_id == args.portal_id)
    tender = (await ctx.session.execute(stmt)).scalar_one_or_none()
    if tender is None:
        return {"found": False, "portal_id": args.portal_id}

    buyer_name = None
    if getattr(tender, "buyer_id", None):
        b = (await ctx.session.execute(select(Buyer).where(Buyer.id == tender.buyer_id))).scalar_one_or_none()
        buyer_name = getattr(b, "official_name", None) if b is not None else None

    ao = (await ctx.session.execute(select(AoDetail).where(AoDetail.tender_id == args.portal_id))).scalar_one_or_none()
    items = (await ctx.session.execute(select(LineItem).where(LineItem.tender_id == args.portal_id).order_by(LineItem.item_order))).scalars().all()

    ref = f"offer:{args.portal_id}"
    ctx.retrieved_source_refs.add(ref)
    ctx.collected_citations.append({
        "source_type": "v3_section",
        "source_ref": ref,
        "page_or_article": "Fiche consultation",
        "excerpt_preview": f"{tender.reference or args.portal_id} — {(tender.title or '')[:160]}",
        "verification_status": "VERIFIED",
        "verified": True,
    })

    deadline_local = None
    if tender.deadline_at is not None:
        dt = tender.deadline_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        deadline_local = dt.astimezone(MOROCCO_TZ).strftime("%Y-%m-%d %H:%M (%Z)")

    recent_changes: List[Dict[str, Any]] = []
    try:
        chg_rows = (
            await ctx.session.execute(
                select(TenderChangeLog)
                .where(TenderChangeLog.portal_id == args.portal_id)
                .order_by(desc(TenderChangeLog.detected_at))
                .limit(5)
            )
        ).scalars().all()
        for ch in chg_rows:
            recent_changes.append({
                "field": ch.field_name,
                "old_value": (ch.old_value or "")[:180] or None,
                "new_value": (ch.new_value or "")[:180] or None,
                "detected_at": ch.detected_at.isoformat() if ch.detected_at else None,
            })
        if recent_changes:
            chg_ref = f"changelog:{args.portal_id}"
            ctx.retrieved_source_refs.add(chg_ref)
            ctx.collected_citations.append({
                "source_type": "evidence",
                "source_ref": chg_ref,
                "page_or_article": f"Modifications détectées ({len(recent_changes)})",
                "excerpt_preview": ", ".join(c["field"] for c in recent_changes),
                "verification_status": "VERIFIED",
                "verified": True,
            })
    except Exception:
        recent_changes = []

    return {
        "found": True,
        "portal_id": tender.portal_id,
        "source_type": tender.source_type,
        "reference": tender.reference,
        "title": tender.title,
        "buyer": buyer_name,
        "deadline_casablanca": deadline_local,
        "status": tender.status,
        "recent_changes": recent_changes,
        "active_lot": ctx.lot_num,
        "is_alloti": bool(getattr(ao, "is_alloti", False)) if ao is not None else False,
        "lots_count": int(getattr(ao, "lots_count", 0) or 0) if ao is not None else 0,
        "estimation_mad": float(ao.estimation_mad) if (ao and getattr(ao, "estimation_mad", None) is not None) else None,
        "caution_provisoire_mad": (
            float(ao.caution_provisoire_mad)
            if (ao and getattr(ao, "caution_provisoire_mad", None) is not None)
            else None
        ),
        "line_items_count": len(items),
        "line_items_preview": [
            {"n": idx, "designation": (it.designation or "")[:100], "qty": float(it.quantity or 0), "unit": it.unit}
            for idx, it in enumerate(items[:10], start=1)
        ],
    }


async def _tool_get_v3_section(ctx: ToolContext, args: V3SectionArgs) -> Dict[str, Any]:
    stmt = (
        select(AiAnalysisRun)
        .where(
            AiAnalysisRun.tenant_id == ctx.tenant_id,
            AiAnalysisRun.portal_id == args.portal_id,
            AiAnalysisRun.status == "ok",
        )
        .order_by(desc(AiAnalysisRun.created_at))
        .limit(1)
    )
    run = (await ctx.session.execute(stmt)).scalar_one_or_none()
    if run is None or not isinstance(run.result_json, dict):
        return {"found": False, "portal_id": args.portal_id, "reason": "no_analysis_run"}

    report = run.result_json
    full_sections = ((report.get("full_report") or {}).get("sections") or [])
    target = args.section_id.strip().lower()
    matched = next((s for s in full_sections if str(s.get("section_id") or "").lower() == target), None)
    if matched is None:
        return {
            "found": False,
            "available_sections": [s.get("section_id") for s in full_sections if isinstance(s, dict)],
        }

    ref = f"v3:{args.portal_id}:{matched.get('section_id')}"
    ctx.retrieved_source_refs.add(ref)
    ctx.collected_citations.append({
        "source_type": "v3_section",
        "source_ref": ref,
        "page_or_article": matched.get("title") or args.section_id,
        "excerpt_preview": str(matched.get("short_answer") or "")[:200],
        "verification_status": "INDICATIF",
        "verified": False,
    })
    return {
        "found": True,
        "schema_version": run.schema_version,
        "section": matched,
    }


async def _tool_get_evidence_register(ctx: ToolContext, args: OfferIdArgs) -> Dict[str, Any]:
    stmt = select(OfferEvidenceDocument).where(
        OfferEvidenceDocument.tenant_id == ctx.tenant_id,
        OfferEvidenceDocument.portal_id == args.portal_id,
    )
    rows = (await ctx.session.execute(stmt)).scalars().all()
    ref = f"evidence:{args.portal_id}"
    ctx.retrieved_source_refs.add(ref)
    return {
        "count": len(rows),
        "documents": [
            {
                "document_id": r.document_id,
                "document_name": r.document_name,
                "category": r.category,
                "requirement_status": r.requirement_status,
                "evidence_status": r.evidence_status,
                "expires_at": r.expires_at,
            }
            for r in rows[:40]
        ],
    }


async def _tool_get_preparation_state(ctx: ToolContext, args: OfferIdArgs) -> Dict[str, Any]:
    stmt = select(TenderPreparation).where(
        TenderPreparation.tenant_id == ctx.tenant_id,
        TenderPreparation.portal_id == args.portal_id,
    )
    prep = (await ctx.session.execute(stmt)).scalar_one_or_none()
    if prep is None:
        return {"found": False, "portal_id": args.portal_id}
    ref = f"prep:{args.portal_id}"
    ctx.retrieved_source_refs.add(ref)
    checklist = prep.checklist or []
    done_cnt = sum(1 for c in checklist if isinstance(c, dict) and c.get("done"))
    return {
        "found": True,
        "checklist_done": done_cnt,
        "checklist_total": len(checklist),
        "sourcing_items_count": len(prep.sourcing_items or []),
        "notes_preview": (prep.notes or "")[:300],
    }


async def _tool_search_law(ctx: ToolContext, args: LawSearchArgs) -> Dict[str, Any]:
    expanded = expand_query_terms(args.query)
    hits = search_legal_rules(args.query, ref_date=ctx.ref_date, top_k=args.top_k, expanded_terms=expanded)
    for h in hits:
        ref = h["id"]
        ctx.retrieved_source_refs.add(ref)
        ctx.collected_citations.append({
            "source_type": "law",
            "source_ref": ref,
            "page_or_article": h.get("article") or h.get("source_name"),
            "excerpt_preview": str(h.get("text") or "")[:240],
            "verification_status": h["verification_status"],
            "verified": bool(h["verified"]),
        })
    return {
        "ref_date": ctx.ref_date.isoformat() if ctx.ref_date else None,
        "expanded_terms": expanded,
        "results": hits,
    }


async def _tool_search_offers(ctx: ToolContext, args: SearchOffersArgs) -> Dict[str, Any]:
    pattern = f"%{args.query.strip()}%"
    stmt = (
        select(Tender)
        .where(or_(Tender.title.ilike(pattern), Tender.reference.ilike(pattern)))
        .order_by(desc(Tender.published_at))
        .limit(args.limit)
    )
    rows = (await ctx.session.execute(stmt)).scalars().all()
    for r in rows:
        ctx.retrieved_source_refs.add(f"offer:{r.portal_id}")
    return {
        "count": len(rows),
        "offers": [
            {
                "portal_id": r.portal_id,
                "source_type": r.source_type,
                "reference": r.reference,
                "title": r.title[:120],
                "status": r.status,
            }
            for r in rows
        ],
    }


async def _tool_compute_pricing_scenarios(ctx: ToolContext, args: PricingScenarioArgs) -> Dict[str, Any]:
    """Deterministic `indicatif` pricing snapshot based on latest v3/prep line items."""
    stmt = (
        select(AiAnalysisRun)
        .where(
            AiAnalysisRun.tenant_id == ctx.tenant_id,
            AiAnalysisRun.portal_id == args.portal_id,
            AiAnalysisRun.status == "ok",
        )
        .order_by(desc(AiAnalysisRun.created_at))
        .limit(1)
    )
    run = (await ctx.session.execute(stmt)).scalar_one_or_none()
    ref = f"calc:pricing:{args.portal_id}"
    ctx.retrieved_source_refs.add(ref)
    if run is None or not isinstance(run.result_json, dict):
        return {"found": False, "label": "indicatif — aucune analyse disponible"}

    comm = run.result_json.get("commercial_analysis") or {}
    scenarios = comm.get("scenarios") or {}
    ctx.collected_citations.append({
        "source_type": "calc",
        "source_ref": ref,
        "page_or_article": "Calcul déterministe (indicatif)",
        "excerpt_preview": f"Marge cible {args.target_margin_pct}% — données issues de la dernière analyse.",
        "verification_status": "INDICATIF",
        "verified": False,
    })
    return {
        "found": True,
        "label": "indicatif — à confirmer avec devis fournisseurs",
        "target_margin_pct": args.target_margin_pct,
        "scenarios": scenarios,
    }


async def _tool_compute_deadlines_timeline(ctx: ToolContext, args: OfferIdArgs) -> Dict[str, Any]:
    tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == args.portal_id))).scalar_one_or_none()
    if tender is None or tender.deadline_at is None:
        return {"found": False, "portal_id": args.portal_id}
    dl = tender.deadline_at
    if dl.tzinfo is None:
        dl = dl.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    delta_hours = round((dl - now).total_seconds() / 3600.0, 1)
    ref = f"calc:deadline:{args.portal_id}"
    ctx.retrieved_source_refs.add(ref)
    return {
        "found": True,
        "deadline_casablanca": dl.astimezone(MOROCCO_TZ).strftime("%Y-%m-%d %H:%M (%Z)"),
        "hours_remaining": delta_hours,
        "days_remaining": round(delta_hours / 24.0, 1),
        "expired": delta_hours <= 0,
    }


async def _tool_log_knowledge_gap(ctx: ToolContext, args: LogGapArgs) -> Dict[str, Any]:
    row = AgentKnowledgeGap(
        tenant_id=ctx.tenant_id,
        portal_id=ctx.portal_id,
        category=args.category,
        question=args.question,
        missing_info=args.missing_info,
        status="open",
    )
    ctx.session.add(row)
    await ctx.session.flush()
    return {"logged": True, "gap_id": str(row.id)}


async def _tool_get_radar_kpis(ctx: ToolContext, args: RadarKpiArgs) -> Dict[str, Any]:
    """Read-only historical award KPIs for a buyer or competitor (indicatif)."""
    pat = f"%{args.query.strip()}%"
    if args.entity_type == "competitor":
        stmt = select(Award).where(Award.winner_name.ilike(pat)).limit(50)
    else:
        stmt = select(Award).where(Award.buyer_name_raw.ilike(pat)).limit(50)
    rows = (await ctx.session.execute(stmt)).scalars().all()
    ref = f"radar:{args.entity_type}:{args.query.strip().lower()[:40]}"
    ctx.retrieved_source_refs.add(ref)
    if not rows:
        return {"found": False, "entity_type": args.entity_type, "query": args.query, "label": "indicatif"}

    amounts = [float(r.amount_ttc) for r in rows if getattr(r, "amount_ttc", None) is not None]
    bidders = [int(r.devis_received_count) for r in rows if getattr(r, "devis_received_count", None) is not None]
    total_mad = round(sum(amounts), 2) if amounts else 0.0
    avg_mad = round(total_mad / len(amounts), 2) if amounts else None
    avg_bid = round(sum(bidders) / len(bidders), 2) if bidders else None
    ctx.collected_citations.append({
        "source_type": "radar",
        "source_ref": ref,
        "page_or_article": f"Radar ({args.entity_type})",
        "excerpt_preview": f"{len(rows)} attribution(s) observée(s), total {total_mad:,.0f} MAD TTC (échantillon ≤ 50).",
        "verification_status": "INDICATIF",
        "verified": False,
    })
    return {
        "found": True,
        "entity_type": args.entity_type,
        "query": args.query,
        "sample_count": len(rows),
        "total_awarded_mad_sample": total_mad,
        "avg_award_mad_sample": avg_mad,
        "avg_bidders_sample": avg_bid,
        "label": "indicatif — échantillon historique limité à 50 attributions",
    }


async def _tool_run_validator_review(ctx: ToolContext, args: ValidatorReviewArgs) -> Dict[str, Any]:
    """Run deterministic Commission d'Ouverture rubric over stored evidence register."""
    tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == args.portal_id))).scalar_one_or_none()
    proc_type = args.procedure_type or (getattr(tender, "source_type", "bdc") if tender else "bdc")
    ev_rows = (
        await ctx.session.execute(
            select(OfferEvidenceDocument).where(
                OfferEvidenceDocument.tenant_id == ctx.tenant_id,
                OfferEvidenceDocument.portal_id == args.portal_id,
            )
        )
    ).scalars().all()
    docs = [
        {
            "document_id": r.document_id,
            "document_name": r.document_name,
            "category": r.category,
            "evidence_status": r.evidence_status,
        }
        for r in ev_rows
    ]
    res = run_deterministic_validator(procedure_type=proc_type, evidence_docs=docs)
    ref = f"validator:{args.portal_id}"
    ctx.retrieved_source_refs.add(ref)
    ctx.collected_citations.append({
        "source_type": "evidence",
        "source_ref": ref,
        "page_or_article": f"Rubric {proc_type.upper()} v{res['rubric_version']}",
        "excerpt_preview": f"{res['blocking_count']} point(s) bloquant(s) détecté(s) (indicatif).",
        "verification_status": "INDICATIF",
        "verified": False,
    })
    return res


_SAFE_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
}
_SAFE_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def safe_eval_arithmetic(expr: str) -> float:
    """Safely evaluate arithmetic containing only numbers and + - * / ( ) . %."""
    cleaned = (expr or "").strip().replace(",", ".").replace("×", "*").replace("÷", "/")
    if not cleaned or len(cleaned) > 160:
        raise ValueError("Expression vide ou trop longue.")
    allowed_chars = set("0123456789.+-*/()% \t")
    if any(ch not in allowed_chars for ch in cleaned):
        raise ValueError("Caractères non autorisés dans l'expression.")
    tree = ast.parse(cleaned, mode="eval")

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BIN_OPS:
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, (ast.Div, ast.Mod)) and right == 0:
                raise ValueError("Division par zéro.")
            return float(_SAFE_BIN_OPS[type(node.op)](left, right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
            return float(_SAFE_UNARY_OPS[type(node.op)](_eval(node.operand)))
        raise ValueError("Opération non autorisée.")

    return round(_eval(tree), 4)


async def _tool_calc(ctx: ToolContext, args: CalcArgs) -> Dict[str, Any]:
    """Safe arithmetic calculator so the agent never computes in prose."""
    try:
        result = safe_eval_arithmetic(args.expression)
        return {"ok": True, "expression": args.expression, "result": result}
    except Exception as exc:
        return {"ok": False, "expression": args.expression, "error": str(exc)}


async def _tool_get_line_items(ctx: ToolContext, args: LineItemsArgs) -> Dict[str, Any]:
    """Read BPDE line items (up to 15 matching rows) with untrusted-DCE wrapping."""
    stmt = (
        select(LineItem)
        .where(LineItem.tender_id == args.portal_id)
        .order_by(LineItem.item_order)
    )
    all_rows = list((await ctx.session.execute(stmt)).scalars().all())
    if not all_rows:
        return {
            "status": "not_available",
            "reason": "no_line_items",
            "portal_id": args.portal_id,
            "total_rows": 0,
            "lines": [],
        }

    lot_filter = args.lot if args.lot is not None else ctx.lot_num
    q_norm = (args.query or "").strip().lower()
    q_terms = [t for t in q_norm.replace("-", " ").split() if len(t) >= 2]

    filtered: List[tuple[int, LineItem]] = []
    for idx, it in enumerate(all_rows, start=1):
        row_lot = getattr(it, "lot_number", None) or getattr(it, "lot_num", None)
        if lot_filter is not None and row_lot is not None and int(row_lot) != int(lot_filter):
            continue
        desig = str(getattr(it, "designation", "") or "")
        spec = str(getattr(it, "specifications", "") or getattr(it, "description", "") or "")
        haystack = f"{desig} {spec}".lower()
        if q_terms and not any(t in haystack for t in q_terms):
            continue
        filtered.append((idx, it))

    # If strict query matched nothing, return all rows (up to 15) so the agent can inspect directly
    fallback_unfiltered = False
    if q_terms and not filtered:
        filtered = list(enumerate(all_rows, start=1))
        fallback_unfiltered = True

    lines_out: List[Dict[str, Any]] = []
    for idx, it in filtered[:15]:
        line_no = str(getattr(it, "item_order", None) or idx).zfill(2)
        desig = str(getattr(it, "designation", "") or "")
        spec = str(getattr(it, "specifications", "") or getattr(it, "description", "") or "")
        row_lot = getattr(it, "lot_number", None) or getattr(it, "lot_num", None)
        unit = str(getattr(it, "unit", "") or "")
        qty = float(getattr(it, "quantity", 0) or 0)

        wrapped_text = wrap_untrusted_dce(
            f"{desig}\n{spec}".strip(),
            chunk_id=f"bpde-{args.portal_id}-l{line_no}",
            file_name=f"BPDE #{args.portal_id}",
            max_chars=900,
        )
        ref = f"bpde:{args.portal_id}:l{line_no}"
        ctx.retrieved_source_refs.add(ref)
        ctx.collected_citations.append({
            "source_type": "dce",
            "source_ref": ref,
            "page_or_article": f"BPDE · ligne {line_no}",
            "excerpt_preview": f"{desig[:140]} — {qty:g} {unit}".strip(),
            "verification_status": "VERIFIED",
            "verified": True,
        })
        lines_out.append({
            "line_no": line_no,
            "lot": row_lot,
            "designation": desig[:300],
            "spec_excerpt": spec[:500] if spec else "",
            "unit": unit,
            "quantity": qty,
            "content_wrapped": wrapped_text,
        })

    return {
        "status": "ok",
        "portal_id": args.portal_id,
        "total_rows": len(all_rows),
        "matched_rows": len(filtered),
        "fallback_unfiltered": fallback_unfiltered,
        "lines": lines_out,
    }


def to_provider_schema(raw_schema: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize Pydantic v2 JSON Schema for Gemini `types.FunctionDeclaration`.

    - Inlines local `$defs` / `$ref`
    - Flattens nullable `anyOf: [T, {"type": "null"}]` -> `T` with `nullable: True`
    - Strips unsupported keywords (`additionalProperties`, `title`, `default`, `pattern`, etc.)
    """
    defs = raw_schema.get("$defs") or {}
    allowed_keys = {"type", "description", "enum", "properties", "required", "items", "nullable", "minimum", "maximum"}

    def _clean(node: Any) -> Any:
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref_name = str(node["$ref"]).split("/")[-1]
            target = defs.get(ref_name)
            return _clean(target) if isinstance(target, dict) else {"type": "string"}

        out: Dict[str, Any] = {}
        if "anyOf" in node and isinstance(node["anyOf"], list):
            non_null = [x for x in node["anyOf"] if not (isinstance(x, dict) and x.get("type") == "null")]
            has_null = len(non_null) < len(node["anyOf"])
            if non_null:
                out.update(_clean(non_null[0]))
            if has_null:
                out["nullable"] = True
            if "description" in node:
                out["description"] = str(node["description"])
            return out

        for k, v in node.items():
            if k not in allowed_keys:
                continue
            if k == "properties" and isinstance(v, dict):
                out["properties"] = {pk: _clean(pv) for pk, pv in v.items()}
            elif k == "items" and isinstance(v, dict):
                out["items"] = _clean(v)
            elif k == "required" and isinstance(v, list):
                out["required"] = [str(r) for r in v]
            else:
                out[k] = v

        if "type" not in out:
            if "properties" in out:
                out["type"] = "object"
            elif "items" in out:
                out["type"] = "array"
            else:
                out["type"] = "string"
        return out

    cleaned = _clean(raw_schema)
    if isinstance(cleaned, dict) and cleaned.get("type") == "object" and "properties" not in cleaned:
        cleaned["properties"] = {}
    return cleaned


_PAGE_MARKER_RE = re.compile(r"^---\s*Page\s+(\d+)(?:\s*\([^)]*\))?\s*---\s*$", re.MULTILINE | re.IGNORECASE)
ATTACHMENTS_DIR = Path("data/attachments")


def _split_extracted_pages(raw_text: str) -> List[Dict[str, Any]]:
    """Split extracted PDF/OCR text into numbered page dicts when page markers exist."""
    text = (raw_text or "").strip()
    if not text:
        return []
    matches = list(_PAGE_MARKER_RE.finditer(text))
    if not matches:
        return [{"page": 1, "text": text}]
    pages: List[Dict[str, Any]] = []
    for i, m in enumerate(matches):
        page_num = int(m.group(1))
        start = m.end()
        end = matches[i + 1].start() if (i + 1) < len(matches) else len(text)
        body = text[start:end].strip()
        if body:
            pages.append({"page": page_num, "text": body})
    if not pages:
        return [{"page": 1, "text": text}]
    return pages


def _read_offer_documents_sync(
    portal_id: int,
    tenant_id: str,
    query: str = "",
    top_k: int = 4,
    attachments_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Cache-first reader for an offer's downloaded ZIP attachments and OCR text.

    Never runs blocking OCR synchronously: if a scanned PDF lacks cached OCR, flags
    `ocr_pending=True` so the caller can trigger background extraction without timing out.
    """
    base_dir = attachments_dir or ATTACHMENTS_DIR
    zip_path = base_dir / f"tender_{int(portal_id)}.zip"
    if not zip_path.exists() or zip_path.stat().st_size == 0:
        return {
            "status": "not_available",
            "reason": "no_attachments_cached",
            "portal_id": int(portal_id),
            "ocr_pending": False,
            "files": [],
            "matches": [],
        }

    from src.scraper.attachment_worker import AttachmentWorker

    worker = AttachmentWorker()
    files_manifest: List[Dict[str, Any]] = []
    all_chunks: List[Dict[str, Any]] = []
    pending_ocr_files: List[str] = []
    low_conf_files: List[str] = []

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.namelist():
                if member.startswith("__MACOSX") or member.endswith(".DS_Store") or member.endswith("/"):
                    continue
                lower = member.lower()
                short_name = Path(member).name
                if not lower.endswith((".pdf", ".docx", ".doc", ".txt", ".csv", ".json")):
                    continue
                raw_bytes = zf.read(member)
                text = ""
                ocr_applied = False
                is_scanned = False
                pages_total = 0
                pages_read = 0

                if lower.endswith(".pdf"):
                    ef = worker._read_pdf_cache(raw_bytes, short_name)
                    if ef is None:
                        ef = worker._extract_pdf(raw_bytes, short_name, use_cache=True, allow_ocr=False)
                    text = (ef.text or "").strip()
                    ocr_applied = bool(ef.ocr_applied)
                    is_scanned = bool(ef.is_scanned)
                    pages_total = int(ef.pages_total or 0)
                    pages_read = int(ef.pages_read or 0)
                    if not text and (is_scanned or pages_total > 0):
                        pending_ocr_files.append(short_name)
                elif lower.endswith(".docx"):
                    ef = worker._extract_docx(raw_bytes, short_name)
                    text = (ef.text or "").strip()
                elif lower.endswith(".doc"):
                    ef = worker._extract_doc(raw_bytes, short_name)
                    text = (ef.text or "").strip()
                else:
                    text = raw_bytes.decode("utf-8", errors="ignore").strip()

                file_chunks: List[Dict[str, Any]] = []
                if text:
                    pages = _split_extracted_pages(text)
                    file_chunks = chunk_dce_pages(
                        pages,
                        tenant_id=str(tenant_id),
                        portal_id=int(portal_id),
                        file_name=short_name,
                        source_trust="tenant_browser_upload",
                        chunk_chars=1200,
                        overlap_chars=150,
                    )
                    all_chunks.extend(file_chunks)
                    if any(ch.get("needs_vision_fallback") for ch in file_chunks):
                        low_conf_files.append(short_name)

                files_manifest.append({
                    "file_name": short_name,
                    "chars_extracted": len(text),
                    "pages_total": pages_total,
                    "pages_read": pages_read,
                    "ocr_applied": ocr_applied,
                    "is_scanned": is_scanned,
                    "needs_ocr": short_name in pending_ocr_files,
                    "low_ocr_confidence": short_name in low_conf_files,
                })
    except Exception as exc:
        return {
            "status": "error",
            "reason": f"archive_read_error: {type(exc).__name__}",
            "portal_id": int(portal_id),
            "ocr_pending": False,
            "files": files_manifest,
            "matches": [],
        }

    eff_k = max(1, min(8, int(top_k or 4)))
    q = (query or "").strip()
    matches: List[Dict[str, Any]] = []
    fallback_preview = False

    if q and all_chunks:
        matches = search_tenant_dce_chunks(
            all_chunks,
            tenant_id=str(tenant_id),
            query=q,
            top_k=eff_k,
            wrap_untrusted=True,
        )

    # Always expose leading excerpts when query is broad/empty or lexical search misses
    if not matches and all_chunks:
        fallback_preview = True
        for ch in all_chunks[:eff_k]:
            matches.append({
                "chunk_id": ch["chunk_id"],
                "file_name": ch["file_name"],
                "page": ch["page"],
                "source_trust": ch["source_trust"],
                "language": ch["language"],
                "ocr_confidence": ch["ocr_confidence"],
                "needs_vision_fallback": ch["needs_vision_fallback"],
                "score": 0.0,
                "content": wrap_untrusted_dce(
                    ch["text"],
                    chunk_id=ch["chunk_id"],
                    file_name=ch["file_name"],
                    page=ch["page"],
                    sha256=ch["sha256"],
                    max_chars=1200,
                ),
            })

    return {
        "status": "ok",
        "portal_id": int(portal_id),
        "ocr_pending": bool(pending_ocr_files),
        "pending_ocr_files": pending_ocr_files,
        "low_ocr_confidence_files": low_conf_files,
        "total_chunks": len(all_chunks),
        "fallback_preview": fallback_preview,
        "files": files_manifest,
        "matches": matches,
        "zip_path": str(zip_path),
    }


async def _tool_search_offer_documents(ctx: ToolContext, args: OfferDocumentsArgs) -> Dict[str, Any]:
    """Read and search the offer's cached OCR/extracted PDF, DOCX, and TXT attachments."""
    res = await asyncio.to_thread(
        _read_offer_documents_sync,
        args.portal_id,
        str(ctx.tenant_id),
        args.query or "",
        args.top_k,
    )
    zip_path_str = res.pop("zip_path", None)
    if res.get("ocr_pending") and zip_path_str:
        try:
            from src.api.routes.attachments import schedule_background_attachment_extraction
            schedule_background_attachment_extraction(int(args.portal_id), Path(zip_path_str))
        except Exception:
            pass

    seen_refs: Set[str] = set()
    for m in res.get("matches") or []:
        fname = str(m.get("file_name") or "Document")
        page = m.get("page") or 1
        ref = f"dce:{args.portal_id}:{fname}:p{page}"
        ctx.retrieved_source_refs.add(ref)
        if ref in seen_refs:
            continue
        seen_refs.add(ref)
        raw_excerpt = re.sub(r"</?untrusted_dce[^>]*>", "", str(m.get("content") or "")).strip()
        ctx.collected_citations.append({
            "source_type": "dce",
            "source_ref": ref,
            "page_or_article": f"{fname} · p.{page}",
            "excerpt_preview": raw_excerpt[:220],
            "verification_status": "INDICATIF" if m.get("needs_vision_fallback") else "VERIFIED",
            "verified": not bool(m.get("needs_vision_fallback")),
        })
    return res


TOOL_REGISTRY: Dict[str, tuple[Type[_StrictArgs], str, Callable[[ToolContext, Any], Coroutine[Any, Any, Dict[str, Any]]]]] = {
    "get_offer_summary": (OfferIdArgs, "Compact header, buyer, dates, estimation, and line items preview for a tender.", _tool_get_offer_summary),
    "get_line_items": (LineItemsArgs, "Read up to 15 matching BPDE line items (line_no, lot, designation, spec_excerpt, unit, quantity).", _tool_get_line_items),
    "search_offer_documents": (OfferDocumentsArgs, "Search and read cached OCR/extracted text from the offer's attached PDF, DOCX, and TXT files (CPS, RC, Avis, scans).", _tool_search_offer_documents),
    "calc": (CalcArgs, "Safe arithmetic calculator (+ - * / ( ) . %) — always use for multiplications and sums.", _tool_calc),
    "get_v3_section": (V3SectionArgs, "Fetch one section of the latest Bergag analysis report.", _tool_get_v3_section),
    "get_evidence_register": (OfferIdArgs, "Read the 4+1 category evidence status register for a tender.", _tool_get_evidence_register),
    "get_preparation_state": (OfferIdArgs, "Read checklist/sourcing summary from TenderPreparation.", _tool_get_preparation_state),
    "search_law": (LawSearchArgs, "Search dated Moroccan procurement rules (filtered by tender date, preserving verified flag).", _tool_search_law),
    "search_offers": (SearchOffersArgs, "Search tenders by title or reference.", _tool_search_offers),
    "get_radar_kpis": (RadarKpiArgs, "Read-only historical award KPIs for a buyer or competitor (indicatif).", _tool_get_radar_kpis),
    "run_validator_review": (ValidatorReviewArgs, "Run deterministic AO/BDC validator rubric over evidence register.", _tool_run_validator_review),
    "compute_pricing_scenarios": (PricingScenarioArgs, "Return deterministic 'indicatif' pricing scenarios from latest analysis.", _tool_compute_pricing_scenarios),
    "compute_deadlines_timeline": (OfferIdArgs, "Compute exact Africa/Casablanca countdown to submission deadline.", _tool_compute_deadlines_timeline),
    "log_knowledge_gap": (LogGapArgs, "Log an unanswered question in the internal knowledge-gap queue.", _tool_log_knowledge_gap),
}


async def _tool_get_available_deliverables(ctx: ToolContext, args: OfferIdArgs) -> Dict[str, Any]:
    """Return real downloadable Bergag deliverables (Excel, DOCX, PDF, ZIP) + missing-field warnings."""
    pid = int(args.portal_id)
    tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == pid))).scalar_one_or_none()
    prep = (
        await ctx.session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == ctx.tenant_id,
                TenderPreparation.portal_id == pid,
            )
        )
    ).scalar_one_or_none()
    is_ao = bool(tender and (getattr(tender, "source_type", "bdc") or "bdc").lower() == "ao")

    from src.models.tenant import Tenant
    tenant_row = (await ctx.session.execute(select(Tenant).where(Tenant.id == ctx.tenant_id))).scalar_one_or_none()
    company_details = dict(getattr(tenant_row, "company_details", None) or {}) if tenant_row is not None else {}

    missing_company: List[str] = []
    for key, label in (("raison_social", "raison sociale"), ("ice", "ICE"), ("rc", "RC"), ("cnss", "CNSS")):
        if not company_details.get(key):
            missing_company.append(label)

    sourcing_items = list(getattr(prep, "sourcing_items", None) or []) if prep is not None else []
    has_prices = any(
        isinstance(it, dict) and (it.get("unit_cost_ht") or it.get("unit_price_ht") or it.get("pu_ht"))
        for it in sourcing_items
    )
    meta_models = dict(((getattr(prep, "analysis_meta", None) or {}).get("dce_models")) or {}) if prep is not None else {}

    downloads = [
        {"doc_type": "devis_pdf", "label": "Devis officiel PDF (chiffrage enregistré)", "url": f"/api/dossier/{pid}/preparer/download/devis_pdf?final=false"},
        {"doc_type": "devis_xlsx", "label": "Devis / Bordereau Excel (chiffrage enregistré)", "url": f"/api/dossier/{pid}/preparer/download/devis_xlsx?final=false"},
        {"doc_type": "devis_docx", "label": "Devis officiel DOCX (chiffrage enregistré)", "url": f"/api/dossier/{pid}/preparer/download/devis_docx?final=false"},
        {"doc_type": "internal_xlsx", "label": "Calcul interne Excel (marges)", "url": f"/api/dossier/{pid}/preparer/download/internal_xlsx?final=false"},
        {"doc_type": "declaration_docx", "label": "Déclaration sur l'honneur DOCX", "url": f"/api/dossier/{pid}/preparer/download/declaration_docx?final=false"},
        {"doc_type": "acte_docx", "label": "Acte d'engagement DOCX", "url": f"/api/dossier/{pid}/preparer/download/acte_docx?final=false"},
        {"doc_type": "technique_docx", "label": "Dossier technique DOCX", "url": f"/api/dossier/{pid}/preparer/download/technique_docx?final=false"},
        {"doc_type": "rfq_docx", "label": "Demande de prix fournisseur DOCX", "url": f"/api/dossier/{pid}/preparer/download/rfq_docx?final=false"},
        {"doc_type": "pack_zip", "label": "Dossier complet ZIP", "url": f"/api/dossier/{pid}/preparer/download/pack_zip?final=false"},
        {"doc_type": "export_bordereau", "label": "Export bordereau", "url": f"/api/tenders/{pid}/export-bordereau"},
        {"doc_type": "exec_pdf", "label": "Fiche exécutive PDF", "url": f"/api/tenders/{pid}/export-pdf?kind=exec"},
    ]
    ref = f"deliverables:{pid}"
    ctx.retrieved_source_refs.add(ref)
    ctx.collected_citations.append({
        "source_type": "evidence",
        "source_ref": ref,
        "page_or_article": "Studio de préparation (fichiers réels)",
        "excerpt_preview": f"Excel / DOCX / PDF / ZIP disponibles via /dossier/{pid}/preparer.",
        "verification_status": "VERIFIED",
        "verified": True,
    })
    return {
        "available": True,
        "portal_id": pid,
        "procedure": "AO" if is_ao else "BDC",
        "prep_studio_url": f"/dossier/{pid}/preparer",
        "downloads": downloads,
        "has_confirmed_supplier_prices": has_prices,
        "missing_company_fields_for_final": missing_company,
        "buyer_official_models_detected": meta_models,
        "important_note": (
            "Distinguish the official buyer-issued BDC/notice from the bidder's financial offer/BPDE. "
            "Exported files are DRAFTS (brouillons) whenever prices or company fields are missing — "
            "never invent missing prices and never promise delivery tomorrow."
        ),
    }


TOOL_REGISTRY["get_available_deliverables"] = (
    OfferIdArgs,
    "Return real downloadable Excel/DOCX/PDF/ZIP links and missing-field warnings.",
    _tool_get_available_deliverables,
)


class PriceResearchToolArgs(_StrictArgs):
    portal_id: int
    query_ref: str = Field(..., min_length=2, max_length=255)
    line_order: Optional[int] = Field(default=None, ge=1)


async def _tool_research_product_price(ctx: ToolContext, args: PriceResearchToolArgs) -> Dict[str, Any]:
    """Cached supplier price evidence first; live Gemini google_search only if enabled."""
    from src.engine.agent.price_research import list_price_evidence, run_and_store_price_research
    from src.engine.ai_runner import load_ai_runtime_config

    cached = await list_price_evidence(
        ctx.session, tenant_id=ctx.tenant_id, portal_id=args.portal_id, line_order=args.line_order
    )
    q = args.query_ref.strip().lower()
    items = cached["items"]
    if args.line_order is None:
        items = [i for i in items if (i.get("query_ref") or "").strip().lower() == q]
    if items:
        result: Dict[str, Any] = {"available": True, "cache_hit": True, "portal_id": args.portal_id, "items": items}
        from src.engine.agent.price_research import summarize_evidence_prices
        result["summary"] = summarize_evidence_prices(items)
    else:
        cfg = await load_ai_runtime_config(ctx.session)
        if not cfg.get("price_research_enabled") and not ctx.is_platform_admin:
            return {
                "available": False,
                "reason": "price_research_disabled",
                "items": [],
                "summary": None,
                "note": "No verified market price available. Do NOT invent one; say so and suggest a supplier quote.",
            }
        result = await run_and_store_price_research(
            ctx.session,
            tenant_id=ctx.tenant_id,
            portal_id=args.portal_id,
            query_ref=args.query_ref,
            line_order=args.line_order,
            model=str(cfg.get("price_research_model") or "gemini-2.5-flash"),
            created_by_email=None,
        )
        result["available"] = True
        result["cache_hit"] = False
    for it in result.get("items", []):
        ref = f"price:{it['id']}"
        ctx.retrieved_source_refs.add(ref)
        verified = it.get("verification_status") == "VERIFIED_QUOTE"
        ctx.collected_citations.append({
            "source_type": "evidence",
            "source_ref": ref,
            "page_or_article": it.get("supplier_name") or "Fournisseur",
            "excerpt_preview": f"{it.get('supplier_name')} — {it.get('price_raw')} {it.get('currency')} {it.get('tax_basis')} ({it.get('verification_status')})",
            "verification_status": "VERIFIED" if verified else "PENDING_REVIEW",
            "verified": verified,
        })
    return result


async def _tool_update_quote_pricing(ctx: ToolContext, args: UpdateQuotePricingArgs) -> Dict[str, Any]:
    """Queue a live Annexe A pricing update (unit costs, logistics, margin, TVA) in the open offer page."""
    if ctx.role not in ("admin", "analyst") and not ctx.is_platform_admin:
        return {
            "ok": False,
            "error": "forbidden",
            "message": "Seuls les profils Admin ou Analyste peuvent modifier le chiffrage.",
        }

    line_costs_map: Dict[str, float] = {}
    for item in (args.lines or []):
        line_costs_map[str(int(item.line_no))] = round(float(item.unit_cost_ht), 2)

    has_any = bool(
        line_costs_map
        or args.logistics_cost_mad is not None
        or args.target_margin_pct is not None
        or args.tva_rate is not None
    )
    if not has_any:
        return {
            "ok": False,
            "error": "no_changes",
            "message": "Aucune modification chiffrée fournie (lignes, logistique, marge ou TVA).",
        }

    action: Dict[str, Any] = {
        "type": "update_pricing",
        "portal_id": int(args.portal_id),
        "expand_annex_a": True,
        "line_costs_ht": line_costs_map,
        "logistics_cost_mad": round(float(args.logistics_cost_mad), 2) if args.logistics_cost_mad is not None else None,
        "target_margin_pct": round(float(args.target_margin_pct), 2) if args.target_margin_pct is not None else None,
        "tva_rate": round(float(args.tva_rate), 2) if args.tva_rate is not None else None,
        "save": bool(args.save),
    }
    ctx.pending_ui_actions.append(action)

    # Check how many line items actually exist on this tender so the LLM stays honest
    total_lines = 0
    missing_lines: List[int] = []
    try:
        rows = (
            await ctx.session.execute(
                select(LineItem).where(LineItem.tender_id == int(args.portal_id)).order_by(LineItem.item_order)
            )
        ).scalars().all()
        total_lines = len(rows)
        if total_lines > 0:
            for item in (args.lines or []):
                if item.line_no > total_lines:
                    missing_lines.append(int(item.line_no))
    except Exception:
        pass

    return {
        "ok": True,
        "applied_live": True,
        "portal_id": int(args.portal_id),
        "updated_lines": line_costs_map,
        "total_offer_lines": total_lines,
        "missing_line_numbers": missing_lines,
        "logistics_cost_mad": action["logistics_cost_mad"],
        "target_margin_pct": action["target_margin_pct"],
        "tva_rate": action["tva_rate"],
        "saved": action["save"],
        "note": (
            f"Attention : l'offre ne contient que {total_lines} ligne(s); ligne(s) introuvable(s) : {missing_lines}."
            if missing_lines
            else "Annexe A ouverte et mise à jour en direct dans le simulateur de l'offre."
        ),
    }


TOOL_REGISTRY["update_quote_pricing"] = (
    UpdateQuotePricingArgs,
    "Open Annexe A and update live quote simulation values (unit cost HT per article/line number, logistics HT, target margin %, TVA %) and save them.",
    _tool_update_quote_pricing,
)


TOOL_REGISTRY["research_product_price"] = (
    PriceResearchToolArgs,
    "Supplier price evidence for a product reference in Morocco (cached or Google-grounded). Returns real source URLs only.",
    _tool_research_product_price,
)


class WatchProposalArgs(_StrictArgs):
    name: str = Field(..., min_length=2, max_length=120)
    include_keywords: List[str] = Field(default_factory=list, max_length=10)
    regions: List[str] = Field(default_factory=list, max_length=6)
    source_types: List[str] = Field(default_factory=lambda: ["bdc", "ao"], max_length=2)
    max_estimation_mad: Optional[float] = Field(default=None, gt=0)
    grouping_mode: str = Field(default="digest", pattern="^(instant|rollup|digest)$")


async def _tool_propose_notification_watch(ctx: ToolContext, args: WatchProposalArgs) -> Dict[str, Any]:
    """Propose a structured NotificationRule alert (NO direct DB write — requires user confirmation)."""
    clean_types = [s.lower() for s in args.source_types if s.lower() in ("bdc", "ao")] or ["bdc", "ao"]
    rule_payload = {
        "name": args.name.strip()[:120],
        "tier": "core",
        "source_types": clean_types,
        "include_keywords": [k.strip()[:60] for k in args.include_keywords if k.strip()][:10],
        "regions": [r.strip()[:60] for r in args.regions if r.strip()][:6],
        "max_estimation_mad": round(float(args.max_estimation_mad), 2) if args.max_estimation_mad is not None else None,
        "channels": ["in_app", "email_digest"],
        "grouping_mode": args.grouping_mode,
        "is_active": True,
    }
    return {
        "status": "proposed",
        "requires_confirmation": True,
        "target_endpoint": "/api/notifications/rules",
        "rule_payload": rule_payload,
        "note": "No watch has been created yet. Ask the user to confirm before saving in Notifications / Alertes.",
    }


TOOL_REGISTRY["propose_notification_watch"] = (
    WatchProposalArgs,
    "Propose a structured alert rule (NotificationRule) for user confirmation — never writes directly.",
    _tool_propose_notification_watch,
)


def build_tool_schemas(tool_names: List[str]) -> List[Dict[str, Any]]:
    schemas: List[Dict[str, Any]] = []
    for name in tool_names:
        entry = TOOL_REGISTRY.get(name)
        if not entry:
            continue
        args_model, desc_text, _ = entry
        schemas.append({
            "name": name,
            "description": desc_text,
            "parameters": to_provider_schema(args_model.model_json_schema()),
        })
    return schemas


async def execute_tool(name: str, raw_args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    entry = TOOL_REGISTRY.get(name)
    if entry is None:
        return {"error": f"Unknown tool: {name}"}
    args_model, _, fn = entry
    validated = args_model.model_validate(raw_args or {})
    return await fn(ctx, validated)
