"""Agent notification & watch execution handlers (Tier 1 confirmed + undoable).

Backs all Agent notification trigger types against existing tables (zero parallel DBs):
- `watch_entity`: `EntityWatch` (tender outcome/amendment, buyer new tenders, competitor wins)
- `cancel_reminder`: `DossierReminder` status -> cancelled (undoable)
- `create_notification_rule`: `NotificationRule` (multi-sector, keywords, regions, budget, mode)
- `update_notification_prefs`: `NotificationPreference` (channels, quiet hours, digest hour)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.agent.submission_audit import _parse_iso_dt, _to_casablanca, _to_uuid
from src.ingestion.utils import company_group_key, slugify
from src.models.agent import DossierReminder
from src.models.notification import EntityWatch, NotificationPreference, NotificationRule
from src.models.user import User


def compute_reminder_time_from_hours(
    deadline_at: Any,
    offset_hours: int,
    *,
    now: Optional[datetime] = None,
) -> Tuple[datetime, bool]:
    """Compute `deadline - offset_hours` in Africa/Casablanca; clamp past times to +2 min."""
    ref_now = _to_casablanca(now or datetime.now(timezone.utc))
    dl = _parse_iso_dt(deadline_at)
    if dl is None:
        return ref_now + timedelta(hours=max(1, int(offset_hours))), False
    target = _to_casablanca(dl) - timedelta(hours=max(0, int(offset_hours)))
    if target <= ref_now:
        return ref_now + timedelta(minutes=2), True
    return target, False


async def resolve_user_email(session: AsyncSession, *, user_id: Any) -> str:
    """Look up authenticated user's email from `users.id` (safe empty string fallback)."""
    if not user_id:
        return ""
    try:
        uid = _to_uuid(user_id)
        u = (await session.execute(select(User).where(User.id == uid))).scalar_one_or_none()
        return (u.email or "").strip().lower() if u and u.email else ""
    except Exception:
        return ""


async def normalize_entity_watch_key(
    session: AsyncSession,
    entity_type: str,
    raw_key: str,
    raw_label: Optional[str] = None,
) -> Tuple[str, str]:
    """Normalize watch key for tender (portal_id), buyer (slug), or competitor (alias-resolved key)."""
    etype = (entity_type or "").strip().lower()
    rk = (raw_key or "").strip()
    rl = (raw_label or rk).strip()
    if etype == "tender":
        digits = re.sub(r"\D+", "", rk)
        return digits or rk, (raw_label or f"Consultation #{digits or rk}").strip()
    if etype == "buyer":
        slug = slugify(rk)
        return slug, rl
    if etype == "competitor":
        from src.engine.company_aliases import load_company_alias_map

        ck = company_group_key(rk) or rk.lower()
        try:
            amap = await load_company_alias_map(session)
            hit = amap.get(ck)
            if hit:
                return hit[0], hit[1]
        except Exception:
            pass
        return ck, rl
    return rk.lower(), rl


async def apply_watch_entity(
    session: AsyncSession,
    *,
    tenant_id: Any,
    user_id: Any,
    entity_type: str,
    entity_key: str,
    entity_label: Optional[str] = None,
    watch_action: str = "follow",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    tid = _to_uuid(tenant_id)
    email = await resolve_user_email(session, user_id=user_id)
    if not email:
        raise ValueError("Impossible de résoudre l'email utilisateur pour activer la veille.")

    etype = (entity_type or "").strip().lower()
    if etype not in ("tender", "buyer", "competitor"):
        raise ValueError(f"Type de veille invalide: {etype}")
    norm_key, norm_label = await normalize_entity_watch_key(session, etype, entity_key, entity_label)
    act = (watch_action or "follow").strip().lower()

    existing = (
        await session.execute(
            select(EntityWatch).where(
                EntityWatch.tenant_id == tid,
                EntityWatch.user_email == email,
                EntityWatch.entity_type == etype,
                EntityWatch.entity_key == norm_key,
            )
        )
    ).scalar_one_or_none()

    if existing is not None:
        before = {
            "existed": True,
            "watch_id": str(existing.id),
            "muted": bool(existing.muted),
            "entity_label": existing.entity_label,
            "watch_reason": existing.watch_reason,
        }
        if act == "unfollow":
            before.update({
                "deleted_payload": {
                    "tenant_id": str(tid),
                    "user_email": email,
                    "entity_type": etype,
                    "entity_key": norm_key,
                    "entity_label": existing.entity_label,
                    "watch_reason": existing.watch_reason,
                    "muted": bool(existing.muted),
                }
            })
            await session.delete(existing)
            await session.flush()
            return before, {
                "entity_type": etype,
                "entity_key": norm_key,
                "entity_label": norm_label,
                "action": "unfollow",
            }
        existing.muted = act == "mute"
        if norm_label:
            existing.entity_label = norm_label[:255]
        await session.flush()
        return before, {
            "watch_id": str(existing.id),
            "entity_type": etype,
            "entity_key": norm_key,
            "entity_label": existing.entity_label,
            "muted": bool(existing.muted),
            "action": act,
        }

    if act == "unfollow":
        return {"existed": False, "noop": True}, {
            "entity_type": etype,
            "entity_key": norm_key,
            "action": "unfollow",
            "noop": True,
        }

    row = EntityWatch(
        id=uuid.uuid4(),
        tenant_id=tid,
        user_email=email,
        entity_type=etype,
        entity_key=norm_key[:255],
        entity_label=norm_label[:255] if norm_label else None,
        watch_reason="agent",
        muted=(act == "mute"),
    )
    session.add(row)
    await session.flush()
    return {"existed": False, "watch_id": str(row.id)}, {
        "watch_id": str(row.id),
        "entity_type": etype,
        "entity_key": norm_key,
        "entity_label": row.entity_label,
        "muted": bool(row.muted),
        "action": act,
    }


async def undo_watch_entity(session: AsyncSession, *, before_snapshot: Dict[str, Any]) -> Dict[str, Any]:
    if before_snapshot.get("noop"):
        return {"restored": True}
    if before_snapshot.get("deleted_payload"):
        dp = before_snapshot["deleted_payload"]
        session.add(
            EntityWatch(
                id=uuid.uuid4(),
                tenant_id=_to_uuid(dp["tenant_id"]),
                user_email=str(dp["user_email"]),
                entity_type=str(dp["entity_type"]),
                entity_key=str(dp["entity_key"]),
                entity_label=dp.get("entity_label"),
                watch_reason=str(dp.get("watch_reason") or "agent"),
                muted=bool(dp.get("muted", False)),
            )
        )
        await session.flush()
        return {"restored": True}
    wid = before_snapshot.get("watch_id")
    if not wid:
        return {"restored": False}
    row = (await session.execute(select(EntityWatch).where(EntityWatch.id == _to_uuid(wid)))).scalar_one_or_none()
    if before_snapshot.get("existed"):
        if row is not None:
            row.muted = bool(before_snapshot.get("muted", False))
            row.entity_label = before_snapshot.get("entity_label")
            row.watch_reason = str(before_snapshot.get("watch_reason") or "manual")
            await session.flush()
        return {"restored": True}
    if row is not None:
        await session.delete(row)
        await session.flush()
    return {"restored": True}


async def apply_cancel_reminder(
    session: AsyncSession,
    *,
    tenant_id: Any,
    reminder_id: Optional[str] = None,
    portal_id: Optional[int] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    tid = _to_uuid(tenant_id)
    targets: List[DossierReminder] = []
    if reminder_id:
        row = (
            await session.execute(
                select(DossierReminder).where(
                    DossierReminder.id == _to_uuid(reminder_id),
                    DossierReminder.tenant_id == tid,
                )
            )
        ).scalar_one_or_none()
        if row is not None:
            targets = [row]
    elif portal_id is not None:
        targets = list(
            (
                await session.execute(
                    select(DossierReminder).where(
                        DossierReminder.tenant_id == tid,
                        DossierReminder.portal_id == int(portal_id),
                        DossierReminder.status == "scheduled",
                    )
                )
            ).scalars().all()
        )
    if not targets:
        raise ValueError("Aucun rappel programmé correspondant trouvé.")
    prev = [{"id": str(r.id), "status": r.status} for r in targets]
    for r in targets:
        r.status = "cancelled"
    await session.flush()
    return {"previous": prev}, {
        "cancelled_count": len(targets),
        "reminder_ids": [str(r.id) for r in targets],
        "portal_id": int(portal_id) if portal_id is not None else targets[0].portal_id,
    }


async def undo_cancel_reminder(session: AsyncSession, *, before_snapshot: Dict[str, Any]) -> Dict[str, Any]:
    prev = before_snapshot.get("previous") or []
    for item in prev:
        row = (
            await session.execute(select(DossierReminder).where(DossierReminder.id == _to_uuid(item["id"])))
        ).scalar_one_or_none()
        if row is not None:
            row.status = str(item.get("status") or "scheduled")
    await session.flush()
    return {"restored": True, "count": len(prev)}


async def apply_create_notification_rule(
    session: AsyncSession,
    *,
    tenant_id: Any,
    user_id: Any,
    rule_payload: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    tid = _to_uuid(tenant_id)
    email = await resolve_user_email(session, user_id=user_id)
    if not email:
        raise ValueError("Impossible de résoudre l'email utilisateur pour créer la règle d'alerte.")

    clean_sources = [str(s).lower() for s in (rule_payload.get("source_types") or ["bdc", "ao"]) if str(s).lower() in ("bdc", "ao")] or ["bdc", "ao"]
    allowed_channels = {"in_app", "email_instant", "email_digest", "webhook", "pwa_push"}
    clean_channels = [str(c) for c in (rule_payload.get("channels") or ["in_app", "email_digest"]) if str(c) in allowed_channels] or ["in_app", "email_digest"]
    gmode = str(rule_payload.get("grouping_mode") or "digest").lower()
    if gmode not in ("instant", "rollup", "digest"):
        gmode = "digest"
    tier = str(rule_payload.get("tier") or "core").lower()
    if tier not in ("core", "adjacent", "radar"):
        tier = "core"

    row = NotificationRule(
        id=uuid.uuid4(),
        tenant_id=tid,
        user_email=email,
        name=str(rule_payload.get("name") or "Alerte Mostachar").strip()[:128],
        tier=tier,
        profile_ids=list(rule_payload.get("profile_ids") or []),
        source_types=clean_sources,
        min_score_bdc=Decimal(str(rule_payload.get("min_score_bdc", 75.0))),
        min_score_ao=Decimal(str(rule_payload.get("min_score_ao", 65.0))),
        regions=[str(r).strip()[:60] for r in (rule_payload.get("regions") or []) if str(r).strip()][:6],
        min_estimation_mad=(
            Decimal(str(rule_payload["min_estimation_mad"]))
            if rule_payload.get("min_estimation_mad") is not None
            else None
        ),
        max_estimation_mad=(
            Decimal(str(rule_payload["max_estimation_mad"]))
            if rule_payload.get("max_estimation_mad") is not None
            else None
        ),
        min_hours_to_deadline=int(rule_payload.get("min_hours_to_deadline", 24) or 0),
        include_keywords=[str(k).strip()[:60] for k in (rule_payload.get("include_keywords") or []) if str(k).strip()][:10],
        exclude_keywords=[str(k).strip()[:60] for k in (rule_payload.get("exclude_keywords") or []) if str(k).strip()][:10],
        channels=clean_channels,
        grouping_mode=gmode,
        is_active=True,
    )
    session.add(row)
    await session.flush()
    return {"rule_id": str(row.id)}, {
        "rule_id": str(row.id),
        "name": row.name,
        "source_types": row.source_types,
        "include_keywords": row.include_keywords,
        "regions": row.regions,
        "grouping_mode": row.grouping_mode,
        "channels": row.channels,
    }


async def undo_create_notification_rule(session: AsyncSession, *, before_snapshot: Dict[str, Any]) -> Dict[str, Any]:
    rid = before_snapshot.get("rule_id")
    if not rid:
        return {"restored": False}
    row = (
        await session.execute(select(NotificationRule).where(NotificationRule.id == _to_uuid(rid)))
    ).scalar_one_or_none()
    if row is not None:
        await session.delete(row)
        await session.flush()
    return {"restored": True}


_ALLOWED_PREF_FIELDS = {
    "quiet_hours_enabled",
    "quiet_start",
    "quiet_end",
    "p0_bypass_quiet_hours",
    "digest_enabled",
    "digest_hour",
    "email_instant_enabled",
    "pwa_push_enabled",
}


async def apply_update_notification_prefs(
    session: AsyncSession,
    *,
    tenant_id: Any,
    user_id: Any,
    updates: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    tid = _to_uuid(tenant_id)
    email = await resolve_user_email(session, user_id=user_id)
    if not email:
        raise ValueError("Impossible de résoudre l'email utilisateur.")

    pref = (
        await session.execute(
            select(NotificationPreference).where(
                NotificationPreference.tenant_id == tid,
                NotificationPreference.user_email == email,
            )
        )
    ).scalar_one_or_none()
    existed = pref is not None
    if pref is None:
        pref = NotificationPreference(
            id=uuid.uuid4(),
            tenant_id=tid,
            user_email=email,
        )
        session.add(pref)
        await session.flush()

    before_vals = {k: getattr(pref, k) for k in _ALLOWED_PREF_FIELDS if hasattr(pref, k)}
    applied: Dict[str, Any] = {}
    for k, v in (updates or {}).items():
        if k not in _ALLOWED_PREF_FIELDS or v is None:
            continue
        if k == "digest_hour":
            v = max(0, min(23, int(v)))
        elif k in ("quiet_start", "quiet_end"):
            sv = str(v).strip()
            if not re.match(r"^\d{2}:\d{2}$", sv):
                continue
            v = sv
        else:
            v = bool(v)
        setattr(pref, k, v)
        applied[k] = v
    await session.flush()
    return {"existed": existed, "pref_id": str(pref.id), "values": before_vals}, {
        "pref_id": str(pref.id),
        "updated": applied,
    }


async def undo_update_notification_prefs(session: AsyncSession, *, before_snapshot: Dict[str, Any]) -> Dict[str, Any]:
    pid = before_snapshot.get("pref_id")
    if not pid:
        return {"restored": False}
    pref = (
        await session.execute(select(NotificationPreference).where(NotificationPreference.id == _to_uuid(pid)))
    ).scalar_one_or_none()
    if pref is None:
        return {"restored": False}
    if not before_snapshot.get("existed"):
        await session.delete(pref)
        await session.flush()
        return {"restored": True}
    for k, v in (before_snapshot.get("values") or {}).items():
        if k in _ALLOWED_PREF_FIELDS:
            setattr(pref, k, v)
    await session.flush()
    return {"restored": True}
