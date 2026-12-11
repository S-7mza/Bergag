import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.auth import SYSTEM_USERS, get_user_profile_scope
from src.api.routes.company_profile import load_company_profile
from src.engine.dossier_followup import DossierFollowupService
from src.engine.notification_engine import NotificationEngine
from src.engine.notification_rules import (
    ensure_user_notification_defaults,
    match_user_rules_for_tender,
)
from src.engine.pipeline_manager import pipeline_manager
from src.models.notification import EntityWatch, Notification, NotificationPreference, NotificationRule
from src.models.profile import CompanyProfile, ProfileMatch
from src.models.tender import AoDetail, Award, Tender, TenderChangeLog, TenderOutcome
from src.models.user import User as DBUser
from src.profiles.loader import DEFAULT_SECTOR_ICONS, load_all_profiles, resolve_profile_slug

logger = logging.getLogger(__name__)

ACTIVE_PIPELINE_STAGES = {"shortlisted", "in_preparation", "in_prep", "bidded"}
PRE_BID_STAGES = {"shortlisted", "in_preparation", "in_prep"}
AMENDMENT_WATCH_FIELDS = {
    "deadline_at",
    "dce_url",
    "dce_status",
    "caution_provisoire_mad",
    "estimation_mad",
    "lots",
    "status",
}


_MOROCCO_TZ = ZoneInfo("Africa/Casablanca")


def _format_published_at(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_MOROCCO_TZ).strftime("%d/%m/%Y %H:%M")


def _norm_company(name: Optional[str]) -> str:
    raw = unicodedata.normalize("NFKD", (name or "").strip().lower())
    ascii_str = "".join(ch for ch in raw if not unicodedata.combining(ch))
    cleaned = re.sub(r"\b(sarl|sa|sas|ste|societe|ets|etablissement|au|de|du|des|la|le)\b", " ", ascii_str)
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    return cleaned


def is_our_company_winner(winner_name: Optional[str], our_company_name: Optional[str] = None) -> bool:
    """Fuzzy-compares an award winner name against our configured company profile."""
    if not winner_name:
        return False
    target = our_company_name
    if target is None:
        try:
            target = load_company_profile().get("raison_social", "")
        except Exception:
            target = ""
    norm_w = _norm_company(winner_name)
    norm_c = _norm_company(target)
    if not norm_w or not norm_c or len(norm_c) < 3:
        return False
    if norm_c in norm_w or norm_w in norm_c:
        return True
    w_tokens = set(norm_w.split())
    c_tokens = set(norm_c.split())
    if not w_tokens or not c_tokens:
        return False
    overlap = len(w_tokens & c_tokens) / max(1, min(len(w_tokens), len(c_tokens)))
    return overlap >= 0.8


def _format_mad(amount: Optional[float]) -> str:
    if amount is None:
        return "—"
    return f"{int(round(float(amount))):,}".replace(",", " ")


async def resolve_active_notification_users(session: AsyncSession) -> List[Dict[str, Any]]:
    """Collects active users across DBUser, SYSTEM_USERS, and NotificationPreference."""
    users_by_email: Dict[str, Dict[str, Any]] = {}

    for email, rec in SYSTEM_USERS.items():
        if not rec.get("is_active", True):
            continue
        clean = email.strip().lower()
        role = rec.get("role", "viewer")
        scope = get_user_profile_scope(clean, role)
        users_by_email[clean] = {
            "email": clean,
            "role": role,
            "default_profile": scope["default_profile"],
            "allowed_profiles": scope["allowed_profiles"],
        }

    try:
        db_users = (await session.execute(select(DBUser).where(DBUser.is_active.is_(True)))).scalars().all()
        for u in db_users:
            clean = (u.email or "").strip().lower()
            if not clean:
                continue
            scope = get_user_profile_scope(clean, u.role)
            users_by_email[clean] = {
                "email": clean,
                "role": u.role,
                "default_profile": scope["default_profile"],
                "allowed_profiles": scope["allowed_profiles"],
            }
    except Exception as e:
        logger.debug(f"DBUser lookup skipped in notification watcher: {e}")

    try:
        prefs = (await session.execute(select(NotificationPreference))).scalars().all()
        for p in prefs:
            clean = (p.user_email or "").strip().lower()
            if clean and clean not in users_by_email:
                scope = get_user_profile_scope(clean, "analyst")
                users_by_email[clean] = {
                    "email": clean,
                    "role": "analyst",
                    "default_profile": scope["default_profile"],
                    "allowed_profiles": scope["allowed_profiles"],
                }
    except Exception as e:
        logger.debug(f"NotificationPreference lookup skipped: {e}")

    return list(users_by_email.values())


def _tender_action_url(portal_id: int, source_type: Optional[str]) -> str:
    src = (source_type or "bdc").lower()
    return f"/ao/{portal_id}" if src == "ao" else f"/avis/{portal_id}"


async def watch_tracked_dossiers(
    session: AsyncSession,
    *,
    now_utc: Optional[datetime] = None,
    our_company_name: Optional[str] = None,
) -> Dict[str, int]:
    """
    Monitors every tracked tender (pipeline dossiers + EntityWatch tender watches)
    and emits P0 notifications when a dossier is awarded (winner + exact MAD TTC + delta),
    cancelled, replaced (annule et remplace), declared infructueux, or amended (TenderChangeLog).
    """
    now = now_utc or datetime.now(timezone.utc)
    pipeline_items = await pipeline_manager.get_pipeline_items(session=session)
    active_users = await resolve_active_notification_users(session)
    team_emails = [
        u["email"]
        for u in active_users
        if u["role"] in ("admin", "analyst")
    ]

    # Map portal_id -> {subscribers, muted_emails, bid_amount_mad, stage, meta}
    tracked: Dict[int, Dict[str, Any]] = {}

    for it in pipeline_items:
        pid = it.get("portal_id")
        stage = (it.get("action") or "").lower()
        if not pid or stage not in ACTIVE_PIPELINE_STAGES:
            continue
        pid_int = int(pid)
        tracked[pid_int] = {
            "subscribers": set(team_emails),
            "muted": set(),
            "bid_amount_mad": it.get("bid_amount_mad"),
            "stage": stage,
            "reference": it.get("reference"),
            "title": it.get("title"),
            "source_type": it.get("source_type") or "bdc",
        }

    # Include explicit tender watches and respect explicit per-user mutes
    try:
        watches = (
            await session.execute(
                select(EntityWatch).where(EntityWatch.entity_type == "tender")
            )
        ).scalars().all()
        for w in watches:
            try:
                pid_int = int(w.entity_key)
            except (TypeError, ValueError):
                continue
            entry = tracked.setdefault(
                pid_int,
                {
                    "subscribers": set(),
                    "muted": set(),
                    "bid_amount_mad": None,
                    "stage": "watched",
                    "reference": None,
                    "title": w.entity_label,
                    "source_type": "bdc",
                },
            )
            email_l = w.user_email.strip().lower()
            if w.muted:
                entry["muted"].add(email_l)
                entry["subscribers"].discard(email_l)
            else:
                entry["subscribers"].add(email_l)
    except Exception as e:
        logger.debug(f"EntityWatch tender lookup skipped: {e}")

    if not tracked:
        return {"dossiers_checked": 0, "notifications_emitted": 0}

    checked = 0
    emitted = 0
    cutoff_chg = now - timedelta(hours=48)

    for pid_int, info in tracked.items():
        subscribers = info["subscribers"] - info["muted"]
        if not subscribers:
            continue

        tender = (
            await session.execute(
                select(Tender).options(selectinload(Tender.buyer)).where(Tender.portal_id == pid_int)
            )
        ).scalar_one_or_none()
        if tender is None:
            continue

        # Skip ancient archived dossiers (>90 days past deadline) to keep the Bell count focused on active/recent deals
        dl_check = tender.deadline_at
        if dl_check is not None:
            if dl_check.tzinfo is None:
                dl_check = dl_check.replace(tzinfo=timezone.utc)
            if dl_check < (now - timedelta(days=90)):
                continue

        checked += 1
        src = (getattr(tender, "source_type", None) or info["source_type"] or "bdc").lower()
        ref_label = tender.reference or f"#{pid_int}"
        buyer_label = tender.buyer.official_name if tender.buyer else "Acheteur Public"
        bid_amt = info.get("bid_amount_mad")

        outcome = await DossierFollowupService.resolve_dossier_outcome(
            session=session,
            portal_id=pid_int,
            force_live=False,
            bid_amount_mad=bid_amt,
        )
        status = (outcome.get("status") or "open").lower()

        event_payload: Optional[Dict[str, Any]] = None
        if status == "attribue":
            winner = outcome.get("winner_name") or "Attributaire non précisé"
            awarded_ttc = outcome.get("awarded_amount_ttc")
            devis_count = outcome.get("devis_count")
            delta_mad = outcome.get("bid_delta_mad")
            delta_pct = (
                round((delta_mad / awarded_ttc) * 100.0, 1)
                if (delta_mad is not None and awarded_ttc and awarded_ttc > 0)
                else None
            )
            is_self = is_our_company_winner(winner, our_company_name=our_company_name)

            if is_self:
                ev_type = "DOSSIER_AWARDED_SELF"
                dedupe = f"dossier_award_self:{pid_int}"
                title = f"Gagné · {_format_mad(awarded_ttc)} MAD TTC"
                body = f"{src.upper()} {ref_label} · {buyer_label[:45]}"
                action_url = _tender_action_url(pid_int, src)
            else:
                ev_type = "DOSSIER_AWARDED_COMPETITOR"
                winner_slug = re.sub(r"[^a-z0-9]+", "-", winner.lower()).strip("-")[:48] or "winner"
                dedupe = f"dossier_award_comp:{pid_int}:{winner_slug}"
                title = f"{winner[:42]} · {_format_mad(awarded_ttc)} MAD TTC"
                parts = [f"{src.upper()} {ref_label}", buyer_label[:35]]
                if bid_amt is not None and delta_mad is not None:
                    sign = "+" if delta_mad > 0 else ""
                    pct_txt = f" ({sign}{delta_pct}%)" if delta_pct is not None else ""
                    parts.append(f"Vous : {_format_mad(bid_amt)} MAD{pct_txt}")
                elif devis_count is not None:
                    parts.append(f"{devis_count} devis")
                body = " · ".join(parts)
                action_url = _tender_action_url(pid_int, src)

            event_payload = {
                "priority": "P0",
                "category": "dossier_outcome",
                "event_type": ev_type,
                "dedupe_key": dedupe,
                "title": title,
                "body": body,
                "action_url": action_url,
                "payload": {
                    "portal_id": pid_int,
                    "reference": ref_label,
                    "buyer_name": buyer_label,
                    "winner_name": winner,
                    "awarded_amount_ttc": awarded_ttc,
                    "our_bid_mad": bid_amt,
                    "bid_delta_mad": delta_mad,
                    "bid_delta_pct": delta_pct,
                    "devis_count": devis_count,
                    "awarded_at": outcome.get("awarded_at"),
                },
            }

        elif status == "replaced":
            new_pid = outcome.get("superseded_by_portal_id")
            c_ref = outcome.get("cancellation_source_ref") or ref_label
            event_payload = {
                "priority": "P0",
                "category": "dossier_outcome",
                "event_type": "DOSSIER_REPLACED",
                "dedupe_key": f"dossier_replaced:{pid_int}:{new_pid or 'x'}",
                "title": f"Remplacé → #{new_pid or ''} ({src.upper()} {ref_label})",
                "body": f"{buyer_label[:45]} · {tender.title[:65]}",
                "action_url": _tender_action_url(int(new_pid), src) if new_pid else _tender_action_url(pid_int, src),
                "payload": {
                    "portal_id": pid_int,
                    "reference": ref_label,
                    "buyer_name": buyer_label,
                    "cancellation_mode": outcome.get("cancellation_mode") or "annule_et_remplace",
                    "cancellation_source_ref": c_ref,
                    "cancellation_reason": outcome.get("cancellation_reason"),
                    "superseded_by_portal_id": new_pid,
                },
            }

        elif status == "annule":
            mode = outcome.get("cancellation_mode") or "in_place"
            c_ref = outcome.get("cancellation_source_ref")
            ref_info = f" ({c_ref})" if c_ref else ""
            event_payload = {
                "priority": "P0",
                "category": "dossier_outcome",
                "event_type": "DOSSIER_CANCELLED",
                "dedupe_key": f"dossier_cancelled:{pid_int}:{mode}",
                "title": f"Annulé{ref_info} · {src.upper()} {ref_label}",
                "body": f"{buyer_label[:45]} · {tender.title[:65]}",
                "action_url": "/pipeline",
                "payload": {
                    "portal_id": pid_int,
                    "reference": ref_label,
                    "buyer_name": buyer_label,
                    "cancellation_mode": mode,
                    "cancellation_source_ref": c_ref,
                    "cancellation_source_portal_id": outcome.get("cancellation_source_portal_id"),
                    "cancellation_reason": outcome.get("cancellation_reason"),
                },
            }

        elif status == "infructueux":
            event_payload = {
                "priority": "P0",
                "category": "dossier_outcome",
                "event_type": "DOSSIER_INFRUCTUEUX",
                "dedupe_key": f"dossier_infructueux:{pid_int}",
                "title": f"Infructueux · {src.upper()} {ref_label}",
                "body": f"{buyer_label[:45]} · {tender.title[:65]}",
                "action_url": "/pipeline",
                "payload": {
                    "portal_id": pid_int,
                    "reference": ref_label,
                    "buyer_name": buyer_label,
                },
            }

        if event_payload is not None:
            for u_email in subscribers:
                created = await NotificationEngine.emit_notification(
                    session,
                    user_email=u_email,
                    priority=event_payload["priority"],
                    category=event_payload["category"],
                    event_type=event_payload["event_type"],
                    dedupe_key=event_payload["dedupe_key"],
                    title=event_payload["title"],
                    body=event_payload["body"],
                    portal_id=pid_int,
                    source_type=src,
                    payload=event_payload["payload"],
                    action_url=event_payload["action_url"],
                    channels=["in_app", "pwa_push", "email_instant", "webhook"],
                    now_utc=now,
                )
                if created is not None:
                    emitted += 1

        # Check recent TenderChangeLog mutations (deadline extension, caution, estimation, DCE)
        try:
            changes = (
                await session.execute(
                    select(TenderChangeLog)
                    .where(
                        TenderChangeLog.portal_id == pid_int,
                        TenderChangeLog.detected_at >= cutoff_chg,
                    )
                    .order_by(desc(TenderChangeLog.detected_at))
                    .limit(10)
                )
            ).scalars().all()
            for chg in changes:
                if chg.field_name not in AMENDMENT_WATCH_FIELDS:
                    continue
                if chg.field_name == "status" and (chg.new_value or "").lower() in ("annule", "annulé", "attribue", "infructueux"):
                    continue  # Already covered by dedicated P0 outcome events above
                for u_email in subscribers:
                    created = await NotificationEngine.emit_notification(
                        session,
                        user_email=u_email,
                        priority="P0",
                        category="dossier_outcome",
                        event_type="DOSSIER_AMENDED",
                        dedupe_key=f"dossier_amended:{pid_int}:{chg.id}",
                        title=f"📝 Modification détectée ({chg.field_name}) : {src.upper()} {ref_label}",
                        body=f"{buyer_label} · {chg.old_value or '—'} → {chg.new_value or '—'}",
                        portal_id=pid_int,
                        source_type=src,
                        payload={
                            "portal_id": pid_int,
                            "reference": ref_label,
                            "field_name": chg.field_name,
                            "old_value": chg.old_value,
                            "new_value": chg.new_value,
                        },
                        action_url=_tender_action_url(pid_int, src),
                        channels=["in_app", "pwa_push", "email_instant"],
                        now_utc=now,
                    )
                    if created is not None:
                        emitted += 1
        except Exception as e:
            logger.debug(f"TenderChangeLog check skipped for #{pid_int}: {e}")

    await session.commit()
    return {"dossiers_checked": checked, "notifications_emitted": emitted}


async def check_deadline_countdowns(
    session: AsyncSession,
    *,
    now_utc: Optional[datetime] = None,
) -> Dict[str, int]:
    """Emits P1 deadline reminders (J-3 AO, J-1, H-6) for pre-bid dossiers not yet submitted."""
    now = now_utc or datetime.now(timezone.utc)
    pipeline_items = await pipeline_manager.get_pipeline_items(session=session)
    active_users = await resolve_active_notification_users(session)
    team_emails = [u["email"] for u in active_users if u["role"] in ("admin", "analyst")]

    pre_bid_pids = [
        int(it["portal_id"])
        for it in pipeline_items
        if it.get("portal_id") and (it.get("action") or "").lower() in PRE_BID_STAGES
    ]
    if not pre_bid_pids or not team_emails:
        return {"checked": 0, "emitted": 0}

    tenders = (
        await session.execute(
            select(Tender)
            .options(selectinload(Tender.buyer))
            .where(Tender.portal_id.in_(pre_bid_pids), Tender.status == "active")
        )
    ).scalars().all()

    emitted = 0
    for t in tenders:
        if not t.deadline_at:
            continue
        dl = t.deadline_at if t.deadline_at.tzinfo else t.deadline_at.replace(tzinfo=timezone.utc)
        hours_left = (dl - now).total_seconds() / 3600.0
        if hours_left <= 0:
            continue
        src = (getattr(t, "source_type", "bdc") or "bdc").lower()
        milestone = None
        label = ""
        if hours_left <= 6.0:
            milestone = "h6"
            label = f"⏰ Urgent (<6h) : dépôt avant {dl.strftime('%H:%M')}"
        elif hours_left <= 24.0:
            milestone = "j1"
            label = f"⏳ Dépôt demain (J-1) : {dl.strftime('%d/%m %H:%M')}"
        elif src == "ao" and 48.0 < hours_left <= 72.0:
            milestone = "j3"
            label = f"📅 Dépôt AO dans 3 jours : {dl.strftime('%d/%m %H:%M')}"

        if not milestone:
            continue

        buyer_name = t.buyer.official_name if t.buyer else "Acheteur Public"
        for u_email in team_emails:
            res = await NotificationEngine.emit_notification(
                session,
                user_email=u_email,
                priority="P1",
                category="deadline",
                event_type="DEADLINE_COUNTDOWN",
                dedupe_key=f"deadline:{t.portal_id}:{milestone}",
                title=f"{label} — {src.upper()} {t.reference}",
                body=f"{buyer_name} · Dossier en préparation non encore marqué 'Soumis'. {t.title[:120]}",
                portal_id=int(t.portal_id),
                source_type=src,
                payload={
                    "portal_id": int(t.portal_id),
                    "reference": t.reference,
                    "milestone": milestone,
                    "hours_left": round(hours_left, 1),
                    "deadline_at": dl.isoformat(),
                },
                action_url=f"/dossier/{t.portal_id}/preparer",
                channels=["in_app", "pwa_push"],
                now_utc=now,
            )
            if res is not None:
                emitted += 1

    await session.commit()
    return {"checked": len(tenders), "emitted": emitted}


async def evaluate_new_matches_for_users(
    session: AsyncSession,
    *,
    hours_lookback: int = 24,
    since_utc: Optional[datetime] = None,
    portal_ids: Optional[Iterable[int]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, int]:
    """
    Evaluates recently published/scored BDC & AO tenders against each user's
    multi-sector NotificationRules and EntityWatches (followed Buyers & Competitors).
    """
    now = now_utc or datetime.now(timezone.utc)
    cutoff = since_utc if since_utc is not None else (now - timedelta(hours=max(1, hours_lookback)))
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=timezone.utc)
    pub_floor = now - timedelta(days=30)
    users = await resolve_active_notification_users(session)
    if not users:
        return {"evaluated_tenders": 0, "emitted": 0}

    # Ensure defaults and load all user rules
    user_rules: Dict[str, List[NotificationRule]] = {}
    for u in users:
        await ensure_user_notification_defaults(
            session,
            user_email=u["email"],
            default_profile=u["default_profile"],
            allowed_profiles=u["allowed_profiles"],
        )
        rules = list(
            (
                await session.execute(
                    select(NotificationRule).where(
                        NotificationRule.user_email == u["email"],
                        NotificationRule.is_active.is_(True),
                    )
                )
            ).scalars().all()
        )
        user_rules[u["email"]] = rules

    # Build sector display labels
    sector_labels = {
        p.profile_id: f"{p.icon or DEFAULT_SECTOR_ICONS.get(p.profile_id or '', '🏷️')} {p.profile_name}"
        for p in load_all_profiles()
        if p.profile_id
    }

    # Query recent scored active tenders
    stmt = (
        select(ProfileMatch, CompanyProfile, Tender, AoDetail)
        .join(CompanyProfile, ProfileMatch.profile_id == CompanyProfile.id)
        .join(Tender, ProfileMatch.tender_id == Tender.portal_id)
        .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
        .options(selectinload(Tender.buyer))
        .where(Tender.status == "active")
    )
    pids_list = [int(p) for p in portal_ids] if portal_ids else []
    if pids_list:
        stmt = stmt.where(Tender.portal_id.in_(pids_list))
    else:
        stmt = stmt.where(
            or_(
                Tender.created_at >= cutoff,
                ProfileMatch.evaluated_at >= cutoff,
            ),
            or_(Tender.deadline_at.is_(None), Tender.deadline_at > now),
            or_(Tender.published_at.is_(None), Tender.published_at >= pub_floor),
        )
    stmt = stmt.order_by(desc(ProfileMatch.overall_score)).limit(500)

    rows = (await session.execute(stmt)).all()
    emitted = 0
    evaluated_portals: Set[int] = set()
    hour_bucket = now.strftime("%Y-%m-%d-%H")

    # Group matches by tender using canonical profile slugs so CompanyProfile display names match rule profile_ids
    per_tender: Dict[int, List[Tuple[ProfileMatch, str, Tender, Optional[AoDetail]]]] = {}
    for pm, cp, tender, ao in rows:
        pid = int(tender.portal_id)
        evaluated_portals.add(pid)
        sec_slug = resolve_profile_slug(cp.profile_name)
        per_tender.setdefault(pid, []).append((pm, sec_slug, tender, ao))

    for u in users:
        u_email = u["email"]
        rules = user_rules.get(u_email, [])
        if not rules:
            continue
        allowed_set = {p.strip().lower() for p in (u["allowed_profiles"] or ["*"])}
        allow_all = "*" in allowed_set or u["role"] == "admin"

        user_candidates = []
        for pid, candidates in per_tender.items():
            best_match = None
            best_ctx = None
            for pm, sec_slug, tender, ao in candidates:
                if not allow_all and sec_slug not in allowed_set:
                    continue
                src = (getattr(tender, "source_type", "bdc") or "bdc").lower()
                t_data = {
                    "portal_id": pid,
                    "source_type": src,
                    "reference": tender.reference,
                    "title": tender.title,
                    "buyer_name": tender.buyer.official_name if tender.buyer else "",
                    "execution_location": tender.execution_location or "",
                    "deadline_at": tender.deadline_at,
                    "estimation_mad": float(ao.estimation_mad) if ao and ao.estimation_mad is not None else None,
                }
                mr = match_user_rules_for_tender(
                    rules,
                    t_data,
                    score=float(pm.overall_score),
                    profile_id=sec_slug,
                    now_utc=now,
                )
                if mr is not None:
                    if best_match is None or (mr.priority == "P1" and best_match.priority != "P1"):
                        best_match = mr
                        best_ctx = (pm, sec_slug, tender, ao, t_data)

            if best_match is not None and best_ctx is not None:
                pm_best = best_ctx[0]
                prio_rank = 0 if best_match.priority == "P1" else 1
                user_candidates.append((prio_rank, -float(pm_best.overall_score), pid, best_match, best_ctx))

        user_candidates.sort(key=lambda x: (x[0], x[1]))

        # Filter out already-emitted dedupe keys / rolled-up portal_ids and muted tenders BEFORE applying the 15-item cap
        fresh_candidates = []
        if user_candidates:
            existing_notifs = (
                await session.execute(
                    select(Notification)
                    .where(
                        Notification.user_email == u_email,
                        Notification.category == "new_match",
                    )
                    .order_by(desc(Notification.created_at))
                    .limit(500)
                )
            ).scalars().all()
            existing_dedupes, existing_pids = NotificationEngine.extract_notified_keys_and_pids(existing_notifs)
            candidate_pids = [str(cand[2]) for cand in user_candidates]
            muted_pids = set(
                (
                    await session.execute(
                        select(EntityWatch.entity_key).where(
                            EntityWatch.user_email == u_email,
                            EntityWatch.entity_type == "tender",
                            EntityWatch.entity_key.in_(candidate_pids),
                            EntityWatch.muted.is_(True),
                        )
                    )
                ).scalars().all()
            )
            fresh_candidates = [
                cand
                for cand in user_candidates
                if f"new_match:{cand[2]}:{cand[4][1]}" not in existing_dedupes
                and int(cand[2]) not in existing_pids
                and str(cand[2]) not in muted_pids
            ]

        for _, _, pid, best_match, best_ctx in fresh_candidates[:15]:
            pm, sec_slug, tender, ao, t_data = best_ctx
            src = t_data["source_type"]
            sec_label = sector_labels.get(sec_slug, sec_slug)
            score_val = round(float(pm.overall_score), 1)
            dl_str = tender.deadline_at.strftime("%d/%m %H:%M") if tender.deadline_at else "—"
            est_txt = f" · {_format_mad(t_data['estimation_mad'])} MAD" if t_data["estimation_mad"] else ""

            notif = await NotificationEngine.emit_notification(
                session,
                user_email=u_email,
                priority=best_match.priority,
                category="new_match",
                event_type="NEW_MATCH_SNIPER" if best_match.priority == "P1" else "NEW_MATCH_ROLLUP",
                dedupe_key=f"new_match:{pid}:{sec_slug}",
                group_key=f"new_match:{sec_slug}:{hour_bucket}" if best_match.priority == "P2" else None,
                title=(tender.title or f"{src.upper()} {tender.reference}")[:85],
                body=f"{src.upper()} {tender.reference} · {t_data['buyer_name'][:38]} · Lim. {dl_str}{est_txt}",
                portal_id=pid,
                source_type=src,
                sector=sec_slug,
                payload={
                    "portal_id": pid,
                    "reference": tender.reference,
                    "tender_title": tender.title,
                    "buyer_name": t_data["buyer_name"],
                    "score": score_val,
                    "sector": sec_slug,
                    "sector_label": sec_label,
                    "rule_name": best_match.rule_name,
                    "deadline_at": dl_str,
                    "published_at": _format_published_at(getattr(tender, "published_at", None)),
                    "estimation_mad": t_data["estimation_mad"],
                },
                action_url=_tender_action_url(pid, src),
                channels=best_match.channels,
                now_utc=now,
            )
            if notif is not None:
                emitted += 1

    # Entity Radar: Followed Buyers publishing new tenders + Followed Competitors winning awards
    try:
        buyer_watches = (
            await session.execute(
                select(EntityWatch).where(
                    EntityWatch.entity_type == "buyer",
                    EntityWatch.muted.is_(False),
                )
            )
        ).scalars().all()
        if buyer_watches:
            recent_tenders = (
                await session.execute(
                    select(Tender)
                    .options(selectinload(Tender.buyer))
                    .where(Tender.status == "active", Tender.created_at >= cutoff)
                    .limit(300)
                )
            ).scalars().all()
            for w in buyer_watches:
                target_slug = w.entity_key.strip().lower()
                for t in recent_tenders:
                    b_slug = (t.buyer.slug if t.buyer else "").strip().lower()
                    b_name = (t.buyer.official_name if t.buyer else "").strip().lower()
                    if target_slug and (target_slug == b_slug or target_slug in b_name):
                        src = (getattr(t, "source_type", "bdc") or "bdc").lower()
                        res = await NotificationEngine.emit_notification(
                            session,
                            user_email=w.user_email,
                            priority="P1",
                            category="radar",
                            event_type="ENTITY_RADAR_SIGNAL",
                            dedupe_key=f"watch_buyer:{t.portal_id}:{target_slug}",
                            title=f"🔔 Acheteur suivi ({w.entity_label or t.buyer.official_name}) : {src.upper()} {t.reference}",
                            body=f"Nouvelle publication : {t.title[:160]}",
                            portal_id=int(t.portal_id),
                            source_type=src,
                            payload={"entity_type": "buyer", "buyer_slug": b_slug, "portal_id": int(t.portal_id)},
                            action_url=_tender_action_url(int(t.portal_id), src),
                            channels=["in_app", "pwa_push"],
                            now_utc=now,
                        )
                        if res is not None:
                            emitted += 1

        comp_watches = (
            await session.execute(
                select(EntityWatch).where(
                    EntityWatch.entity_type == "competitor",
                    EntityWatch.muted.is_(False),
                )
            )
        ).scalars().all()
        if comp_watches:
            recent_awards = (
                await session.execute(
                    select(Award)
                    .where(Award.status == "Attribué", Award.published_at >= cutoff - timedelta(days=2))
                    .order_by(desc(Award.published_at))
                    .limit(200)
                )
            ).scalars().all()
            for w in comp_watches:
                target_comp = w.entity_key.strip().lower()
                for aw in recent_awards:
                    if target_comp and target_comp in (aw.winner_name or "").lower():
                        aw_pid = int(aw.tender_id) if aw.tender_id else None
                        aw_src = (getattr(aw, "source_type", None) or ("ao" if (aw_pid and aw_pid >= 10_000_000_000) else "bdc")).lower()
                        res = await NotificationEngine.emit_notification(
                            session,
                            user_email=w.user_email,
                            priority="P2",
                            category="radar",
                            event_type="ENTITY_RADAR_SIGNAL",
                            dedupe_key=f"watch_comp:{aw.id}",
                            title=f"👁️ Concurrent suivi ({aw.winner_name}) a remporté {_format_mad(float(aw.amount_ttc) if aw.amount_ttc else None)} MAD",
                            body=f"{aw.buyer_name_raw} · {aw.reference} · {aw.title_raw[:130]}",
                            portal_id=aw_pid,
                            source_type=aw_src if aw_pid else None,
                            payload={
                                "entity_type": "competitor",
                                "winner_name": aw.winner_name,
                                "amount_ttc": float(aw.amount_ttc) if aw.amount_ttc else None,
                                "buyer_name": aw.buyer_name_raw,
                            },
                            action_url=_tender_action_url(aw_pid, aw_src) if aw_pid else f"/radar?competitor={quote(aw.winner_name)}",
                            channels=["in_app"],
                            now_utc=now,
                        )
                        if res is not None:
                            emitted += 1
    except Exception as e:
        logger.debug(f"EntityWatch radar check skipped: {e}")

    await session.commit()
    return {"evaluated_tenders": len(evaluated_portals), "emitted": emitted}
