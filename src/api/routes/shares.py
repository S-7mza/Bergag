import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.auth import User, get_current_user, user_can_access_profile
from src.api.og_preview import render_og_meta_tags
from src.database.session import get_db_session
from src.models.share import TenderShareLink
from src.models.tender import AoDetail, Tender

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Read-Only Sharing"])
templates = Jinja2Templates(directory="src/api/templates")


def _hash_pin(token: str, pin: str) -> str:
    return hashlib.sha256(f"{token}:{pin.strip()}".encode("utf-8")).hexdigest()


def _pin_cookie_name(token: str) -> str:
    return f"bergag_sp_{token[:12]}"


def _is_pin_unlocked(request: Request, link: TenderShareLink) -> bool:
    if not link.pin_hash:
        return True
    cookie_val = request.cookies.get(_pin_cookie_name(link.token), "")
    return bool(cookie_val and secrets.compare_digest(cookie_val, link.pin_hash[:32]))


def _validate_share_link_active(link: Optional[TenderShareLink]) -> str:
    if link is None:
        return "not_found"
    if link.revoked_at is not None:
        return "revoked"
    now_utc = datetime.now(timezone.utc)
    exp = link.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp <= now_utc:
        return "expired"
    return "ok"


def _find_cached_zip(portal_id: int, source_type: str) -> Optional[Path]:
    candidates = [
        Path(f"data/attachments_cache/tender_{portal_id}.zip"),
        Path(f"data/attachments_cache/ao_{portal_id}.zip"),
        Path(f"data/ao_dce/ao_{portal_id}.zip"),
    ]
    for p in candidates:
        if p.exists() and p.is_file() and p.stat().st_size > 0:
            return p
    return None


class CreateShareRequest(BaseModel):
    profile_name: str = Field(default="special_ai_hybrid", max_length=64)
    label: Optional[str] = Field(default=None, max_length=120)
    expires_hours: int = Field(default=168, ge=1, le=720)
    include_analysis: bool = True
    include_documents: bool = True
    include_zip_download: bool = False
    pin: Optional[str] = Field(default=None, max_length=12)


class UnlockShareRequest(BaseModel):
    pin: str = Field(..., min_length=1, max_length=12)


def _serialize_share_meta(link: TenderShareLink, base_url: str = "") -> Dict[str, Any]:
    state = _validate_share_link_active(link)
    share_path = f"/share/{link.token}"
    return {
        "id": str(link.id),
        "token": link.token,
        "portal_id": link.portal_id,
        "source_type": link.source_type,
        "profile_name": link.profile_name,
        "label": link.label or "",
        "include_analysis": bool(link.include_analysis),
        "include_documents": bool(link.include_documents),
        "include_zip_download": bool(link.include_zip_download),
        "has_pin": bool(link.pin_hash),
        "expires_at": link.expires_at.isoformat() if link.expires_at else None,
        "revoked_at": link.revoked_at.isoformat() if link.revoked_at else None,
        "view_count": int(link.view_count or 0),
        "last_viewed_at": link.last_viewed_at.isoformat() if link.last_viewed_at else None,
        "created_at": link.created_at.isoformat() if link.created_at else None,
        "status": state,
        "is_active": state == "ok",
        "share_path": share_path,
        "share_url": f"{base_url.rstrip('/')}{share_path}" if base_url else share_path,
    }


@router.post("/api/tenders/{portal_id}/shares", status_code=201)
async def create_tender_share_link(
    portal_id: int,
    payload: CreateShareRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    if user.role == "viewer":
        raise HTTPException(status_code=403, detail="Permissions insuffisantes pour créer un lien de partage.")
    if payload.profile_name and not user_can_access_profile(user, payload.profile_name):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{payload.profile_name}'.")

    t_res = await session.execute(select(Tender).where(Tender.portal_id == portal_id))
    tender = t_res.scalar_one_or_none()
    if not tender:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    token = secrets.token_urlsafe(24)
    pin_clean = (payload.pin or "").strip()
    pin_hash = _hash_pin(token, pin_clean) if pin_clean else None
    expires_at = datetime.now(timezone.utc) + timedelta(hours=int(payload.expires_hours))

    from src.core.tenant_context import parse_tenant_uuid

    link_tid = parse_tenant_uuid(user.tenant_id)
    link = TenderShareLink(
        tenant_id=link_tid,
        token=token,
        portal_id=portal_id,
        source_type=getattr(tender, "source_type", "bdc") or "bdc",
        profile_name=payload.profile_name or "special_ai_hybrid",
        created_by_email=user.email,
        label=(payload.label or "").strip() or None,
        include_analysis=bool(payload.include_analysis),
        include_documents=bool(payload.include_documents),
        include_zip_download=bool(payload.include_zip_download),
        pin_hash=pin_hash,
        expires_at=expires_at,
    )
    session.add(link)
    await session.commit()
    await session.refresh(link)

    base_url = str(request.base_url).rstrip("/")
    return _serialize_share_meta(link, base_url=base_url)


@router.get("/api/tenders/{portal_id}/shares")
async def list_tender_share_links(
    portal_id: int,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    if user.role == "viewer":
        raise HTTPException(status_code=403, detail="Accès restreint.")

    from src.core.tenant_context import parse_tenant_uuid

    caller_tid = parse_tenant_uuid(user.tenant_id)
    stmt = (
        select(TenderShareLink)
        .where(
            TenderShareLink.tenant_id == caller_tid,
            TenderShareLink.portal_id == portal_id,
        )
        .order_by(TenderShareLink.created_at.desc())
        .limit(20)
    )
    if user.role != "admin":
        stmt = stmt.where(TenderShareLink.created_by_email == user.email)
    res = await session.execute(stmt)
    links = res.scalars().all()
    base_url = str(request.base_url).rstrip("/")
    return {
        "portal_id": portal_id,
        "shares": [_serialize_share_meta(lk, base_url=base_url) for lk in links],
    }


@router.delete("/api/shares/{token}")
async def revoke_tender_share_link(
    token: str,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    if user.role == "viewer":
        raise HTTPException(status_code=403, detail="Permissions insuffisantes.")

    from src.core.tenant_context import parse_tenant_uuid

    caller_tid = parse_tenant_uuid(user.tenant_id)
    res = await session.execute(
        select(TenderShareLink).where(
            TenderShareLink.token == token,
            TenderShareLink.tenant_id == caller_tid,
        )
    )
    link = res.scalar_one_or_none()
    if not link:
        raise HTTPException(status_code=404, detail="Lien de partage introuvable.")
    if user.role != "admin" and (link.created_by_email or "").strip().lower() != user.email.strip().lower():
        raise HTTPException(status_code=403, detail="Vous ne pouvez révoquer que vos propres liens de partage.")

    link.revoked_at = datetime.now(timezone.utc)
    await session.commit()
    return {"success": True, "token": token, "revoked": True}


async def _lookup_share_link(session: AsyncSession, token: str) -> Optional[TenderShareLink]:
    """Looks up a public share link token cleanly even when PostgreSQL RLS is active."""
    from src.database.session import system_db_session

    stmt = select(TenderShareLink).where(TenderShareLink.token == token)
    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    if dialect == "postgresql":
        async with system_db_session() as sys_sess:
            return (await sys_sess.execute(stmt)).scalar_one_or_none()
    return (await session.execute(stmt)).scalar_one_or_none()


@router.get("/share/{token}", response_class=HTMLResponse)
async def serve_shared_tender_page(
    token: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    link = await _lookup_share_link(session, token)
    state = _validate_share_link_active(link)

    base_url = str(request.base_url).rstrip("/")
    page_url = f"{base_url}/share/{token}"
    tender_info = None
    if link and state == "ok":
        t_res = await session.execute(
            select(Tender).options(selectinload(Tender.buyer)).where(Tender.portal_id == link.portal_id)
        )
        t = t_res.scalar_one_or_none()
        if t:
            tender_info = {
                "portal_id": t.portal_id,
                "source_type": getattr(t, "source_type", "bdc") or "bdc",
                "reference": t.reference,
                "title": t.title,
                "buyer_name": t.buyer.official_name if t.buyer else "Organisme Public",
                "deadline_at": t.deadline_at.strftime("%d/%m/%Y %H:%M") if t.deadline_at else "",
                "execution_location": t.execution_location or "Maroc",
            }

    og_tags = render_og_meta_tags(base_url, tender_info=tender_info, page_url=page_url)
    return templates.TemplateResponse(
        request,
        "pages/share_view.html",
        {
            "token": token,
            "share_state": state,
            "pin_required": bool(link and state == "ok" and not _is_pin_unlocked(request, link)),
            "label": link.label if link else "",
            "expires_at": link.expires_at.isoformat() if (link and link.expires_at) else "",
            "og_tags": og_tags,
        },
    )


@router.post("/api/share/{token}/unlock")
async def unlock_shared_tender(
    token: str,
    payload: UnlockShareRequest,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    link = await _lookup_share_link(session, token)
    state = _validate_share_link_active(link)
    if state != "ok" or link is None:
        raise HTTPException(status_code=404, detail="Lien expiré ou révoqué.")

    if not link.pin_hash:
        return {"unlocked": True}

    candidate = _hash_pin(token, payload.pin)
    if not secrets.compare_digest(candidate, link.pin_hash):
        raise HTTPException(status_code=403, detail="Code PIN incorrect.")

    response.set_cookie(
        key=_pin_cookie_name(token),
        value=link.pin_hash[:32],
        httponly=True,
        samesite="lax",
        max_age=86400 * 7,
    )
    return {"unlocked": True}


@router.get("/api/share/{token}/data")
async def get_shared_tender_data(
    token: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    from src.core.tenant_context import use_tenant_context
    from src.database.session import system_db_session

    link = await _lookup_share_link(session, token)
    state = _validate_share_link_active(link)
    if state != "ok" or link is None:
        raise HTTPException(status_code=404, detail=f"Lien indisponible ({state}).")

    if not _is_pin_unlocked(request, link):
        raise HTTPException(status_code=401, detail="Code PIN requis pour accéder à ce dossier.")

    t_stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == link.portal_id)
    )
    t = (await session.execute(t_stmt)).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail="Consultation introuvable.")

    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    if dialect == "postgresql":
        async with system_db_session() as sys_sess:
            lk_db = (await sys_sess.execute(select(TenderShareLink).where(TenderShareLink.token == token))).scalar_one_or_none()
            if lk_db is not None:
                lk_db.view_count = int(lk_db.view_count or 0) + 1
                lk_db.last_viewed_at = datetime.now(timezone.utc)
    else:
        link.view_count = int(link.view_count or 0) + 1
        link.last_viewed_at = datetime.now(timezone.utc)
        await session.commit()

    src_type = getattr(t, "source_type", "bdc") or "bdc"
    ao_info: Optional[Dict[str, Any]] = None
    if src_type == "ao":
        aod = (await session.execute(select(AoDetail).where(AoDetail.tender_id == t.portal_id))).scalar_one_or_none()
        if aod:
            ao_info = {
                "ref_consultation": aod.ref_consultation,
                "procedure_type": aod.procedure_type,
                "attribution_mode": aod.attribution_mode,
                "estimation_mad": float(aod.estimation_mad) if aod.estimation_mad is not None else None,
                "caution_provisoire_mad": float(aod.caution_provisoire_mad) if aod.caution_provisoire_mad is not None else None,
                "lots": aod.lots or [],
                "visite_obligatoire": bool(aod.visite_obligatoire),
                "visite_date": aod.visite_date,
                "references_requises": aod.references_requises or [],
                "portal_detail_url": aod.portal_detail_url,
            }

    tender_payload: Dict[str, Any] = {
        "portal_id": t.portal_id,
        "source_type": src_type,
        "reference": t.reference,
        "title": t.title,
        "buyer_name": t.buyer.official_name if t.buyer else "Organisme Public",
        "execution_location": t.execution_location or "Maroc (National)",
        "main_category": t.main_category,
        "prestation_type": t.prestation_type,
        "published_at": t.published_at.isoformat() if t.published_at else "",
        "deadline_at": t.deadline_at.isoformat() if t.deadline_at else "",
        "status": t.status,
        "ao_detail": ao_info,
        "line_items": [
            {
                "item_order": li.item_order,
                "designation": li.designation,
                "technical_specs": li.technical_specs,
                "unit": li.unit or "U",
                "quantity": float(li.quantity) if li.quantity is not None else 1.0,
                "tva_rate": float(li.tva_rate or 20.0),
            }
            for li in sorted(t.line_items or [], key=lambda x: x.item_order or 0)
        ],
    }

    analysis_payload: Optional[Dict[str, Any]] = None
    if link.include_analysis:
        from src.api.routes.ao_brief import build_ao_ai_prompt, build_bdc_ai_prompt, load_ao_brief
        from src.engine.ai_matching_agent import ai_matching_agent
        from src.engine.antigravity_study import antigravity_study_manager
        from src.engine.scoring_cascade import ScoringCascadeEngine
        from src.profiles.loader import load_profile

        owner_tid = getattr(link, "tenant_id", None)
        with use_tenant_context(owner_tid):
            ai_diag = ai_matching_agent.get_cached_diagnosis(t.portal_id, profile_id=link.profile_name)
            ag_study = antigravity_study_manager.get_study(t.portal_id)
            brief = load_ao_brief(t.portal_id, tenant_id=owner_tid)

            match_score = None
            decision_verdict = None
            llm_reasoning = None
            red_flags: List[str] = []
            try:
                prof = load_profile(link.profile_name, tenant_id=owner_tid)
                cascade = await ScoringCascadeEngine().evaluate_tender(tender_payload, prof)
                match_score = cascade.overall_score
                decision_verdict = cascade.decision_recommendation
                llm_reasoning = cascade.llm_reasoning
                red_flags = cascade.red_flags or []
            except Exception:
                if ag_study:
                    match_score = ag_study.opportunity_score
                    decision_verdict = ag_study.verdict

            prompt_text = ""
            try:
                from src.api.routes.ao_brief import extract_dce_texts_for_prompt
                docs_for_prompt = extract_dce_texts_for_prompt(t.portal_id, source_type=src_type) if link.include_documents else []
                if src_type == "ao":
                    prompt_text = build_ao_ai_prompt(tender_payload, ao_info or {}, docs_for_prompt, brief=brief)
                else:
                    prompt_text = build_bdc_ai_prompt(tender_payload, docs_for_prompt, brief=brief)
            except Exception:
                prompt_text = ""

        analysis_payload = {
            "profile_name": link.profile_name,
            "match_score": match_score,
            "decision_verdict": decision_verdict,
            "llm_reasoning": llm_reasoning,
            "red_flags": red_flags,
            "ai_matching": ai_diag.model_dump() if hasattr(ai_diag, "model_dump") else ai_diag,
            "antigravity_study": ag_study.model_dump() if ag_study else None,
            "ao_brief": brief,
            "expert_prompt": prompt_text,
        }

    documents_payload: List[Dict[str, Any]] = []
    if link.include_documents:
        try:
            from src.api.routes.ao_brief import extract_dce_texts_for_prompt
            documents_payload = extract_dce_texts_for_prompt(t.portal_id, source_type=src_type, max_total_chars=80000)
        except Exception:
            documents_payload = []

    zip_path = _find_cached_zip(t.portal_id, src_type) if link.include_zip_download else None

    return {
        "share": _serialize_share_meta(link),
        "tender": tender_payload,
        "analysis": analysis_payload,
        "documents": documents_payload,
        "zip_download_url": f"/api/share/{token}/attachment/download" if zip_path else None,
    }


@router.get("/api/share/{token}/attachment/download")
async def download_shared_attachment(
    token: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    link = await _lookup_share_link(session, token)
    state = _validate_share_link_active(link)
    if state != "ok" or link is None:
        raise HTTPException(status_code=404, detail="Lien expiré ou révoqué.")
    if not link.include_zip_download:
        raise HTTPException(status_code=403, detail="Le téléchargement des pièces jointes n'est pas autorisé sur ce lien.")
    if not _is_pin_unlocked(request, link):
        raise HTTPException(status_code=401, detail="Code PIN requis.")

    zip_path = _find_cached_zip(link.portal_id, link.source_type)
    if not zip_path:
        raise HTTPException(status_code=404, detail="Archive .ZIP non disponible.")

    return FileResponse(
        path=str(zip_path),
        media_type="application/zip",
        filename=f"{link.source_type}_{link.portal_id}_dossier.zip",
    )
