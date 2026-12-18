import asyncio
import logging
import uuid
from datetime import datetime
from typing import Optional, Dict, Any
from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, File, UploadFile, Body
from sqlalchemy.ext.asyncio import AsyncSession
from src.database.session import get_db_session, async_session_factory
from src.models.user import User
from src.api.routes.auth import require_role
from src.ingestion.awards.auditor import AwardsAuditor
from src.ingestion.batches.manager import awards_batch_manager
from src.ingestion.offline.importer import OfflineImporter, OfflineImportError

logger = logging.getLogger(__name__)

try:
    import python_multipart
    HAS_MULTIPART = True
except ImportError:
    try:
        import multipart
        HAS_MULTIPART = True
    except ImportError:
        HAS_MULTIPART = False

router = APIRouter(prefix="/api/admin/ingestion/awards", tags=["Awards Ingestion & Archive Sync"])

_OFFLINE_UPLOAD_JOBS: Dict[str, Dict[str, Any]] = {}

async def _run_offline_upload_job(job_id: str, bundle: Dict[str, Any], filename: str) -> None:
    try:
        async with async_session_factory() as bg_session:
            importer = OfflineImporter()
            res = await importer.import_bundle(bundle, session=bg_session)
            await bg_session.commit()
        _OFFLINE_UPLOAD_JOBS[job_id].update({
            "status": "success",
            "items_processed": res["items_processed"],
            "linked_tenders": res["linked_tenders"],
            "errors_count": res["errors_count"],
            "message": f"{res['items_processed']} éléments ({res['domain']}) synchronisés avec succès depuis '{filename}'."
        })
    except Exception as e:
        logger.error(f"[OfflineUploadJob:{job_id}] Failed for '{filename}': {e}", exc_info=True)
        _OFFLINE_UPLOAD_JOBS[job_id].update({
            "status": "error",
            "message": f"Erreur lors de l'importation en arrière-plan: {e}"
        })

class AwardsSyncRequest(BaseModel):
    pages: int = Field(default=5, ge=1, le=25000, description="Nombre de pages de résultats à scanner (50 attributions / page)")
    start_page: Optional[int] = Field(default=None, ge=1, le=25000, description="Page de départ explicite (sinon Seeker auto)")
    page_size: int = Field(default=50, ge=10, le=50, description="Taille de page TGR (recommandé 50)")
    year: Optional[int] = Field(default=None, ge=2018, le=2035, description="Année cible (ex: 2024, 2025) pour saut Seeker direct")
    auto_seek: bool = Field(default=True, description="Positionnement automatique O(log P) sur la 1ère page manquante")
    date_start: Optional[str] = Field(default=None, description="Date début publication résultat (JJ/MM/AAAA)")
    date_end: Optional[str] = Field(default=None, description="Date fin publication résultat (JJ/MM/AAAA)")
    keyword: Optional[str] = Field(default=None, description="Mot-clé de filtrage")
    category: Optional[str] = Field(default=None, description="Catégorie (1: Travaux, 2: Fournitures, 3: Services)")
    full_backfill: bool = Field(default=False, description="Désactive l'arrêt anticipé après 2 pages déjà connues")
    include_page1_delta: bool = Field(default=False, description="Scanner d'abord les nouvelles attributions dès p.1 avant start_page")
    queue_if_running: bool = Field(default=False, description="Attendre la fin de la sync Awards active avant de démarrer")
    force: bool = Field(default=False, description="Forcer l'arrêt de la sync Awards active et démarrer immédiatement")

@router.get("/stats")
async def get_awards_stats(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst", "viewer"]))
):
    """
    Returns real-time database metrics for the Awards table:
    Total awards, total awarded volume (MAD TTC), average density,
    tender cross-linking rate, and fallback status.
    """
    import os
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = (not os.environ.get("PYTEST_CURRENT_TEST")) or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))
    cache_key = ""
    if use_cache:
        radar_ep = await get_radar_cache_epoch()
        cache_key = f"bergag:radar:e:{radar_ep}:awards_global_stats"
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and "total_awards" in cached:
            return cached

    auditor = AwardsAuditor(session)
    res = await auditor.get_stats()
    if use_cache and cache_key and isinstance(res, dict):
        await set_cached_json(cache_key, res, ttl_seconds=120)
    return res


_AWARDS_TGR_AUDIT_REDIS_KEY = "bergag:awards_tgr_audit_cache"


@router.get("/audit")
async def audit_awards_against_tgr(
    force: bool = False,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst", "viewer"])),
):
    """
    Compares PostgreSQL Awards against live TGR /bdc/entreprise/consultation/resultat:
    - Live total TGR results count vs DB BDC awards count
    - Page-1 (50 newest TGR awards) accuracy spot-check & missing sample list
    """
    import time
    from sqlalchemy import func, select
    from src.core.redis_bus import get_cached_json, set_cached_json
    from src.models.tender import Award
    from src.scraper.client import PortalHttpClient
    from src.scraper.results_spider import ResultsSpider

    db_total_awards = int((await session.execute(select(func.count(Award.id)))).scalar() or 0)
    db_ao_awards = int(
        (
            await session.execute(
                select(func.count(Award.id)).where(
                    (Award.compound_ref_key.like("AO:%")) | (Award.tender_id >= 10_000_000_000)
                )
            )
        ).scalar()
        or 0
    )
    db_bdc_awards = max(0, db_total_awards - db_ao_awards)

    now_ts = time.time()
    portal_data: Optional[Dict[str, Any]] = None
    is_cached = False
    if not force:
        cached = await get_cached_json(_AWARDS_TGR_AUDIT_REDIS_KEY)
        if isinstance(cached, dict) and cached.get("tgr_total_bdc_awards") is not None:
            if (now_ts - float(cached.get("ts") or 0.0)) <= 60.0:
                portal_data = cached
                is_cached = True

    if portal_data is None:
        client = PortalHttpClient()
        tgr_total: Optional[int] = None
        p1_awards: list = []
        fetch_error: Optional[str] = None
        try:
            spider = ResultsSpider(client)
            _, p1_awards, total_cnt = await spider.fetch_results(page=1, page_size=50)
            if total_cnt and total_cnt > 0:
                tgr_total = int(total_cnt)
        except Exception as e:
            fetch_error = str(e)[:150]
            logger.warning(f"[Awards TGR Audit] Failed to probe TGR: {e}")
        finally:
            try:
                await client.close()
            except Exception:
                pass

        from src.ingestion.awards.matcher import compute_compound_ref_key

        def _p1_ident(card: dict) -> tuple[str, str]:
            b_name = str(card.get("buyer_name") or "").strip()
            ref_val = str(card.get("reference") or "").strip()[:64]
            w_name = str(card.get("winner_name") or card.get("winning_bidder") or "—").strip()
            if not b_name:
                return "", w_name
            return compute_compound_ref_key(b_name, ref_val)[:255], w_name

        p1_pairs = [_p1_ident(a) for a in p1_awards]
        p1_cks = list({ck for ck, _ in p1_pairs if ck})
        p1_pids = [int(a["portal_id"]) for a in p1_awards if a.get("portal_id")]
        p1_refs_no_buyer = [
            str(a.get("reference") or "").strip()
            for a in p1_awards
            if not a.get("buyer_name") and a.get("reference")
        ]

        matched_pairs: set[tuple[str, str]] = set()
        matched_pids: set[int] = set()
        matched_refs: set[str] = set()
        if p1_cks:
            res_ck = (
                await session.execute(
                    select(Award.compound_ref_key, Award.winner_name).where(Award.compound_ref_key.in_(p1_cks))
                )
            ).all()
            matched_pairs = {(str(row[0]), str(row[1])) for row in res_ck if len(row) >= 2}
        if p1_pids:
            res_pids = (
                await session.execute(select(Award.tender_id).where(Award.tender_id.in_(p1_pids)))
            ).scalars().all()
            matched_pids = {int(r) for r in res_pids if r is not None}
        if p1_refs_no_buyer:
            res_refs = (
                await session.execute(select(Award.reference).where(Award.reference.in_(p1_refs_no_buyer)))
            ).scalars().all()
            matched_refs = {str(r).strip() for r in res_refs if r}

        p1_missing_samples = []
        p1_matched = 0
        for a, pair in zip(p1_awards, p1_pairs):
            pid = int(a.get("portal_id") or 0)
            ref = str(a.get("reference") or "").strip()
            has_buyer = bool(str(a.get("buyer_name") or "").strip())
            is_hit = (
                (has_buyer and pair in matched_pairs)
                or (not has_buyer and ((pid and pid in matched_pids) or (ref and ref in matched_refs)))
            )
            if is_hit:
                p1_matched += 1
            else:
                if len(p1_missing_samples) < 10:
                    raw_dt = a.get("published_at") or a.get("award_date") or a.get("date")
                    p1_missing_samples.append({
                        "portal_id": pid or None,
                        "reference": ref or "—",
                        "winner_name": str(a.get("winner_name") or a.get("winning_bidder") or "—")[:80],
                        "award_date": str(raw_dt)[:16].replace("T", " ") if raw_dt else "—",
                    })

        portal_data = {
            "ts": now_ts,
            "tgr_total_bdc_awards": tgr_total,
            "page1_total": len(p1_awards),
            "page1_matched": p1_matched,
            "page1_missing_count": max(0, len(p1_awards) - p1_matched),
            "page1_missing_samples": p1_missing_samples,
            "fetch_error": fetch_error,
        }
        if tgr_total is not None:
            await set_cached_json(_AWARDS_TGR_AUDIT_REDIS_KEY, portal_data, ttl_seconds=60)

    tgr_total_val = portal_data.get("tgr_total_bdc_awards")
    missing_bdc = max(0, int(tgr_total_val) - db_bdc_awards) if tgr_total_val is not None else 0
    coverage_pct = (
        round(min(100.0, (db_bdc_awards / int(tgr_total_val)) * 100.0), 1)
        if tgr_total_val
        else (100.0 if db_bdc_awards > 0 else 0.0)
    )
    total_tgr_pages = ((int(tgr_total_val) + 49) // 50) if tgr_total_val else 0
    cursor_data = await get_cached_json("bergag:awards_backfill_cursor")
    next_backfill_page = 1
    if isinstance(cursor_data, dict) and cursor_data.get("next_page"):
        next_backfill_page = max(1, int(cursor_data["next_page"]))
    else:
        try:
            from src.ingestion.seeker import get_seeker_position
            sp = await get_seeker_position("awards", datetime.now(timezone.utc).year, session=session)
            if sp and sp.get("next_start_page"):
                next_backfill_page = max(1, int(sp["next_start_page"]))
        except Exception:
            pass
    if next_backfill_page == 1 and db_bdc_awards >= 19000 and int(portal_data.get("page1_missing_count") or 0) == 0:
        # Rough fallback if neither Redis nor PostgreSQL Seeker has a saved position yet.
        next_backfill_page = max(401, (db_bdc_awards // 50) + 1)
    if total_tgr_pages > 0 and next_backfill_page > total_tgr_pages:
        next_backfill_page = 1

    page1_missing_cnt = int(portal_data.get("page1_missing_count") or 0)
    if page1_missing_cnt > 0 and next_backfill_page <= 2:
        next_backfill_page = 1

    if missing_bdc > 0 or page1_missing_cnt > 0:
        if total_tgr_pages > 0 and missing_bdc > 250:
            remaining_pages = max(5, total_tgr_pages - next_backfill_page + 1)
        else:
            remaining_pages = max(5, total_tgr_pages if missing_bdc > 250 else ((missing_bdc + 49) // 50) + 2)
        pages_needed = min(25000, remaining_pages)
    else:
        pages_needed = 0

    return {
        "success": True,
        "db_total_awards": db_total_awards,
        "db_bdc_awards": db_bdc_awards,
        "db_ao_awards": db_ao_awards,
        "tgr_total_bdc_awards": tgr_total_val,
        "missing_bdc_awards": missing_bdc,
        "coverage_pct": coverage_pct,
        "total_tgr_pages": total_tgr_pages,
        "next_backfill_page": next_backfill_page,
        "include_page1_delta_needed": bool(page1_missing_cnt > 0 and next_backfill_page > 1),
        "pages_needed": pages_needed,
        "page1_total": int(portal_data.get("page1_total") or 0),
        "page1_matched": int(portal_data.get("page1_matched") or 0),
        "page1_missing_count": page1_missing_cnt,
        "page1_missing_samples": portal_data.get("page1_missing_samples") or [],
        "is_cached": is_cached,
        "is_fully_covered": (
            tgr_total_val is not None
            and missing_bdc == 0
            and int(portal_data.get("page1_missing_count") or 0) == 0
        ),
        "fetch_error": portal_data.get("fetch_error"),
    }

@router.get("/monthly-coverage")
async def get_awards_monthly_coverage(
    year: Optional[int] = None,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst", "viewer"]))
):
    """
    Returns a 12-month coverage breakdown for the selected year (DB counts,
    date range covered per month, and local offline export counts if present).
    """
    import os
    from src.core.redis_bus import get_cached_json, get_radar_cache_epoch, set_cached_json

    use_cache = (not os.environ.get("PYTEST_CURRENT_TEST")) or bool(os.environ.get("BERGAG_ENABLE_REDIS_CACHE_TEST"))
    cache_key = ""
    if use_cache:
        radar_ep = await get_radar_cache_epoch()
        cache_key = f"bergag:radar:e:{radar_ep}:awards_monthly_cov:{year or 'cur'}"
        cached = await get_cached_json(cache_key)
        if isinstance(cached, dict) and "months" in cached:
            return cached

    auditor = AwardsAuditor(session)
    res = await auditor.get_monthly_coverage(year=year)
    if use_cache and cache_key and isinstance(res, dict):
        await set_cached_json(cache_key, res, ttl_seconds=120)
    return res


@router.get("/locate-first-missing")
async def locate_first_missing_awards_endpoint(
    year: Optional[int] = None,
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """
    O(log P) binary search Seeker for TGR Awards (`/bdc/entreprise/consultation/resultat`):
    jumps straight to the target year / first missing page without scanning known pages.
    """
    from src.ingestion.seeker import seek_awards_start_page

    try:
        return await seek_awards_start_page(
            year=year,
            date_start=date_start,
            date_end=date_end,
            session=session,
        )
    except Exception as err:
        logger.exception(f"[Awards Locate] Failed: {err}")
        raise HTTPException(status_code=500, detail=f"Erreur Seeker Attributions : {err}")

@router.get("/state")
async def get_awards_sync_state(
    user: User = Depends(require_role(["admin", "analyst", "viewer"]))
):
    """
    Returns the live orchestration state of the Awards Ingestion Pipeline:
    Whether a crawl is running, current step progress, and recent batch history.
    Merges Redis live state published by ARQ crawl workers.
    """
    from src.core.redis_bus import get_live_ingestion_state

    state = awards_batch_manager.get_dashboard_state()
    if not state.get("is_running"):
        live_aw = await get_live_ingestion_state("awards")
        if isinstance(live_aw, dict) and str(live_aw.get("status") or "").lower() in ("in_progress", "resuming", "running"):
            state["is_running"] = True
            state["active_job"] = live_aw
    return state

@router.post("/sync")
async def trigger_awards_sync(
    req: AwardsSyncRequest,
    bg_tasks: BackgroundTasks,
    user: User = Depends(require_role(["admin"]))
):
    """
    Triggers an autonomous awards synchronization cycle onto ARQ crawl worker (Admin only).
    If another Awards sync is running: queues behind it when `queue_if_running=True`,
    replaces it when `force=True`, or returns HTTP 409 conflict details.
    """
    from src.api.routes.batches import handle_active_batch_policy
    from src.core.redis_bus import QUEUE_CRAWL, enqueue_job, register_deferred_job

    pol = await handle_active_batch_policy(
        "awards",
        force=req.force,
        queue_if_running=req.queue_if_running,
        user_name=user.full_name,
        conflict_message="Une synchronisation des attributions est déjà en cours.",
    )
    if pol is not None and not isinstance(pol, dict):
        return pol
    queued_behind = isinstance(pol, dict) and pol.get("_policy") == "queue_after_active"

    async def _local(job_id: str):
        from src.workers.tasks import task_run_awards_sync
        return await task_run_awards_sync(
            {"job_id": job_id},
            pages=req.pages,
            page_size=req.page_size,
            date_start=req.date_start,
            date_end=req.date_end,
            keyword=req.keyword,
            category=req.category,
            full_backfill=req.full_backfill,
            triggered_by=user.full_name,
            start_page=req.start_page,
            include_page1_delta=req.include_page1_delta,
            year=req.year,
            auto_seek=req.auto_seek,
        )

    meta = await enqueue_job(
        "task_run_awards_sync",
        pages=req.pages,
        page_size=req.page_size,
        date_start=req.date_start,
        date_end=req.date_end,
        keyword=req.keyword,
        category=req.category,
        full_backfill=req.full_backfill,
        triggered_by=user.full_name,
        start_page=req.start_page,
        include_page1_delta=req.include_page1_delta,
        year=req.year,
        auto_seek=req.auto_seek,
        queue_name=QUEUE_CRAWL,
        local_coro_factory=_local,
    )

    if queued_behind:
        await register_deferred_job(
            "awards:bdc",
            "task_run_awards_sync:awards:bdc",
            task_name="task_run_awards_sync",
            label=f"Attributions ({req.pages}p)",
            defer_seconds=20,
        )
        return {
            "status": "queued_after_active",
            "queued": True,
            "job_id": meta["job_id"],
            "conflict": pol["conflict"],
            "message": f"⏳ Sync Attributions ({req.pages}p) mise en file — démarrera après la sync active.",
            "pages_requested": req.pages,
        }

    return {
        "status": "sync_started",
        "job_id": meta["job_id"],
        "message": f"Synchronisation des attributions démarrée ({req.pages} pages, ~{req.pages * req.page_size} avis).",
        "pages_requested": req.pages
    }

@router.post("/abort")
async def abort_awards_sync(
    user: User = Depends(require_role(["admin"]))
):
    """
    Aborts the currently running awards synchronization job (Admin only).
    """
    return awards_batch_manager.abort_sync(user_name=user.full_name)

if HAS_MULTIPART:
    @router.post("/offline/upload")
    async def upload_offline_bundle(
        file: UploadFile = File(...),
        session: AsyncSession = Depends(get_db_session),
        user: User = Depends(require_role(["admin"]))
    ):
        """
        Uploads and synchronizes a portable offline export package (.json)
        generated from a local collector machine into the PostgreSQL database.
        Supports both Awards and BDC notice bundles with idempotent upsert.
        """
        if not file.filename.endswith(".json"):
            raise HTTPException(status_code=400, detail="Format de fichier non supporté. Veuillez uploader un bundle JSON (.json).")

        try:
            content = await file.read()
            importer = OfflineImporter()
            bundle = importer.parse_bundle(content)
            items_total = len(bundle.get("items", []))
            domain = bundle.get("manifest", {}).get("domain", "awards")

            # Large bundles (> 400 items) run asynchronously to avoid HTTP proxy 504/network timeouts
            if items_total > 400:
                job_id = str(uuid.uuid4())
                _OFFLINE_UPLOAD_JOBS[job_id] = {
                    "status": "running",
                    "job_id": job_id,
                    "filename": file.filename,
                    "domain": domain,
                    "items_total": items_total,
                    "items_processed": 0,
                    "linked_tenders": 0,
                    "errors_count": 0,
                    "message": f"Importation en arrière-plan démarrée ({items_total} éléments)..."
                }
                asyncio.create_task(_run_offline_upload_job(job_id, bundle, file.filename))
                return {
                    "status": "queued",
                    "job_id": job_id,
                    "filename": file.filename,
                    "domain": domain,
                    "items_total": items_total,
                    "items_processed": 0,
                    "linked_tenders": 0,
                    "errors_count": 0,
                    "message": f"Importation de {items_total} éléments lancée en arrière-plan..."
                }

            res = await importer.import_bundle(bundle, session=session)
            await session.commit()
            return {
                "status": "success",
                "filename": file.filename,
                "domain": res["domain"],
                "items_total": res["items_total"],
                "items_processed": res["items_processed"],
                "linked_tenders": res["linked_tenders"],
                "errors_count": res["errors_count"],
                "message": f"{res['items_processed']} éléments ({res['domain']}) synchronisés avec succès depuis '{file.filename}'."
            }
        except OfflineImportError as oie:
            raise HTTPException(status_code=422, detail=f"Erreur de validation du bundle: {oie}")
        except Exception as e:
            logger.error(f"Failed to process offline bundle upload '{file.filename}': {e}", exc_info=True)
            await session.rollback()
            raise HTTPException(status_code=500, detail=f"Erreur lors de l'importation: {e}")
else:
    @router.post("/offline/upload")
    async def upload_offline_bundle_fallback():
        raise HTTPException(
            status_code=503,
            detail="Le support de téléversement de fichiers nécessite 'python-multipart'. Installez-le avec 'pip install python-multipart' ou utilisez l'endpoint JSON '/offline/sync-json'."
        )

@router.get("/offline/upload-status/{job_id}")
async def get_offline_upload_status(
    job_id: str,
    user: User = Depends(require_role(["admin"]))
):
    job = _OFFLINE_UPLOAD_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job d'importation introuvable.")
    return job

@router.post("/offline/sync-json")
async def sync_offline_bundle_json(
    bundle: Dict[str, Any] = Body(..., description="Bundle JSON contenant le manifeste et les items"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin"]))
):
    """
    Directly synchronizes an offline export JSON payload into PostgreSQL.
    Useful for automated CI/CD pipelines, curl scripts, and local desktop sync.
    """
    try:
        importer = OfflineImporter()
        res = await importer.import_bundle(bundle, session=session)
        await session.commit()
        return {
            "status": "success",
            "domain": res["domain"],
            "items_total": res["items_total"],
            "items_processed": res["items_processed"],
            "linked_tenders": res["linked_tenders"],
            "errors_count": res["errors_count"],
            "message": f"{res['items_processed']} éléments ({res['domain']}) synchronisés avec succès."
        }
    except OfflineImportError as oie:
        raise HTTPException(status_code=422, detail=f"Erreur de validation du bundle: {oie}")
    except Exception as e:
        logger.error(f"Failed to sync offline bundle JSON: {e}", exc_info=True)
        await session.rollback()
        raise HTTPException(status_code=500, detail=f"Erreur lors de l'importation: {e}")

@router.post("/offline/export")
async def trigger_offline_export(
    pages: int = 5,
    keyword: Optional[str] = None,
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
    domain: str = "awards",
    user: User = Depends(require_role(["admin", "analyst"]))
):
    """
    Crawls data locally without database connection and saves portable JSON bundle.
    Domain can be 'awards' or 'bdc'.
    """
    from src.ingestion.offline.exporter import OfflineExporter
    exporter = OfflineExporter()
    if domain == "awards":
        res = await exporter.collect_awards(
            max_pages=pages,
            page_size=50,
            keyword=keyword,
            date_start=date_start,
            date_end=date_end
        )
    elif domain == "bdc":
        res = await exporter.collect_bdc(max_pages=pages, page_size=50)
    else:
        raise HTTPException(status_code=400, detail="Domaine invalide (choisir 'awards' ou 'bdc')")

    return res

@router.get("/offline/list")
async def list_offline_exports(
    user: User = Depends(require_role(["admin", "analyst", "viewer"]))
):
    """
    Lists generated offline JSON bundles available in data/offline_exports/.
    """
    from pathlib import Path
    import os
    exp_dir = Path("data/offline_exports")
    if not exp_dir.exists():
        return []
    files = []
    for f in sorted(exp_dir.glob("*.json"), key=os.path.getmtime, reverse=True):
        files.append({
            "filename": f.name,
            "path": str(f),
            "size_kb": round(f.stat().st_size / 1024, 1),
            "modified_at": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        })
    return files

@router.get("/offline/download/{filename}")
async def download_offline_export(
    filename: str,
    user: User = Depends(require_role(["admin", "analyst", "viewer"]))
):
    """
    Downloads an offline export bundle JSON file.
    """
    from fastapi.responses import FileResponse
    from pathlib import Path
    file_path = Path("data/offline_exports") / filename
    if not file_path.exists() or not filename.endswith(".json"):
        raise HTTPException(status_code=404, detail="Fichier introuvable.")
    return FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="application/json"
    )



