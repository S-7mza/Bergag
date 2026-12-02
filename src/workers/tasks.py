import logging
from typing import Any, Dict, List, Optional

from src.core.redis_bus import bump_feed_cache_epoch, update_job_state

logger = logging.getLogger("BergagWorkers")


async def task_sync_all_profiles(
    ctx: Dict[str, Any],
    profile_name: Optional[str] = None,
    limit: int = 2500,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """
    Syncs DB ProfileMatch + AI diagnosis across ALL active sector profiles (or one target profile).
    Eliminates the legacy single-'software_data' hardcode so Bascule Mondial, BTP, etc. stay fresh.
    """
    from src.database.session import async_session_factory
    from src.engine.ai_matching_agent import ai_matching_agent
    from src.profiles.loader import load_all_profiles

    job_id = str(ctx.get("job_id") or "")
    if job_id:
        await update_job_state(job_id, status="in_progress", progress=10, message="Chargement des profils actifs...")

    if profile_name and profile_name != "all":
        profile_ids = [profile_name]
    else:
        profile_ids = [p.profile_id for p in load_all_profiles() if getattr(p, "profile_id", None)]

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
                logger.warning(f"Profile sync failed for {pid}: {e}")
                reports[pid] = {"error": str(e)}
            if job_id:
                pct = 15 + int((idx / total) * 75)
                await update_job_state(job_id, progress=pct, message=f"Synchronisation profil {pid} ({idx}/{total})")

    await bump_feed_cache_epoch(profile_name)
    if job_id:
        await update_job_state(job_id, status="complete", progress=100, message="Synchronisation terminée", result=reports)
    return {"profiles_synced": len(reports), "reports": reports}


async def task_recalculate_scores(
    ctx: Dict[str, Any],
    profile_name: Optional[str] = None,
    source_type: str = "all",
) -> Dict[str, Any]:
    """
    ARQ task for /api/recalculate-scores:
    1. Clears cached scores & AI diagnoses.
    2. Prewarms scored feed pools off the web event loop.
    3. Bumps Redis epoch so all Gunicorn workers reload fresh scores.
    """
    from src.api.routes.feed import _all_prewarm_targets, invalidate_feed_cache, prewarm_feed_caches
    from src.engine.ai_matching_agent import ai_matching_agent
    from src.engine.scoring_cascade import ScoringCascadeEngine

    job_id = str(ctx.get("job_id") or "")
    if job_id:
        await update_job_state(job_id, status="in_progress", progress=10, message="Invalidation du cache...")

    _STAGE23_CACHE = getattr(ScoringCascadeEngine, "_STAGE23_CACHE", {})
    if isinstance(_STAGE23_CACHE, dict):
        _STAGE23_CACHE.clear()

    if not profile_name or profile_name in ("all", "special_ai_hybrid", "software_data"):
        ai_matching_agent.invalidate_diagnosis(profile_id=profile_name)
    invalidate_feed_cache(profile_name, prewarm=False)

    targets = _all_prewarm_targets(profile_name)
    if source_type in ("bdc", "ao"):
        targets = [(p, s) for p, s in targets if s == source_type]

    if job_id:
        await update_job_state(job_id, progress=35, message=f"Recalcul de {len(targets)} flux...")

    await prewarm_feed_caches(targets)
    await bump_feed_cache_epoch(profile_name)

    res = {"recalculated": [f"{p}:{s}" for p, s in targets], "count": len(targets)}
    if job_id:
        await update_job_state(job_id, status="complete", progress=100, message="Recalcul terminé", result=res)
    return res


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


async def task_run_ingestion_batch(
    ctx: Dict[str, Any],
    pages: int = 5,
    trigger_type: str = "scheduled",
    user_name: str = "Système (ARQ)",
) -> Dict[str, Any]:
    """ARQ crawl-queue task to execute a full BDC/AO ingestion batch and trigger multi-profile sync."""
    from src.engine.batch_manager import batch_manager

    job_id = str(ctx.get("job_id") or "")
    if job_id:
        await update_job_state(job_id, status="in_progress", progress=15, message=f"Ingestion ({pages} pages)...")

    batch = await batch_manager.execute_batch(pages=pages, trigger_type=trigger_type, user_name=user_name)
    await bump_feed_cache_epoch(None)
    res = {"batch_id": str(getattr(batch, "id", "")), "status": getattr(batch, "status", "completed")}
    if job_id:
        await update_job_state(job_id, status="complete", progress=100, message="Lot d'ingestion terminé", result=res)
    return res


async def task_send_daily_digest(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """ARQ fast-queue task for dispatching the daily procurement digest."""
    from src.scheduler.jobs import run_daily_digest_job

    job_id = str(ctx.get("job_id") or "")
    if job_id:
        await update_job_state(job_id, status="in_progress", progress=30, message="Envoi du digest quotidien...")

    await run_daily_digest_job()
    res = {"sent": True}
    if job_id:
        await update_job_state(job_id, status="complete", progress=100, message="Digest envoyé", result=res)
    return res
