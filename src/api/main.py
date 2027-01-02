import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional
from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from urllib.parse import quote
from src.api.auth import FileAuthRedirectException
try:
    from fastapi.responses import ORJSONResponse as _FastJSONResponse
    import orjson as _orjson  # noqa: F401
except Exception:
    _FastJSONResponse = JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.og_preview import generate_og_image, generate_square_og_image, render_og_meta_tags
from src.database.session import get_db_session
from src.models.tender import Tender

from src.api.routes.feed import router as feed_router
from src.api.routes.profiles import router as profiles_router
from src.api.routes.attachments import router as attachments_router
from src.api.routes.pipeline import router as pipeline_router
from src.api.routes.analytics import router as analytics_router
from src.api.routes.entity_search import router as entity_search_router
from src.api.routes.auth import router as auth_router
from src.api.routes.crawler import router as crawler_router
from src.api.routes.batches import router as batches_router, email_router as email_history_router, ao_router as admin_ao_router
from src.api.routes.awards_ingestion import router as awards_ingestion_router
from src.api.routes.offline_ingestion import router as offline_ingestion_router
from src.api.routes.agent_diagnostics import router as agent_diagnostics_router
from src.api.routes.tuner import router as tuner_router
from src.api.routes.pages import router as pages_router
from src.api.routes.company_profile import router as company_profile_router
from src.api.routes.dce_ingest import router as dce_ingest_router
from src.api.routes.ao_brief import router as ao_brief_router
from src.api.routes.ai_auto import router as ai_auto_router
from src.api.routes.agent_chat import router as agent_chat_router
from src.api.routes.agent_live import router as agent_live_router
from src.api.routes.price_evidence import router as price_evidence_router
from src.api.routes.jobs import router as jobs_router
from src.api.routes.preparation import router as preparation_router
from src.api.routes.documents_hub import router as documents_hub_router
from src.api.routes.shares import router as shares_router
from src.api.routes.radar_shares import router as radar_shares_router
from src.api.routes.radar_opportunities import router as radar_opportunities_router
from src.api.routes.subscriptions import router as subscriptions_router
from src.api.routes.notifications import router as notifications_router
from src.api.routes.tenants import router as tenants_router
from src.api.routes.workspace_activity import router as workspace_activity_router
from src.api.routes.seo_pages import (
    CANONICAL_BASE,
    INDEXNOW_KEY,
    SITEMAP_LASTMOD,
    get_llms_extra_lines,
    get_sitemap_entries,
    router as seo_pages_router,
)

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

async def _startup_auto_resume_batches():
    """Ensures any interrupted/paused auto-resumable batch continues automatically after deploy/restart."""
    await asyncio.sleep(4)
    try:
        from src.workers.tasks import crawl_worker_on_startup
        await crawl_worker_on_startup({})
    except Exception as e:
        logger.debug(f"Web startup auto-resume skipped: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    FastAPI lifespan manager:
    - Seeds initial users on startup.
    - Only starts legacy in-web background loops when explicitly enabled (single-worker dev mode);
      in multi-worker Docker production, ARQ workers & dedicated scheduler own ingestion/scoring.
    """
    bg_tasks = []
    if settings.jwt_secret_key == "bergag-procurement-secret-key-morocco-2026":
        logger.warning(
            "SECURITY: JWT_SECRET_KEY is using the default fallback value. "
            "Set a strong random JWT_SECRET_KEY in production .env."
        )
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        bg_tasks.append(asyncio.create_task(_startup_seed_users()))
        if settings.enable_in_web_background_tasks:
            bg_tasks.append(asyncio.create_task(_background_db_matching_sync()))
            bg_tasks.append(asyncio.create_task(_background_prewarm_feed_caches()))
            bg_tasks.append(asyncio.create_task(_autonomous_ingestion_scheduler()))
            bg_tasks.append(asyncio.create_task(_startup_auto_resume_batches()))
        else:
            logger.info("In-web background loops disabled (handled by dedicated worker/scheduler containers).")

    try:
        yield
    finally:
        if not os.environ.get("PYTEST_CURRENT_TEST") and settings.enable_in_web_background_tasks:
            try:
                from src.workers.tasks import crawl_worker_on_shutdown
                await crawl_worker_on_shutdown({})
            except Exception:
                pass
        for task in bg_tasks:
            if not task.done():
                task.cancel()


app = FastAPI(
    title="Mostachar Procurement Intelligence",
    description="Autonomous Moroccan Public Procurement (BDC & AO) Intelligence Engine with RBAC",
    version="2.3.0",
    lifespan=lifespan,
    default_response_class=_FastJSONResponse,
)


@app.exception_handler(FileAuthRedirectException)
async def file_auth_redirect_handler(request: Request, exc: FileAuthRedirectException):
    return RedirectResponse(url=f"/login?next={quote(exc.next_url, safe='')}", status_code=302)

from src.config.settings import settings

_allowed_origins = list(dict.fromkeys([
    settings.app_url.rstrip("/"),
    "https://mostachar.ma",
    "https://www.mostachar.ma",
    "https://bergag.nexenflow.com",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]))

app.add_middleware(GZipMiddleware, minimum_size=1000)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    from src.core.tenant_context import reset_tenant_context, set_tenant_context

    # Canonicalize host + trailing slashes with single-hop 301 HTTPS (avoids Starlette 307 http:// downgrades)
    eff_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].split(":")[0].strip().lower()
    path = request.url.path
    if request.method in ("GET", "HEAD"):
        norm_path = path
        if path == "/ar":
            norm_path = "/ar/"
        elif path not in ("/", "/ar/") and path.endswith("/") and not path.startswith("/api/"):
            norm_path = path.rstrip("/")
        if eff_host == "www.mostachar.ma" or norm_path != path:
            qs = f"?{request.url.query}" if request.url.query else ""
            if eff_host in ("mostachar.ma", "www.mostachar.ma"):
                target = f"https://mostachar.ma{norm_path}{qs}"
            else:
                target = f"{norm_path}{qs}"
            return RedirectResponse(url=target, status_code=301)

    req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    start = time.perf_counter()
    ctx_token = set_tenant_context(None)
    try:
        response = await call_next(request)
    finally:
        reset_tenant_context(ctx_token)
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    response.headers.setdefault("X-Request-ID", req_id)
    response.headers.setdefault("X-Process-Time-Ms", f"{elapsed_ms:.1f}")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(self), geolocation=()")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
    # SEO crawl hygiene: keep legacy mirror host and authenticated/private routes out of Google's index
    _noindex_nofollow_prefixes = (
        "/app", "/admin", "/pipeline", "/radar", "/chiffrage",
        "/dossier", "/profil", "/abonnement", "/tuner",
        "/documents", "/notifications",
    )
    _noindex_follow_prefixes = ("/login", "/connexion", "/mot-de-passe-oublie")
    if eff_host == "bergag.nexenflow.com" and not path.startswith(("/static/", "/og-image/avis/")):
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    elif path.startswith(_noindex_nofollow_prefixes):
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    elif path.startswith(_noindex_follow_prefixes):
        response.headers.setdefault("X-Robots-Tag", "noindex, follow")
    # Long-lived immutable caching for versioned /static/ assets (fixes Lighthouse "Use efficient cache lifetimes")
    if path.startswith("/static/") and "cache-control" not in {k.lower() for k in response.headers.keys()}:
        if path.endswith("/sw.js"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        elif path.endswith("/manifest.json"):
            response.headers["Cache-Control"] = "public, max-age=3600"
        elif "v" in request.query_params:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path.startswith(("/static/img/", "/static/icons/")):
            response.headers["Cache-Control"] = "public, max-age=2592000"
        else:
            response.headers["Cache-Control"] = "public, max-age=86400"
    if elapsed_ms >= 500.0:
        logger.warning(f"Slow request [{req_id}] {request.method} {request.url.path} took {elapsed_ms:.1f}ms")
    return response


@app.get("/health/live", include_in_schema=False)
async def health_live():
    """Instant liveness probe for container orchestrators and reverse proxies."""
    return {"status": "ok", "service": "bergag-web"}


@app.get("/health/ready", include_in_schema=False)
async def health_ready():
    """Readiness probe verifying PostgreSQL (and Redis when available)."""
    from src.database.session import async_session_factory

    checks: Dict[str, str] = {}
    healthy = True
    try:
        async with async_session_factory() as session:
            await session.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception as e:
        checks["postgres"] = f"error: {type(e).__name__}"
        healthy = False

    try:
        import redis.asyncio as aioredis
        r = aioredis.from_url(settings.redis_url, socket_connect_timeout=1.5, socket_timeout=1.5)
        try:
            await r.ping()
            checks["redis"] = "ok"
        finally:
            await r.aclose()
    except Exception as e:
        checks["redis"] = f"degraded: {type(e).__name__}"

    return JSONResponse(
        status_code=200 if healthy else 503,
        content={"status": "ready" if healthy else "unavailable", "checks": checks},
    )

# Route registrations
app.include_router(auth_router)
app.include_router(crawler_router)
app.include_router(feed_router)
app.include_router(profiles_router)
app.include_router(attachments_router)
app.include_router(pipeline_router)
app.include_router(analytics_router)
app.include_router(entity_search_router)
app.include_router(batches_router)
app.include_router(email_history_router)
app.include_router(admin_ao_router)
app.include_router(awards_ingestion_router)
app.include_router(offline_ingestion_router)
app.include_router(agent_diagnostics_router)
app.include_router(tuner_router)
app.include_router(seo_pages_router)
app.include_router(pages_router)
app.include_router(company_profile_router)
app.include_router(dce_ingest_router)
app.include_router(ao_brief_router)
app.include_router(ai_auto_router)
app.include_router(agent_chat_router)
app.include_router(agent_live_router)
app.include_router(price_evidence_router)
app.include_router(jobs_router)
app.include_router(preparation_router)
app.include_router(documents_hub_router)
app.include_router(shares_router)
app.include_router(radar_shares_router)
app.include_router(radar_opportunities_router)
app.include_router(subscriptions_router)
app.include_router(notifications_router)
app.include_router(tenants_router)
app.include_router(workspace_activity_router)

# Mount static files directory if present
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


async def _startup_seed_users():
    from src.api.auth import seed_initial_users_to_db
    from src.database.session import system_db_session

    try:
        async with system_db_session() as session:
            await seed_initial_users_to_db(session)
    except Exception as e:
        logger.debug(f"Startup user seed skipped: {e}")


async def _maybe_run_hourly_ao_sync() -> bool:
    """Trigger an hourly incremental AO crawl (5 pages) if >= 55 minutes elapsed since the last AO run."""
    from datetime import datetime, timedelta, timezone, timezone
    from src.ingestion.ao.pipeline import ao_ingestion_manager

    if ao_ingestion_manager.is_running:
        return False

    now_utc = datetime.now(timezone.utc)
    last_ao_at: datetime | None = None
    for entry in ao_ingestion_manager.history or []:
        if entry.get("status") != "completed":
            continue
        raw_ts = entry.get("finished_at") or entry.get("started_at")
        if not raw_ts:
            continue
        try:
            parsed = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if last_ao_at is None or parsed > last_ao_at:
                last_ao_at = parsed
        except Exception:
            continue

    if last_ao_at is None or (now_utc - last_ao_at) >= timedelta(minutes=55):
        logger.info("[AutoScheduler] Triggering hourly scheduled Appels d'Offres (AO) incremental sync (5 pages)...")
        await ao_ingestion_manager.run(
            max_pages=5,
            include_awards=False,
            triggered_by="Système (Auto AO)",
        )
        return True
    return False


async def _run_scheduled_check_once():
    """
    Single evaluation pass of the autonomous ingestion scheduler:
    - Guarantees at least 1 full 100% active BDC market sync every 24h.
    - Guarantees an hourly incremental BDC ingestion batch (pages=5) if no worker ran recently.
    - Guarantees an hourly incremental AO ingestion run (max_pages=5) if no AO run completed recently.
    """
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import desc, select
    from src.database.session import async_session_factory
    from src.engine.batch_manager import batch_manager
    from src.models.batch import IngestionBatch

    if batch_manager.active_batch is not None:
        return "busy"

    now = datetime.now(timezone.utc)
    last_full_sync: datetime | None = None
    last_any_batch: datetime | None = None

    def _to_utc(dt: datetime | None) -> datetime | None:
        if dt is None:
            return None
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

    # Check both in-memory ledger and PostgreSQL for latest completed batches (coordinates with mp_worker)
    try:
        async with async_session_factory() as session:
            res_full = await session.execute(
                select(IngestionBatch.completed_at)
                .where(
                    IngestionBatch.trigger_type == "active_sync_100_pct",
                    IngestionBatch.status == "completed",
                )
                .order_by(desc(IngestionBatch.completed_at))
                .limit(1)
            )
            last_full_sync = res_full.scalar_one_or_none()

            res_any = await session.execute(
                select(IngestionBatch.completed_at)
                .where(IngestionBatch.status == "completed")
                .order_by(desc(IngestionBatch.completed_at))
                .limit(1)
            )
            last_any_batch = res_any.scalar_one_or_none()
    except Exception as e:
        logger.debug(f"[AutoScheduler] DB check fallback to memory ledger: {e}")

    last_full_sync = _to_utc(last_full_sync)
    last_any_batch = _to_utc(last_any_batch)

    # Fallback to in-memory ledger timestamps if DB had none
    for b in reversed(batch_manager.batches):
        if b.status == "completed" and b.completed_at:
            b_done = _to_utc(b.completed_at)
            if b.trigger_type == "active_sync_100_pct" and (last_full_sync is None or b_done > last_full_sync):
                last_full_sync = b_done
            if last_any_batch is None or b_done > last_any_batch:
                last_any_batch = b_done

    bdc_outcome = "up_to_date"
    if last_full_sync is None or (now - last_full_sync) >= timedelta(hours=24):
        logger.info("[AutoScheduler] Triggering daily 100% active market sync for all missing avis...")
        await batch_manager.execute_active_sync_batch(user_name="Système (Sync Quotidien 100%)")
        bdc_outcome = "daily_full_sync"
    elif last_any_batch is None or (now - last_any_batch) >= timedelta(minutes=55):
        logger.info("[AutoScheduler] Triggering hourly scheduled incremental batch (5 pages)...")
        await batch_manager.execute_batch(pages=5, trigger_type="scheduled", user_name="Système (Auto)")
        bdc_outcome = "hourly_batch"

    ao_ran = await _maybe_run_hourly_ao_sync()

    # Incremental pgvector embedding is owned by `task_sync_embeddings` ARQ cron on `mp_worker_fast`
    # (Redis-locked every 10 min) so web workers never run unlocked duplicate embedding loops.

    if bdc_outcome != "up_to_date":
        return bdc_outcome
    if ao_ran:
        return "hourly_ao_batch"
    return "up_to_date"


async def _autonomous_ingestion_scheduler():
    """Background loop inside web app ensuring automatic batches run even if mp_worker is offline."""
    import asyncio
    await asyncio.sleep(45)  # Allow DB & app startup to settle
    while True:
        try:
            await _run_scheduled_check_once()
        except Exception as e:
            logger.warning(f"[AutoScheduler] Scheduled check error: {e}")
        await asyncio.sleep(900)  # Check every 15 minutes

async def _background_prewarm_feed_caches():
    import asyncio
    from src.workers.tasks import task_prewarm_platform_caches
    await asyncio.sleep(3)
    try:
        await task_prewarm_platform_caches({}, scope="all", recompute_niche_stats=False, split_secondary=True)
    except Exception as e:
        logger.debug(f"Startup platform cache prewarm skipped: {e}")


async def _background_db_matching_sync():
    from src.workers.tasks import task_sync_all_profiles, task_sync_sector_catalog
    try:
        logger.info("Auto-sync: Starting background multi-profile DB matching update...")
        res = await task_sync_all_profiles({}, profile_name=None, limit=2500, force_refresh=False)
        logger.info(f"Auto-sync completed across {res.get('profiles_synced', 0)} active profile(s).")
        await task_sync_sector_catalog({}, force=False)
    except Exception as e:
        logger.debug(f"Startup DB matching sync deferred (database offline/busy): {e}")

_DASHBOARD_HTML_CACHE: Optional[tuple] = None


# Template loader (mtime-cached in RAM so GET / never re-reads 400KB from disk)
def load_dashboard_html() -> str:
    """Loads dashboard HTML from templates directory and swaps CDN Tailwind for compiled CSS in production."""
    global _DASHBOARD_HTML_CACHE
    template_path = TEMPLATES_DIR / "index.html"
    if not template_path.exists():
        return "<html><body><h1>Dashboard template not found</h1></body></html>"
    has_tw = (STATIC_DIR / "css" / "tailwind.min.css").exists()
    sig = (template_path.stat().st_mtime, has_tw)
    if _DASHBOARD_HTML_CACHE and _DASHBOARD_HTML_CACHE[0] == sig:
        return _DASHBOARD_HTML_CACHE[1]

    html = template_path.read_text(encoding="utf-8")
    sprite_path = TEMPLATES_DIR / "partials" / "_icon_sprite.html"
    if sprite_path.exists() and "<!-- ICON_SPRITE_PLACEHOLDER -->" in html:
        html = html.replace("<!-- ICON_SPRITE_PLACEHOLDER -->", sprite_path.read_text(encoding="utf-8"), 1)
    if has_tw:
        import re
        html = re.sub(
            r"<!--\s*Tailwind CSS CDN\s*-->.*?<script>\s*tailwind\.config\s*=.*?</script>",
            '<link rel="stylesheet" href="/static/css/tailwind.min.css?v=20261230a">',
            html,
            count=1,
            flags=re.DOTALL,
        )
    _DASHBOARD_HTML_CACHE = (sig, html)
    return html

@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Serves a valid 200 icon for Google Favicon, Bing, and browser probes."""
    icon_path = STATIC_DIR / "icons" / "favicon-64.png"
    if icon_path.exists():
        return Response(
            content=icon_path.read_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=2592000"},
        )
    return Response(status_code=204)


@app.get(f"/{INDEXNOW_KEY}.txt", include_in_schema=False)
async def indexnow_key_file():
    """IndexNow ownership verification file for Bing Webmaster Tools & instant crawl pings."""
    return Response(
        content=INDEXNOW_KEY,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _get_public_base_url(request: Request) -> str:
    """Resolves public base URL respecting reverse-proxy headers (Cloudflare / Nginx)."""
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


async def _resolve_tender_og_info(portal_id: int, session: AsyncSession) -> Optional[Dict[str, Any]]:
    """Fetches tender metadata + AI match info for Open Graph link previews."""
    tender = None
    try:
        stmt = (
            select(Tender)
            .options(selectinload(Tender.buyer))
            .where(Tender.portal_id == portal_id)
        )
        res = await session.execute(stmt)
        tender = res.scalar_one_or_none()
    except Exception as e:
        logger.debug(f"OG lookup DB fallback for #{portal_id}: {e}")

    if tender:
        dl_str = "En cours"
        if tender.deadline_at:
            dl_str = tender.deadline_at.strftime("%d/%m/%Y %H:%M")
        return {
            "portal_id": tender.portal_id,
            "reference": tender.reference,
            "source_type": tender.source_type,
            "title": tender.title,
            "buyer_name": tender.buyer.official_name if tender.buyer else "Acheteur Public",
            "execution_location": tender.execution_location or "Maroc",
            "deadline_display": dl_str,
            # Public unauthenticated OG cards expose only public portal metadata, never proprietary AI fit/verdicts
            "matching_rate": None,
            "primary_domain": tender.main_category or "",
            "verdict": "",
            "hardware_dependency": "",
            "detected_technologies": [],
        }

    return None


def _inject_og_meta(html_content: str, og_tags: str) -> str:
    placeholder = "<!-- OG_META_PLACEHOLDER -->"
    if placeholder in html_content:
        return html_content.replace(placeholder, og_tags, 1)
    return html_content.replace("</head>", f"    {og_tags}\n</head>", 1)


@app.get("/sw.js", include_in_schema=False)
async def get_service_worker():
    """Serves the root-scoped Service Worker for PWA installability and >=70% OS notifications."""
    sw_path = STATIC_DIR / "sw.js"
    return Response(
        content=sw_path.read_text(encoding="utf-8"),
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


@app.get("/og-image.png", include_in_schema=False)
async def get_default_og_image():
    """Returns a 1200x630 PNG preview image for the main Mostachar dashboard."""
    png_bytes = generate_og_image()
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/og-image-square.png", include_in_schema=False)
async def get_square_og_image():
    """Returns a 600x600 square PNG featuring the Mostachar mascot for compact link previews."""
    png_bytes = generate_square_og_image()
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/og-image/avis/{portal_id}.png", include_in_schema=False)
async def get_avis_og_image(portal_id: int, session: AsyncSession = Depends(get_db_session)):
    """Returns a 1200x630 PNG preview card for a specific avis/tender."""
    tender_info = await _resolve_tender_og_info(portal_id, session)
    png_bytes = generate_og_image(tender_info)
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=1800"},
    )


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt(request: Request) -> Response:
    """Allows indexing of public marketing/SEO pages on mostachar.ma; blocks mirror & private app routes."""
    eff_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].split(":")[0].strip().lower()
    if eff_host == "bergag.nexenflow.com":
        return Response(
            content="User-agent: *\nDisallow: /\n",
            media_type="text/plain; charset=utf-8",
            headers={"X-Robots-Tag": "noindex, nofollow"},
        )
    body = "\n".join([
        "User-agent: *",
        "Allow: /",
        "Allow: /ar/",
        "Allow: /decouvrir",
        "Allow: /secteurs",
        "Allow: /guides",
        "Allow: /contact",
        "Allow: /inscription",
        "Allow: /conditions",
        "Allow: /confidentialite",
        "Disallow: /app",
        "Disallow: /admin",
        "Disallow: /api",
        "Disallow: /pipeline",
        "Disallow: /radar",
        "Disallow: /chiffrage",
        "Disallow: /dossier",
        "Disallow: /profil",
        "Disallow: /abonnement",
        "Disallow: /tuner",
        "Disallow: /documents",
        "Disallow: /notifications",
        f"Sitemap: {CANONICAL_BASE}/sitemap.xml",
    ])
    return Response(content=body, media_type="text/plain; charset=utf-8")


@app.get("/llms.txt", include_in_schema=False)
async def llms_txt() -> Response:
    """Concise Markdown site summary for AI search engines and agentic browsers (llmstxt.org)."""
    lines = [
        "# Mostachar — Appels d'Offres & Bons de Commande Maroc",
        "",
        "> Plateforme éditée par NexenFlow pour recevoir des alertes par secteur, consulter",
        "> les résultats et prix attribués et préparer les dossiers de réponse aux marchés publics",
        "> au Maroc (appels d'offres ouverts et bons de commande issus de marchespublics.gov.ma).",
        "",
        "## Pages principales",
        "- [Accueil & Aperçu par secteur](https://mostachar.ma/): Connexion et démonstration interactive d'offres adaptées à votre secteur.",
        "- [Alertes & Fonctionnalités](https://mostachar.ma/decouvrir): Alertes quotidiennes, historique des acheteurs, prix attribués, cahier des charges (CPS), préparation de dossier, tarifs et FAQ.",
        "- [Secteurs](https://mostachar.ma/secteurs): Pages dédiées aux appels d'offres et bons de commande par secteur d'activité au Maroc.",
        "- [Guides Décret 2-22-431](https://mostachar.ma/guides): Guides pratiques (Art. 91 BDC, Art. 44 offre anormalement basse, pièces administratives, PMMP).",
        "- [Contact & Démonstration](https://mostachar.ma/contact): Démonstration gratuite, devis entreprise et accompagnement au Maroc (contact@mostachar.ma).",
        "- [Essai gratuit 30 jours](https://mostachar.ma/inscription): Création de compte sans carte bancaire.",
        "- [Conditions d'utilisation](https://mostachar.ma/conditions): Cadre légal et conditions du service.",
        "- [Confidentialité](https://mostachar.ma/confidentialite): Cloisonnement des données et protection des chiffrages clients.",
        "",
        "## Langues & Zone",
        "- Langues : Français (fr-MA), Arabe (ar-MA)",
        "- Zone couverte : Maroc (MA)",
        "- Référence réglementaire : Décret n° 2-22-431 relatif aux marchés publics (Art. 91 pour les bons de commande)",
    ]
    lines.extend(get_llms_extra_lines())
    return Response(
        content="\n".join(lines),
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml(request: Request) -> Response:
    """Canonical public sitemap covering FR, AR (with hreflang), sector hubs, guides, and trust pages."""
    parts = []
    for entry in get_sitemap_entries():
        alts = "".join(
            f'<xhtml:link rel="alternate" hreflang="{lang}" href="{href}"/>'
            for lang, href in entry.get("alternates", [])
        )
        lm = entry.get("lastmod") or SITEMAP_LASTMOD
        parts.append(f"<url><loc>{entry['loc']}</loc><lastmod>{lm}</lastmod>{alts}</url>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:xhtml="http://www.w3.org/1999/xhtml">'
        + "".join(parts)
        + "</urlset>"
    )
    return Response(
        content=xml,
        media_type="application/xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def render_quick_access_home(
    request: Request,
    session: AsyncSession,
    *,
    tender: Optional[int] = None,
    initial_lang: str = "fr",
    ar_page: Optional[Dict[str, Any]] = None,
    ar_guides: Optional[list] = None,
):
    """
    Interface 1 — Quick Access homepage (FR on `/`, AR RTL on `/ar/`).
    Redirects authenticated users straight to /app; otherwise serves animated sector showcase + login/signup access.
    """
    from src.api.auth import get_optional_current_user
    from src.api.routes.auth import (
        _fallback_showcase_offer,
        _list_public_signup_sectors,
        get_public_showcase_payload,
    )
    from src.api.routes.pages import STATIC_DIR, templates as page_templates

    if tender is not None:
        return RedirectResponse(url=f"/avis/{tender}", status_code=302)

    ssr_user = None
    if request.cookies.get("bergag_session") or request.headers.get("authorization"):
        ssr_user = await get_optional_current_user(
            request=request,
            authorization=request.headers.get("authorization"),
            bergag_session=request.cookies.get("bergag_session"),
            session=session,
        )
    if ssr_user is not None:
        return RedirectResponse(url="/app", status_code=302)

    public_sectors = _list_public_signup_sectors()
    default_sector = next(
        (s for s in public_sectors if s["id"] == "special_ai_hybrid"),
        public_sectors[0]
        if public_sectors
        else {
            "id": "special_ai_hybrid",
            "name": "Solutions Numériques & IA",
            "icon": "⚡",
            "icon_key": "sparkles",
            "tone": "emerald",
            "description": "Digital, logiciels, matériel IT & services",
        },
    )
    if os.environ.get("PYTEST_CURRENT_TEST") and get_db_session not in app.dependency_overrides:
        initial_showcase = {
            "sector": default_sector,
            "offer": _fallback_showcase_offer(default_sector),
        }
    else:
        try:
            initial_showcase = await get_public_showcase_payload(session, sector=default_sector["id"], lang=initial_lang)
        except Exception:
            initial_showcase = {
                "sector": default_sector,
                "offer": _fallback_showcase_offer(default_sector),
            }

    is_ar = initial_lang == "ar"
    return page_templates.TemplateResponse(
        request,
        "pages/quick_access.html",
        {
            "ssr_user": None,
            "active_nav": "home",
            "initial_lang": "ar" if is_ar else "fr",
            "html_lang": "ar" if is_ar else "fr",
            "html_dir": "rtl" if is_ar else None,
            "ar_page": ar_page,
            "ar_guides": ar_guides or [],
            "public_sectors": public_sectors,
            "initial_showcase": initial_showcase,
            "has_compiled_tailwind": (STATIC_DIR / "css" / "tailwind.min.css").exists(),
        },
    )


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_quick_access_home(
    request: Request,
    tender: Optional[int] = Query(default=None, description="Optional portal_id deep-link"),
    session: AsyncSession = Depends(get_db_session),
):
    return await render_quick_access_home(request, session, tender=tender, initial_lang="fr")


@app.get("/app", response_class=HTMLResponse)
@app.get("/offres", response_class=HTMLResponse)
@app.get("/offres/{subpath:path}", response_class=HTMLResponse)
async def serve_dashboard(
    request: Request,
    subpath: Optional[str] = None,
    tender: Optional[int] = Query(default=None, description="Optional portal_id for OG preview & deep-link"),
    session: AsyncSession = Depends(get_db_session),
):
    """Interface 3 — Authenticated Mostachar Workspace (noindex, dedicated application shell)."""
    from src.api.auth import get_optional_current_user
    from src.api.routes.pages import templates as page_templates

    base_url = _get_public_base_url(request)
    tender_info = await _resolve_tender_og_info(tender, session) if tender else None
    page_url = f"{base_url}/app?tender={tender}" if tender else f"{base_url}/app"
    og_tags = render_og_meta_tags(base_url, tender_info=tender_info, page_url=page_url)
    html_out = _inject_og_meta(load_dashboard_html(), og_tags)
    ssr_user = None
    if request.cookies.get("bergag_session") or request.headers.get("authorization"):
        ssr_user = await get_optional_current_user(
            request=request,
            authorization=request.headers.get("authorization"),
            bergag_session=request.cookies.get("bergag_session"),
            session=session,
        )
    if "<!-- EMAIL_VERIFICATION_BAR_PLACEHOLDER -->" in html_out:
        otp_bar_html = page_templates.env.get_template("partials/_email_verification_bar.html").render(
            request=request,
            ssr_user=ssr_user,
        )
        html_out = html_out.replace("<!-- EMAIL_VERIFICATION_BAR_PLACEHOLDER -->", otp_bar_html, 1)
    if ssr_user is not None and "<!-- AGENT_DRAWER_PLACEHOLDER -->" in html_out:
        drawer_html = page_templates.env.get_template("partials/agent_chat_drawer.html").render(
            request=request,
            ssr_user=ssr_user,
            portal_id=None,
            agent_default_closed=True,
        )
        html_out = html_out.replace("<!-- AGENT_DRAWER_PLACEHOLDER -->", drawer_html, 1)
    else:
        html_out = html_out.replace("<!-- AGENT_DRAWER_PLACEHOLDER -->", "", 1)
    return HTMLResponse(
        content=html_out,
        headers={"X-Robots-Tag": "noindex, nofollow"},
    )


@app.get("/avis/{portal_id}", response_class=HTMLResponse)
async def serve_avis_deep_link(
    portal_id: int,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    """Serves the dedicated full-page tender dossier with Open Graph tags and SSR user context."""
    from src.api.auth import get_optional_current_user
    from src.api.routes.pages import STATIC_DIR, templates as page_templates

    base_url = _get_public_base_url(request)
    tender_info = await _resolve_tender_og_info(portal_id, session)
    page_url = f"{base_url}/avis/{portal_id}"
    og_tags = render_og_meta_tags(base_url, tender_info=tender_info, page_url=page_url)
    ssr_user = await get_optional_current_user(
        request=request,
        authorization=request.headers.get("authorization"),
        bergag_session=request.cookies.get("bergag_session"),
        session=session,
    )
    bdc_caution_intel = None
    if tender_info is None or str(tender_info.get("source_type") or "bdc").lower() == "bdc":
        try:
            from src.engine.bdc_timing_analytics import get_bdc_caution_badge_for_portal
            bdc_caution_intel = await get_bdc_caution_badge_for_portal(session, portal_id)
        except Exception as e:
            logger.debug(f"BDC caution badge lookup skipped for #{portal_id}: {e}")
    return page_templates.TemplateResponse(
        request,
        "pages/avis_detail.html",
        {
            "active_nav": "feed",
            "portal_id": portal_id,
            "og_tags": og_tags,
            "ssr_user": ssr_user,
            "ssr_tender": tender_info,
            "bdc_caution_intel": bdc_caution_intel,
            "has_compiled_tailwind": (STATIC_DIR / "css" / "tailwind.min.css").exists(),
        },
    )
