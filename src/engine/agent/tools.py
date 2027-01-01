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
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import logging
import operator
from pathlib import Path
import re
from typing import Any, Callable, Coroutine, Dict, List, Literal, Optional, Set, Type
import zipfile
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.engine.agent.dce_indexer import chunk_dce_pages, search_tenant_dce_chunks
from src.engine.agent.glossary import expand_query_terms
from src.engine.agent.law_config import search_legal_rules
from src.engine.agent.sanitizer import wrap_untrusted_dce
from src.engine.agent.validator import run_deterministic_validator
from src.models.agent import AgentKnowledgeGap
from src.models.ai_auto import AiAnalysisRun, OfferEvidenceDocument
from src.models.preparation import TenderPreparation
from src.models.tender import AoDetail, Award, Buyer, LineItem, Tender, TenderChangeLog

logger = logging.getLogger(__name__)
MOROCCO_TZ = ZoneInfo("Africa/Casablanca")

MAX_ZIP_MEMBERS = 40
MAX_ZIP_MEMBER_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_ZIP_TOTAL_BYTES = 150 * 1024 * 1024  # 150 MB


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
    thread_id: Optional[Any] = None
    language: str = "fr"
    retrieved_source_refs: Set[str] = field(default_factory=set)
    collected_citations: List[Dict[str, Any]] = field(default_factory=list)
    pending_ui_actions: List[Dict[str, Any]] = field(default_factory=list)
    pending_proposals: List[Dict[str, Any]] = field(default_factory=list)
    radar_context: Optional[Dict[str, Any]] = None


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


class SimilarOffersArgs(_StrictArgs):
    portal_id: Optional[int] = Field(default=None, description="Reference tender portal_id to match against.")
    query: Optional[str] = Field(default=None, max_length=240, description="Keywords or subject when searching without a portal_id.")
    scope: str = Field(default="both", pattern="^(active|closed_awards|both)$")
    source_type: Optional[str] = Field(default=None, pattern="^(bdc|ao)$")
    same_buyer_only: bool = Field(default=False)
    min_similarity: float = Field(default=28.0, ge=10.0, le=95.0)
    limit: int = Field(default=6, ge=1, le=12)
    max_days_back: int = Field(default=540, ge=30, le=1825)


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
    source_type: Optional[str] = Field(
        default=None,
        description="Optional evidence source type: supplier_quote, purchase_invoice, contracted_price, or manual_estimate.",
    )
    source_reference: Optional[str] = Field(
        default=None,
        max_length=160,
        description="Optional supplier quote/invoice reference (e.g. DEV-DISWAY-2026-114).",
    )
    observed_at: Optional[str] = Field(default=None, max_length=40)
    valid_until: Optional[str] = Field(default=None, max_length=40)


class UpdateQuotePricingArgs(_StrictArgs):
    portal_id: int
    lines: Optional[List[QuoteLineUpdate]] = Field(
        default=None,
        description="List of articles to update with new unit cost HT in MAD (and optional supplier quote reference).",
    )
    logistics_cost_mad: Optional[float] = Field(default=None, ge=0.0)
    cost_components_ht: Optional[Dict[str, float]] = Field(
        default=None,
        description="Optional structured indirect costs HT: transport_ht, customs_ht, installation_ht, labour_ht, subcontracting_ht, warranty_ht, guarantee_fees_ht, financing_ht, overheads_ht, contingency_ht.",
    )
    target_margin_pct: Optional[float] = Field(default=None, ge=0.0, le=80.0)
    margin_basis: Optional[str] = Field(
        default=None,
        description="Optional margin basis: 'markup' (sur coût HT) or 'margin' (marge brute sur prix de vente HT).",
    )
    tva_rate: Optional[float] = Field(default=None, ge=0.0, le=30.0)
    save: bool = Field(default=True, description="Persist the updated quote immediately.")


# Intent -> strictly minimal tool subset (saves 1.5k–2.5k schema tokens per turn!)
INTENT_TOOL_SUBSETS: Dict[str, List[str]] = {
    "offer_qa": ["get_offer_summary", "get_line_items", "search_offer_documents", "check_tender_document_readiness", "get_dossier_data", "calc"],
    "dce_clause": ["get_offer_summary", "search_offer_documents", "detect_dce_conflicts", "open_document_at", "build_requirements_matrix"],
    "pricing": ["record_supplier_price", "price_whatif", "compute_reference_price", "find_similar_offers_and_awards", "query_radar_data", "calc"],
    "law_qa": ["search_law", "get_offer_summary", "compute_reference_price", "check_art91_buyer_headroom", "log_knowledge_gap"],
    "validator": ["run_validator_review", "check_tender_document_readiness", "build_requirements_matrix", "detect_dce_conflicts", "suggest_decision", "search_offer_documents"],
    "radar_qa": ["query_radar_data", "check_art91_buyer_headroom", "find_similar_offers_and_awards", "query_jal_competitive_intel", "get_radar_kpis", "search_offers", "propose_notification_watch"],
    "doc_generate": ["start_document_session", "capture_field", "prefill_document", "update_company_field", "draft_clarification_request"],
    "doc_edit": ["update_quote_pricing", "get_available_deliverables", "get_dossier_data", "get_offer_summary", "calc"],
    "documents_qa": ["query_company_documents", "get_documents_readiness_summary", "check_tender_document_readiness", "get_document_renewal_guide", "list_dossier_reminders", "set_reminder", "navigate_to_page"],
    "notifications": ["watch_entity", "set_reminder", "list_dossier_reminders", "cancel_reminder", "list_notification_watches", "propose_notification_watch", "update_notification_preferences", "get_offer_summary", "navigate_to_page"],
    "mixed": ["get_offer_summary", "get_dossier_data", "query_radar_data", "check_art91_buyer_headroom", "find_similar_offers_and_awards", "query_jal_competitive_intel", "calc"],
    "app_help": ["navigate_to_page", "get_document_renewal_guide", "get_documents_readiness_summary", "list_dossier_reminders", "list_notification_watches", "get_ops_health", "start_offer_analysis"],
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
    buyer_slug = None
    buyer_city = None
    if getattr(tender, "buyer_id", None):
        b = (await ctx.session.execute(select(Buyer).where(Buyer.id == tender.buyer_id))).scalar_one_or_none()
        if b is not None:
            buyer_name = getattr(b, "official_name", None)
            buyer_slug = getattr(b, "slug", None)
            buyer_city = getattr(b, "city", None)

    ao = (await ctx.session.execute(select(AoDetail).where(AoDetail.tender_id == args.portal_id))).scalar_one_or_none()
    aw = (await ctx.session.execute(select(Award).where(Award.tender_id == args.portal_id).limit(1))).scalar_one_or_none()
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

    # Build deterministic document inventory using real DB columns (`attachment_available`, `attachment_url`)
    # plus cached local archive presence so the agent never falsely claims attachments/BPDE are missing.
    line_item_count = len(items)
    local_zip = Path("data/attachments") / f"tender_{int(args.portal_id)}.zip"
    has_local_zip = local_zip.exists()
    att_url = getattr(tender, "attachment_url", None)
    has_att = bool(getattr(tender, "attachment_available", False) or att_url or has_local_zip)
    att_name = str(att_url or (local_zip.name if has_local_zip else "")).lower()
    zip_members: List[str] = []
    if has_local_zip:
        try:
            with zipfile.ZipFile(local_zip, "r") as zf:
                zip_members = [Path(n).name for n in zf.namelist()[:20] if not n.endswith("/")]
        except Exception:
            zip_members = []
    members_joined = " ".join(m.lower() for m in zip_members) + " " + att_name
    document_inventory = {
        "avis_achat": "AVAILABLE" if has_att else "NOT_IDENTIFIED",
        "local_archive_ready": has_local_zip,
        "archive_files": zip_members[:10],
        "bpde_boq": f"AVAILABLE ({line_item_count} lignes extraites)" if line_item_count > 0 else ("CHECK_ATTACHMENT" if has_att else "NOT_IDENTIFIED"),
        "cps_separe": "FOUND" if "cps" in members_joined else "NOT_IDENTIFIED_IN_FILENAME",
        "rc_separe": "FOUND" if any(k in members_joined for k in ("rc", "reglement", "règlement")) else "NOT_IDENTIFIED_IN_FILENAME",
        "plans_execution": "FOUND" if any(k in members_joined for k in ("plan", "profil", "dwg", "dxf")) else "NOT_IDENTIFIED",
        "grounding_note": "Ne jamais confondre le numéro d'une ligne BPDE (ex. ligne 11) avec une clause contractuelle. Si une durée d'exécution n'est pas écrite explicitement dans les pièces, répondre NON PRÉCISÉ.",
    }

    pub_local = None
    if getattr(tender, "published_at", None) is not None:
        pdt = tender.published_at
        if pdt.tzinfo is None:
            pdt = pdt.replace(tzinfo=timezone.utc)
        pub_local = pdt.astimezone(ZoneInfo("Africa/Casablanca")).strftime("%d/%m/%Y")

    ao_summary = None
    if ao is not None:
        ao_summary = {
            "procedure_type": ao.procedure_type,
            "procedure_label": ao.procedure_label,
            "attribution_mode": ao.attribution_mode,
            "contract_form": ao.contract_form,
            "is_alloti": bool(ao.is_alloti),
            "lots_count": int(ao.lots_count or 0),
            "is_offre_spontanee": bool(ao.is_offre_spontanee),
            "visite_obligatoire": bool(ao.visite_obligatoire),
            "visite_date": ao.visite_date,
            "references_requises": list(ao.references_requises or [])[:6],
            "dce_status": ao.dce_status,
            "dce_url": ao.dce_url,
        }

    award_summary = None
    award_lots_summary: List[Dict[str, Any]] = []
    jal_archive_summary: Optional[Dict[str, Any]] = None
    canonical_link_info: Dict[str, Any] = {
        "record_role": getattr(tender, "record_role", None) or "consultation",
        "canonical_tender_id": getattr(tender, "canonical_tender_id", None),
        "is_result_notice": (getattr(tender, "record_role", None) or "") == "result_notice",
        "related_notice_ids": [],
    }

    try:
        from src.models.tender import AoAwardLot, AoJalExtraction
        # Resolve canonical linkage (#3) without double-counting paired AO & result notice
        lookup_ids: List[int] = [int(args.portal_id)]
        canon_id = getattr(tender, "canonical_tender_id", None)
        if canon_id is not None and int(canon_id) != int(args.portal_id):
            lookup_ids.append(int(canon_id))
        linked_rows = (
            await ctx.session.execute(
                select(Tender.portal_id, Tender.reference, Tender.record_role)
                .where(
                    or_(
                        Tender.portal_id == int(canon_id or args.portal_id),
                        Tender.canonical_tender_id == int(canon_id or args.portal_id),
                    )
                )
                .limit(6)
            )
        ).all()
        for l_pid, l_ref, l_role in linked_rows:
            if int(l_pid) != int(args.portal_id):
                canonical_link_info["related_notice_ids"].append({
                    "portal_id": int(l_pid),
                    "reference": l_ref,
                    "record_role": l_role or "result_notice",
                    "url": f"/{'ao' if (tender.source_type or '').lower() == 'ao' else 'avis'}/{int(l_pid)}",
                })
                if int(l_pid) not in lookup_ids:
                    lookup_ids.append(int(l_pid))

        # Load per-lot attributions & groupement members (#1 + #3)
        lot_rows = (
            await ctx.session.execute(
                select(AoAwardLot)
                .where(AoAwardLot.tender_id.in_(lookup_ids))
                .order_by(AoAwardLot.lot_no.asc().nullslast(), AoAwardLot.created_at.desc())
                .limit(50)
            )
        ).scalars().all()
        for lr in lot_rows:
            award_lots_summary.append({
                "lot_no": lr.lot_no,
                "lot_title": (lr.lot_title or "")[:120] or None,
                "lot_status": lr.lot_status,
                "winner_name": lr.winner_name,
                "is_groupement": bool(lr.is_groupement),
                "groupement_members": list(lr.groupement_members or []) if lr.groupement_members else [],
                "amount_mad": float(lr.amount_mad) if lr.amount_mad is not None else None,
                "tax_basis": lr.tax_basis,
                "award_date": lr.award_date.isoformat() if lr.award_date else None,
                "source_url": lr.source_url,
            })

        # Load latest JAL PDF extraction provenance & verbatim snippet (#1)
        jal_row = (
            await ctx.session.execute(
                select(AoJalExtraction)
                .where(AoJalExtraction.tender_id.in_(lookup_ids))
                .order_by(AoJalExtraction.anchor_verified.desc(), AoJalExtraction.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if jal_row is not None:
            jal_archive_summary = {
                "extractor_kind": jal_row.extractor_kind,
                "prompt_version": jal_row.prompt_version,
                "outcome": jal_row.outcome,
                "winner_names": list(jal_row.winner_names or []),
                "amount_mad": float(jal_row.amount_mad) if jal_row.amount_mad is not None else None,
                "tax_basis": jal_row.tax_basis,
                "award_date": jal_row.award_date.isoformat() if jal_row.award_date else None,
                "opening_date": jal_row.opening_date.isoformat() if jal_row.opening_date else None,
                "anchor_verified": bool(jal_row.anchor_verified),
                "ocr_excerpt": (jal_row.ocr_text or "").strip()[:500] or None,
                "source_url": jal_row.source_url,
            }
            jal_ref = f"jal:{jal_row.tender_id}"
            ctx.retrieved_source_refs.add(jal_ref)
            ctx.collected_citations.append({
                "source_type": "evidence",
                "source_ref": jal_ref,
                "page_or_article": f"Avis résultat JAL ({'vérifié' if jal_row.anchor_verified else 'non vérifié'})",
                "excerpt_preview": (jal_row.ocr_text or "")[:160],
                "verification_status": "VERIFIED" if jal_row.anchor_verified else "UNVERIFIED",
                "verified": bool(jal_row.anchor_verified),
            })

        # If award wasn't directly on this tender_id, check canonical/linked tender
        if aw is None and len(lookup_ids) > 1:
            aw = (
                await ctx.session.execute(
                    select(Award).where(Award.tender_id.in_(lookup_ids)).limit(1)
                )
            ).scalar_one_or_none()
    except Exception:
        pass

    # Split slash-joined multi-winner strings into distinct member companies (#3)
    def _split_consortium_names(raw_winner: Optional[str]) -> List[str]:
        if not raw_winner:
            return []
        parts = [p.strip() for p in re.split(r"\s+/\s+", raw_winner) if p.strip()]
        if len(parts) < 2:
            return []
        try:
            from src.engine.competitor_radar import is_non_company_winner
            return [p for p in parts if not is_non_company_winner(p)]
        except Exception:
            return parts

    if aw is not None:
        w_members = _split_consortium_names(aw.winner_name)
        verification_label = (
            "verified_jal"
            if (jal_archive_summary and jal_archive_summary.get("anchor_verified"))
            else ("ao_result_card_unverified" if (tender.source_type or "").lower() == "ao" and getattr(aw, "extraction_method", None) == "ao_result_card" else "portal_award")
        )
        award_summary = {
            "status": aw.status,
            "winner_name": aw.winner_name,
            "is_multi_winner": len(w_members) >= 2 or len(award_lots_summary) > 1,
            "member_winners": w_members,
            "amount_ttc_mad": float(aw.amount_ttc) if getattr(aw, "amount_ttc", None) is not None else None,
            "devis_received_count": getattr(aw, "devis_received_count", None),
            "published_at": aw.published_at.isoformat() if getattr(aw, "published_at", None) else None,
            "verification_source": verification_label,
            "lots_count": len(award_lots_summary),
            "lots": award_lots_summary[:25],
        }
    elif award_lots_summary:
        award_summary = {
            "status": "Attribué (lots)",
            "winner_name": None,
            "is_multi_winner": len(award_lots_summary) > 1,
            "member_winners": [],
            "amount_ttc_mad": None,
            "devis_received_count": None,
            "published_at": None,
            "verification_source": "ao_award_lots",
            "lots_count": len(award_lots_summary),
            "lots": award_lots_summary[:25],
        }

    # Relaunch chain & withdrawn/cancelled diagnosis (#5)
    relaunch_chain: Dict[str, List[Dict[str, Any]]] = {"previous": [], "next": []}
    try:
        from src.engine.dossier_followup import DossierFollowupService
        if (tender.source_type or "bdc").lower() == "bdc" and getattr(tender, "buyer_id", None):
            relaunch_chain = await DossierFollowupService.find_bdc_relaunch_chain(
                ctx.session,
                tender,
                max_days=45,
            )
    except Exception:
        relaunch_chain = {"previous": [], "next": []}

    return {
        "found": True,
        "portal_id": tender.portal_id,
        "source_type": tender.source_type,
        "reference": tender.reference,
        "title": tender.title,
        "main_category": getattr(tender, "main_category", None),
        "prestation_type": getattr(tender, "prestation_type", None),
        "execution_location": getattr(tender, "execution_location", None),
        "city": getattr(tender, "normalized_city", None) or buyer_city,
        "region": getattr(tender, "normalized_region", None),
        "buyer": buyer_name,
        "buyer_slug": buyer_slug,
        "published_casablanca": pub_local,
        "deadline_casablanca": deadline_local,
        "status": tender.status,
        "attachment_available": bool(getattr(tender, "attachment_available", False)),
        "attachment_url": att_url,
        "offer_url": f"/{'ao' if (tender.source_type or '').lower() == 'ao' else 'avis'}/{int(tender.portal_id)}",
        "document_inventory": document_inventory,
        "recent_changes": recent_changes,
        "relaunch_chain": relaunch_chain,
        "active_lot": ctx.lot_num,
        "is_alloti": bool(getattr(ao, "is_alloti", False)) if ao is not None else False,
        "lots_count": int(getattr(ao, "lots_count", 0) or 0) if ao is not None else 0,
        "estimation_mad": float(ao.estimation_mad) if (ao and getattr(ao, "estimation_mad", None) is not None) else None,
        "caution_provisoire_mad": (
            float(ao.caution_provisoire_mad)
            if (ao and getattr(ao, "caution_provisoire_mad", None) is not None)
            else None
        ),
        "ao_detail": ao_summary,
        "canonical_link": canonical_link_info,
        "award": award_summary,
        "jal_extraction": jal_archive_summary,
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
        "analysis_mode": report.get("analysis_mode") or "pre_bid",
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
    meta = dict(prep.analysis_meta or {}) if prep is not None else {}
    annexe_a = None
    try:
        from src.engine.cost_estimator import CostEstimator

        tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == args.portal_id))).scalar_one_or_none()
        if tender is not None:
            li_rows = list(
                (
                    await ctx.session.execute(
                        select(LineItem).where(LineItem.tender_id == args.portal_id).order_by(LineItem.item_order)
                    )
                ).scalars().all()
            )
            t_source = getattr(tender, "source_type", "bdc") or "bdc"
            est = CostEstimator.estimate_tender(
                portal_id=args.portal_id,
                source_type=t_source,
                title=tender.title or "",
                line_items=li_rows,
                saved_override=meta.get("pricing_override"),
            )
            annexe_a = {
                "estimation_source": est.get("estimation_source"),
                "cost_min_ht": est.get("cost_min_ht"),
                "base_cost_ht": est.get("base_cost_ht"),
                "cost_max_ht": est.get("cost_max_ht"),
                "logistics_cost_mad": est.get("logistics_cost_mad"),
                "target_margin_pct": est.get("target_margin_pct"),
                "tva_rate": est.get("tva_rate"),
                "floor_price_ttc": est.get("floor_price_ttc"),
                "recommended_bid_ttc": est.get("recommended_bid_ttc"),
                "gross_margin_mad": est.get("gross_margin_mad"),
                "line_estimates": [
                    {
                        "item_order": le.get("item_order"),
                        "unit": le.get("unit"),
                        "quantity": le.get("quantity"),
                        "unit_min_ht": le.get("unit_min_ht"),
                        "unit_cost_ht": le.get("unit_cost_ht"),
                        "unit_max_ht": le.get("unit_max_ht"),
                        "rationale": le.get("rationale"),
                    }
                    for le in (est.get("line_estimates") or [])[:15]
                ],
            }
    except Exception as exc:
        logger.debug("Annexe A simulation unavailable for portal_id=%s: %s", args.portal_id, type(exc).__name__)

    bpde_overrides = [x for x in (meta.get("bpde_overrides") or []) if isinstance(x, dict)]
    pricing_limits_summary = None
    try:
        from src.models.ai_auto import AiAnalysisRun

        ar = (
            await ctx.session.execute(
                select(AiAnalysisRun)
                .where(
                    AiAnalysisRun.tenant_id == ctx.tenant_id,
                    AiAnalysisRun.portal_id == args.portal_id,
                    AiAnalysisRun.status == "ok",
                    AiAnalysisRun.schema_version == "3.0",
                )
                .order_by(AiAnalysisRun.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        pl = (ar.result_json or {}).get("pricing_limits") if (ar and isinstance(ar.result_json, dict)) else None
        if isinstance(pl, dict):
            pricing_limits_summary = {
                "regulation_regime": pl.get("regulation_regime"),
                "thresholds_source": pl.get("thresholds_source"),
                "estimation_mad_ttc": pl.get("estimation_mad_ttc"),
                "estimation_mad_ht": pl.get("estimation_mad_ht"),
                "legal_low_ttc": pl.get("legal_low_ttc"),
                "legal_ceiling_ttc": pl.get("legal_ceiling_ttc"),
                "hard_floor_ttc": pl.get("hard_floor_ttc"),
                "hard_ceiling_ttc": pl.get("hard_ceiling_ttc"),
                "profitability_status": pl.get("profitability_status"),
                "payment_days": pl.get("payment_days"),
                "warranty_months": pl.get("warranty_months"),
                "caution_provisoire_mad": pl.get("caution_provisoire_mad"),
                "caution_definitive_pct": pl.get("caution_definitive_pct"),
                "retenue_garantie_pct": pl.get("retenue_garantie_pct"),
                "penalty_per_day_mad": pl.get("penalty_per_day_mad"),
                "bpde_overrides_count": pl.get("bpde_overrides_count"),
                "bpde_missing_qty_alerts": (pl.get("bpde_missing_qty_alerts") or [])[:8],
                "payment_calendar_summary": (
                    {
                        "cadence_label": (pl.get("payment_calendar") or {}).get("cadence_label"),
                        "effective_first_cash_days": (pl.get("payment_calendar") or {}).get("effective_first_cash_days"),
                        "effective_stress_cash_days": (pl.get("payment_calendar") or {}).get("effective_stress_cash_days"),
                        "peak_bfr_mad": ((pl.get("payment_calendar") or {}).get("base") or {}).get("peak_bfr_mad"),
                        "financing_cost_ht": ((pl.get("payment_calendar") or {}).get("base") or {}).get("financing_cost_ht"),
                        "retenue_garantie_pct": (pl.get("payment_calendar") or {}).get("retenue_garantie_pct"),
                        "retenue_release_months": (pl.get("payment_calendar") or {}).get("retenue_release_months"),
                        "conservation_ok": (pl.get("payment_calendar") or {}).get("conservation_ok"),
                        "evidence_tags": (pl.get("payment_calendar") or {}).get("evidence_tags"),
                        "buyer_questions": ((pl.get("payment_calendar") or {}).get("buyer_questions") or [])[:5],
                    }
                    if isinstance(pl.get("payment_calendar"), dict)
                    else None
                ),
            }
    except Exception:
        pricing_limits_summary = None

    if prep is None and annexe_a is None and not pricing_limits_summary and not bpde_overrides:
        return {"found": False, "portal_id": args.portal_id}
    ref = f"prep:{args.portal_id}"
    ctx.retrieved_source_refs.add(ref)
    checklist = (prep.checklist or []) if prep is not None else []
    done_cnt = sum(1 for c in checklist if isinstance(c, dict) and c.get("done"))
    return {
        "found": True,
        "checklist_done": done_cnt,
        "checklist_total": len(checklist),
        "sourcing_items_count": len((prep.sourcing_items or []) if prep is not None else []),
        "notes_preview": ((prep.notes or "")[:300]) if prep is not None else "",
        "annexe_a_simulation": annexe_a,
        "bpde_overrides": bpde_overrides[:40],
        "pricing_limits_summary": pricing_limits_summary,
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
    from collections import Counter
    import statistics
    from urllib.parse import quote

    pat = f"%{args.query.strip()}%"
    if args.entity_type == "competitor":
        stmt = select(Award).where(Award.winner_name.ilike(pat)).order_by(desc(Award.published_at)).limit(50)
    else:
        stmt = select(Award).where(Award.buyer_name_raw.ilike(pat)).order_by(desc(Award.published_at)).limit(50)
    rows = (await ctx.session.execute(stmt)).scalars().all()
    ref = f"radar:{args.entity_type}:{args.query.strip().lower()[:40]}"
    ctx.retrieved_source_refs.add(ref)
    if not rows:
        return {"found": False, "entity_type": args.entity_type, "query": args.query, "label": "indicatif"}

    amounts = [float(r.amount_ttc) for r in rows if getattr(r, "amount_ttc", None) is not None and float(r.amount_ttc) > 0]
    bidders = [int(r.devis_received_count) for r in rows if getattr(r, "devis_received_count", None) is not None]
    infructueux = sum(1 for r in rows if "infruct" in str(getattr(r, "status", "") or "").lower())
    total_mad = round(sum(amounts), 2) if amounts else 0.0
    avg_mad = round(total_mad / len(amounts), 2) if amounts else None
    median_mad = round(float(statistics.median(amounts)), 2) if amounts else None
    min_mad = round(min(amounts), 2) if amounts else None
    max_mad = round(max(amounts), 2) if amounts else None
    avg_bid = round(sum(bidders) / len(bidders), 2) if bidders else None

    winner_counts: Counter = Counter()
    winner_totals: Dict[str, float] = {}
    sector_counts: Counter = Counter()
    canonical_name = args.query.strip()
    if args.entity_type != "competitor" and rows:
        canonical_name = str(getattr(rows[0], "buyer_name_raw", "") or canonical_name).strip()

    _placeholder_winners = {"infructueux", "-", "none", "non précisé", "non precise", "attribué (voir avis ao)", "attribue (voir avis ao)"}
    unnamed_awards_count = 0
    named_award_dicts: List[Dict[str, Any]] = []
    for r in rows:
        w = str(getattr(r, "winner_name", "") or "").strip()
        w_low = w.lower()
        amt_v = float(r.amount_ttc) if getattr(r, "amount_ttc", None) is not None else 0.0
        if w and w_low not in _placeholder_winners and "voir avis" not in w_low:
            winner_counts[w] += 1
            winner_totals[w] = winner_totals.get(w, 0.0) + amt_v
            named_award_dicts.append({"winner_name": w, "amount_ttc": amt_v})
        elif "infruct" not in str(getattr(r, "status", "") or "").lower():
            unnamed_awards_count += 1
        sec = str(getattr(r, "sector_slug", "") or "").strip()
        if sec:
            sector_counts[sec] += 1

    top_winners = [
        {"name": name, "count": cnt, "total_mad": round(winner_totals.get(name, 0.0), 2)}
        for name, cnt in winner_counts.most_common(5)
    ]
    top_sectors = [{"sector": sec, "count": cnt} for sec, cnt in sector_counts.most_common(5)]
    radar_url = (
        f"/radar/concurrent/{quote(canonical_name, safe='')}"
        if args.entity_type == "competitor"
        else f"/radar/acheteur/{quote(canonical_name, safe='')}"
    )

    concentration: Optional[Dict[str, Any]] = None
    if args.entity_type != "competitor" and named_award_dicts:
        try:
            from src.engine.buyer_radar import _compute_concentration_metrics

            conc_raw = _compute_concentration_metrics(named_award_dicts)
            concentration = {
                "distinct_winners_count": conc_raw.get("distinct_winners_count"),
                "top_winner_name": conc_raw.get("top_winner_name"),
                "top_winner_share_pct": conc_raw.get("top_winner_share_pct"),
                "hhi_index": conc_raw.get("hhi_index"),
                "competition_verdict": conc_raw.get("competition_verdict"),
                "named_sample_count": len(named_award_dicts),
                "unnamed_awards_count": unnamed_awards_count,
                "note": "Calculé uniquement sur les attributions dont le nom du titulaire est publié — une concentration élevée ne prouve pas une irrégularité.",
            }
        except Exception:
            concentration = None

    ctx.collected_citations.append({
        "source_type": "radar",
        "source_ref": ref,
        "page_or_article": f"Radar ({args.entity_type})",
        "excerpt_preview": f"{len(rows)} attribution(s) observée(s), total {total_mad:,.0f} MAD TTC, médiane {median_mad or 0:,.0f} MAD (échantillon ≤ 50).",
        "verification_status": "INDICATIF",
        "verified": False,
    })
    return {
        "found": True,
        "entity_type": args.entity_type,
        "query": canonical_name,
        "sample_count": len(rows),
        "total_awarded_mad_sample": total_mad,
        "avg_award_mad_sample": avg_mad,
        "median_award_mad_sample": median_mad,
        "min_award_mad_sample": min_mad,
        "max_award_mad_sample": max_mad,
        "avg_bidders_sample": avg_bid,
        "infructueux_count": infructueux,
        "concentration": concentration,
        "top_winners": top_winners,
        "top_sectors": top_sectors,
        "radar_url": radar_url,
        "label": "indicatif — échantillon des 50 dernières attributions (non annuel)",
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
    """Safely evaluate Decimal arithmetic containing only numbers and + - * / ( ) . %.

    Supports `%` as percent of the left operand for `*`, `/`, `+`, `-`:
      - "1000*20%" -> 200.0
      - "1000+20%" -> 1200.0
      - "1000-10%" -> 900.0
    """
    cleaned = (expr or "").strip().replace(",", ".").replace("×", "*").replace("÷", "/")
    if not cleaned or len(cleaned) > 160:
        raise ValueError("Expression vide ou trop longue.")
    allowed_chars = set("0123456789.+-*/()% \t")
    if any(ch not in allowed_chars for ch in cleaned):
        raise ValueError("Caractères non autorisés dans l'expression.")

    # Rewrite `<left> <op> <pct>%` into Decimal-safe percentage math BEFORE AST parsing
    # 1) `* <num>%` / `/ <num>%` -> `* (<num>/100)` / `/ (<num>/100)`
    cleaned = re.sub(
        r"([*/])\s*(\d+(?:\.\d+)?)\s*%",
        lambda m: f"{m.group(1)} ({m.group(2)}/100)",
        cleaned,
    )
    # 2) Iteratively rewrite chained `<lhs> + <num>%` or `<lhs> - <num>%` left-to-right
    #    e.g. "1000+20%+10%" -> "((1000) * (1 + (20/100))) * (1 + (10/100))" -> 1320.0
    _chain_pat = re.compile(r"^(.+?)\s*([+-])\s*(\d+(?:\.\d+)?)\s*%(.*)$")
    for _ in range(10):
        m_ch = _chain_pat.match(cleaned)
        if not m_ch or not m_ch.group(1).strip():
            break
        lhs, op_ch, pct_val, rest = m_ch.group(1).strip(), m_ch.group(2), m_ch.group(3), m_ch.group(4)
        cleaned = f"(({lhs}) * (1 {op_ch} ({pct_val}/100))){rest}"
    # 3) Standalone `<num>%` -> `(<num>/100)`
    cleaned = re.sub(r"(\d+(?:\.\d+)?)\s*%", lambda m: f"({m.group(1)}/100)", cleaned)

    tree = ast.parse(cleaned, mode="eval")

    def _eval(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            try:
                return Decimal(str(node.value))
            except InvalidOperation as exc:
                raise ValueError("Nombre invalide.") from exc
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BIN_OPS:
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, (ast.Div, ast.Mod)) and right == 0:
                raise ValueError("Division par zéro.")
            return _SAFE_BIN_OPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
            return _SAFE_UNARY_OPS[type(node.op)](_eval(node.operand))
        raise ValueError("Opération non autorisée.")

    return float(round(_eval(tree), 4))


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

    skipped_members: List[Dict[str, Any]] = []
    total_uncompressed = 0
    seen_members = 0

    def _member_sort_key(info: zipfile.ZipInfo) -> tuple[int, str]:
        nm = Path(info.filename).name.lower()
        if re.search(r"(?:^|[^a-z0-9])(additif|rectificatif|modificatif|erratum)(?:$|[^a-z0-9])", nm):
            return (0, nm)
        if re.search(r"(?:^|[^a-z0-9])(rc|reglement|règlement)(?:$|[^a-z0-9])", nm):
            return (1, nm)
        if re.search(r"(?:^|[^a-z0-9])(bpde|bpu|dqe|bordereau|detail[\s_-]*estimatif|détail[\s_-]*estimatif|prix)(?:$|[^a-z0-9])", nm):
            return (2, nm)
        if re.search(r"(?:^|[^a-z0-9])(avis)(?:$|[^a-z0-9])", nm):
            return (3, nm)
        if re.search(r"(?:^|[^a-z0-9])(cps|cctp|tdr|cahier|charge|prescription|technique|descriptif)(?:$|[^a-z0-9])", nm):
            return (4, nm)
        return (5, nm)

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in sorted(zf.infolist(), key=_member_sort_key):
                member = info.filename
                if member.startswith("__MACOSX") or member.endswith(".DS_Store") or member.endswith("/"):
                    continue
                lower = member.lower()
                short_name = Path(member).name
                if not lower.endswith((".pdf", ".docx", ".doc", ".txt", ".csv", ".json")):
                    continue
                seen_members += 1
                if seen_members > MAX_ZIP_MEMBERS:
                    skipped_members.append({"file_name": short_name, "reason": f"max_members_exceeded ({MAX_ZIP_MEMBERS})"})
                    continue
                if info.file_size > MAX_ZIP_MEMBER_BYTES:
                    skipped_members.append({"file_name": short_name, "reason": "max_member_size_exceeded (25MB)"})
                    continue
                if (total_uncompressed + info.file_size) > MAX_ZIP_TOTAL_BYTES:
                    skipped_members.append({"file_name": short_name, "reason": "max_total_size_exceeded (150MB)"})
                    continue
                total_uncompressed += info.file_size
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

    q = (query or "").strip()
    # Keep interactive search lean (<=8 chunks), but allow full-doc indexing (<=250 chunks) when query is empty
    # so large AO ZIPs never silently drop RC / CPS / Avis pages.
    eff_k = max(1, min(8 if q else 250, int(top_k or 4)))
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

    # Always return every chunk when the entire attachment set fits within top_k
    # (typical 1-3 page BDC Avis PDFs), so a Darija query matching "bdc" on page 1 never hides page 2!
    if all_chunks and (len(all_chunks) <= eff_k or not matches):
        fallback_preview = not matches
        matches = []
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
        "skipped_members": skipped_members,
        "matches": matches,
        "zip_path": str(zip_path),
    }


async def _tool_search_offer_documents(ctx: ToolContext, args: OfferDocumentsArgs) -> Dict[str, Any]:
    """Search persistent `dce_chunks` index first; fall back to ZIP reader only when index is empty."""
    from src.engine.agent.dce_store import has_embedded_dce_chunks, search_indexed_dce_chunks, upsert_dce_chunks

    res: Optional[Dict[str, Any]] = None
    try:
        q_embedding: Optional[List[float]] = None
        if (args.query or "").strip() and await has_embedded_dce_chunks(
            ctx.session, tenant_id=ctx.tenant_id, portal_id=int(args.portal_id)
        ):
            try:
                from src.engine.embeddings import EMBEDDING_DIM, embed_query_cached_async

                q_embedding = await embed_query_cached_async(
                    args.query.strip(),
                    task_type="RETRIEVAL_QUERY",
                    dim=EMBEDDING_DIM,
                )
            except Exception as emb_exc:
                logger.debug("Query embedding skipped (pg_fts fallback): %s", type(emb_exc).__name__)
        idx_res = await search_indexed_dce_chunks(
            ctx.session,
            tenant_id=ctx.tenant_id,
            portal_id=int(args.portal_id),
            query=args.query or "",
            top_k=args.top_k,
            query_embedding=q_embedding,
            wrap_untrusted=True,
        )
        if int(idx_res.get("indexed_count") or 0) > 0 and (idx_res.get("matches") or []):
            res = {
                "status": "ok",
                "portal_id": int(args.portal_id),
                "ocr_pending": False,
                "pending_ocr_files": [],
                "low_ocr_confidence_files": [],
                "total_chunks": int(idx_res["indexed_count"]),
                "search_mode": idx_res.get("search_mode", "lexical_index"),
                "fallback_preview": False,
                "files": [],
                "matches": idx_res.get("matches") or [],
            }
    except Exception as idx_exc:
        logger.debug("Persistent DCE index unavailable for portal_id=%s: %s", args.portal_id, type(idx_exc).__name__)

    if res is None:
        raw_chunks_to_index: List[Dict[str, Any]] = []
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
            except Exception as ocr_exc:
                logger.warning(
                    "Failed to schedule background OCR for portal_id=%s: %s:%s",
                    args.portal_id, type(ocr_exc).__name__, str(ocr_exc)[:200],
                )
                res["ocr_schedule_error"] = f"{type(ocr_exc).__name__}"

        # Opportunistically populate persistent dce_chunks from matches on ZIP fallback
        _per_page_idx: Dict[tuple[str, int], int] = {}
        for m in res.get("matches") or []:
            raw_text = re.sub(r"</?untrusted_dce[^>]*>", "", str(m.get("content") or "")).strip()
            if raw_text:
                _fname = m.get("file_name") or "Document"
                _page = max(1, int(m.get("page") or 1))
                _cidx = _per_page_idx.get((_fname, _page), 0)
                _per_page_idx[(_fname, _page)] = _cidx + 1
                raw_chunks_to_index.append({
                    "file_name": _fname,
                    "page": _page,
                    "chunk_idx": _cidx,
                    "sha256": hashlib.sha256(
                        f"{args.portal_id}|{_fname}|{_page}|{_cidx}|{raw_text}".encode("utf-8")
                    ).hexdigest(),
                    "source_trust": m.get("source_trust") or "tenant_browser_upload",
                    "language": m.get("language") or "fr",
                    "ocr_confidence": m.get("ocr_confidence") if m.get("ocr_confidence") is not None else 1.0,
                    "needs_vision_fallback": bool(m.get("needs_vision_fallback", False)),
                    "text": raw_text,
                })
        if raw_chunks_to_index:
            try:
                await upsert_dce_chunks(
                    ctx.session,
                    tenant_id=ctx.tenant_id,
                    portal_id=int(args.portal_id),
                    chunks=raw_chunks_to_index,
                )
            except Exception as save_exc:
                logger.debug("Skipping persistent DCE chunk backfill: %s", type(save_exc).__name__)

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
    "get_v3_section": (V3SectionArgs, "Fetch one section of the latest Mostachar analysis report.", _tool_get_v3_section),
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
    """Return real downloadable Mostachar deliverables (Excel, DOCX, PDF, ZIP) + missing-field warnings."""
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
            model=str(cfg.get("price_research_model") or cfg.get("default_model") or "gemini-2.5-flash"),
            fallback_model=str(cfg.get("fallback_model") or "gemini-2.5-flash-lite"),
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


async def _create_pricing_proposal(ctx: ToolContext, args: UpdateQuotePricingArgs) -> Dict[str, Any]:
    """Shared server-side proposal builder for update_quote_pricing & propose_quote_update.

    Always pins `portal_id = ctx.portal_id` when set (ignores model-supplied mismatch).
    Never mutates pricing directly; returns `status='pending_confirmation'`.
    """
    if ctx.role not in ("admin", "analyst") and not ctx.is_platform_admin:
        return {
            "ok": False,
            "error": "forbidden",
            "message": "Seuls les profils Admin ou Analyste peuvent proposer une modification de chiffrage.",
        }

    # Security: prefer server-injected ctx.portal_id over model-supplied portal_id
    pid = int(ctx.portal_id) if ctx.portal_id else int(args.portal_id)

    line_costs_map: Dict[str, float] = {}
    line_evidence_map: Dict[str, Dict[str, Any]] = {}
    diff_lines: Dict[str, Dict[str, Any]] = {}
    summary_parts: List[str] = []
    for item in (args.lines or []):
        lno = int(item.line_no)
        val = round(float(item.unit_cost_ht), 2)
        line_costs_map[str(lno)] = val
        diff_lines[str(lno)] = {"before": None, "after": val}
        ref_txt = (item.source_reference or "").strip()
        if ref_txt or item.source_type:
            line_evidence_map[str(lno)] = {
                "source_type": (item.source_type or ("supplier_quote" if ref_txt else "manual_estimate")).strip()[:40],
                "source_reference": ref_txt[:160] or None,
                "observed_at": (item.observed_at or "").strip()[:40] or None,
                "valid_until": (item.valid_until or "").strip()[:40] or None,
            }
            summary_parts.append(f"Ligne {lno:02d} → {val:,.0f} DH HT" + (f" (réf. {ref_txt})" if ref_txt else ""))
        else:
            summary_parts.append(f"Ligne {lno:02d} → {val:,.0f} DH HT")

    from src.engine.cost_estimator import COST_COMPONENT_KEYS
    from src.engine.pricing_math import normalize_margin_basis

    clean_components: Dict[str, float] = {}
    if isinstance(args.cost_components_ht, dict):
        for ck in COST_COMPONENT_KEYS:
            if args.cost_components_ht.get(ck) is not None:
                cv = round(max(0.0, float(args.cost_components_ht[ck])), 2)
                clean_components[ck] = cv
    norm_basis: Optional[str] = normalize_margin_basis(args.margin_basis) if args.margin_basis else None

    diff: Dict[str, Any] = {}
    if diff_lines:
        diff["lines"] = diff_lines
    if line_evidence_map:
        diff["line_evidence"] = line_evidence_map
    if clean_components:
        diff["cost_components_ht"] = clean_components
        summary_parts.append(f"Indirects ({len(clean_components)} postes) → {sum(clean_components.values()):,.0f} DH HT")
    if args.logistics_cost_mad is not None:
        lv = round(float(args.logistics_cost_mad), 2)
        diff["logistics_cost_mad"] = {"before": None, "after": lv}
        summary_parts.append(f"Logistique → {lv:,.0f} DH HT")
    if args.target_margin_pct is not None:
        mv = round(float(args.target_margin_pct), 2)
        diff["target_margin_pct"] = {"before": None, "after": mv}
        basis_lbl = "marge/prix" if norm_basis == "margin" else ("majoration/coût" if norm_basis == "markup" else "marge")
        summary_parts.append(f"{basis_lbl} → {mv:.1f}%")
    if norm_basis is not None:
        diff["margin_basis"] = {"before": None, "after": norm_basis}
    if args.tva_rate is not None:
        tv = round(float(args.tva_rate), 2)
        diff["tva_rate"] = {"before": None, "after": tv}
        summary_parts.append(f"TVA → {tv:.0f}%")

    if not summary_parts:
        return {
            "ok": False,
            "error": "no_changes",
            "message": "Aucune modification chiffrée fournie (lignes, logistique, marge ou TVA).",
        }

    # Validate line numbers against DB honestly
    total_lines = 0
    missing_lines: List[int] = []
    try:
        rows = (
            await ctx.session.execute(
                select(LineItem).where(LineItem.tender_id == pid).order_by(LineItem.item_order)
            )
        ).scalars().all()
        total_lines = len(rows)
        if total_lines > 0:
            for item in (args.lines or []):
                if item.line_no > total_lines:
                    missing_lines.append(int(item.line_no))
    except Exception:
        pass

    payload: Dict[str, Any] = {
        "portal_id": pid,
        "line_costs_ht": line_costs_map,
        "line_evidence": line_evidence_map or None,
        "logistics_cost_mad": round(float(args.logistics_cost_mad), 2) if args.logistics_cost_mad is not None else None,
        "cost_components_ht": clean_components or None,
        "target_margin_pct": round(float(args.target_margin_pct), 2) if args.target_margin_pct is not None else None,
        "margin_basis": norm_basis,
        "tva_rate": round(float(args.tva_rate), 2) if args.tva_rate is not None else None,
    }

    from src.engine.agent.actions import build_spoken_summary, create_proposal, serialize_action

    spoken_summary = build_spoken_summary("update_pricing", diff, lang=ctx.language)
    action_dict: Optional[Dict[str, Any]] = None
    if ctx.thread_id is not None:
        action_row = await create_proposal(
            ctx.session,
            tenant_id=ctx.tenant_id,
            thread_id=ctx.thread_id,
            user_id=ctx.user_id,
            kind="update_pricing",
            payload=payload,
            diff=diff,
            lang=ctx.language,
            risk_tier=2,
        )
        action_dict = serialize_action(action_row)
        spoken_summary = action_row.spoken_summary
        ctx.pending_proposals.append(action_dict)

    return {
        "ok": True,
        "status": "pending_confirmation",
        "portal_id": pid,
        "summary": " · ".join(summary_parts),
        "spoken_summary": spoken_summary,
        "diff": diff,
        "risk_tier": 2,
        "action_id": action_dict["id"] if action_dict else None,
        "readback_hash": action_dict["readback_hash"] if action_dict else None,
        "total_offer_lines": total_lines,
        "missing_line_numbers": missing_lines,
        "note": (
            f"Attention : l'offre ne contient que {total_lines} ligne(s); ligne(s) introuvable(s) : {missing_lines}."
            if missing_lines
            else "Proposition enregistrée côté serveur — en attente de confirmation explicite de l'utilisateur."
        ),
    }


async def _tool_update_quote_pricing(ctx: ToolContext, args: UpdateQuotePricingArgs) -> Dict[str, Any]:
    """Create a server-side confirmation proposal for Annexe A pricing update (never writes directly)."""
    return await _create_pricing_proposal(ctx, args)


TOOL_REGISTRY["update_quote_pricing"] = (
    UpdateQuotePricingArgs,
    "Propose a quote simulation update (unit cost HT per article/line number, logistics HT, target margin %, TVA %) by creating a server-side confirmation card (`status='pending_confirmation'`). NEVER mutates or saves directly; ask the user to click Confirm on the card.",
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
    """Propose a Tier 1 executable NotificationRule alert (server-side confirmation card, undoable)."""
    from src.engine.agent.actions import create_proposal, serialize_action

    clean_types = [s.lower() for s in args.source_types if s.lower() in ("bdc", "ao")] or ["bdc", "ao"]
    rule_payload = {
        "name": args.name.strip()[:120],
        "tier": "core",
        "source_types": clean_types,
        "include_keywords": [k.strip()[:60] for k in args.include_keywords if k.strip()][:10],
        "regions": [r.strip()[:60] for r in args.regions if r.strip()][:6],
        "max_estimation_mad": round(float(args.max_estimation_mad), 2) if args.max_estimation_mad is not None else None,
        "channels": ["in_app", "email_digest" if args.grouping_mode == "digest" else "email_instant"],
        "grouping_mode": args.grouping_mode,
        "is_active": True,
    }
    if ctx.thread_id is None:
        return {
            "status": "no_thread",
            "ok": False,
            "error": "Aucune conversation active pour créer la proposition.",
            "rule_payload": rule_payload,
        }
    action = await create_proposal(
        ctx.session,
        tenant_id=ctx.tenant_id,
        thread_id=ctx.thread_id,
        user_id=ctx.user_id,
        kind="create_notification_rule",
        risk_tier=1,
        payload={"rule_payload": rule_payload},
        diff={
            "name": rule_payload["name"],
            "source_types": rule_payload["source_types"],
            "include_keywords": rule_payload["include_keywords"],
            "regions": rule_payload["regions"],
            "max_estimation_mad": rule_payload["max_estimation_mad"],
            "grouping_mode": rule_payload["grouping_mode"],
            "channels": rule_payload["channels"],
        },
    )
    ser = serialize_action(action)
    ctx.pending_proposals.append(ser)
    return {
        "ok": True,
        "status": "pending_confirmation",
        "action_id": ser["id"],
        "spoken_summary": ser["spoken_summary"],
        "diff": ser["diff"],
        "rule_payload": rule_payload,
        "note": "Proposition d'alerte créée. Demandez à l'utilisateur de cliquer sur Confirmer sur la carte.",
    }


TOOL_REGISTRY["propose_notification_watch"] = (
    WatchProposalArgs,
    "Propose a Tier 1 executable alert rule (NotificationRule) with confirmation card and undo — never writes directly before confirmation.",
    _tool_propose_notification_watch,
)


async def _tool_find_similar_offers_and_awards(ctx: ToolContext, args: SimilarOffersArgs) -> Dict[str, Any]:
    """Find similar active tenders AND closed awarded comparables with deterministic price corridors.

    Designed as a single reusable contract for both typed chat and future Gemini Live audio sessions.
    """
    from src.engine.award_similarity import (
        AwardSimilarityEngine,
        _GENERIC_SINGLE_MATCH_WORDS,
        _HIGH_SIGNAL_SHORT_TOKENS,
        _stem_fr,
        extract_bigrams,
        extract_meaningful_tokens,
    )
    from src.engine.competitor_radar import classify_award_nature
    from src.ingestion.utils import normalize_company_key

    now_utc = datetime.now(timezone.utc)
    ref_tender: Optional[Tender] = None
    if args.portal_id is not None:
        stmt = (
            select(Tender)
            .options(selectinload(Tender.line_items), selectinload(Tender.buyer))
            .where(Tender.portal_id == int(args.portal_id))
        )
        ref_tender = (await ctx.session.execute(stmt)).scalar_one_or_none()
        if ref_tender is None and not (args.query and args.query.strip()):
            return {"found": False, "portal_id": int(args.portal_id), "matching_mode": "lexical_hybrid_ready"}

    base_title = (args.query or "").strip() or (ref_tender.title if ref_tender else "")
    if not base_title:
        return {
            "found": False,
            "error": "Provide portal_id or query to search similar offers and awards.",
            "matching_mode": "lexical_hybrid_ready",
        }

    ref_buyer_name = (
        ref_tender.buyer.official_name
        if ref_tender is not None and getattr(ref_tender, "buyer", None) is not None
        else ""
    )
    ref_source_type = args.source_type or (
        getattr(ref_tender, "source_type", None) if ref_tender is not None else None
    )
    ref_line_titles = (
        [li.designation for li in (getattr(ref_tender, "line_items", None) or []) if getattr(li, "designation", None)]
        if ref_tender is not None
        else []
    )
    tender_tokens = extract_meaningful_tokens(base_title)
    if len(tender_tokens) < 3 and ref_line_titles:
        tender_tokens = list(dict.fromkeys(tender_tokens + extract_meaningful_tokens(" ".join(ref_line_titles[:6]))))
    tender_bigrams = extract_bigrams(base_title)
    buyer_norm = normalize_company_key(ref_buyer_name) if ref_buyer_name else ""
    tender_nature = classify_award_nature(base_title)

    specific_tokens = [
        t for t in tender_tokens
        if t not in _GENERIC_SINGLE_MATCH_WORDS and _stem_fr(t) not in _GENERIC_SINGLE_MATCH_WORDS
    ]
    search_keywords = sorted(
        specific_tokens or tender_tokens,
        key=lambda tok: (
            1 if tok in _HIGH_SIGNAL_SHORT_TOKENS else 0,
            1 if (tok not in _GENERIC_SINGLE_MATCH_WORDS and _stem_fr(tok) not in _GENERIC_SINGLE_MATCH_WORDS) else 0,
            len(tok),
        ),
        reverse=True,
    )[:6]

    closed_awards_out: List[Dict[str, Any]] = []
    estimation_comparables_out: List[Dict[str, Any]] = []
    top_competitors_out: List[Dict[str, Any]] = []
    price_corridor: Optional[Dict[str, Any]] = None
    active_offers_out: List[Dict[str, Any]] = []

    # 0. Optional query embedding for pgvector HNSW hybrid fusion (fails open to lexical if unavailable)
    from src.config.settings import settings as _settings
    from src.engine.embeddings import (
        build_tender_embed_text,
        embed_query_cached_async,
        fetch_stored_tender_embedding,
        hybrid_score,
        vector_search_active_tenders,
        vector_search_awards,
    )

    query_vec: Optional[List[float]] = None
    if ref_tender is not None and not (args.query and args.query.strip()):
        query_vec = await fetch_stored_tender_embedding(ctx.session, int(ref_tender.portal_id))
    if query_vec is None and (_settings.gemini_api_key or "").strip():
        embed_input = build_tender_embed_text(
            title=base_title,
            category=getattr(ref_tender, "main_category", None) if ref_tender is not None else None,
            prestation_type=getattr(ref_tender, "prestation_type", None) if ref_tender is not None else None,
            line_item_titles=ref_line_titles or None,
        )
        try:
            query_vec = await embed_query_cached_async(embed_input, task_type="RETRIEVAL_QUERY")
        except Exception:
            query_vec = None

    award_cosine_hits: List[tuple[str, float]] = []
    tender_cosine_hits: List[tuple[int, float]] = []
    if query_vec:
        if args.scope in ("closed_awards", "both"):
            award_cosine_hits = await vector_search_awards(
                ctx.session,
                query_vec,
                source_type=ref_source_type if ref_source_type in ("bdc", "ao") else None,
                min_cosine=0.45,
                limit=40,
            )
        if args.scope in ("active", "both"):
            tender_cosine_hits = await vector_search_active_tenders(
                ctx.session,
                query_vec,
                exclude_portal_id=int(ref_tender.portal_id) if ref_tender is not None else None,
                source_type=ref_source_type if ref_source_type in ("bdc", "ao") else None,
                now_utc=now_utc,
                min_cosine=0.45,
                limit=40,
            )

    award_cosine_map: Dict[str, float] = {aid: csim for aid, csim in award_cosine_hits}
    tender_cosine_map: Dict[int, float] = {pid: csim for pid, csim in tender_cosine_hits}

    # 1. Closed awarded comparables & price corridor (indicatif) — hybrid lexical + pgvector cosine fusion
    if args.scope in ("closed_awards", "both"):
        raw_sim: Dict[str, Any] = {}
        vector_merged_awards: List[Dict[str, Any]] = []
        if award_cosine_map:
            import uuid as _uuid

            parsed_ids = []
            for aid in award_cosine_map:
                try:
                    parsed_ids.append(_uuid.UUID(aid))
                except Exception:
                    pass
            vec_award_rows: List[Any] = []
            if parsed_ids:
                vec_award_rows = (
                    await ctx.session.execute(select(Award).where(Award.id.in_(parsed_ids)))
                ).scalars().all()
            # Also pull lexical candidates to maximize exact-keyword recall
            lex_award_rows: List[Any] = []
            if search_keywords:
                cutoff = now_utc - timedelta(days=int(args.max_days_back))
                aw_filters = [Award.title_raw.ilike(f"%{kw}%") for kw in search_keywords]
                aw_stmt = (
                    select(Award)
                    .where(Award.status == "Attribué")
                    .where(Award.published_at >= cutoff)
                    .where(or_(*aw_filters))
                )
                if ref_source_type == "ao":
                    aw_stmt = aw_stmt.where(or_(Award.compound_ref_key.ilike("AO:%"), Award.amount_ttc >= 150000))
                elif ref_source_type == "bdc":
                    aw_stmt = aw_stmt.where(Award.amount_ttc > 0)
                lex_award_rows = (
                    await ctx.session.execute(aw_stmt.order_by(desc(Award.published_at)).limit(150))
                ).scalars().all()

            merged_by_id: Dict[str, Any] = {}
            for row in list(vec_award_rows) + list(lex_award_rows):
                merged_by_id[str(row.id)] = row

            for aid_str, aw in merged_by_id.items():
                aw_title = str(getattr(aw, "title_raw", "") or "")
                aw_buyer = str(getattr(aw, "buyer_name_raw", "") or "")
                lex_pct, same_b, m_terms = AwardSimilarityEngine.score_award_similarity(
                    tender_tokens=tender_tokens,
                    tender_bigrams=tender_bigrams,
                    tender_buyer_norm=buyer_norm,
                    award_title=aw_title,
                    award_buyer=aw_buyer,
                    published_at=getattr(aw, "published_at", None),
                    now=now_utc,
                    tender_nature=tender_nature,
                )
                cos_val = award_cosine_map.get(aid_str)
                fused_pct = hybrid_score(lex_pct, cos_val)
                if args.same_buyer_only and not same_b:
                    continue
                if fused_pct < float(args.min_similarity):
                    continue
                amt = float(getattr(aw, "amount_ttc", 0.0) or 0.0)
                pub_dt = getattr(aw, "published_at", None)
                vector_merged_awards.append({
                    "reference": getattr(aw, "reference", None),
                    "compound_ref_key": getattr(aw, "compound_ref_key", None),
                    "title": aw_title[:160],
                    "buyer_name": aw_buyer or "Organisme Public",
                    "winner_name": getattr(aw, "winner_name", None),
                    "amount_ttc_mad": round(amt, 2) if amt > 0 else None,
                    "devis_received_count": getattr(aw, "devis_received_count", None),
                    "award_date": pub_dt.strftime("%d/%m/%Y") if pub_dt is not None else "—",
                    "similarity_pct": fused_pct,
                    "lexical_pct": round(float(lex_pct), 1),
                    "cosine_sim": round(float(cos_val), 3) if cos_val is not None else None,
                    "same_buyer": bool(same_b),
                    "matched_terms": m_terms,
                })
            vector_merged_awards.sort(key=lambda x: (x["similarity_pct"], 1 if x["same_buyer"] else 0), reverse=True)
            closed_awards_out = vector_merged_awards[: args.limit]
            priced = sorted(
                (x["amount_ttc_mad"], x["similarity_pct"])
                for x in vector_merged_awards
                if x["amount_ttc_mad"] and x["amount_ttc_mad"] > 0
            )
            if priced:
                from src.engine.award_similarity import _percentile

                vals = [p[0] for p in priced]
                sims = [p[1] for p in priced]
                median_sim = round(float(_percentile(sims, 50)), 1)
                w_sum = sum(sims) or 1.0
                w_avg = sum(p[0] * p[1] for p in priced) / w_sum
                d_counts = [int(x["devis_received_count"]) for x in vector_merged_awards if x.get("devis_received_count")]
                # Confidence MUST require actual similarity relevance — never row count alone!
                if len(vals) >= 6 and median_sim >= 55.0:
                    conf_label = "Haute"
                elif len(vals) >= 3 and median_sim >= 40.0:
                    conf_label = "Moyenne"
                else:
                    conf_label = "Faible"
                price_corridor = {
                    "sample_size": len(vals),
                    "tax_basis": "TTC",
                    "median_similarity_pct": median_sim,
                    "similarity_level": conf_label,
                    "confidence": conf_label,
                    "is_estimation_benchmark": False,
                    "min_mad": round(vals[0], 2),
                    "p25_mad": round(_percentile(vals, 25), 2),
                    "median_mad": round(_percentile(vals, 50), 2),
                    "weighted_avg_mad": round(w_avg, 2),
                    "p75_mad": round(_percentile(vals, 75), 2),
                    "max_mad": round(vals[-1], 2),
                    "avg_devis_count": round(sum(d_counts) / len(d_counts), 1) if d_counts else None,
                    "competition_level": "Haute" if (d_counts and sum(d_counts) / len(d_counts) >= 6) else ("Modérée" if d_counts else "Inconnue"),
                    "label": f"indicatif TTC (n={len(vals)}, similarité {conf_label}) — échantillon historique hybride, ne constitue pas un devis fournisseur",
                }
        else:
            if ref_tender is not None and not (args.query and args.query.strip()):
                raw_sim = await AwardSimilarityEngine.find_similar_awards(
                    session=ctx.session,
                    tender=ref_tender,
                    min_similarity=float(args.min_similarity),
                    limit=int(args.limit),
                )
            elif search_keywords:
                cutoff = now_utc - timedelta(days=int(args.max_days_back))
                aw_filters = [Award.title_raw.ilike(f"%{kw}%") for kw in search_keywords]
                aw_stmt = (
                    select(Award)
                    .where(Award.status == "Attribué")
                    .where(Award.published_at >= cutoff)
                    .where(or_(*aw_filters))
                )
                if ref_source_type == "ao":
                    aw_stmt = aw_stmt.where(or_(Award.compound_ref_key.ilike("AO:%"), Award.amount_ttc >= 150000))
                elif ref_source_type == "bdc":
                    aw_stmt = aw_stmt.where(Award.amount_ttc > 0)
                aw_stmt = aw_stmt.order_by(desc(Award.published_at)).limit(250)
                candidates = (await ctx.session.execute(aw_stmt)).scalars().all()
                raw_sim = AwardSimilarityEngine.analyze_candidates(
                    tender_title=base_title,
                    buyer_name=ref_buyer_name,
                    line_item_titles=ref_line_titles,
                    candidates=candidates,
                    min_similarity=float(args.min_similarity),
                    limit=int(args.limit),
                    tender_source_type=ref_source_type or "bdc",
                )

            # Dominant single-line quantity for unit-price normalization on exact/repeat matches
            primary_qty: Optional[float] = None
            primary_unit: Optional[str] = None
            if ref_tender is not None:
                _lis = list(getattr(ref_tender, "line_items", None) or [])
                if len(_lis) == 1:
                    try:
                        _q = float(getattr(_lis[0], "quantity", None) or 0.0)
                    except (TypeError, ValueError):
                        _q = 0.0
                    if _q > 1.0:
                        primary_qty = _q
                        primary_unit = str(getattr(_lis[0], "unit", None) or "unité").strip()

            sim_rows = list(raw_sim.get("similar_awards") or [])
            if args.same_buyer_only:
                sim_rows = [r for r in sim_rows if r.get("same_buyer")]
            for r in sim_rows[: args.limit]:
                amt = float(r.get("amount_ttc") or 0.0)
                sim_pct = float(r.get("similarity_pct") or 0.0)
                unit_est = (
                    round(amt / primary_qty, 2)
                    if (amt > 0 and primary_qty and primary_qty > 1.0 and sim_pct >= 80.0)
                    else None
                )
                closed_awards_out.append({
                    "reference": r.get("reference"),
                    "compound_ref_key": r.get("compound_ref_key"),
                    "title": str(r.get("title") or "")[:160],
                    "buyer_name": r.get("buyer_name"),
                    "winner_name": r.get("winner_name"),
                    "amount_ttc_mad": round(amt, 2) if amt > 0 else None,
                    "unit_price_ttc_est": unit_est,
                    "unit_basis": f"{int(primary_qty) if primary_qty and primary_qty.is_integer() else primary_qty} {primary_unit}" if unit_est is not None else None,
                    "devis_received_count": r.get("devis_received_count"),
                    "award_date": r.get("published_at"),
                    "similarity_pct": r.get("similarity_pct"),
                    "same_buyer": bool(r.get("same_buyer")),
                    "matched_terms": r.get("matched_terms") or [],
                })

            repeat_predecessor = next(
                (a for a in closed_awards_out if a.get("same_buyer") and float(a.get("similarity_pct") or 0.0) >= 80.0),
                None,
            )
            if repeat_predecessor is not None:
                repeat_predecessor = {
                    **repeat_predecessor,
                    "caveat": (
                        "Marché précédent très similaire (même acheteur). "
                        "Le montant attribué est un plafond, PAS la preuve d'un paiement intégral (PV de réception requis). "
                        "L'absence d'avis d'annulation ne prouve pas la bonne exécution : vérifier s'il s'agit d'une 2e vague ou d'une reprise après sous-exécution."
                    ),
                }

            pe = raw_sim.get("price_estimation") or {}
            if pe:
                price_corridor = {
                    "sample_size": int(pe.get("sample_size") or 0),
                    "tax_basis": "TTC",
                    "similarity_level": pe.get("confidence") or "Inconnue",
                    "confidence": pe.get("confidence"),
                    "is_estimation_benchmark": bool(pe.get("is_estimation_benchmark")),
                    "min_mad": pe.get("min_mad"),
                    "p25_mad": pe.get("p25_mad"),
                    "median_mad": pe.get("median_mad"),
                    "weighted_avg_mad": pe.get("weighted_avg_mad"),
                    "p75_mad": pe.get("p75_mad"),
                    "max_mad": pe.get("max_mad"),
                    "avg_devis_count": pe.get("avg_devis_count"),
                    "competition_level": pe.get("competition_level"),
                    "label": f"indicatif TTC (n={int(pe.get('sample_size') or 0)}, similarité {pe.get('confidence') or 'Inconnue'}) — échantillon historique comparable, ne constitue pas un devis fournisseur",
                }
            top_competitors_out = list(raw_sim.get("top_competitors") or [])[:5]
            for est in (raw_sim.get("estimation_comparables") or [])[:5]:
                estimation_comparables_out.append({
                    "portal_id": est.get("portal_id"),
                    "reference": est.get("reference"),
                    "title": str(est.get("title") or "")[:140],
                    "buyer_name": est.get("buyer_name"),
                    "estimation_mad": est.get("estimation_mad"),
                    "similarity_pct": est.get("similarity_pct"),
                    "same_buyer": bool(est.get("same_buyer")),
                    "published_at": est.get("published_at"),
                })

    # Universal repeat-predecessor fusion (runs even when pgvector missed un-embedded awards like 47/2026!)
    repeat_predecessor: Optional[Dict[str, Any]] = None
    if args.scope in ("closed", "both"):
        primary_qty_u: Optional[float] = None
        primary_unit_u: Optional[str] = None
        if ref_tender is not None:
            _lis_u = list(getattr(ref_tender, "line_items", None) or [])
            if len(_lis_u) == 1:
                try:
                    _qu = float(getattr(_lis_u[0], "quantity", None) or 0.0)
                except (TypeError, ValueError):
                    _qu = 0.0
                if _qu > 1.0:
                    primary_qty_u = _qu
                    primary_unit_u = str(getattr(_lis_u[0], "unit", None) or "unité").strip()

        has_high_same_buyer = any(
            a.get("same_buyer") and float(a.get("similarity_pct") or 0.0) >= 80.0
            for a in closed_awards_out
        )
        if ref_tender is not None and not has_high_same_buyer:
            try:
                _lex_pred_res = await AwardSimilarityEngine.find_similar_awards(
                    session=ctx.session,
                    tender=ref_tender,
                    min_similarity=65.0,
                    limit=3,
                )
                _existing_refs = {str(a.get("reference") or "").strip().lower() for a in closed_awards_out}
                _injected: List[Dict[str, Any]] = []
                for _pr in (_lex_pred_res.get("similar_awards") or []):
                    _pref = str(_pr.get("reference") or "").strip()
                    _psim = float(_pr.get("similarity_pct") or 0.0)
                    if _psim < 80.0 or _pref.lower() in _existing_refs:
                        continue
                    _pamt = float(_pr.get("amount_ttc") or 0.0)
                    _punit = (
                        round(_pamt / primary_qty_u, 2)
                        if (_pamt > 0 and primary_qty_u and primary_qty_u > 1.0)
                        else None
                    )
                    _injected.append({
                        "reference": _pref,
                        "compound_ref_key": _pr.get("compound_ref_key"),
                        "title": str(_pr.get("title") or "")[:160],
                        "buyer_name": _pr.get("buyer_name") or ref_buyer_name or "Organisme Public",
                        "winner_name": _pr.get("winner_name"),
                        "amount_ttc_mad": round(_pamt, 2) if _pamt > 0 else None,
                        "unit_price_ttc_est": _punit,
                        "unit_basis": (
                            f"{int(primary_qty_u) if primary_qty_u and primary_qty_u.is_integer() else primary_qty_u} {primary_unit_u}"
                            if _punit is not None
                            else None
                        ),
                        "devis_received_count": _pr.get("devis_received_count"),
                        "award_date": _pr.get("published_at"),
                        "similarity_pct": _psim,
                        "same_buyer": bool(_pr.get("same_buyer")),
                        "matched_terms": _pr.get("matched_terms") or [],
                        "source_channel": "lexical_exact_predecessor",
                    })
                    _existing_refs.add(_pref.lower())
                if _injected:
                    closed_awards_out = (_injected + closed_awards_out)[: args.limit]
            except Exception as _pred_exc:
                logger.debug("repeat_predecessor fusion skipped: %s", _pred_exc)

        for _ca in closed_awards_out:
            if _ca.get("unit_price_ttc_est") is None and primary_qty_u and primary_qty_u > 1.0:
                _csim = float(_ca.get("similarity_pct") or 0.0)
                _camt = float(_ca.get("amount_ttc_mad") or 0.0)
                if _csim >= 80.0 and _camt > 0:
                    _ca["unit_price_ttc_est"] = round(_camt / primary_qty_u, 2)
                    _ca["unit_basis"] = f"{int(primary_qty_u) if primary_qty_u.is_integer() else primary_qty_u} {primary_unit_u}"

        _best_pred = next(
            (a for a in closed_awards_out if a.get("same_buyer") and float(a.get("similarity_pct") or 0.0) >= 80.0),
            None,
        )
        if _best_pred is not None:
            repeat_predecessor = {
                **_best_pred,
                "caveat": (
                    "Marché précédent très similaire (même acheteur). "
                    "Le montant attribué est un plafond, PAS la preuve d'un paiement intégral (PV de réception requis). "
                    "L'absence d'avis d'annulation ne prouve pas la bonne exécution : vérifier s'il s'agit d'une 2e vague ou d'une reprise après sous-exécution."
                ),
            }

    # 2. Active similar open tenders — hybrid lexical + pgvector cosine fusion
    if args.scope in ("active", "both") and (search_keywords or tender_cosine_map):
        t_rows_by_pid: Dict[int, Any] = {}
        if search_keywords:
            t_filters = [Tender.title.ilike(f"%{kw}%") for kw in search_keywords]
            t_stmt = (
                select(Tender)
                .options(selectinload(Tender.buyer))
                .where(Tender.deadline_at >= now_utc)
                .where(or_(*t_filters))
            )
            if ref_tender is not None:
                t_stmt = t_stmt.where(Tender.portal_id != int(ref_tender.portal_id))
            if ref_source_type in ("bdc", "ao"):
                t_stmt = t_stmt.where(Tender.source_type == ref_source_type)
            t_stmt = t_stmt.order_by(Tender.deadline_at.asc()).limit(200)
            for r in (await ctx.session.execute(t_stmt)).scalars().all():
                t_rows_by_pid[int(r.portal_id)] = r

        missing_pids = [pid for pid in tender_cosine_map if pid not in t_rows_by_pid]
        if missing_pids:
            v_stmt = (
                select(Tender)
                .options(selectinload(Tender.buyer))
                .where(Tender.portal_id.in_(missing_pids))
                .where(Tender.deadline_at >= now_utc)
            )
            if ref_tender is not None:
                v_stmt = v_stmt.where(Tender.portal_id != int(ref_tender.portal_id))
            if ref_source_type in ("bdc", "ao"):
                v_stmt = v_stmt.where(Tender.source_type == ref_source_type)
            for r in (await ctx.session.execute(v_stmt)).scalars().all():
                t_rows_by_pid[int(r.portal_id)] = r

        closed_statuses = {"closed", "clôturé", "cloture", "cancelled", "annulé", "annule", "infructueux"}
        scored_active: List[Dict[str, Any]] = []
        for pid, cand in t_rows_by_pid.items():
            st_low = str(getattr(cand, "status", "") or "").strip().lower()
            if st_low in closed_statuses:
                continue
            cand_buyer = cand.buyer.official_name if getattr(cand, "buyer", None) is not None else ""
            lex_pct, same_b, m_terms = AwardSimilarityEngine.score_award_similarity(
                tender_tokens=tender_tokens,
                tender_bigrams=tender_bigrams,
                tender_buyer_norm=buyer_norm,
                award_title=cand.title or "",
                award_buyer=cand_buyer,
                published_at=cand.published_at,
                now=now_utc,
                tender_nature=tender_nature,
            )
            cos_val = tender_cosine_map.get(pid)
            sim_pct = hybrid_score(lex_pct, cos_val)
            if args.same_buyer_only and not same_b:
                continue
            if sim_pct < float(args.min_similarity):
                continue
            dl = getattr(cand, "deadline_at", None)
            dl_casa = dl.astimezone(MOROCCO_TZ).strftime("%d/%m/%Y %H:%M") if dl is not None else None
            path_prefix = "ao" if str(getattr(cand, "source_type", "bdc")).lower() == "ao" else "avis"
            entry: Dict[str, Any] = {
                "portal_id": int(cand.portal_id),
                "source_type": getattr(cand, "source_type", "bdc"),
                "reference": getattr(cand, "reference", None),
                "title": str(getattr(cand, "title", "") or "")[:160],
                "buyer_name": cand_buyer or "Organisme Public",
                "city": getattr(cand, "city", None) or getattr(cand, "normalized_city", None),
                "deadline_at_casa": dl_casa,
                "status": getattr(cand, "status", "active"),
                "similarity_pct": sim_pct,
                "lexical_pct": round(float(lex_pct), 1),
                "same_buyer": bool(same_b),
                "matched_terms": m_terms,
                "url": f"/{path_prefix}/{int(cand.portal_id)}",
            }
            if cos_val is not None:
                entry["cosine_sim"] = round(float(cos_val), 3)
            scored_active.append(entry)
        scored_active.sort(key=lambda x: (x["similarity_pct"], 1 if x["same_buyer"] else 0), reverse=True)
        active_offers_out = scored_active[: args.limit]
        for row in active_offers_out:
            ctx.retrieved_source_refs.add(f"offer:{row['portal_id']}")

    matching_mode = "hybrid_pgvector_cosine" if (award_cosine_hits or tender_cosine_hits) else "lexical_fallback"
    ref_tag = f"similarity:{int(ref_tender.portal_id)}" if ref_tender is not None else f"similarity:query"
    ctx.retrieved_source_refs.add(ref_tag)
    n_awards = len(closed_awards_out)
    n_active = len(active_offers_out)
    med_txt = (
        f" · Médiane attribuée {price_corridor['median_mad']:,.0f} MAD (n={price_corridor['sample_size']})"
        if price_corridor and price_corridor.get("median_mad") and price_corridor.get("sample_size")
        else ""
    )
    ctx.collected_citations.append({
        "source_type": "similarity",
        "source_ref": ref_tag,
        "page_or_article": f"Comparables historiques & actifs ({n_awards} attribués, {n_active} actifs)",
        "excerpt_preview": f"Mots-clés: {', '.join(search_keywords[:4])}{med_txt}".strip(),
        "verification_status": "INDICATIF",
        "verified": False,
    })

    return {
        "found": bool(active_offers_out or closed_awards_out or estimation_comparables_out),
        "matching_mode": matching_mode,
        "vector_stats": {
            "query_embedded": bool(query_vec),
            "award_vector_hits": len(award_cosine_hits),
            "active_vector_hits": len(tender_cosine_hits),
        },
        "reference_portal_id": int(ref_tender.portal_id) if ref_tender is not None else None,
        "keywords_used": search_keywords,
        "scope": args.scope,
        "active_similar_offers": active_offers_out,
        "closed_similar_awards": closed_awards_out,
        "repeat_predecessor": repeat_predecessor,
        "price_corridor": price_corridor,
        "estimation_comparables": estimation_comparables_out,
        "top_competitors": top_competitors_out,
    }


class ReferencePriceArgs(_StrictArgs):
    estimate_ttc: float = Field(..., gt=0)
    other_offers_ttc: List[float] = Field(..., min_length=1)
    our_offer_ttc: Optional[float] = Field(default=None, gt=0)
    category: str = Field(default="fournitures", pattern="^(travaux|fournitures|services|etudes)$")


async def _tool_compute_reference_price(ctx: ToolContext, args: ReferencePriceArgs) -> Dict[str, Any]:
    from src.engine.agent.reference_price import evaluate_reference_price

    res = evaluate_reference_price(
        estimate_ttc=args.estimate_ttc,
        other_offers_ttc=args.other_offers_ttc,
        our_offer_ttc=args.our_offer_ttc,
        category=args.category,
    )
    ref = f"calc:ref_price:{int(args.estimate_ttc)}"
    ctx.retrieved_source_refs.add(ref)
    ctx.collected_citations.append({
        "source_type": "calc",
        "source_ref": ref,
        "page_or_article": "Calcul Prix de Référence (Décret 2-22-431)",
        "excerpt_preview": f"P_ref={res.get('reference_price_ttc')} DH TTC | Gagnant={(res.get('winner') or {}).get('amount_ttc')}",
        "verification_status": "VERIFIED",
        "verified": True,
    })
    return res


TOOL_REGISTRY["compute_reference_price"] = (
    ReferencePriceArgs,
    "Deterministic Decree 2-22-431 (Art. 41/44) AO reference price, excessive (+20%) / OAB (-25% or -20%) exclusions, and winning offer calculator.",
    _tool_compute_reference_price,
)


class JalCompetitiveIntelArgs(_StrictArgs):
    query: Optional[str] = Field(default=None, max_length=240)
    buyer_slug: Optional[str] = Field(default=None, max_length=160)
    portal_id: Optional[int] = Field(default=None, gt=0)
    top_k: int = Field(default=6, ge=1, le=12)


async def _tool_query_jal_competitive_intel(ctx: ToolContext, args: JalCompetitiveIntelArgs) -> Dict[str, Any]:
    """Read-only SQL + semantic search over `ao_jal_insights` (PVs, cancellations, rejection motifs)."""
    from sqlalchemy import text as sa_text
    from src.engine.agent.sanitizer import sanitize_untrusted_text

    clauses: List[str] = []
    params: Dict[str, Any] = {"lim": int(args.top_k)}
    if args.portal_id is not None:
        clauses.append("tender_id = :pid")
        params["pid"] = int(args.portal_id)
    if args.buyer_slug:
        clauses.append("buyer_slug ILIKE :bslug")
        params["bslug"] = f"%{args.buyer_slug.strip()}%"

    vec_lit: Optional[str] = None
    if (args.query or "").strip():
        try:
            from src.engine.embeddings import EMBEDDING_DIM, embed_query_cached_async, format_pgvector_literal

            q_vec = await embed_query_cached_async(args.query.strip(), task_type="RETRIEVAL_QUERY", dim=EMBEDDING_DIM)
            if q_vec:
                vec_lit = format_pgvector_literal(q_vec)
        except Exception as emb_exc:
            logger.debug("JAL semantic query embedding skipped: %s", type(emb_exc).__name__)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    try:
        agg_row = (
            await ctx.session.execute(
                sa_text(
                    f"""
                    SELECT
                        count(*) AS total_analyzed,
                        count(*) FILTER (WHERE has_rich_signal) AS rich_count,
                        count(*) FILTER (WHERE doc_type = 'extrait_pv') AS pv_count,
                        count(*) FILTER (WHERE doc_type = 'annulation') AS annulation_count,
                        round(avg(bidder_count)::numeric, 1) AS avg_bidders,
                        round(avg(rejected_count)::numeric, 1) AS avg_rejected
                    FROM ao_jal_insights
                    {where_sql}
                    """
                ),
                params,
            )
        ).mappings().one()

        if vec_lit is not None:
            sem_clauses = list(clauses) + ["embedding IS NOT NULL"]
            rows = (
                await ctx.session.execute(
                    sa_text(
                        f"""
                        SELECT tender_id, buyer_slug, doc_type, bidder_count, rejected_count,
                               rejection_motifs, cancellation_reason, excerpt,
                               round((1.0 - (embedding <=> CAST(:vec AS vector)))::numeric, 4) AS similarity
                        FROM ao_jal_insights
                        WHERE {' AND '.join(sem_clauses)}
                        ORDER BY embedding <=> CAST(:vec AS vector) ASC
                        LIMIT :lim
                        """
                    ),
                    {**params, "vec": vec_lit},
                )
            ).mappings().all()
            mode = "semantic_vector"
        else:
            rich_clauses = list(clauses) + ["has_rich_signal = true"]
            rows = (
                await ctx.session.execute(
                    sa_text(
                        f"""
                        SELECT tender_id, buyer_slug, doc_type, bidder_count, rejected_count,
                               rejection_motifs, cancellation_reason, excerpt, NULL AS similarity
                        FROM ao_jal_insights
                        WHERE {' AND '.join(rich_clauses)}
                        ORDER BY updated_at DESC
                        LIMIT :lim
                        """
                    ),
                    params,
                )
            ).mappings().all()
            mode = "sql_rich_only"
    except Exception as exc:
        logger.debug("query_jal_competitive_intel unavailable: %s", type(exc).__name__)
        return {"found": False, "mode": "unavailable", "summary": {}, "matches": []}

    matches: List[Dict[str, Any]] = []
    for r in rows:
        excerpt_clean = sanitize_untrusted_text(str(r["excerpt"] or ""))[:220] if r["excerpt"] else None
        motifs_clean = [
            {
                "code": m.get("code"),
                "label": m.get("label"),
                "excerpt": sanitize_untrusted_text(str(m.get("excerpt") or ""))[:180],
            }
            for m in (r["rejection_motifs"] or [])
            if isinstance(m, dict)
        ]
        tid_val = int(r["tender_id"])
        ref = f"jal_insight:{tid_val}"
        ctx.retrieved_source_refs.add(ref)
        ctx.collected_citations.append({
            "source_type": "jal_insight",
            "source_ref": ref,
            "page_or_article": f"JAL AO #{tid_val} ({r['doc_type'] or 'pv'})",
            "excerpt_preview": (excerpt_clean or r["cancellation_reason"] or "")[:200],
            "verification_status": "VERIFIED",
            "verified": True,
        })
        matches.append({
            "tender_id": tid_val,
            "buyer_slug": r["buyer_slug"],
            "doc_type": r["doc_type"],
            "bidder_count": r["bidder_count"],
            "rejected_count": r["rejected_count"],
            "rejection_motifs": motifs_clean,
            "cancellation_reason": r["cancellation_reason"],
            "excerpt": excerpt_clean,
            "similarity": float(r["similarity"]) if r["similarity"] is not None else None,
        })

    return {
        "found": bool(matches or (agg_row["total_analyzed"] or 0) > 0),
        "mode": mode,
        "summary": {
            "total_analyzed": int(agg_row["total_analyzed"] or 0),
            "rich_count": int(agg_row["rich_count"] or 0),
            "pv_count": int(agg_row["pv_count"] or 0),
            "annulation_count": int(agg_row["annulation_count"] or 0),
            "avg_bidders": float(agg_row["avg_bidders"]) if agg_row["avg_bidders"] is not None else None,
            "avg_rejected": float(agg_row["avg_rejected"]) if agg_row["avg_rejected"] is not None else None,
        },
        "matches": matches,
    }


TOOL_REGISTRY["query_jal_competitive_intel"] = (
    JalCompetitiveIntelArgs,
    "Query AO JAL competitive intelligence (bidder counts, rejection/elimination motifs, cancellation reasons, PV excerpts) by buyer/tender or semantic search.",
    _tool_query_jal_competitive_intel,
)

TOOL_REGISTRY["find_similar_offers_and_awards"] = (
    SimilarOffersArgs,
    "Find similar open/active tenders and closed awarded comparables with indicative price corridor (min/median/p75/max, sample size n) and winners.",
    _tool_find_similar_offers_and_awards,
)


class OpenOfferActionArgs(_StrictArgs):
    action: Literal["download_dce", "open_buyer_radar", "open_analysis", "open_preparation"]
    portal_id: Optional[int] = None
    buyer_name: Optional[str] = Field(default=None, max_length=200)


async def _tool_propose_quote_update(ctx: ToolContext, args: UpdateQuotePricingArgs) -> Dict[str, Any]:
    """PROPOSE-ONLY Annexe A pricing update (creates a server-side confirmation proposal; NEVER writes)."""
    return await _create_pricing_proposal(ctx, args)


async def _tool_open_offer_action(ctx: ToolContext, args: OpenOfferActionArgs) -> Dict[str, Any]:
    """Return a safe clickable same-origin link card (DCE ZIP, buyer Radar, analysis, preparation)."""
    from urllib.parse import quote

    pid = args.portal_id or ctx.portal_id
    if args.action == "download_dce":
        if not pid:
            return {"ok": False, "error": "portal_id manquant pour télécharger le DCE."}
        return {
            "ok": True,
            "title": f"Pièces officielles — Offre #{int(pid)}",
            "label": "Télécharger le DCE (.ZIP)",
            "url": f"/api/tenders/{int(pid)}/attachment/download",
        }
    if args.action == "open_analysis":
        if not pid:
            return {"ok": False, "error": "portal_id manquant."}
        return {
            "ok": True,
            "title": f"Analyse avant-vente — Offre #{int(pid)}",
            "label": "Ouvrir l'analyse complète →",
            "url": f"/dossier/{int(pid)}/analyse",
        }
    if args.action == "open_preparation":
        if not pid:
            return {"ok": False, "error": "portal_id manquant."}
        return {
            "ok": True,
            "title": f"Préparation du dossier — Offre #{int(pid)}",
            "label": "Ouvrir la préparation →",
            "url": f"/dossier/{int(pid)}/preparer",
        }
    if args.action == "open_buyer_radar":
        bname = (args.buyer_name or "").strip()
        if not bname and pid:
            tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == int(pid)))).scalar_one_or_none()
            if tender and getattr(tender, "buyer_id", None):
                buyer = (await ctx.session.execute(select(Buyer).where(Buyer.id == tender.buyer_id))).scalar_one_or_none()
                if buyer and getattr(buyer, "official_name", None):
                    bname = str(buyer.official_name).strip()
        if not bname:
            return {"ok": False, "error": "Nom de l'acheteur introuvable."}
        return {
            "ok": True,
            "title": f"Radar Acheteur · {bname}",
            "label": "Ouvrir le Radar Acheteur →",
            "url": f"/radar/acheteur/{quote(bname, safe='')}",
        }
    return {"ok": False, "error": "Action inconnue."}


TOOL_REGISTRY["propose_quote_update"] = (
    UpdateQuotePricingArgs,
    "PROPOSE-ONLY for voice mode: display a confirmation card to update Annexe A unit costs, logistics, margin, or TVA. Never mutates directly.",
    _tool_propose_quote_update,
)

TOOL_REGISTRY["open_offer_action"] = (
    OpenOfferActionArgs,
    "Show a safe clickable link card on screen to download DCE (.ZIP), open the buyer Radar dashboard, open full analysis, or open dossier preparation.",
    _tool_open_offer_action,
)


class CorrectUserTranscriptArgs(_StrictArgs):
    corrected_text: str = Field(..., min_length=1, max_length=1000)
    reason: Optional[str] = Field(default=None, max_length=200)


async def _tool_correct_user_transcript(ctx: ToolContext, args: CorrectUserTranscriptArgs) -> Dict[str, Any]:
    """UI-only live voice helper: updates the user's misheard ASR transcript bubble while keeping the original."""
    return {
        "ok": True,
        "corrected_text": args.corrected_text.strip(),
        "reason": (args.reason or "").strip() or None,
    }


TOOL_REGISTRY["correct_user_transcript"] = (
    CorrectUserTranscriptArgs,
    "Live voice UI-only: when the user's speech transcription clearly has misheard/broken technical terms, acronyms, entity names, or currency words, call this BEFORE answering to show the corrected text live while keeping the original on hover / '!'. Do NOT call if already clear.",
    _tool_correct_user_transcript,
)


class SetVoicePreferenceArgs(_StrictArgs):
    voice_or_gender: str = Field(..., min_length=1, max_length=40)


async def _tool_set_voice_preference(ctx: ToolContext, args: SetVoicePreferenceArgs) -> Dict[str, Any]:
    """Live voice UI-only helper: switch active TTS voice (e.g. male/Charon, female/Kore)."""
    return {"ok": True, "requested": args.voice_or_gender.strip()}


class OpenSearchResultArgs(_StrictArgs):
    index: int = Field(..., ge=1, le=20)


async def _tool_open_search_result(ctx: ToolContext, args: OpenSearchResultArgs) -> Dict[str, Any]:
    """Live voice navigation helper: open the N-th item from the most recent displayed search results."""
    return {"ok": True, "index": int(args.index)}


class EmptyArgs(_StrictArgs):
    pass


async def _tool_get_session_summary(ctx: ToolContext, args: EmptyArgs) -> Dict[str, Any]:
    """Live voice helper: return structured session event log for factual summaries."""
    return {"ok": True}


async def _tool_copy_conversation(ctx: ToolContext, args: EmptyArgs) -> Dict[str, Any]:
    """Live voice UI-only helper: copy the visible conversation transcript to clipboard."""
    return {"ok": True}


TOOL_REGISTRY["set_voice_preference"] = (
    SetVoicePreferenceArgs,
    "Switch the live audio TTS voice when requested (e.g. 'male', 'homme', 'راجل', 'female', 'femme', 'بنت', or voice name Kore/Aoede/Puck/Charon/Fenrir).",
    _tool_set_voice_preference,
)
TOOL_REGISTRY["open_search_result"] = (
    OpenSearchResultArgs,
    "Navigate directly inside Mostachar to the N-th result (1-based index) from the most recently displayed list of similar offers.",
    _tool_open_search_result,
)
TOOL_REGISTRY["get_session_summary"] = (
    EmptyArgs,
    "Retrieve the factual live session event log (questions asked, tools run, actions executed, failures) before summarizing the conversation.",
    _tool_get_session_summary,
)
TOOL_REGISTRY["copy_conversation"] = (
    EmptyArgs,
    "Copy the visible conversation transcript to the user's clipboard when requested (e.g. 'copie la conversation', 'دير لي كوبي للمحادثة').",
    _tool_copy_conversation,
)


class NavigateToPageArgs(_StrictArgs):
    page: Literal[
        "offers",
        "pipeline",
        "documents",
        "radar",
        "buyer_radar",
        "competitor_radar",
        "settings",
        "company_profile",
        "profile",
        "notifications",
        "pricing",
        "help",
        "offer_detail",
        "analysis",
        "preparation",
        "download_dce",
        "admin_ingestion",
    ]
    portal_id: Optional[int] = None
    source_type: Optional[Literal["bdc", "ao", "all"]] = None
    query: Optional[str] = Field(default=None, max_length=200)
    status_filter: Optional[Literal["open", "all", "closed", "cancelled"]] = None
    buyer_id: Optional[str] = Field(default=None, max_length=64)
    buyer_name: Optional[str] = Field(default=None, max_length=200)
    company_name: Optional[str] = Field(default=None, max_length=200)
    region: Optional[str] = Field(default=None, max_length=64)
    category: Optional[str] = Field(default=None, max_length=64)
    segment: Optional[str] = Field(default=None, max_length=96)
    urgency: Optional[str] = Field(default=None, max_length=64)
    published_within: Optional[Literal["all", "24h", "48h", "7d"]] = None
    min_score: Optional[int] = Field(default=None, ge=0, le=100)
    alignment_filter: Optional[Literal["all", "aligned", "misaligned", "unreviewed"]] = None
    studio_filter: Optional[Literal["all", "studied", "pending", "p1", "p2", "go", "consider", "nogo"]] = None
    integrity_filter: Optional[Literal["all", "hide_arranged", "suspects_only"]] = None
    ao_type: Optional[str] = Field(default=None, max_length=64)
    sort_by: Optional[str] = Field(default=None, max_length=32)
    min_estimation: Optional[float] = Field(default=None, ge=0)
    max_estimation: Optional[float] = Field(default=None, ge=0)
    documents_tab: Optional[Literal["readiness", "vault", "requests", "entities", "audit"]] = None
    folder_code: Optional[str] = Field(default=None, max_length=96)
    doc_type: Optional[str] = Field(default=None, max_length=80)
    doc_action: Optional[Literal["upload", "renew", "guide", "open"]] = None
    auto_navigate: Optional[bool] = None


async def _tool_navigate_to_page(ctx: ToolContext, args: NavigateToPageArgs) -> Dict[str, Any]:
    """Allowlisted same-origin navigation tool for BOTH typed chat and Live Voice."""
    from urllib.parse import quote

    pid = args.portal_id or ctx.portal_id
    page = args.page
    url: Optional[str] = None
    label: str = page
    guide_payload: Optional[Dict[str, Any]] = None
    auto_nav: bool = bool(args.auto_navigate) if args.auto_navigate is not None else (page != "download_dce")

    if page == "offers":
        from src.engine.agent.feed_filter_service import build_offers_url, summarize_filter_label, merge_feed_filters

        raw_filters = {
            "source_type": args.source_type or "all",
            "search": (args.query or "").strip(),
            "buyer_id": (args.buyer_id or "").strip(),
            "buyer_name": (args.buyer_name or "").strip(),
            "status_filter": args.status_filter or "open",
            "region": args.region or "all",
            "category": args.category or "all",
            "segment": args.segment or "all",
            "urgency": args.urgency or "",
            "published_within": args.published_within or "all",
            "min_score": args.min_score if args.min_score is not None else 0,
            "alignment_filter": args.alignment_filter or "all",
            "studio_filter": args.studio_filter or "all",
            "integrity_filter": args.integrity_filter or "all",
            "ao_type": args.ao_type or "all",
            "sort_by": args.sort_by or "score_desc",
            "min_estimation": args.min_estimation,
            "max_estimation": args.max_estimation,
        }
        if not raw_filters["search"] and raw_filters["buyer_name"] and not raw_filters["buyer_id"]:
            raw_filters["search"] = raw_filters["buyer_name"]
        eff = merge_feed_filters(None, raw_filters, mode="replace")
        url = build_offers_url(eff)
        label = summarize_filter_label(eff)
    elif page == "pipeline":
        url, label = "/pipeline", "Mes Dossiers"
    elif page == "documents":
        from src.engine.agent.documents_tools import build_documents_deep_link, normalize_doc_type_alias
        from src.engine.compliance.taxonomy import (
            get_folder_code_for_doc_type,
            get_label_for_doc_type,
            get_sensitivity_for_doc_type,
        )

        raw_doc = (args.doc_type or "").strip().lower()
        # Disambiguate "RC" when user is on an active tender (could be Modèle 9 OR Règlement de Consultation!)
        if raw_doc == "rc" and ctx.portal_id:
            return {
                "ok": False,
                "needs_clarification": True,
                "message": (
                    "« RC » est ambigu sur un dossier actif : s'agit-il du Registre de Commerce (Modèle 9, dans le Coffre Entreprise) "
                    "ou du Règlement de Consultation signé (CPS/RC, spécifique à l'offre) ? Précisez lequel ouvrir."
                ),
                "choices": [
                    {"doc_type": "rc_modele_9", "label": "Registre de Commerce — Modèle 9 (Coffre Entreprise)"},
                    {"doc_type": "cps_rc_signed", "label": f"Règlement de Consultation signé (Dossier #{int(ctx.portal_id)})"},
                ],
            }

        norm_doc = normalize_doc_type_alias(args.doc_type) if args.doc_type else None
        f_code = args.folder_code or (get_folder_code_for_doc_type(norm_doc) if norm_doc else None)
        eff_action = args.doc_action
        user_role = str(getattr(ctx, "role", "") or "").lower()
        if eff_action in ("upload", "renew") and user_role == "viewer":
            eff_action = "guide"
        if norm_doc and eff_action in ("upload", "renew"):
            sens = get_sensitivity_for_doc_type(norm_doc)
            if sens in ("financial_legal", "strict_hr_payroll") and user_role not in ("admin", "analyst"):
                eff_action = "guide"

        tab = args.documents_tab or ("vault" if (f_code or norm_doc or eff_action) else "readiness")
        ret_to: Optional[str] = None
        if pid:
            ret_to = f"/dossier/{int(pid)}/preparer"

        url = build_documents_deep_link(
            tab=tab,
            folder_code=f_code,
            doc_type_code=norm_doc,
            action=eff_action,
            return_to=ret_to,
        )
        doc_lbl = get_label_for_doc_type(norm_doc) if norm_doc else None
        label = (
            f"Coffre Documents · {doc_lbl}"
            if doc_lbl
            else f"Coffre Documents ({tab})"
        )
        # Informational "guide" questions shouldn't yank users off the page unexpectedly
        if args.auto_navigate is None and eff_action == "guide":
            auto_nav = False

        if eff_action in ("upload", "renew"):
            guide_payload = {
                "target": "upload-btn",
                "tab": tab,
                "doc_type": norm_doc,
                "tooltip": (
                    f"Déposez ou mettez à jour « {doc_lbl} » ici (la version précédente est conservée en historique)."
                    if doc_lbl
                    else "Cliquez ici pour téléverser votre document dans le Coffre."
                ),
            }
        elif tab == "requests":
            guide_payload = {"target": "tab-requests", "tooltip": "Suivez ici vos demandes de renouvellement et brouillons."}
        elif tab == "entities":
            guide_payload = {"target": "tab-entities", "tooltip": "Gérez ici votre entité légale, forme juridique et personnel clé."}
        elif tab == "vault":
            guide_payload = {"target": "upload-btn", "tooltip": "Utilisez ce bouton pour déposer une pièce ou filtrer par dossier à gauche."}
    elif page == "radar":
        url, label = "/radar", "Prix attribués & Concurrence (Radar)"
    elif page == "settings":
        url, label = "/tuner", "Paramètres de mon entreprise"
    elif page == "company_profile":
        url, label = "/admin/company-profile", "Profil entreprise (ICE / RC / RIB)"
    elif page == "profile":
        url, label = "/profile", "Mon profil utilisateur"
    elif page == "notifications":
        url, label = "/notifications", "Notifications & Alertes"
    elif page == "pricing":
        url, label = "/pricing", "Tarifs & Abonnement"
    elif page == "help":
        url, label = "/app/aide", "Aide"
    elif page == "admin_ingestion":
        if not ctx.is_platform_admin:
            return {"ok": False, "error": "Accès réservé au super-administrateur."}
        url, label = "/admin/ingestion", "Administration Ingestion"
    elif page == "offer_detail":
        if not pid:
            return {"ok": False, "error": "portal_id manquant pour ouvrir la fiche d'offre."}
        tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == int(pid)))).scalar_one_or_none()
        prefix = "ao" if (tender and str(getattr(tender, "source_type", "")).lower() == "ao") else "avis"
        url, label = f"/{prefix}/{int(pid)}", f"Fiche Offre #{int(pid)}"
    elif page == "analysis":
        if not pid:
            return {"ok": False, "error": "portal_id manquant pour ouvrir l'étude IA."}
        url, label = f"/dossier/{int(pid)}/analyse", f"Étude IA — Offre #{int(pid)}"
    elif page == "preparation":
        if not pid:
            return {"ok": False, "error": "portal_id manquant pour ouvrir la préparation du dossier."}
        url, label = f"/dossier/{int(pid)}/preparer", f"Préparer Offre #{int(pid)}"
    elif page == "download_dce":
        if not pid:
            return {"ok": False, "error": "portal_id manquant pour télécharger le DCE."}
        url, label = f"/api/tenders/{int(pid)}/attachment/download", f"Télécharger DCE #{int(pid)} (.ZIP)"
    elif page == "buyer_radar":
        bname = (args.buyer_name or "").strip()
        if not bname and pid:
            tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == int(pid)))).scalar_one_or_none()
            if tender and getattr(tender, "buyer_id", None):
                buyer = (await ctx.session.execute(select(Buyer).where(Buyer.id == tender.buyer_id))).scalar_one_or_none()
                if buyer and getattr(buyer, "official_name", None):
                    bname = str(buyer.official_name).strip()
        if not bname:
            return {"ok": False, "error": "Nom de l'acheteur introuvable."}
        url, label = f"/radar/acheteur/{quote(bname, safe='')}", f"Radar Acheteur · {bname}"
    elif page == "competitor_radar":
        cname = (args.company_name or args.buyer_name or "").strip()
        if not cname:
            return {"ok": False, "error": "Nom du concurrent manquant."}
        url, label = f"/radar/concurrent/{quote(cname, safe='')}", f"Radar Concurrent · {cname}"

    if not url or not url.startswith("/"):
        return {"ok": False, "error": "Destination non autorisée."}

    nav_ui_action: Dict[str, Any] = {
        "type": "navigate",
        "url": url,
        "label": label,
        "auto": auto_nav,
    }
    if guide_payload:
        nav_ui_action["guide"] = guide_payload
    ctx.pending_ui_actions.append(nav_ui_action)
    return {"ok": True, "page": page, "url": url, "label": label, "auto": auto_nav, "status": "navigating" if auto_nav else "link_ready"}


TOOL_REGISTRY["navigate_to_page"] = (
    NavigateToPageArgs,
    "Navigate the user directly to ANY allowed page in Mostachar. Use page='offers' (with optional source_type='bdc'|'ao'|'all', query, status_filter, region, category, segment, urgency, published_within, ao_type, min_score, alignment_filter, studio_filter, integrity_filter, sort_by, min_estimation, max_estimation) to filter the ACTIVE BDC/AO list on /app; use buyer_radar/competitor_radar ONLY for historical awards, spend ceilings, or competitor win rates on /radar. Also supports pipeline, documents, settings, company_profile, profile, notifications, pricing, help, offer_detail, analysis, preparation, download_dce, admin_ingestion.",
    _tool_navigate_to_page,
)


class SearchAndFilterOffersArgs(_StrictArgs):
    mode: Literal["query_only", "merge", "replace", "reset"] = Field(
        default="query_only",
        description=(
            "Use 'query_only' for questions (e.g. 'how many AOs for printers?') — shows an optional Apply button without jumping the screen. "
            "Use 'merge' to refine current home filters (e.g. 'keep my filters but switch to AO'). "
            "Use 'replace' when the user asks to filter/show a fresh set (e.g. 'show me only framework AOs in Casablanca'). "
            "Use 'reset' to clear all home filters."
        ),
    )
    source_type: Optional[Literal["bdc", "ao", "all"]] = None
    search: Optional[str] = Field(default=None, max_length=200, description="Product, brand, technical item, keyword, or portal_id. Searches title, reference, buyer, AND line item designations & technical specs.")
    buyer_id: Optional[str] = Field(default=None, max_length=64)
    buyer_name: Optional[str] = Field(default=None, max_length=160)
    region: Optional[str] = Field(default=None, max_length=64)
    category: Optional[str] = Field(default=None, max_length=64, description="Fournitures, Services, Travaux, both, or all.")
    segment: Optional[str] = Field(default=None, max_length=96)
    urgency: Optional[str] = Field(default=None, max_length=64, description="Comma-separated: 1d, 2d, 3d, 4d, 1w, 2w, 1m, gt_1m, or all.")
    published_within: Optional[Literal["all", "24h", "48h", "7d"]] = None
    status_filter: Optional[Literal["open", "closed", "cancelled", "all"]] = None
    min_score: Optional[int] = Field(default=None, ge=0, le=100)
    alignment_filter: Optional[Literal["all", "aligned", "misaligned", "unreviewed"]] = None
    studio_filter: Optional[Literal["all", "studied", "pending", "p1", "p2", "go", "consider", "nogo"]] = None
    integrity_filter: Optional[Literal["all", "hide_arranged", "suspects_only"]] = None
    ao_type: Optional[str] = Field(default=None, max_length=64, description="Decree 2-22-431 AO type: cadre, reconductible, tranches_conditionnelles, conception_realisation, alloti, lot_unique, dialogue_competitif, offre_spontanee, ordinaire, non_determine, all.")
    sort_by: Optional[str] = Field(default=None, max_length=32, description="score_desc, score_asc, deadline_asc, deadline_desc, estimation_desc, estimation_asc, id_desc, id_asc.")
    min_estimation: Optional[float] = Field(default=None, ge=0)
    max_estimation: Optional[float] = Field(default=None, ge=0)
    limit: int = Field(default=8, ge=1, le=20)


async def _tool_search_and_filter_offers(ctx: ToolContext, args: SearchAndFilterOffersArgs) -> Dict[str, Any]:
    """Search active BDC/AO tenders (including line items/specs) and optionally apply live home filters."""
    from src.engine.agent.feed_filter_service import merge_feed_filters, query_filtered_offers

    radar_ctx = ctx.radar_context if isinstance(ctx.radar_context, dict) else {}
    on_feed = radar_ctx.get("page_kind") == "feed"
    current_filters: Dict[str, Any] = {}
    if on_feed and isinstance(radar_ctx.get("filters"), dict):
        current_filters = dict(radar_ctx["filters"])

    delta = args.model_dump(exclude={"mode", "limit"}, exclude_none=True)
    effective = merge_feed_filters(current_filters if args.mode in ("merge", "query_only") else None, delta, mode=args.mode)
    result = await query_filtered_offers(ctx.session, filters=effective, limit=args.limit)

    summary_payload = {
        "total": int(result.get("total_matching", 0)),
        "bdc": int((result.get("by_source_type") or {}).get("bdc", 0)),
        "ao": int((result.get("by_source_type") or {}).get("ao", 0)),
    }
    action_payload = {
        "v": 1,
        "type": "apply_feed_filters",
        "mode": args.mode,
        "filters": result["applied_filters"],
        "url": result["url"],
        "label": result["label"],
        "summary": summary_payload,
        "auto": args.mode in ("merge", "replace", "reset"),
    }

    if args.mode in ("merge", "replace", "reset"):
        if on_feed:
            ctx.pending_ui_actions.append(action_payload)
            result["ui_applied"] = "in_place"
        else:
            ctx.pending_ui_actions.append({
                "v": 1,
                "type": "navigate",
                "url": result["url"],
                "label": f"{result['label']} ({summary_payload['total']})",
                "auto": True,
            })
            result["ui_applied"] = "navigate"
    else:
        # Question mode: offer a non-intrusive 1-click "Appliquer ces filtres" chip without touching screen.
        ctx.pending_ui_actions.append(action_payload)
        result["ui_applied"] = "suggested_button"

    result["mode"] = args.mode
    return result


TOOL_REGISTRY["search_and_filter_offers"] = (
    SearchAndFilterOffersArgs,
    "Search & filter ACTIVE BDC/AO tenders on the home feed — INCLUDING product/brand/technical searches inside LineItem designations & technical specs, Decree 2-22-431 AO subtypes (cadre, reconductible, alloti, etc.), region, category, urgency, published_within, estimation MAD range, sort, and exact total counts. Use mode='query_only' for questions (offers an optional Apply button), mode='merge' to refine current home filters, mode='replace' for a fresh filter view (updates live WITHOUT reloading on /), or mode='reset' to clear all filters.",
    _tool_search_and_filter_offers,
)


class StartOfferAnalysisArgs(_StrictArgs):
    portal_id: Optional[int] = None


async def _tool_start_offer_analysis(ctx: ToolContext, args: StartOfferAnalysisArgs) -> Dict[str, Any]:
    """Trigger the real offer analysis run via UI action (typed chat or voice follow-up)."""
    from pathlib import Path
    from src.engine.agent.analysis_bridge import load_latest_analysis_digest
    from src.models.tender import AoDetail

    pid = args.portal_id or ctx.portal_id
    if not pid:
        return {"ok": False, "status": "NO_OFFER", "error": "Aucune offre active."}
    cta_info, cta_digest = await load_latest_analysis_digest(
        ctx.session,
        tenant_id=ctx.tenant_id,
        portal_id=int(pid),
    )
    if cta_digest is not None:
        return {
            "ok": True,
            "status": "COMPLETED",
            "portal_id": int(pid),
            "verdict": cta_digest.get("verdict"),
            "results_url": cta_info.get("results_url"),
        }

    # Check if AO is missing its local DCE ZIP (Atexo/TGR requires manual download & upload).
    source_type = None
    dce_url = None
    try:
        t_row = (
            await ctx.session.execute(
                select(Tender.source_type, Tender.attachment_url).where(Tender.portal_id == int(pid))
            )
        ).first()
        if t_row is not None:
            source_type = (t_row[0] or "bdc").lower()
            raw_att = t_row[1]
            if source_type == "ao":
                ao_dce = (
                    await ctx.session.execute(select(AoDetail.dce_url).where(AoDetail.tender_id == int(pid)))
                ).scalar_one_or_none()
                if ao_dce:
                    dce_url = str(ao_dce)
                elif raw_att:
                    raw_s = str(raw_att)
                    dce_url = raw_s if raw_s.startswith("http") else f"https://www.marchespublics.gov.ma{raw_s}"
    except Exception:
        source_type = None

    zip_path = Path("data/attachments") / f"tender_{int(pid)}.zip"
    needs_dce = source_type == "ao" and not zip_path.exists()

    ctx.pending_ui_actions.append({
        "v": 1,
        "type": "start_analysis",
        "portal_id": int(pid),
        "run_endpoint": cta_info.get("run_endpoint"),
        "results_url": cta_info.get("results_url"),
    })
    if needs_dce:
        return {
            "ok": True,
            "status": "NEEDS_DCE",
            "portal_id": int(pid),
            "source_type": "ao",
            "dce_url": dce_url,
            "upload_endpoint": f"/api/tenders/{int(pid)}/attachment/upload",
            "message": (
                "Le dossier DCE (.ZIP) de cet Appel d'Offres n'est pas encore importé. "
                "L'interface affiche l'étape 1 pour télécharger le ZIP depuis TGR/Atexo puis l'importer avant de lancer l'analyse."
            ),
        }
    return {
        "ok": True,
        "status": "TRIGGERED",
        "portal_id": int(pid),
        "run_endpoint": cta_info.get("run_endpoint"),
        "results_url": cta_info.get("results_url"),
    }


TOOL_REGISTRY["start_offer_analysis"] = (
    StartOfferAnalysisArgs,
    "Launch the full offer analysis when the user asks to run/start/trigger it (including natural follow-ups like 'go ahead', 'do it', 'lance-la', 'lanceha'). Never claim analysis started unless this tool returns status='TRIGGERED'.",
    _tool_start_offer_analysis,
)


# ---------------------------------------------------------------------------
# Prompt 2 — Conversational Offer Understanding (Matrix, Conflicts, Doc Sync, Decision)
# ---------------------------------------------------------------------------


class BuildRequirementsMatrixArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    force_rerun: bool = Field(default=False)


class OpenDocumentAtArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    file_name: str = Field(..., min_length=1, max_length=255)
    page: int = Field(default=1, ge=1, le=2000)
    highlight_text: Optional[str] = Field(default=None, max_length=240)


async def _tool_build_requirements_matrix(ctx: ToolContext, args: BuildRequirementsMatrixArgs) -> Dict[str, Any]:
    """Build or reuse cached `dossier_requirements` matrix (every row cites file+page)."""
    from src.engine.agent.dce_store import build_requirements_matrix_cached

    res = await build_requirements_matrix_cached(
        ctx.session,
        tenant_id=ctx.tenant_id,
        portal_id=int(args.portal_id),
        force_rerun=bool(args.force_rerun),
    )
    if res.get("status") == "built":
        from src.engine.agent.config_constants import AGENT_CREDIT_COSTS
        res["credit_notice"] = f"ça coûte {AGENT_CREDIT_COSTS['requirements_matrix']} crédits, matrice enregistrée."
    elif res.get("status") == "cached":
        res["credit_notice"] = "Matrice déjà en cache (0 crédit)."
    return res


async def _tool_detect_dce_conflicts(ctx: ToolContext, args: OfferIdArgs) -> Dict[str, Any]:
    """Deterministic-first DCE conflict detection (deadlines, quantities, FR vs AR dates)."""
    from src.engine.agent.dce_store import detect_dce_conflicts, get_indexed_dce_chunks
    from src.models.tender import TenderChangeLog

    pid = int(args.portal_id)
    chunks = await get_indexed_dce_chunks(ctx.session, tenant_id=ctx.tenant_id, portal_id=pid)

    tender = (
        await ctx.session.execute(
            select(Tender)
            .options(selectinload(Tender.line_items))
            .where(Tender.portal_id == pid)
        )
    ).scalar_one_or_none()
    change_rows = (
        await ctx.session.execute(
            select(TenderChangeLog).where(TenderChangeLog.portal_id == pid)
        )
    ).scalars().all()
    change_logs = [
        {"field_name": r.field_name, "old_value": r.old_value, "new_value": r.new_value}
        for r in change_rows
    ]
    line_items = list(getattr(tender, "line_items", None) or []) if tender is not None else []
    deadline = getattr(tender, "deadline_at", None) if tender is not None else None

    return await detect_dce_conflicts(
        portal_id=pid,
        chunks=chunks,
        tender_deadline=deadline,
        change_logs=change_logs,
        line_items=line_items,
    )


async def _tool_open_document_at(ctx: ToolContext, args: OpenDocumentAtArgs) -> Dict[str, Any]:
    """Emit a validated same-origin `open_doc` ui_action so the screen follows the speech."""
    from urllib.parse import quote

    pid = int(args.portal_id)
    safe_name = Path(args.file_name).name.replace("\x00", "")[:255]
    page = max(1, int(args.page))
    highlight = (args.highlight_text or "").strip()[:240] or None
    url = f"/api/tenders/{pid}/attachment/file?name={quote(safe_name)}#page={page}"
    action: Dict[str, Any] = {
        "type": "open_doc",
        "portal_id": pid,
        "file_name": safe_name,
        "page": page,
        "highlight_text": highlight,
        "url": url,
    }
    ctx.pending_ui_actions.append(action)
    return {"ok": True, "ui_action": action}


async def _tool_suggest_decision(ctx: ToolContext, args: OfferIdArgs) -> Dict[str, Any]:
    """Read-only Tier 0 verdict (`go` / `à étudier` / `no-go`) — never mutates the decision bar."""
    from src.engine.agent.dce_store import (
        _req_row_to_dict,
        detect_dce_conflicts,
        get_indexed_dce_chunks,
        suggest_decision,
    )
    from src.models.agent import DossierRequirement
    from src.models.tender import TenderChangeLog

    pid = int(args.portal_id)
    req_rows = (
        await ctx.session.execute(
            select(DossierRequirement).where(
                DossierRequirement.tenant_id == ctx.tenant_id,
                DossierRequirement.portal_id == pid,
            )
        )
    ).scalars().all()
    requirements = [_req_row_to_dict(r) for r in req_rows]

    chunks = await get_indexed_dce_chunks(ctx.session, tenant_id=ctx.tenant_id, portal_id=pid)
    tender = (
        await ctx.session.execute(
            select(Tender)
            .options(selectinload(Tender.line_items))
            .where(Tender.portal_id == pid)
        )
    ).scalar_one_or_none()
    change_rows = (
        await ctx.session.execute(select(TenderChangeLog).where(TenderChangeLog.portal_id == pid))
    ).scalars().all()
    conf = await detect_dce_conflicts(
        portal_id=pid,
        chunks=chunks,
        tender_deadline=getattr(tender, "deadline_at", None) if tender is not None else None,
        change_logs=[{"field_name": r.field_name, "old_value": r.old_value, "new_value": r.new_value} for r in change_rows],
        line_items=list(getattr(tender, "line_items", None) or []) if tender is not None else [],
    )
    return suggest_decision(
        portal_id=pid,
        requirements=requirements,
        conflicts=conf.get("conflicts") or [],
    )


TOOL_REGISTRY["build_requirements_matrix"] = (
    BuildRequirementsMatrixArgs,
    "Extract or return the cached dossier requirements matrix (every row cites file+page). Costs 3 credits on uncached build, 0 credits on cache hit.",
    _tool_build_requirements_matrix,
)
TOOL_REGISTRY["detect_dce_conflicts"] = (
    OfferIdArgs,
    "Detect contradictions between the offer metadata, change log, BPDE quantities, and FR/AR DCE texts with two citations per conflict.",
    _tool_detect_dce_conflicts,
)
TOOL_REGISTRY["open_document_at"] = (
    OpenDocumentAtArgs,
    "Show a specific attached document page on the user's screen (same-origin open_doc action) so the screen mirrors what you say.",
    _tool_open_document_at,
)
TOOL_REGISTRY["suggest_decision"] = (
    OfferIdArgs,
    "Return a read-only GO / À étudier / NO-GO recommendation with top 3 reasons and confidence. Never modifies the decision bar.",
    _tool_suggest_decision,
)


# ---------------------------------------------------------------------------
# Prompt 3 — Conversational Document Filling & Clarification Drafts
# ---------------------------------------------------------------------------


class StartDocumentSessionArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    doc_type: str = Field(..., min_length=2, max_length=64)
    resume: bool = Field(default=True)


class CaptureFieldArgs(_StrictArgs):
    session_id: str = Field(..., min_length=8, max_length=64)
    field: str = Field(..., min_length=1, max_length=64)
    value: str = Field(..., min_length=1, max_length=4000)
    spoken_form: Optional[str] = Field(default=None, max_length=4000)
    confirmation_reply: Optional[str] = Field(default=None, max_length=200)


class UpdateCompanyFieldArgs(_StrictArgs):
    field: str = Field(..., min_length=2, max_length=64)
    value: str = Field(..., min_length=1, max_length=500)


class PrefillDocumentArgs(_StrictArgs):
    session_id: str = Field(..., min_length=8, max_length=64)


class DraftClarificationArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    topic: str = Field(..., min_length=3, max_length=600)


async def _tool_start_document_session(ctx: ToolContext, args: StartDocumentSessionArgs) -> Dict[str, Any]:
    from src.engine.agent.doc_session import start_document_session

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    try:
        return await start_document_session(
            ctx.session,
            tenant_id=ctx.tenant_id,
            portal_id=pid,
            doc_type=args.doc_type,
            resume=bool(args.resume),
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}


async def _tool_capture_field(ctx: ToolContext, args: CaptureFieldArgs) -> Dict[str, Any]:
    from src.engine.agent.doc_session import capture_field

    return await capture_field(
        ctx.session,
        tenant_id=ctx.tenant_id,
        session_id=args.session_id,
        field=args.field,
        value=args.value,
        spoken_form=args.spoken_form,
        confirmation_reply=args.confirmation_reply,
    )


async def _tool_update_company_field(ctx: ToolContext, args: UpdateCompanyFieldArgs) -> Dict[str, Any]:
    from src.engine.agent.actions import create_proposal, serialize_action
    from src.engine.agent.doc_session import ALLOWED_COMPANY_WRITE_ROLES, REUSABLE_COMPANY_FIELDS, validate_field_value

    role = (ctx.role or "").strip().lower()
    if role not in ALLOWED_COMPANY_WRITE_ROLES:
        return {
            "ok": False,
            "status": "forbidden",
            "error": "Seuls les rôles admin ou analyste peuvent modifier le profil entreprise.",
        }
    fname = args.field.strip().lower()
    if fname not in REUSABLE_COMPANY_FIELDS:
        return {"ok": False, "status": "invalid_field", "error": f"Champ entreprise non modifiable : {fname}"}
    sens = "identifier" if fname in ("ice", "rc", "cnss", "identifiant_fiscal", "rib", "patente") else ("amount" if fname == "capital_mad" else "text")
    ok, norm_val, err = validate_field_value(fname, args.value, sens)
    if not ok:
        return {"ok": False, "status": "invalid_format", "error": err}

    if ctx.thread_id is None:
        return {
            "ok": False,
            "status": "no_thread",
            "error": "Aucune conversation active pour créer la proposition de confirmation.",
        }

    action = await create_proposal(
        ctx.session,
        tenant_id=ctx.tenant_id,
        thread_id=ctx.thread_id,
        user_id=ctx.user_id,
        kind="update_company_field",
        risk_tier=2,
        payload={"field": fname, "value": norm_val},
        diff={"field": fname, "new_value": norm_val},
    )
    ser = serialize_action(action)
    ctx.pending_proposals.append(ser)
    return {
        "ok": True,
        "status": "pending_confirmation",
        "action_id": ser["id"],
        "spoken_summary": ser["spoken_summary"],
        "diff": ser["diff"],
    }


async def _tool_prefill_document(ctx: ToolContext, args: PrefillDocumentArgs) -> Dict[str, Any]:
    from src.engine.agent.doc_session import prefill_document
    from src.models.agent import DocumentDraft
    from src.models.preparation import TenderPreparation

    draft = None
    try:
        draft_uuid = uuid.UUID(str(args.session_id))
        draft = (
            await ctx.session.execute(
                select(DocumentDraft).where(
                    DocumentDraft.id == draft_uuid,
                    DocumentDraft.tenant_id == ctx.tenant_id,
                )
            )
        ).scalar_one_or_none()
    except ValueError:
        draft = None

    pid = int(draft.portal_id) if draft is not None else (int(ctx.portal_id) if ctx.portal_id is not None else None)
    tender = None
    prep_dict = None
    if pid is not None:
        tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == pid))).scalar_one_or_none()
        prep_row = (
            await ctx.session.execute(
                select(TenderPreparation).where(
                    TenderPreparation.tenant_id == ctx.tenant_id,
                    TenderPreparation.portal_id == pid,
                )
            )
        ).scalar_one_or_none()
        if prep_row is not None:
            prep_dict = {
                "sourcing_items": list(prep_row.sourcing_items or []),
                "analysis_meta": dict(prep_row.analysis_meta or {}),
                "notes": prep_row.notes or "",
            }

    return await prefill_document(
        ctx.session,
        tenant_id=ctx.tenant_id,
        session_id=args.session_id,
        tender=tender,
        prep=prep_dict,
    )


async def _tool_draft_clarification_request(ctx: ToolContext, args: DraftClarificationArgs) -> Dict[str, Any]:
    from src.engine.agent.dce_store import get_indexed_dce_chunks
    from src.engine.agent.doc_session import draft_clarification_request

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    chunks = await get_indexed_dce_chunks(ctx.session, tenant_id=ctx.tenant_id, portal_id=pid)
    return await draft_clarification_request(
        ctx.session,
        tenant_id=ctx.tenant_id,
        portal_id=pid,
        topic=args.topic,
        dce_chunks=chunks,
    )


TOOL_REGISTRY["start_document_session"] = (
    StartDocumentSessionArgs,
    "Start or resume a conversational document drafting session (declaration_docx, acte_docx, devis_docx, devis_xlsx, technique_docx, rfq_docx).",
    _tool_start_document_session,
)
TOOL_REGISTRY["capture_field"] = (
    CaptureFieldArgs,
    "Validate and store one field in a document draft. Sensitive fields require grouped-digit readback and explicit yes.",
    _tool_capture_field,
)
TOOL_REGISTRY["update_company_field"] = (
    UpdateCompanyFieldArgs,
    "Propose a Tier 2 update to the reusable tenant company profile (admin/analyst only). Never applies without user confirmation.",
    _tool_update_company_field,
)
TOOL_REGISTRY["prefill_document"] = (
    PrefillDocumentArgs,
    "Generate the real document via doc_generator when required fields are filled. Unverified fields stay blank and file is marked BROUILLON.",
    _tool_prefill_document,
)
TOOL_REGISTRY["draft_clarification_request"] = (
    DraftClarificationArgs,
    "Draft a formal buyer clarification question referencing the DCE (FR, plus AR if bilingual). Never sends emails.",
    _tool_draft_clarification_request,
)


# ---------------------------------------------------------------------------
# Prompt 4 — Voice Pricing, Supplier Quotes, What-If, Ceiling & RFQ
# ---------------------------------------------------------------------------


class RecordSupplierPriceArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    line_no: int = Field(..., ge=1)
    supplier: str = Field(..., min_length=1, max_length=200)
    unit_price_ht: str = Field(..., min_length=1, max_length=80)
    validity: Optional[str] = Field(default=None, max_length=80)
    source: str = Field(default="voice", max_length=32)


class IngestSupplierQuoteArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    file_id: Optional[str] = Field(default=None, max_length=128)
    extracted_lines: List[Dict[str, Any]] = Field(default_factory=list)


class PriceWhatIfArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    margin_pct: Optional[float] = Field(default=None, ge=0, le=200)
    unit_costs: Optional[Dict[str, Any]] = Field(default=None)
    logistics: Optional[float] = Field(default=None, ge=0)


class CreateSupplierRfqArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    lines: Optional[List[int]] = Field(default=None)
    supplier_name: Optional[str] = Field(default=None, max_length=200)


async def _load_prep_items_and_meta(ctx: ToolContext, portal_id: int) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    from src.models.preparation import TenderPreparation

    prep = (
        await ctx.session.execute(
            select(TenderPreparation).where(
                TenderPreparation.portal_id == int(portal_id),
                TenderPreparation.tenant_id == ctx.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if prep is None:
        return [], {}
    return list(prep.sourcing_items or []), dict(prep.analysis_meta or {})


async def _resolve_pricing_defaults(ctx: ToolContext, meta: Dict[str, Any]) -> tuple[float, float, float]:
    """Resolve margin_pct, logistics_ht, tva_rate: analysis_meta -> company_details -> config defaults."""
    from src.engine.agent.config_constants import DEFAULT_MARGIN_PCT, DEFAULT_TVA_RATE
    from src.models.tenant import Tenant

    margin = meta.get("target_margin_pct")
    tva = meta.get("tva_rate")
    logistics = meta.get("logistics_cost_mad", 0)
    if margin is None or tva is None:
        tenant = (await ctx.session.execute(select(Tenant).where(Tenant.id == ctx.tenant_id))).scalar_one_or_none()
        details = dict(tenant.company_details or {}) if tenant is not None else {}
        if margin is None:
            margin = details.get("default_margin_pct", DEFAULT_MARGIN_PCT)
        if tva is None:
            tva = details.get("default_tva_rate", DEFAULT_TVA_RATE)
    return float(margin), float(logistics or 0), float(tva)


async def _tool_record_supplier_price(ctx: ToolContext, args: RecordSupplierPriceArgs) -> Dict[str, Any]:
    from src.engine.agent.actions import create_proposal, serialize_action
    from src.engine.agent.pricing_voice import build_supplier_price_proposal

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    items, meta = await _load_prep_items_and_meta(ctx, pid)
    margin_pct, logistics_ht, tva_rate = await _resolve_pricing_defaults(ctx, meta)
    try:
        prop_data = build_supplier_price_proposal(
            portal_id=pid,
            line_no=args.line_no,
            supplier=args.supplier,
            unit_price_ht=args.unit_price_ht,
            validity=args.validity,
            source=args.source or "voice",
            current_items=items,
            margin_pct=margin_pct,
            logistics_ht=logistics_ht,
            tva_rate=tva_rate,
        )
    except ValueError as exc:
        return {"ok": False, "status": "invalid_amount", "error": str(exc)}

    if ctx.thread_id is None:
        return {"ok": True, "status": "pending_confirmation", **prop_data}

    action = await create_proposal(
        ctx.session,
        tenant_id=ctx.tenant_id,
        thread_id=ctx.thread_id,
        user_id=ctx.user_id,
        kind="update_pricing",
        risk_tier=2,
        payload=prop_data["payload"],
        diff=prop_data["diff"],
    )
    ser = serialize_action(action)
    ctx.pending_proposals.append(ser)
    return {
        "ok": True,
        "status": "pending_confirmation",
        "action_id": ser["id"],
        "spoken_summary": ser["spoken_summary"],
        "diff": ser["diff"],
        "supplier": prop_data["supplier"],
        "source": prop_data["source"],
    }


async def _tool_ingest_supplier_quote(ctx: ToolContext, args: IngestSupplierQuoteArgs) -> Dict[str, Any]:
    from src.engine.agent.config_constants import AGENT_CREDIT_COSTS
    from src.engine.agent.pricing_voice import match_supplier_quote_lines

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    items, _ = await _load_prep_items_and_meta(ctx, pid)
    res = match_supplier_quote_lines(args.extracted_lines, items)
    res["portal_id"] = pid
    res["file_id"] = args.file_id
    res["credit_notice"] = f"Extraction devis fournisseur : environ {AGENT_CREDIT_COSTS['ingest_supplier_quote']} crédits."
    return res


async def _tool_price_whatif(ctx: ToolContext, args: PriceWhatIfArgs) -> Dict[str, Any]:
    from src.engine.agent.pricing_voice import price_whatif

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    items, meta = await _load_prep_items_and_meta(ctx, pid)
    margin_pct, logistics_ht, tva_rate = await _resolve_pricing_defaults(ctx, meta)
    return price_whatif(
        items,
        current_margin_pct=margin_pct,
        current_logistics_ht=logistics_ht,
        current_tva_rate=tva_rate,
        new_margin_pct=args.margin_pct,
        new_unit_costs=args.unit_costs,
        new_logistics_ht=args.logistics,
    )


async def _tool_check_ceiling(ctx: ToolContext, args: OfferIdArgs) -> Dict[str, Any]:
    from src.engine.agent.config_constants import ART91_DEFAULT_CEILING_TTC
    from src.engine.agent.pricing_voice import check_art91_ceiling, compute_quote_totals

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    items, meta = await _load_prep_items_and_meta(ctx, pid)
    if meta.get("art91_consumed_ttc") is None:
        return {
            "portal_id": pid,
            "status": "unknown_consumed",
            "credits_charged": 0,
            "ceiling_ttc": float(meta.get("art91_ceiling_ttc", ART91_DEFAULT_CEILING_TTC)),
            "consumed_ttc": None,
            "spoken_summary": "Je n'ai pas encore le montant déjà consommé sur ce secteur pour calculer le reste du plafond Article 91.",
        }
    margin_pct, logistics_ht, tva_rate = await _resolve_pricing_defaults(ctx, meta)
    totals = compute_quote_totals(
        items,
        margin_pct=margin_pct,
        logistics_ht=logistics_ht,
        tva_rate=tva_rate,
    )
    return check_art91_ceiling(
        portal_id=pid,
        offer_total_ttc=totals["sell_ttc"],
        consumed_ttc=meta["art91_consumed_ttc"],
        ceiling_ttc=meta.get("art91_ceiling_ttc", ART91_DEFAULT_CEILING_TTC),
    )


async def _tool_create_supplier_rfq(ctx: ToolContext, args: CreateSupplierRfqArgs) -> Dict[str, Any]:
    from src.engine.agent.config_constants import is_mailer_configured
    from src.engine.agent.pricing_voice import create_supplier_rfq_draft
    from src.models.tenant import Tenant

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    items, _ = await _load_prep_items_and_meta(ctx, pid)
    if args.lines:
        wanted = set(args.lines)
        items = [it for it in items if int(it.get("line_no") or it.get("num") or 0) in wanted]
    tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == pid))).scalar_one_or_none()
    tenant = (await ctx.session.execute(select(Tenant).where(Tenant.id == ctx.tenant_id))).scalar_one_or_none()
    company = dict(tenant.company_details or {}) if tenant is not None else {}
    return create_supplier_rfq_draft(
        portal_id=pid,
        tender=tender,
        lines=items,
        supplier_name=args.supplier_name,
        company=company,
        mailer_available=is_mailer_configured(),
    )


TOOL_REGISTRY["record_supplier_price"] = (
    RecordSupplierPriceArgs,
    "Record a dictated supplier unit price HT (accepts spoken French numbers like 'mille deux cent cinquante'). Creates a Tier 2 proposal with exact Decimal impact.",
    _tool_record_supplier_price,
)
TOOL_REGISTRY["ingest_supplier_quote"] = (
    IngestSupplierQuoteArgs,
    "Match OCR-extracted supplier quote lines to bordereau lines. Unmatched rows are listed 'à confirmer'. Costs ~2 credits.",
    _tool_ingest_supplier_quote,
)
TOOL_REGISTRY["price_whatif"] = (
    PriceWhatIfArgs,
    "Free, read-only exact Decimal what-if simulation (margin, unit costs, logistics). Never modifies stored data.",
    _tool_price_whatif,
)
TOOL_REGISTRY["check_ceiling"] = (
    OfferIdArgs,
    "Free, read-only check comparing the offer TTC total with the Art. 91 500k MAD annual ceiling.",
    _tool_check_ceiling,
)
TOOL_REGISTRY["create_supplier_rfq"] = (
    CreateSupplierRfqArgs,
    "Generate a draft rfq_docx for a supplier in the dossier. Export only if no mailer is configured.",
    _tool_create_supplier_rfq,
)


# ---------------------------------------------------------------------------
# Prompt 5 — Pre-Submission Audit, Pack Builder, Decisions, Checklist & Reminders
# ---------------------------------------------------------------------------


class PreSubmissionAuditArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    only_check_id: Optional[str] = Field(default=None, max_length=64)


class SetDecisionArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    decision: str = Field(..., min_length=2, max_length=32)
    reason: str = Field(default="", max_length=600)


class UpdateChecklistArgs(_StrictArgs):
    portal_id: int = Field(..., ge=1)
    item: str = Field(..., min_length=1, max_length=300)
    done: bool = Field(default=True)


class SetReminderArgs(_StrictArgs):
    portal_id: Optional[int] = Field(default=None, ge=1, description="Tender portal_id (auto-filled when on an offer page).")
    when: Optional[str] = Field(default=None, max_length=64, description="Exact ISO datetime in Casablanca time, optional if offset_days or offset_hours is given.")
    offset_days: Optional[int] = Field(
        default=None, ge=0, le=365,
        description="Days before submission deadline (e.g. 14 for '2 weeks before submission date'). Auto-shifts if deadline is extended.",
    )
    offset_hours: Optional[int] = Field(
        default=None, ge=0, le=8760,
        description="Hours before submission deadline (e.g. 48 for '48h avant la date limite').",
    )
    document_type_code: Optional[str] = Field(
        default=None, max_length=96,
        description="Optional Documents Hub document type code (e.g. attestation_fiscale, attestation_cnss, rc_modele_9, rib, medical_device_reg, cautionnement_provisoire).",
    )
    text: str = Field(..., min_length=1, max_length=400)


async def _tool_pre_submission_audit(ctx: ToolContext, args: PreSubmissionAuditArgs) -> Dict[str, Any]:
    from src.engine.agent.dce_store import _req_row_to_dict
    from src.engine.agent.submission_audit import run_pre_submission_audit
    from src.models.agent import DossierRequirement

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    items, meta = await _load_prep_items_and_meta(ctx, pid)
    tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == pid))).scalar_one_or_none()
    req_rows = (
        await ctx.session.execute(
            select(DossierRequirement).where(
                DossierRequirement.tenant_id == ctx.tenant_id,
                DossierRequirement.portal_id == pid,
            )
        )
    ).scalars().all()
    return run_pre_submission_audit(
        portal_id=pid,
        deadline_at=getattr(tender, "deadline_at", None) if tender is not None else None,
        bordereau_lines=items,
        evidence_items=list(meta.get("evidence_items") or []),
        required_docs=[_req_row_to_dict(r) for r in req_rows],
        files=list(meta.get("submission_files") or []),
        only_check_id=args.only_check_id,
    )


async def _tool_build_submission_pack(ctx: ToolContext, args: OfferIdArgs) -> Dict[str, Any]:
    from src.engine.agent.submission_audit import build_submission_pack_zip

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    _, meta = await _load_prep_items_and_meta(ctx, pid)
    return build_submission_pack_zip(portal_id=pid, files=list(meta.get("submission_files") or []))


async def _tool_set_decision(ctx: ToolContext, args: SetDecisionArgs) -> Dict[str, Any]:
    from src.engine.agent.actions import create_proposal, serialize_action

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    if ctx.thread_id is None:
        return {"ok": False, "status": "no_thread", "error": "Aucune conversation active pour enregistrer la proposition."}
    action = await create_proposal(
        ctx.session,
        tenant_id=ctx.tenant_id,
        thread_id=ctx.thread_id,
        user_id=ctx.user_id,
        kind="set_decision",
        risk_tier=2,
        payload={"portal_id": pid, "decision": args.decision, "reason": args.reason},
        diff={"decision": args.decision, "reason": args.reason},
    )
    ser = serialize_action(action)
    ctx.pending_proposals.append(ser)
    return {"ok": True, "status": "pending_confirmation", "action_id": ser["id"], "spoken_summary": ser["spoken_summary"], "diff": ser["diff"]}


async def _tool_update_checklist(ctx: ToolContext, args: UpdateChecklistArgs) -> Dict[str, Any]:
    from src.engine.agent.actions import create_proposal, serialize_action

    pid = int(ctx.portal_id) if ctx.portal_id is not None else int(args.portal_id)
    if ctx.thread_id is None:
        return {"ok": False, "status": "no_thread", "error": "Aucune conversation active."}
    action = await create_proposal(
        ctx.session,
        tenant_id=ctx.tenant_id,
        thread_id=ctx.thread_id,
        user_id=ctx.user_id,
        kind="update_checklist",
        risk_tier=1,
        payload={"portal_id": pid, "item": args.item, "done": bool(args.done)},
        diff={"item": args.item, "done": bool(args.done)},
    )
    ser = serialize_action(action)
    ctx.pending_proposals.append(ser)
    return {"ok": True, "status": "pending_confirmation", "action_id": ser["id"], "spoken_summary": ser["spoken_summary"], "diff": ser["diff"]}


async def _tool_set_reminder(ctx: ToolContext, args: SetReminderArgs) -> Dict[str, Any]:
    from src.engine.agent.actions import create_proposal, serialize_action
    from src.engine.agent.submission_audit import (
        compute_default_reminder_time,
        compute_reminder_time_from_offset,
    )

    from src.engine.agent.notification_tools import compute_reminder_time_from_hours

    pid = int(ctx.portal_id) if ctx.portal_id is not None else (int(args.portal_id) if args.portal_id is not None else 0)
    tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == pid))).scalar_one_or_none() if pid > 0 else None
    deadline_at = getattr(tender, "deadline_at", None) if tender is not None else None
    clamped = False
    if args.when:
        when_iso = args.when
    elif args.offset_hours is not None:
        dt_val, clamped = compute_reminder_time_from_hours(deadline_at, int(args.offset_hours))
        when_iso = dt_val.isoformat()
    elif args.offset_days is not None and deadline_at is not None:
        dt_val, clamped = compute_reminder_time_from_offset(deadline_at, int(args.offset_days))
        when_iso = dt_val.isoformat()
    else:
        when_iso = compute_default_reminder_time(deadline_at).isoformat()
    if ctx.thread_id is None:
        return {"ok": False, "status": "no_thread", "error": "Aucune conversation active."}
    clean_doc = (args.document_type_code or "").strip() or None
    diff_obj: Dict[str, Any] = {"when": when_iso, "text": args.text, "portal_id": pid}
    if args.offset_days is not None:
        diff_obj["offset_days"] = int(args.offset_days)
    if args.offset_hours is not None:
        diff_obj["offset_hours"] = int(args.offset_hours)
    if clean_doc:
        diff_obj["document_type_code"] = clean_doc
    if clamped:
        diff_obj["clamped_warning"] = "La date calculée est déjà passée — le rappel sera envoyé dès le prochain cycle (≤ 15 min)."
    action = await create_proposal(
        ctx.session,
        tenant_id=ctx.tenant_id,
        thread_id=ctx.thread_id,
        user_id=ctx.user_id,
        kind="set_reminder",
        risk_tier=1,
        payload={
            "portal_id": pid,
            "when": when_iso,
            "text": args.text,
            "deadline_at": deadline_at.isoformat() if deadline_at else None,
            "offset_days": int(args.offset_days) if args.offset_days is not None else None,
            "offset_hours": int(args.offset_hours) if args.offset_hours is not None else None,
            "document_type_code": clean_doc,
        },
        diff=diff_obj,
    )
    ser = serialize_action(action)
    ctx.pending_proposals.append(ser)
    return {
        "ok": True,
        "status": "pending_confirmation",
        "action_id": ser["id"],
        "spoken_summary": ser["spoken_summary"],
        "diff": ser["diff"],
    }


TOOL_REGISTRY["pre_submission_audit"] = (
    PreSubmissionAuditArgs,
    "Deterministic pre-submission audit (indicatif only). Returns blockers first, max 3 at a time, with fix proposals and explicit not_checked list.",
    _tool_pre_submission_audit,
)
TOOL_REGISTRY["build_submission_pack"] = (
    OfferIdArgs,
    "Order and name dossier files by portal upload slot and produce a ZIP manifest.",
    _tool_build_submission_pack,
)
TOOL_REGISTRY["set_decision"] = (
    SetDecisionArgs,
    "Propose a Tier 2 decision (go / à étudier / no-go) with reason. Never auto-selects.",
    _tool_set_decision,
)
TOOL_REGISTRY["update_checklist"] = (
    UpdateChecklistArgs,
    "Propose a Tier 1 update to the dossier checklist in TenderPreparation.",
    _tool_update_checklist,
)
class ListRemindersArgs(_StrictArgs):
    portal_id: Optional[int] = Field(default=None, description="Optional tender portal_id to filter reminders.")
    include_delivered: bool = Field(default=False, description="Include already delivered or cancelled reminders.")
    limit: int = Field(default=15, ge=1, le=50)


async def _tool_check_tender_document_readiness(ctx: ToolContext, args: OfferIdArgs) -> Dict[str, Any]:
    """Match a specific AO or BDC against the tenant's Documents Hub at its real future stage dates."""
    pid = int(ctx.portal_id) if (ctx.portal_id and not args.portal_id) else int(args.portal_id)
    tender = (await ctx.session.execute(select(Tender).where(Tender.portal_id == pid))).scalar_one_or_none()
    if tender is None:
        return {"ok": False, "found": False, "portal_id": pid}
    t_source = (getattr(tender, "source_type", "bdc") or "bdc").lower()
    ao_caution = None
    if t_source == "ao":
        ao_row = (await ctx.session.execute(select(AoDetail).where(AoDetail.tender_id == pid))).scalar_one_or_none()
        if ao_row and getattr(ao_row, "caution_provisoire_mad", None) is not None:
            ao_caution = float(ao_row.caution_provisoire_mad)
    from src.engine.compliance.tender_matcher import match_tender_against_hub
    from src.engine.compliance.acquisition_service import get_procedure_guidance
    res = await match_tender_against_hub(
        ctx.session,
        tenant_id=ctx.tenant_id,
        portal_id=pid,
        source_type=t_source,
        title=tender.title or "",
        deadline_at=tender.deadline_at,
        caution_required_mad=ao_caution,
        persist=False,
    )
    rows_compact = []
    for r in (res.get("rows") or [])[:25]:
        code = r.get("document_type_code")
        guide = get_procedure_guidance(code) if code and r.get("compliance_result") not in ("compliant", "not_applicable") else {}
        rows_compact.append({
            "requirement": r.get("requirement_label") or r.get("requirement"),
            "document_type_code": code,
            "stage": r.get("required_stage"),
            "mandatory": r.get("mandatory"),
            "target_date": r.get("target_date"),
            "result": r.get("compliance_result"),
            "risk_level": r.get("risk_level"),
            "matched_doc_title": r.get("matched_document_title"),
            "matched_doc_expiry": r.get("matched_document_expiry"),
            "action_mode": guide.get("action_mode"),
            "required_action": r.get("required_action"),
        })
    ref = f"doc_readiness:{pid}"
    ctx.retrieved_source_refs.add(ref)
    ctx.collected_citations.append({
        "source_type": "evidence",
        "source_ref": ref,
        "page_or_article": f"Conformité coffre — #{pid}",
        "excerpt_preview": str(res.get("summary") or "")[:160],
        "verification_status": "VERIFIED",
        "verified": True,
    })
    return {
        "ok": True,
        "portal_id": pid,
        "source_type": t_source,
        "summary": res.get("summary") or {},
        "stage_dates": res.get("stage_dates") or {},
        "rows": rows_compact,
        "prepare_url": f"/dossier/{pid}/preparer",
        "documents_url": "/documents",
        "note": "« Absent du coffre » signifie non déposé dans Bergag, pas nécessairement inexistant dans l'entreprise.",
    }


async def _tool_list_dossier_reminders(ctx: ToolContext, args: ListRemindersArgs) -> Dict[str, Any]:
    """List tenant-scoped dossier reminders (scheduled by default) with prorogation sync metadata."""
    from src.models.agent import DossierReminder
    stmt = select(DossierReminder).where(DossierReminder.tenant_id == ctx.tenant_id)
    if args.portal_id is not None:
        stmt = stmt.where(DossierReminder.portal_id == int(args.portal_id))
    if not args.include_delivered:
        stmt = stmt.where(DossierReminder.status == "scheduled")
    stmt = stmt.order_by(DossierReminder.remind_at.asc()).limit(args.limit)
    rows = (await ctx.session.execute(stmt)).scalars().all()

    items: List[Dict[str, Any]] = []
    for r in rows:
        ra = r.remind_at
        if ra and ra.tzinfo is None:
            ra = ra.replace(tzinfo=timezone.utc)
        ld = r.last_deadline_at
        if ld and ld.tzinfo is None:
            ld = ld.replace(tzinfo=timezone.utc)
        items.append({
            "id": str(r.id),
            "portal_id": int(r.portal_id),
            "remind_at_casablanca": ra.astimezone(MOROCCO_TZ).strftime("%Y-%m-%d %H:%M (%Z)") if ra else None,
            "last_deadline_casablanca": ld.astimezone(MOROCCO_TZ).strftime("%Y-%m-%d %H:%M (%Z)") if ld else None,
            "offset_days": r.offset_days,
            "document_type_code": r.document_type_code,
            "text": r.text,
            "status": r.status,
            "channel": r.channel,
            "auto_sync_prorogation": r.offset_days is not None,
        })
    return {
        "ok": True,
        "count": len(items),
        "reminders": items,
        "pipeline_url": "/pipeline",
    }


TOOL_REGISTRY["check_tender_document_readiness"] = (
    OfferIdArgs,
    "Match a specific AO or BDC against the company's Documents Hub at its real future submission/award/execution stage dates. Reports compliant, absent from vault, expired-before-stage, wrong entity, and action_mode to obtain/renew.",
    _tool_check_tender_document_readiness,
)
TOOL_REGISTRY["list_dossier_reminders"] = (
    ListRemindersArgs,
    "List scheduled (or delivered) dossier reminders in Casablanca time, including linked Documents Hub piece, offset_days, and prorogation auto-sync status.",
    _tool_list_dossier_reminders,
)
class Art91HeadroomArgs(_StrictArgs):
    buyer_name: str = Field(..., min_length=2, max_length=200, description="Public buyer name (exact or partial).")
    year: int = Field(default=0, ge=0, le=2030, description="Budget year (e.g. 2026); 0 defaults to current/latest available year.")
    title_hint: Optional[str] = Field(default=None, max_length=240, description="Optional tender title to locate the matching Art. 91 nature line.")


class OpsHealthArgs(_StrictArgs):
    include_table_sizes: bool = Field(default=True, description="Include top PostgreSQL table sizes/row counts.")


async def _tool_check_art91_buyer_headroom(ctx: ToolContext, args: Art91HeadroomArgs) -> Dict[str, Any]:
    """Read-only Decree 2-22-431 Art. 91 cumulative BDC headroom by verified legal nature (Annex 4)."""
    from src.engine.buyer_radar import BuyerRadar

    radar = BuyerRadar(ctx.session)
    dossier = await radar.get_buyer_dossier(
        buyer_name=args.buyer_name.strip(),
        year=int(args.year or 0),
        title_hint=args.title_hint,
        source_type="bdc",
    )
    if not dossier or dossier.get("found") is False:
        return {"ok": False, "found": False, "buyer_name": args.buyer_name}

    yaml_lines = list(dossier.get("art91_yaml_lines") or [])
    compact_lines = [
        {
            "legal_nature_code": ln.get("legal_nature_code"),
            "ligne_label": ln.get("ligne_label"),
            "macro_category": ln.get("macro_category"),
            "is_unresolved": bool(ln.get("is_unresolved")),
            "bdc_count": int(ln.get("bdc_count") or 0),
            "review_count": int(ln.get("review_count") or 0),
            "confirmed_spent_mad": ln.get("confirmed_spent_mad"),
            "tentative_spent_mad": ln.get("tentative_spent_mad"),
            "total_spent_mad": ln.get("total_spent_mad"),
            "cap_mad": ln.get("cap_mad"),
            "remaining_mad": ln.get("remaining_mad"),
            "exhaustion_pct": ln.get("exhaustion_pct"),
            "cap_status": ln.get("cap_status"),
        }
        for ln in yaml_lines[:15]
    ]
    hors_champ = list(dossier.get("art91_hors_champ_items") or [])
    resolved_buyer = dossier.get("buyer_name") or args.buyer_name.strip()
    active_year = dossier.get("active_year")

    ref = f"art91:{resolved_buyer}:{active_year}"
    ctx.retrieved_source_refs.add(ref)
    ctx.collected_citations.append({
        "source_type": "evidence",
        "source_ref": ref,
        "page_or_article": f"Plafond Art. 91 — {resolved_buyer} ({active_year})",
        "excerpt_preview": f"{len(compact_lines)} lignes nature · {dossier.get('total_bdc_count', 0)} BDC ({dossier.get('priced_ratio_pct', 0)}% chiffrés)",
        "verification_status": "VERIFIED",
        "verified": True,
    })

    return {
        "ok": True,
        "buyer_name": resolved_buyer,
        "active_year": active_year,
        "years_available": dossier.get("years_available") or [],
        "total_bdc_count": dossier.get("total_bdc_count", 0),
        "total_bdc_mad": dossier.get("total_bdc_mad", 0.0),
        "data_trust": {
            "priced_count": dossier.get("priced_count", 0),
            "unpriced_count": dossier.get("unpriced_count", 0),
            "priced_ratio_pct": dossier.get("priced_ratio_pct", 0.0),
            "review_count": dossier.get("art91_review_count", 0),
            "hors_champ_count": len(hors_champ),
            "caveat": "Les montants sont observés sur le portail par année budgétaire × nature vérifiée (Annexe 4). Les lignes « À mapper » ne sont jamais comptées contre un plafond 500k tant que leur nature juridique n'est pas confirmée.",
        },
        "matching_ligne": dossier.get("matching_ligne"),
        "art91_lines": compact_lines,
        "art91_summary": dossier.get("art91_summary"),
        "buyer_radar_url": f"/radar/acheteur/{resolved_buyer}",
    }


async def _tool_get_ops_health(ctx: ToolContext, args: OpsHealthArgs) -> Dict[str, Any]:
    """Admin-only read-only diagnostics: recent ingestion batches, AO JAL backfill progress & DB sizes."""
    if not ctx.is_platform_admin:
        return {
            "ok": False,
            "error": "forbidden",
            "message": "Accès réservé au super-administrateur de la plateforme.",
        }

    from sqlalchemy import func, text
    from src.models.batch import IngestionBatch
    from src.models.tender import AoJalExtraction, Award

    batches_out: List[Dict[str, Any]] = []
    try:
        rows = (
            await ctx.session.execute(
                select(IngestionBatch).order_by(desc(IngestionBatch.started_at)).limit(10)
            )
        ).scalars().all()
        for b in rows:
            batches_out.append({
                "batch_id": getattr(b, "batch_id", None),
                "domain": getattr(b, "domain", None),
                "trigger_type": getattr(b, "trigger_type", None),
                "status": getattr(b, "status", None),
                "cards_scraped": getattr(b, "cards_scraped", None),
                "tenders_ingested": getattr(b, "tenders_ingested", None),
                "errors_count": getattr(b, "errors_count", None),
                "started_at": b.started_at.isoformat() if getattr(b, "started_at", None) else None,
                "completed_at": b.completed_at.isoformat() if getattr(b, "completed_at", None) else None,
            })
    except Exception:
        batches_out = []

    jal_stats: Dict[str, Any] = {}
    try:
        jal_cnt = int((await ctx.session.execute(select(func.count(AoJalExtraction.id)))).scalar() or 0)
        jal_ver = int((await ctx.session.execute(select(func.count(AoJalExtraction.id)).where(AoJalExtraction.anchor_verified.is_(True)))).scalar() or 0)
        jal_last = (await ctx.session.execute(select(func.max(AoJalExtraction.created_at)))).scalar()
        ao_aw_cnt = int((await ctx.session.execute(select(func.count(Award.id)).where(Award.compound_ref_key.like("AO:%")))).scalar() or 0)
        jal_stats = {
            "ao_awards_total": ao_aw_cnt,
            "jal_extractions_total": jal_cnt,
            "jal_anchor_verified": jal_ver,
            "coverage_pct": round((jal_cnt / ao_aw_cnt) * 100.0, 1) if ao_aw_cnt else 0.0,
            "last_extraction_at": jal_last.isoformat() if jal_last else None,
        }
    except Exception:
        jal_stats = {}

    table_sizes: List[Dict[str, Any]] = []
    if args.include_table_sizes:
        try:
            q = text(
                "SELECT relname AS tbl, n_live_tup::bigint AS est_rows, "
                "pg_size_pretty(pg_total_relation_size(relid)) AS total_size "
                "FROM pg_stat_user_tables "
                "ORDER BY pg_total_relation_size(relid) DESC LIMIT 10"
            )
            for row in (await ctx.session.execute(q)).all():
                table_sizes.append({
                    "table": row[0],
                    "est_rows": int(row[1] or 0),
                    "total_size": row[2],
                })
        except Exception:
            table_sizes = []

    return {
        "ok": True,
        "recent_batches": batches_out,
        "ao_jal_backfill": jal_stats,
        "top_tables": table_sizes,
        "admin_ingestion_url": "/admin/ingestion",
    }


TOOL_REGISTRY["check_art91_buyer_headroom"] = (
    Art91HeadroomArgs,
    "Check Decree 2-22-431 Art. 91 cumulative annual BDC spend and remaining headroom per verified legal nature (Annex 4) for a public buyer. Separates confirmed vs tentative spend and flags unresolved 'À mapper' lines.",
    _tool_check_art91_buyer_headroom,
)
TOOL_REGISTRY["get_ops_health"] = (
    OpsHealthArgs,
    "Platform super-admin only: read-only operational health (recent ingestion batches, AO JAL backfill coverage & last run, top PostgreSQL table sizes).",
    _tool_get_ops_health,
)
TOOL_REGISTRY["set_reminder"] = (
    SetReminderArgs,
    "Propose a Tier 1 Casablanca-time reminder (in-app + email, auto-shifted on deadline extension). Pass offset_days=14 or offset_hours=48 (or exact ISO when) and optional document_type_code to link a Documents Hub piece.",
    _tool_set_reminder,
)


class WatchEntityArgs(_StrictArgs):
    entity_type: str = Field(..., pattern="^(tender|buyer|competitor)$", description="Entity to watch: tender (outcome/winner/cancellation/prorogation), buyer (new tenders), or competitor (wins).")
    entity_key: Optional[str] = Field(default=None, max_length=255, description="portal_id for tender (auto-filled on offer pages), buyer name/slug, or competitor name.")
    entity_label: Optional[str] = Field(default=None, max_length=255, description="Human-readable label shown in the confirmation card.")
    action: str = Field(default="follow", pattern="^(follow|mute|unfollow)$")


class ListWatchesArgs(_StrictArgs):
    entity_type: Optional[str] = Field(default=None, pattern="^(tender|buyer|competitor)$")
    include_rules: bool = Field(default=True)


class CancelReminderArgs(_StrictArgs):
    reminder_id: Optional[str] = Field(default=None, max_length=64)
    portal_id: Optional[int] = Field(default=None, ge=1)


class UpdateNotificationPrefsArgs(_StrictArgs):
    quiet_hours_enabled: Optional[bool] = None
    quiet_start: Optional[str] = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    quiet_end: Optional[str] = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    p0_bypass_quiet_hours: Optional[bool] = None
    digest_enabled: Optional[bool] = None
    digest_hour: Optional[int] = Field(default=None, ge=0, le=23)
    email_instant_enabled: Optional[bool] = None


async def _tool_watch_entity(ctx: ToolContext, args: WatchEntityArgs) -> Dict[str, Any]:
    from src.engine.agent.actions import create_proposal, serialize_action
    from src.engine.agent.notification_tools import normalize_entity_watch_key

    raw_key = args.entity_key or (str(ctx.portal_id) if args.entity_type == "tender" and ctx.portal_id is not None else "")
    if not raw_key:
        return {"ok": False, "error": "Précisez la consultation, l'acheteur ou le concurrent à surveiller."}
    if ctx.thread_id is None:
        return {"ok": False, "status": "no_thread", "error": "Aucune conversation active."}
    norm_key, norm_label = await normalize_entity_watch_key(
        ctx.session, args.entity_type, raw_key, args.entity_label
    )
    triggers = {
        "tender": "Attribution (nom du gagnant), annulation, infructueux ou prorogation",
        "buyer": "Publication d'un nouveau marché (BDC/AO)",
        "competitor": "Nouvelle attribution (solo ou groupement)",
    }.get(args.entity_type, "Changements")
    action = await create_proposal(
        ctx.session,
        tenant_id=ctx.tenant_id,
        thread_id=ctx.thread_id,
        user_id=ctx.user_id,
        kind="watch_entity",
        risk_tier=1,
        payload={
            "entity_type": args.entity_type,
            "entity_key": norm_key,
            "entity_label": norm_label,
            "action": args.action,
        },
        diff={
            "entity_type": args.entity_type,
            "entity_key": norm_key,
            "entity_label": norm_label,
            "action": args.action,
            "triggers": triggers,
        },
    )
    ser = serialize_action(action)
    ctx.pending_proposals.append(ser)
    return {
        "ok": True,
        "status": "pending_confirmation",
        "action_id": ser["id"],
        "spoken_summary": ser["spoken_summary"],
        "diff": ser["diff"],
        "note": "Proposition de veille créée — demandez à l'utilisateur de cliquer sur Confirmer.",
    }


async def _tool_list_notification_watches(ctx: ToolContext, args: ListWatchesArgs) -> Dict[str, Any]:
    from src.engine.agent.notification_tools import resolve_user_email
    from src.models.notification import EntityWatch, NotificationRule

    email = await resolve_user_email(ctx.session, user_id=ctx.user_id)
    w_stmt = select(EntityWatch).where(EntityWatch.tenant_id == ctx.tenant_id)
    if email:
        w_stmt = w_stmt.where(EntityWatch.user_email == email)
    if args.entity_type:
        w_stmt = w_stmt.where(EntityWatch.entity_type == args.entity_type)
    watches = (await ctx.session.execute(w_stmt.limit(50))).scalars().all()
    out: Dict[str, Any] = {
        "watches": [
            {
                "id": str(w.id),
                "entity_type": w.entity_type,
                "entity_key": w.entity_key,
                "entity_label": w.entity_label,
                "muted": bool(w.muted),
                "watch_reason": w.watch_reason,
            }
            for w in watches
        ],
        "watches_count": len(watches),
    }
    if args.include_rules:
        r_stmt = select(NotificationRule).where(NotificationRule.tenant_id == ctx.tenant_id)
        if email:
            r_stmt = r_stmt.where(NotificationRule.user_email == email)
        rules = (await ctx.session.execute(r_stmt.limit(30))).scalars().all()
        out["rules"] = [
            {
                "id": str(r.id),
                "name": r.name,
                "is_active": bool(r.is_active),
                "source_types": list(r.source_types or []),
                "include_keywords": list(r.include_keywords or []),
                "regions": list(r.regions or []),
                "grouping_mode": r.grouping_mode,
            }
            for r in rules
        ]
        out["rules_count"] = len(rules)
    return out


async def _tool_cancel_reminder(ctx: ToolContext, args: CancelReminderArgs) -> Dict[str, Any]:
    from src.engine.agent.actions import create_proposal, serialize_action
    from src.models.agent import DossierReminder

    pid = args.portal_id if args.portal_id is not None else ctx.portal_id
    if not args.reminder_id and pid is None:
        return {"ok": False, "error": "Précisez reminder_id ou portal_id."}
    if ctx.thread_id is None:
        return {"ok": False, "status": "no_thread", "error": "Aucune conversation active."}
    cnt = 1
    if not args.reminder_id and pid is not None:
        rows = (
            await ctx.session.execute(
                select(DossierReminder).where(
                    DossierReminder.tenant_id == ctx.tenant_id,
                    DossierReminder.portal_id == int(pid),
                    DossierReminder.status == "scheduled",
                )
            )
        ).scalars().all()
        cnt = len(rows)
        if cnt == 0:
            return {"ok": False, "error": f"Aucun rappel programmé trouvé pour le dossier #{pid}."}
    action = await create_proposal(
        ctx.session,
        tenant_id=ctx.tenant_id,
        thread_id=ctx.thread_id,
        user_id=ctx.user_id,
        kind="cancel_reminder",
        risk_tier=1,
        payload={"reminder_id": args.reminder_id, "portal_id": int(pid) if pid is not None else None},
        diff={"reminder_id": args.reminder_id, "portal_id": int(pid) if pid is not None else None, "count": cnt},
    )
    ser = serialize_action(action)
    ctx.pending_proposals.append(ser)
    return {"ok": True, "status": "pending_confirmation", "action_id": ser["id"], "spoken_summary": ser["spoken_summary"], "diff": ser["diff"]}


async def _tool_update_notification_preferences(ctx: ToolContext, args: UpdateNotificationPrefsArgs) -> Dict[str, Any]:
    from src.engine.agent.actions import create_proposal, serialize_action

    updates = {k: v for k, v in args.model_dump().items() if v is not None}
    if not updates:
        return {"ok": False, "error": "Aucun paramètre de notification à modifier."}
    if ctx.thread_id is None:
        return {"ok": False, "status": "no_thread", "error": "Aucune conversation active."}
    action = await create_proposal(
        ctx.session,
        tenant_id=ctx.tenant_id,
        thread_id=ctx.thread_id,
        user_id=ctx.user_id,
        kind="update_notification_prefs",
        risk_tier=1,
        payload={"updates": updates},
        diff={"updates": updates},
    )
    ser = serialize_action(action)
    ctx.pending_proposals.append(ser)
    return {"ok": True, "status": "pending_confirmation", "action_id": ser["id"], "spoken_summary": ser["spoken_summary"], "diff": ser["diff"]}


TOOL_REGISTRY["watch_entity"] = (
    WatchEntityArgs,
    "Propose a Tier 1 watch/alert on a tender (winner/cancellation/prorogation), buyer (new tenders), or competitor (wins, alias-resolved). Creates a confirmation card — never writes before confirmation.",
    _tool_watch_entity,
)
TOOL_REGISTRY["list_notification_watches"] = (
    ListWatchesArgs,
    "List the user's active entity watches (tenders, buyers, competitors) and notification alert rules.",
    _tool_list_notification_watches,
)
TOOL_REGISTRY["cancel_reminder"] = (
    CancelReminderArgs,
    "Propose cancelling one or more scheduled dossier reminders (Tier 1 confirmation card, undoable).",
    _tool_cancel_reminder,
)
TOOL_REGISTRY["update_notification_preferences"] = (
    UpdateNotificationPrefsArgs,
    "Propose updating notification preferences (quiet hours, instant email, daily digest hour) via a Tier 1 confirmation card.",
    _tool_update_notification_preferences,
)


class CostScenarioArgs(_StrictArgs):
    mode: str = Field(
        ...,
        description="One of: service_cost, product_cost, margin_vs_markup, adjust, ht_to_ttc, ttc_to_ht, reverse_budget",
    )
    effort_jh: Optional[float] = Field(default=None, ge=0)
    tjm_ht: Optional[float] = Field(default=None, ge=0)
    quantity: Optional[float] = Field(default=None, ge=0)
    unit_buy_ht: Optional[float] = Field(default=None, ge=0)
    amount: Optional[float] = Field(default=None, ge=0)
    cost_ht: Optional[float] = Field(default=None, ge=0)
    pct: Optional[float] = Field(default=None)
    basis: str = Field(default="markup", description="markup (on cost) or margin (on selling price)")
    delta_pct: Optional[float] = Field(default=None)
    delta_abs: Optional[float] = Field(default=None)
    logistics_ht: float = Field(default=0.0, ge=0)
    transport_ht: float = Field(default=0.0, ge=0)
    licenses_ht: float = Field(default=0.0, ge=0)
    travel_ht: float = Field(default=0.0, ge=0)
    subcontract_ht: float = Field(default=0.0, ge=0)
    import_pct: float = Field(default=0.0, ge=0)
    warranty_pct: float = Field(default=0.0, ge=0)
    risk_pct: float = Field(default=0.0, ge=0)
    tva_rate: float = Field(default=20.0, ge=0, le=50)


async def _tool_compute_cost_scenario(ctx: ToolContext, args: CostScenarioArgs) -> Dict[str, Any]:
    """Read-only exact Decimal calculator for service/product costing, margin vs markup, adjustments & reverse budget."""
    from src.engine import pricing_math as pm

    mode = (args.mode or "").strip().lower()
    if mode == "service_cost":
        res = pm.cost_service(
            effort_jh=args.effort_jh or 0,
            tjm_ht=args.tjm_ht or 0,
            licenses_ht=args.licenses_ht,
            travel_ht=args.travel_ht,
            subcontract_ht=args.subcontract_ht,
            risk_pct=args.risk_pct,
        )
    elif mode == "product_cost":
        res = pm.cost_product(
            quantity=args.quantity or 0,
            unit_buy_ht=args.unit_buy_ht or 0,
            transport_ht=args.transport_ht,
            import_pct=args.import_pct,
            warranty_pct=args.warranty_pct,
            risk_pct=args.risk_pct,
        )
    elif mode == "margin_vs_markup":
        c = args.cost_ht if args.cost_ht is not None else (args.amount or 0)
        p = args.pct if args.pct is not None else 25.0
        mk = pm.compute_sell_from_cost(c, p, basis="markup")
        mg = pm.compute_sell_from_cost(c, p, basis="margin")
        return {
            "ok": True,
            "mode": mode,
            "as_markup_on_cost": {k: float(v) if hasattr(v, "quantize") else v for k, v in mk.items()},
            "as_gross_margin_on_price": {k: float(v) if hasattr(v, "quantize") else v for k, v in mg.items()},
        }
    elif mode == "adjust":
        res = pm.adjust_amount(args.amount or args.cost_ht or 0, delta_pct=args.delta_pct, delta_abs=args.delta_abs)
    elif mode == "ht_to_ttc":
        res = pm.ht_to_ttc(args.amount or args.cost_ht or 0, tva_rate=args.tva_rate)
    elif mode == "ttc_to_ht":
        res = pm.ttc_to_ht(args.amount or 0, tva_rate=args.tva_rate)
    elif mode == "reverse_budget":
        res = pm.reverse_from_budget_ttc(
            budget_ttc=args.amount or 0,
            target_pct=args.pct if args.pct is not None else 25.0,
            basis=args.basis,
            tva_rate=args.tva_rate,
            logistics_ht=args.logistics_ht,
        )
    else:
        return {"ok": False, "error": f"Mode inconnu : {mode}"}

    return {
        "ok": True,
        "mode": mode,
        **{k: float(v) if hasattr(v, "quantize") else v for k, v in res.items()},
    }


TOOL_REGISTRY["compute_cost_scenario"] = (
    CostScenarioArgs,
    "Exact Decimal calculator for service_cost (J/H*TJM), product_cost (qty*PU+fees), margin_vs_markup, adjust (+X%/+X DH), ht_to_ttc, ttc_to_ht, and reverse_budget.",
    _tool_compute_cost_scenario,
)


def _register_unified_tools() -> None:
    from src.engine.agent.unified_tools import (
        GetDossierDataArgs,
        QueryRadarDataArgs,
        tool_get_dossier_data,
        tool_query_radar_data,
    )

    TOOL_REGISTRY["query_radar_data"] = (
        QueryRadarDataArgs,
        "Read any Radar/Analytics page (market_pulse, opportunities, buyers_ranking, active_buyers, buyer_detail with year & Art.91 cap, competitors_ranking, competitor_detail, seasonality, sector_overview, ao_awards, keyword_winners for deduplicated suppliers/winners & sales by product/brand/service keyword, data_quality, award_detail).",
        tool_query_radar_data,
    )
    TOOL_REGISTRY["get_dossier_data"] = (
        GetDossierDataArgs,
        "Read any BDC/AO dossier data (overview, ai_analysis, preparation/Annexe A, ao_detail lots/caution/visite, deliverables links, search_tenders across active & closed offers).",
        tool_get_dossier_data,
    )

    from src.engine.agent.documents_tools import (
        EmptyDocsArgs,
        QueryCompanyDocumentsArgs,
        RenewalGuideArgs,
        tool_get_document_renewal_guide,
        tool_get_documents_readiness_summary,
        tool_query_company_documents,
    )

    TOOL_REGISTRY["query_company_documents"] = (
        QueryCompanyDocumentsArgs,
        "Search the tenant's uploaded Company Documents Hub (CNSS, DGI, Modèle 9, Barid eSign, BTP, ONSSA, RIB, etc.) returning real issue/expiry/review dates, days remaining, verification status, folder, and direct update deep-link.",
        tool_query_company_documents,
    )
    TOOL_REGISTRY["get_documents_readiness_summary"] = (
        EmptyDocsArgs,
        "Return the company's Documents Hub readiness score, 5 priority queues (critical/urgent/upcoming/review_needed/pending), active renewal requests, and entity sectors/bidder_type.",
        tool_get_documents_readiness_summary,
    )
    TOOL_REGISTRY["get_document_renewal_guide"] = (
        RenewalGuideArgs,
        "Return the step-by-step Moroccan procedure guide to obtain or renew any document type (action_mode, steps, supporting_docs, official portal URL, legal note) plus the exact `/documents` upload deep-link.",
        tool_get_document_renewal_guide,
    )

    from src.engine.agent.workspace_tools import (
        GetPipelineOverviewArgs,
        GetRecentActivityArgs,
        SwitchSectorProfileArgs,
        tool_get_pipeline_overview,
        tool_get_recent_activity,
        tool_switch_sector_profile,
    )

    TOOL_REGISTRY["switch_sector_profile"] = (
        SwitchSectorProfileArgs,
        "Switch the active company sector profile (e.g. 'btp', 'informatique', 'medical') immediately across the chat, Live Voice, and app UI.",
        tool_switch_sector_profile,
    )
    TOOL_REGISTRY["get_pipeline_overview"] = (
        GetPipelineOverviewArgs,
        "List the company's active CRM pipeline dossiers (Mes Dossiers) with stage counts, urgent deadlines, bid amounts, and links.",
        tool_get_pipeline_overview,
    )
    TOOL_REGISTRY["get_recent_activity"] = (
        GetRecentActivityArgs,
        "Recall recently opened or worked BDC/AO tenders from the cross-device workspace trail (e.g. 'what did I inspect yesterday?').",
        tool_get_recent_activity,
    )


_register_unified_tools()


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
    try:
        validated = args_model.model_validate(raw_args or {})
    except ValidationError as exc:
        fields = [
            ".".join(str(p) for p in err.get("loc", ())) or "root"
            for err in exc.errors()
        ]
        return {"error": "invalid_args", "fields": fields}
    return await fn(ctx, validated)
