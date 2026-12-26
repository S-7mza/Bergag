import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import and_, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.notification import (
    EntityWatch,
    Notification,
    NotificationDelivery,
    NotificationPreference,
)

logger = logging.getLogger(__name__)


def _parse_hhmm(hhmm: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        parts = (hhmm or "").strip().split(":")
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except Exception:
        pass
    return default


def is_within_quiet_hours(
    pref: Optional[NotificationPreference],
    now_utc: Optional[datetime] = None,
) -> bool:
    """Checks whether `now_utc` falls inside the user's configured quiet-hours window."""
    if pref is None or not pref.quiet_hours_enabled:
        return False
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(pref.timezone or "Africa/Casablanca")
    except Exception:
        tz = ZoneInfo("Africa/Casablanca")
    local_dt = now.astimezone(tz)
    cur_mins = local_dt.hour * 60 + local_dt.minute

    sh, sm = _parse_hhmm(pref.quiet_start, (20, 0))
    eh, em = _parse_hhmm(pref.quiet_end, (7, 30))
    start_mins = sh * 60 + sm
    end_mins = eh * 60 + em

    if start_mins == end_mins:
        return False
    if start_mins < end_mins:
        return start_mins <= cur_mins < end_mins
    # Overnight span (e.g., 20:00 -> 07:30)
    return cur_mins >= start_mins or cur_mins < end_mins


class NotificationEngine:
    """
    Central event-driven notification router with:
    - Idempotent deduplication per `(user_email, dedupe_key)`
    - Facebook-style rollup aggregation on `group_key` for unread P2 items
    - Quiet-hours respect with P0 bypass
    - Delivery audit records
    """

    ROLLUP_WINDOW_HOURS = 12

    @staticmethod
    def extract_notified_keys_and_pids(rows: Sequence[Any]) -> tuple[set[str], set[int]]:
        """Collects all dedupe_keys and portal_ids across standalone & rolled-up notifications."""
        keys: set[str] = set()
        pids: set[int] = set()
        for row in rows or ():
            if isinstance(row, str):
                keys.add(row)
                continue
            dk = getattr(row, "dedupe_key", None)
            if dk:
                keys.add(str(dk))
            pid = getattr(row, "portal_id", None)
            if pid is not None:
                try:
                    pids.add(int(pid))
                except (TypeError, ValueError):
                    pass
            payload = getattr(row, "payload", None) or {}
            if isinstance(payload, dict):
                for rdk in payload.get("dedupe_keys") or ():
                    if rdk:
                        keys.add(str(rdk))
                for sub in payload.get("items") or ():
                    if not isinstance(sub, dict):
                        continue
                    sdk = sub.get("dedupe_key")
                    if sdk:
                        keys.add(str(sdk))
                    spid = sub.get("portal_id")
                    if spid is not None:
                        try:
                            pids.add(int(spid))
                        except (TypeError, ValueError):
                            pass
        return keys, pids

    @staticmethod
    async def get_or_create_preference(
        session: AsyncSession,
        user_email: str,
        tenant_id: Optional[object] = None,
    ) -> NotificationPreference:
        from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid

        tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
        clean_email = user_email.strip().lower()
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
            )
            session.add(pref)
            await session.flush()
        return pref

    @classmethod
    async def emit_notification(
        cls,
        session: AsyncSession,
        *,
        user_email: str,
        priority: str,
        category: str,
        event_type: str,
        dedupe_key: str,
        title: str,
        body: str,
        portal_id: Optional[int] = None,
        source_type: Optional[str] = None,
        sector: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        action_url: Optional[str] = None,
        group_key: Optional[str] = None,
        channels: Optional[Sequence[str]] = None,
        now_utc: Optional[datetime] = None,
        tenant_id: Optional[object] = None,
    ) -> Optional[Notification]:
        from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid

        clean_email = (user_email or "").strip().lower()
        if not clean_email or not dedupe_key:
            return None

        tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
        now = now_utc or datetime.now(timezone.utc)
        prio = priority if priority in ("P0", "P1", "P2") else "P1"
        payload_dict = dict(payload or {})

        # 1. Idempotency check (tenant + user + dedupe_key)
        existing = (
            await session.execute(
                select(Notification).where(
                    Notification.tenant_id == tid,
                    Notification.user_email == clean_email,
                    Notification.dedupe_key == dedupe_key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing

        # 2. Check if tender is explicitly muted by this user
        if portal_id is not None and prio != "P0":
            muted_watch = (
                await session.execute(
                    select(EntityWatch).where(
                        EntityWatch.tenant_id == tid,
                        EntityWatch.user_email == clean_email,
                        EntityWatch.entity_type == "tender",
                        EntityWatch.entity_key == str(portal_id),
                        EntityWatch.muted.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if muted_watch is not None:
                return None

        # 3. Facebook-style rollup grouping ONLY for P2 items when group_key is supplied
        if prio == "P2" and group_key:
            cutoff = now - timedelta(hours=cls.ROLLUP_WINDOW_HOURS)
            rollup_target = (
                await session.execute(
                    select(Notification)
                    .where(
                        and_(
                            Notification.tenant_id == tid,
                            Notification.user_email == clean_email,
                            Notification.group_key == group_key,
                            Notification.is_read.is_(False),
                            Notification.archived_at.is_(None),
                            Notification.created_at >= cutoff,
                        )
                    )
                    .order_by(desc(Notification.created_at))
                    .limit(1)
                )
            ).scalar_one_or_none()

            if rollup_target is not None:
                cur_payload = dict(rollup_target.payload or {})
                raw_items = list(cur_payload.get("items") or [])
                if not raw_items:
                    raw_items.append(
                        {
                            "portal_id": rollup_target.portal_id,
                            "source_type": rollup_target.source_type,
                            "dedupe_key": rollup_target.dedupe_key,
                            "reference": cur_payload.get("reference"),
                            "buyer_name": cur_payload.get("buyer_name"),
                            "deadline_at": cur_payload.get("deadline_at"),
                            "published_at": cur_payload.get("published_at"),
                            "title": cur_payload.get("tender_title") or rollup_target.title,
                            "score": cur_payload.get("score"),
                            "action_url": rollup_target.action_url,
                        }
                    )

                deduped_items: List[Dict[str, Any]] = []
                seen_pids: set[int] = set()
                seen_keys: set[str] = set(str(k) for k in (cur_payload.get("dedupe_keys") or ()) if k)
                if rollup_target.dedupe_key:
                    seen_keys.add(str(rollup_target.dedupe_key))
                for sub in raw_items:
                    if not isinstance(sub, dict):
                        continue
                    spid = sub.get("portal_id")
                    sdk = sub.get("dedupe_key")
                    try:
                        spid_int = int(spid) if spid is not None else None
                    except (TypeError, ValueError):
                        spid_int = None
                    if spid_int is not None and spid_int in seen_pids:
                        continue
                    if sdk and str(sdk) in seen_keys and spid_int is None:
                        continue
                    if spid_int is not None:
                        seen_pids.add(spid_int)
                    if sdk:
                        seen_keys.add(str(sdk))
                    deduped_items.append(sub)

                pid_int: Optional[int] = None
                if portal_id is not None:
                    try:
                        pid_int = int(portal_id)
                    except (TypeError, ValueError):
                        pid_int = None

                already_in_rollup = (
                    (pid_int is not None and pid_int in seen_pids)
                    or (dedupe_key in seen_keys)
                )
                if not already_in_rollup:
                    deduped_items.append(
                        {
                            "portal_id": portal_id,
                            "source_type": source_type,
                            "dedupe_key": dedupe_key,
                            "reference": payload_dict.get("reference"),
                            "buyer_name": payload_dict.get("buyer_name"),
                            "deadline_at": payload_dict.get("deadline_at"),
                            "published_at": payload_dict.get("published_at"),
                            "title": payload_dict.get("tender_title") or title,
                            "score": payload_dict.get("score"),
                            "action_url": action_url,
                        }
                    )
                    if payload_dict.get("published_at"):
                        cur_payload["published_at"] = payload_dict.get("published_at")
                    seen_keys.add(dedupe_key)
                elif len(deduped_items) == len(raw_items):
                    return rollup_target

                rollup_target.grouped_count = len(deduped_items)
                cur_payload["items"] = deduped_items[:25]
                cur_payload["dedupe_keys"] = sorted(seen_keys)[:50]
                rollup_target.payload = cur_payload
                sector_label = cur_payload.get("sector_label") or sector or "votre veille"
                if rollup_target.grouped_count > 1:
                    rollup_target.title = f"{rollup_target.grouped_count} nouvelles offres · {sector_label}"
                    preview_refs = [
                        (x.get("title") or x.get("reference") or f"#{x.get('portal_id')}")[:32]
                        for x in deduped_items[:2]
                    ]
                    more_cnt = len(deduped_items) - len(preview_refs)
                    rollup_target.body = " · ".join(preview_refs) + (f" (+{more_cnt} autres)" if more_cnt > 0 else "")
                    rollup_target.action_url = "/notifications/matches"
                    rollup_target.event_type = "NEW_MATCH_ROLLUP"
                rollup_target.updated_at = now
                await session.flush()
                return rollup_target

        # 4. Create standalone notification
        notif = Notification(
            id=uuid.uuid4(),
            tenant_id=tid,
            user_email=clean_email,
            priority=prio,
            category=category,
            event_type=event_type,
            dedupe_key=dedupe_key[:255],
            group_key=group_key[:255] if group_key else None,
            grouped_count=1,
            portal_id=portal_id,
            source_type=source_type,
            sector=sector,
            title=title[:512],
            body=body,
            payload=payload_dict,
            action_url=action_url[:512] if action_url else None,
            is_read=False,
        )
        session.add(notif)
        await session.flush()

        # 5. Record delivery plan respecting quiet hours & user preferences
        pref = await cls.get_or_create_preference(session, clean_email, tenant_id=tid)
        in_quiet = is_within_quiet_hours(pref, now_utc=now)
        bypass_quiet = prio == "P0" and bool(pref.p0_bypass_quiet_hours)

        requested_channels = list(channels or ["in_app"])
        if "in_app" not in requested_channels:
            requested_channels.insert(0, "in_app")

        for ch in requested_channels:
            if ch == "in_app":
                status = "sent"
                sent_at = now
            elif in_quiet and not bypass_quiet:
                status = "skipped_quiet_hours"
                sent_at = None
            elif ch == "email_instant" and not pref.email_instant_enabled:
                continue
            elif ch == "pwa_push":
                import os
                if not pref.pwa_push_enabled or not (os.getenv("VAPID_PUBLIC_KEY") or "").strip():
                    continue
            elif ch == "webhook" and not pref.webhook_url:
                continue
            else:
                status = "pending"
                sent_at = None

            session.add(
                NotificationDelivery(
                    id=uuid.uuid4(),
                    tenant_id=tid,
                    notification_id=notif.id,
                    channel=ch,
                    status=status,
                    sent_at=sent_at,
                )
            )

        await session.flush()
        await cls._publish_realtime_hint(clean_email, notif, tenant_id=tid)
        return notif

    @staticmethod
    async def _publish_realtime_hint(
        user_email: str,
        notif: Notification,
        tenant_id: Optional[object] = None,
    ) -> None:
        r = None
        try:
            import json
            from src.core.redis_bus import get_redis_client
            from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid

            tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
            r = await get_redis_client()
            if r is None:
                return
            await r.publish(
                f"bergag:t:{tid}:notifications:{user_email}",
                json.dumps(
                    {
                        "id": str(notif.id),
                        "priority": notif.priority,
                        "event_type": notif.event_type,
                        "title": notif.title,
                        "portal_id": notif.portal_id,
                    },
                    ensure_ascii=False,
                ),
            )
        except Exception:
            pass
        finally:
            if r is not None:
                try:
                    await r.aclose()
                except Exception:
                    pass
