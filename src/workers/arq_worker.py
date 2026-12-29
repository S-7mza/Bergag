from arq import cron
from arq.connections import RedisSettings

from src.config.settings import settings
from src.core.redis_bus import QUEUE_AI, QUEUE_CRAWL, QUEUE_FAST
from src.workers.tasks import (
    crawl_worker_on_shutdown,
    crawl_worker_on_startup,
    fast_worker_on_startup,
    task_attachment_fetch_and_extract,
    task_backfill_ao_awards,
    task_build_radar_opportunities_snapshot,
    task_check_deadline_countdowns,
    task_dispatch_due_reminders,
    task_evaluate_document_readiness,
    task_drain_retry_queue,
    task_evaluate_notifications,
    task_prewarm_platform_caches,
    task_prewarm_secondary_caches,
    task_recalculate_scores,
    task_refresh_radar_niche_stats,
    task_resume_batch,
    task_run_ao_sync,
    task_run_ai_auto_server,
    task_run_awards_sync,
    task_run_bdc_active_sync,
    task_run_bdc_historical,
    task_run_dce_acquisition,
    task_run_ingestion_batch,
    task_run_lifecycle_housekeeping,
    task_send_daily_digest,
    task_sync_ai_db,
    task_sync_all_profiles,
    task_sync_ao_canonical_links,
    task_sync_embeddings,
    task_sync_sector_catalog,
    task_warm_linked_documents,
)


class FastWorkerSettings:
    """Lightweight worker for scoring, DB match sync, feed prewarm, and email dispatch."""

    functions = [
        task_recalculate_scores,
        task_sync_ai_db,
        task_sync_all_profiles,
        task_sync_ao_canonical_links,
        task_send_daily_digest,
        task_evaluate_notifications,
        task_check_deadline_countdowns,
        task_refresh_radar_niche_stats,
        task_prewarm_platform_caches,
        task_prewarm_secondary_caches,
        task_build_radar_opportunities_snapshot,
        task_evaluate_document_readiness,
        task_dispatch_due_reminders,
        task_sync_embeddings,
    ]
    cron_jobs = [
        cron(task_sync_embeddings, minute={0, 10, 20, 30, 40, 50}, run_at_startup=True, unique=True),
    ]
    on_startup = fast_worker_on_startup
    queue_name = QUEUE_FAST
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = 8
    job_timeout = 600


class AiWorkerSettings:
    """Dedicated low-latency worker lane for interactive server-owned AI analysis runs."""

    functions = [
        task_run_ai_auto_server,
    ]
    on_startup = fast_worker_on_startup
    queue_name = QUEUE_AI
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = 4
    job_timeout = 600


class CrawlWorkerSettings:
    """Heavy worker (Playwright + Tesseract OCR) for WAF scraping, zero-loss retry, and DCE extraction."""

    functions = [
        task_run_ingestion_batch,
        task_run_bdc_active_sync,
        task_run_bdc_historical,
        task_run_ao_sync,
        task_backfill_ao_awards,
        task_drain_retry_queue,
        task_attachment_fetch_and_extract,
        task_warm_linked_documents,
        task_run_awards_sync,
        task_run_dce_acquisition,
        task_run_lifecycle_housekeeping,
        task_resume_batch,
        task_sync_sector_catalog,
    ]
    on_startup = crawl_worker_on_startup
    on_shutdown = crawl_worker_on_shutdown
    queue_name = QUEUE_CRAWL
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = 4
    job_timeout = 21600
