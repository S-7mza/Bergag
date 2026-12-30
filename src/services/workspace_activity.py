"""Service layer for the cross-device BDC/AO workspace activity & resume trail.

Records chronological actions per `(tenant_id, portal_id)` and builds a unified
recent-work feed combining explicit `workspace_tender_events` with synthesized
history from existing DB tables (`ai_analysis_runs`, `tender_preparations`,
`supplier_price_evidence`, `user_tender_actions`, `agent_threads`) so users get
immediate value with zero cold-start.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import and_, delete, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.agent import AgentThread
from src.models.ai_auto import AiAnalysisRun
from src.models.preparation import TenderPreparation
from src.models.price_evidence import SupplierPriceEvidence
from src.models.profile import UserTenderAction
from src.models.tender import Buyer, Tender
from src.models.workspace import WorkspaceTenderEvent

logger = logging.getLogger(__name__)

# Canonical action catalog (used for default labels & separating passive views from real work)
WORK_EVENT_TYPES = {
    "dce_download_started",
    "dce_downloaded",
    "zip_uploaded",
    "ocr_completed",
    "ai_analysis_started",
    "ai_analysis_completed",
    "bpde_edited",
    "bpde_restored",
    "bpde_repriced",
    "price_simulated",
    "quote_added",
    "quote_selected",
    "doc_uploaded",
    "doc_downloaded",
    "prep_updated",
    "agent_chat",
    "pipeline_stage",
}


def _to_uuid(val: Any) -> Optional[uuid.UUID]:
    if val is None:
        return None
    if isinstance(val, uuid.UUID):
        return val
    try:
        return uuid.UUID(str(val))
    except Exception:
        return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _default_step_url(portal_id: int, source_type: str, event_type: str) -> str:
    src = (source_type or "bdc").lower()
    detail_url = f"/ao/{portal_id}" if src == "ao" else f"/avis/{portal_id}"
    if event_type in {
        "ai_analysis_started",
        "ai_analysis_completed",
        "bpde_edited",
        "bpde_restored",
        "bpde_repriced",
        "price_simulated",
        "quote_added",
        "quote_selected",
    }:
        return f"/dossier/{portal_id}/analyse"
    if event_type in {"prep_updated", "doc_uploaded", "doc_downloaded"}:
        return f"/dossier/{portal_id}/preparer"
    return detail_url


async def record_workspace_event(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    event_type: str,
    label: str,
    user_id: Any = None,
    user_email: Optional[str] = None,
    step_url: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
    dedupe_seconds: int = 0,
    commit: bool = False,
) -> Optional[WorkspaceTenderEvent]:
    """Safely logs a workspace event inside a savepoint so parent actions never fail."""
    tid = _to_uuid(tenant_id)
    uid = _to_uuid(user_id)
    pid = int(portal_id or 0)
    if not tid or pid <= 0 or not event_type:
        return None

    clean_type = str(event_type).strip()[:48]
    clean_label = str(label or clean_type).strip()[:240]
    clean_url = (str(step_url).strip()[:320] if step_url else None)
    clean_meta = dict(meta) if isinstance(meta, dict) else {}

    try:
        async with session.begin_nested():
            # Verify tender exists to avoid FK violations on deleted/transient IDs
            exists = (
                await session.execute(select(Tender.portal_id).where(Tender.portal_id == pid))
            ).scalar_one_or_none()
            if exists is None:
                return None

            if dedupe_seconds > 0:
                cutoff = _utc_now() - timedelta(seconds=int(dedupe_seconds))
                clauses = [
                    WorkspaceTenderEvent.tenant_id == tid,
                    WorkspaceTenderEvent.portal_id == pid,
                    WorkspaceTenderEvent.event_type == clean_type,
                    WorkspaceTenderEvent.created_at >= cutoff,
                ]
                if uid is not None:
                    clauses.append(WorkspaceTenderEvent.user_id == uid)
                existing = (
                    await session.execute(
                        select(WorkspaceTenderEvent)
                        .where(and_(*clauses))
                        .order_by(desc(WorkspaceTenderEvent.created_at))
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    existing.label = clean_label
                    existing.meta = clean_meta
                    if clean_url:
                        existing.step_url = clean_url
                    existing.created_at = _utc_now()
                    await session.flush()
                    if commit:
                        await session.commit()
                    return existing

            row = WorkspaceTenderEvent(
                tenant_id=tid,
                user_id=uid,
                user_email=(user_email or None),
                portal_id=pid,
                event_type=clean_type,
                label=clean_label,
                step_url=clean_url,
                meta=clean_meta,
            )
            session.add(row)
            await session.flush()
        if commit:
            await session.commit()
        return row
    except Exception as exc:
        logger.debug("workspace_activity log skipped (%s #%s): %s", clean_type, pid, exc)
        return None


async def record_workspace_event_bg(
    *,
    tenant_id: Any,
    portal_id: int,
    event_type: str,
    label: str,
    user_id: Any = None,
    user_email: Optional[str] = None,
    step_url: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
    dedupe_seconds: int = 0,
) -> None:
    """Standalone session wrapper for background tasks (e.g. TGR DCE download)."""
    try:
        from src.database.session import async_session_factory

        async with async_session_factory() as session:
            await record_workspace_event(
                session,
                tenant_id=tenant_id,
                portal_id=portal_id,
                event_type=event_type,
                label=label,
                user_id=user_id,
                user_email=user_email,
                step_url=step_url,
                meta=meta,
                dedupe_seconds=dedupe_seconds,
                commit=True,
            )
    except Exception as exc:
        logger.debug("workspace_activity bg log skipped (%s #%s): %s", event_type, portal_id, exc)


async def dismiss_workspace_tender(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
) -> int:
    """Clears explicit workspace history rows for a tender (never touches DCE/pipeline/analysis)."""
    tid = _to_uuid(tenant_id)
    if not tid:
        return 0
    res = await session.execute(
        delete(WorkspaceTenderEvent).where(
            WorkspaceTenderEvent.tenant_id == tid,
            WorkspaceTenderEvent.portal_id == int(portal_id),
        )
    )
    await session.commit()
    return int(res.rowcount or 0)


def _collapse_consecutive_same(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapses adjacent identical passive `opened` events so timelines stay readable."""
    out: List[Dict[str, Any]] = []
    for ev in events:
        if (
            out
            and ev["event_type"] == "opened"
            and out[-1]["event_type"] == "opened"
        ):
            out[-1] = ev
            continue
        out.append(ev)
    return out


async def get_recent_workspace_tenders(
    session: AsyncSession,
    *,
    tenant_id: Any,
    limit: int = 30,
    only_with_actions: bool = False,
    source_type: Optional[str] = None,
    search: Optional[str] = None,
    max_events_per_tender: int = 12,
) -> Dict[str, Any]:
    """Returns recent BDC/AO ordered by most recent activity, with numbered action steps."""
    tid = _to_uuid(tenant_id)
    if not tid:
        return {"items": [], "counts": {"total": 0, "with_actions": 0, "ao": 0, "bdc": 0, "active_ai": 0}}

    lim = max(1, min(int(limit or 30), 100))
    events_by_pid: Dict[int, List[Dict[str, Any]]] = {}
    explicit_pids: set[int] = set()

    # 1. Explicit workspace_tender_events (last 400 rows for this tenant)
    ev_rows = (
        await session.execute(
            select(WorkspaceTenderEvent)
            .where(WorkspaceTenderEvent.tenant_id == tid)
            .order_by(desc(WorkspaceTenderEvent.created_at))
            .limit(400)
        )
    ).scalars().all()
    for r in ev_rows:
        pid = int(r.portal_id)
        explicit_pids.add(pid)
        events_by_pid.setdefault(pid, []).append(
            {
                "event_type": r.event_type,
                "label": r.label,
                "step_url": r.step_url,
                "actor": (r.user_email or "").split("@")[0] if r.user_email else None,
                "meta": r.meta or {},
                "created_at": _ensure_utc(r.created_at),
                "synthetic": False,
            }
        )

    # 2. Synthesize history from existing tables for tenders without explicit events yet
    active_run_status_by_pid: Dict[int, str] = {}
    try:
        run_rows = (
            await session.execute(
                select(AiAnalysisRun)
                .where(AiAnalysisRun.tenant_id == tid)
                .order_by(desc(AiAnalysisRun.updated_at))
                .limit(60)
            )
        ).scalars().all()
        for rr in run_rows:
            pid = int(rr.portal_id)
            st = (rr.status or "").lower()
            if st in {"queued", "running", "stopped", "incomplete"} and pid not in active_run_status_by_pid:
                active_run_status_by_pid[pid] = st
            if pid in explicit_pids:
                continue
            dt = _ensure_utc(rr.completed_at or rr.updated_at or rr.created_at)
            ev_type = "ai_analysis_completed" if st in {"ok", "completed"} else "ai_analysis_started"
            ev_label = (
                "Analyse IA terminée"
                if st in {"ok", "completed"}
                else (
                    "Analyse IA en cours"
                    if st in {"queued", "running"}
                    else "Analyse IA arrêtée — à reprendre"
                )
            )
            events_by_pid.setdefault(pid, []).append(
                {
                    "event_type": ev_type,
                    "label": ev_label,
                    "step_url": f"/dossier/{pid}/analyse",
                    "actor": None,
                    "meta": {"status": st, "run_id": str(rr.id)},
                    "created_at": dt,
                    "synthetic": True,
                }
            )
    except Exception as exc:
        logger.debug("workspace synthesis (ai_analysis_runs) skipped: %s", exc)

    try:
        prep_rows = (
            await session.execute(
                select(TenderPreparation)
                .where(TenderPreparation.tenant_id == tid)
                .order_by(desc(TenderPreparation.updated_at))
                .limit(60)
            )
        ).scalars().all()
        for pr in prep_rows:
            pid = int(pr.portal_id)
            if pid in explicit_pids:
                continue
            events_by_pid.setdefault(pid, []).append(
                {
                    "event_type": "prep_updated",
                    "label": "Préparation de l'offre enregistrée",
                    "step_url": f"/dossier/{pid}/preparer",
                    "actor": None,
                    "meta": {},
                    "created_at": _ensure_utc(pr.updated_at or pr.created_at),
                    "synthetic": True,
                }
            )
    except Exception as exc:
        logger.debug("workspace synthesis (tender_preparations) skipped: %s", exc)

    try:
        ev_quotes = (
            await session.execute(
                select(SupplierPriceEvidence)
                .where(SupplierPriceEvidence.tenant_id == tid)
                .order_by(desc(SupplierPriceEvidence.updated_at))
                .limit(80)
            )
        ).scalars().all()
        seen_quote_pids: set[int] = set()
        for qr in ev_quotes:
            pid = int(qr.portal_id)
            if pid in explicit_pids or pid in seen_quote_pids:
                continue
            seen_quote_pids.add(pid)
            events_by_pid.setdefault(pid, []).append(
                {
                    "event_type": "quote_selected" if getattr(qr, "is_selected", False) else "quote_added",
                    "label": (
                        f"Devis fournisseur retenu ({qr.supplier_name or '—'})"
                        if getattr(qr, "is_selected", False)
                        else f"Devis fournisseur enregistré ({qr.supplier_name or '—'})"
                    ),
                    "step_url": f"/dossier/{pid}/analyse",
                    "actor": None,
                    "meta": {},
                    "created_at": _ensure_utc(qr.updated_at or qr.created_at),
                    "synthetic": True,
                }
            )
    except Exception as exc:
        logger.debug("workspace synthesis (supplier_price_evidence) skipped: %s", exc)

    try:
        thread_rows = (
            await session.execute(
                select(AgentThread)
                .where(AgentThread.tenant_id == tid, AgentThread.portal_id.isnot(None))
                .order_by(desc(AgentThread.updated_at))
                .limit(60)
            )
        ).scalars().all()
        seen_thread_pids: set[int] = set()
        for tr in thread_rows:
            if tr.portal_id is None:
                continue
            pid = int(tr.portal_id)
            if pid in explicit_pids or pid in seen_thread_pids:
                continue
            seen_thread_pids.add(pid)
            events_by_pid.setdefault(pid, []).append(
                {
                    "event_type": "agent_chat",
                    "label": "Échange avec Mostachar AI",
                    "step_url": f"/dossier/{pid}/analyse",
                    "actor": None,
                    "meta": {},
                    "created_at": _ensure_utc(tr.updated_at or tr.created_at),
                    "synthetic": True,
                }
            )
    except Exception as exc:
        logger.debug("workspace synthesis (agent_threads) skipped: %s", exc)

    # 3. Formal pipeline stages (so cards show whether the tender is already shortlisted/tracked)
    pipeline_by_pid: Dict[int, str] = {}
    try:
        act_rows = (
            await session.execute(
                select(UserTenderAction)
                .where(UserTenderAction.tenant_id == tid)
                .order_by(desc(UserTenderAction.actioned_at))
                .limit(200)
            )
        ).scalars().all()
        for ar in act_rows:
            pid = int(ar.tender_id)
            if ar.action in {"deleted", "removed"}:
                continue
            if pid not in pipeline_by_pid:
                pipeline_by_pid[pid] = ar.action
    except Exception as exc:
        logger.debug("workspace pipeline lookup skipped: %s", exc)

    if not events_by_pid:
        return {"items": [], "counts": {"total": 0, "with_actions": 0, "ao": 0, "bdc": 0, "active_ai": 0}}

    # 4. Hydrate tender metadata
    all_pids = list(events_by_pid.keys())
    tender_rows = (
        await session.execute(
            select(Tender, Buyer.official_name)
            .outerjoin(Buyer, Tender.buyer_id == Buyer.id)
            .where(Tender.portal_id.in_(all_pids))
        )
    ).all()
    tenders_map: Dict[int, tuple[Tender, Optional[str]]] = {
        int(t.portal_id): (t, bname) for t, bname in tender_rows
    }

    q = (search or "").strip().lower()
    src_filter = (source_type or "").strip().lower()
    if src_filter not in {"ao", "bdc"}:
        src_filter = ""

    items: List[Dict[str, Any]] = []
    counts = {"total": 0, "with_actions": 0, "ao": 0, "bdc": 0, "active_ai": 0}

    for pid, raw_events in events_by_pid.items():
        if pid not in tenders_map:
            continue
        tender, buyer_name = tenders_map[pid]
        src = (tender.source_type or "bdc").lower()

        # Sort oldest -> newest, collapse redundant adjacent `opened` rows, keep tail
        sorted_evs = sorted(
            raw_events,
            key=lambda e: e["created_at"] or datetime(1970, 1, 1, tzinfo=timezone.utc),
        )
        collapsed = _collapse_consecutive_same(sorted_evs)
        has_work = any(e["event_type"] in WORK_EVENT_TYPES for e in collapsed)
        active_ai = active_run_status_by_pid.get(pid)

        counts["total"] += 1
        if has_work:
            counts["with_actions"] += 1
        if src == "ao":
            counts["ao"] += 1
        else:
            counts["bdc"] += 1
        if active_ai:
            counts["active_ai"] += 1

        if only_with_actions and not has_work:
            continue
        if src_filter and src != src_filter:
            continue
        if q:
            hay = " ".join(
                [
                    str(pid),
                    tender.reference or "",
                    tender.title or "",
                    buyer_name or "",
                    " ".join(e["label"] for e in collapsed),
                ]
            ).lower()
            if q not in hay:
                continue

        # Number chronologically (1, 2, 3...) — show latest `max_events_per_tender`
        tail = collapsed[-max_events_per_tender:]
        offset = len(collapsed) - len(tail)
        numbered_events = []
        for idx, e in enumerate(tail):
            ev_url = e.get("step_url") or _default_step_url(pid, src, e["event_type"])
            numbered_events.append(
                {
                    "step_num": offset + idx + 1,
                    "event_type": e["event_type"],
                    "label": e["label"],
                    "step_url": ev_url,
                    "actor": e.get("actor"),
                    "meta": e.get("meta") or {},
                    "created_at": e["created_at"].isoformat() if e["created_at"] else None,
                    "is_work": e["event_type"] in WORK_EVENT_TYPES,
                }
            )

        last_ev = numbered_events[-1]
        last_dt = collapsed[-1]["created_at"]
        # Prefer last substantive work event's URL if the very last row was just a passive view
        resume_url = last_ev["step_url"]
        if not last_ev["is_work"] and has_work:
            for e in reversed(numbered_events):
                if e["is_work"] and e.get("step_url"):
                    resume_url = e["step_url"]
                    break

        items.append(
            {
                "portal_id": pid,
                "source_type": src,
                "reference": tender.reference or "",
                "title": tender.title or f"Consultation #{pid}",
                "buyer_name": buyer_name or "Acheteur Public",
                "deadline_at": _ensure_utc(tender.deadline_at).isoformat() if tender.deadline_at else None,
                "status": tender.status or "active",
                "last_action_at": last_dt.isoformat() if last_dt else None,
                "last_event_type": last_ev["event_type"],
                "last_event_label": last_ev["label"],
                "resume_url": resume_url,
                "action_count": len(collapsed),
                "has_work_in_progress": has_work,
                "in_pipeline": pid in pipeline_by_pid,
                "pipeline_stage": pipeline_by_pid.get(pid),
                "active_run_status": active_ai,
                "events": numbered_events,
                "_sort_dt": last_dt or datetime(1970, 1, 1, tzinfo=timezone.utc),
            }
        )

    items.sort(key=lambda x: x["_sort_dt"], reverse=True)
    for it in items:
        it.pop("_sort_dt", None)

    return {"items": items[:lim], "counts": counts}
