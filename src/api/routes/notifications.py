import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional, Tuple
from zoneinfo import ZoneInfo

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
_MOROCCO_TZ = ZoneInfo("Africa/Casablanca")


def _format_published_at(raw_val: Any) -> Optional[str]:
    if not raw_val:
        return None
    if isinstance(raw_val, datetime):
        dt = raw_val if raw_val.tzinfo else raw_val.replace(tzinfo=timezone.utc)
        return dt.astimezone(_MOROCCO_TZ).strftime("%d/%m/%Y %H:%M")
    txt = str(raw_val).strip()
    if not txt:
        return None
    if re.match(r"^\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}$", txt):
        return txt
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_MOROCCO_TZ).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return txt


def _normalize_action_url(
    raw_url: Optional[str],
    portal_id: Optional[int],
    source_type: Optional[str],
    event_type: Optional[str] = None,
) -> Optional[str]:
    """Ensures tender notifications link directly to `/avis/<id>` or `/ao/<id>` instead of popups or generic radar links."""
    src = (source_type or "bdc").strip().lower()
    m = re.search(r"[?&]tender=(\d+)", raw_url or "")
    pid = int(m.group(1)) if m else portal_id
    if pid is not None:
        inferred_src = "ao" if (src == "ao" or pid >= 10_000_000_000) else "bdc"
        is_legacy_award_link = (raw_url or "").startswith("/radar?competitor=") or event_type in (
            "DOSSIER_AWARDED_COMPETITOR",
            "DOSSIER_AWARDED_SELF",
        )
        if m or not raw_url or is_legacy_award_link:
            return f"/ao/{pid}" if inferred_src == "ao" else f"/avis/{pid}"
    return raw_url


def _serialize_notification(
    n: Notification,
    *,
    live_scores: Optional[Dict[Tuple[int, str], float]] = None,
    live_published_at: Optional[Dict[int, str]] = None,
    default_sector: str = "special_ai_hybrid",
) -> Dict[str, Any]:
    raw_payload = dict(n.payload or {})
    row_sector = resolve_profile_slug(n.sector or raw_payload.get("sector")) or default_sector
    if live_scores and n.portal_id is not None and (n.category == "new_match" or "score" in raw_payload):
        live_top = live_scores.get((int(n.portal_id), row_sector))
        if live_top is not None:
            raw_payload["score"] = live_top
    if n.portal_id is not None and not raw_payload.get("published_at") and live_published_at:
        live_pub = live_published_at.get(int(n.portal_id))
        if live_pub:
            raw_payload["published_at"] = live_pub
    if raw_payload.get("published_at"):
        raw_payload["published_at"] = _format_published_at(raw_payload.get("published_at"))

    grouped_count = n.grouped_count
    title_out = n.title
    body_out = n.body

    if isinstance(raw_payload.get("items"), list):
        norm_items = []
        seen_sub_pids = set()
        seen_sub_fallback = set()
        for sub in raw_payload["items"]:
            if isinstance(sub, dict):
                sub_copy = dict(sub)
                sub_pid = sub_copy.get("portal_id")
                if sub_pid is not None:
                    try:
                        pid_key = int(sub_pid)
                        if pid_key in seen_sub_pids:
                            continue
                        seen_sub_pids.add(pid_key)
                    except (TypeError, ValueError):
                        pass
                else:
                    fb_key = (
                        sub_copy.get("dedupe_key")
                        or f"{sub_copy.get('reference') or ''}|{sub_copy.get('title') or ''}"
                    )
                    if fb_key in seen_sub_fallback:
                        continue
                    seen_sub_fallback.add(fb_key)
                if live_scores and sub_pid is not None:
                    live_sub = live_scores.get((int(sub_pid), row_sector))
                    if live_sub is not None:
                        sub_copy["score"] = live_sub
                if sub_pid is not None and not sub_copy.get("published_at") and live_published_at:
                    live_sub_pub = live_published_at.get(int(sub_pid))
                    if live_sub_pub:
                        sub_copy["published_at"] = live_sub_pub
                if sub_copy.get("published_at"):
                    sub_copy["published_at"] = _format_published_at(sub_copy.get("published_at"))
                sub_copy["action_url"] = _normalize_action_url(
                    sub_copy.get("action_url"),
                    sub_pid,
                    sub_copy.get("source_type") or n.source_type,
                )
                norm_items.append(sub_copy)
            else:
                norm_items.append(sub)
        if len(norm_items) != len(raw_payload["items"]) and len(norm_items) > 0:
            grouped_count = len(norm_items)
            if isinstance(title_out, str) and re.match(r"^\d+\s+nouvelles offres\b", title_out):
                title_out = re.sub(r"^\d+", str(grouped_count), title_out, count=1)
            preview_refs = [
                (x.get("title") or x.get("reference") or f"#{x.get('portal_id')}")[:32]
                for x in norm_items[:2]
                if isinstance(x, dict)
            ]
            if preview_refs:
                more_cnt = len(norm_items) - len(preview_refs)
                body_out = " · ".join(preview_refs) + (f" (+{more_cnt} autres)" if more_cnt > 0 else "")
        raw_payload["items"] = norm_items

    return {
        "id": str(n.id),
        "priority": n.priority,
        "category": n.category,
        "event_type": n.event_type,
        "grouped_count": grouped_count,
        "portal_id": n.portal_id,
        "source_type": n.source_type,
        "sector": n.sector,
        "title": title_out,
        "body": body_out,
        "payload": raw_payload,
        "action_url": _normalize_action_url(
            n.action_url,
            n.portal_id,
            n.source_type,
            event_type=n.event_type,
        ),
        "is_read": n.is_read,
        "read_at": n.read_at.isoformat() if n.read_at else None,
        "created_at": n.created_at.isoformat() if n.created_at else None,
        "updated_at": n.updated_at.isoformat() if n.updated_at else None,
    }


def _tender_to_scoring_dict(t: Tender) -> Dict[str, Any]:
    return {
        "portal_id": int(t.portal_id),
        "source_type": (getattr(t, "source_type", "bdc") or "bdc").lower(),
        "reference": t.reference,
        "title": t.title,
        "buyer_name": t.buyer.official_name if t.buyer else "Acheteur Inconnu",
        "execution_location": t.execution_location or "",
        "main_category": t.main_category,
        "prestation_type": t.prestation_type,
        "published_at": t.published_at.isoformat() if t.published_at else "",
        "deadline_at": t.deadline_at.isoformat() if t.deadline_at else "",
        "status": t.status,
        "line_items": [
            {
                "item_order": getattr(li, "item_order", 1),
                "designation": getattr(li, "designation", ""),
                "technical_specs": getattr(li, "technical_specs", ""),
                "unit": getattr(li, "unit", "U"),
                "quantity": float(li.quantity) if getattr(li, "quantity", None) is not None else 1.0,
                "tva_rate": float(getattr(li, "tva_rate", 20.0) or 20.0),
            }
            for li in (getattr(t, "line_items", None) or [])
        ],
    }


async def _resolve_live_match_scores(
    session: AsyncSession,
    *,
    rows: List[Notification],
    default_sector: str,
    out_published_at: Optional[Dict[int, str]] = None,
    tenant_id: Optional[object] = None,
) -> Dict[Tuple[int, str], float]:
    """Resolves live ScoringCascade `match_score` values so Bell badges never show stale AI/XYZ numbers."""
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.tenant import DEFAULT_TENANT_ID

    eff_tid = parse_tenant_uuid(tenant_id)
    tid_str = str(eff_tid)
    needed: Dict[Tuple[int, str], str] = {}
    for n in rows:
        payload = n.payload or {}
        if n.category != "new_match" and "score" not in payload:
            continue
        sec = resolve_profile_slug(n.sector or payload.get("sector")) or default_sector
        src = (n.source_type or "bdc").lower()
        if n.portal_id is not None:
            needed[(int(n.portal_id), sec)] = src
        for sub in (payload.get("items") or []):
            if isinstance(sub, dict) and sub.get("portal_id") is not None:
                needed[(int(sub["portal_id"]), sec)] = (sub.get("source_type") or src).lower()

    if not needed:
        return {}

    resolved: Dict[Tuple[int, str], float] = {}

    # 1. Fast path: O(1) lookup from in-memory Feed score cache when already populated for this tenant
    try:
        from src.api.routes.feed import _FEED_SCORED_CACHE

        feed_lookup: Dict[Tuple[int, str], float] = {}
        target_secs = {sec for _, sec in needed.keys()}
        for sec in target_secs:
            for src_kind in ("bdc", "ao"):
                cached_entry = _FEED_SCORED_CACHE.get((tid_str, sec, src_kind))
                if not cached_entry and eff_tid == DEFAULT_TENANT_ID:
                    cached_entry = _FEED_SCORED_CACHE.get((sec, src_kind))
                if cached_entry and isinstance(cached_entry[1], list):
                    for it in cached_entry[1]:
                        pid_val = getattr(it, "portal_id", None)
                        sc_val = getattr(it, "match_score", None)
                        if pid_val is not None and sc_val is not None:
                            feed_lookup[(int(pid_val), sec)] = round(float(sc_val), 1)
                        if out_published_at is not None and pid_val is not None:
                            pub_val = _format_published_at(getattr(it, "published_at", None))
                            if pub_val:
                                out_published_at[int(pid_val)] = pub_val
        for pair in list(needed.keys()):
            if pair in feed_lookup:
                resolved[pair] = feed_lookup[pair]
    except Exception:
        pass

    missing_pairs = [p for p in needed.keys() if p not in resolved]
    if not missing_pairs:
        return resolved

    # 2. Fallback: evaluate authoritative ScoringCascadeEngine directly on DB Tender + line_items
    try:
        from src.engine.scoring_cascade import ScoringCascadeEngine
        from src.profiles.loader import load_profile

        missing_pids = sorted({pid for pid, _ in missing_pairs})
        tenders = (
            await session.execute(
                select(Tender)
                .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                .where(Tender.portal_id.in_(missing_pids))
            )
        ).scalars().all()
        tenders_by_pid = {int(t.portal_id): t for t in tenders}
        if out_published_at is not None:
            for t in tenders:
                pub_str = _format_published_at(getattr(t, "published_at", None))
                if pub_str:
                    out_published_at[int(t.portal_id)] = pub_str
        if tenders_by_pid:
            engine = ScoringCascadeEngine()
            profiles_cache: Dict[str, Any] = {}
            for pid, sec in missing_pairs:
                t = tenders_by_pid.get(pid)
                if t is None:
                    continue
                if sec not in profiles_cache:
                    try:
                        profiles_cache[sec] = load_profile(sec, tenant_id=eff_tid)
                    except Exception:
                        profiles_cache[sec] = None
                prof_obj = profiles_cache[sec]
                if prof_obj is None:
                    continue
                try:
                    c_res = await engine.evaluate_tender(_tender_to_scoring_dict(t), prof_obj)
                    resolved[(pid, sec)] = round(float(c_res.overall_score or 0.0), 1)
                except Exception:
                    continue
    except Exception:
        pass

    return resolved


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
    notification_email: Optional[str] = Field(default=None, max_length=255)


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
    match_score: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    source_type: Optional[str] = None


class BridgeFeedAlertsRequest(BaseModel):
    profile_name: Optional[str] = None
    items: List[BridgeAlertItem] = Field(default_factory=list, max_length=30)


def _resolve_sector_filter(sector: Optional[str]) -> Optional[str]:
    """Normalizes an optional sector query filter; returns None for global ('all'/'*') views."""
    raw = (sector or "").strip()
    if not raw or raw.lower() in ("all", "tous", "all_sectors", "*"):
        return None
    return resolve_profile_slug(raw) or raw.lower()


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
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()
    clean_sector = _resolve_sector_filter(sector)
    filters = [
        Notification.tenant_id == tid,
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
    elif tab == "documents":
        filters.append(Notification.category == "compliance")

    if source_type in ("bdc", "ao"):
        filters.append(Notification.source_type == source_type)
    if clean_sector:
        filters.append(Notification.sector == clean_sector)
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

    unread_filters = [
        Notification.tenant_id == tid,
        Notification.user_email == clean_email,
        Notification.archived_at.is_(None),
        Notification.is_read.is_(False),
    ]
    if clean_sector:
        unread_filters.append(Notification.sector == clean_sector)

    unread_count = int(
        (
            await session.execute(
                select(func.count(Notification.id)).where(*unread_filters)
            )
        ).scalar()
        or 0
    )
    p0_unread_count = int(
        (
            await session.execute(
                select(func.count(Notification.id)).where(
                    *unread_filters,
                    Notification.priority == "P0",
                )
            )
        ).scalar()
        or 0
    )

    pref = (
        await session.execute(
            select(NotificationPreference).where(
                NotificationPreference.tenant_id == tid,
                NotificationPreference.user_email == clean_email,
            )
        )
    ).scalar_one_or_none()
    last_seen_iso = pref.last_seen_at.isoformat() if (pref and pref.last_seen_at) else None

    if mark_seen and pref is not None:
        pref.last_seen_at = datetime.now(timezone.utc)
        await session.commit()

    default_sec = clean_sector or resolve_profile_slug(user.default_profile) or "special_ai_hybrid"
    live_published_at: Dict[int, str] = {}
    live_scores = await _resolve_live_match_scores(
        session,
        rows=rows,
        default_sector=default_sec,
        out_published_at=live_published_at,
        tenant_id=tid,
    )

    return {
        "sector": clean_sector or "all",
        "items": [
            _serialize_notification(
                r,
                live_scores=live_scores,
                live_published_at=live_published_at,
                default_sector=default_sec,
            )
            for r in rows
        ],
        "unread_count": unread_count,
        "p0_unread_count": p0_unread_count,
        "last_seen_at": last_seen_iso,
    }


@router.get("/unread-count")
async def get_unread_count(
    sector: Optional[str] = Query(None),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()
    clean_sector = _resolve_sector_filter(sector)
    unread_filters = [
        Notification.tenant_id == tid,
        Notification.user_email == clean_email,
        Notification.archived_at.is_(None),
        Notification.is_read.is_(False),
    ]
    if clean_sector:
        unread_filters.append(Notification.sector == clean_sector)

    unread_count = int(
        (
            await session.execute(
                select(func.count(Notification.id)).where(*unread_filters)
            )
        ).scalar()
        or 0
    )
    p0_unread_count = int(
        (
            await session.execute(
                select(func.count(Notification.id)).where(
                    *unread_filters,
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
                    *unread_filters,
                    Notification.priority == "P0",
                )
                .order_by(desc(Notification.updated_at), desc(Notification.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        if p0_row is not None:
            latest_p0 = _serialize_notification(p0_row)
    return {
        "sector": clean_sector or "all",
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
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    try:
        nid = uuid.UUID(notification_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant notification invalide.")
    row = (
        await session.execute(
            select(Notification).where(
                Notification.id == nid,
                Notification.tenant_id == tid,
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
    sector: Optional[str] = Query(None),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()
    clean_sector = _resolve_sector_filter(sector)
    now = datetime.now(timezone.utc)
    where_clauses = [
        Notification.tenant_id == tid,
        Notification.user_email == clean_email,
        Notification.is_read.is_(False),
    ]
    if clean_sector:
        where_clauses.append(Notification.sector == clean_sector)
    await session.execute(
        update(Notification)
        .where(*where_clauses)
        .values(is_read=True, read_at=now)
    )
    if not clean_sector:
        pref = (
            await session.execute(
                select(NotificationPreference).where(
                    NotificationPreference.tenant_id == tid,
                    NotificationPreference.user_email == clean_email,
                )
            )
        ).scalar_one_or_none()
        if pref is not None:
            pref.last_seen_at = now
    await session.commit()
    return {"success": True, "sector": clean_sector or "all"}


@router.post("/clear-all")
async def clear_all_notifications(
    sector: Optional[str] = Query(None),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """
    Cleans the notification list (archives all visible notifications & marks them read)
    and advances last_seen_at so only genuinely NEW Avis/AO and followed dossier
    outcomes appear next time. Dedupe keys are preserved so cleared items never return.
    """
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()
    clean_sector = _resolve_sector_filter(sector)
    now = datetime.now(timezone.utc)
    where_clauses = [
        Notification.tenant_id == tid,
        Notification.user_email == clean_email,
        Notification.archived_at.is_(None),
    ]
    if clean_sector:
        where_clauses.append(Notification.sector == clean_sector)
    await session.execute(
        update(Notification)
        .where(*where_clauses)
        .values(is_read=True, read_at=now, archived_at=now)
    )
    if not clean_sector:
        pref = (
            await session.execute(
                select(NotificationPreference).where(
                    NotificationPreference.tenant_id == tid,
                    NotificationPreference.user_email == clean_email,
                )
            )
        ).scalar_one_or_none()
        if pref is None:
            pref = NotificationPreference(
                id=uuid.uuid4(),
                tenant_id=tid,
                user_email=clean_email,
                last_seen_at=now,
            )
            session.add(pref)
        else:
            pref.last_seen_at = now
    await session.commit()
    return {"success": True, "sector": clean_sector or "all", "cleared_at": now.isoformat()}


@router.post("/{notification_id}/archive")
async def archive_notification(
    notification_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    try:
        nid = uuid.UUID(notification_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant notification invalide.")
    row = (
        await session.execute(
            select(Notification).where(
                Notification.id == nid,
                Notification.tenant_id == tid,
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
    from src.api.auth import build_user_notification_fields, sync_user_notification_email_from_tenant
    from src.core.tenant_context import parse_tenant_uuid, use_tenant_context
    from src.engine.email_policy import load_company_email_policy, load_user_email_override
    from src.models.tenant import Tenant

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()
    with use_tenant_context(tid):
        await ensure_user_notification_defaults(
            session,
            user_email=clean_email,
            default_profile=user.default_profile,
            allowed_profiles=user.allowed_profiles,
        )
        pref = (
            await session.execute(
                select(NotificationPreference).where(
                    NotificationPreference.tenant_id == tid,
                    NotificationPreference.user_email == clean_email,
                )
            )
        ).scalar_one_or_none()
        explicit_notif = await sync_user_notification_email_from_tenant(session, tid, clean_email)
        tenant = (await session.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
    t_settings = dict(getattr(tenant, "settings", None) or {}) if tenant is not None else {}
    policy = load_company_email_policy(t_settings)
    user_ovr = load_user_email_override(t_settings, clean_email, pref=pref)
    notif_fields = build_user_notification_fields(clean_email, explicit_notif or user.notification_email)
    data = _serialize_pref(pref)
    data.update(notif_fields)
    data["inherit_company_policy"] = user_ovr.inherit_company_policy
    data["company_override_mode"] = policy.override_mode
    return data


@router.put("/preferences")
async def update_notification_preferences(
    req: PreferencesUpdateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    from src.api.auth import (
        build_user_notification_fields,
        is_valid_email_address,
        set_user_notification_email,
    )
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.tenant import Tenant

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()

    explicit_notif = None
    if req.notification_email is not None:
        raw_notif = req.notification_email.strip().lower()
        if raw_notif:
            if not is_valid_email_address(raw_notif):
                raise HTTPException(
                    status_code=422,
                    detail="Veuillez saisir une adresse e-mail valide pour les notifications (ex: contact@entreprise.ma).",
                )
            explicit_notif = raw_notif
            set_user_notification_email(clean_email, raw_notif)
            tenant = (await session.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
            if tenant is not None:
                t_settings = dict(tenant.settings or {})
                notif_map = dict(t_settings.get("notification_emails") or {})
                notif_map[clean_email] = raw_notif
                t_settings["notification_emails"] = notif_map
                tenant.settings = t_settings
                if user.role == "admin":
                    if not is_valid_email_address(getattr(tenant, "billing_email", None)):
                        tenant.billing_email = raw_notif
                    details = dict(tenant.company_details or {})
                    if not is_valid_email_address(details.get("email")):
                        details["email"] = raw_notif
                        tenant.company_details = details

    pref = (
        await session.execute(
            select(NotificationPreference).where(
                NotificationPreference.tenant_id == tid,
                NotificationPreference.user_email == clean_email,
            )
        )
    ).scalar_one_or_none()
    if pref is None:
        pref = NotificationPreference(id=uuid.uuid4(), tenant_id=tid, user_email=clean_email)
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

    tenant_sync = (await session.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
    if tenant_sync is not None:
        t_settings = dict(tenant_sync.settings or {})
        ovr_map = dict(t_settings.get("email_user_overrides") or {})
        cur_ovr = dict(ovr_map.get(clean_email) or {})
        cur_ovr.update({
            "digest_enabled": bool(req.digest_enabled),
            "digest_hour": int(req.digest_hour),
            "email_instant_enabled": bool(req.email_instant_enabled),
            "quiet_hours_enabled": bool(req.quiet_hours_enabled),
            "quiet_start": req.quiet_start,
            "quiet_end": req.quiet_end,
            "p0_bypass_quiet_hours": bool(req.p0_bypass_quiet_hours),
        })
        if explicit_notif:
            cur_ovr["target_email"] = explicit_notif
        ovr_map[clean_email] = cur_ovr
        t_settings["email_user_overrides"] = ovr_map
        tenant_sync.settings = t_settings

    await session.commit()
    notif_fields = build_user_notification_fields(clean_email, explicit_notif or user.notification_email)
    serialized = _serialize_pref(pref)
    serialized.update(notif_fields)
    return {"success": True, "preferences": serialized}


@router.get("/rules")
async def list_notification_rules(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    from src.core.tenant_context import parse_tenant_uuid, use_tenant_context

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()
    with use_tenant_context(tid):
        await ensure_user_notification_defaults(
            session,
            user_email=clean_email,
            default_profile=user.default_profile,
            allowed_profiles=user.allowed_profiles,
        )
        rules = (
            await session.execute(
                select(NotificationRule)
                .where(
                    NotificationRule.tenant_id == tid,
                    NotificationRule.user_email == clean_email,
                )
                .order_by(NotificationRule.tier, NotificationRule.created_at)
            )
        ).scalars().all()

        allowed_sectors = []
        for p in load_all_profiles(tenant_id=tid):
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
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    sectors = _validate_user_sectors(user, req.profile_ids)
    rule = NotificationRule(
        id=uuid.uuid4(),
        tenant_id=tid,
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
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    try:
        rid = uuid.UUID(rule_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant règle invalide.")
    rule = (
        await session.execute(
            select(NotificationRule).where(
                NotificationRule.id == rid,
                NotificationRule.tenant_id == tid,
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
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    try:
        rid = uuid.UUID(rule_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant règle invalide.")
    rule = (
        await session.execute(
            select(NotificationRule).where(
                NotificationRule.id == rid,
                NotificationRule.tenant_id == tid,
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
    from src.core.tenant_context import use_tenant_context

    sectors = _validate_user_sectors(user, req.profile_ids)
    rule_dict = req.model_dump()
    rule_dict["profile_ids"] = sectors
    rule_dict["is_active"] = True
    allowed = ["*"] if user.role == "admin" else list(user.allowed_profiles or [])
    with use_tenant_context(user.tenant_id):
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
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    rows = (
        await session.execute(
            select(EntityWatch)
            .where(
                EntityWatch.tenant_id == tid,
                EntityWatch.user_email == user.email.strip().lower(),
            )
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
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()
    clean_key = req.entity_key.strip()
    existing = (
        await session.execute(
            select(EntityWatch).where(
                EntityWatch.tenant_id == tid,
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
        tenant_id=tid,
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
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    try:
        wid = uuid.UUID(watch_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant suivi invalide.")
    watch = (
        await session.execute(
            select(EntityWatch).where(
                EntityWatch.id == wid,
                EntityWatch.tenant_id == tid,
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
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()
    watch = (
        await session.execute(
            select(EntityWatch).where(
                EntityWatch.tenant_id == tid,
                EntityWatch.user_email == clean_email,
                EntityWatch.entity_type == "tender",
                EntityWatch.entity_key == str(portal_id),
            )
        )
    ).scalar_one_or_none()
    if watch is None:
        watch = EntityWatch(
            id=uuid.uuid4(),
            tenant_id=tid,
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
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(user.tenant_id)
    try:
        wid = uuid.UUID(watch_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant suivi invalide.")
    watch = (
        await session.execute(
            select(EntityWatch).where(
                EntityWatch.id == wid,
                EntityWatch.tenant_id == tid,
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
    from src.core.tenant_context import parse_tenant_uuid, use_tenant_context

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()
    if not clean_email or not items:
        return 0

    chosen_profile = resolve_profile_slug(profile_name) or resolve_profile_slug(user.default_profile) or "special_ai_hybrid"
    if not user_can_access_profile(user, chosen_profile):
        allowed = [resolve_profile_slug(p) for p in (user.allowed_profiles or []) if p and p != "*"]
        chosen_profile = allowed[0] if allowed else (resolve_profile_slug(user.default_profile) or "special_ai_hybrid")

    score_by_pid: Dict[int, float] = {}
    match_score_by_pid: Dict[int, float] = {}
    for it in items[:20]:
        try:
            pid = int(it["portal_id"])
            score_by_pid[pid] = max(score_by_pid.get(pid, 0.0), float(it.get("score") or 70.0))
            if it.get("match_score") is not None:
                match_score_by_pid[pid] = round(float(it["match_score"]), 1)
        except (KeyError, TypeError, ValueError):
            continue
    if not score_by_pid:
        return 0

    with use_tenant_context(tid):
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
                        NotificationRule.tenant_id == tid,
                        NotificationRule.user_email == clean_email,
                        NotificationRule.is_active.is_(True),
                    )
                )
            ).scalars().all()
        )
        if not rules:
            return 0

        pids = list(score_by_pid.keys())
        existing_notifs = (
            await session.execute(
                select(Notification)
                .where(
                    Notification.tenant_id == tid,
                    Notification.user_email == clean_email,
                    Notification.category == "new_match",
                )
                .order_by(desc(Notification.created_at))
                .limit(500)
            )
        ).scalars().all()
        same_sector_notifs = [
            n_row
            for n_row in existing_notifs
            if not getattr(n_row, "sector", None)
            or (
                resolve_profile_slug(getattr(n_row, "sector", None))
                or str(getattr(n_row, "sector", "")).strip().lower()
            )
            == chosen_profile
        ]
        existing_keys, existing_pids = NotificationEngine.extract_notified_keys_and_pids(same_sector_notifs)
        muted_pids = set(
            (
                await session.execute(
                    select(EntityWatch.entity_key).where(
                        EntityWatch.tenant_id == tid,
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
            if f"new_match:{pid}:{chosen_profile}" not in existing_keys
            and pid not in existing_pids
            and str(pid) not in muted_pids
        ]
        if not pending_pids:
            return 0

        now = datetime.now(timezone.utc)
        rows = (
            await session.execute(
                select(Tender, AoDetail)
                .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
                .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                .where(Tender.portal_id.in_(pending_pids), Tender.status == "active")
            )
        ).all()

        sector_labels = {
            p.profile_id: f"{p.icon or DEFAULT_SECTOR_ICONS.get(p.profile_id or '', '🏷️')} {p.profile_name}"
            for p in load_all_profiles(tenant_id=tid)
            if p.profile_id
        }
        sec_label = sector_labels.get(chosen_profile, chosen_profile)
        hour_bucket = now.strftime("%Y-%m-%d-%H")
        emitted = 0

        from src.engine.scoring_cascade import ScoringCascadeEngine
        from src.profiles.loader import load_profile

        cascade_engine = ScoringCascadeEngine()
        try:
            prof_schema = load_profile(chosen_profile, tenant_id=tid)
        except Exception:
            prof_schema = None

        for tender, ao in rows:
            pid = int(tender.portal_id)
            if tender.deadline_at is not None:
                dl_cmp = tender.deadline_at if tender.deadline_at.tzinfo else tender.deadline_at.replace(tzinfo=timezone.utc)
                if dl_cmp <= now:
                    continue
            src = (getattr(tender, "source_type", "bdc") or "bdc").lower()
            buyer_name = tender.buyer.official_name if tender.buyer else ""
            est_mad = float(ao.estimation_mad) if ao and ao.estimation_mad is not None else None
            trigger_score = round(score_by_pid.get(pid, 70.0), 1)
            avis_match_score = match_score_by_pid.get(pid)
            if prof_schema is not None and (avis_match_score is None or getattr(tender, "line_items", None)):
                try:
                    c_res = await cascade_engine.evaluate_tender(_tender_to_scoring_dict(tender), prof_schema)
                    avis_match_score = round(float(c_res.overall_score or 0.0), 1)
                except Exception:
                    pass
            score_val = avis_match_score if avis_match_score is not None else trigger_score
            eval_score = max(score_val, trigger_score)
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
                score=eval_score,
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
                tenant_id=tid,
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
                    "published_at": _format_published_at(getattr(tender, "published_at", None)),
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
    sector: Optional[str] = Query(None),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Checks ONLY genuinely new Avis/AO and new awards/cancellations on followed dossiers."""
    from datetime import timedelta
    from src.core.tenant_context import parse_tenant_uuid, use_tenant_context
    from src.engine.notification_watcher import (
        check_deadline_countdowns,
        evaluate_new_matches_for_users,
        watch_tracked_dossiers,
    )

    tid = parse_tenant_uuid(user.tenant_id)
    clean_email = user.email.strip().lower()
    clean_sector = _resolve_sector_filter(sector)
    if clean_sector and not user_can_access_profile(user, clean_sector):
        clean_sector = resolve_profile_slug(user.default_profile) or None

    pref = (
        await session.execute(
            select(NotificationPreference).where(
                NotificationPreference.tenant_id == tid,
                NotificationPreference.user_email == clean_email,
            )
        )
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    since_dt = None
    if pref and pref.last_seen_at:
        last_dt = pref.last_seen_at if pref.last_seen_at.tzinfo else pref.last_seen_at.replace(tzinfo=timezone.utc)
        # Never look back further than 24h after a user cleared/checked notifications
        since_dt = max(last_dt, now - timedelta(hours=24))

    dossiers = await watch_tracked_dossiers(session, tenant_id=tid)
    deadlines = await check_deadline_countdowns(session, tenant_id=tid)
    matches = await evaluate_new_matches_for_users(session, hours_lookback=24, since_utc=since_dt, tenant_id=tid)

    # Also bridge unseen >=70% live feed alerts for the selected sector if DB ProfileMatch hasn't caught up yet
    bridged = 0
    if clean_sector or int(matches.get("emitted", 0)) == 0:
        try:
            from src.api.routes.feed import get_high_score_alerts

            with use_tenant_context(tid):
                target_profile = clean_sector or user.default_profile or "special_ai_hybrid"
                feed_res = await get_high_score_alerts(
                    response=Response(),
                    profile_name=target_profile,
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
                        profile_name=feed_res.get("profile_used") or target_profile,
                        items=feed_items,
                    )
                    if bridged > 0:
                        matches["emitted"] = int(matches.get("emitted", 0)) + bridged
        except Exception:
            pass

    return {"success": True, "sector": clean_sector or "all", "dossiers": dossiers, "deadlines": deadlines, "matches": matches}
