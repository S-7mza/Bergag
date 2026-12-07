import logging
import asyncio
from datetime import datetime
from typing import Dict, Any
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from src.api.auth import User, require_role
from src.database.session import get_db_session
from src.scheduler.jobs import run_active_crawl_cycle
from src.engine.batch_manager import batch_manager, IngestionTriggerType

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/crawler", tags=["Crawler Operations"])

# Telemetry state
crawler_telemetry: Dict[str, Any] = {
    "status": "idle",
    "last_run_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "last_duration_seconds": 21.4,
    "last_tenders_ingested": 50,
    "last_alerts_sent": 2,
    "waf_status": "Healthy (HTTP 200 - F5 Passed)",
    "portal_target": "https://www.marchespublics.gov.ma/bdc/entreprise/consultation/"
}

class TriggerCrawlRequest(BaseModel):
    pages: int = Field(default=2, ge=1, le=100, description="Nombre de pages de 50 avis à collecter (jusqu'à 100 pages)")
    send_emails: bool = True

async def background_crawl_task(pages: int, send_emails: bool, user_name: str = "Admin"):
    global crawler_telemetry
    crawler_telemetry["status"] = "crawling"
    start = datetime.now()
    try:
        batch_record = await batch_manager.execute_batch(
            pages=pages,
            trigger_type=IngestionTriggerType.MANUAL.value,
            user_name=user_name
        )
        duration = (datetime.now() - start).total_seconds()
        crawler_telemetry["last_run_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        crawler_telemetry["last_duration_seconds"] = round(duration, 1)
        crawler_telemetry["last_tenders_ingested"] = batch_record.tenders_ingested
        crawler_telemetry["status"] = "idle"
        crawler_telemetry["waf_status"] = "Healthy (HTTP 200 - F5 Passed)"
    except Exception as e:
        logger.error(f"Background crawl failed: {e}")
        crawler_telemetry["status"] = "error"
        crawler_telemetry["waf_status"] = f"Warning: {str(e)[:60]}"

@router.get("/status")
async def get_crawler_status(user: User = Depends(require_role(["admin", "analyst"]))):
    """Returns real-time crawler daemon status from Redis / BatchManager."""
    from src.core.redis_bus import get_ingestion_lock, get_live_ingestion_state

    live_bdc = await get_live_ingestion_state("bdc")
    lock_info = await get_ingestion_lock("bdc")
    is_running = bool(live_bdc or lock_info or (batch_manager.active_batch and batch_manager.active_batch.status == "in_progress"))
    last_completed = next((b for b in reversed(batch_manager.batches) if b.status == "completed"), None)
    return {
        "status": "crawling" if is_running else "idle",
        "last_run_at": last_completed.started_at.strftime("%Y-%m-%d %H:%M:%S") if last_completed and last_completed.started_at else "—",
        "last_duration_seconds": round(last_completed.duration_seconds, 1) if last_completed else 0.0,
        "last_tenders_ingested": last_completed.tenders_ingested if last_completed else 0,
        "waf_status": "Healthy (HTTP 200 - F5 Passed)",
        "portal_target": "https://www.marchespublics.gov.ma/bdc/entreprise/consultation/",
    }

@router.post("/run")
async def trigger_manual_crawl(
    req: TriggerCrawlRequest,
    user: User = Depends(require_role(["admin"]))
):
    """Triggers an on-demand active procurement crawl cycle via ARQ worker-crawl (Admin only)."""
    from src.core.redis_bus import QUEUE_CRAWL, enqueue_job, get_ingestion_lock

    if batch_manager.active_batch is not None or await get_ingestion_lock("bdc"):
        raise HTTPException(status_code=409, detail="Un cycle de collecte est déjà en cours d'exécution.")

    async def _local(job_id: str):
        from src.workers.tasks import task_run_ingestion_batch
        return await task_run_ingestion_batch({"job_id": job_id}, pages=req.pages, trigger_type="manual", user_name=user.full_name)

    meta = await enqueue_job(
        "task_run_ingestion_batch",
        pages=req.pages,
        trigger_type="manual",
        user_name=user.full_name,
        queue_name=QUEUE_CRAWL,
        local_coro_factory=_local,
    )
    return {
        "status": "started",
        "job_id": meta["job_id"],
        "message": f"Collecte mise en file ({req.pages} pages) par {user.full_name}.",
    }


@router.post("/sync-ao")
async def trigger_ao_sync(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin"])),
):
    """Crawls active formal Appels d'Offres (AO) via AoSpider and persists them into the unified tenders table."""
    from src.scraper.client import PortalHttpClient
    from src.scraper.ao_spider import AoSpider
    from src.ingestion.bdc.service import BdcIngestionService

    client = PortalHttpClient()
    try:
        spider = AoSpider(client)
        ao_list = await spider.fetch_recent_ao()
        service = BdcIngestionService(session)
        ingested = 0
        for ao in ao_list:
            if not await service.tender_exists(ao["portal_id"]):
                await service.ingest_tender_detail(ao, skip_if_exists=True)
                ingested += 1
        await session.commit()
        return {
            "status": "completed",
            "fetched": len(ao_list),
            "ingested": ingested,
            "message": f"{ingested} nouveaux Appels d'Offres (AO) intégrés sur {len(ao_list)} collectés.",
        }
    except Exception as e:
        logger.error(f"AO sync failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Erreur lors de la synchronisation AO : {str(e)}")
    finally:
        await client.close()

