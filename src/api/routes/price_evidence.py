"""Reusable Supplier Price Evidence API (shared by Mostachar AI, Prix & Sourcing, Analysis v3 & Excel)."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Dict, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user, require_role
from src.database.session import get_db_session
from src.engine.agent.price_research import (
    _extract_domain,
    list_price_evidence,
    normalize_price_ht,
    run_and_store_price_research,
    serialize_evidence,
)
from src.engine.ai_runner import load_ai_runtime_config
from src.models.price_evidence import SupplierPriceEvidence

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Supplier Price Evidence"])


class PriceResearchRequest(BaseModel):
    query_ref: str = Field(..., min_length=2, max_length=255)
    line_order: Optional[int] = None


class ManualQuoteRequest(BaseModel):
    query_ref: str = Field(..., min_length=2, max_length=255)
    supplier_name: str = Field(..., min_length=1, max_length=255)
    product_title: Optional[str] = Field(default=None, max_length=512)
    model_ref: Optional[str] = Field(default=None, max_length=128)
    line_order: Optional[int] = None
    match_type: str = Field(default="exact", pattern="^(exact|equivalent|unknown)$")
    price_raw: float = Field(..., gt=0)
    currency: str = Field(default="MAD", max_length=16)
    tax_basis: str = Field(default="HT", pattern="^(HT|TTC|UNKNOWN)$")
    availability: str = Field(default="in_stock", pattern="^(in_stock|on_order|out_of_stock|unknown)$")
    delivery_included: Optional[bool] = None
    source_url: Optional[str] = Field(default=None, max_length=1024)
    is_written_quote: bool = True
    notes: Optional[str] = Field(default=None, max_length=1000)


def _resolve_tenant_uuid(user: User) -> uuid.UUID:
    raw = getattr(user, "tenant_id", None)
    return raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw))


@router.get("/api/tenders/{portal_id}/price-evidence")
@router.get("/api/ao/{portal_id}/price-evidence")
async def get_offer_price_evidence(
    portal_id: int,
    line_order: Optional[int] = Query(None),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    tenant_id = _resolve_tenant_uuid(user)
    return await list_price_evidence(session, tenant_id=tenant_id, portal_id=portal_id, line_order=line_order)


@router.post("/api/tenders/{portal_id}/price-evidence/research")
@router.post("/api/ao/{portal_id}/price-evidence/research")
async def trigger_gemini_price_research(
    portal_id: int,
    payload: PriceResearchRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    tenant_id = _resolve_tenant_uuid(user)
    cfg = await load_ai_runtime_config(session)
    if not cfg.get("price_research_enabled") and not getattr(user, "is_platform_admin", False):
        raise HTTPException(
            status_code=403,
            detail="La recherche prix Google Search n'est pas encore activée dans la configuration IA.",
        )
    model = str(cfg.get("price_research_model") or "gemini-2.5-flash")
    fallback_model = str(cfg.get("fallback_model") or "gemini-2.5-flash-lite")
    try:
        return await run_and_store_price_research(
            session,
            tenant_id=tenant_id,
            portal_id=portal_id,
            query_ref=payload.query_ref,
            line_order=payload.line_order,
            model=model,
            fallback_model=fallback_model,
            created_by_email=getattr(user, "email", None),
        )
    except Exception as exc:
        err_txt = str(exc or "").strip() or type(exc).__name__
        err_low = err_txt.lower()
        logger.warning(
            f"[PriceEvidence] Research failed (portal_id={portal_id}, model={model}): {type(exc).__name__}: {err_txt}"
        )
        if "gemini_api_key" in err_low:
            raise HTTPException(
                status_code=503,
                detail="Clé API Gemini non configurée sur le serveur. Utilisez « + Ajouter devis » manuellement.",
            )
        if isinstance(exc, TimeoutError) or any(
            tok in err_low for tok in ("503", "429", "unavailable", "overloaded", "resource_exhausted", "délai dépassé", "timeout")
        ):
            raise HTTPException(
                status_code=503,
                detail="Service Google Search / Gemini momentanément saturé ou indisponible. Réessayez dans quelques secondes ou saisissez un devis manuel.",
            )
        raise HTTPException(status_code=502, detail=f"Erreur recherche prix : {err_txt[:240]}")


@router.post("/api/tenders/{portal_id}/price-evidence")
@router.post("/api/ao/{portal_id}/price-evidence")
async def add_manual_price_evidence(
    portal_id: int,
    payload: ManualQuoteRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    tenant_id = _resolve_tenant_uuid(user)
    norm_ht = normalize_price_ht(payload.price_raw, currency=payload.currency, tax_basis=payload.tax_basis)
    row = SupplierPriceEvidence(
        tenant_id=tenant_id,
        portal_id=portal_id,
        line_order=payload.line_order,
        query_ref=payload.query_ref,
        supplier_name=payload.supplier_name,
        product_title=payload.product_title,
        model_ref=payload.model_ref,
        match_type=payload.match_type,
        price_raw=payload.price_raw,
        currency=payload.currency.upper(),
        tax_basis=payload.tax_basis.upper(),
        price_ht_normalized=norm_ht,
        availability=payload.availability,
        delivery_included=payload.delivery_included,
        source_url=payload.source_url,
        source_domain=_extract_domain(payload.source_url),
        source_kind="supplier_quote" if payload.is_written_quote else "moroccan_retailer",
        verification_status="VERIFIED_QUOTE" if payload.is_written_quote else "USER_ENTERED",
        notes=payload.notes,
        checked_at=datetime.now(timezone.utc),
        created_by_email=getattr(user, "email", None),
    )
    session.add(row)
    await session.flush()
    try:
        from src.services.workspace_activity import record_workspace_event
        await record_workspace_event(
            session,
            tenant_id=tenant_id,
            portal_id=portal_id,
            event_type="quote_added",
            label=f"Devis ajouté ({payload.supplier_name or 'fournisseur'})",
            user_id=getattr(user, "id", None),
            user_email=getattr(user, "email", None),
            step_url=f"/dossier/{portal_id}/analyse",
            meta={"supplier": payload.supplier_name, "price_ht": float(norm_ht or 0)},
        )
    except Exception:
        pass
    return {"saved": True, "item": serialize_evidence(row)}


@router.patch("/api/tenders/{portal_id}/price-evidence/{evidence_id}/select")
@router.patch("/api/ao/{portal_id}/price-evidence/{evidence_id}/select")
async def select_price_evidence(
    portal_id: int,
    evidence_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    tenant_id = _resolve_tenant_uuid(user)
    row = (
        await session.execute(
            select(SupplierPriceEvidence).where(
                SupplierPriceEvidence.id == evidence_id,
                SupplierPriceEvidence.tenant_id == tenant_id,
                SupplierPriceEvidence.portal_id == portal_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Référence prix introuvable.")
    # Deselect siblings on the same line
    siblings = (
        await session.execute(
            select(SupplierPriceEvidence).where(
                SupplierPriceEvidence.tenant_id == tenant_id,
                SupplierPriceEvidence.portal_id == portal_id,
                SupplierPriceEvidence.line_order == row.line_order,
            )
        )
    ).scalars().all()
    for sib in siblings:
        sib.is_selected = sib.id == row.id
    await session.flush()
    try:
        from src.services.workspace_activity import record_workspace_event
        await record_workspace_event(
            session,
            tenant_id=tenant_id,
            portal_id=portal_id,
            event_type="quote_selected",
            label=f"Devis retenu ({row.supplier_name or 'fournisseur'})",
            user_id=getattr(user, "id", None),
            user_email=getattr(user, "email", None),
            step_url=f"/dossier/{portal_id}/analyse",
            meta={"supplier": row.supplier_name, "price_ht": float(row.price_ht_normalized or 0)},
            dedupe_seconds=30,
        )
    except Exception:
        pass
    return {"selected": True, "item": serialize_evidence(row)}


@router.delete("/api/tenders/{portal_id}/price-evidence/{evidence_id}")
@router.delete("/api/ao/{portal_id}/price-evidence/{evidence_id}")
async def delete_price_evidence(
    portal_id: int,
    evidence_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    tenant_id = _resolve_tenant_uuid(user)
    row = (
        await session.execute(
            select(SupplierPriceEvidence).where(
                SupplierPriceEvidence.id == evidence_id,
                SupplierPriceEvidence.tenant_id == tenant_id,
                SupplierPriceEvidence.portal_id == portal_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Référence prix introuvable.")
    await session.delete(row)
    await session.flush()
    return {"deleted": True, "id": str(evidence_id)}
