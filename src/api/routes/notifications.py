import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.auth import User, get_current_user, user_can_access_profile
from src.database.session import get_db_session
from src.engine.notification_engine import NotificationEngine
from src.engine.notification_rules import (
    ensure_user_notification_defaults,
    match_user_rules_for_tender,
    preview_rule_matches,
)
from src.models.notification import (
    EntityWatch,
    Notification,
    NotificationPreference,
    NotificationRule,
)
from src.models.tender import AoDetail, Tender
from src.profiles.loader import DEFAULT_SECTOR_ICONS, load_all_profiles, resolve_profile_slug

router = APIRouter(prefix="/api/notifications", tags=["Notification Center"])


def _normalize_action_url(
    raw_url: Optional[str],
    portal_id: Optional[int],
    source_type: Optional[str],
) -> Optional[str]:
    """Converts legacy `/?tender=<id>` popup URLs to dedicated `/avis/<id>` or `/ao/<id>` pages."""
    src = (source_type or "bdc").strip().lower()
    m = re.search(r"[?&]tender=(\d+)", raw_url or "")
    pid = int(m.group(1)) if m else portal_id
    if m or (not raw_url and pid is not None):
        return f"/ao/{pid}" if src == "ao" else f"/avis/{pid}"
    return raw_url


def _serialize_notification(n: Notification) -> Dict[str, Any]:
    raw_payload = dict(n.payload or {})
    if isinstance(raw_payload.get("items"), list):
        norm_items = []
        for sub in raw_payload["items"]:
            if isinstance(sub, dict):
                sub_copy = dict(sub)
                sub_copy["action_url"] = _normalize_action_url(
                    sub_copy.get("action_url"),
                    sub_copy.get("portal_id"),
                    sub_copy.get("source_type") or n.source_type,
                )
                norm_items.append(sub_copy)
            else:
                norm_items.append(sub)
        raw_payload["items"] = norm_items

    return {
        "id": str(n.id),
        "priority": n.priority,
        "category": n.category,
        "event_type": n.event_type,
        "grouped_count": n.grouped_count,
        "portal_id": n.portal_id,
        "source_type": n.source_type,
        "sector": n.sector,
        "title": n.title,
        "body": n.body,
        "payload": raw_payload,
        "action_url": _normalize_action_url(n.action_url, n.portal_id, n.source_type),
        "is_read": n.is_read,
        "read_at": n.read_at.isoformat() if n.read_at else None,
        "created_at": n.created_at.isoformat() if n.created_at else None,
        "updated_at": n.updated_at.isoformat() if n.updated_at else None,
    }


def _serialize_rule(r: NotificationRule) -> Dict[str, Any]:
    return {
        "id": str(r.id),
        "name": r.name,
        "tier": r.tier,
        "profile_ids": list(r.profile_ids or []),
        "source_types": list(r.source_types or ["bdc", "ao"]),
        "min_score_bdc": float(r.min_score_bdc),
        "min_score_ao": float(r.min_score_ao),
        "regions": list(r.regions or []),
        "min_estimation_mad": float(r.min_estimation_mad) if r.min_estimation_mad is not None else None,
        "max_estimation_mad": float(r.max_estimation_mad) if r.max_estimation_mad is not None else None,
        "min_hours_to_deadline": int(r.min_hours_to_deadline),
        "include_keywords": list(r.include_keywords or []),
        "exclude_keywords": list(r.exclude_keywords or []),
        "channels": list(r.channels or ["in_app"]),
        "grouping_mode": r.grouping_mode,
        "is_active": bool(r.is_active),
    }


def _serialize_pref(p: NotificationPreference) -> Dict[str, Any]:
    return {
        "user_email": p.user_email,
        "timezone": p.timezone,
        "quiet_hours_enabled": p.quiet_hours_enabled,
        "quiet_start": p.quiet_start,
        "quiet_end": p.quiet_end,
        "p0_bypass_quiet_hours": p.p0_bypass_quiet_hours,
        "digest_enabled": p.digest_enabled,
        "digest_hour": p.digest_hour,
        "email_instant_enabled": p.email_instant_enabled,
        "pwa_push_enabled": p.pwa_push_enabled,
        "webhook_url": p.webhook_url,
        "last_seen_at": p.last_seen_at.isoformat() if p.last_seen_at else None,
    }


def _serialize_watch(w: EntityWatch) -> Dict[str, Any]:
    return {
        "id": str(w.id),
        "entity_type": w.entity_type,
        "entity_key": w.entity_key,
        "entity_label": w.entity_label or w.entity_key,
        "watch_reason": w.watch_reason,
        "muted": bool(w.muted),
        "created_at": w.created_at.isoformat() if w.created_at else None,
    }


def _validate_user_sectors(user: User, profile_ids: List[str]) -> List[str]:
    cleaned = [str(p).strip().lower() for p in profile_ids if str(p).strip()]
    if not cleaned:
        raise HTTPException(status_code=400, detail="Sélectionnez au moins un secteur.")
    for pid in cleaned:
        if not user_can_access_profile(user, pid):
            raise HTTPException(status_code=403, detail=f"Accès refusé au secteur '{pid}'.")
    return cleaned


class PreferencesUpdateRequest(BaseModel):
    timezone: str = Field(default="Africa/Casablanca", max_length=64)
    quiet_hours_enabled: bool = True
    quiet_start: str = Field(default="20:00", pattern=r"^\d{2}:\d{2}$")
    quiet_end: str = Field(default="07:30", pattern=r"^\d{2}:\d{2}$")
    p0_bypass_quiet_hours: bool = True
    digest_enabled: bool = True
    digest_hour: int = Field(default=8, ge=0, le=23)
    email_instant_enabled: bool = True
    pwa_push_enabled: bool = True
    webhook_url: Optional[str] = Field(default=None, max_length=1000)


class RulePayload(BaseModel):
    name: str = Field(..., min_length=2, max_length=128)
    tier: Literal["core", "adjacent", "radar"] = "core"
    profile_ids: List[str] = Field(default_factory=list)
    source_types: List[Literal["bdc", "ao"]] = Field(default_factory=lambda: ["bdc", "ao"])
    min_score_bdc: float = Field(default=75.0, ge=0.0, le=100.0)
    min_score_ao: float = Field(default=65.0, ge=0.0, le=100.0)
    regions: List[str] = Field(default_factory=list)
    min_estimation_mad: Optional[float] = Field(default=None, ge=0.0)
    max_estimation_mad: Optional[float] = Field(default=None, ge=0.0)
    min_hours_to_deadline: int = Field(default=24, ge=0, le=720)
    include_keywords: List[str] = Field(default_factory=list)
    exclude_keywords: List[str] = Field(default_factory=list)
    channels: List[Literal["in_app", "pwa_push", "email_instant", "email_digest", "webhook"]] = Field(
        default_factory=lambda: ["in_app", "pwa_push", "email_digest"]
    )
    grouping_mode: Literal["instant", "rollup", "digest"] = "rollup"
    is_active: bool = True

    @field_validator("source_types")
    @classmethod
    def _non_empty_sources(cls, v: List[str]) -> List[str]:
        return v or ["bdc", "ao"]


class WatchCreateRequest(BaseModel):
    entity_type: Literal["tender", "buyer", "competitor"]
    entity_key: str = Field(..., min_length=1, max_length=255)
    entity_label: Optional[str] = Field(default=None, max_length=255)


class WatchMuteRequest(BaseModel):
    muted: bool = True


class BridgeAlertItem(BaseModel):
    portal_id: int
    score: float = Field(default=70.0, ge=0.0, le=100.0)
    source_type: Optional[str] = None


class BridgeFeedAlertsRequest(BaseModel):
    profile_name: Optional[str] = None
    items: List[BridgeAlertItem] = Field(default_factory=list, max_length=30)


@router.get("")
async def list_notifications(
    tab: str = Query("all", description="all | unread | dossiers | matches | outcomes"),
    source_type: str = Query("all", description="all | bdc | ao"),
    sector: Optional[str] = Query(None),
    since: Optional[str] = Query(None, description="ISO timestamp filter for live PWA polling"),
    mark_seen: bool = Query(False),
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    clean_email = user.email.strip().lower()
    filters = [
        Notification.user_email == clean_email,
        Notification.archived_at.is_(None),
    ]

    if tab == "unread":
        filters.append(Notification.is_read.is_(False))
    elif tab == "dossiers":
        filters.append(Notification.category.in_(["dossier_outcome", "deadline"]))
    elif tab == "outcomes":
        filters.append(Notification.category == "dossier_outcome")
    elif tab == "matches":
        filters.append(Notification.category.in_(["new_match", "radar"]))

    if source_type in ("bdc", "ao"):
        filters.append(Notification.source_type == source_type)
    if sector and sector not in ("all", "*"):
        filters.append(Notification.sector == sector.strip().lower())
    if since:
        try:
            since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
            filters.append(Notification.updated_at >= since_dt)
        except ValueError:
            pass

    rows = list(
        (
            await session.execute(
                select(Notification)
                .where(and_(*filters))
                .order_by(desc(Notification.updated_at), desc(Notification.created_at))
                .offset(offset)
                .limit(limit)
            )
        ).scalars().all()
    )

    unread_count = int(
        (
            await session.execute(
                select(func.count(Notification.id)).where(
                    Notification.user_email == clean_email,
                    Notification.archived_at.is_(None),
                    Notification.is_read.is_(False),
                )
            )
        ).scalar()
        or 0
    )
    p0_unread_count = int(
        (
            await session.execute(
                select(func.count(Notification.id)).where(
                    Notification.user_email == clean_email,
                    Notification.archived_at.is_(None),
                    Notification.is_read.is_(False),
                    Notification.priority == "P0",
                )
            )
        ).scalar()
        or 0
    )

    pref = (
        await session.execute(
            select(NotificationPreference).where(NotificationPreference.user_email == clean_email)
        )
    ).scalar_one_or_none()
    last_seen_iso = pref.last_seen_at.isoformat() if (pref and pref.last_seen_at) else None

    if mark_seen and pref is not None:
        pref.last_seen_at = datetime.now(timezone.utc)
        await session.commit()

    return {
        "items": [_serialize_notification(r) for r in rows],
        "unread_count": unread_count,
        "p0_unread_count": p0_unread_count,
        "last_seen_at": last_seen_iso,
    }


@router.get("/unread-count")
async def get_unread_count(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    clean_email = user.email.strip().lower()
    unread_count = int(
        (
            await session.execute(
                select(func.count(Notification.id)).where(
                    Notification.user_email == clean_email,
                    Notification.archived_at.is_(None),
                    Notification.is_read.is_(False),
                )
            )
        ).scalar()
        or 0
    )
    p0_unread_count = int(
        (
            await session.execute(
                select(func.count(Notification.id)).where(
                    Notification.user_email == clean_email,
                    Notification.archived_at.is_(None),
                    Notification.is_read.is_(False),
                    Notification.priority == "P0",
                )
            )
        ).scalar()
        or 0
    )
    latest_p0 = None
    if p0_unread_count > 0:
        p0_row = (
            await session.execute(
                select(Notification)
                .where(
                    Notification.user_email == clean_email,
                    Notification.archived_at.is_(None),
                    Notification.is_read.is_(False),
                    Notification.priority == "P0",
                )
                .order_by(desc(Notification.updated_at), desc(Notification.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        if p0_row is not None:
            latest_p0 = _serialize_notification(p0_row)
    return {
        "unread_count": unread_count,
        "p0_unread_count": p0_unread_count,
        "latest_p0": latest_p0,
    }


@router.post("/{notification_id}/read")
async def mark_notification_read(
    notification_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        nid = uuid.UUID(notification_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant notification invalide.")
    row = (
        await session.execute(
            select(Notification).where(
                Notification.id == nid,
                Notification.user_email == user.email.strip().lower(),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Notification introuvable.")
    row.is_read = True
    row.read_at = datetime.now(timezone.utc)
    await session.commit()
    return {"success": True, "id": str(row.id), "is_read": True}


@router.post("/read-all")
async def mark_all_notifications_read(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    clean_email = user.email.strip().lower()
    now = datetime.now(timezone.utc)
    await session.execute(
        update(Notification)
        .where(
            Notification.user_email == clean_email,
            Notification.is_read.is_(False),
        )
        .values(is_read=True, read_at=now)
    )
    pref = (
        await session.execute(
            select(NotificationPreference).where(NotificationPreference.user_email == clean_email)
        )
    ).scalar_one_or_none()
    if pref is not None:
        pref.last_seen_at = now
    await session.commit()
    return {"success": True}


@router.post("/clear-all")
async def clear_all_notifications(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """
    Cleans the notification list (archives all visible notifications & marks them read)
    and advances last_seen_at so only genuinely NEW Avis/AO and followed dossier
    outcomes appear next time. Dedupe keys are preserved so cleared items never return.
    """
    clean_email = user.email.strip().lower()
    now = datetime.now(timezone.utc)
    await session.execute(
        update(Notification)
        .where(
            Notification.user_email == clean_email,
            Notification.archived_at.is_(None),
        )
        .values(is_read=True, read_at=now, archived_at=now)
    )
    pref = (
        await session.execute(
            select(NotificationPreference).where(NotificationPreference.user_email == clean_email)
        )
    ).scalar_one_or_none()
    if pref is None:
        pref = NotificationPreference(id=uuid.uuid4(), user_email=clean_email, last_seen_at=now)
        session.add(pref)
    else:
        pref.last_seen_at = now
    await session.commit()
    return {"success": True, "cleared_at": now.isoformat()}


@router.post("/{notification_id}/archive")
async def archive_notification(
    notification_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        nid = uuid.UUID(notification_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant notification invalide.")
    row = (
        await session.execute(
            select(Notification).where(
                Notification.id == nid,
                Notification.user_email == user.email.strip().lower(),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Notification introuvable.")
    now = datetime.now(timezone.utc)
    row.archived_at = now
    row.is_read = True
    row.read_at = row.read_at or now
    await session.commit()
    return {"success": True, "id": str(row.id)}


@router.get("/preferences")
async def get_notification_preferences(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    clean_email = user.email.strip().lower()
    await ensure_user_notification_defaults(
        session,
        user_email=clean_email,
        default_profile=user.default_profile,
        allowed_profiles=user.allowed_profiles,
    )
    pref = (
        await session.execute(
            select(NotificationPreference).where(NotificationPreference.user_email == clean_email)
        )
    ).scalar_one_or_none()
    return _serialize_pref(pref)


@router.put("/preferences")
async def update_notification_preferences(
    req: PreferencesUpdateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    clean_email = user.email.strip().lower()
    pref = (
        await session.execute(
            select(NotificationPreference).where(NotificationPreference.user_email == clean_email)
        )
    ).scalar_one_or_none()
    if pref is None:
        pref = NotificationPreference(id=uuid.uuid4(), user_email=clean_email)
        session.add(pref)

    pref.timezone = req.timezone
    pref.quiet_hours_enabled = req.quiet_hours_enabled
    pref.quiet_start = req.quiet_start
    pref.quiet_end = req.quiet_end
    pref.p0_bypass_quiet_hours = req.p0_bypass_quiet_hours
    pref.digest_enabled = req.digest_enabled
    pref.digest_hour = req.digest_hour
    pref.email_instant_enabled = req.email_instant_enabled
    pref.pwa_push_enabled = req.pwa_push_enabled
    pref.webhook_url = (req.webhook_url or "").strip() or None
    await session.commit()
    return {"success": True, "preferences": _serialize_pref(pref)}


@router.get("/rules")
async def list_notification_rules(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    clean_email = user.email.strip().lower()
    await ensure_user_notification_defaults(
        session,
        user_email=clean_email,
        default_profile=user.default_profile,
        allowed_profiles=user.allowed_profiles,
    )
    rules = (
        await session.execute(
            select(NotificationRule)
            .where(NotificationRule.user_email == clean_email)
            .order_by(NotificationRule.tier, NotificationRule.created_at)
        )
    ).scalars().all()

    allowed_sectors = []
    for p in load_all_profiles():
        if p.profile_id and user_can_access_profile(user, p.profile_id):
            allowed_sectors.append(
                {
                    "id": p.profile_id,
                    "name": p.profile_name,
                    "icon": p.icon or DEFAULT_SECTOR_ICONS.get(p.profile_id, "🏷️"),
                }
            )

    return {
        "rules": [_serialize_rule(r) for r in rules],
        "allowed_sectors": allowed_sectors,
    }


@router.post("/rules")
async def create_notification_rule(
    req: RulePayload,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    sectors = _validate_user_sectors(user, req.profile_ids)
    rule = NotificationRule(
        id=uuid.uuid4(),
        user_email=user.email.strip().lower(),
        name=req.name.strip(),
        tier=req.tier,
        profile_ids=sectors,
        source_types=list(req.source_types),
        min_score_bdc=Decimal(f"{req.min_score_bdc:.2f}"),
        min_score_ao=Decimal(f"{req.min_score_ao:.2f}"),
        regions=[r.strip() for r in req.regions if r.strip()],
        min_estimation_mad=Decimal(f"{req.min_estimation_mad:.2f}") if req.min_estimation_mad is not None else None,
        max_estimation_mad=Decimal(f"{req.max_estimation_mad:.2f}") if req.max_estimation_mad is not None else None,
        min_hours_to_deadline=req.min_hours_to_deadline,
        include_keywords=[k.strip() for k in req.include_keywords if k.strip()],
        exclude_keywords=[k.strip() for k in req.exclude_keywords if k.strip()],
        channels=list(req.channels) or ["in_app"],
        grouping_mode=req.grouping_mode,
        is_active=req.is_active,
    )
    session.add(rule)
    await session.commit()
    return {"success": True, "rule": _serialize_rule(rule)}


@router.put("/rules/{rule_id}")
async def update_notification_rule(
    rule_id: str,
    req: RulePayload,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        rid = uuid.UUID(rule_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant règle invalide.")
    rule = (
        await session.execute(
            select(NotificationRule).where(
                NotificationRule.id == rid,
                NotificationRule.user_email == user.email.strip().lower(),
            )
        )
    ).scalar_one_or_none()
    if rule is None:
        raise HTTPException(status_code=404, detail="Règle introuvable.")

    sectors = _validate_user_sectors(user, req.profile_ids)
    rule.name = req.name.strip()
    rule.tier = req.tier
    rule.profile_ids = sectors
    rule.source_types = list(req.source_types)
    rule.min_score_bdc = Decimal(f"{req.min_score_bdc:.2f}")
    rule.min_score_ao = Decimal(f"{req.min_score_ao:.2f}")
    rule.regions = [r.strip() for r in req.regions if r.strip()]
    rule.min_estimation_mad = Decimal(f"{req.min_estimation_mad:.2f}") if req.min_estimation_mad is not None else None
    rule.max_estimation_mad = Decimal(f"{req.max_estimation_mad:.2f}") if req.max_estimation_mad is not None else None
    rule.min_hours_to_deadline = req.min_hours_to_deadline
    rule.include_keywords = [k.strip() for k in req.include_keywords if k.strip()]
    rule.exclude_keywords = [k.strip() for k in req.exclude_keywords if k.strip()]
    rule.channels = list(req.channels) or ["in_app"]
    rule.grouping_mode = req.grouping_mode
    rule.is_active = req.is_active
    await session.commit()
    return {"success": True, "rule": _serialize_rule(rule)}


@router.delete("/rules/{rule_id}")
async def delete_notification_rule(
    rule_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        rid = uuid.UUID(rule_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant règle invalide.")
    rule = (
        await session.execute(
            select(NotificationRule).where(
                NotificationRule.id == rid,
                NotificationRule.user_email == user.email.strip().lower(),
            )
        )
    ).scalar_one_or_none()
    if rule is None:
        raise HTTPException(status_code=404, detail="Règle introuvable.")
    await session.delete(rule)
    await session.commit()
    return {"success": True}


@router.post("/rules/preview")
async def preview_notification_rule(
    req: RulePayload,
    days: int = Query(7, ge=1, le=30),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    sectors = _validate_user_sectors(user, req.profile_ids)
    rule_dict = req.model_dump()
    rule_dict["profile_ids"] = sectors
    rule_dict["is_active"] = True
    allowed = ["*"] if user.role == "admin" else list(user.allowed_profiles or [])
    return await preview_rule_matches(
        session,
        rule_data=rule_dict,
        allowed_profiles=allowed,
        days=days,
    )


@router.get("/watches")
async def list_entity_watches(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    rows = (
        await session.execute(
            select(EntityWatch)
            .where(EntityWatch.user_email == user.email.strip().lower())
            .order_by(desc(EntityWatch.created_at))
        )
    ).scalars().all()
    return {"watches": [_serialize_watch(w) for w in rows]}


@router.post("/watches/toggle")
async def toggle_entity_watch(
    req: WatchCreateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    clean_email = user.email.strip().lower()
    clean_key = req.entity_key.strip()
    existing = (
        await session.execute(
            select(EntityWatch).where(
                EntityWatch.user_email == clean_email,
                EntityWatch.entity_type == req.entity_type,
                EntityWatch.entity_key == clean_key,
            )
        )
    ).scalar_one_or_none()

    if existing is not None:
        if existing.muted:
            existing.muted = False
            await session.commit()
            return {"following": True, "watch": _serialize_watch(existing)}
        await session.delete(existing)
        await session.commit()
        return {"following": False, "watch": None}

    watch = EntityWatch(
        id=uuid.uuid4(),
        user_email=clean_email,
        entity_type=req.entity_type,
        entity_key=clean_key,
        entity_label=(req.entity_label or clean_key)[:255],
        watch_reason="manual",
        muted=False,
    )
    session.add(watch)
    await session.commit()
    return {"following": True, "watch": _serialize_watch(watch)}


@router.patch("/watches/{watch_id}/mute")
async def mute_entity_watch(
    watch_id: str,
    req: WatchMuteRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        wid = uuid.UUID(watch_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant suivi invalide.")
    watch = (
        await session.execute(
            select(EntityWatch).where(
                EntityWatch.id == wid,
                EntityWatch.user_email == user.email.strip().lower(),
            )
        )
    ).scalar_one_or_none()
    if watch is None:
        raise HTTPException(status_code=404, detail="Suivi introuvable.")
    watch.muted = req.muted
    await session.commit()
    return {"success": True, "watch": _serialize_watch(watch)}


@router.post("/mute-tender/{portal_id}")
async def mute_tender_notifications(
    portal_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Facebook-style inline 'Couper les alertes sur ce dossier' shortcut."""
    clean_email = user.email.strip().lower()
    watch = (
        await session.execute(
            select(EntityWatch).where(
                EntityWatch.user_email == clean_email,
                EntityWatch.entity_type == "tender",
                EntityWatch.entity_key == str(portal_id),
            )
        )
    ).scalar_one_or_none()
    if watch is None:
        watch = EntityWatch(
            id=uuid.uuid4(),
            user_email=clean_email,
            entity_type="tender",
            entity_key=str(portal_id),
            entity_label=f"Consultation #{portal_id}",
            watch_reason="manual",
            muted=True,
        )
        session.add(watch)
    else:
        watch.muted = True
    await session.commit()
    return {"success": True, "portal_id": portal_id, "muted": True}


@router.delete("/watches/{watch_id}")
async def delete_entity_watch(
    watch_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    try:
        wid = uuid.UUID(watch_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant suivi invalide.")
    watch = (
        await session.execute(
            select(EntityWatch).where(
                EntityWatch.id == wid,
                EntityWatch.user_email == user.email.strip().lower(),
            )
        )
    ).scalar_one_or_none()
    if watch is None:
        raise HTTPException(status_code=404, detail="Suivi introuvable.")
    await session.delete(watch)
    await session.commit()
    return {"success": True}


async def _bridge_items_to_bell(
    session: AsyncSession,
    *,
    user: User,
    profile_name: Optional[str],
    items: List[Dict[str, Any]],
) -> int:
    """Persists unseen >=70% feed alerts into the user's Bell Notification Center idempotently."""
    clean_email = user.email.strip().lower()
    if not clean_email or not items:
        return 0

    chosen_profile = resolve_profile_slug(profile_name) or resolve_profile_slug(user.default_profile) or "special_ai_hybrid"
    if not user_can_access_profile(user, chosen_profile):
        allowed = [resolve_profile_slug(p) for p in (user.allowed_profiles or []) if p and p != "*"]
        chosen_profile = allowed[0] if allowed else (resolve_profile_slug(user.default_profile) or "special_ai_hybrid")

    score_by_pid: Dict[int, float] = {}
    for it in items[:20]:
        try:
            pid = int(it["portal_id"])
            score_by_pid[pid] = max(score_by_pid.get(pid, 0.0), float(it.get("score") or 70.0))
        except (KeyError, TypeError, ValueError):
            continue
    if not score_by_pid:
        return 0

    await ensure_user_notification_defaults(
        session,
        user_email=clean_email,
        default_profile=chosen_profile,
        allowed_profiles=user.allowed_profiles,
    )
    rules = list(
        (
            await session.execute(
                select(NotificationRule).where(
                    NotificationRule.user_email == clean_email,
                    NotificationRule.is_active.is_(True),
                )
            )
        ).scalars().all()
    )
    if not rules:
        return 0

    pids = list(score_by_pid.keys())
    candidate_keys = [f"new_match:{pid}:{chosen_profile}" for pid in pids]
    existing_keys = set(
        (
            await session.execute(
                select(Notification.dedupe_key).where(
                    Notification.user_email == clean_email,
                    Notification.dedupe_key.in_(candidate_keys),
                )
            )
        ).scalars().all()
    )
    muted_pids = set(
        (
            await session.execute(
                select(EntityWatch.entity_key).where(
                    EntityWatch.user_email == clean_email,
                    EntityWatch.entity_type == "tender",
                    EntityWatch.entity_key.in_([str(p) for p in pids]),
                    EntityWatch.muted.is_(True),
                )
            )
        ).scalars().all()
    )

    pending_pids = [
        pid
        for pid in pids
        if f"new_match:{pid}:{chosen_profile}" not in existing_keys and str(pid) not in muted_pids
    ]
    if not pending_pids:
        return 0

    now = datetime.now(timezone.utc)
    rows = (
        await session.execute(
            select(Tender, AoDetail)
            .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
            .options(selectinload(Tender.buyer))
            .where(Tender.portal_id.in_(pending_pids), Tender.status == "active")
        )
    ).all()

    sector_labels = {
        p.profile_id: f"{p.icon or DEFAULT_SECTOR_ICONS.get(p.profile_id or '', '🏷️')} {p.profile_name}"
        for p in load_all_profiles()
        if p.profile_id
    }
    sec_label = sector_labels.get(chosen_profile, chosen_profile)
    hour_bucket = now.strftime("%Y-%m-%d-%H")
    emitted = 0

    for tender, ao in rows:
        pid = int(tender.portal_id)
        if tender.deadline_at is not None:
            dl_cmp = tender.deadline_at if tender.deadline_at.tzinfo else tender.deadline_at.replace(tzinfo=timezone.utc)
            if dl_cmp <= now:
                continue
        src = (getattr(tender, "source_type", "bdc") or "bdc").lower()
        buyer_name = tender.buyer.official_name if tender.buyer else ""
        est_mad = float(ao.estimation_mad) if ao and ao.estimation_mad is not None else None
        score_val = round(score_by_pid.get(pid, 70.0), 1)
        t_data = {
            "portal_id": pid,
            "source_type": src,
            "reference": tender.reference,
            "title": tender.title,
            "buyer_name": buyer_name,
            "execution_location": tender.execution_location or "",
            "deadline_at": tender.deadline_at,
            "estimation_mad": est_mad,
        }
        mr = match_user_rules_for_tender(
            rules,
            t_data,
            score=score_val,
            profile_id=chosen_profile,
            now_utc=now,
        )
        if mr is None:
            continue

        dl_str = tender.deadline_at.strftime("%d/%m %H:%M") if tender.deadline_at else "—"
        est_txt = f" · {round(est_mad):,} MAD".replace(",", " ") if est_mad else ""
        action_url = f"/ao/{pid}" if src == "ao" else f"/avis/{pid}"
        notif = await NotificationEngine.emit_notification(
            session,
            user_email=clean_email,
            priority=mr.priority,
            category="new_match",
            event_type="NEW_MATCH_SNIPER" if mr.priority == "P1" else "NEW_MATCH_ROLLUP",
            dedupe_key=f"new_match:{pid}:{chosen_profile}",
            group_key=f"new_match:{chosen_profile}:{hour_bucket}" if mr.priority == "P2" else None,
            title=(tender.title or f"{src.upper()} {tender.reference}")[:85],
            body=f"{src.upper()} {tender.reference} · {buyer_name[:38]} · Lim. {dl_str}{est_txt}",
            portal_id=pid,
            source_type=src,
            sector=chosen_profile,
            payload={
                "portal_id": pid,
                "reference": tender.reference,
                "tender_title": tender.title,
                "buyer_name": buyer_name,
                "score": score_val,
                "sector": chosen_profile,
                "sector_label": sec_label,
                "rule_name": mr.rule_name,
                "deadline_at": dl_str,
                "estimation_mad": est_mad,
            },
            action_url=action_url,
            channels=mr.channels,
            now_utc=now,
        )
        if notif is not None:
            emitted += 1

    if emitted > 0:
        await session.commit()
    return emitted


@router.post("/bridge-alerts")
async def bridge_feed_alerts_to_notifications(
    req: BridgeFeedAlertsRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Bridges unseen >=70% feed popup alerts into persisted Bell Notification Center rows."""
    raw_items = [it.model_dump() for it in req.items]
    emitted = await _bridge_items_to_bell(
        session,
        user=user,
        profile_name=req.profile_name,
        items=raw_items,
    )
    return {"success": True, "emitted": emitted}


@router.post("/sync-now")
async def sync_notifications_now(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Checks ONLY genuinely new Avis/AO and new awards/cancellations on followed dossiers."""
    from datetime import timedelta
    from src.engine.notification_watcher import (
        check_deadline_countdowns,
        evaluate_new_matches_for_users,
        watch_tracked_dossiers,
    )

    clean_email = user.email.strip().lower()
    pref = (
        await session.execute(
            select(NotificationPreference).where(NotificationPreference.user_email == clean_email)
        )
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    since_dt = None
    if pref and pref.last_seen_at:
        last_dt = pref.last_seen_at if pref.last_seen_at.tzinfo else pref.last_seen_at.replace(tzinfo=timezone.utc)
        # Never look back further than 24h after a user cleared/checked notifications
        since_dt = max(last_dt, now - timedelta(hours=24))

    dossiers = await watch_tracked_dossiers(session)
    deadlines = await check_deadline_countdowns(session)
    matches = await evaluate_new_matches_for_users(session, hours_lookback=24, since_utc=since_dt)

    # Also bridge unseen >=70% live feed alerts if DB ProfileMatch hasn't caught up yet
    bridged = 0
    if int(matches.get("emitted", 0)) == 0:
        try:
            from src.api.routes.feed import get_high_score_alerts

            feed_res = await get_high_score_alerts(
                response=Response(),
                profile_name=user.default_profile or "special_ai_hybrid",
                min_score=70.0,
                limit=15,
                session=session,
                user=user,
            )
            feed_items = feed_res.get("items") or []
            if feed_items:
                bridged = await _bridge_items_to_bell(
                    session,
                    user=user,
                    profile_name=feed_res.get("profile_used"),
                    items=feed_items,
                )
                if bridged > 0:
                    matches["emitted"] = int(matches.get("emitted", 0)) + bridged
        except Exception:
            pass

    return {"success": True, "dossiers": dossiers, "deadlines": deadlines, "matches": matches}
