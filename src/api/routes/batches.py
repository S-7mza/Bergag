import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional, List
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from src.api.auth import User, require_role, user_can_access_profile
from src.database.session import get_db_session
from src.engine.batch_manager import batch_manager
from src.models.tender import Tender

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/ingestion", tags=["Admin Ingestion Batches & Quality"])

class TriggerBatchRequest(BaseModel):
    pages: int = Field(default=2, ge=1, le=100, description="Nombre de pages de 50 avis à ingérer (jusqu'à 100 pages / 5000 avis)")
    send_emails: bool = Field(default=True, description="Expédier les alertes Gmail pour les offres GO")
    queue_if_running: bool = Field(default=False, description="Attendre la fin du lot actif avant de démarrer")
    force: bool = Field(default=False, description="Forcer l'arrêt du lot actif et démarrer immédiatement")

class RemediateRequest(BaseModel):
    pages: int = Field(default=3, ge=1, le=100, description="Nombre de pages de rattrapage (jusqu'à 100 pages)")
    reason: Optional[str] = Field(default="Rattrapage diagnostique des lots manqués", description="Motif de l'opération")

class DateAuditReconcileRequest(BaseModel):
    date: str = Field(default="19/11/2026", description="Date ciblée ou date de début (DD/MM/YYYY)")
    end_date: Optional[str] = Field(default=None, description="Date de fin optionnelle pour plage (DD/MM/YYYY)")
    period_mode: str = Field(default="day", description="Mode de période ('day', 'range', 'month')")
    portal_ids: List[int] = Field(default_factory=list, description="Liste des identifiants BDC manquants à importer (ou vide pour auto-détection)")

class ActiveAuditReconcileRequest(BaseModel):
    portal_ids: List[int] = Field(default_factory=list, description="Liste des identifiants BDC actifs manquants à importer (ou vide pour auto-détection)")
    sync_all: bool = Field(default=False, description="Activer la synchronisation 100% de tous les avis actifs")

class SyncAllActiveRequest(BaseModel):
    portal_ids: Optional[List[int]] = Field(default=None, description="Identifiants spécifiques ou null pour balayage complet")
    queue_if_running: bool = Field(default=False, description="Attendre la fin du lot actif avant de démarrer")
    force: bool = Field(default=False, description="Forcer l'arrêt du lot actif et démarrer immédiatement")

class TriggerHistoricalBatchRequest(BaseModel):
    start_date: str = Field(description="Date de début (DD/MM/YYYY)")
    end_date: Optional[str] = Field(default=None, description="Date de fin optionnelle pour plage (DD/MM/YYYY)")
    period_mode: str = Field(default="range", description="Mode de période ('day', 'range', 'month')")
    pages: int = Field(default=20, ge=1, le=2000, description="Nombre max de pages (50 avis/page, jusqu'à 2000 pages)")
    start_page: Optional[int] = Field(default=None, ge=1, le=25000, description="Page de départ explicite (sinon Seeker auto)")
    auto_seek: bool = Field(default=True, description="Positionnement automatique O(log P) sur la 1ère page manquante")
    send_emails: bool = Field(default=False, description="Expédier les alertes pour les avis historiques")
    queue_if_running: bool = Field(default=False, description="Attendre la fin du lot actif avant de démarrer")
    force: bool = Field(default=False, description="Forcer l'arrêt du lot actif et démarrer immédiatement")

@router.get("/dashboard")
async def get_ingestion_dashboard(
    user: User = Depends(require_role(["admin", "analyst"])),
    session: AsyncSession = Depends(get_db_session),
):
    """
    Returns complete Ingestion Control Center state, enriched with cross-worker Redis live
    progress, resumable checkpointed batches, deferred queue visibility, and Zero-Loss retry queue summary.
    """
    from src.core.redis_bus import get_ingestion_lock, get_live_ingestion_state, list_deferred_jobs
    from src.ingestion.coordinator import IngestionCoordinator

    def _is_live(payload: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(payload, dict):
            return False
        st = str(payload.get("status") or "in_progress").lower()
        return st in ("in_progress", "resuming", "running")

    state = await batch_manager.get_dashboard_state()
    if state.get("active_batch") and not _is_live(state.get("active_batch")):
        state = dict(state)
        state["active_batch"] = None
    if not state.get("active_batch"):
        live_bdc = await get_live_ingestion_state("bdc")
        if _is_live(live_bdc):
            state = dict(state)
            state["active_batch"] = live_bdc
    try:
        retry_summary = await IngestionCoordinator.get_retry_queue_summary(session, limit=40)
    except Exception:
        retry_summary = {"pending_count": 0, "dead_letter_count": 0, "resolved_count": 0, "due_now_count": 0, "items": []}
    try:
        resumable = await IngestionCoordinator.list_resumable_batches(session, limit=10)
    except Exception:
        resumable = []
    try:
        queued_jobs = await list_deferred_jobs()
    except Exception:
        queued_jobs = []
    live_ao = await get_live_ingestion_state("ao")
    live_awards = await get_live_ingestion_state("awards")
    if not _is_live(live_ao):
        live_ao = None
    if not _is_live(live_awards):
        live_awards = None
    lock_info = await get_ingestion_lock("bdc")
    state = dict(state)
    state["retry_queue"] = retry_summary
    state["distributed_lock"] = lock_info
    state["resumable_batches"] = resumable
    state["queued_jobs"] = queued_jobs
    state["live_pipelines"] = {
        "bdc": state.get("active_batch"),
        "ao": live_ao,
        "awards": live_awards,
    }
    return state


@router.get("/live-progress")
async def get_live_ingestion_progress(
    last_batch_id: Optional[str] = Query(None, description="Optional previously tracked batch_id to verify final DB status"),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Ultra-lightweight Redis-only endpoint for PWA OS notifications & live polling.
    Returns active BDC, AO, and Awards ingestion batch progress with zero DB queries
    unless `last_batch_id` disappeared from active Redis state and needs authoritative verification.
    """
    from src.core.redis_bus import get_live_ingestion_state

    active_batches = []
    for dom in ("bdc", "ao", "awards"):
        st = None
        try:
            st = await get_live_ingestion_state(dom)
        except Exception:
            st = None
        if st is None and dom == "bdc":
            in_mem = getattr(batch_manager, "active_batch", None)
            if in_mem is not None:
                st = in_mem.to_dict()
        elif st is None and dom == "ao":
            try:
                from src.ingestion.ao.pipeline import ao_ingestion_manager
                if ao_ingestion_manager.is_running and ao_ingestion_manager.current_run:
                    st = dict(ao_ingestion_manager.current_run)
                    st.setdefault("status", "in_progress")
                    st.setdefault("current_step", st.get("phase_label") or st.get("current_item") or "Sync AO en cours...")
            except Exception:
                pass
        elif st is None and dom == "awards":
            try:
                from src.ingestion.batches.manager import awards_batch_manager
                if awards_batch_manager.is_sync_running() and awards_batch_manager.active_job:
                    st = awards_batch_manager.active_job.to_dict()
                    st.setdefault("tenders_ingested", int(st.get("awards_ingested") or 0))
            except Exception:
                pass
        if isinstance(st, dict) and st.get("status") in ("in_progress", "resuming", "running") and st.get("batch_id"):
            # Ignore stale Redis snapshots left behind by crashed/redeployed workers (>5 min without update)
            upd_raw = st.get("updated_at") or st.get("started_at")
            is_fresh = True
            if upd_raw:
                try:
                    upd_dt = datetime.fromisoformat(str(upd_raw).replace("Z", "+00:00"))
                    if upd_dt.tzinfo is None:
                        upd_dt = upd_dt.replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - upd_dt).total_seconds() > 300:
                        is_fresh = False
                except Exception:
                    pass
            if is_fresh:
                item = dict(st)
                item.setdefault("domain", dom)
                if dom == "ao":
                    item["tenders_ingested"] = int(
                        item.get("tenders_ingested")
                        or (int(item.get("ingested") or 0) + int(item.get("awards_ingested") or 0))
                    )
                    item.setdefault("current_step", item.get("phase_label") or item.get("current_item") or "Sync AO en cours...")
                active_batches.append(item)

    primary = active_batches[0] if active_batches else None
    last_batch_resolution: Optional[Dict[str, Any]] = None
    if last_batch_id and not any(str(b.get("batch_id") or "") == str(last_batch_id) for b in active_batches):
        try:
            from sqlalchemy import select
            from src.database.session import async_session_factory
            from src.models.batch import IngestionBatch
            async with async_session_factory() as r_sess:
                b_row = (
                    await r_sess.execute(select(IngestionBatch).where(IngestionBatch.batch_id == str(last_batch_id)))
                ).scalar_one_or_none()
                if b_row is not None:
                    rec_sum = dict(b_row.reconciliation_summary or {}) if isinstance(b_row.reconciliation_summary, dict) else {}
                    last_batch_resolution = {
                        "batch_id": b_row.batch_id,
                        "domain": b_row.domain,
                        "status": b_row.status,
                        "tenders_ingested": int(b_row.tenders_ingested or 0),
                        "errors_count": int(b_row.errors_count or 0),
                        "missing_reached": int(rec_sum.get("missing_ao_ids_count") or b_row.tenders_ingested or 0),
                        "updated_count": int(rec_sum.get("excluded_existing_count") or 0),
                    }
        except Exception:
            pass

    return {
        "has_active": bool(active_batches),
        "primary": primary,
        "active_batches": active_batches,
        "last_batch_resolution": last_batch_resolution,
    }


@router.get("/daily-volume")
async def get_daily_ingestion_volume(
    days: int = Query(14, ge=1, le=90, description="Number of days for the daily breakdown (7, 14, 30, 60)"),
    user: User = Depends(require_role(["admin", "analyst"])),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """
    Returns daily ingested BDC and AO counts over the requested window (plus 7d and 14d KPIs)
    so admins can immediately see whether daily ingestion is healthy or under-ingesting.
    """
    now_utc = datetime.now(timezone.utc)
    today_date = now_utc.date()
    window_days = max(days, 14)
    cutoff_dt = datetime.combine(today_date - timedelta(days=window_days - 1), datetime.min.time(), tzinfo=timezone.utc)

    ts_col = func.coalesce(Tender.created_at, Tender.published_at)
    day_col = func.date(ts_col).label("ingest_day")
    stmt = (
        select(
            day_col,
            Tender.source_type,
            func.count(Tender.portal_id).label("cnt"),
        )
        .where(ts_col >= cutoff_dt)
        .group_by(day_col, Tender.source_type)
    )
    res = await session.execute(stmt)
    counts_by_day: Dict[str, Dict[str, int]] = {}
    for row in res.all():
        d_raw = row.ingest_day
        d_key = d_raw.isoformat() if hasattr(d_raw, "isoformat") else str(d_raw)[:10]
        bucket = counts_by_day.setdefault(d_key, {"bdc": 0, "ao": 0})
        src = (row.source_type or "bdc").lower()
        if src == "ao":
            bucket["ao"] += int(row.cnt or 0)
        else:
            bucket["bdc"] += int(row.cnt or 0)

    # Build 14-day baseline averages
    last_14d_list = []
    for offset in range(13, -1, -1):
        d = today_date - timedelta(days=offset)
        c = counts_by_day.get(d.isoformat(), {"bdc": 0, "ao": 0})
        last_14d_list.append((d, c["bdc"], c["ao"], c["bdc"] + c["ao"]))

    last_14d_bdc = sum(x[1] for x in last_14d_list)
    last_14d_ao = sum(x[2] for x in last_14d_list)
    last_14d_total = last_14d_bdc + last_14d_ao
    avg_14d_bdc = round(last_14d_bdc / 14.0, 1)
    avg_14d_ao = round(last_14d_ao / 14.0, 1)
    avg_14d_total = round(last_14d_total / 14.0, 1)

    last_7d_list = last_14d_list[-7:]
    last_7d_bdc = sum(x[1] for x in last_7d_list)
    last_7d_ao = sum(x[2] for x in last_7d_list)
    avg_7d_bdc = round(last_7d_bdc / 7.0, 1)
    avg_7d_ao = round(last_7d_ao / 7.0, 1)

    today_c = counts_by_day.get(today_date.isoformat(), {"bdc": 0, "ao": 0})
    yesterday_c = counts_by_day.get((today_date - timedelta(days=1)).isoformat(), {"bdc": 0, "ao": 0})

    day_names_fr = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]
    daily_series: List[Dict[str, Any]] = []
    max_total = 1
    for offset in range(days - 1, -1, -1):
        d = today_date - timedelta(days=offset)
        c = counts_by_day.get(d.isoformat(), {"bdc": 0, "ao": 0})
        tot = c["bdc"] + c["ao"]
        if tot > max_total:
            max_total = tot
        is_weekend = d.weekday() >= 5
        if tot == 0:
            status = "weekend" if is_weekend else "zero"
        elif avg_14d_total >= 4 and tot < (avg_14d_total * 0.4):
            status = "low"
        else:
            status = "ok"
        daily_series.append({
            "date": d.isoformat(),
            "label": d.strftime("%d/%m"),
            "weekday": day_names_fr[d.weekday()],
            "is_today": d == today_date,
            "is_weekend": is_weekend,
            "bdc_count": c["bdc"],
            "ao_count": c["ao"],
            "total": tot,
            "health_status": status,
        })

    period_bdc = sum(x["bdc_count"] for x in daily_series)
    period_ao = sum(x["ao_count"] for x in daily_series)
    avg_period_bdc = round(period_bdc / max(days, 1), 1)
    avg_period_ao = round(period_ao / max(days, 1), 1)

    today_tot = today_c["bdc"] + today_c["ao"]
    if today_tot == 0 and today_date.weekday() < 5:
        overall_health = "critical"
        verdict = f"⚠️ 0 avis ingéré aujourd'hui (moy. 14j : {avg_14d_bdc} BDC + {avg_14d_ao} AO / jour)"
    elif avg_14d_total >= 4 and today_tot < (avg_14d_total * 0.4) and today_date.weekday() < 5:
        overall_health = "warning"
        verdict = f"⚠️ Rythme bas aujourd'hui ({today_c['bdc']} BDC, {today_c['ao']} AO) vs moy. {avg_14d_total}/j"
    else:
        overall_health = "ok"
        verdict = f"✅ Rythme normal : {avg_7d_bdc} BDC/j & {avg_7d_ao} AO/j sur les 7 derniers jours"

    return {
        "days": days,
        "max_daily_total": max_total,
        "overall_health": overall_health,
        "verdict": verdict,
        "today": {"bdc": today_c["bdc"], "ao": today_c["ao"], "total": today_tot},
        "yesterday": {"bdc": yesterday_c["bdc"], "ao": yesterday_c["ao"], "total": yesterday_c["bdc"] + yesterday_c["ao"]},
        "last_7d": {"bdc": last_7d_bdc, "ao": last_7d_ao, "total": last_7d_bdc + last_7d_ao, "avg_bdc": avg_7d_bdc, "avg_ao": avg_7d_ao},
        "last_14d": {"bdc": last_14d_bdc, "ao": last_14d_ao, "total": last_14d_total, "avg_bdc": avg_14d_bdc, "avg_ao": avg_14d_ao, "avg_total": avg_14d_total},
        "period": {"days": days, "bdc": period_bdc, "ao": period_ao, "total": period_bdc + period_ao, "avg_bdc": avg_period_bdc, "avg_ao": avg_period_ao},
        "daily_series": daily_series,
    }


@router.get("/daily-plan")
async def get_daily_ingestion_plan(
    date: Optional[str] = Query(None, description="Date cible YYYY-MM-DD (défaut: aujourd'hui Africa/Casablanca)"),
    days: int = Query(14, ge=7, le=31, description="Nombre de jours pour le mini-calendrier"),
    user: User = Depends(require_role(["admin", "analyst"])),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """
    Returns an hour-by-hour automatic ingestion plan & execution status for a given date,
    plus a multi-day status calendar and automatic-run issue diagnostics.
    Complements the raw Historique des Lots table.
    """
    from zoneinfo import ZoneInfo
    from src.config.settings import settings
    from src.ingestion.ao.pipeline import ao_ingestion_manager
    from src.ingestion.batches.manager import awards_batch_manager
    from src.models.tender import EmailDispatchLog

    try:
        tz = ZoneInfo(settings.digest_timezone)
    except Exception:
        tz = timezone.utc

    now_local = datetime.now(tz)
    today_local = now_local.date()
    try:
        selected_date = datetime.strptime(date, "%Y-%m-%d").date() if date else today_local
    except ValueError:
        selected_date = today_local

    selected_str = selected_date.isoformat()
    is_today = selected_date == today_local
    is_past = selected_date < today_local
    now_mins = now_local.hour * 60 + now_local.minute

    def _parse_local_dt(raw: Any) -> Optional[datetime]:
        if not raw:
            return None
        try:
            if isinstance(raw, datetime):
                dt = raw
            else:
                s = str(raw).strip()
                if "/" in s[:10]:
                    dt = datetime.strptime(s[:19], "%d/%m/%Y %H:%M:%S" if len(s) >= 19 else "%d/%m/%Y")
                else:
                    s = s.replace(" ", "T")
                    if s.endswith("Z"):
                        s = s[:-1] + "+00:00"
                    dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(tz)
        except Exception:
            return None

    def _is_auto_trigger(trigger_type: str, triggered_by: str) -> bool:
        tt = (trigger_type or "").lower()
        tb = (triggered_by or "").lower()
        if tt in ("scheduled", "active_sync_100_pct", "auto"):
            return True
        return any(k in tb for k in ("daemon", "arq", "système", "system", "auto", "scheduler", "cron"))

    # 1. Gather all BDC, AO, and Awards runs across memory/ledgers
    all_runs: List[Dict[str, Any]] = []

    try:
        bdc_state = await batch_manager.get_dashboard_state()
        bdc_list = list(bdc_state.get("recent_batches") or bdc_state.get("batches") or [])
        if bdc_state.get("active_batch"):
            ab = bdc_state["active_batch"]
            if not any(x.get("batch_id") == ab.get("batch_id") for x in bdc_list):
                bdc_list.insert(0, ab)
        for b in bdc_list:
            dt_start = _parse_local_dt(b.get("started_at"))
            if not dt_start:
                continue
            dt_end = _parse_local_dt(b.get("completed_at") or b.get("finished_at"))
            err_cnt = int(b.get("errors_count") or 0)
            raw_st = str(b.get("status") or "completed")
            st = "partial" if (raw_st == "completed" and err_cnt > 0) else raw_st
            trig_type = str(b.get("trigger_type") or "")
            trig_by = str(b.get("triggered_by") or b.get("trigger_label") or "")
            all_runs.append({
                "source_kind": "bdc",
                "batch_id": b.get("batch_id") or b.get("id") or "BDC",
                "date": dt_start.date().isoformat(),
                "hour": dt_start.hour,
                "minute": dt_start.minute,
                "started_hhmm": dt_start.strftime("%H:%M"),
                "ended_hhmm": dt_end.strftime("%H:%M") if dt_end else None,
                "duration_seconds": round((dt_end - dt_start).total_seconds(), 1) if dt_end else None,
                "trigger_type": trig_type,
                "triggered_by": trig_by,
                "is_auto": _is_auto_trigger(trig_type, trig_by),
                "is_daily_full": trig_type == "active_sync_100_pct" or "100%" in trig_by,
                "status": st,
                "ingested": int(b.get("tenders_ingested") or b.get("new_tenders") or 0),
                "fetched": int(b.get("cards_scraped") or b.get("total_fetched") or 0),
                "errors": err_cnt,
                "issue_summary": b.get("error_message") or (f"{err_cnt} erreur(s) pendant la collecte BDC" if err_cnt > 0 else None),
            })
    except Exception as e:
        logger.debug(f"[DailyPlan] BDC gather failed: {e}")

    try:
        ao_state = ao_ingestion_manager.get_state()
        ao_list = list(ao_state.get("history") or [])
        if ao_state.get("is_running") and ao_state.get("current_run"):
            cr = ao_state["current_run"]
            if not any(x.get("batch_id") == cr.get("batch_id") for x in ao_list):
                ao_list.insert(0, cr)
        for h in ao_list:
            dt_start = _parse_local_dt(h.get("started_at") or h.get("finished_at"))
            if not dt_start:
                continue
            dt_end = _parse_local_dt(h.get("finished_at"))
            err_cnt = int(h.get("errors") or 0)
            raw_st = str(h.get("status") or "completed")
            st = "partial" if (raw_st == "completed" and err_cnt > 0) else raw_st
            trig_by = str(h.get("triggered_by") or "")
            max_p = int(h.get("max_pages") or 0)
            all_runs.append({
                "source_kind": "ao",
                "batch_id": h.get("batch_id") or "AO",
                "date": dt_start.date().isoformat(),
                "hour": dt_start.hour,
                "minute": dt_start.minute,
                "started_hhmm": dt_start.strftime("%H:%M"),
                "ended_hhmm": dt_end.strftime("%H:%M") if dt_end else None,
                "duration_seconds": round((dt_end - dt_start).total_seconds(), 1) if dt_end else None,
                "trigger_type": str(h.get("type") or "ao"),
                "triggered_by": trig_by,
                "is_auto": _is_auto_trigger("", trig_by),
                "is_daily_full": max_p >= 20 or "100%" in trig_by or "-am" in trig_by.lower(),
                "status": st,
                "ingested": int(h.get("ingested") or 0) + int(h.get("awards_ingested") or 0),
                "fetched": int(h.get("pages_fetched") or max_p),
                "errors": err_cnt,
                "issue_summary": h.get("error_message") or (f"{err_cnt} erreur(s) AO" if err_cnt > 0 else None),
            })
    except Exception as e:
        logger.debug(f"[DailyPlan] AO gather failed: {e}")

    try:
        aw_state = awards_batch_manager.get_dashboard_state()
        aw_list = list(aw_state.get("history") or [])
        if aw_state.get("is_running") and aw_state.get("active_job"):
            aj = aw_state["active_job"]
            if not any(x.get("batch_id") == aj.get("batch_id") for x in aw_list):
                aw_list.insert(0, aj)
        for a in aw_list:
            dt_start = _parse_local_dt(a.get("started_at"))
            if not dt_start:
                continue
            dt_end = _parse_local_dt(a.get("completed_at"))
            err_cnt = int(a.get("errors_count") or 0)
            raw_st = str(a.get("status") or "completed")
            st = "partial" if (raw_st in ("completed", "completed_with_errors") and err_cnt > 0) else raw_st
            trig_by = str(a.get("triggered_by") or "")
            all_runs.append({
                "source_kind": "awards",
                "batch_id": a.get("batch_id") or "AW",
                "date": dt_start.date().isoformat(),
                "hour": dt_start.hour,
                "minute": dt_start.minute,
                "started_hhmm": dt_start.strftime("%H:%M"),
                "ended_hhmm": dt_end.strftime("%H:%M") if dt_end else None,
                "duration_seconds": round(float(a.get("duration_seconds") or 0), 1),
                "trigger_type": "awards",
                "triggered_by": trig_by,
                "is_auto": _is_auto_trigger("", trig_by),
                "is_daily_full": False,
                "status": st,
                "ingested": int(a.get("awards_ingested") or 0),
                "fetched": int(a.get("pages_completed") or a.get("pages_requested") or 0),
                "errors": err_cnt,
                "issue_summary": a.get("error_details") or (f"{err_cnt} erreur(s) Awards" if err_cnt > 0 else None),
            })
    except Exception as e:
        logger.debug(f"[DailyPlan] Awards gather failed: {e}")

    # 2. Check Daily Digest email logs & watermarks for selected_date
    digest_logs_for_day: List[Dict[str, Any]] = []
    watermarks_map: Dict[str, Optional[str]] = {}
    try:
        from src.core.tenant_context import parse_tenant_uuid

        day_start_utc = datetime.combine(selected_date, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
        day_end_utc = datetime.combine(selected_date, datetime.max.time(), tzinfo=tz).astimezone(timezone.utc)
        em_stmt = (
            select(EmailDispatchLog)
            .where(EmailDispatchLog.email_type == "daily_digest")
            .where(EmailDispatchLog.sent_at >= day_start_utc)
            .where(EmailDispatchLog.sent_at <= day_end_utc)
        )
        if not getattr(user, "is_platform_admin", False):
            em_stmt = em_stmt.where(EmailDispatchLog.tenant_id == parse_tenant_uuid(user.tenant_id))
        res_em = await session.execute(em_stmt)
        for em in res_em.scalars().all():
            dt_em = _parse_local_dt(em.sent_at)
            digest_logs_for_day.append({
                "source_kind": "digest",
                "batch_id": f"DIGEST-{dt_em.strftime('%H%M') if dt_em else '0900'}",
                "date": selected_str,
                "hour": dt_em.hour if dt_em else settings.daily_digest_hour,
                "minute": dt_em.minute if dt_em else settings.daily_digest_minute,
                "started_hhmm": dt_em.strftime("%H:%M") if dt_em else f"{settings.daily_digest_hour:02d}:{settings.daily_digest_minute:02d}",
                "ended_hhmm": dt_em.strftime("%H:%M") if dt_em else None,
                "duration_seconds": None,
                "trigger_type": "daily_digest",
                "triggered_by": "Daemon Digest",
                "is_auto": True,
                "is_daily_full": True,
                "status": "completed" if em.status == "sent" else "failed",
                "ingested": int(em.offers_count or 0),
                "fetched": int(em.offers_count or 0),
                "errors": 0 if em.status == "sent" else 1,
                "issue_summary": em.error_message,
            })
    except Exception as e:
        logger.debug(f"[DailyPlan] EmailDispatchLog check skipped: {e}")

    try:
        from src.ingestion.coordinator import IngestionCoordinator
        for jkey in ("bdc_daily_sync", "ao_daily_sync", "daily_digest"):
            wm = await IngestionCoordinator.get_watermark(session, jkey)
            if wm:
                watermarks_map[jkey] = wm.last_run_date
    except Exception:
        pass

    # 3. Build calendar strip (last `days` days ending max(today_local, selected_date))
    cal_end = max(today_local, selected_date)
    runs_by_date: Dict[str, List[Dict[str, Any]]] = {}
    for r in all_runs:
        runs_by_date.setdefault(r["date"], []).append(r)

    calendar_days: List[Dict[str, Any]] = []
    for offset in range(days - 1, -1, -1):
        d = cal_end - timedelta(days=offset)
        d_str = d.isoformat()
        d_runs = runs_by_date.get(d_str, [])
        auto_runs = [r for r in d_runs if r["is_auto"]]
        err_total = sum(int(r.get("errors") or 0) for r in d_runs)
        has_fail = any(r["status"] in ("failed", "interrupted", "aborted") for r in d_runs)
        has_partial = err_total > 0 or any(r["status"] in ("partial", "completed_with_errors") for r in d_runs)
        has_running = any(r["status"] == "in_progress" for r in d_runs)
        if has_running:
            day_status = "running"
        elif has_fail:
            day_status = "failed"
        elif has_partial:
            day_status = "partial"
        elif d_runs:
            day_status = "completed"
        else:
            day_status = "empty"

        calendar_days.append({
            "date": d_str,
            "day_num": d.day,
            "weekday_short": ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"][d.weekday()],
            "is_today": d == today_local,
            "is_selected": d == selected_date,
            "status": day_status,
            "total_runs": len(d_runs),
            "auto_runs": len(auto_runs),
            "errors_total": err_total,
            "ingested_total": sum(int(r.get("ingested") or 0) for r in d_runs),
        })

    # 4. Build Hour-by-Hour Planned Schedule for selected_date
    day_runs = list(runs_by_date.get(selected_str, []))
    use_arq = bool(getattr(settings, "use_unified_arq_scheduler", False))

    planned_defs: List[Dict[str, Any]] = []
    if use_arq:
        planned_defs.append({
            "slot_id": "bdc_daily",
            "hour": 6,
            "minute": 45,
            "title": "Sync Quotidien 100% BDC",
            "domain": "bdc",
            "match_kind": "bdc_daily",
        })
        planned_defs.append({
            "slot_id": "ao_daily",
            "hour": 7,
            "minute": 30,
            "title": "Sync Quotidien 100% AO",
            "domain": "ao",
            "match_kind": "ao_daily",
        })
    else:
        planned_defs.append({
            "slot_id": "bdc_daily",
            "hour": settings.daily_sync_hour,
            "minute": settings.daily_sync_minute,
            "title": "Sync Quotidien 100% BDC",
            "domain": "bdc",
            "match_kind": "bdc_daily",
        })
        planned_defs.append({
            "slot_id": "ao_daily_am",
            "hour": settings.ao_sync_hour,
            "minute": settings.ao_sync_minute,
            "title": "Sync Quotidien 100% AO (Matin)",
            "domain": "ao",
            "match_kind": "ao_daily",
        })

    if settings.alert_enable_email:
        planned_defs.append({
            "slot_id": "daily_digest",
            "hour": settings.daily_digest_hour,
            "minute": settings.daily_digest_minute,
            "title": "Digest Email Quotidien",
            "domain": "digest",
            "match_kind": "digest",
        })

    if not use_arq:
        planned_defs.append({
            "slot_id": "ao_daily_pm",
            "hour": 14,
            "minute": 0,
            "title": "Refresh AO Après-midi",
            "domain": "ao",
            "match_kind": "ao_pm",
        })

    hourly_minute = 15 if use_arq else 0
    for h in range(8, 24):
        planned_defs.append({
            "slot_id": f"hourly_{h:02d}",
            "hour": h,
            "minute": hourly_minute,
            "title": "Collecte Horaire Auto (BDC + AO Delta)",
            "domain": "delta",
            "match_kind": "hourly",
        })

    planned_defs.sort(key=lambda x: (x["hour"], x["minute"], x["slot_id"]))

    matched_run_ids: set[str] = set()
    slots: List[Dict[str, Any]] = []

    for pdef in planned_defs:
        mk = pdef["match_kind"]
        sh, sm = pdef["hour"], pdef["minute"]
        slot_mins = sh * 60 + sm
        matched: List[Dict[str, Any]] = []

        if mk == "bdc_daily":
            matched = [r for r in day_runs if r["source_kind"] == "bdc" and r["is_daily_full"]]
        elif mk == "ao_daily":
            matched = [r for r in day_runs if r["source_kind"] == "ao" and r["is_daily_full"]]
        elif mk == "ao_pm":
            matched = [
                r for r in day_runs
                if r["source_kind"] == "ao" and r["is_auto"] and not r["is_daily_full"] and r["hour"] == 14
            ]
        elif mk == "digest":
            matched = list(digest_logs_for_day)
        elif mk == "hourly":
            matched = [
                r for r in day_runs
                if r["is_auto"]
                and not r["is_daily_full"]
                and r["source_kind"] in ("bdc", "ao")
                and r["hour"] == sh
                and f"{r['source_kind']}:{r['batch_id']}" not in matched_run_ids
            ]

        for m in matched:
            matched_run_ids.add(f"{m['source_kind']}:{m['batch_id']}")

        # Determine slot status
        issue_msgs = [m["issue_summary"] for m in matched if m.get("issue_summary")]
        total_err = sum(int(m.get("errors") or 0) for m in matched)
        total_ing = sum(int(m.get("ingested") or 0) for m in matched)

        if any(m["status"] == "in_progress" for m in matched):
            slot_status = "running"
        elif any(m["status"] in ("failed", "interrupted", "aborted") for m in matched):
            slot_status = "failed"
        elif total_err > 0 or any(m["status"] in ("partial", "completed_with_errors") for m in matched):
            slot_status = "partial"
        elif matched:
            slot_status = "completed"
        elif mk == "bdc_daily" and watermarks_map.get("bdc_daily_sync") == selected_str:
            slot_status = "completed"
        elif mk == "ao_daily" and watermarks_map.get("ao_daily_sync") in (selected_str, f"{selected_str}-am"):
            slot_status = "completed"
        elif mk == "digest" and watermarks_map.get("daily_digest") == selected_str:
            slot_status = "completed"
        elif is_past or (is_today and now_mins > slot_mins + 35):
            slot_status = "missed"
            issue_msgs.append("Créneau non exécuté à l'heure prévue (worker inactif ou verrou en cours).")
        else:
            slot_status = "planned"

        slots.append({
            "slot_id": pdef["slot_id"],
            "planned_time": f"{sh:02d}:{sm:02d}",
            "hour": sh,
            "title": pdef["title"],
            "domain": pdef["domain"],
            "status": slot_status,
            "actual_time": matched[0]["started_hhmm"] if matched else None,
            "ingested": total_ing,
            "errors": total_err,
            "issue_summary": " | ".join(issue_msgs) if issue_msgs else None,
            "runs": matched,
        })

    extra_runs = [
        r for r in day_runs
        if f"{r['source_kind']}:{r['batch_id']}" not in matched_run_ids
    ]
    extra_runs.sort(key=lambda x: (x["hour"], x["minute"]), reverse=True)

    summary = {
        "planned_total": len(slots),
        "completed_count": sum(1 for s in slots if s["status"] == "completed"),
        "partial_count": sum(1 for s in slots if s["status"] == "partial"),
        "failed_count": sum(1 for s in slots if s["status"] == "failed"),
        "missed_count": sum(1 for s in slots if s["status"] == "missed"),
        "running_count": sum(1 for s in slots if s["status"] == "running"),
        "upcoming_count": sum(1 for s in slots if s["status"] == "planned"),
        "issues_count": sum(1 for s in slots if s["status"] in ("partial", "failed", "missed")),
        "auto_runs_count": sum(1 for r in day_runs if r["is_auto"]),
        "manual_runs_count": sum(1 for r in day_runs if not r["is_auto"]),
    }

    return {
        "selected_date": selected_str,
        "today_date": today_local.isoformat(),
        "now_local": now_local.strftime("%H:%M"),
        "timezone": settings.digest_timezone,
        "scheduler_mode": "arq" if use_arq else "legacy_daemon",
        "is_today": is_today,
        "summary": summary,
        "calendar_days": calendar_days,
        "slots": slots,
        "extra_runs": extra_runs,
    }

@router.get("/audit-date")
async def audit_date_exhaustiveness_endpoint(
    date: Optional[str] = Query(None, description="Date ou date de début (DD/MM/YYYY)"),
    end_date: Optional[str] = Query(None, description="Date de fin optionnelle (DD/MM/YYYY)"),
    mode: str = Query("day", description="Mode de sélection : 'day', 'range', 'month'"),
    force: bool = Query(False, description="Forcer une nouvelle interrogation en direct du portail TGR"),
    user: User = Depends(require_role(["admin", "analyst"]))
):
    """
    Performs a mathematical set reconciliation for a specific publication date, custom range, or full month:
    Compares the exact count and IDs of BDCs on the portal with the PostgreSQL database.
    """
    target = date or datetime.now().strftime("%d/%m/%Y")
    return await batch_manager.audit_date_exhaustiveness(
        target_date_str=target,
        end_date_str=end_date,
        period_mode=mode,
        fetch_live_portal=True,
        force_refresh=force
    )

@router.post("/audit-date/reconcile")
async def reconcile_missing_date_items(
    req: DateAuditReconcileRequest,
    user: User = Depends(require_role(["admin"]))
):
    """
    Directly pulls and ingests the specific missing BDC IDs for the audited date, range, or month.
    Never interrupts an active same-type BDC batch (AO & Awards can run in parallel).
    """
    pol = await handle_active_batch_policy(
        "bdc",
        force=False,
        queue_if_running=False,
        user_name=user.full_name,
        conflict_message="Un lot BDC est déjà en cours — attendez la fin avant de réconcilier.",
    )
    if isinstance(pol, JSONResponse):
        return pol
    return await batch_manager.remediate_missing_portal_ids(
        portal_ids=req.portal_ids,
        target_date_str=req.date,
        end_date_str=req.end_date,
        period_mode=req.period_mode,
        user_name=user.full_name
    )

@router.get("/audit-active")
async def audit_active_tenders_endpoint(
    force: bool = Query(False, description="Forcer une nouvelle interrogation en direct du portail TGR"),
    deep: bool = Query(False, description="Balayer exhaustivement l'intégralité des pages actives (100%)"),
    user: User = Depends(require_role(["admin", "analyst"]))
):
    """
    Audits active tenders exhaustiveness: guarantees that 100% of currently active consultations
    (submission deadline > now) on the public portal exist in the local database.
    """
    return await batch_manager.audit_active_tenders_coverage(force_refresh=force, deep_scan=deep)

@router.post("/audit-active/reconcile")
async def reconcile_missing_active_items(
    req: Optional[ActiveAuditReconcileRequest] = None,
    user: User = Depends(require_role(["admin"]))
):
    """
    Directly targets and ingests missing active consultations so no business opportunity is lost.
    Never interrupts an active same-type BDC batch.
    """
    pol = await handle_active_batch_policy(
        "bdc",
        force=False,
        queue_if_running=False,
        user_name=user.full_name,
        conflict_message="Un lot BDC est déjà en cours — attendez la fin avant de réconcilier.",
    )
    if isinstance(pol, JSONResponse):
        return pol
    p_ids = req.portal_ids if req else []
    sync_all = req.sync_all if req else False
    return await batch_manager.reconcile_missing_active_tenders(
        portal_ids=p_ids,
        user_name=user.full_name,
        sync_all=sync_all
    )

@router.get("/retry-queue")
async def list_retry_queue(
    limit: int = Query(50, ge=1, le=200),
    user: User = Depends(require_role(["admin", "analyst"])),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Returns PostgreSQL Zero-Loss missing/failed portal IDs awaiting retry or in dead-letter."""
    from src.ingestion.coordinator import IngestionCoordinator

    return await IngestionCoordinator.get_retry_queue_summary(session, limit=limit)


async def build_running_batch_conflict_response(
    domain: str,
    message: str,
    session: Optional[AsyncSession] = None,
) -> JSONResponse:
    """
    Returns an HTTP 409 JSONResponse enriched with full metadata about the currently
    running batch/lock so the Admin UI can display what is running and offer Pause / Abort + Retry.
    """
    from src.core.redis_bus import get_ingestion_lock, get_live_ingestion_state
    from src.models.batch import IngestionBatch

    norm_dom = "awards" if domain in ("awards", "awards:bdc") else ("ao" if domain == "ao" else "bdc")
    lock_dom = "ao" if norm_dom == "ao" else ("awards:bdc" if norm_dom == "awards" else "bdc")

    lock_info = await get_ingestion_lock(lock_dom)
    live_state = await get_live_ingestion_state(norm_dom)

    batch_id = None
    trigger_type = None
    progress_pct = None
    current_step = None
    started_at = None
    created_by = None

    if isinstance(live_state, dict):
        batch_id = live_state.get("batch_id") or batch_id
        trigger_type = live_state.get("trigger_type") or trigger_type
        progress_pct = live_state.get("progress_pct") if live_state.get("progress_pct") is not None else progress_pct
        current_step = live_state.get("current_step") or live_state.get("phase_label") or current_step
        started_at = live_state.get("started_at") or started_at
        created_by = live_state.get("created_by") or created_by

    if norm_dom == "bdc" and batch_manager.active_batch is not None:
        ab = batch_manager.active_batch
        batch_id = getattr(ab, "batch_id", None) or batch_id
        trigger_type = getattr(ab, "trigger_type", None) or trigger_type
        progress_pct = getattr(ab, "progress_pct", None) if progress_pct is None else progress_pct
        current_step = getattr(ab, "current_step", None) or current_step
        ab_started = getattr(ab, "started_at", None)
        started_at = ab_started.isoformat() if ab_started else started_at
        created_by = getattr(ab, "created_by", None) or created_by
    elif norm_dom == "ao":
        from src.ingestion.ao.pipeline import ao_ingestion_manager
        if ao_ingestion_manager.is_running and ao_ingestion_manager.current_run:
            cr = ao_ingestion_manager.current_run
            batch_id = cr.get("batch_id") or batch_id
            progress_pct = cr.get("progress_pct") if progress_pct is None else progress_pct
            current_step = cr.get("phase_label") or current_step
            started_at = cr.get("started_at") or started_at
            created_by = cr.get("triggered_by") or created_by
    elif norm_dom == "awards":
        from src.ingestion.batches.manager import awards_batch_manager
        if awards_batch_manager.is_sync_running() and awards_batch_manager.active_job:
            aj = awards_batch_manager.active_job
            batch_id = aj.batch_id or batch_id
            progress_pct = aj.progress_pct if progress_pct is None else progress_pct
            current_step = aj.current_step or current_step
            started_at = aj.started_at.isoformat() if aj.started_at else started_at
            created_by = aj.triggered_by or created_by

    if (not batch_id or str(batch_id).startswith("queued_")) and session is not None:
        try:
            row = (
                await session.execute(
                    select(IngestionBatch)
                    .where(IngestionBatch.status == "in_progress", IngestionBatch.domain == norm_dom)
                    .order_by(IngestionBatch.started_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row is not None:
                batch_id = row.batch_id
                trigger_type = row.trigger_type or trigger_type
                progress_pct = row.progress_pct if progress_pct is None else progress_pct
                current_step = row.current_step or current_step
                started_at = row.started_at.isoformat() if row.started_at else started_at
                created_by = row.created_by or created_by
        except Exception:
            pass

    if not current_step and lock_info:
        current_step = f"Verrou actif détenu par {lock_info.get('owner') or 'worker'}"

    return JSONResponse(
        status_code=409,
        content={
            "status": "conflict",
            "detail": message,
            "conflict": {
                "domain": norm_dom,
                "batch_id": batch_id,
                "trigger_type": trigger_type or norm_dom,
                "status": "in_progress",
                "progress_pct": progress_pct,
                "current_step": current_step or "Lot en cours d'exécution",
                "started_at": started_at,
                "created_by": created_by,
                "lock_owner": lock_info.get("owner") if isinstance(lock_info, dict) else None,
                "lock_acquired_at": lock_info.get("acquired_at") if isinstance(lock_info, dict) else None,
                "can_pause": bool(batch_id and not str(batch_id).startswith("queued_")),
                "can_abort": True,
                "can_queue": True,
                "can_force": True,
            },
        },
    )


async def handle_active_batch_policy(
    domain: str,
    *,
    force: bool,
    queue_if_running: bool,
    user_name: str,
    conflict_message: str,
    session: Optional[AsyncSession] = None,
) -> Optional[Any]:
    """
    Shared same-type concurrency policy for BDC / AO / Awards ingestion triggers:
    - If nothing is running for `domain`: returns None (proceed immediately).
    - If running AND `force=True`: cleanly aborts active batch + releases lock, returns None.
    - If running AND `queue_if_running=True`: returns `{'_policy': 'queue_after_active', 'conflict': ...}`
      without interrupting the active batch.
    - Otherwise returns HTTP 409 conflict JSONResponse.
    """
    import asyncio
    import json
    from src.core.redis_bus import (
        get_ingestion_lock,
        release_ingestion_lock,
        request_batch_control,
        set_cached_json,
    )

    norm_dom = "awards" if domain in ("awards", "awards:bdc") else ("ao" if domain == "ao" else "bdc")
    lock_dom = "ao" if norm_dom == "ao" else ("awards:bdc" if norm_dom == "awards" else "bdc")

    is_running = bool(await get_ingestion_lock(lock_dom))
    if norm_dom == "bdc" and batch_manager.active_batch is not None:
        is_running = True
    elif norm_dom == "ao":
        from src.ingestion.ao.pipeline import ao_ingestion_manager
        if ao_ingestion_manager.is_running:
            is_running = True
    elif norm_dom == "awards":
        from src.ingestion.batches.manager import awards_batch_manager
        if awards_batch_manager.is_sync_running():
            is_running = True

    if not is_running:
        return None

    if force:
        if norm_dom == "bdc":
            await batch_manager.abort_batch_async(user_name=user_name)
        elif norm_dom == "ao":
            from src.ingestion.ao.pipeline import ao_ingestion_manager
            ao_ingestion_manager.request_abort()
            await request_batch_control("ao", None, mode="abort", requested_by=user_name)
            await set_cached_json("bergag:abort:ao", {"requested": True}, ttl_seconds=300)
        elif norm_dom == "awards":
            from src.ingestion.batches.manager import awards_batch_manager
            awards_batch_manager.abort_sync(user_name=user_name)
            await request_batch_control("awards", None, mode="abort", requested_by=user_name)
        await release_ingestion_lock(lock_dom)
        await asyncio.sleep(0.35)
        return None

    conflict_resp = await build_running_batch_conflict_response(norm_dom, conflict_message, session=session)
    if queue_if_running:
        body = json.loads(conflict_resp.body.decode("utf-8"))
        return {"_policy": "queue_after_active", "conflict": body.get("conflict") or {}}
    return conflict_resp


async def _seed_queued_bdc_live_state(
    job_id: str,
    trigger_type: str,
    step_label: str,
    total_pages: int = 0,
) -> None:
    """Seeds immediate live progress state in Redis/local bus so UI sees progress before worker pickup."""
    try:
        from src.core.redis_bus import publish_live_ingestion_state
        await publish_live_ingestion_state(
            "bdc",
            {
                "batch_id": f"queued_{job_id[:8]}",
                "status": "in_progress",
                "trigger_type": trigger_type,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "progress_pct": 2,
                "current_step": step_label,
                "total_pages": total_pages,
                "current_page": 0,
                "total_loaded": 0,
                "total_queued": 0,
                "loaded_items": [],
                "current_loading_item": None,
                "queued_items": [],
                "new_tenders": 0,
                "updated_tenders": 0,
                "errors": 0,
            },
        )
    except Exception as e:
        logger.debug(f"Could not seed queued BDC live state: {e}")


@router.post("/retry-queue/drain", status_code=202)
async def drain_retry_queue_endpoint(
    source_type: str = Query("bdc", pattern="^(bdc|ao)$"),
    limit: int = Query(40, ge=1, le=100),
    queue_if_running: bool = Query(False),
    force: bool = Query(False),
    user: User = Depends(require_role(["admin"])),
) -> Any:
    """Enqueues draining of due PostgreSQL retry-queue IDs onto ARQ crawl worker."""
    from src.core.redis_bus import QUEUE_CRAWL, enqueue_job, register_deferred_job

    pol = await handle_active_batch_policy(
        "bdc",
        force=force,
        queue_if_running=queue_if_running,
        user_name=user.full_name,
        conflict_message="Un lot d'ingestion BDC est déjà en cours d'exécution.",
    )
    if isinstance(pol, JSONResponse):
        return pol
    queued_behind = isinstance(pol, dict) and pol.get("_policy") == "queue_after_active"

    async def _local(job_id: str):
        from src.workers.tasks import task_drain_retry_queue
        return await task_drain_retry_queue({"job_id": job_id}, source_type=source_type, limit=limit, user_name=user.full_name)

    global _AO_STATUS_CACHE
    _AO_STATUS_CACHE = None

    meta = await enqueue_job(
        "task_drain_retry_queue",
        source_type=source_type,
        limit=limit,
        user_name=user.full_name,
        queue_name=QUEUE_CRAWL,
        local_coro_factory=_local,
    )
    if queued_behind:
        await register_deferred_job(
            "bdc",
            "task_drain_retry_queue:bdc",
            task_name="task_drain_retry_queue",
            label=f"File Zero-Perte ({source_type.upper()}, max {limit})",
            defer_seconds=20,
        )
        return {
            "status": "queued_after_active",
            "queued": True,
            "job_id": meta["job_id"],
            "conflict": pol["conflict"],
            "message": f"⏳ File Zero-Perte mise en file d'attente — démarrera après le lot BDC actif.",
        }
    await _seed_queued_bdc_live_state(
        meta["job_id"],
        trigger_type="retry_drain",
        step_label=f"⏳ File Zero-Perte ({source_type.upper()}, max {limit}) en attente du worker...",
    )
    return {"status": "queued", "job_id": meta["job_id"], "message": f"⚡ File Zero-Perte mise en file ARQ ({meta['job_id'][:8]})."}


@router.post("/watchdog/recover")
async def run_watchdog_recovery(
    stale_minutes: int = Query(30, ge=5, le=240),
    user: User = Depends(require_role(["admin"])),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Recovers stuck in_progress batches, resets orphaned retry locks, and releases distributed Redis locks."""
    from src.ingestion.coordinator import IngestionCoordinator

    rep = await IngestionCoordinator.recover_stale_batches(session, stale_minutes=stale_minutes)
    await session.commit()
    batch_manager._reconcile_stale_batches(max_age_minutes=stale_minutes)
    batch_manager._save_to_storage()
    batch_manager._dashboard_cache = None
    return {"status": "ok", **rep}


class RestartIngestionServiceRequest(BaseModel):
    requeue_bdc: bool = True
    requeue_ao: bool = False
    reason: Optional[str] = None


@router.post("/service/restart")
async def restart_ingestion_service(
    payload: Optional[RestartIngestionServiceRequest] = None,
    user: User = Depends(require_role(["admin"])),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """
    Full ingestion service reset & restart:
    1. Broadcasts immediate abort signals to BDC, AO, and Awards workers via Redis.
    2. Marks all in_progress/paused DB batches as 'aborted' (clearing auto_resume) and resets orphaned retry items.
    3. Releases all distributed ingestion locks, live progress snapshots, control flags, and deferred queues.
    4. Optionally re-enqueues fresh active sync jobs on QUEUE_CRAWL.
    """
    from datetime import datetime, timezone
    from sqlalchemy import update
    from src.core.redis_bus import (
        publish_live_ingestion_state,
        release_ingestion_lock,
        request_batch_control,
        clear_batch_control,
        clear_all_deferred_jobs,
        set_cached_json,
        enqueue_job,
        QUEUE_CRAWL,
    )
    from src.models.batch import IngestionBatch, IngestionRetryItem

    req = payload or RestartIngestionServiceRequest()
    actor = getattr(user, "email", None) or "admin"
    reason = (req.reason or "manual_service_restart").strip() or "manual_service_restart"

    # 1. Broadcast abort signals to running workers before clearing state
    for domain in ("bdc", "ao", "awards"):
        try:
            await request_batch_control(domain, batch_id="", mode="abort", requested_by=actor)
        except Exception:
            pass
    try:
        await set_cached_json("bergag:abort:ao", {"requested": True, "by": actor}, ttl_seconds=300)
    except Exception:
        pass

    # 2. Abort in-memory managers in this web process
    try:
        batch_manager._abort_requested = True
        await batch_manager.abort_batch_async()
    except Exception:
        pass
    try:
        from src.ingestion.batches.manager import awards_batch_manager

        if awards_batch_manager:
            awards_batch_manager.abort_sync(user_name=actor)
    except Exception:
        pass

    # 3. Close all active/paused DB batches cleanly & reset orphaned retry locks
    now_utc = datetime.now(timezone.utc)
    res = await session.execute(
        update(IngestionBatch)
        .where(IngestionBatch.status.in_(["in_progress", "paused"]))
        .values(
            status="aborted",
            completed_at=now_utc,
            resume_eligible=False,
            auto_resume=False,
            crawl_stop_reason=reason,
        )
    )
    batches_closed = int(getattr(res, "rowcount", 0) or 0)

    retry_res = await session.execute(
        update(IngestionRetryItem)
        .where(IngestionRetryItem.status == "in_progress")
        .values(status="pending", next_retry_at=now_utc)
    )
    retries_reset = int(getattr(retry_res, "rowcount", 0) or 0)
    await session.commit()

    # 4. Sync in-memory batch ledger
    try:
        batch_manager._reconcile_stale_batches(max_age_minutes=0)
        batch_manager._save_to_storage()
        batch_manager._dashboard_cache = None
    except Exception:
        pass

    # 5. Release all distributed locks, live state, and deferred queues
    locks_cleared = []
    for lock_domain in ("bdc", "ao", "awards", "awards:bdc", "ao:awards"):
        try:
            await release_ingestion_lock(lock_domain)
            locks_cleared.append(lock_domain)
        except Exception:
            pass

    for state_domain in ("bdc", "ao", "awards"):
        try:
            await publish_live_ingestion_state(state_domain, None)
        except Exception:
            pass

    deferred_cleared = 0
    try:
        deferred_cleared = await clear_all_deferred_jobs()
    except Exception:
        deferred_cleared = 0

    # Clear control flags shortly after workers notice abort (or if none were running)
    for ctrl_domain in ("ao", "awards"):
        try:
            await clear_batch_control(ctrl_domain)
        except Exception:
            pass

    # 6. Optionally re-enqueue fresh active sync jobs
    requeued_jobs: Dict[str, Any] = {}
    if req.requeue_bdc:
        try:
            jid = await enqueue_job(
                "task_run_bdc_active_sync",
                user_name=f"{actor} (Restart)",
                queue_name=QUEUE_CRAWL,
            )
            requeued_jobs["bdc"] = jid
        except Exception as err:
            requeued_jobs["bdc_error"] = str(err)

    if req.requeue_ao:
        try:
            jid = await enqueue_job(
                "task_run_ao_sync",
                max_pages=5,
                include_awards=True,
                triggered_by=f"{actor} (Restart)",
                include_active=True,
                queue_name=QUEUE_CRAWL,
            )
            requeued_jobs["ao"] = jid
        except Exception as err:
            requeued_jobs["ao_error"] = str(err)

    logger.warning(
        f"[Service Restart] by={actor} batches_closed={batches_closed} "
        f"retries_reset={retries_reset} deferred_cleared={deferred_cleared} requeued={requeued_jobs}"
    )
    return {
        "status": "restarted",
        "batches_closed": batches_closed,
        "retries_reset": retries_reset,
        "locks_cleared": locks_cleared,
        "deferred_cleared": deferred_cleared,
        "requeued_jobs": requeued_jobs,
    }


@router.post("/audit-active/sync-all", status_code=202)
async def sync_all_active_tenders_endpoint(
    req: Optional[SyncAllActiveRequest] = None,
    user: User = Depends(require_role(["admin"])),
):
    """
    Enqueues 100% active BDC market synchronization onto ARQ crawl worker (non-blocking).
    """
    from src.core.redis_bus import QUEUE_CRAWL, enqueue_job, register_deferred_job

    pol = await handle_active_batch_policy(
        "bdc",
        force=bool(req and req.force),
        queue_if_running=bool(req and req.queue_if_running),
        user_name=user.full_name,
        conflict_message="Un lot d'ingestion ou de synchronisation est déjà en cours d'exécution.",
    )
    if isinstance(pol, JSONResponse):
        return pol
    queued_behind = isinstance(pol, dict) and pol.get("_policy") == "queue_after_active"

    p_ids = req.portal_ids if req else None

    async def _local(job_id: str):
        from src.workers.tasks import task_run_bdc_active_sync
        return await task_run_bdc_active_sync({"job_id": job_id}, user_name=user.full_name, target_portal_ids=p_ids)

    global _AO_STATUS_CACHE
    _AO_STATUS_CACHE = None

    meta = await enqueue_job(
        "task_run_bdc_active_sync",
        user_name=user.full_name,
        target_portal_ids=p_ids,
        queue_name=QUEUE_CRAWL,
        local_coro_factory=_local,
    )
    if queued_behind:
        await register_deferred_job(
            "bdc",
            "task_run_bdc_active_sync:bdc",
            task_name="task_run_bdc_active_sync",
            label="BDC Sync 100%",
            defer_seconds=20,
        )
        return {
            "status": "queued_after_active",
            "queued": True,
            "job_id": meta["job_id"],
            "queue": QUEUE_CRAWL,
            "conflict": pol["conflict"],
            "message": "⏳ Sync 100% BDC mise en file d'attente — démarrera automatiquement après le lot actif.",
        }
    await _seed_queued_bdc_live_state(
        meta["job_id"],
        trigger_type="sync_all_active",
        step_label="⏳ Synchronisation 100% Marché Actif en attente du worker...",
    )

    return {
        "status": "sync_started",
        "job_id": meta["job_id"],
        "queue": QUEUE_CRAWL,
        "message": f"🛡️ Synchronisation 100% Marché Actif mise en file ({meta['job_id'][:8]}) par {user.full_name}."
    }

@router.post("/probe-portal-gap")
async def probe_portal_gap(user: User = Depends(require_role(["admin", "analyst"]))):
    """
    Actively probes the public procurement portal website in real-time,
    compares the latest row in PostgreSQL with the newest published BDC online,
    and returns the exact count of missing rows and required batches.
    """
    return await batch_manager.probe_portal_gap(force_live_scan=True)

@router.get("/gap-analysis")
async def get_portal_gap_analysis(user: User = Depends(require_role(["admin", "analyst"]))):
    """
    Returns the latest computed gap analysis between local database and the portal.
    """
    return await batch_manager.probe_portal_gap(force_live_scan=False)

@router.post("/remediate")
async def trigger_diagnostic_remediation(
    req: RemediateRequest,
    bg_tasks: BackgroundTasks,
    user: User = Depends(require_role(["admin"]))
):
    """
    Executes the recommended diagnostic remediation action immediately (Admin only).
    Combles the detected data gaps, missed batches, and un-ingested active notices.
    """
    pol = await handle_active_batch_policy(
        "bdc",
        force=False,
        queue_if_running=False,
        user_name=user.full_name,
        conflict_message="Un lot d'ingestion BDC est déjà en cours d'exécution. Veuillez patienter.",
    )
    if isinstance(pol, JSONResponse):
        return pol

    # Launch in background
    bg_tasks.add_task(
        batch_manager.execute_batch,
        pages=req.pages,
        trigger_type="diagnostic_remediation",
        user_name=user.full_name
    )

    return {
        "status": "remediation_started",
        "message": f"⚡ Action de rattrapage lancée ({req.pages} pages) par {user.full_name}.",
        "estimated_duration_seconds": req.pages * 6
    }

@router.post("/batches/trigger", status_code=202)
async def trigger_custom_batch(
    req: TriggerBatchRequest,
    user: User = Depends(require_role(["admin"]))
):
    """
    Enqueues an on-demand incremental BDC ingestion batch onto ARQ crawl worker (Admin only).
    """
    from src.core.redis_bus import QUEUE_CRAWL, enqueue_job, register_deferred_job

    pol = await handle_active_batch_policy(
        "bdc",
        force=req.force,
        queue_if_running=req.queue_if_running,
        user_name=user.full_name,
        conflict_message="Un lot d'ingestion est déjà en cours d'exécution.",
    )
    if isinstance(pol, JSONResponse):
        return pol
    queued_behind = isinstance(pol, dict) and pol.get("_policy") == "queue_after_active"

    async def _local(job_id: str):
        from src.workers.tasks import task_run_ingestion_batch
        return await task_run_ingestion_batch({"job_id": job_id}, pages=req.pages, trigger_type="manual", user_name=user.full_name)

    global _AO_STATUS_CACHE
    _AO_STATUS_CACHE = None

    meta = await enqueue_job(
        "task_run_ingestion_batch",
        pages=req.pages,
        trigger_type="manual",
        user_name=user.full_name,
        queue_name=QUEUE_CRAWL,
        local_coro_factory=_local,
    )
    if queued_behind:
        await register_deferred_job(
            "bdc",
            "task_run_ingestion_batch:bdc",
            task_name="task_run_ingestion_batch",
            label=f"BDC Manuel ({req.pages}p)",
            defer_seconds=20,
        )
        return {
            "status": "queued_after_active",
            "queued": True,
            "job_id": meta["job_id"],
            "queue": QUEUE_CRAWL,
            "conflict": pol["conflict"],
            "message": f"⏳ Lot manuel ({req.pages} pages) mis en file d'attente — démarrera après le lot actif.",
        }
    await _seed_queued_bdc_live_state(
        meta["job_id"],
        trigger_type="manual",
        step_label=f"⏳ Lot manuel ({req.pages} pages) en attente du worker...",
        total_pages=req.pages,
    )

    return {
        "status": "batch_started",
        "job_id": meta["job_id"],
        "queue": QUEUE_CRAWL,
        "message": f"Lot d'ingestion manuel ({req.pages} pages) mis en file par {user.full_name}."
    }

@router.post("/batches/trigger-historical", status_code=202)
async def trigger_historical_batch_endpoint(
    req: TriggerHistoricalBatchRequest,
    user: User = Depends(require_role(["admin"]))
):
    """
    Enqueues a historical/date-range BDC ingestion batch onto ARQ crawl worker (Admin only).
    """
    from src.core.redis_bus import QUEUE_CRAWL, enqueue_job, register_deferred_job

    pol = await handle_active_batch_policy(
        "bdc",
        force=req.force,
        queue_if_running=req.queue_if_running,
        user_name=user.full_name,
        conflict_message="Un lot d'ingestion est déjà en cours d'exécution. Vous pouvez l'interrompre ou le mettre en pause.",
    )
    if isinstance(pol, JSONResponse):
        return pol
    queued_behind = isinstance(pol, dict) and pol.get("_policy") == "queue_after_active"

    end_d = req.end_date or req.start_date

    async def _local(job_id: str):
        from src.workers.tasks import task_run_bdc_historical
        return await task_run_bdc_historical(
            {"job_id": job_id},
            start_date=req.start_date,
            end_date=end_d,
            max_pages=req.pages,
            period_mode=req.period_mode,
            user_name=user.full_name,
            send_emails=req.send_emails,
            start_page=req.start_page,
            auto_seek=req.auto_seek,
        )

    global _AO_STATUS_CACHE
    _AO_STATUS_CACHE = None

    meta = await enqueue_job(
        "task_run_bdc_historical",
        start_date=req.start_date,
        end_date=end_d,
        max_pages=req.pages,
        period_mode=req.period_mode,
        user_name=user.full_name,
        send_emails=req.send_emails,
        start_page=req.start_page,
        auto_seek=req.auto_seek,
        queue_name=QUEUE_CRAWL,
        local_coro_factory=_local,
    )
    if queued_behind:
        await register_deferred_job(
            "bdc",
            "task_run_bdc_historical:bdc",
            task_name="task_run_bdc_historical",
            label=f"BDC Historique ({req.start_date} → {end_d})",
            defer_seconds=20,
        )
        return {
            "status": "queued_after_active",
            "queued": True,
            "job_id": meta["job_id"],
            "queue": QUEUE_CRAWL,
            "conflict": pol["conflict"],
            "message": f"⏳ Lot historique ({req.start_date} → {end_d}) mis en file — démarrera après le lot actif.",
        }
    await _seed_queued_bdc_live_state(
        meta["job_id"],
        trigger_type="historical",
        step_label=f"⏳ Lot historique ({req.start_date} → {end_d}) en attente du worker...",
        total_pages=req.pages,
    )

    return {
        "status": "historical_batch_started",
        "job_id": meta["job_id"],
        "queue": QUEUE_CRAWL,
        "message": f"⚡ Lot historique ({req.start_date} → {end_d}, max {req.pages} pages) mis en file par {user.full_name}."
    }

@router.post("/batches/{batch_id}/retry")
async def retry_missed_or_failed_batch(
    batch_id: str,
    bg_tasks: BackgroundTasks,
    user: User = Depends(require_role(["admin"]))
):
    """
    Retries a missed, failed or partial batch (Admin only).
    """
    target = next((b for b in batch_manager.batches if b.batch_id == batch_id), None)
    if not target:
        raise HTTPException(status_code=404, detail=f"Lot '{batch_id}' introuvable.")

    if batch_manager.active_batch is not None:
        raise HTTPException(status_code=409, detail="Un autre lot est déjà en cours d'exécution.")

    bg_tasks.add_task(
        batch_manager.execute_batch,
        pages=target.pages_requested or 2,
        trigger_type="manual",
        user_name=user.full_name
    )

    return {
        "status": "retry_started",
        "message": f"Relance du lot {batch_id} enclenchée par {user.full_name}."
    }

@router.post("/batches/{batch_id}/pause")
async def pause_ingestion_batch(
    batch_id: str,
    user: User = Depends(require_role(["admin"])),
):
    """
    Gracefully pauses a running BDC, AO, or Awards batch after saving its checkpoint so it can
    be resumed cleanly from the exact item/page without restarting from scratch.
    Scoped strictly to `batch_id`'s domain so pausing BDC never pauses AO (and vice versa).
    """
    from src.core.redis_bus import request_batch_control
    from src.database.session import async_session_factory
    from src.ingestion.ao.pipeline import ao_ingestion_manager
    from src.models.batch import IngestionBatch

    domain = None
    if str(batch_id).startswith(("BATCH-AO-", "AO-")):
        domain = "ao"
    elif str(batch_id).startswith(("AW-", "AWARDS-")):
        domain = "awards"
    else:
        try:
            async with async_session_factory() as p_sess:
                row = (
                    await p_sess.execute(select(IngestionBatch.domain).where(IngestionBatch.batch_id == batch_id))
                ).scalar_one_or_none()
                if row:
                    domain = str(row).lower()
        except Exception:
            pass
        if not domain:
            domain = "bdc"

    if domain == "ao":
        ao_ingestion_manager.request_pause()
        await request_batch_control("ao", batch_id, mode="pause", requested_by=user.full_name)
        try:
            from sqlalchemy import update as sql_update
            async with async_session_factory() as p_upd_sess:
                await p_upd_sess.execute(
                    sql_update(IngestionBatch).where(IngestionBatch.batch_id == batch_id).values(pause_requested=True)
                )
                await p_upd_sess.commit()
        except Exception:
            pass
        return {"status": "pausing", "domain": "ao", "batch_id": batch_id, "message": f"Pause propre demandée pour {batch_id} (AO)."}
    if domain == "awards":
        await request_batch_control("awards", batch_id, mode="pause", requested_by=user.full_name)
        return {"status": "pausing", "domain": "awards", "batch_id": batch_id, "message": f"Pause propre demandée pour {batch_id} (Awards)."}
    return await batch_manager.pause_batch_async(user_name=user.full_name, batch_id=batch_id)


@router.post("/batches/{batch_id}/resume", status_code=202)
async def resume_ingestion_batch(
    batch_id: str,
    queue_if_running: bool = Query(True),
    force: bool = Query(False),
    user: User = Depends(require_role(["admin"])),
    session: AsyncSession = Depends(get_db_session),
):
    """
    Resumes a paused, interrupted, or incomplete batch (BDC, AO, or Awards) from its saved
    PostgreSQL checkpoint without re-crawling already completed items/pages.
    Waits behind an active same-domain batch unless `force=True`.
    """
    from src.core.redis_bus import (
        QUEUE_CRAWL,
        clear_batch_control,
        enqueue_job,
        publish_live_ingestion_state,
        register_deferred_job,
        set_cached_json,
    )
    from src.models.batch import IngestionBatch

    row = (
        await session.execute(select(IngestionBatch).where(IngestionBatch.batch_id == batch_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Lot '{batch_id}' introuvable.")

    domain = getattr(row, "domain", "bdc") or "bdc"
    pol = await handle_active_batch_policy(
        domain,
        force=force,
        queue_if_running=queue_if_running,
        user_name=user.full_name,
        conflict_message=f"Un autre lot '{domain}' est déjà en cours d'exécution.",
        session=session,
    )
    if isinstance(pol, JSONResponse):
        return pol
    queued_behind = isinstance(pol, dict) and pol.get("_policy") == "queue_after_active"

    if not queued_behind:
        # Clear stale control flags & mark resuming ONLY when not queued behind an active batch
        try:
            await clear_batch_control(domain)
            if domain == "ao":
                await set_cached_json("bergag:abort:ao", {"requested": False}, ttl_seconds=1)
        except Exception:
            pass
        row.pause_requested = False
        row.status = "in_progress"
        row.current_step = f"Reprise depuis checkpoint demandée par {user.full_name}..."
        await session.commit()

        try:
            await publish_live_ingestion_state(
                domain,
                {
                    "batch_id": batch_id,
                    "domain": domain,
                    "trigger_type": row.trigger_type,
                    "status": "in_progress",
                    "current_phase": row.current_phase or "discovery",
                    "current_step": row.current_step,
                    "progress_pct": int(row.progress_pct or 5),
                    "pages_requested": int(row.pages_requested or 0),
                    "pages_completed": int(row.pages_completed or 0),
                    "cards_scraped": int(row.cards_scraped or 0),
                    "tenders_ingested": int(row.tenders_ingested or 0),
                    "errors_count": int(row.errors_count or 0),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "created_by": user.full_name,
                },
                ttl_seconds=60,
            )
        except Exception:
            pass
        batch_manager._dashboard_cache = None

    async def _local(job_id: str):
        from src.workers.tasks import task_resume_batch
        return await task_resume_batch({"job_id": job_id}, batch_id=batch_id, triggered_by=user.full_name)

    meta = await enqueue_job(
        "task_resume_batch",
        batch_id=batch_id,
        triggered_by=user.full_name,
        queue_name=QUEUE_CRAWL,
        local_coro_factory=_local,
    )
    if queued_behind:
        await register_deferred_job(
            domain,
            f"task_resume_batch:{domain}",
            task_name="task_resume_batch",
            label=f"Reprise {batch_id}",
            defer_seconds=30,
        )
        return {
            "status": "queued_after_active",
            "queued": True,
            "batch_id": batch_id,
            "domain": domain,
            "job_id": meta["job_id"],
            "conflict": pol["conflict"],
            "message": f"⏳ Reprise de {batch_id} mise en file d'attente — démarrera après le lot {domain.upper()} actif.",
        }
    return {
        "status": "resume_started",
        "batch_id": batch_id,
        "domain": domain,
        "job_id": meta["job_id"],
        "message": f"▶ Reprise du lot {batch_id} ({domain.upper()}) depuis le checkpoint lancée par {user.full_name}.",
    }


@router.post("/batches/{batch_id}/dismiss")
async def dismiss_resumable_batch(
    batch_id: str,
    user: User = Depends(require_role(["admin"])),
    session: AsyncSession = Depends(get_db_session),
):
    """Marks a paused/interrupted batch as closed so it is removed from the recovery banner."""
    from src.models.batch import IngestionBatch

    row = (
        await session.execute(select(IngestionBatch).where(IngestionBatch.batch_id == batch_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Lot '{batch_id}' introuvable.")
    row.resume_eligible = False
    row.auto_resume = False
    if row.status == "paused":
        row.status = "aborted"
        row.crawl_stop_reason = f"dismissed_by_{user.full_name}"[:64]
    await session.commit()
    return {"status": "dismissed", "batch_id": batch_id, "message": f"Lot {batch_id} archivé."}


@router.post("/batches/abort")
async def abort_active_batch(
    batch_id: Optional[str] = Query(None, description="Optional specific batch_id to abort"),
    user: User = Depends(require_role(["admin"]))
):
    """
    Aborts the currently running ingestion batch (or a stalled in_progress batch) across DB, Redis, and workers.
    """
    from src.core.redis_bus import publish_live_ingestion_state, release_ingestion_lock, request_batch_control

    res = await batch_manager.abort_batch_async(user_name=user.full_name, batch_id=batch_id)
    try:
        await request_batch_control("bdc", batch_id or "active", mode="abort", requested_by=user.full_name)
    except Exception:
        pass
    await publish_live_ingestion_state("bdc", None)
    await release_ingestion_lock("bdc")
    if res.get("status") == "noop":
        res = {
            "status": "aborted",
            "batch_id": batch_id or "lock_released",
            "message": f"⚡ Verrou BDC libéré et arrêt transmis par {user.full_name}.",
        }
    return res


def _summarize_recent_tenders(
    rows: List[Dict[str, Any]],
    days: int,
    profile_name: str,
    is_fallback: bool = False,
) -> Dict[str, Any]:
    """Aggregates newly ingested BDC & AO items by verdict, category, AI domain, and location."""
    total = len(rows)
    bdc_count = sum(1 for r in rows if r.get("source_type") != "ao")
    ao_count = sum(1 for r in rows if r.get("source_type") == "ao")
    go_count = sum(1 for r in rows if r.get("decision_verdict") == "GO" or r.get("match_score", 0) >= 80)
    consider_count = sum(
        1 for r in rows
        if r.get("decision_verdict") == "CONSIDER" or (50 <= r.get("match_score", 0) < 80 and r.get("decision_verdict") not in ("GO", "CLÔTURÉ", "ANNULÉ"))
    )
    nogo_count = max(0, total - go_count - consider_count)
    avg_score = round(sum(float(r.get("match_score", 0)) for r in rows) / total, 1) if total else 0.0

    cat_map: Dict[str, Dict[str, int]] = {}
    dom_map: Dict[str, Dict[str, Any]] = {}
    loc_map: Dict[str, Dict[str, int]] = {}

    for r in rows:
        is_go = 1 if (r.get("decision_verdict") == "GO" or r.get("match_score", 0) >= 80) else 0
        cat = r.get("main_category") or "Autre"
        c_entry = cat_map.setdefault(cat, {"name": cat, "count": 0, "go_count": 0})
        c_entry["count"] += 1
        c_entry["go_count"] += is_go

        dom = r.get("primary_domain") or "Général / Non classé"
        d_entry = dom_map.setdefault(dom, {"name": dom, "count": 0, "go_count": 0, "score_sum": 0.0})
        d_entry["count"] += 1
        d_entry["go_count"] += is_go
        d_entry["score_sum"] += float(r.get("match_score", 0))

        loc = (r.get("execution_location") or "Maroc").strip() or "Maroc"
        l_entry = loc_map.setdefault(loc, {"name": loc, "count": 0, "go_count": 0})
        l_entry["count"] += 1
        l_entry["go_count"] += is_go

    by_category = sorted(
        [{**v, "pct": round(v["count"] * 100 / total, 1) if total else 0.0} for v in cat_map.values()],
        key=lambda x: (-x["count"], -x["go_count"]),
    )
    by_domain = sorted(
        [
            {
                "name": v["name"],
                "count": v["count"],
                "go_count": v["go_count"],
                "avg_score": round(v["score_sum"] / v["count"], 1) if v["count"] else 0.0,
                "pct": round(v["count"] * 100 / total, 1) if total else 0.0,
            }
            for v in dom_map.values()
        ],
        key=lambda x: (-x["go_count"], -x["count"]),
    )[:8]
    by_location = sorted(loc_map.values(), key=lambda x: (-x["count"], -x["go_count"]))[:6]

    important_items = sorted(
        rows,
        key=lambda x: (-float(x.get("match_score", 0)), x.get("ingested_at") or ""),
    )[:25]

    return {
        "success": True,
        "summary": {
            "total_ingested": total,
            "bdc_count": bdc_count,
            "ao_count": ao_count,
            "go_count": go_count,
            "consider_count": consider_count,
            "nogo_count": nogo_count,
            "avg_score": avg_score,
            "days": days,
            "profile_name": profile_name,
            "is_fallback": is_fallback,
        },
        "by_category": by_category,
        "by_domain": by_domain,
        "by_location": by_location,
        "important_items": important_items,
    }


async def _compute_recent_ingested_profile(
    days: int = 2,
    profile_name: str = "special_ai_hybrid",
    source_type: str = "all",
    job_id: Optional[str] = None,
    tenant_id: Optional[object] = None,
) -> Dict[str, Any]:
    import asyncio
    from datetime import timedelta, timezone
    from sqlalchemy import desc, or_, select
    from sqlalchemy.orm import selectinload
    from src.core.redis_bus import update_job_state
    from src.core.tenant_context import parse_tenant_uuid, use_tenant_context
    from src.database.session import async_session_factory
    from src.models.tenant import DEFAULT_TENANT_ID
    from src.models.tender import Tender
    from src.api.routes.feed import _FEED_SCORED_CACHE, _load_disk_feed_cache
    from src.engine.ai_matching_agent import ai_matching_agent
    from src.engine.scoring_cascade import ScoringCascadeEngine
    from src.profiles.loader import load_profile

    eff_tid = parse_tenant_uuid(tenant_id)
    tid_str = str(eff_tid)
    since = datetime.now(timezone.utc) - timedelta(days=days)
    if job_id:
        await update_job_state(job_id, status="in_progress", progress=5, message="Lecture des consultations récentes (BDC & AO)...", tenant_id=eff_tid)

    # Build O(1) lookup from existing 24h scored pools strictly for this tenant
    cached_by_id: Dict[int, Any] = {}
    for src in ("bdc", "ao"):
        if source_type != "all" and src != source_type:
            continue
        pool = None
        mem_entry = _FEED_SCORED_CACHE.get((tid_str, profile_name, src))
        if not mem_entry and eff_tid == DEFAULT_TENANT_ID:
            mem_entry = _FEED_SCORED_CACHE.get((profile_name, src))
        if mem_entry:
            pool = mem_entry[1]
        if pool is None:
            pool = _load_disk_feed_cache(profile_name, src, tenant_id=eff_tid)
        if pool:
            for item in pool:
                cached_by_id[int(item.portal_id)] = item

    tenders = []
    seen_pids = set()
    is_fallback = False
    with use_tenant_context(eff_tid):
        try:
            async with async_session_factory() as session:
                # Query BDC and AO independently when source_type == 'all' so high-volume hourly BDCs never crowd out AOs
                src_slices = [("bdc", 120), ("ao", 100)] if source_type == "all" else [(source_type, 200)]
                for src_val, lim in src_slices:
                    stmt = (
                        select(Tender)
                        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                        .where(
                            Tender.source_type == src_val,
                            or_(Tender.created_at >= since, Tender.published_at >= since),
                        )
                        .order_by(desc(Tender.created_at))
                        .limit(lim)
                    )
                    chunk = (await session.execute(stmt)).scalars().all()
                    if not chunk:
                        is_fallback = True
                        fb_stmt = (
                            select(Tender)
                            .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                            .where(Tender.source_type == src_val)
                            .order_by(desc(Tender.created_at))
                            .limit(min(60, lim))
                        )
                        chunk = (await session.execute(fb_stmt)).scalars().all()
                    for t in chunk:
                        pid = int(getattr(t, "portal_id", 0) or 0)
                        if pid and pid not in seen_pids:
                            seen_pids.add(pid)
                            tenders.append(t)
        except Exception as e:
            logger.warning(f"[RecentProfile] DB query failed: {e}")
            return _summarize_recent_tenders([], days=days, profile_name=profile_name)

        engine = None
        profile_cfg = None
        rows: List[Dict[str, Any]] = []
        total_cnt = max(1, len(tenders))

        if job_id:
            await update_job_state(job_id, progress=15, message=f"Scoring {len(tenders)} consultations (0/{len(tenders)})...", tenant_id=eff_tid)

        for idx, t in enumerate(tenders, start=1):
            cached = cached_by_id.get(int(t.portal_id))
            ai_diag = ai_matching_agent.get_cached_diagnosis(t.portal_id, profile_id=profile_name)

            if cached is not None:
                score = float(cached.match_score)
                verdict = cached.decision_verdict
                ai_obj = cached.ai_matching
                ai_rate = (ai_obj.get("matching_rate") if isinstance(ai_obj, dict) else getattr(ai_obj, "matching_rate", None)) if ai_obj else (ai_diag.matching_rate if ai_diag else None)
                primary_domain = ((ai_obj.get("primary_domain") if isinstance(ai_obj, dict) else getattr(ai_obj, "primary_domain", None)) if ai_obj else None) or (ai_diag.primary_domain if ai_diag else None)
            else:
                if engine is None:
                    profile_cfg = load_profile(profile_name if profile_name != "all" else "special_ai_hybrid", tenant_id=eff_tid)
                    engine = ScoringCascadeEngine()
                tender_dict = {
                    "portal_id": t.portal_id,
                    "source_type": t.source_type or "bdc",
                    "reference": t.reference,
                    "title": t.title,
                    "buyer_name": (getattr(t.buyer, "official_name", None) or getattr(t.buyer, "name_raw", None) or "Acheteur Public") if t.buyer else "Acheteur Public",
                    "main_category": t.main_category or "Fournitures",
                    "execution_location": t.execution_location or "Maroc",
                    "deadline_at": t.deadline_at,
                    "line_items": [
                        {
                            "designation": li.designation,
                            "technical_specs": li.technical_specs or "",
                            "quantity": float(li.quantity or 1),
                            "unit": li.unit or "U",
                        }
                        for li in (t.line_items or [])
                    ],
                }
                eval_res = await engine.evaluate_tender(tender_dict, profile_cfg)
                score = float(eval_res.overall_score)
                verdict = eval_res.decision_recommendation
                if ai_diag is None:
                    try:
                        ai_diag = ai_matching_agent.diagnose_tender_dict(
                            tender_dict,
                            persist=False,
                            profile=profile_cfg,
                            profile_id=profile_name,
                        )
                    except Exception:
                        ai_diag = None
                ai_rate = ai_diag.matching_rate if ai_diag else None
                primary_domain = ai_diag.primary_domain if ai_diag else None

            rows.append({
                "portal_id": t.portal_id,
                "source_type": t.source_type or "bdc",
                "reference": t.reference,
                "title": t.title,
                "buyer_name": (getattr(t.buyer, "official_name", None) or getattr(t.buyer, "name_raw", None) or "Acheteur Public") if t.buyer else "Acheteur Public",
                "main_category": t.main_category or "Fournitures",
                "execution_location": t.execution_location or "Maroc",
                "match_score": round(score, 1),
                "decision_verdict": verdict,
                "ai_rate": round(float(ai_rate), 1) if ai_rate is not None else None,
                "primary_domain": primary_domain or (t.main_category or "Autre"),
                "ingested_at": t.created_at.isoformat() if t.created_at else None,
                "deadline_at": t.deadline_at.isoformat() if t.deadline_at else None,
                "line_item_count": len(t.line_items) if t.line_items else 0,
            })

            if idx % 12 == 0 or idx == len(tenders):
                await asyncio.sleep(0)
                if job_id:
                    pct = 15 + int((idx / total_cnt) * 80)
                    await update_job_state(job_id, progress=pct, message=f"Analyse {idx}/{len(tenders)} avis (BDC & AO)...", tenant_id=eff_tid)

        summary = _summarize_recent_tenders(rows, days=days, profile_name=profile_name, is_fallback=is_fallback)
        if job_id:
            await update_job_state(job_id, status="complete", progress=100, message=f"Analyse terminée ({len(rows)} éléments)", result=summary, tenant_id=eff_tid)
        return summary


@router.get("/recent-profile")
async def get_recent_ingested_profile(
    days: int = Query(2, ge=1, le=30, description="Lookback window in days (1=today/24h, 2=48h, 7=7d)"),
    profile_name: str = Query("special_ai_hybrid", description="Sector profile to score against"),
    source_type: str = Query("all", pattern="^(all|bdc|ao)$", description="Filter by bdc, ao, or all"),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """Returns analytical profile of newly ingested BDC & AO tenders over the last N days."""
    if not user_can_access_profile(user, profile_name):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{profile_name}'.")
    return await _compute_recent_ingested_profile(
        days=days,
        profile_name=profile_name,
        source_type=source_type,
        tenant_id=user.tenant_id,
    )


@router.post("/recent-profile/start", status_code=202)
async def start_recent_ingested_profile_job(
    days: int = Query(2, ge=1, le=30),
    profile_name: str = Query("special_ai_hybrid"),
    source_type: str = Query("all", pattern="^(all|bdc|ao)$"),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """Starts async Nouveautés analysis returning a job_id for real-time % progress polling."""
    if not user_can_access_profile(user, profile_name):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{profile_name}'.")
    import asyncio
    import uuid
    from src.core.redis_bus import update_job_state
    from src.core.tenant_context import use_tenant_context

    job_id = uuid.uuid4().hex
    await update_job_state(job_id, status="queued", progress=2, message="Démarrage de l'analyse BDC & AO...", tenant_id=user.tenant_id)

    async def _run():
        with use_tenant_context(user.tenant_id):
            try:
                await _compute_recent_ingested_profile(
                    days=days,
                    profile_name=profile_name,
                    source_type=source_type,
                    job_id=job_id,
                    tenant_id=user.tenant_id,
                )
            except Exception as exc:
                await update_job_state(job_id, status="failed", progress=100, error=str(exc), tenant_id=user.tenant_id)

    asyncio.create_task(_run())
    return {"status": "queued", "job_id": job_id}


email_router = APIRouter(prefix="/api/admin/emails", tags=["Admin Email History"])


@email_router.get("/history")
async def list_admin_email_history(
    limit: int = Query(50, ge=1, le=200),
    user: User = Depends(require_role(["admin"])),
):
    """Returns historical list of sent/mocked/failed emails (Admin only)."""
    from src.alerts.email_dispatcher import email_history_manager
    from src.core.tenant_context import use_tenant_context

    with use_tenant_context(user.tenant_id):
        items = await email_history_manager.list_history(limit=limit)
    return {"success": True, "count": len(items), "emails": items}


@email_router.get("/history/{email_id}")
async def get_admin_email_detail(
    email_id: str,
    user: User = Depends(require_role(["admin"])),
):
    """Returns full HTML and plain-text content of a specific sent email (Admin only)."""
    from src.alerts.email_dispatcher import email_history_manager
    from src.core.tenant_context import use_tenant_context

    with use_tenant_context(user.tenant_id):
        detail = await email_history_manager.get_detail(email_id)
    if not detail:
        raise HTTPException(status_code=404, detail=f"E-mail '{email_id}' introuvable dans l'historique.")
    return {"success": True, "email": detail}


@email_router.post("/trigger-digest")
async def trigger_daily_digest_now(
    user: User = Depends(require_role(["admin"])),
):
    """Manually triggers the 08:00 AM daily digest job for new offers >= 70% (Admin only)."""
    from src.scheduler.jobs import run_daily_digest_job
    result = await run_daily_digest_job(tenant_id=user.tenant_id)
    return {"success": True, **result}


ao_router = APIRouter(prefix="/api/admin/ao", tags=["Admin Appels d'Offres"])


_AO_STATUS_CACHE: Optional[tuple] = None
_AO_STATUS_LOCK = None


@ao_router.get("/status")
async def get_ao_status(
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """Returns count, recent ingested AOs with decision scores, and isolated ingestion status."""
    import asyncio
    import time as _time
    from src.core.redis_bus import get_live_ingestion_state
    from src.ingestion.ao.pipeline import ao_ingestion_manager

    global _AO_STATUS_CACHE, _AO_STATUS_LOCK
    if _AO_STATUS_LOCK is None:
        _AO_STATUS_LOCK = asyncio.Lock()

    is_running = bool(ao_ingestion_manager.is_running or await get_live_ingestion_state("ao"))
    ttl = 2.0 if is_running else 10.0
    if _AO_STATUS_CACHE and (_time.monotonic() - _AO_STATUS_CACHE[0]) < ttl:
        return _AO_STATUS_CACHE[1]

    async with _AO_STATUS_LOCK:
        if _AO_STATUS_CACHE and (_time.monotonic() - _AO_STATUS_CACHE[0]) < ttl:
            return _AO_STATUS_CACHE[1]
        result = await _compute_ao_status()
        _AO_STATUS_CACHE = (_time.monotonic(), result)
        return result


async def _compute_ao_status():
    from datetime import datetime, timezone
    from sqlalchemy import func, select
    from sqlalchemy.orm import selectinload
    from src.database.session import async_session_factory
    from src.models.tender import AoDetail, Tender
    from src.ingestion.ao.pipeline import ao_ingestion_manager
    from src.engine.ai_matching_agent import ai_matching_agent
    from src.engine.cps_extractor import CPSDeterministicExtractor
    from src.engine.opportunity_xyz import OpportunityXYZEngine

    from src.ingestion.coordinator import ao_active_cutoff_utc

    ao_cutoff = ao_active_cutoff_utc()
    recent_ao = []
    total_ao = 0
    active_ao = 0
    awarded_ao = 0
    ao_awards_total = 0
    ao_awards_complete = 0
    ao_awards_checked_no_pdf = 0
    ao_awards_pending = 0
    latest_ao_created_at = None
    try:
        from src.models.tender import Award
        from sqlalchemy import or_
        async with async_session_factory() as session:
            total_ao = (await session.execute(select(func.count(Tender.portal_id)).where(Tender.source_type == "ao"))).scalar() or 0
            active_ao = (await session.execute(select(func.count(Tender.portal_id)).where(Tender.source_type == "ao", Tender.status == "active", Tender.deadline_at >= ao_cutoff))).scalar() or 0
            awarded_ao = (await session.execute(select(func.count(Tender.portal_id)).where(Tender.source_type == "ao", Tender.status == "awarded"))).scalar() or 0
            ao_awards_total = (await session.execute(select(func.count(Award.id)).where(Award.compound_ref_key.ilike("AO:%")))).scalar() or 0
            ao_awards_complete = (await session.execute(
                select(func.count(Award.id))
                .where(Award.compound_ref_key.ilike("AO:%"))
                .where(Award.winner_name != "Attribué (Voir Avis AO)")
                .where(Award.winner_name.isnot(None))
                .where(Award.winner_name != "")
                .where(Award.amount_ttc > 0)
            )).scalar() or 0
            ao_awards_checked_no_pdf = (await session.execute(
                select(func.count(Award.id))
                .where(Award.compound_ref_key.ilike("AO:%"))
                .where(Award.extraction_method.in_(["jal_no_pdf", "jal_unparsed"]))
            )).scalar() or 0
            ao_awards_pending = (await session.execute(
                select(func.count(Award.id))
                .where(Award.compound_ref_key.ilike("AO:%"))
                .where(or_(Award.winner_name == "Attribué (Voir Avis AO)", Award.amount_ttc <= 0))
                .where(or_(Award.extraction_method.is_(None), ~Award.extraction_method.in_(["jal_no_pdf", "jal_unparsed"])))
            )).scalar() or 0
            latest_ao_created_at = (await session.execute(select(func.max(Tender.created_at)).where(Tender.source_type == "ao"))).scalar()

            ao_rows = (
                await session.execute(
                    select(Tender)
                    .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                    .where(Tender.source_type == "ao")
                    .order_by(Tender.status.asc(), Tender.deadline_at.desc())
                    .limit(60)
                )
            ).scalars().all()

            ao_ids = [t.portal_id for t in ao_rows]
            ao_details_map = {}
            if ao_ids:
                det_rows = (await session.execute(select(AoDetail).where(AoDetail.tender_id.in_(ao_ids)))).scalars().all()
                for d in det_rows:
                    ao_details_map[int(d.tender_id)] = {
                        "procedure_type": d.procedure_type,
                        "attribution_mode": d.attribution_mode,
                        "estimation_mad": float(d.estimation_mad) if d.estimation_mad is not None else None,
                        "caution_provisoire_mad": float(d.caution_provisoire_mad) if d.caution_provisoire_mad is not None else None,
                        "lots": d.lots or [],
                        "visite_obligatoire": bool(d.visite_obligatoire),
                        "visite_date": d.visite_date,
                    }

            for t in ao_rows:
                try:
                    ao_det = ao_details_map.get(t.portal_id, {})
                    t_dict = {
                        "portal_id": t.portal_id,
                        "source_type": "ao",
                        "ao_detail": ao_det,
                        "reference": t.reference,
                        "title": t.title,
                        "buyer_name": t.buyer.official_name if t.buyer else "Organisme Public",
                        "execution_location": t.execution_location or "Maroc",
                        "main_category": t.main_category,
                        "prestation_type": t.prestation_type,
                        "published_at": t.published_at.isoformat() if t.published_at else None,
                        "deadline_at": t.deadline_at.isoformat() if t.deadline_at else None,
                        "status": t.status,
                        "line_items": [
                            {"designation": li.designation, "technical_specs": li.technical_specs, "quantity": float(li.quantity or 1.0)}
                            for li in (t.line_items or [])
                        ],
                    }
                    ai_diag = ai_matching_agent.get_cached_diagnosis(t.portal_id) or ai_matching_agent.diagnose_tender_dict(t_dict, persist=False)
                    xyz = OpportunityXYZEngine.evaluate(
                        tender_data=t_dict,
                        technical_fit_x=ai_diag.matching_rate if ai_diag else 50.0,
                        hardware_dependency=ai_diag.hardware_dependency if ai_diag else "NONE",
                        primary_domain=ai_diag.primary_domain if ai_diag else "",
                        cps_findings=CPSDeterministicExtractor.extract(t_dict),
                    )
                    is_open = t.status == "active" and t.deadline_at and t.deadline_at > now
                    verdict = "CLÔTURÉ" if not is_open else ("GO" if xyz.opportunity_score >= 70 else ("CONSIDER" if xyz.opportunity_score >= 45 else "NO-GO"))
                    recent_ao.append({
                        "portal_id": t.portal_id,
                        "reference": t.reference,
                        "title": t.title,
                        "buyer_name": t_dict["buyer_name"],
                        "execution_location": t_dict["execution_location"],
                        "main_category": t.main_category,
                        "deadline_at": t.deadline_at.strftime("%d/%m/%Y %H:%M") if t.deadline_at else "",
                        "status": t.status,
                        "is_open": bool(is_open),
                        "procedure_type": ao_det.get("procedure_type") or "AOO",
                        "attribution_mode": ao_det.get("attribution_mode") or "Moins-disant",
                        "estimation_mad": ao_det.get("estimation_mad"),
                        "caution_provisoire_mad": ao_det.get("caution_provisoire_mad"),
                        "lots_count": len(ao_det.get("lots") or []) or len(t.line_items or []) or 1,
                        "visite_obligatoire": bool(ao_det.get("visite_obligatoire")),
                        "opportunity_score": xyz.opportunity_score,
                        "priority_tier": xyz.priority_tier,
                        "decision_verdict": verdict,
                        "ai_matching_rate": round(ai_diag.matching_rate, 1) if ai_diag else None,
                    })
                except Exception as row_err:
                    logger.warning(f"[AO Status] Skipped AO {getattr(t, 'portal_id', '?')}: {row_err}")
    except Exception as e:
        logger.warning(f"[AO Status] Failed to compute AO status: {e}")

    ao_state = dict(ao_ingestion_manager.get_state())
    try:
        from src.models.batch import IngestionBatch
        async with async_session_factory() as db_ao_sess:
            db_ao_rows = (
                await db_ao_sess.execute(
                    select(IngestionBatch)
                    .where(IngestionBatch.domain == "ao")
                    .order_by(IngestionBatch.started_at.desc())
                    .limit(20)
                )
            ).scalars().all()
        if db_ao_rows:
            hist_list = [dict(x) for x in (ao_state.get("history") or []) if isinstance(x, dict)]
            by_bid = {str(x.get("batch_id") or ""): x for x in hist_list if x.get("batch_id")}
            for r in db_ao_rows:
                rec = r.reconciliation_summary if isinstance(r.reconciliation_summary, dict) else {}
                cp = r.checkpoint_data if isinstance(r.checkpoint_data, dict) else {}
                first_id = rec.get("first_ao_id") or getattr(r, "first_bdc_id", None)
                last_id = rec.get("last_ao_id") or getattr(r, "last_bdc_id", None)
                db_entry = {
                    "batch_id": r.batch_id,
                    "domain": "ao",
                    "started_at": r.started_at.isoformat() if r.started_at else None,
                    "finished_at": r.completed_at.isoformat() if r.completed_at else None,
                    "max_pages": int(r.pages_requested or 0),
                    "pages_fetched": int(r.pages_completed or 0),
                    "cards_discovered": int(r.cards_scraped or 0),
                    "ingested": int(r.tenders_ingested or 0),
                    "errors": int(r.errors_count or 0),
                    "error_message": r.error_details,
                    "triggered_by": r.created_by or "Système",
                    "status": r.status,
                    "phase": r.current_phase,
                    "phase_label": r.current_step,
                    "progress_pct": int(r.progress_pct or 0),
                    "crawl_stop_reason": r.crawl_stop_reason,
                    "completeness_ratio": r.completeness_ratio,
                    "resume_eligible": bool(r.resume_eligible),
                    "auto_resume": bool(r.auto_resume),
                    "first_ao_id": first_id,
                    "last_ao_id": last_id,
                    "reconciliation_summary": rec or (
                        {
                            "first_ao_id": first_id,
                            "last_ao_id": last_id,
                            "considered_ao_ids": cp.get("considered_ao_ids") or [],
                            "considered_ao_ids_count": len(cp.get("considered_ao_ids") or []),
                            "missing_ao_ids": cp.get("missing_ao_ids") or [],
                            "excluded_existing_ao_ids": cp.get("excluded_existing_ao_ids") or [],
                            "ao_ingest_log": cp.get("ao_ingest_log") or [],
                        }
                        if (cp or first_id or last_id)
                        else {}
                    ),
                    "events_log": r.events_log if isinstance(r.events_log, list) else [],
                }
                existing_h = by_bid.get(r.batch_id)
                if existing_h is None:
                    hist_list.append(db_entry)
                    by_bid[r.batch_id] = db_entry
                else:
                    # DB status is authoritative for paused/resumed/aborted transitions
                    if r.status in ("paused", "aborted", "failed", "incomplete") or existing_h.get("status") == "in_progress":
                        existing_h["status"] = r.status
                    existing_h["resume_eligible"] = bool(r.resume_eligible or existing_h.get("resume_eligible"))
                    if r.crawl_stop_reason and not existing_h.get("crawl_stop_reason"):
                        existing_h["crawl_stop_reason"] = r.crawl_stop_reason
                    if first_id is not None and not existing_h.get("first_ao_id"):
                        existing_h["first_ao_id"] = first_id
                    if last_id is not None and not existing_h.get("last_ao_id"):
                        existing_h["last_ao_id"] = last_id
                    if not (existing_h.get("reconciliation_summary") or {}).get("considered_ao_ids") and db_entry["reconciliation_summary"]:
                        merged_rec = dict(existing_h.get("reconciliation_summary") or {})
                        for k_rec, v_rec in db_entry["reconciliation_summary"].items():
                            if v_rec and not merged_rec.get(k_rec):
                                merged_rec[k_rec] = v_rec
                        existing_h["reconciliation_summary"] = merged_rec
            hist_list.sort(key=lambda x: str(x.get("started_at") or x.get("finished_at") or ""), reverse=True)
            ao_state["history"] = hist_list[:20]
    except Exception as e_db_hist:
        logger.debug(f"[AO Status] DB history merge skipped: {e_db_hist}")

    if not ao_state.get("is_running"):
        from src.core.redis_bus import get_live_ingestion_state
        live_ao = await get_live_ingestion_state("ao")
        if (
            isinstance(live_ao, dict)
            and live_ao.get("batch_id")
            and live_ao.get("status") in ("in_progress", "running", "resuming")
        ):
            upd_raw = live_ao.get("updated_at") or live_ao.get("started_at")
            is_fresh = True
            if upd_raw:
                try:
                    upd_dt = datetime.fromisoformat(str(upd_raw).replace("Z", "+00:00"))
                    if upd_dt.tzinfo is None:
                        upd_dt = upd_dt.replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - upd_dt).total_seconds() > 300:
                        is_fresh = False
                except Exception:
                    pass
            if is_fresh:
                ao_state = dict(ao_state)
                ao_state["is_running"] = True
                ao_state["current_run"] = live_ao
    last_run = ao_state.get("last_run") or {}
    raw_last_sync = last_run.get("finished_at") or last_run.get("started_at")
    last_sync_at = None
    if raw_last_sync:
        try:
            dt = datetime.fromisoformat(str(raw_last_sync).replace("Z", "+00:00"))
            last_sync_at = dt.strftime("%d/%m/%Y %H:%M")
        except Exception:
            last_sync_at = str(raw_last_sync)[:16].replace("T", " ")
    elif latest_ao_created_at is not None:
        last_sync_at = latest_ao_created_at.strftime("%d/%m/%Y %H:%M")

    return {
        "success": True,
        "total_ao": total_ao,
        "active_ao": active_ao,
        "awarded_ao": awarded_ao,
        "ao_awards_total": ao_awards_total,
        "ao_awards_complete": ao_awards_complete,
        "ao_awards_checked_no_pdf": ao_awards_checked_no_pdf,
        "ao_awards_pending": ao_awards_pending,
        "last_sync_at": last_sync_at,
        "recent_ao": recent_ao,
        **ao_state,
    }


@ao_router.post("/sync", status_code=202)
async def trigger_ao_sync(
    max_pages: int = Query(5, ge=1, le=400),
    include_awards: bool = Query(True),
    include_active: bool = Query(True),
    full_backfill: bool = Query(False),
    windowed: bool = Query(False),
    catchup_missing: bool = Query(False),
    queue_if_running: bool = Query(False),
    force: bool = Query(False),
    user: User = Depends(require_role(["admin"])),
):
    """Enqueues an Appels d'Offres (AO) + AO Awards ingestion cycle onto ARQ crawl worker."""
    from src.core.redis_bus import QUEUE_CRAWL, enqueue_job, register_deferred_job

    pol = await handle_active_batch_policy(
        "ao",
        force=force,
        queue_if_running=queue_if_running,
        user_name=user.full_name,
        conflict_message="Une synchronisation AO est déjà en cours.",
    )
    if isinstance(pol, JSONResponse):
        return pol
    queued_behind = isinstance(pol, dict) and pol.get("_policy") == "queue_after_active"

    # Any catch-up request spanning >= 20 pages (e.g. 50p, 117p, 300p) must not stop
    # early on page 2 when the first 100 newest/furthest-deadline AOs are already in DB.
    effective_full_backfill = bool(full_backfill or max_pages >= 20)

    async def _local(job_id: str):
        from src.workers.tasks import task_run_ao_sync
        return await task_run_ao_sync(
            {"job_id": job_id},
            max_pages=max_pages,
            include_awards=include_awards,
            year=2026,
            triggered_by=user.full_name,
            include_active=include_active,
            full_backfill=effective_full_backfill,
            windowed=windowed,
            catchup_missing=catchup_missing,
        )

    global _AO_STATUS_CACHE
    _AO_STATUS_CACHE = None

    meta = await enqueue_job(
        "task_run_ao_sync",
        max_pages=max_pages,
        include_awards=include_awards,
        year=2026,
        triggered_by=user.full_name,
        include_active=include_active,
        full_backfill=effective_full_backfill,
        windowed=windowed,
        catchup_missing=catchup_missing,
        queue_name=QUEUE_CRAWL,
        local_coro_factory=_local,
    )
    if queued_behind:
        await register_deferred_job(
            "ao",
            "task_run_ao_sync:ao",
            task_name="task_run_ao_sync",
            label=f"Sync AO ({max_pages}p)",
            defer_seconds=20,
        )
        return {
            "status": "queued_after_active",
            "queued": True,
            "job_id": meta["job_id"],
            "queue": QUEUE_CRAWL,
            "conflict": pol["conflict"],
            "message": f"⏳ Synchronisation AO mise en file d'attente — démarrera automatiquement après le lot actif.",
        }
    if meta.get("backend") == "arq":
        from src.core.redis_bus import publish_live_ingestion_state
        now_ao_q = datetime.now(timezone.utc).isoformat()
        await publish_live_ingestion_state(
            "ao",
            {
                "batch_id": f"AO-Q-{str(meta['job_id'])[:8]}",
                "domain": "ao",
                "status": "in_progress",
                "stage_step": 1,
                "phase": "catchup_missing" if catchup_missing else "queued",
                "missing_only": bool(catchup_missing),
                "phase_label": (
                    "🎯 Rattrapage 100% AO manquants (en file ARQ)..."
                    if catchup_missing
                    else (
                        f"En file ARQ ({max_pages}p)..."
                        if include_active
                        else f"En file ARQ : Awards 2026 ({max_pages}p)..."
                    )
                ),
                "progress_pct": 0 if catchup_missing else 2,
                "current_page": 0,
                "total_pages": max_pages,
                "pages_scanned": 0,
                "heartbeat_at": now_ao_q,
                "updated_at": now_ao_q,
                "current_item": "Démarrage sur worker-crawl...",
            },
            ttl_seconds=60,
        )
    mode_lbl = (
        "Rattrapage garanti 100% AO manquants"
        if catchup_missing
        else (f"{max_pages}p × 50/p" + (" (Awards 2026 uniquement)" if not include_active else (", Awards 2026 inclus" if include_awards else "")))
    )
    return {
        "success": True,
        "status": "started",
        "job_id": meta["job_id"],
        "queue": QUEUE_CRAWL,
        "message": f"Synchronisation AO mise en file ({mode_lbl}).",
    }


@ao_router.post("/catchup-missing", status_code=202)
async def trigger_ao_catchup_missing(
    include_awards: bool = Query(False),
    queue_if_running: bool = Query(True),
    force: bool = Query(False),
    user: User = Depends(require_role(["admin"])),
):
    """
    Guaranteed 100% catch-up mode for missing active AOs:
    runs partitioned deadline/pub sweeps + streaming upsert until missing AOs reach 100%.
    """
    return await trigger_ao_sync(
        max_pages=150,
        include_awards=include_awards,
        include_active=True,
        full_backfill=True,
        windowed=True,
        catchup_missing=True,
        queue_if_running=queue_if_running,
        force=force,
        user=user,
    )


@ao_router.post("/abort")
async def abort_ao_sync(
    user: User = Depends(require_role(["admin"])),
):
    """Requests graceful stop of the active Appels d'Offres (AO) sync (local or ARQ worker)."""
    from src.core.redis_bus import (
        get_ingestion_lock,
        get_live_ingestion_state,
        publish_live_ingestion_state,
        release_ingestion_lock,
        set_cached_json,
    )
    from src.ingestion.ao.pipeline import ao_ingestion_manager

    global _AO_STATUS_CACHE
    _AO_STATUS_CACHE = None

    has_local = bool(ao_ingestion_manager.is_running)
    has_live = bool(await get_live_ingestion_state("ao"))
    has_lock = bool(await get_ingestion_lock("ao"))

    if not (has_local or has_live or has_lock):
        return {"success": True, "status": "idle", "message": "Aucune synchronisation AO en cours."}

    if has_local:
        ao_ingestion_manager.request_abort()

    await set_cached_json("bergag:abort:ao", {"requested": True}, ttl_seconds=300)
    if not has_local and has_lock and not has_live:
        # Stale Redis lock with no live worker telemetry: clear lock so user isn't stuck
        await release_ingestion_lock("ao")
        await publish_live_ingestion_state("ao", None)
        return {"success": True, "status": "unlocked", "message": "Verrou AO libéré."}

    return {"success": True, "status": "aborting", "message": "Arrêt de la synchronisation AO demandé."}


@ao_router.post("/backfill-awards", status_code=202)
async def backfill_ao_awards_endpoint(
    limit: int = Query(100, ge=1, le=500, description="Max AO award rows to enrich via JAL Résultat Définitif PDF"),
    keyword: Optional[str] = Query(None, description="Optional title/buyer filter (e.g. erp, progiciel, licence)"),
    user: User = Depends(require_role(["admin"])),
):
    """Queues background JAL PDF OCR enrichment of AO award winners & amounts (Admin only)."""
    from src.core.redis_bus import QUEUE_CRAWL, enqueue_job, get_ingestion_lock
    from src.ingestion.ao.pipeline import ao_ingestion_manager

    if ao_ingestion_manager.is_running or await get_ingestion_lock("ao"):
        return await build_running_batch_conflict_response("ao", "Une tâche AO est déjà en cours.")

    clean_kw = keyword.strip() if keyword and keyword.strip() else None

    async def _local(job_id: str):
        from src.workers.tasks import task_backfill_ao_awards
        return await task_backfill_ao_awards(
            {"job_id": job_id},
            limit=limit,
            keyword=clean_kw,
            triggered_by=user.full_name,
        )

    global _AO_STATUS_CACHE
    _AO_STATUS_CACHE = None

    meta = await enqueue_job(
        "task_backfill_ao_awards",
        limit=limit,
        keyword=clean_kw,
        triggered_by=user.full_name,
        queue_name=QUEUE_CRAWL,
        local_coro_factory=_local,
    )
    return {
        "success": True,
        "status": "started",
        "job_id": meta["job_id"],
        "queue": QUEUE_CRAWL,
        "message": f"Enrichissement JAL PDF mis en file ({limit} AO" + (f" · '{clean_kw}'" if clean_kw else "") + ").",
    }


_AO_AUDIT_CACHE: dict = {"ts": 0.0, "portal_total_active": None}
_AO_AUDIT_REDIS_KEY = "bergag:ao_audit_cache"


@ao_router.get("/audit")
async def get_ao_coverage_audit(
    force: bool = Query(False),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """
    Compares active Appels d'Offres (AO) in PostgreSQL against the live count
    of open consultations on Atexo (AllCons&EnCours), shared across workers via Redis (60s TTL).
    """
    import time
    from datetime import datetime, timezone
    from bs4 import BeautifulSoup
    from sqlalchemy import func, select
    from src.core.redis_bus import get_cached_json, set_cached_json
    from src.database.session import async_session_factory
    from src.ingestion.ao.pipeline import ao_ingestion_manager
    from src.ingestion.coordinator import ao_active_cutoff_utc
    from src.models.tender import Tender
    from src.scraper.client import PortalHttpClient

    ao_cutoff = ao_active_cutoff_utc()
    db_active_ao = 0
    db_total_ao = 0
    try:
        async with async_session_factory() as session:
            db_active_ao = (
                await session.execute(
                    select(func.count(Tender.portal_id)).where(
                        Tender.source_type == "ao",
                        Tender.status == "active",
                        Tender.deadline_at >= ao_cutoff,
                    )
                )
            ).scalar() or 0
            db_total_ao = (
                await session.execute(
                    select(func.count(Tender.portal_id)).where(Tender.source_type == "ao")
                )
            ).scalar() or 0
    except Exception as e:
        logger.warning(f"[AO Audit] DB count failed: {e}")

    diag_info: Dict[str, Any] = {}
    try:
        diag_info = await ao_ingestion_manager.heal_and_diagnose_ao_status(apply_heal=False)
    except Exception as e_diag:
        logger.debug(f"[AO Audit] Diagnostic breakdown skipped: {e_diag}")

    now_ts = time.time()
    portal_total = None
    is_cached = True
    if not force:
        cached_redis = await get_cached_json(_AO_AUDIT_REDIS_KEY)
        if isinstance(cached_redis, dict) and cached_redis.get("portal_total_active") is not None:
            if (now_ts - float(cached_redis.get("ts") or 0.0)) <= 60.0:
                portal_total = cached_redis.get("portal_total_active")
        if portal_total is None and _AO_AUDIT_CACHE.get("portal_total_active") is not None:
            if (now_ts - float(_AO_AUDIT_CACHE.get("ts", 0.0))) <= 60.0:
                portal_total = _AO_AUDIT_CACHE.get("portal_total_active")

    if force or portal_total is None:
        is_cached = False
        client = PortalHttpClient()
        try:
            html = await client.get("/index.php?page=entreprise.EntrepriseAdvancedSearch&AllCons&EnCours&searchAnnCons")
            soup = BeautifulSoup(html or "", "html.parser")
            el = soup.select_one("#ctl0_CONTENU_PAGE_resultSearch_nombreElement")
            if el and el.get_text(strip=True).isdigit():
                portal_total = int(el.get_text(strip=True))
                _AO_AUDIT_CACHE["portal_total_active"] = portal_total
                _AO_AUDIT_CACHE["ts"] = now_ts
                await set_cached_json(
                    _AO_AUDIT_REDIS_KEY,
                    {"ts": now_ts, "portal_total_active": portal_total},
                    ttl_seconds=60,
                )
        except Exception as e:
            logger.warning(f"[AO Audit] Portal fetch failed: {e}")
        finally:
            try:
                await client.close()
            except Exception:
                pass

    missing_ao = max(0, (portal_total - db_active_ao)) if portal_total is not None else 0
    coverage_pct = round(min(100.0, (db_active_ao / portal_total) * 100.0), 1) if portal_total else (100.0 if db_active_ao > 0 else 0.0)
    pages_needed = (
        min(200, max(1, (portal_total + 49) // 50))
        if (missing_ao > 0 and portal_total)
        else (min(200, max(1, (missing_ao + 49) // 50)) if missing_ao > 0 else 0)
    )

    return {
        "success": True,
        "db_active_ao": db_active_ao,
        "db_total_ao": db_total_ao,
        "db_inactive_or_expired_ao": max(0, db_total_ao - db_active_ao),
        "db_status_breakdown": diag_info.get("breakdown_before") or {},
        "healable_now": int(diag_info.get("healable_now") or 0),
        "portal_total_active_ao": portal_total,
        "missing_ao_count": missing_ao,
        "coverage_pct": coverage_pct,
        "pages_needed": pages_needed,
        "is_cached": is_cached,
        "is_fully_covered": (portal_total is not None and missing_ao == 0),
    }


@ao_router.post("/heal-active")
async def heal_ao_active_endpoint(
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """
    Instantly restores (<1s, no crawl) AO tenders in PostgreSQL that are excluded from
    active coverage due to stale 'withdrawn'/'closed' flags or missing-deadline now_utc bug.
    """
    from src.ingestion.ao.pipeline import ao_ingestion_manager
    return await ao_ingestion_manager.heal_and_diagnose_ao_status(apply_heal=True)


@ao_router.get("/audit-windows")
async def audit_ao_windows_endpoint(
    max_days: int = Query(185, ge=7, le=365),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """
    Probes bounded deadline horizons on Atexo and bisects oversized incomplete
    ranges to pinpoint exact `[start_date, end_date]` AO gaps instead of guessing pages.
    """
    from src.ingestion.ao.pipeline import ao_ingestion_manager
    return await ao_ingestion_manager.audit_ao_windows(max_days=max_days)


@ao_router.get("/locate-first-missing")
async def locate_first_missing_ao_endpoint(
    max_days: int = Query(365, ge=30, le=365),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """O(log N) binary search locator to find the very first missing AO window & IDs."""
    from src.ingestion.ao.pipeline import ao_ingestion_manager
    try:
        return await ao_ingestion_manager.locate_first_missing_ao(max_days=max_days)
    except Exception as err:
        logger.exception(f"[AO Locate] Failed: {err}")
        raise HTTPException(status_code=500, detail=f"Erreur localisation AO : {err}")


@router.get("/bdc/locate-first-missing")
async def locate_first_missing_bdc_endpoint(
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """O(log P) binary search locator over TGR pages (with date-bisection fallback) for the 1st missing BDC."""
    try:
        return await batch_manager.locate_first_missing_bdc()
    except Exception as err:
        logger.exception(f"[BDC Locate] Failed: {err}")
        raise HTTPException(status_code=500, detail=f"Erreur localisation BDC : {err}")


@router.get("/seeker/status")
async def get_avis_seeker_status(
    domain: Optional[str] = Query(default=None, description="Domaine ('bdc' ou 'awards', ou vide pour les deux)"),
    years_back: int = Query(default=5, ge=1, le=10),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """
    Returns per-year Avis Seeker positions & DB counts for BDC and/or Awards,
    showing where the previous batch stopped (page, date, missing count).
    """
    from src.ingestion.seeker import list_seeker_overview

    overview = await list_seeker_overview(domain=domain, years_back=years_back, session=session)
    return {"success": True, "seeker": overview}


@router.post("/bdc/seek")
async def seek_bdc_historical_position(
    start_date: Optional[str] = Query(default=None, description="Date début (DD/MM/YYYY)"),
    end_date: Optional[str] = Query(default=None, description="Date fin (DD/MM/YYYY)"),
    year: Optional[int] = Query(default=None, ge=2018, le=2035, description="Année cible (ex: 2024)"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """
    Counts DB vs Portal BDC Avis for the requested year/date-range and binary-seeks
    the exact 1st missing page (`start_page`) without scanning already-ingested pages.
    """
    from src.ingestion.seeker import seek_bdc_first_missing

    if year and not start_date:
        start_date = f"01/01/{int(year)}"
        end_date = f"31/12/{int(year)}"
    if not start_date:
        cur_y = datetime.now(timezone.utc).year
        start_date = f"01/01/{cur_y}"
        end_date = f"31/12/{cur_y}"
    try:
        return await seek_bdc_first_missing(start_date, end_date or start_date, session=session)
    except Exception as err:
        logger.exception(f"[BDC Seek] Failed: {err}")
        raise HTTPException(status_code=500, detail=f"Erreur Seeker BDC : {err}")


@router.get("/bdc/audit-windows")
async def audit_bdc_windows_endpoint(
    days_back: int = Query(30, ge=1, le=90),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """
    Probes bounded BDC publication-date windows on TGR and bisects incomplete
    buckets so exact missing `[start_date, end_date]` ranges are known.
    """
    return await batch_manager.audit_bdc_windows(days_back=days_back)


@router.post("/bdc/sync-windows")
async def sync_bdc_windows_endpoint(
    days_back: int = Query(30, ge=1, le=90),
    user: User = Depends(require_role(["admin"])),
):
    """Reconciles only the exact incomplete BDC date windows instead of full 50+ page scans."""
    pol = await handle_active_batch_policy(
        "bdc",
        force=False,
        queue_if_running=False,
        user_name=user.full_name,
        conflict_message="Un lot BDC est déjà en cours — attendez la fin avant de synchroniser les fenêtres.",
    )
    if isinstance(pol, JSONResponse):
        return pol
    return await batch_manager.sync_bdc_incomplete_windows(days_back=days_back, user_name=user.full_name)


@ao_router.post("/scan-inbox")
async def scan_ao_dce_inbox(
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Scans data/dce_inbox (and optional DCE_INBOX_DIR) to auto-attach downloaded DCE .zip files to AOs."""
    from src.database.session import async_session_factory
    from src.ingestion.ao.dce_inbox import scan_dce_inbox_all

    async with async_session_factory() as session:
        result = await scan_dce_inbox_all(session)
    return {"success": True, **result}


@ao_router.post("/download-high-fit-bdc")
async def download_high_fit_bdc_attachments(
    min_score: float = Query(70.0, ge=30.0, le=95.0),
    max_downloads: int = Query(30, ge=1, le=100),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Downloads and caches .ZIP attachments for active BDCs scoring >= min_score."""
    from src.engine.batch_manager import batch_manager
    res = await batch_manager._download_high_fit_bdc_attachments(min_score=min_score, max_downloads=max_downloads)
    return {"success": True, **res}


@ao_router.get("/high-fit-dce-queue")
async def get_ao_high_fit_dce_queue(
    min_score: float = Query(70.0, ge=30.0, le=95.0),
    limit: int = Query(50, ge=1, le=200),
    profile_name: Optional[str] = Query(None, description="Sector profile authorization scope"),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Returns open Appels d'Offres (AO) scoring >= min_score, along with whether their
    DCE .ZIP is already cached locally or pending browser-assisted download.
    """
    target_profile = profile_name or "special_ai_hybrid"
    if not user_can_access_profile(current_user, target_profile):
        raise HTTPException(status_code=403, detail=f"Accès refusé au profil '{target_profile}'.")
    from datetime import datetime, timezone
    from pathlib import Path
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from src.database.session import async_session_factory
    from src.models.tender import AoDetail, Tender
    from src.engine.ai_matching_agent import ai_matching_agent
    from src.engine.cps_extractor import CPSDeterministicExtractor
    from src.engine.opportunity_xyz import OpportunityXYZEngine
    from src.api.routes.feed import _normalize_ao_dce_url

    now = datetime.now(timezone.utc)
    cache_dir = Path("data/attachments")
    items = []

    async with async_session_factory() as session:
        ao_rows = (
            await session.execute(
                select(Tender)
                .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                .where(
                    Tender.source_type == "ao",
                    Tender.status == "active",
                    Tender.deadline_at > now,
                )
                .order_by(Tender.deadline_at.asc())
                .limit(500)
            )
        ).scalars().all()

        ao_ids = [t.portal_id for t in ao_rows]
        ao_details_map: Dict[int, AoDetail] = {}
        if ao_ids:
            det_rows = (await session.execute(select(AoDetail).where(AoDetail.tender_id.in_(ao_ids)))).scalars().all()
            for d in det_rows:
                ao_details_map[int(d.tender_id)] = d

        for t in ao_rows:
            ao_obj = ao_details_map.get(t.portal_id)
            ao_det = {
                "estimation_mad": float(ao_obj.estimation_mad) if ao_obj and ao_obj.estimation_mad is not None else None,
                "caution_provisoire_mad": float(ao_obj.caution_provisoire_mad) if ao_obj and ao_obj.caution_provisoire_mad is not None else None,
                "visite_obligatoire": bool(ao_obj.visite_obligatoire) if ao_obj else False,
                "attribution_mode": ao_obj.attribution_mode if ao_obj else "Moins-disant",
            }
            t_dict = {
                "portal_id": t.portal_id,
                "source_type": "ao",
                "ao_detail": ao_det,
                "reference": t.reference,
                "title": t.title,
                "buyer_name": t.buyer.official_name if t.buyer else "Organisme Public",
                "deadline_at": t.deadline_at.isoformat() if t.deadline_at else None,
                "line_items": [
                    {"designation": li.designation, "technical_specs": li.technical_specs, "quantity": float(li.quantity or 1.0)}
                    for li in t.line_items
                ],
            }
            ai_diag = ai_matching_agent.get_cached_diagnosis(t.portal_id) or ai_matching_agent.diagnose_tender_dict(t_dict, persist=False)
            ai_rate = float(ai_diag.matching_rate) if ai_diag else 0.0
            xyz = OpportunityXYZEngine.evaluate(
                tender_data=t_dict,
                technical_fit_x=ai_rate or 50.0,
                hardware_dependency=ai_diag.hardware_dependency if ai_diag else "NONE",
                primary_domain=ai_diag.primary_domain if ai_diag else "",
                cps_findings=CPSDeterministicExtractor.extract(t_dict),
            )
            best_score = round(max(xyz.opportunity_score, ai_rate), 1)
            if best_score < min_score:
                continue

            zip_path = cache_dir / f"tender_{t.portal_id}.zip"
            has_zip = zip_path.exists() and zip_path.stat().st_size > 0
            dce_url = _normalize_ao_dce_url(ao_obj.dce_url if ao_obj else t.attachment_url, ao_obj, t.portal_id)
            items.append({
                "portal_id": t.portal_id,
                "reference": t.reference,
                "title": t.title,
                "buyer_name": t_dict["buyer_name"],
                "deadline_at": t.deadline_at.strftime("%d/%m/%Y %H:%M") if t.deadline_at else "",
                "estimation_mad": ao_det["estimation_mad"],
                "score": best_score,
                "ai_matching_rate": round(ai_rate, 1),
                "opportunity_score": xyz.opportunity_score,
                "has_cached_zip": has_zip,
                "dce_url": dce_url,
            })

    # Pending items first, then highest score
    items.sort(key=lambda x: (x["has_cached_zip"], -x["score"]))
    cached_count = sum(1 for x in items if x["has_cached_zip"])
    pending_count = len(items) - cached_count

    return {
        "success": True,
        "min_score": min_score,
        "total_high_fit": len(items),
        "cached_count": cached_count,
        "pending_count": pending_count,
        "items": items[:limit],
    }


@ao_router.post("/batch-download/start")
async def start_high_fit_server_download(
    bg_tasks: BackgroundTasks,
    min_score: float = Query(70.0, ge=30.0, le=95.0),
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Starts server-side download of >= 70% archives into data/attachments/ & scans data/dce_inbox/."""
    from src.engine.batch_manager import batch_manager
    if batch_manager.high_fit_dl_state.get("is_running"):
        return {"success": True, "status": "already_running", **batch_manager.high_fit_dl_state}
    bg_tasks.add_task(batch_manager.run_high_fit_server_download, min_score=min_score)
    return {
        "success": True,
        "status": "started",
        "message": f"Téléchargement serveur (≥ {min_score:.0f}%) démarré en arrière-plan.",
    }


@ao_router.get("/batch-download/status")
async def get_high_fit_server_download_status(
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Returns live % progress of server-side >= 70% archive download."""
    from src.engine.batch_manager import batch_manager
    return {"success": True, **batch_manager.high_fit_dl_state}


@ao_router.post("/reclassify-types")
async def reclassify_ao_contract_types_endpoint(
    reparse_raw_html: bool = Query(True),
    limit: int = Query(5000, ge=1, le=20000),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(require_role(["admin"])),
) -> Dict[str, Any]:
    """Backfills Decree 2-22-431 contract classifications across stored AOs."""
    from src.api.routes.feed import invalidate_feed_cache
    from src.ingestion.ao.dce_inbox import backfill_ao_contract_types

    stats = await backfill_ao_contract_types(
        session,
        reparse_raw_html=reparse_raw_html,
        limit=limit,
    )
    invalidate_feed_cache()
    return {"success": True, **stats}

