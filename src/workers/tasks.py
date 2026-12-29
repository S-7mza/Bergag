import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from src.core.redis_bus import (
    QUEUE_CRAWL,
    QUEUE_FAST,
    acquire_ingestion_lock,
    bump_feed_cache_epoch,
    enqueue_job,
    publish_live_ingestion_state,
    register_deferred_job,
    release_ingestion_lock,
    renew_ingestion_lock,
    unregister_deferred_job,
    update_job_state,
)

logger = logging.getLogger("BergagWorkers")


async def task_sync_all_profiles(
    ctx: Dict[str, Any],
    profile_name: Optional[str] = None,
    limit: int = 2500,
    force_refresh: bool = False,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Syncs DB ProfileMatch + AI diagnosis across active sector profiles scoped per tenant workspace.
    """
    from src.core.tenant_context import use_tenant_context
    from src.database.session import async_session_factory
    from src.engine.ai_matching_agent import ai_matching_agent
    from src.models.tenant import DEFAULT_TENANT_ID
    from src.profiles.loader import load_all_profiles

    job_id = str(ctx.get("job_id") or "")
    eff_tid = tenant_id or str(DEFAULT_TENANT_ID)
    if job_id:
        await update_job_state(job_id, status="in_progress", progress=10, message="Chargement des profils actifs...", tenant_id=eff_tid)

    with use_tenant_context(eff_tid, is_platform_admin=False):
        if profile_name and profile_name != "all":
            profile_ids = [profile_name]
        else:
            profile_ids = [p.profile_id for p in load_all_profiles(tenant_id=eff_tid) if getattr(p, "profile_id", None)]

        reports: Dict[str, Any] = {}
        total = max(1, len(profile_ids))
        async with async_session_factory() as session:
            for idx, pid in enumerate(profile_ids, start=1):
                try:
                    rep = await ai_matching_agent.sync_avis_diagnoses_to_db(
                        session=session,
                        profile_name=pid,
                        limit=limit,
                        force_refresh=force_refresh,
                    )
                    reports[pid] = rep
                except Exception as e:
                    try:
                        await session.rollback()
                    except Exception:
                        pass
                    logger.warning(f"Profile sync failed for {pid}: {e}")
                    reports[pid] = {"error": str(e)}
                if job_id:
                    pct = 15 + int((idx / total) * 75)
                    await update_job_state(job_id, progress=pct, message=f"Synchronisation profil {pid} ({idx}/{total})", tenant_id=eff_tid)

        await bump_feed_cache_epoch(profile_name, tenant_id=eff_tid)
        # Deduplicate notification evaluation so concurrent profile syncs don't flood arq:queue:fast.
        should_notify = True
        try:
            from src.core.redis_bus import get_redis_client
            r_notif = await get_redis_client()
            if r_notif is not None:
                try:
                    should_notify = bool(await r_notif.set(f"bergag:lock:notif_eval:{eff_tid}", "1", nx=True, ex=180))
                finally:
                    await r_notif.aclose()
        except Exception:
            should_notify = True
        if should_notify:
            await enqueue_job(
                "task_evaluate_notifications",
                queue_name=QUEUE_FAST,
                hours_lookback=24,
                tenant_id=eff_tid,
                _dedupe_key="notif_eval",
                _dedupe_ttl_s=240,
            )
        if job_id:
            await update_job_state(job_id, status="complete", progress=100, message="Synchronisation terminée", result=reports, tenant_id=eff_tid)
        from src.core.redis_bus import release_job_dedupe
        await release_job_dedupe(f"sync_profiles:{profile_name or 'all'}", tenant_id=eff_tid)
        return {"profiles_synced": len(reports), "reports": reports}


async def task_recalculate_scores(
    ctx: Dict[str, Any],
    profile_name: Optional[str] = None,
    source_type: str = "all",
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """ARQ task for /api/recalculate-scores strictly scoped to tenant_id."""
    import time as _time
    from src.api.routes.feed import _all_prewarm_targets, invalidate_feed_cache, prewarm_feed_caches
    from src.core.tenant_context import get_current_tenant_id, use_tenant_context
    from src.engine.ai_matching_agent import ai_matching_agent
    from src.engine.scoring_cascade import ScoringCascadeEngine

    eff_tid = str(tenant_id or get_current_tenant_id())
    job_id = str(ctx.get("job_id") or "")
    with use_tenant_context(eff_tid, role="admin"):
        targets = _all_prewarm_targets(profile_name)
        if source_type in ("bdc", "ao"):
            targets = [(p, s) for p, s in targets if s == source_type]

        steps: List[Dict[str, Any]] = [
            {"id": "invalidate", "label": "Invalidation des caches Score & IA", "status": "in_progress", "detail": ""},
            *[
                {"id": f"{p}:{s}", "label": f"Calcul {s.upper()} · {p}", "status": "pending", "detail": ""}
                for p, s in targets
            ],
            {"id": "epoch", "label": "Publication de l'index temps réel", "status": "pending", "detail": ""},
        ]

        async def _emit(status: str, progress: int, message: str, error: Optional[str] = None) -> None:
            if job_id:
                await update_job_state(
                    job_id,
                    status=status,
                    progress=progress,
                    message=message,
                    result={"recalculated": [f"{p}:{s}" for p, s in targets], "count": len(targets), "steps": steps},
                    error=error,
                    tenant_id=eff_tid,
                )

        try:
            await _emit("in_progress", 10, "Invalidation des caches Score & IA...")
            t0 = _time.monotonic()
            _STAGE23_CACHE = getattr(ScoringCascadeEngine, "_STAGE23_CACHE", {})
            if isinstance(_STAGE23_CACHE, dict):
                _STAGE23_CACHE.clear()

            if not profile_name or profile_name in ("all", "special_ai_hybrid", "software_data"):
                ai_matching_agent.invalidate_diagnosis(profile_id=profile_name)
            invalidate_feed_cache(profile_name, prewarm=False, tenant_id=eff_tid)
            steps[0]["status"] = "done"
            steps[0]["detail"] = f"{_time.monotonic() - t0:.1f}s"

            total_t = max(1, len(targets))
            for idx, (prof_id, src_t) in enumerate(targets, start=1):
                step = steps[idx]
                step["status"] = "in_progress"
                pct = 15 + int(((idx - 1) / total_t) * 75)
                await _emit("in_progress", pct, f"Calcul {src_t.upper()} ({prof_id}) [{idx}/{total_t}]...")
                t_step = _time.monotonic()
                await prewarm_feed_caches([(prof_id, src_t)])
                step["status"] = "done"
                step["detail"] = f"{_time.monotonic() - t_step:.1f}s"

            steps[-1]["status"] = "in_progress"
            await _emit("in_progress", 95, "Synchronisation de l'index temps réel...")
            t_ep = _time.monotonic()
            await bump_feed_cache_epoch(profile_name, tenant_id=eff_tid)
            steps[-1]["status"] = "done"
            steps[-1]["detail"] = f"{_time.monotonic() - t_ep:.1f}s"

            res = {"recalculated": [f"{p}:{s}" for p, s in targets], "count": len(targets), "steps": steps}
            await _emit("complete", 100, f"Recalcul terminé ({len(targets)} flux mis à jour)")
            return res
        except Exception as exc:
            for st in steps:
                if st["status"] == "in_progress":
                    st["status"] = "failed"
                    st["detail"] = str(exc)[:120]
            await _emit("failed", 100, f"Échec du recalcul : {exc}", error=str(exc))
            raise


async def task_attachment_fetch_and_extract(ctx: Dict[str, Any], portal_id: int) -> Dict[str, Any]:
    """ARQ crawl-queue task to fetch/extract tender attachments without blocking HTTP handlers."""
    from src.scraper.attachment_worker import AttachmentWorker

    job_id = str(ctx.get("job_id") or "")
    if job_id:
        await update_job_state(job_id, status="in_progress", progress=25, message=f"Extraction pièces jointes #{portal_id}...")

    worker = AttachmentWorker()
    extracted = await worker.process_tender_attachment(portal_id)
    result = {"portal_id": portal_id, "extracted_keys": list(extracted.keys()) if isinstance(extracted, dict) else []}
    if job_id:
        await update_job_state(job_id, status="complete", progress=100, message="Extraction terminée", result=result)
    return result


async def task_warm_linked_documents(
    ctx: Dict[str, Any],
    root_portal_id: Optional[int] = None,
    max_jobs: int = 8,
) -> Dict[str, Any]:
    """ARQ crawl-queue task: drain queued linked BDC PDFs outside `mp_web` with concurrency=1 portal egress."""
    from src.core.redis_bus import get_redis_client
    from src.database.session import async_session_factory
    from src.engine.linked_doc_warmer import (
        PORTAL_EGRESS_LOCK_KEY,
        get_linked_docs_progress,
        run_warm_queue_loop,
    )

    job_id = str(ctx.get("job_id") or "")
    label = f"#{root_portal_id}" if root_portal_id else "file"
    lock_token = job_id or f"warm-{id(ctx)}"
    r = await get_redis_client()
    acquired = True
    if r is not None:
        try:
            acquired = bool(await r.set(PORTAL_EGRESS_LOCK_KEY, lock_token, nx=True, ex=600))
        except Exception:
            acquired = True
    if not acquired:
        if job_id:
            await update_job_state(
                job_id,
                status="complete",
                progress=100,
                message=f"Pré-chargement déjà actif ({label})",
                result={"skipped": "egress_lock_busy"},
            )
        return {"skipped": "egress_lock_busy"}

    try:
        if job_id:
            await update_job_state(job_id, status="in_progress", progress=5, message=f"Pré-chargement PDF liés ({label})...")

        async def _on_prog(idx: int, total: int, item_res: Dict[str, Any]) -> None:
            if not job_id:
                return
            pct = min(99, int((idx / max(1, total)) * 100))
            await update_job_state(
                job_id,
                status="in_progress",
                progress=pct,
                message=f"PDF liés {idx}/{total} : #{item_res.get('portal_id')} ({item_res.get('state')})",
                result={"last_item": item_res},
            )

        out = await run_warm_queue_loop(
            async_session_factory,
            worker_id=f"arq-crawl:{job_id[:16]}" if job_id else "arq-crawl",
            max_jobs=max(1, min(30, int(max_jobs or 8))),
            on_progress=_on_prog,
        )
        if root_portal_id is not None:
            async with async_session_factory() as s:
                out["progress"] = await get_linked_docs_progress(s, int(root_portal_id))
        if job_id:
            msg = (
                "En pause WAF (circuit ouvert)"
                if out.get("waf_circuit_open")
                else f"Pré-chargement terminé ({out.get('processed', 0)} document(s))"
            )
            await update_job_state(job_id, status="complete", progress=100, message=msg, result=out)
        return out
    finally:
        if r is not None:
            try:
                cur = await r.get(PORTAL_EGRESS_LOCK_KEY)
                cur_s = cur.decode("utf-8", "ignore") if isinstance(cur, (bytes, bytearray)) else str(cur or "")
                if cur_s == lock_token:
                    await r.delete(PORTAL_EGRESS_LOCK_KEY)
            except Exception:
                pass


async def _mirror_bdc_progress(
    stop_event: asyncio.Event,
    batch_manager: Any,
    target_task: Optional[asyncio.Task] = None,
) -> None:
    """
    Mirrors in-memory BatchManager progress to Redis and bridges cross-process
    Pause/Abort control signals written by the web process into worker-crawl.
    """
    from src.core.redis_bus import get_batch_control, clear_batch_control

    while not stop_event.is_set():
        active = getattr(batch_manager, "active_batch", None)
        try:
            ctrl = await get_batch_control("bdc")
        except Exception:
            ctrl = None

        if isinstance(ctrl, dict) and ctrl.get("mode") in ("pause", "abort"):
            ctrl_mode = ctrl.get("mode")
            ctrl_bid = str(ctrl.get("batch_id") or "").strip()
            active_bid = str(getattr(active, "batch_id", "") or "").strip()
            if not ctrl_bid or not active_bid or ctrl_bid == active_bid:
                if ctrl_mode == "abort":
                    batch_manager._abort_requested = True
                    batch_manager._pause_requested = False
                    logger.warning(f"[ARQ BDC] Remote ABORT received for {active_bid or ctrl_bid}; interrupting task.")
                    try:
                        await clear_batch_control("bdc")
                        await publish_live_ingestion_state("bdc", None)
                    except Exception:
                        pass
                    if target_task is not None and not target_task.done():
                        target_task.cancel()
                    break
                elif ctrl_mode == "pause":
                    if not getattr(batch_manager, "_pause_requested", False):
                        logger.info(f"[ARQ BDC] Remote PAUSE received for {active_bid or ctrl_bid}.")
                    batch_manager._pause_requested = True

        if active is not None:
            active_status = str(getattr(active, "status", "in_progress") or "in_progress").lower()
            if active_status in ("in_progress", "resuming", "running") and not getattr(batch_manager, "_abort_requested", False):
                await publish_live_ingestion_state("bdc", active.to_dict(), ttl_seconds=120)
            else:
                await publish_live_ingestion_state("bdc", None)
        await asyncio.sleep(1.5)


async def _mirror_ao_progress(stop_event: asyncio.Event, ao_manager: Any) -> None:
    from src.core.redis_bus import get_batch_control, get_cached_json, set_cached_json
    while not stop_event.is_set():
        abort_req = await get_cached_json("bergag:abort:ao")
        if abort_req and abort_req.get("requested"):
            ao_manager.request_abort()
            await set_cached_json("bergag:abort:ao", None, ttl_seconds=1)
        try:
            ctrl = await get_batch_control("ao")
            if isinstance(ctrl, dict) and ctrl.get("mode") in ("abort", "pause"):
                if ctrl["mode"] == "abort":
                    ao_manager.request_abort()
                elif ctrl["mode"] == "pause":
                    ao_manager.request_pause()
        except Exception:
            pass
        cur_run = getattr(ao_manager, "current_run", None)
        cur_status = str(cur_run.get("status") or "in_progress").lower() if isinstance(cur_run, dict) else ""
        if getattr(ao_manager, "is_running", False) and cur_run and cur_status in ("in_progress", "resuming", "running"):
            now_iso = datetime.now(timezone.utc).isoformat()
            snap = dict(cur_run)
            snap["updated_at"] = now_iso
            snap.setdefault("heartbeat_at", now_iso)
            snap["tenders_ingested"] = int(
                snap.get("tenders_ingested")
                or (int(snap.get("ingested") or 0) + int(snap.get("awards_ingested") or 0))
            )
            await publish_live_ingestion_state("ao", snap, ttl_seconds=120)
        else:
            await publish_live_ingestion_state("ao", None)
        await asyncio.sleep(1.5)


async def _mirror_awards_progress(stop_event: asyncio.Event, awards_manager: Any) -> None:
    from src.core.redis_bus import get_batch_control

    while not stop_event.is_set():
        try:
            ctrl = await get_batch_control("awards")
            if isinstance(ctrl, dict) and ctrl.get("mode") == "abort":
                awards_manager.abort_sync(user_name=str(ctrl.get("requested_by") or "Opérateur"))
        except Exception:
            pass
        job = getattr(awards_manager, "active_job", None)
        if getattr(awards_manager, "is_sync_running", None) and awards_manager.is_sync_running() and job is not None:
            now_iso = datetime.now(timezone.utc).isoformat()
            snap = job.to_dict() if hasattr(job, "to_dict") else dict(job)
            snap["domain"] = "awards"
            snap["updated_at"] = now_iso
            snap.setdefault("heartbeat_at", now_iso)
            snap.setdefault("last_checkpoint_at", now_iso)
            snap["tenders_ingested"] = int(snap.get("tenders_ingested") or snap.get("awards_ingested") or 0)
            await publish_live_ingestion_state("awards", snap, ttl_seconds=120)
        await asyncio.sleep(1.5)


def _make_awards_resume_callback(batch_id: str, max_pages: int = 50, start_page: int = 0, ingested: int = 0, progress_pct: int = 10):
    now_start = datetime.now(timezone.utc).isoformat()
    aw_snap: Dict[str, Any] = {
        "batch_id": batch_id,
        "domain": "awards",
        "status": "in_progress",
        "started_at": now_start,
        "progress_pct": int(progress_pct or 10),
        "current_step": f"Reprise {batch_id}...",
        "pages_requested": int(max_pages or 50),
        "pages_completed": int(start_page or 0),
        "awards_ingested": int(ingested or 0),
        "tenders_ingested": int(ingested or 0),
        "errors_count": 0,
        "updated_at": now_start,
        "heartbeat_at": now_start,
        "last_checkpoint_at": now_start,
    }

    async def _cb(event_type: str, data: Dict[str, Any]) -> None:
        now_i = datetime.now(timezone.utc).isoformat()
        if data.get("step_description"):
            aw_snap["current_step"] = str(data["step_description"])
        if data.get("page") is not None:
            aw_snap["pages_completed"] = int(data["page"])
        if data.get("max_pages") is not None:
            aw_snap["pages_requested"] = int(data["max_pages"])
        if data.get("processed_count") is not None:
            aw_snap["awards_ingested"] = int(data["processed_count"])
            aw_snap["tenders_ingested"] = int(data["processed_count"])
        tot_p = max(1, int(aw_snap.get("pages_requested") or 1))
        cur_p = int(aw_snap.get("pages_completed") or 0)
        aw_snap["progress_pct"] = min(95, max(5, int(10 + (cur_p / tot_p) * 85)))
        aw_snap["updated_at"] = now_i
        aw_snap["heartbeat_at"] = now_i
        if event_type in ("page_stats", "award_ingested", "plan_initialized"):
            aw_snap["last_checkpoint_at"] = now_i
        await publish_live_ingestion_state("awards", dict(aw_snap), ttl_seconds=120)

    return aw_snap, _cb


async def _post_ingestion_sync_and_cache(profile_name: Optional[str] = None) -> None:
    from src.core.redis_bus import invalidate_all_scoring_caches

    await invalidate_all_scoring_caches(profile_name, clear_local_feed=False)
    await enqueue_job(
        "task_sync_all_profiles",
        profile_name=profile_name,
        limit=1500,
        force_refresh=False,
        queue_name=QUEUE_FAST,
        _dedupe_key=f"sync_profiles:{profile_name or 'all'}",
        _dedupe_ttl_s=300,
    )
    await trigger_background_cache_refresh(
        reason="post_ingestion",
        profile_id=profile_name,
        refresh_radar=True,
        refresh_feed=True,
        recompute_niche_stats=True,
    )


async def _acquire_or_defer(
    *,
    domain: str,
    lock_owner: str,
    task_name: str,
    label: str,
    ttl_seconds: int = 3600,
    defer_attempt: int = 0,
    max_defer_attempts: int = 360,
    defer_seconds: int = 30,
    task_kwargs: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Acquires distributed lock for `domain`, or defers the job onto ARQ (up to `max_defer_attempts`)
    and records it in Redis so overlapping scheduled runs wait politely instead of silently dropping.
    Returns None when lock is acquired, or the deferred status dict when lock is busy.
    """
    job_key = f"{task_name}:{domain}"
    if await acquire_ingestion_lock(domain, lock_owner, ttl_seconds=ttl_seconds):
        await unregister_deferred_job(domain, job_key)
        return None
    if defer_attempt < max_defer_attempts:
        await register_deferred_job(
            domain,
            job_key,
            task_name=task_name,
            label=label,
            defer_seconds=defer_seconds,
        )
        kw = dict(task_kwargs or {})
        kw["defer_attempt"] = defer_attempt + 1
        await enqueue_job(
            task_name,
            queue_name=QUEUE_CRAWL,
            _defer_by=timedelta(seconds=defer_seconds),
            **kw,
        )
        return {
            "status": "deferred",
            "domain": domain,
            "attempt": defer_attempt + 1,
            "message": f"Verrou {domain} occupé — tâche reportée automatiquement de {defer_seconds}s ({label}).",
        }
    await unregister_deferred_job(domain, job_key)
    return {"status": "locked", "domain": domain, "message": f"Verrou {domain} toujours occupé après {max_defer_attempts} reports."}


async def task_run_ingestion_batch(
    ctx: Dict[str, Any],
    pages: int = 5,
    trigger_type: str = "scheduled",
    user_name: str = "Système (ARQ)",
    defer_attempt: int = 0,
) -> Dict[str, Any]:
    """ARQ crawl-queue task executing a BDC ingestion batch with distributed lock, deferral & Redis telemetry."""
    from src.engine.batch_manager import batch_manager

    job_id = str(ctx.get("job_id") or "")
    lock_owner = f"arq:{job_id or trigger_type}"
    deferred = await _acquire_or_defer(
        domain="bdc",
        lock_owner=lock_owner,
        task_name="task_run_ingestion_batch",
        label=f"BDC Delta ({pages}p)",
        ttl_seconds=3600,
        defer_attempt=defer_attempt,
        task_kwargs={"pages": pages, "trigger_type": trigger_type, "user_name": user_name},
    )
    if deferred is not None:
        return deferred

    stop_evt = asyncio.Event()
    batch_task = asyncio.create_task(
        batch_manager.execute_batch(pages=pages, trigger_type=trigger_type, user_name=user_name)
    )
    mirror_task = asyncio.create_task(_mirror_bdc_progress(stop_evt, batch_manager, target_task=batch_task))
    hb_task = asyncio.create_task(_lock_heartbeat(stop_evt, "bdc", lock_owner, ttl_seconds=3600))
    try:
        if job_id:
            await update_job_state(job_id, status="in_progress", progress=10, message=f"Ingestion BDC ({pages} pages)...")
        batch = await batch_task
        await _post_ingestion_sync_and_cache(None)
        res = {
            "batch_id": str(getattr(batch, "batch_id", "")),
            "status": getattr(batch, "status", "completed"),
            "tenders_ingested": getattr(batch, "tenders_ingested", 0),
        }
        if job_id:
            await update_job_state(job_id, status="complete", progress=100, message="Lot BDC terminé", result=res)
        return res
    except asyncio.CancelledError:
        res = {
            "batch_id": str(getattr(getattr(batch_manager, "active_batch", None), "batch_id", "")),
            "status": "aborted",
            "tenders_ingested": int(getattr(getattr(batch_manager, "active_batch", None), "tenders_ingested", 0) or 0),
        }
        if job_id:
            await update_job_state(job_id, status="aborted", progress=100, message="Lot BDC arrêté par l'utilisateur", result=res)
        return res
    finally:
        stop_evt.set()
        if not batch_task.done():
            batch_task.cancel()
        mirror_task.cancel()
        hb_task.cancel()
        await publish_live_ingestion_state("bdc", None)
        await release_ingestion_lock("bdc", owner=lock_owner)


async def task_run_bdc_active_sync(
    ctx: Dict[str, Any],
    user_name: str = "Admin (ARQ)",
    target_portal_ids: Optional[List[int]] = None,
    resume_batch_id: Optional[str] = None,
    defer_attempt: int = 0,
) -> Dict[str, Any]:
    """ARQ crawl-queue task for 100% active BDC market synchronization (supports checkpoint resume & lock deferral)."""
    from src.engine.batch_manager import batch_manager

    job_id = str(ctx.get("job_id") or "")
    lock_owner = f"arq-sync:{job_id}"
    deferred = await _acquire_or_defer(
        domain="bdc",
        lock_owner=lock_owner,
        task_name="task_run_bdc_active_sync",
        label="BDC Sync 100%",
        ttl_seconds=3600,
        defer_attempt=defer_attempt,
        task_kwargs={"user_name": user_name, "target_portal_ids": target_portal_ids, "resume_batch_id": resume_batch_id},
    )
    if deferred is not None:
        return deferred

    stop_evt = asyncio.Event()
    batch_task = asyncio.create_task(
        batch_manager.execute_active_sync_batch(
            user_name=user_name,
            target_portal_ids=target_portal_ids,
            resume_batch_id=resume_batch_id,
        )
    )
    mirror_task = asyncio.create_task(_mirror_bdc_progress(stop_evt, batch_manager, target_task=batch_task))
    hb_task = asyncio.create_task(_lock_heartbeat(stop_evt, "bdc", lock_owner, ttl_seconds=3600))
    try:
        if job_id:
            await update_job_state(job_id, status="in_progress", progress=10, message="Sync 100% Marché Actif BDC...")
        batch = await batch_task
        await _post_ingestion_sync_and_cache(None)
        b_status = getattr(batch, "status", "completed")
        if target_portal_ids is None and b_status in ("completed", "completed_with_retries"):
            try:
                from datetime import datetime
                from zoneinfo import ZoneInfo
                from src.config.settings import settings
                from src.database.session import async_session_factory
                from src.ingestion.coordinator import IngestionCoordinator

                today_str = datetime.now(ZoneInfo(settings.digest_timezone)).strftime("%Y-%m-%d")
                async with async_session_factory() as session:
                    await IngestionCoordinator.set_watermark(
                        session,
                        "bdc_daily_sync",
                        last_run_date=today_str,
                        last_status=b_status,
                        last_batch_id=str(getattr(batch, "batch_id", "")) or None,
                    )
                    await session.commit()
            except Exception as wm_err:
                logger.debug(f"[ARQ BDC] Watermark save skipped: {wm_err}")
        res = {
            "batch_id": str(getattr(batch, "batch_id", "")),
            "status": b_status,
            "tenders_ingested": getattr(batch, "tenders_ingested", 0),
        }
        if job_id:
            await update_job_state(job_id, status="complete", progress=100, message="Sync 100% BDC terminée", result=res)
        return res
    except asyncio.CancelledError:
        res = {
            "batch_id": str(getattr(getattr(batch_manager, "active_batch", None), "batch_id", "")),
            "status": "aborted",
            "tenders_ingested": int(getattr(getattr(batch_manager, "active_batch", None), "tenders_ingested", 0) or 0),
        }
        if job_id:
            await update_job_state(job_id, status="aborted", progress=100, message="Sync 100% BDC arrêtée par l'utilisateur", result=res)
        return res
    finally:
        stop_evt.set()
        if not batch_task.done():
            batch_task.cancel()
        mirror_task.cancel()
        hb_task.cancel()
        await publish_live_ingestion_state("bdc", None)
        await release_ingestion_lock("bdc", owner=lock_owner)


async def task_run_bdc_historical(
    ctx: Dict[str, Any],
    start_date: str,
    end_date: str,
    max_pages: int = 20,
    period_mode: str = "range",
    user_name: str = "Admin (ARQ)",
    send_emails: bool = False,
    defer_attempt: int = 0,
    start_page: Optional[int] = None,
    auto_seek: bool = True,
) -> Dict[str, Any]:
    """ARQ crawl-queue task for date-range/historical BDC ingestion (waits cleanly if BDC lock is busy)."""
    from src.engine.batch_manager import batch_manager

    job_id = str(ctx.get("job_id") or "")
    lock_owner = f"arq-hist:{job_id}"
    deferred = await _acquire_or_defer(
        domain="bdc",
        lock_owner=lock_owner,
        task_name="task_run_bdc_historical",
        label=f"BDC Historique ({start_date})",
        ttl_seconds=3600,
        defer_attempt=defer_attempt,
        task_kwargs={
            "start_date": start_date,
            "end_date": end_date,
            "max_pages": max_pages,
            "period_mode": period_mode,
            "user_name": user_name,
            "send_emails": send_emails,
            "start_page": start_page,
            "auto_seek": auto_seek,
        },
    )
    if deferred is not None:
        return deferred

    stop_evt = asyncio.Event()
    batch_task = asyncio.create_task(
        batch_manager.execute_historical_batch(
            start_date=start_date,
            end_date=end_date,
            max_pages=max_pages,
            period_mode=period_mode,
            trigger_type="historical",
            user_name=user_name,
            send_emails=send_emails,
            start_page=start_page,
            auto_seek=auto_seek,
        )
    )
    mirror_task = asyncio.create_task(_mirror_bdc_progress(stop_evt, batch_manager, target_task=batch_task))
    hb_task = asyncio.create_task(_lock_heartbeat(stop_evt, "bdc", lock_owner, ttl_seconds=3600))
    try:
        if job_id:
            await update_job_state(job_id, status="in_progress", progress=10, message=f"Rattrapage historique {start_date}...")
        batch = await batch_task
        await _post_ingestion_sync_and_cache(None)
        res = {"batch_id": str(getattr(batch, "batch_id", "")), "status": getattr(batch, "status", "completed")}
        if job_id:
            await update_job_state(job_id, status="complete", progress=100, message="Lot historique terminé", result=res)
        return res
    except asyncio.CancelledError:
        res = {
            "batch_id": str(getattr(getattr(batch_manager, "active_batch", None), "batch_id", "")),
            "status": "aborted",
        }
        if job_id:
            await update_job_state(job_id, status="aborted", progress=100, message="Lot historique arrêté par l'utilisateur", result=res)
        return res
    finally:
        stop_evt.set()
        if not batch_task.done():
            batch_task.cancel()
        mirror_task.cancel()
        hb_task.cancel()
        await publish_live_ingestion_state("bdc", None)
        await release_ingestion_lock("bdc", owner=lock_owner)


async def _lock_heartbeat(stop_evt: asyncio.Event, domain: str, owner: str, ttl_seconds: int = 1800) -> None:
    while not stop_evt.is_set():
        await asyncio.sleep(60)
        if stop_evt.is_set():
            break
        try:
            await renew_ingestion_lock(domain, owner, ttl_seconds=ttl_seconds)
        except Exception:
            pass


async def task_run_ao_sync(
    ctx: Dict[str, Any],
    max_pages: int = 5,
    include_awards: bool = True,
    year: int = 2026,
    triggered_by: str = "Admin (ARQ)",
    include_active: bool = True,
    full_backfill: bool = False,
    pub_window_days: Optional[int] = None,
    windowed: bool = False,
    catchup_missing: bool = False,
    resume_batch_id: Optional[str] = None,
    defer_attempt: int = 0,
) -> Dict[str, Any]:
    """ARQ crawl-queue task for Appels d'Offres (AO) sync (supports checkpoint resume & lock deferral)."""
    from src.ingestion.ao.pipeline import ao_ingestion_manager

    job_id = str(ctx.get("job_id") or "")
    # Serialize all AO pipeline executions under the single 'ao' domain lock; BDC & Awards stay parallel
    lock_domain = "ao"
    lock_owner = f"arq-ao:{job_id}"
    deferred = await _acquire_or_defer(
        domain=lock_domain,
        lock_owner=lock_owner,
        task_name="task_run_ao_sync",
        label=(
            "🎯 Rattrapage 100% AO manquants"
            if catchup_missing
            else f"AO Sync ({'Awards' if not include_active else f'{max_pages}p'})"
        ),
        ttl_seconds=3600,
        defer_attempt=defer_attempt,
        task_kwargs={
            "max_pages": max_pages,
            "include_awards": include_awards,
            "year": year,
            "triggered_by": triggered_by,
            "include_active": include_active,
            "full_backfill": full_backfill,
            "pub_window_days": pub_window_days,
            "windowed": windowed,
            "catchup_missing": catchup_missing,
            "resume_batch_id": resume_batch_id,
        },
    )
    if deferred is not None:
        return deferred

    stop_evt = asyncio.Event()
    mirror_task = asyncio.create_task(_mirror_ao_progress(stop_evt, ao_ingestion_manager))
    hb_task = asyncio.create_task(_lock_heartbeat(stop_evt, lock_domain, lock_owner, ttl_seconds=3600))
    ao_run_result: Optional[Dict[str, Any]] = None
    try:
        if job_id:
            msg_init = "🎯 Rattrapage garanti 100% AO manquants..." if catchup_missing else f"Sync AO ({max_pages} pages)..."
            await update_job_state(job_id, status="in_progress", progress=10, message=msg_init)
        res = await ao_ingestion_manager.run(
            max_pages=max_pages,
            include_awards=include_awards,
            year=year,
            triggered_by=triggered_by,
            include_active=include_active,
            full_backfill=full_backfill,
            pub_window_days=pub_window_days,
            windowed=windowed,
            catchup_missing=catchup_missing,
            resume_batch_id=resume_batch_id,
        )
        ao_run_result = res
        await _post_ingestion_sync_and_cache(None)
        if include_active and full_backfill and res.get("status") in ("completed", "completed_with_retries"):
            try:
                from datetime import datetime
                from zoneinfo import ZoneInfo
                from src.config.settings import settings
                from src.database.session import async_session_factory
                from src.ingestion.coordinator import IngestionCoordinator

                today_str = datetime.now(ZoneInfo(settings.digest_timezone)).strftime("%Y-%m-%d")
                async with async_session_factory() as session:
                    await IngestionCoordinator.set_watermark(
                        session,
                        "ao_daily_sync",
                        last_run_date=today_str,
                        last_status=str(res.get("status") or "completed"),
                        last_batch_id=str(res.get("batch_id") or "") or None,
                    )
                    await session.commit()
            except Exception as wm_err:
                logger.debug(f"[ARQ AO] Watermark save skipped: {wm_err}")
        if job_id:
            await update_job_state(job_id, status="complete", progress=100, message="Synchronisation AO terminée", result=res)
        return res
    finally:
        stop_evt.set()
        mirror_task.cancel()
        hb_task.cancel()
        if not (isinstance(ao_run_result, dict) and ao_run_result.get("status") == "already_running"):
            await publish_live_ingestion_state("ao", None)
        await release_ingestion_lock(lock_domain, owner=lock_owner)


async def task_backfill_ao_awards(
    ctx: Dict[str, Any],
    limit: int = 100,
    keyword: Optional[str] = None,
    triggered_by: str = "Admin (ARQ)",
) -> Dict[str, Any]:
    """ARQ crawl-queue task for JAL PDF OCR enrichment of AO awards."""
    from src.ingestion.ao.pipeline import ao_ingestion_manager

    job_id = str(ctx.get("job_id") or "")
    if not await acquire_ingestion_lock("ao", f"arq-ao-backfill:{job_id}", ttl_seconds=3600):
        return {"status": "locked", "message": "Une tâche AO est déjà en cours."}

    stop_evt = asyncio.Event()
    mirror_task = asyncio.create_task(_mirror_ao_progress(stop_evt, ao_ingestion_manager))
    try:
        if job_id:
            await update_job_state(job_id, status="in_progress", progress=10, message=f"OCR JAL AO Awards ({limit})...")
        res = await ao_ingestion_manager.backfill_ao_awards(
            limit=limit,
            keyword=keyword,
            triggered_by=triggered_by,
        )
        try:
            await enqueue_job("task_sync_ao_canonical_links", queue_name=QUEUE_FAST)
        except Exception as _canon_err:
            logger.debug(f"[AO Backfill] canonical link enqueue skipped: {_canon_err}")
        if job_id:
            await update_job_state(job_id, status="complete", progress=100, message="Enrichissement JAL AO terminé", result=res)
        return res
    finally:
        stop_evt.set()
        mirror_task.cancel()
        await publish_live_ingestion_state("ao", None)
        await release_ingestion_lock("ao")


async def task_drain_retry_queue(
    ctx: Dict[str, Any],
    source_type: str = "bdc",
    limit: int = 40,
    user_name: str = "Zero-Loss Retry (ARQ)",
    defer_attempt: int = 0,
) -> Dict[str, Any]:
    """Drains due items AND failed page/partition units from PostgreSQL `ingestion_retry_queue` (G1)."""
    from src.database.session import async_session_factory
    from src.engine.batch_manager import batch_manager
    from src.ingestion.coordinator import IngestionCoordinator

    job_id = str(ctx.get("job_id") or "")
    async with async_session_factory() as session:
        due_ids = await IngestionCoordinator.get_due_retry_ids(session, source_type=source_type, limit=limit)
        due_units = await IngestionCoordinator.get_due_retry_units(session, source_type=source_type, limit=10)

    if not due_ids and not due_units:
        res = {"drained": 0, "resolved": 0, "failed": 0, "units_recovered": 0, "message": "File Zero-Perte vide."}
        if job_id:
            await update_job_state(job_id, status="complete", progress=100, message=res["message"], result=res)
        return res

    lock_owner = f"arq-retry:{source_type}:{job_id}"
    lock_dom = "ao" if source_type == "ao" else ("awards:bdc" if source_type == "awards" else "bdc")
    deferred = await _acquire_or_defer(
        domain=lock_dom,
        lock_owner=lock_owner,
        task_name="task_drain_retry_queue",
        label=f"Retry {source_type.upper()}",
        ttl_seconds=3600,
        defer_attempt=defer_attempt,
        task_kwargs={"source_type": source_type, "limit": limit, "user_name": user_name},
    )
    if deferred is not None:
        return deferred

    stop_evt = asyncio.Event()
    hb_task = asyncio.create_task(_lock_heartbeat(stop_evt, lock_dom, lock_owner, ttl_seconds=3600))
    try:
        resolved_cnt = 0
        failed_cnt = 0
        units_recovered = 0
        recovered_pids: List[int] = list(due_ids)

        # 1. Recover due failed listing pages/partitions into target portal_ids (G1)
        if due_units and source_type == "bdc":
            from src.scraper.client import PortalHttpClient
            from src.scraper.listing_spider import ListingSpider
            client = PortalHttpClient()
            spider = ListingSpider(client)
            try:
                async with async_session_factory() as u_sess:
                    for unit in due_units:
                        params = unit.params or {}
                        pg = int(params.get("page") or 1)
                        ps = int(params.get("page_size") or 50)
                        try:
                            _, cards, _ = await spider.fetch_active(page=pg, page_size=ps)
                            for c in cards:
                                if c.get("portal_id"):
                                    recovered_pids.append(int(c["portal_id"]))
                            await IngestionCoordinator.mark_retry_result(
                                u_sess, source_type=source_type, unit_type=unit.unit_type, unit_key=unit.unit_key, success=True
                            )
                            units_recovered += 1
                        except Exception as e_u:
                            await IngestionCoordinator.mark_retry_result(
                                u_sess, source_type=source_type, unit_type=unit.unit_type, unit_key=unit.unit_key, success=False, error=str(e_u)
                            )
                    await u_sess.commit()
            finally:
                await client.close()

        recovered_pids = sorted(set(recovered_pids), reverse=True)
        batch = None
        if recovered_pids and source_type == "bdc":
            if job_id:
                await update_job_state(job_id, status="in_progress", progress=35, message=f"Rattrapage de {len(recovered_pids)} avis...")
            batch = await batch_manager.execute_active_sync_batch(
                user_name=user_name,
                target_portal_ids=recovered_pids[:limit],
            )
        elif recovered_pids and source_type == "ao":
            from src.ingestion.ao.pipeline import ao_ingestion_manager
            await ao_ingestion_manager.run(max_pages=10, include_awards=False, triggered_by=user_name, full_backfill=True)
        elif due_units and source_type == "awards":
            from sqlalchemy import select as _aw_select
            from src.ingestion.awards.matcher import compute_compound_ref_key
            from src.ingestion.awards.service import AwardsIngestionService
            from src.models.tender import Award
            from src.scraper.client import PortalHttpClient
            from src.scraper.results_spider import ResultsSpider

            if job_id:
                await update_job_state(job_id, status="in_progress", progress=35, message=f"Rattrapage de {len(due_units)} page(s) d'attributions...")
            client = PortalHttpClient()
            spider = ResultsSpider(client)
            try:
                async with async_session_factory() as u_sess:
                    service = AwardsIngestionService(u_sess, client)
                    if hasattr(service, "matcher") and hasattr(service.matcher, "enable_buyer_cache"):
                        service.matcher.enable_buyer_cache()
                    for unit in due_units:
                        params = unit.params or {}
                        pg = int(params.get("page") or 1)
                        ps = int(params.get("page_size") or 50)
                        ds = params.get("date_start")
                        de = params.get("date_end")
                        try:
                            raw_log, awards_cards, _ = await spider.fetch_results(
                                page=pg,
                                page_size=ps,
                                date_start=ds,
                                date_end=de,
                            )
                            if awards_cards:
                                keys = list({
                                    compute_compound_ref_key((c.get("buyer_name") or "Acheteur Inconnu").strip(), (c.get("reference") or "").strip()[:64])[:255]
                                    for c in awards_cards
                                })
                                existing_pairs: set[tuple[str, str]] = set()
                                if keys:
                                    res_k = await u_sess.execute(
                                        _aw_select(Award.compound_ref_key, Award.winner_name).where(Award.compound_ref_key.in_(keys))
                                    )
                                    existing_pairs = {(str(r[0]), str(r[1])) for r in res_k.all() if len(r) >= 2}
                                missing_cards = [
                                    c for c in awards_cards
                                    if (
                                        compute_compound_ref_key((c.get("buyer_name") or "Acheteur Inconnu").strip(), (c.get("reference") or "").strip()[:64])[:255],
                                        (c.get("winner_name") or "—").strip(),
                                    ) not in existing_pairs
                                ]
                                if missing_cards:
                                    u_sess.add(raw_log)
                                    await u_sess.commit()
                                    for card in missing_cards:
                                        try:
                                            await service.ingest_award(card)
                                            await u_sess.commit()
                                            resolved_cnt += 1
                                        except Exception as e_card:
                                            failed_cnt += 1
                                            await u_sess.rollback()
                                            service._buyer_cache.clear()
                                            if hasattr(service, "matcher") and hasattr(service.matcher, "clear_cache"):
                                                service.matcher.clear_cache()
                                            logger.debug(f"[RetryDrain Awards] card error p.{pg}: {e_card}")
                            await IngestionCoordinator.mark_retry_result(
                                u_sess, source_type=source_type, unit_type=unit.unit_type, unit_key=unit.unit_key, success=True
                            )
                            units_recovered += 1
                            await u_sess.commit()
                        except Exception as e_u:
                            await u_sess.rollback()
                            service._buyer_cache.clear()
                            if hasattr(service, "matcher") and hasattr(service.matcher, "clear_cache"):
                                service.matcher.clear_cache()
                            await IngestionCoordinator.mark_retry_result(
                                u_sess, source_type=source_type, unit_type=unit.unit_type, unit_key=unit.unit_key, success=False, error=str(e_u)
                            )
                            await u_sess.commit()
                            failed_cnt += 1
            finally:
                await client.close()

        # 2. Mark resolved/failed for due_ids
        if due_ids:
            from sqlalchemy import select
            from src.models.tender import Tender
            async with async_session_factory() as session:
                existing = {
                    int(pid)
                    for pid in (await session.execute(select(Tender.portal_id).where(Tender.portal_id.in_(due_ids)))).scalars().all()
                }
                for pid in due_ids:
                    ok = pid in existing
                    await IngestionCoordinator.mark_retry_result(
                        session,
                        source_type=source_type,
                        portal_id=pid,
                        success=ok,
                        error=None if ok else "Non trouvé ou erreur portail lors du rattrapage",
                    )
                    if ok:
                        resolved_cnt += 1
                    else:
                        failed_cnt += 1
                await session.commit()

        await _post_ingestion_sync_and_cache(None)
        res = {
            "drained": len(due_ids) + len(due_units),
            "resolved": resolved_cnt,
            "failed": failed_cnt,
            "units_recovered": units_recovered,
            "batch_status": getattr(batch, "status", "completed") if batch else "completed",
        }
        if job_id:
            await update_job_state(
                job_id,
                status="complete",
                progress=100,
                message=f"Rattrapage {source_type.upper()} terminé ({resolved_cnt} résolus · {units_recovered} pages)",
                result=res,
            )
        return res
    finally:
        stop_evt.set()
        hb_task.cancel()
        await release_ingestion_lock(lock_dom, owner=lock_owner)


async def task_run_awards_sync(
    ctx: Dict[str, Any],
    pages: int = 10,
    page_size: int = 50,
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
    keyword: Optional[str] = None,
    category: Optional[str] = None,
    full_backfill: bool = False,
    triggered_by: str = "Daemon Worker (Awards ARQ)",
    resume_batch_id: Optional[str] = None,
    defer_attempt: int = 0,
    start_page: Optional[int] = None,
    include_page1_delta: bool = False,
    year: Optional[int] = None,
    auto_seek: bool = False,
) -> Dict[str, Any]:
    """ARQ crawl-queue task for scheduled BDC Awards synchronization (using lock:awards:bdc + deferral)."""
    from src.ingestion.batches.manager import awards_batch_manager
    from src.ingestion.awards.pipeline import AwardsIngestionPipeline

    job_id = str(ctx.get("job_id") or "")
    lock_owner = f"arq-awards:{job_id}"
    deferred = await _acquire_or_defer(
        domain="awards:bdc",
        lock_owner=lock_owner,
        task_name="task_run_awards_sync",
        label=f"Attributions ({pages}p)",
        ttl_seconds=3600,
        defer_attempt=defer_attempt,
        task_kwargs={
            "pages": pages,
            "page_size": page_size,
            "date_start": date_start,
            "date_end": date_end,
            "keyword": keyword,
            "category": category,
            "full_backfill": full_backfill,
            "triggered_by": triggered_by,
            "resume_batch_id": resume_batch_id,
            "start_page": start_page,
            "include_page1_delta": include_page1_delta,
            "year": year,
            "auto_seek": auto_seek,
        },
    )
    if deferred is not None:
        if job_id:
            await update_job_state(
                job_id,
                status="complete",
                progress=100,
                message=deferred.get("message") or "Synchronisation attributions reportée (verrou actif)",
                result=deferred,
            )
        return deferred
    if job_id:
        start_desc = f"p.{start_page}" if start_page else ("Seeker auto" if auto_seek else "p.1")
        await update_job_state(
            job_id,
            status="in_progress",
            progress=10,
            message=f"Synchronisation des attributions ({pages}p dès {start_desc})...",
        )
    stop_evt = asyncio.Event()
    mirror_task = None if resume_batch_id else asyncio.create_task(_mirror_awards_progress(stop_evt, awards_batch_manager))
    hb_task = asyncio.create_task(_lock_heartbeat(stop_evt, "awards:bdc", lock_owner, ttl_seconds=3600))
    try:
        if resume_batch_id:
            aw_snap, aw_cb = _make_awards_resume_callback(resume_batch_id, max_pages=pages)
            await publish_live_ingestion_state("awards", aw_snap, ttl_seconds=120)
            res = await AwardsIngestionPipeline().run(
                max_pages=pages,
                page_size=page_size,
                date_start=date_start,
                date_end=date_end,
                keyword=keyword,
                category=category,
                triggered_by=triggered_by,
                full_backfill=full_backfill,
                resume_batch_id=resume_batch_id,
                progress_callback=aw_cb,
                start_page=start_page,
                include_page1_delta=include_page1_delta,
                year=year,
                auto_seek=auto_seek,
            )
        else:
            res = await awards_batch_manager.execute_sync(
                pages=pages,
                page_size=page_size,
                date_start=date_start,
                date_end=date_end,
                keyword=keyword,
                category=category,
                user_name=triggered_by,
                full_backfill=full_backfill,
                start_page=start_page,
                include_page1_delta=include_page1_delta,
                year=year,
                auto_seek=auto_seek,
            )
        if job_id:
            await update_job_state(
                job_id,
                status="complete",
                progress=100,
                message=f"Attributions ({res.get('awards_ingested', 0)} enregistrées, {res.get('pages_completed', 0)}p)",
                result=res,
            )
        await enqueue_job("task_evaluate_notifications", queue_name=QUEUE_FAST, hours_lookback=24)
        return res
    except Exception as e_aw:
        if job_id:
            await update_job_state(
                job_id,
                status="failed",
                progress=100,
                message=f"Erreur sync attributions : {str(e_aw)[:180]}",
                error=str(e_aw)[:300],
            )
        raise
    finally:
        stop_evt.set()
        if mirror_task is not None:
            mirror_task.cancel()
        hb_task.cancel()
        await publish_live_ingestion_state("awards", None)
        await release_ingestion_lock("awards:bdc", owner=lock_owner)


async def task_resume_batch(
    ctx: Dict[str, Any],
    batch_id: str,
    triggered_by: str = "Admin / Auto-Resume",
    defer_attempt: int = 0,
) -> Dict[str, Any]:
    """Resumes a paused/interrupted/incomplete ingestion batch from its saved PostgreSQL checkpoint."""
    from sqlalchemy import select
    from src.database.session import async_session_factory
    from src.engine.batch_manager import batch_manager
    from src.ingestion.ao.pipeline import ao_ingestion_manager
    from src.ingestion.awards.pipeline import AwardsIngestionPipeline
    from src.models.batch import IngestionBatch

    from src.core.redis_bus import clear_batch_control, set_cached_json

    job_id = str(ctx.get("job_id") or "")
    async with async_session_factory() as sess:
        row = (
            await sess.execute(select(IngestionBatch).where(IngestionBatch.batch_id == batch_id))
        ).scalar_one_or_none()
        if row is None:
            return {"status": "not_found", "batch_id": batch_id}
        row_status = str(getattr(row, "status", "") or "").lower()
        if row_status in ("completed", "completed_with_errors", "aborted"):
            if job_id:
                await update_job_state(job_id, status="complete", progress=100, message=f"Batch {batch_id} déjà terminé ({row_status})")
            return {"status": "already_finished", "batch_id": batch_id, "batch_status": row_status}
        domain = getattr(row, "domain", "bdc") or "bdc"
        cp = dict(getattr(row, "checkpoint_data", None) or {})

    lock_domain = "ao" if domain == "ao" else ("awards:bdc" if domain == "awards" else "bdc")
    lock_owner = f"arq-resume-{domain}:{job_id}"
    deferred = await _acquire_or_defer(
        domain=lock_domain,
        lock_owner=lock_owner,
        task_name="task_resume_batch",
        label=f"Reprise {batch_id}",
        ttl_seconds=3600,
        defer_attempt=defer_attempt,
        task_kwargs={"batch_id": batch_id, "triggered_by": triggered_by},
    )
    if deferred is not None:
        if job_id:
            await update_job_state(job_id, status="complete", progress=100, message=deferred.get("message") or f"Reprise {batch_id} reportée", result=deferred)
        return deferred

    # Mark resuming & clear control flags ONLY AFTER acquiring this domain's lock
    async with async_session_factory() as sess_mark:
        row_m = (
            await sess_mark.execute(select(IngestionBatch).where(IngestionBatch.batch_id == batch_id))
        ).scalar_one_or_none()
        if row_m is not None:
            row_m.pause_requested = False
            row_m.status = "in_progress"
            await sess_mark.commit()
    try:
        await clear_batch_control(domain)
        if domain == "ao":
            await set_cached_json("bergag:abort:ao", {"requested": False}, ttl_seconds=1)
    except Exception:
        pass

    if domain == "ao":
        stop_evt = asyncio.Event()
        mirror_task = asyncio.create_task(_mirror_ao_progress(stop_evt, ao_ingestion_manager))
        hb_task = asyncio.create_task(_lock_heartbeat(stop_evt, lock_domain, lock_owner, ttl_seconds=3600))
        res_ao = None
        try:
            res_ao = await ao_ingestion_manager.run(triggered_by=triggered_by, resume_batch_id=batch_id)
            await _post_ingestion_sync_and_cache(None)
            return res_ao
        finally:
            stop_evt.set()
            mirror_task.cancel()
            hb_task.cancel()
            if not (isinstance(res_ao, dict) and res_ao.get("status") == "already_running"):
                await publish_live_ingestion_state("ao", None)
            await release_ingestion_lock(lock_domain, owner=lock_owner)

    if domain == "awards":
        if job_id:
            await update_job_state(job_id, status="in_progress", progress=15, message=f"Reprise Attributions {batch_id}...")
        stop_aw = asyncio.Event()
        hb_task = asyncio.create_task(_lock_heartbeat(stop_aw, "awards:bdc", lock_owner, ttl_seconds=3600))
        try:
            aw_params = dict(cp.get("params") or {})
            aw_snap, _aw_resume_cb = _make_awards_resume_callback(
                batch_id,
                max_pages=int(aw_params.get("max_pages") or row.pages_requested or cp.get("total_items") or 50),
                start_page=int(row.pages_completed or cp.get("last_completed_page") or 0),
                ingested=int(row.tenders_ingested or 0),
                progress_pct=int(row.progress_pct or 10),
            )
            await publish_live_ingestion_state("awards", aw_snap, ttl_seconds=120)
            res_aw = await AwardsIngestionPipeline().run(
                triggered_by=triggered_by,
                resume_batch_id=batch_id,
                progress_callback=_aw_resume_cb,
            )
            if job_id:
                await update_job_state(
                    job_id,
                    status="complete",
                    progress=100,
                    message=f"Reprise {batch_id} terminée ({res_aw.get('awards_ingested', 0)} attr.)",
                    result=res_aw,
                )
            return res_aw
        except Exception as e_aw_res:
            if job_id:
                await update_job_state(job_id, status="failed", progress=100, error=str(e_aw_res)[:300], message=f"Erreur reprise {batch_id}")
            raise
        finally:
            stop_aw.set()
            hb_task.cancel()
            await publish_live_ingestion_state("awards", None)
            await release_ingestion_lock("awards:bdc", owner=lock_owner)

    # Default: BDC domain
    stop_evt = asyncio.Event()
    mode = cp.get("mode", "active_sync")
    if mode == "incremental":
        params = dict(cp.get("params") or {})
        batch_coro = batch_manager.execute_batch(
            pages=int(params.get("pages") or 5),
            trigger_type=str(params.get("trigger_type") or "manual"),
            user_name=triggered_by,
            send_emails=bool(params.get("send_emails", False)),
            resume_batch_id=batch_id,
        )
    else:
        batch_coro = batch_manager.execute_active_sync_batch(
            user_name=triggered_by,
            resume_batch_id=batch_id,
        )
    batch_task = asyncio.create_task(batch_coro)
    mirror_task = asyncio.create_task(_mirror_bdc_progress(stop_evt, batch_manager, target_task=batch_task))
    hb_task = asyncio.create_task(_lock_heartbeat(stop_evt, "bdc", lock_owner, ttl_seconds=3600))
    try:
        if job_id:
            await update_job_state(job_id, status="in_progress", progress=15, message=f"Reprise BDC {batch_id}...")
        batch = await batch_task
        await _post_ingestion_sync_and_cache(None)
        res = {
            "batch_id": str(getattr(batch, "batch_id", batch_id)),
            "status": getattr(batch, "status", "completed"),
            "tenders_ingested": getattr(batch, "tenders_ingested", 0),
        }
        if job_id:
            await update_job_state(job_id, status="complete", progress=100, message=f"Reprise {batch_id} terminée", result=res)
        return res
    except asyncio.CancelledError:
        res = {
            "batch_id": str(getattr(getattr(batch_manager, "active_batch", None), "batch_id", batch_id)),
            "status": "aborted",
            "tenders_ingested": int(getattr(getattr(batch_manager, "active_batch", None), "tenders_ingested", 0) or 0),
        }
        if job_id:
            await update_job_state(job_id, status="aborted", progress=100, message=f"Reprise {batch_id} arrêtée", result=res)
        return res
    finally:
        stop_evt.set()
        if not batch_task.done():
            batch_task.cancel()
        mirror_task.cancel()
        hb_task.cancel()
        await publish_live_ingestion_state("bdc", None)
        await release_ingestion_lock("bdc", owner=lock_owner)


async def crawl_worker_on_startup(ctx: Dict[str, Any]) -> None:
    """
    Runs immediately when CrawlWorker starts after a container build/restart:
    1. Recovers any orphaned in_progress or shutdown-paused batches (`on_boot=True`).
    2. Re-enqueues any checkpointed auto_resume=True batches so active syncs continue automatically.
    """
    try:
        from src.database.session import async_session_factory
        from src.ingestion.coordinator import IngestionCoordinator

        async with async_session_factory() as sess:
            rec = await IngestionCoordinator.recover_stale_batches(sess, stale_minutes=0, on_boot=True)
            await sess.commit()
            auto_ids = list(rec.get("auto_resume_batch_ids") or [])
            if rec.get("batches_recovered") or auto_ids:
                logger.info(
                    f"[CrawlWorker Boot] Recovered {rec['batches_recovered']} orphaned batch(es); "
                    f"auto_resume_queue={auto_ids}"
                )
            for bid in auto_ids:
                await enqueue_job(
                    "task_resume_batch",
                    batch_id=bid,
                    triggered_by="Auto-Resume (Post-Déploiement)",
                    queue_name=QUEUE_CRAWL,
                    _defer_by=timedelta(seconds=4),
                )
            # Check if Award.sector_version is stale after YAML/code deploy; enqueue background catch-up once.
            from sqlalchemy import and_, func, or_, select
            from src.engine.competitor_radar import sector_catalog_version
            from src.models.tender import Award

            cur_ver = sector_catalog_version()
            stale_probe = (
                await sess.execute(
                    select(Award.id)
                    .where(
                        and_(
                            func.coalesce(Award.sector_source, "") != "manual",
                            or_(
                                Award.sector_slug.is_(None),
                                Award.sector_version.is_(None),
                                Award.sector_version != cur_ver,
                            ),
                        )
                    )
                    .limit(1)
                )
            ).first()
            if stale_probe is not None:
                logger.info(f"[CrawlWorker Boot] Stale Award sector catalog detected (!= {cur_ver}); scheduling background sector catch-up.")
                await enqueue_job(
                    "task_sync_sector_catalog",
                    force=False,
                    queue_name=QUEUE_CRAWL,
                    _defer_by=timedelta(seconds=6),
                )
        await _schedule_boot_prewarm_once(delay_seconds=8)
    except Exception as e_boot:
        logger.debug(f"[CrawlWorker Boot] Startup recovery deferred: {e_boot}")


async def _schedule_boot_prewarm_once(delay_seconds: int = 8) -> bool:
    """Enqueues startup platform cache prewarm once across crawl/fast worker boots via short Redis NX lock."""
    from datetime import timedelta
    from src.core.redis_bus import QUEUE_FAST, enqueue_job, get_redis_client

    r = await get_redis_client()
    if r is not None:
        try:
            acquired = await r.set("bergag:lock:boot_prewarm", "1", nx=True, ex=120)
            if not acquired:
                return False
        except Exception:
            pass
        finally:
            await r.aclose()

    await enqueue_job(
        "task_prewarm_platform_caches",
        scope="all",
        recompute_niche_stats=False,
        split_secondary=True,
        queue_name=QUEUE_FAST,
        _defer_by=timedelta(seconds=delay_seconds),
    )
    return True


async def fast_worker_on_startup(ctx: Dict[str, Any]) -> None:
    """Ensures fast-worker deploys also trigger Radar/Feed Redis prewarming cleanly."""
    try:
        await _schedule_boot_prewarm_once(delay_seconds=5)
    except Exception as e_boot:
        logger.debug(f"[FastWorker Boot] Startup prewarm deferred: {e_boot}")


async def crawl_worker_on_shutdown(ctx: Dict[str, Any]) -> None:
    """
    Runs on graceful SIGTERM / deploy shutdown: marks active in_progress batches
    as paused with `crawl_stop_reason='server_restart'` & `auto_resume=True` and releases locks.
    """
    try:
        from datetime import datetime, timezone
        from sqlalchemy import select
        from src.database.session import async_session_factory
        from src.engine.batch_manager import batch_manager
        from src.ingestion.ao.pipeline import ao_ingestion_manager
        from src.models.batch import IngestionBatch

        try:
            from src.core.redis_bus import request_batch_control
            batch_manager._pause_requested = True
            ao_ingestion_manager.request_pause()
            await request_batch_control("awards", batch_id="", mode="pause", requested_by="worker_shutdown")
        except Exception:
            pass

        now_utc = datetime.now(timezone.utc)
        async with async_session_factory() as sess:
            rows = list(
                (await sess.execute(select(IngestionBatch).where(IngestionBatch.status == "in_progress")))
                .scalars()
                .all()
            )
            for b in rows:
                cp_data = getattr(b, "checkpoint_data", None)
                b_dom = str(getattr(b, "domain", "") or "")
                is_full_aw = bool((cp_data or {}).get("params", {}).get("full_backfill")) if isinstance(cp_data, dict) else False
                if cp_data and (b_dom != "awards" or is_full_aw):
                    b.status = "paused"
                    b.resume_eligible = True
                    b.auto_resume = True
                    b.current_step = "Pause automatique avant redémarrage (reprise auto au boot)..."
                else:
                    b.status = "interrupted"
                    b.resume_eligible = False
                    b.auto_resume = False
                    b.current_step = "Interrompu par redémarrage du worker."
                b.crawl_stop_reason = "server_restart"
                b.completed_at = now_utc
                b.current_phase = b.status
            if rows:
                await sess.commit()
        for dom in ("bdc", "bdc:active", "ao", "ao:active", "awards", "awards:bdc", "awards:ao", "dce:playwright"):
            await release_ingestion_lock(dom)
    except Exception as e_sd:
        logger.debug(f"[CrawlWorker Shutdown] Graceful pause skipped: {e_sd}")


async def task_run_dce_acquisition(
    ctx: Dict[str, Any],
    limit: int = 10,
    min_score: float = 65.0,
) -> Dict[str, Any]:
    """ARQ crawl-queue task for decoupled Playwright DCE acquisition (G8)."""
    from sqlalchemy import select
    from src.database.session import async_session_factory
    from src.ingestion.ao.dce_downloader import download_ao_dce_zip
    from src.models.tender import AoDetail, Tender

    job_id = str(ctx.get("job_id") or "")
    async with async_session_factory() as sess:
        rows = (
            await sess.execute(
                select(AoDetail.tender_id, AoDetail.dce_url)
                .join(Tender, Tender.portal_id == AoDetail.tender_id)
                .where(
                    Tender.status == "active",
                    AoDetail.dce_url.isnot(None),
                    AoDetail.dce_status.in_(["pending_auto", "none"]),
                )
                .order_by(Tender.deadline_at.asc())
                .limit(limit)
            )
        ).all()

    downloaded = 0
    manual = 0
    for pid, d_url in rows:
        res = await download_ao_dce_zip(int(pid), str(d_url), interactive_fallback=False)
        if res.status in ("downloaded", "already_cached"):
            downloaded += 1
        elif res.status in ("blocked", "captcha", "missing_profile"):
            manual += 1
    out = {"processed": len(rows), "downloaded": downloaded, "manual_required": manual}
    if job_id:
        await update_job_state(job_id, status="complete", progress=100, message=f"DCE batch: {downloaded} téléchargés", result=out)
    return out


async def task_run_lifecycle_housekeeping(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Runs E7 status hygiene, orphan Award linker, and 30-day RawIngestionLog pruning."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import delete
    from src.database.session import async_session_factory
    from src.ingestion.awards.pipeline import reconcile_orphan_awards
    from src.ingestion.coordinator import IngestionCoordinator
    from src.models.raw import RawIngestionLog

    async with async_session_factory() as sess:
        e7 = await IngestionCoordinator.apply_e7_lifecycle_transitions(sess, grace_hours=1.0)
        cutoff_raw = datetime.now(timezone.utc) - timedelta(days=30)
        res_prune = await sess.execute(delete(RawIngestionLog).where(RawIngestionLog.fetched_at < cutoff_raw))
        await sess.commit()
    orphans_linked = await reconcile_orphan_awards(limit=150)
    await enqueue_job("task_evaluate_notifications", queue_name=QUEUE_FAST, hours_lookback=24)
    return {
        **e7,
        "orphans_linked": orphans_linked,
        "raw_logs_pruned": int(res_prune.rowcount or 0),
    }


async def task_send_daily_digest(
    ctx: Dict[str, Any],
    tenant_id: Optional[str] = None,
    scheduled_only: bool = False,
) -> Dict[str, Any]:
    """ARQ fast-queue task for dispatching the daily/scheduled procurement digest per tenant."""
    from src.scheduler.jobs import run_daily_digest_job

    job_id = str(ctx.get("job_id") or "")
    if job_id:
        await update_job_state(job_id, status="in_progress", progress=30, message="Envoi du digest quotidien...", tenant_id=tenant_id)

    res = await run_daily_digest_job(tenant_id=tenant_id, scheduled_only=scheduled_only)
    if job_id:
        await update_job_state(job_id, status="complete", progress=100, message="Digest envoyé", result=res, tenant_id=tenant_id)
    return res


async def task_sync_ai_db(
    ctx: Dict[str, Any],
    profile_name: Optional[str] = None,
    limit: int = 2500,
    force_refresh: bool = False,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """ARQ fast-queue task for Diagnostic IA Base de Données scoped by tenant_id."""
    import time as _time
    from src.api.routes.feed import invalidate_feed_cache
    from src.core.tenant_context import get_current_tenant_id, use_tenant_context
    from src.database.session import async_session_factory
    from src.engine.ai_matching_agent import ai_matching_agent
    from src.profiles.loader import load_all_profiles

    eff_tid = str(tenant_id or get_current_tenant_id())
    job_id = str(ctx.get("job_id") or "")

    with use_tenant_context(eff_tid, role="admin"):
        req = (profile_name or "").strip()
        if not req or req.lower() in ("all", "tous", "all_sectors", "*"):
            profiles = [p.profile_id for p in load_all_profiles(tenant_id=eff_tid)]
        else:
            profiles = [req]
        if not profiles:
            profiles = ["software_data"]

        steps: List[Dict[str, Any]] = [
            {"id": "init", "label": "Préparation du diagnostic IA", "status": "done", "detail": f"{len(profiles)} profil(s)"},
            *[
                {"id": f"sync:{p}", "label": f"Diagnostic IA · {p}", "status": "pending", "detail": ""}
                for p in profiles
            ],
            {"id": "cache", "label": "Synchronisation des caches temps réel", "status": "pending", "detail": ""},
        ]

        async def _emit(status: str, progress: int, message: str, extra: Optional[Dict[str, Any]] = None, error: Optional[str] = None) -> None:
            if job_id:
                await update_job_state(
                    job_id,
                    status=status,
                    progress=progress,
                    message=message,
                    result={"profiles": profiles, "steps": steps, **(extra or {})},
                    error=error,
                    tenant_id=eff_tid,
                )

        try:
            total_p = max(1, len(profiles))
            agg_scanned = 0
            agg_created = 0
            agg_updated = 0

            await _emit("in_progress", 5, f"Démarrage Diagnostic IA ({total_p} profil(s))...")

            async with async_session_factory() as session:
                for idx, prof_id in enumerate(profiles, start=1):
                    step = steps[idx]
                    step["status"] = "in_progress"
                    t_start = _time.monotonic()
                    base_pct = 8 + int(((idx - 1) / total_p) * 82)
                    span_pct = max(5, int(82 / total_p))

                    async def _on_progress(done_cnt: int, total_cnt: int, created_cnt: int, updated_cnt: int, _step=step, _prof=prof_id, _bp=base_pct, _sp=span_pct) -> None:
                        frac = (done_cnt / max(1, total_cnt)) if total_cnt > 0 else 1.0
                        pct = min(92, _bp + int(frac * _sp))
                        _step["detail"] = f"{done_cnt}/{total_cnt} avis"
                        await _emit(
                            "in_progress",
                            pct,
                            f"Diagnostic IA ({_prof}) : {done_cnt}/{total_cnt} avis...",
                        )

                    await _emit("in_progress", base_pct, f"Analyse IA · {prof_id} [{idx}/{total_p}]...")
                    res = await ai_matching_agent.sync_avis_diagnoses_to_db(
                        session=session,
                        profile_name=prof_id,
                        limit=limit,
                        force_refresh=force_refresh,
                        progress_callback=_on_progress,
                        tenant_id=eff_tid,
                    )
                    agg_scanned = max(agg_scanned, int(res.get("total_scanned", 0)))
                    agg_created += int(res.get("matches_created", 0))
                    agg_updated += int(res.get("matches_updated", 0))
                    step["status"] = "done"
                    step["detail"] = f"{res.get('total_scanned', 0)} avis · {_time.monotonic() - t_start:.1f}s"

            steps[-1]["status"] = "in_progress"
            await _emit("in_progress", 95, "Invalidation & synchronisation des caches...")
            invalidate_feed_cache(None if len(profiles) > 1 else profiles[0], prewarm=False, tenant_id=eff_tid)
            await bump_feed_cache_epoch(None if len(profiles) > 1 else profiles[0], tenant_id=eff_tid)
            steps[-1]["status"] = "done"
            steps[-1]["detail"] = "OK"

            summary = {
                "total_scanned": agg_scanned,
                "matches_created": agg_created,
                "matches_updated": agg_updated,
            }
            await _emit(
                "complete",
                100,
                f"Diagnostic IA terminé : {agg_scanned} avis · {agg_created} créés, {agg_updated} mis à jour",
                extra=summary,
            )
            return summary
        except Exception as exc:
            for st in steps:
                if st["status"] == "in_progress":
                    st["status"] = "failed"
                    st["detail"] = str(exc)[:120]
            await _emit("failed", 100, f"Échec Diagnostic IA : {exc}", error=str(exc))
            raise


async def task_evaluate_notifications(
    ctx: Dict[str, Any],
    hours_lookback: int = 24,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluates tracked dossier lifecycle outcomes + new multi-sector matches strictly per tenant."""
    from src.database.session import system_db_session, tenant_db_session
    from src.engine.notification_watcher import (
        evaluate_new_matches_for_users,
        watch_tracked_dossiers,
    )

    sess_cm = tenant_db_session(tenant_id) if tenant_id else system_db_session()
    async with sess_cm as session:
        dossier_res = await watch_tracked_dossiers(session, tenant_id=tenant_id)
        match_res = await evaluate_new_matches_for_users(session, hours_lookback=hours_lookback, tenant_id=tenant_id)

    # Best-effort external delivery flush (instant P0/P1 emails & webhooks)
    delivery_res: Dict[str, Any] = {}
    try:
        from src.services.alert_service import dispatch_pending_notification_deliveries

        flush_cm = tenant_db_session(tenant_id) if tenant_id else system_db_session()
        async with flush_cm as session:
            delivery_res = await dispatch_pending_notification_deliveries(session)
    except Exception as e:
        logger.debug(f"Pending notification delivery flush skipped: {e}")

    try:
        from src.core.redis_bus import release_job_dedupe
        await release_job_dedupe("notif_eval", tenant_id=tenant_id)
    except Exception:
        pass
    return {
        "dossiers": dossier_res,
        "matches": match_res,
        "deliveries": delivery_res,
    }


async def task_check_deadline_countdowns(ctx: Dict[str, Any], tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """Checks pre-bid dossiers approaching submission deadlines (J-3, J-1, H-6) per tenant."""
    from src.database.session import system_db_session, tenant_db_session
    from src.engine.notification_watcher import check_deadline_countdowns

    sess_cm = tenant_db_session(tenant_id) if tenant_id else system_db_session()
    async with sess_cm as session:
        return await check_deadline_countdowns(session, tenant_id=tenant_id)


async def task_sync_ao_canonical_links(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Links duplicate AO result notices & superseded relaunch rounds to their canonical market row."""
    import uuid as _uuid
    from scripts.backfill_ao_canonical_links import run as _run_ao_canonical_backfill

    lock_owner = f"ao-canonical-sync:{_uuid.uuid4()}"
    if not await acquire_ingestion_lock("ao_canonical_sync", lock_owner, ttl_seconds=600):
        return {"skipped": True, "reason": "ao_canonical_sync lock held"}
    try:
        stats = await _run_ao_canonical_backfill(apply=True, batch_size=500)
        logger.info(
            f"[AoCanonicalSync] Completed: scanned={stats.get('scanned')} "
            f"updated={stats.get('updated')} linked={stats.get('linked')} roles={stats.get('roles')}"
        )
        return stats
    finally:
        await release_ingestion_lock("ao_canonical_sync", owner=lock_owner)


async def task_sync_sector_catalog(ctx: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
    """Re-enriches stale/unclassified non-manual Awards after a sector YAML deploy (distributed-locked)."""
    import uuid as _uuid
    from scripts.backfill_award_enrichment import backfill_sector_awards
    from src.core.redis_bus import invalidate_radar_caches
    from src.database.session import async_session_factory

    lock_owner = f"sector-sync:{_uuid.uuid4()}"
    if not await acquire_ingestion_lock("sector_sync", lock_owner, ttl_seconds=900):
        return {"skipped": True, "reason": "sector_sync lock held"}
    try:
        async with async_session_factory() as session:
            stats = await backfill_sector_awards(session, dry_run=False, force=force)
        if stats.get("processed", 0) > 0:
            await invalidate_radar_caches()
        logger.info(
            f"[SectorSync] Completed: version={stats.get('sector_version')} "
            f"processed={stats.get('processed')} accepted={stats.get('accepted')} unresolved={stats.get('unresolved')}"
        )
        return stats
    finally:
        await release_ingestion_lock("sector_sync", owner=lock_owner)


async def _refresh_mv_awards_global_stats(session: Any, *, force: bool = False, cooldown_s: int = 600) -> None:
    """Refreshes PostgreSQL materialized views (`mv_awards_global_stats`, `mv_entity_search_index`) with cooldown."""
    try:
        bind = session.get_bind() if hasattr(session, "get_bind") else None
        if bind is None or getattr(getattr(bind, "dialect", None), "name", "") != "postgresql":
            return
        if not force and cooldown_s > 0:
            from src.core.redis_bus import get_redis_client
            r = await get_redis_client()
            if r is not None:
                try:
                    claimed = await r.set("bergag:mv_refresh_cooldown", "1", nx=True, ex=int(cooldown_s))
                    if not claimed:
                        return
                except Exception:
                    pass
                finally:
                    await r.aclose()
        from sqlalchemy import text
        for mv_name in ("mv_awards_global_stats", "mv_entity_search_index"):
            try:
                await session.execute(text(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {mv_name}"))
            except Exception:
                await session.rollback()
                try:
                    await session.execute(text(f"REFRESH MATERIALIZED VIEW {mv_name}"))
                except Exception:
                    await session.rollback()
            else:
                await session.commit()
    except Exception:
        pass


async def _collect_priority_feed_targets(session: Any, explicit_profile: Optional[str] = None) -> List[Tuple[str, str]]:
    """Orders active users' default profiles (+ `special_ai_hybrid` & `all`) ahead of cold bulk targets."""
    if explicit_profile:
        return [(explicit_profile, "bdc"), (explicit_profile, "ao")]
    ordered_pids: List[str] = []
    seen: set[str] = set()
    try:
        from sqlalchemy import select
        from src.models.user import User as UserModel

        rows = (
            await session.execute(
                select(UserModel.default_profile).where(UserModel.default_profile.is_not(None)).distinct()
            )
        ).scalars().all()
        for raw_pid in rows:
            p = str(raw_pid or "").strip()
            if p and p not in seen:
                seen.add(p)
                ordered_pids.append(p)
    except Exception:
        pass
    for fallback_pid in ("special_ai_hybrid", "it_hardware", "all"):
        if fallback_pid not in seen:
            seen.add(fallback_pid)
            ordered_pids.append(fallback_pid)
    targets: List[Tuple[str, str]] = []
    for pid in ordered_pids[:6]:
        targets.append((pid, "bdc"))
    for pid in ordered_pids[:3]:
        targets.append((pid, "ao"))
    return targets


async def task_prewarm_platform_caches(
    ctx: Dict[str, Any],
    *,
    scope: str = "all",
    profile_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    recompute_niche_stats: bool = False,
    split_secondary: bool = False,
) -> Dict[str, Any]:
    """
    Unified background prewarmer prioritized for 1st-page-load speed:
    1) Telemetry (`market-pulse` + `awards_global_stats`)
    2) Priority Radar Opportunities + Core Analytics (before heavy dossiers/segmentation)
    3) Priority user Feed pools (with remaining profiles/dossiers/niche_stats split into a background secondary job when `split_secondary=True`).
    """
    from src.api.routes.analytics import get_market_pulse, prewarm_radar_analytics_caches
    from src.api.routes.feed import _all_prewarm_targets, prewarm_feed_caches
    from src.api.routes.radar_opportunities import prewarm_radar_opportunities_cache
    from src.core.redis_bus import QUEUE_FAST, enqueue_job, get_cached_json, get_radar_cache_epoch, set_cached_json
    from src.database.session import async_session_factory
    from src.engine.radar_opportunities import refresh_radar_niche_stats
    from src.ingestion.awards.auditor import AwardsAuditor
    from starlette.responses import Response as StarletteResponse

    norm_scope = (scope or "all").strip().lower()
    want_feed = norm_scope in ("all", "feed", "feed+radar_active_offers")
    want_opp = norm_scope in ("all", "radar", "feed+radar_active_offers")
    want_analytics = norm_scope in ("all", "radar")
    written_niche = 0
    warmed_opp = 0
    warmed_analytics = 0
    warmed_feed = 0

    try:
        # 1. Warm telemetry (`market-pulse` + `awards/stats`) immediately (< 50ms)
        try:
            async with async_session_factory() as session:
                if want_analytics and (recompute_niche_stats or not await get_cached_json("bergag:awards_global_stats")):
                    await _refresh_mv_awards_global_stats(session)
                await get_market_pulse(StarletteResponse(), session=session)
                stats_res = await AwardsAuditor(session).get_stats()
                radar_ep = await get_radar_cache_epoch()
                if isinstance(stats_res, dict):
                    await set_cached_json("bergag:awards_global_stats", stats_res, ttl_seconds=1800)
                    await set_cached_json(f"bergag:radar:e:{radar_ep}:awards_global_stats", stats_res, ttl_seconds=3600)
        except Exception as e_pulse:
            logger.debug(f"[PlatformPrewarm] Telemetry warm skipped: {e_pulse}")

        # 2. Warm primary Radar Opportunities + Core Analytics before bulk Feed pools
        if want_opp or want_analytics:
            async with async_session_factory() as session:
                if want_opp:
                    opp_sources = ("bdc",) if split_secondary else ("bdc", "ao")
                    opp_modes = ("overall", "rolling") if split_secondary else ("overall", "rolling", "year", "active")
                    opp_levels = ("segment",) if split_secondary else ("segment", "sector", "region")
                    warmed_opp = int(
                        await prewarm_radar_opportunities_cache(
                            session,
                            source_types=opp_sources,
                            levels=opp_levels,
                            window=12,
                            modes=opp_modes,
                            profile_ids=([profile_id] if profile_id and profile_id != "all" else None),
                        )
                    )
                if want_analytics:
                    warmed_analytics = int(
                        await prewarm_radar_analytics_caches(
                            session,
                            source_types=("bdc",) if split_secondary else ("bdc", "ao"),
                            prewarm_dossiers=not split_secondary,
                            prewarm_segmentation=not split_secondary,
                        )
                    )

        # 3. Warm priority Feed pools (active users' default profiles first; secondary profiles deferred if split)
        if want_feed:
            try:
                if split_secondary:
                    async with async_session_factory() as session:
                        targets = await _collect_priority_feed_targets(session, profile_id)
                else:
                    targets = _all_prewarm_targets(profile_id)
                await prewarm_feed_caches(targets, tenant_id=tenant_id)
                warmed_feed = len(targets)
            except Exception as e_feed:
                logger.debug(f"[PlatformPrewarm] Feed prewarm skipped: {e_feed}")

        if not split_secondary and recompute_niche_stats:
            from src.engine.radar_opportunities import refresh_radar_opp_award_facts
            try:
                async with async_session_factory() as facts_sess:
                    await refresh_radar_opp_award_facts(facts_sess, source_types=("bdc", "ao"), tenant_id=tenant_id)
            except Exception as e_facts:
                logger.warning(f"[PlatformPrewarm] radar_opp_award_facts refresh skipped: {e_facts}")
            async with async_session_factory() as session:
                written_niche = int(
                    await refresh_radar_niche_stats(
                        session,
                        source_types=("bdc", "ao"),
                        windows=(6, 12, 24),
                        levels=("segment", "sector", "category", "region"),
                    )
                )

        if split_secondary:
            await enqueue_job(
                "task_prewarm_secondary_caches",
                scope=norm_scope,
                profile_id=profile_id,
                tenant_id=tenant_id,
                recompute_niche_stats=recompute_niche_stats,
                queue_name=QUEUE_FAST,
                _defer_by=timedelta(seconds=2),
                _dedupe_key=f"prewarm_sec:{norm_scope}:{profile_id or 'all'}",
                _dedupe_ttl_s=300,
            )

        try:
            from src.core.redis_bus import release_job_dedupe
            await release_job_dedupe(f"prewarm:{norm_scope}:{profile_id or 'all'}", tenant_id=tenant_id)
        except Exception:
            pass
        return {
            "status": "ok",
            "scope": norm_scope,
            "niche_rows": written_niche,
            "warmed_feed": warmed_feed,
            "warmed_opp": warmed_opp,
            "warmed_analytics": warmed_analytics,
        }
    except Exception as exc:
        logger.warning(f"[PlatformPrewarm] Skipped/failed cleanly: {exc}")
        return {"status": "error", "error": str(exc)}


async def task_prewarm_secondary_caches(
    ctx: Dict[str, Any],
    *,
    scope: str = "all",
    profile_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    recompute_niche_stats: bool = False,
) -> Dict[str, Any]:
    """Background Phase-2 prewarmer for secondary feed profiles, year/active Radar modes, AO analytics, dossiers & niche stats."""
    from src.api.routes.analytics import prewarm_radar_analytics_caches
    from src.api.routes.feed import _all_prewarm_targets, prewarm_feed_caches
    from src.api.routes.radar_opportunities import prewarm_radar_opportunities_cache
    from src.database.session import async_session_factory
    from src.engine.radar_opportunities import refresh_radar_niche_stats

    norm_scope = (scope or "all").strip().lower()
    want_feed = norm_scope in ("all", "feed", "feed+radar_active_offers")
    want_opp = norm_scope in ("all", "radar", "feed+radar_active_offers")
    want_analytics = norm_scope in ("all", "radar")
    written_niche = 0
    warmed_opp = 0
    warmed_analytics = 0
    warmed_feed = 0

    try:
        need_niche_recompute = bool(recompute_niche_stats)
        if not need_niche_recompute:
            try:
                from sqlalchemy import select as _sel
                from src.models.radar import RadarNicheStat

                async with async_session_factory() as probe_sess:
                    has_stat = (await probe_sess.execute(_sel(RadarNicheStat.id).limit(1))).first()
                    if has_stat is None:
                        need_niche_recompute = True
            except Exception:
                pass

        if need_niche_recompute:
            from src.engine.radar_opportunities import refresh_radar_opp_award_facts
            try:
                async with async_session_factory() as facts_sess:
                    await refresh_radar_opp_award_facts(facts_sess, source_types=("bdc", "ao"), tenant_id=tenant_id)
            except Exception as e_facts:
                logger.warning(f"[SecondaryPrewarm] radar_opp_award_facts refresh skipped: {e_facts}")
            async with async_session_factory() as session:
                written_niche = int(
                    await refresh_radar_niche_stats(
                        session,
                        source_types=("bdc", "ao"),
                        windows=(6, 12, 24),
                        levels=("segment", "sector", "category", "region"),
                    )
                )

        if want_opp or want_analytics:
            async with async_session_factory() as session:
                if want_opp:
                    warmed_opp = int(
                        await prewarm_radar_opportunities_cache(
                            session,
                            source_types=("bdc", "ao"),
                            levels=("segment", "sector", "region"),
                            window=12,
                            modes=("rolling", "overall", "year", "active"),
                            profile_ids=([profile_id] if profile_id and profile_id != "all" else None),
                        )
                    )
                if want_analytics:
                    warmed_analytics = int(
                        await prewarm_radar_analytics_caches(
                            session,
                            source_types=("bdc", "ao"),
                            prewarm_dossiers=True,
                            prewarm_segmentation=True,
                        )
                    )

        if want_feed:
            targets = _all_prewarm_targets(profile_id)
            await prewarm_feed_caches(targets, tenant_id=tenant_id)
            warmed_feed = len(targets)

        return {
            "status": "ok",
            "niche_rows": written_niche,
            "warmed_feed": warmed_feed,
            "warmed_opp": warmed_opp,
            "warmed_analytics": warmed_analytics,
        }
    except Exception as exc:
        logger.warning(f"[SecondaryPrewarm] Skipped/failed cleanly: {exc}")
        return {"status": "error", "error": str(exc)}


async def trigger_background_cache_refresh(
    reason: str,
    *,
    profile_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    refresh_radar: bool = True,
    refresh_feed: bool = True,
    recompute_niche_stats: bool = False,
    sync_profiles_db: bool = False,
    debounce_seconds: int = 25,
) -> Dict[str, Any]:
    """
    Central debounced dispatcher enqueueing background score sync & Redis prewarm without blocking HTTP handlers.
    """
    import os
    import uuid as _uuid

    if refresh_feed and refresh_radar:
        scope = "all"
    elif refresh_feed:
        scope = "feed"
    else:
        scope = "radar"

    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("BERGAG_ALLOW_TEST_PREWARM_ENQUEUE"):
        return {
            "scheduled": False,
            "reason": reason,
            "scope": scope,
            "profile_id": profile_id,
            "sync_profiles_db": sync_profiles_db,
        }

    owner = f"prewarm:{reason}:{_uuid.uuid4().hex[:8]}"
    lock_key = f"cache_prewarm:{scope}:{profile_id or 'all'}"
    if debounce_seconds > 0:
        acquired = await acquire_ingestion_lock(lock_key, owner, ttl_seconds=int(debounce_seconds))
        if not acquired:
            return {"scheduled": False, "debounced": True, "reason": reason, "scope": scope}

    sync_job = None
    if sync_profiles_db:
        sync_job = await enqueue_job(
            "task_sync_all_profiles",
            profile_name=profile_id,
            limit=2500,
            force_refresh=True,
            tenant_id=tenant_id,
            queue_name=QUEUE_FAST,
            _defer_by=timedelta(seconds=2),
            _dedupe_key=f"sync_profiles:{profile_id or 'all'}",
            _dedupe_ttl_s=300,
        )

    prewarm_job = await enqueue_job(
        "task_prewarm_platform_caches",
        scope=scope,
        profile_id=profile_id,
        tenant_id=tenant_id,
        recompute_niche_stats=recompute_niche_stats,
        split_secondary=True,
        queue_name=QUEUE_FAST,
        _defer_by=timedelta(seconds=3 if sync_profiles_db else 1),
        _dedupe_key=f"prewarm:{scope}:{profile_id or 'all'}",
        _dedupe_ttl_s=300,
    )
    return {
        "scheduled": True,
        "reason": reason,
        "scope": scope,
        "sync_job_id": (sync_job or {}).get("job_id"),
        "prewarm_job_id": (prewarm_job or {}).get("job_id"),
    }


async def task_refresh_radar_niche_stats(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Recomputes SQL precomputation table `radar_niche_stats` and prewarms Radar caches."""
    res = await task_prewarm_platform_caches(
        ctx,
        scope="radar",
        recompute_niche_stats=True,
    )
    return {
        "status": res.get("status", "ok"),
        "written": int(res.get("niche_rows") or 0),
        "warmed": int(res.get("warmed_opp") or 0) + int(res.get("warmed_analytics") or 0),
    }


async def task_build_radar_opportunities_snapshot(
    ctx: Dict[str, Any],
    *,
    tenant_id: str,
    is_platform_admin: bool = False,
    resolved_pid: str = "all",
    source_type: str = "bdc",
    mode: str = "rolling",
    year: Optional[int] = None,
    window: int = 12,
    level: str = "segment",
    scope: str = "profile",
    margin_pct: Optional[float] = None,
    hours_per_bid: Optional[float] = None,
    hourly_cost_mad: Optional[float] = None,
    cache_key: str,
    last_good_key: str,
    radar_epoch: str,
    ignored_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Rebuilds one `/api/radar/opportunities` cache entry inside `worker-fast` (off `mp_web`)."""
    from src.api.routes.radar_opportunities import compute_and_store_radar_opportunities_snapshot
    from src.core.redis_bus import get_redis_client
    from src.database.session import tenant_db_session

    lock_key = f"{cache_key}:arq_rebuild_lock"
    try:
        async with tenant_db_session(tenant_id, is_platform_admin=bool(is_platform_admin)) as bg_sess:
            res = await compute_and_store_radar_opportunities_snapshot(
                bg_sess,
                tenant_id=tenant_id,
                resolved_pid=resolved_pid,
                source_type=source_type,
                mode=mode,
                year=year,
                window=window,
                level=level,
                scope=scope,
                margin_pct=margin_pct,
                hours_per_bid=hours_per_bid,
                hourly_cost_mad=hourly_cost_mad,
                cache_key=cache_key,
                last_good_key=last_good_key,
                radar_epoch=radar_epoch,
                ignored_ids=list(ignored_ids or []),
                use_cache=True,
                timeout_s=180.0,
            )
            return {"status": "ok", "niches": len(res.get("niches") or []), "cache_key": cache_key[:80]}
    except Exception as exc:
        logger.warning(
            "[task_build_radar_opportunities_snapshot] failed key=%s err=%s:%s",
            cache_key[:60],
            exc.__class__.__name__,
            str(exc)[:200],
        )
        return {"status": "error", "error": f"{exc.__class__.__name__}: {str(exc)[:180]}"}
    finally:
        try:
            r = await get_redis_client()
            if r is not None:
                try:
                    await r.delete(lock_key)
                finally:
                    await r.aclose()
        except Exception:
            pass


async def task_evaluate_document_readiness(
    ctx,
    tenant_id: str | None = None,
    force_weekly: bool = False,
    send_emails: bool = True,
):
    """Scheduled daily check across tenants for J-60/J-30/J-15/J-7/J-1/EXPIRED reminders & weekly digest.

    Uses a per-tenant savepoint (`begin_nested`) so a failure on one tenant never triggers
    `PendingRollbackError` or blocks other tenants.
    """
    import uuid
    from sqlalchemy import select
    from src.config.settings import settings
    from src.database.session import async_session_factory
    from src.engine.compliance.notification_service import evaluate_tenant_document_notifications
    from src.models.tenant import Tenant

    summary = {
        "tenants_checked": 0,
        "tenants_failed": 0,
        "critical_items": 0,
        "urgent_items": 0,
        "reminders_created": 0,
        "expiry_emails_sent": 0,
        "weekly_digests_sent": 0,
        "skipped_invalid_emails": [],
    }
    async with async_session_factory() as session:
        stmt = select(Tenant).where(Tenant.is_active.is_(True))
        if tenant_id:
            stmt = stmt.where(Tenant.id == uuid.UUID(str(tenant_id)))
        tenants = (await session.execute(stmt)).scalars().all()

        for t in tenants:
            try:
                async with session.begin_nested():
                    res = await evaluate_tenant_document_notifications(
                        session,
                        t,
                        send_emails=bool(send_emails and settings.alert_enable_email),
                        force_weekly=force_weekly,
                    )
                summary["tenants_checked"] += 1
                summary["critical_items"] += int(res.get("critical_items") or 0)
                summary["urgent_items"] += int(res.get("urgent_items") or 0)
                summary["reminders_created"] += int(res.get("reminders_created") or 0)
                summary["expiry_emails_sent"] += int(res.get("expiry_emails_sent") or 0)
                if res.get("weekly_digest_sent"):
                    summary["weekly_digests_sent"] += 1
                summary["skipped_invalid_emails"].extend(res.get("emails_skipped_invalid") or [])
            except Exception as exc:
                summary["tenants_failed"] += 1
                logger.warning(f"task_evaluate_document_readiness failed for tenant {t.id}: {exc}")
        await session.commit()
    return summary


async def task_dispatch_due_reminders(ctx, send_emails: bool = True):
    """Scheduled every 15 minutes: reschedules prorogated reminders and dispatches due `dossier_reminders`."""
    from src.config.settings import settings
    from src.database.session import async_session_factory
    from src.engine.compliance.reminder_dispatcher import dispatch_due_dossier_reminders

    async with async_session_factory() as session:
        res = await dispatch_due_dossier_reminders(
            session,
            send_emails=bool(send_emails and settings.alert_enable_email),
        )
        await session.commit()
    return res


EMBEDDINGS_SYNC_LOCK_KEY = "bergag:lock:embeddings_sync"


async def task_sync_embeddings(
    ctx: Dict[str, Any],
    max_tenders: int = 256,
    max_awards: int = 256,
    batch_size: int = 64,
    award_min_published_at: Optional[str] = "2025-01-01",
    award_priced_only: bool = True,
) -> Dict[str, Any]:
    """Scheduled every 10 min on mp_worker_fast: keeps pgvector embeddings fresh with Redis NX lock."""
    import uuid as _uuid
    from src.core.redis_bus import get_redis_client
    from src.database.session import async_session_factory
    from src.engine.embeddings import embed_missing_offers_incremental

    lock_token = str(ctx.get("job_id") or f"emb-{_uuid.uuid4().hex[:8]}")
    r = await get_redis_client()
    if r is not None:
        try:
            acquired = bool(await r.set(EMBEDDINGS_SYNC_LOCK_KEY, lock_token, nx=True, ex=540))
            if not acquired:
                return {"tenders": 0, "awards": 0, "skipped": "lock_busy"}
        except Exception:
            pass
    try:
        return await embed_missing_offers_incremental(
            async_session_factory,
            max_tenders=max_tenders,
            max_awards=max_awards,
            batch_size=batch_size,
            award_min_published_at=award_min_published_at,
            award_priced_only=award_priced_only,
        )
    finally:
        if r is not None:
            try:
                cur = await r.get(EMBEDDINGS_SYNC_LOCK_KEY)
                cur_s = cur.decode() if isinstance(cur, (bytes, bytearray)) else str(cur or "")
                if cur_s == lock_token:
                    await r.delete(EMBEDDINGS_SYNC_LOCK_KEY)
            except Exception:
                pass
            try:
                await r.aclose()
            except Exception:
                pass


async def task_run_ai_auto_server(
    ctx: Dict[str, Any],
    run_id: str,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Phase 2 server-owned resumable AO/BDC analysis task executed on QUEUE_FAST."""
    from src.engine.v3.server_run import execute_server_ai_run

    return await execute_server_ai_run(str(run_id), tenant_id_str=str(tenant_id) if tenant_id else None)
