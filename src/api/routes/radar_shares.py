"""Tokenized read-only sharing & A4 PDF export for Company (Competitor) and Public Buyer 360° Dashboards."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user
from src.database.session import get_db_session
from src.engine.buyer_radar import BuyerRadar
from src.engine.competitor_radar import CompetitorRadar
from src.engine.pdf_radar import build_radar_entity_pdf_bytes

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Radar Read-Only Sharing & PDF"])
templates = Jinja2Templates(directory="src/api/templates")

_SHARES_PATH = Path("data/radar_shares.json")
_SHARES_LOCK = threading.Lock()


def _shares_path(tenant_id: Optional[object] = None) -> Path:
    from src.core.tenant_context import tenant_scoped_path
    return tenant_scoped_path(_SHARES_PATH, tenant_id)


def _load_shares(tenant_id: Optional[object] = None) -> Dict[str, Dict[str, Any]]:
    path = _shares_path(tenant_id)
    with _SHARES_LOCK:
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}


def _save_shares(data: Dict[str, Dict[str, Any]], tenant_id: Optional[object] = None) -> None:
    path = _shares_path(tenant_id)
    with _SHARES_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)


def _find_share_across_tenants(token: str) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Finds a public radar share token across default and per-tenant share files."""
    store = _load_shares(None)
    if token in store:
        return store[token], None
    tenants_root = _SHARES_PATH.parent / "tenants"
    if tenants_root.exists():
        for tenant_dir in tenants_root.iterdir():
            cand = tenant_dir / _SHARES_PATH.name
            if not cand.is_file():
                continue
            try:
                raw = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and token in raw:
                    return raw[token], tenant_dir.name
            except Exception:
                continue
    return None, None


def _hash_pin(token: str, pin: str) -> str:
    return hashlib.sha256(f"{token}:{pin.strip()}".encode("utf-8")).hexdigest()


def _pin_cookie_name(token: str) -> str:
    return f"bergag_rsp_{token[:12]}"


def _is_pin_unlocked(request: Request, rec: Dict[str, Any]) -> bool:
    pin_hash = rec.get("pin_hash")
    if not pin_hash:
        return True
    cookie_val = request.cookies.get(_pin_cookie_name(rec["token"]), "")
    return bool(cookie_val and secrets.compare_digest(cookie_val, pin_hash[:32]))


def _validate_record_state(rec: Optional[Dict[str, Any]]) -> str:
    if not rec:
        return "not_found"
    if rec.get("revoked_at"):
        return "revoked"
    exp_str = rec.get("expires_at")
    if not exp_str:
        return "expired"
    try:
        exp = datetime.fromisoformat(exp_str)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= datetime.now(timezone.utc):
            return "expired"
    except Exception:
        return "expired"
    return "ok"


def _serialize_meta(rec: Dict[str, Any], base_url: str = "") -> Dict[str, Any]:
    state = _validate_record_state(rec)
    share_path = f"/share/radar/{rec['token']}"
    return {
        "token": rec["token"],
        "entity_type": rec["entity_type"],
        "entity_name": rec["entity_name"],
        "source_type": rec.get("source_type") or "all",
        "year": rec.get("year"),
        "label": rec.get("label") or "",
        "has_pin": bool(rec.get("pin_hash")),
        "expires_at": rec.get("expires_at"),
        "revoked_at": rec.get("revoked_at"),
        "view_count": int(rec.get("view_count") or 0),
        "last_viewed_at": rec.get("last_viewed_at"),
        "created_at": rec.get("created_at"),
        "status": state,
        "is_active": state == "ok",
        "share_path": share_path,
        "share_url": f"{base_url.rstrip('/')}{share_path}" if base_url else share_path,
    }


async def _fetch_entity_profile(
    *,
    entity_type: str,
    entity_name: str,
    year: Optional[int],
    session: AsyncSession,
    source_type: str = "all",
) -> Dict[str, Any]:
    et = (entity_type or "").strip().lower()
    st = (source_type or "all").strip().lower()
    if et == "buyer":
        yr_arg = 0 if not year else int(year)
        data = await BuyerRadar(session).get_buyer_dossier(
            buyer_name=entity_name,
            year=yr_arg,
            source_type=st,
        )
        if not data.get("found"):
            raise HTTPException(status_code=404, detail=f"Acheteur '{entity_name}' introuvable.")
        return data
    if et == "company":
        yr_arg = int(year) if year and int(year) > 0 else None
        data = await CompetitorRadar(session).get_competitor_profile(
            winner_name=entity_name,
            year=yr_arg,
            source_type=st,
        )
        if not data.get("found"):
            raise HTTPException(status_code=404, detail=f"Société '{entity_name}' introuvable.")
        return data
    raise HTTPException(status_code=400, detail="entity_type must be 'company' or 'buyer'")


class CreateRadarShareRequest(BaseModel):
    entity_type: str = Field(..., pattern="^(company|buyer)$")
    entity_name: str = Field(..., min_length=1, max_length=300)
    source_type: str = Field(default="all", pattern="^(bdc|ao|all)$")
    year: Optional[int] = Field(default=None)
    label: Optional[str] = Field(default=None, max_length=120)
    expires_hours: int = Field(default=168, ge=1, le=720)
    pin: Optional[str] = Field(default=None, max_length=12)


class UnlockRadarShareRequest(BaseModel):
    pin: str = Field(..., min_length=1, max_length=12)


@router.get("/api/analytics/export-pdf")
async def export_radar_entity_pdf(
    entity_type: str = Query(..., pattern="^(company|buyer)$"),
    name: str = Query(..., min_length=1, max_length=300),
    year: Optional[int] = Query(None),
    source_type: str = Query("all", pattern="^(bdc|ao|all)$"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
):
    profile = await _fetch_entity_profile(
        entity_type=entity_type,
        entity_name=name,
        year=year,
        session=session,
        source_type=source_type,
    )
    pdf_bytes = build_radar_entity_pdf_bytes(
        entity_type=entity_type,
        entity_name=name,
        profile_data=profile,
        year=year,
    )
    safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", name).strip("_")[:48] or "fiche"
    prefix = "Acheteur" if entity_type == "buyer" else "Concurrent"
    filename = f"Bergag_{prefix}_{safe_slug}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/api/analytics/shares", status_code=201)
async def create_radar_share_link(
    payload: CreateRadarShareRequest,
    request: Request,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    if user.role == "viewer":
        raise HTTPException(status_code=403, detail="Permissions insuffisantes pour créer un lien de partage.")
    token = secrets.token_urlsafe(24)
    now_utc = datetime.now(timezone.utc)
    expires_at = now_utc + timedelta(hours=int(payload.expires_hours))
    pin_clean = (payload.pin or "").strip()

    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    rec = {
        "token": token,
        "tenant_id": str(tid),
        "entity_type": payload.entity_type,
        "entity_name": payload.entity_name.strip(),
        "source_type": payload.source_type,
        "year": payload.year,
        "label": (payload.label or "").strip() or None,
        "pin_hash": _hash_pin(token, pin_clean) if pin_clean else None,
        "created_by_email": user.email,
        "created_at": now_utc.isoformat(),
        "expires_at": expires_at.isoformat(),
        "revoked_at": None,
        "view_count": 0,
        "last_viewed_at": None,
    }
    store = _load_shares(tid)
    store[token] = rec
    _save_shares(store, tid)
    return _serialize_meta(rec, base_url=str(request.base_url))


@router.get("/api/analytics/shares")
async def list_radar_share_links(
    entity_type: str = Query(..., pattern="^(company|buyer)$"),
    entity_name: str = Query(..., min_length=1, max_length=300),
    request: Request = None,
    user: User = Depends(get_current_user),
) -> List[Dict[str, Any]]:
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    store = _load_shares(tid)
    target_name = entity_name.strip().lower()
    base_url = str(request.base_url) if request else ""
    items = [
        _serialize_meta(rec, base_url=base_url)
        for rec in store.values()
        if rec.get("entity_type") == entity_type
        and str(rec.get("entity_name") or "").strip().lower() == target_name
        and (
            user.role == "admin"
            or str(rec.get("created_by_email") or "").strip().lower() == user.email.strip().lower()
        )
    ]
    items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return items[:25]


@router.delete("/api/analytics/shares/{token}")
async def revoke_radar_share_link(
    token: str,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    if user.role == "viewer":
        raise HTTPException(status_code=403, detail="Permissions insuffisantes.")
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    store = _load_shares(tid)
    rec = store.get(token)
    if not rec:
        raise HTTPException(status_code=404, detail="Lien de partage introuvable.")
    if user.role != "admin" and str(rec.get("created_by_email") or "").strip().lower() != user.email.strip().lower():
        raise HTTPException(status_code=403, detail="Vous ne pouvez révoquer que vos propres liens de partage.")
    rec["revoked_at"] = datetime.now(timezone.utc).isoformat()
    store[token] = rec
    _save_shares(store, tid)
    return {"revoked": True, "token": token}


@router.get("/share/radar/{token}", response_class=HTMLResponse)
async def render_radar_share_page(
    token: str,
    request: Request,
):
    rec, _owner_tid = _find_share_across_tenants(token)
    state = _validate_record_state(rec)
    pin_required = bool(state == "ok" and rec and not _is_pin_unlocked(request, rec))
    return templates.TemplateResponse(
        request,
        "pages/radar_share_view.html",
        {
            "token": token,
            "share_state": state,
            "pin_required": pin_required,
            "entity_type": rec.get("entity_type") if rec else "",
            "entity_name": rec.get("entity_name") if rec else "",
        },
    )


@router.post("/api/share/radar/{token}/unlock")
async def unlock_radar_share(
    token: str,
    payload: UnlockRadarShareRequest,
    response: Response,
) -> Dict[str, Any]:
    rec, _owner_tid = _find_share_across_tenants(token)
    state = _validate_record_state(rec)
    if state != "ok" or not rec:
        raise HTTPException(status_code=410 if state in ("revoked", "expired") else 404, detail="Lien expiré ou invalide.")
    if not rec.get("pin_hash"):
        return {"unlocked": True}
    candidate = _hash_pin(token, payload.pin)
    if not secrets.compare_digest(candidate, rec["pin_hash"]):
        raise HTTPException(status_code=403, detail="Code PIN incorrect.")
    response.set_cookie(
        key=_pin_cookie_name(token),
        value=rec["pin_hash"][:32],
        max_age=86400,
        httponly=True,
        samesite="lax",
    )
    return {"unlocked": True}


@router.get("/api/share/radar/{token}/data")
async def get_radar_share_data(
    token: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    rec, owner_tid = _find_share_across_tenants(token)
    state = _validate_record_state(rec)
    if state != "ok" or not rec:
        raise HTTPException(status_code=410 if state in ("revoked", "expired") else 404, detail="Lien de partage invalide ou expiré.")
    if not _is_pin_unlocked(request, rec):
        raise HTTPException(status_code=401, detail="Code PIN requis.")

    rec["view_count"] = int(rec.get("view_count") or 0) + 1
    rec["last_viewed_at"] = datetime.now(timezone.utc).isoformat()
    store = _load_shares(owner_tid)
    store[token] = rec
    _save_shares(store, owner_tid)

    profile = await _fetch_entity_profile(
        entity_type=rec["entity_type"],
        entity_name=rec["entity_name"],
        year=rec.get("year"),
        session=session,
        source_type=rec.get("source_type") or "all",
    )
    return {
        "share": _serialize_meta(rec),
        "profile": profile,
        "pdf_url": f"/api/share/radar/{token}/export-pdf",
    }


@router.get("/api/share/radar/{token}/export-pdf")
async def export_radar_share_pdf(
    token: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    rec, _owner_tid = _find_share_across_tenants(token)
    state = _validate_record_state(rec)
    if state != "ok" or not rec:
        raise HTTPException(status_code=410 if state in ("revoked", "expired") else 404, detail="Lien de partage invalide ou expiré.")
    if not _is_pin_unlocked(request, rec):
        raise HTTPException(status_code=401, detail="Code PIN requis.")

    profile = await _fetch_entity_profile(
        entity_type=rec["entity_type"],
        entity_name=rec["entity_name"],
        year=rec.get("year"),
        session=session,
        source_type=rec.get("source_type") or "all",
    )
    pdf_bytes = build_radar_entity_pdf_bytes(
        entity_type=rec["entity_type"],
        entity_name=rec["entity_name"],
        profile_data=profile,
        year=rec.get("year"),
    )
    safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", rec["entity_name"]).strip("_")[:48] or "fiche"
    prefix = "Acheteur" if rec["entity_type"] == "buyer" else "Concurrent"
    filename = f"Bergag_{prefix}_{safe_slug}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
