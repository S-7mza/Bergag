import asyncio
import io
import logging
import mimetypes
import os
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import (
    User,
    build_content_disposition,
    create_file_access_token,
    get_current_user,
    get_file_download_user,
    require_role,
)
from src.database.session import get_db_session
from src.models.tender import AoDetail, Tender
from src.scraper.attachment_worker import AttachmentWorker
from src.scraper.client import PortalHttpClient
from src.scraper.detail_spider import DetailSpider

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["Tender Attachments & OCR"])

def _normalize_ao_dce_url(raw_url: Optional[str], ao_obj: Optional[AoDetail], pid: int) -> Optional[str]:
    """Normalizes Atexo DCE URLs (which often omit the leading slash) or constructs one from refConsultation."""
    if raw_url and str(raw_url).strip():
        u = str(raw_url).strip()
        if u.startswith("http"):
            return u
        if u.startswith("/"):
            return f"https://www.marchespublics.gov.ma{u}"
        return f"https://www.marchespublics.gov.ma/{u.lstrip('./')}"
    if ao_obj:
        ref_c = ao_obj.ref_consultation or (pid - 10_000_000_000 if pid > 10_000_000_000 else pid)
        org_a = ao_obj.org_acronyme or ""
        return (
            f"https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce"
            f"&refConsultation={ref_c}&orgAcronyme={org_a}"
        )
    return None


BROWSER_RENDERABLE_EXTS = {".pdf", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp", ".html", ".htm"}


def _build_attachment_files_payload(
    cache_file: Path,
    portal_id: int,
    portal_direct_url: Optional[str],
    file_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Inspects a cached consultation ZIP archive and returns Folder Discovery metadata for browser/Office viewing."""
    ft_suffix = f"&ft={quote(file_token)}" if file_token else ""
    files_list = []
    folder_names = set()
    try:
        with zipfile.ZipFile(cache_file, 'r') as zf:
            for member in zf.namelist():
                info = zf.getinfo(member)
                if info.is_dir() or member.startswith("__MACOSX") or member.endswith(".DS_Store"):
                    continue
                base_name = member.split('/')[-1]
                folder = '/'.join(member.split('/')[:-1]) if '/' in member else ""
                if folder:
                    folder_names.add(folder)
                ext = base_name.split('.')[-1].lower() if '.' in base_name else ""
                dot_ext = f".{ext}"
                is_cps = any(k in base_name.lower() for k in ["cps", "cahier", "prescriptions", "specifications", "reglement", "rc", "bpde"])
                is_browser = dot_ext in BROWSER_RENDERABLE_EXTS

                if dot_ext == ".pdf":
                    target_app, action_label, action_type, icon = "Navigateur (PDF)", "Ouvrir directement le PDF", "browser", "📄"
                elif dot_ext in (".docx", ".doc"):
                    target_app, action_label, action_type, icon = "Microsoft Word", "Ouvrir dans Microsoft Word", "word", "📝"
                elif dot_ext in (".xlsx", ".xls"):
                    target_app, action_label, action_type, icon = "Microsoft Excel", "Ouvrir dans Microsoft Excel", "excel", "📊"
                elif dot_ext in (".png", ".jpg", ".jpeg", ".svg", ".webp", ".tif", ".tiff"):
                    target_app, action_label, action_type, icon = "Navigateur (Image)", "Afficher l'image / OCR", "browser", "🖼️"
                elif dot_ext in (".zip", ".rar"):
                    target_app, action_label, action_type, icon = "Archive compressée", "Lire le contenu (OCR)", "archive", "📦"
                elif dot_ext == ".txt":
                    target_app, action_label, action_type, icon = "Navigateur (Texte)", "Lire directement", "browser", "📋"
                else:
                    target_app, action_label, action_type, icon = "Application associée", "Télécharger / Ouvrir", "generic", "📎"

                click_url = f"/api/tenders/{portal_id}/attachment/file?path={quote(member)}&inline={'true' if is_browser else 'false'}{ft_suffix}"
                files_list.append({
                    "filename": base_name,
                    "raw_path": member,
                    "folder": folder,
                    "extension": ext,
                    "size_bytes": info.file_size,
                    "size_formatted": f"{round(info.file_size / 1024, 1)} Ko" if info.file_size < 1048576 else f"{round(info.file_size / (1024 * 1024), 2)} Mo",
                    "is_cps": is_cps,
                    "is_browser_renderable": is_browser,
                    "target_app": target_app,
                    "action_label": action_label,
                    "action_type": action_type,
                    "icon": icon,
                    "click_url": click_url,
                    "direct_url": f"/api/tenders/{portal_id}/attachment/file?path={quote(member)}&inline=true{ft_suffix}",
                    "download_url": f"/api/tenders/{portal_id}/attachment/file?path={quote(member)}&inline=false{ft_suffix}",
                    "preview_url": f"/api/tenders/{portal_id}/attachment/text-preview?path={quote(member)}"
                })
    except Exception as e:
        logger.error(f"Error reading archive {cache_file}: {e}")

    archive_dl_url = f"/api/tenders/{portal_id}/attachment/download" + (f"?ft={quote(file_token)}" if file_token else "")
    return {
        "portal_id": portal_id,
        "available": True,
        "archive_size": cache_file.stat().st_size,
        "archive_size_formatted": f"{round(cache_file.stat().st_size / 1024, 1)} Ko" if cache_file.stat().st_size < 1048576 else f"{round(cache_file.stat().st_size / (1024 * 1024), 2)} Mo",
        "archive_download_url": archive_dl_url,
        "portal_direct_url": portal_direct_url,
        "folders": sorted(list(folder_names)),
        "file_count": len(files_list),
        "files": files_list
    }


@router.get("/tenders/{portal_id}/attachment/download")
async def download_tender_attachment(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_file_download_user),
):
    """
    Direct 1-click download of the complete consultation archive (.ZIP containing CPS, Bordereau, etc.).
    For BDC, proxies and caches from TGR. For AO, streams the cached/imported DCE ZIP if present,
    or redirects directly to the official Atexo DCE download page.
    """
    stmt = select(Tender).where(Tender.portal_id == portal_id)
    res = await session.execute(stmt)
    t = res.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    cache_dir = Path("data/attachments")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"tender_{portal_id}.zip"

    # 1. Return from disk cache (or auto-matched DCE inbox) if present
    if t_source == "ao" and (not cache_file.exists() or cache_file.stat().st_size == 0):
        from src.ingestion.ao.dce_inbox import scan_and_match_dce_for_tender

        ao_row_dl = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        matched_zip = scan_and_match_dce_for_tender(
            portal_id=portal_id,
            ref_consultation=ao_row_dl.ref_consultation if ao_row_dl else None,
            reference=t.reference,
        )
        if matched_zip and not t.attachment_available:
            t.attachment_available = True
            await session.commit()

    if cache_file.exists() and cache_file.stat().st_size > 0:
        zip_bytes = cache_file.read_bytes()
    elif t_source == "ao":
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        dce_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
        if dce_url:
            return RedirectResponse(url=dce_url)
        raise HTTPException(
            status_code=404,
            detail="Aucun lien DCE n'a été publié pour cet Appel d'Offres sur le portail Atexo."
        )
    else:
        # 2. BDC: Check if attachment_url is known; if not, discover it live via DetailSpider
        attachment_url = t.attachment_url
        if not attachment_url:
            client = PortalHttpClient()
            try:
                spider = DetailSpider(client)
                _, detail_data = await spider.fetch_detail(portal_id)
                attachment_url = detail_data.get("attachment_url")
                if attachment_url:
                    t.attachment_available = True
                    t.attachment_url = attachment_url
                    await session.commit()
            except Exception as e:
                logger.warning(f"Failed to auto-discover attachment URL for tender #{portal_id}: {e}")
            finally:
                await client.close()

        if not attachment_url:
            raise HTTPException(
                status_code=404,
                detail="Aucune pièce jointe (CPS / Avis) n'a été déposée par l'acheteur public pour cette consultation."
            )

        # 3. Stream binary directly through PortalHttpClient with active WAF session
        client = PortalHttpClient()
        try:
            raw_bytes = await client.download_binary(attachment_url)
            from src.scraper.attachment_worker import wrap_as_tender_zip
            zip_bytes = wrap_as_tender_zip(raw_bytes, fallback_stem=f"tender_{portal_id}")
            if not zip_bytes:
                raise HTTPException(
                    status_code=502,
                    detail="Le fichier reçu depuis TGR n'est ni une archive valide (.ZIP/.RAR) ni un document exploitable (.PDF/.DOC/.DOCX/Image)."
                )
            cache_file.write_bytes(zip_bytes)
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error downloading attachment for tender #{portal_id} from portal: {e}")
            raise HTTPException(
                status_code=502,
                detail=f"Échec de téléchargement du dossier depuis le portail TGR: {e}"
            )
        finally:
            await client.close()

    clean_ref = t.reference.replace('/', '-').replace(' ', '_')
    prefix = "Dossier_DCE_AO" if t_source == "ao" else "Dossier_CPS_BDC"
    filename = f"{prefix}_{portal_id}_{clean_ref}.zip"

    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": build_content_disposition("attachment", filename)}
    )


_OCR_PREWARM_TASKS: Dict[int, Any] = {}


def _archive_pdfs_already_cached(cache_file: Path) -> bool:
    """Returns True if every PDF inside cache_file has usable native text (cached immediately) or cached OCR."""
    from src.scraper.attachment_worker import AttachmentWorker

    worker = AttachmentWorker()
    try:
        has_pdf = False
        with zipfile.ZipFile(cache_file, "r") as zf:
            for member in zf.namelist():
                if member.startswith("__MACOSX") or member.endswith(".DS_Store") or member.endswith("/"):
                    continue
                if member.lower().endswith(".pdf"):
                    has_pdf = True
                    pdf_bytes = zf.read(member)
                    if worker._read_pdf_cache(pdf_bytes, member) is None:
                        # Try fast native-text-only extraction (zero OCR); digital PDFs cache immediately
                        ef = worker._extract_pdf(pdf_bytes, member, use_cache=True, allow_ocr=False)
                        if ef.is_scanned or not (ef.text or "").strip():
                            return False
        return has_pdf
    except Exception:
        return False


def schedule_background_attachment_extraction(
    portal_id: int,
    cache_file: Path,
    *,
    is_ao: bool = False,
) -> None:
    """Kicks off single-flight background PDF/OCR extraction only if any PDF is not yet cached."""
    import asyncio

    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if not cache_file.exists() or cache_file.stat().st_size == 0:
        return

    existing = _OCR_PREWARM_TASKS.get(portal_id)
    if existing is not None and not existing.done():
        return

    async def _run_prewarm():
        try:
            already_done = await asyncio.to_thread(_archive_pdfs_already_cached, cache_file)
            if not already_done:
                def _extract_sync():
                    worker = AttachmentWorker()
                    res = worker.extract_from_zip_bytes(cache_file.read_bytes(), archive_name=cache_file.name)
                    combined = (res.combined_text or "").strip()
                    if combined:
                        txt_dir = Path("data/attachments/extracted")
                        txt_dir.mkdir(parents=True, exist_ok=True)
                        (txt_dir / f"{int(portal_id)}.txt").write_text(combined, encoding="utf-8")

                await asyncio.to_thread(_extract_sync)

            if is_ao:
                try:
                    from src.ingestion.ao.dce_inbox import reclassify_ao_from_dce
                    await reclassify_ao_from_dce(int(portal_id), commit=True)
                except Exception as cls_err:
                    logger.debug(f"Background AO reclassify skipped for #{portal_id}: {cls_err}")

            # Immediately index & auto-embed into `dce_chunks` so the agent doesn't wait for first chat
            try:
                from src.database.session import async_session_factory
                from src.engine.agent.dce_store import index_cached_tender_into_dce_chunks

                async with async_session_factory() as idx_session:
                    await index_cached_tender_into_dce_chunks(idx_session, portal_id=int(portal_id), auto_commit=True)
            except Exception as idx_err:
                logger.debug(f"Background dce_chunks indexing skipped for #{portal_id}: {idx_err}")
        except Exception as err:
            logger.debug(f"Background OCR pre-warm skipped for #{portal_id}: {err}")
        finally:
            if _OCR_PREWARM_TASKS.get(portal_id) is task:
                _OCR_PREWARM_TASKS.pop(portal_id, None)

    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_run_prewarm())
        _OCR_PREWARM_TASKS[portal_id] = task
    except RuntimeError:
        pass


async def await_background_attachment_extraction(portal_id: int, timeout: float = 45.0) -> None:
    """Waits for any active background OCR pre-warm task on portal_id before reading/generating prompts."""
    import asyncio

    in_flight = _OCR_PREWARM_TASKS.get(portal_id)
    if in_flight is not None and not in_flight.done():
        try:
            await asyncio.wait_for(asyncio.shield(in_flight), timeout=timeout)
        except Exception as err:
            logger.debug(f"Waiting for background OCR on #{portal_id} ended early: {err}")


def _inspect_ocr_status_sync(cache_file: Path, *, is_running: bool = False) -> Dict[str, Any]:
    from src.scraper.attachment_worker import AttachmentWorker

    files_total = 0
    files_ready = 0
    pages_total = 0
    pages_read = 0
    chars_extracted = 0
    ocr_applied = False
    is_scanned = False

    worker = AttachmentWorker()
    try:
        with zipfile.ZipFile(cache_file, "r") as zf:
            for member in zf.namelist():
                if member.startswith("__MACOSX") or member.endswith(".DS_Store") or member.endswith("/"):
                    continue
                lower = member.lower()
                if not lower.endswith((".pdf", ".docx", ".doc", ".txt", ".csv", ".json", ".zip", ".rar", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp")):
                    continue
                files_total += 1
                if lower.endswith(".pdf"):
                    pdf_bytes = zf.read(member)
                    cached = worker._read_pdf_cache(pdf_bytes, member)
                    if cached is None:
                        if is_running:
                            is_scanned = True
                        else:
                            # Fast native-text pass: digital PDFs resolve directly without triggering OCR
                            native_ef = worker._extract_pdf(pdf_bytes, member, use_cache=True, allow_ocr=False)
                            if not native_ef.is_scanned and (native_ef.text or "").strip():
                                cached = native_ef
                            else:
                                is_scanned = True
                    if cached is not None and (cached.text or "").strip():
                        files_ready += 1
                        chars_extracted += len(cached.text.strip())
                        pages_total += int(getattr(cached, "pages_total", 0) or 0)
                        pages_read += int(getattr(cached, "pages_read", 0) or 0)
                        ocr_applied = ocr_applied or cached.ocr_applied
                        is_scanned = is_scanned or cached.is_scanned
                else:
                    files_ready += 1
    except Exception as err:
        logger.debug(f"OCR status inspection error for '{cache_file.name}': {err}")

    return {
        "files_total": files_total,
        "files_ready": files_ready,
        "pages_total": pages_total,
        "pages_read": pages_read,
        "chars_extracted": chars_extracted,
        "ocr_applied": ocr_applied,
        "is_scanned": is_scanned,
    }


_TGR_DOWNLOAD_TASKS: Dict[int, asyncio.Task] = {}
_TGR_DOWNLOAD_PROGRESS: Dict[int, Dict[str, Any]] = {}


def _ensure_background_tgr_download(
    portal_id: int,
    attachment_url: Optional[str],
    cache_file: Path,
    *,
    tenant_id: Any = None,
    user_id: Any = None,
    user_email: Optional[str] = None,
) -> asyncio.Task:
    """Start or reuse a deduplicated background TGR attachment stream so slow portal throttles never hit proxy timeouts."""
    existing = _TGR_DOWNLOAD_TASKS.get(portal_id)
    if existing is not None and not existing.done():
        return existing

    _TGR_DOWNLOAD_PROGRESS[portal_id] = {
        "status": "downloading",
        "bytes_read": 0,
        "total_bytes": 0,
        "download_pct": 5,
        "error": None,
    }

    async def _runner() -> None:
        from src.database.session import async_session_factory
        from src.scraper.attachment_worker import wrap_as_tender_zip

        client = PortalHttpClient(read_timeout_seconds=120.0)
        try:
            url = attachment_url
            if not url:
                spider = DetailSpider(client)
                _, detail_data = await spider.fetch_detail(portal_id)
                url = detail_data.get("attachment_url")
            if not url:
                _TGR_DOWNLOAD_PROGRESS[portal_id] = {
                    "status": "download_error",
                    "bytes_read": 0,
                    "total_bytes": 0,
                    "download_pct": 0,
                    "error": "Aucune pièce jointe disponible sur TGR pour cet avis.",
                }
                return

            def _on_prog(read_b: int, total_b: int) -> None:
                pct = int(min(98, max(5, round((read_b / total_b) * 100)))) if total_b > 0 else 25
                _TGR_DOWNLOAD_PROGRESS[portal_id] = {
                    "status": "downloading",
                    "bytes_read": read_b,
                    "total_bytes": total_b,
                    "download_pct": pct,
                    "error": None,
                }

            raw_bytes = await client.download_binary(url, on_progress=_on_prog)
            zip_bytes = wrap_as_tender_zip(raw_bytes, fallback_stem=f"tender_{portal_id}")
            if not zip_bytes:
                _TGR_DOWNLOAD_PROGRESS[portal_id] = {
                    "status": "download_error",
                    "bytes_read": len(raw_bytes),
                    "total_bytes": len(raw_bytes),
                    "download_pct": 0,
                    "error": "Le fichier reçu depuis TGR n'est pas une archive ou pièce exploitable.",
                }
                return

            tmp_file = cache_file.with_suffix(".zip.part")
            tmp_file.write_bytes(zip_bytes)
            tmp_file.replace(cache_file)
            try:
                async with async_session_factory() as db_s:
                    row = (await db_s.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
                    if row is not None:
                        row.attachment_available = True
                        if url and not row.attachment_url:
                            row.attachment_url = url
                        await db_s.commit()
            except Exception:
                pass
            _TGR_DOWNLOAD_PROGRESS.pop(portal_id, None)
            schedule_background_attachment_extraction(portal_id, cache_file)
            if tenant_id:
                try:
                    from src.services.workspace_activity import record_workspace_event_bg
                    asyncio.create_task(record_workspace_event_bg(
                        tenant_id=tenant_id,
                        portal_id=portal_id,
                        event_type="dce_downloaded",
                        label="DCE téléchargé depuis TGR",
                        user_id=user_id,
                        user_email=user_email,
                        meta={"size_bytes": len(zip_bytes)},
                    ))
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("Background TGR download failed for #%s: %s", portal_id, exc)
            _TGR_DOWNLOAD_PROGRESS[portal_id] = {
                "status": "download_error",
                "bytes_read": 0,
                "total_bytes": 0,
                "download_pct": 0,
                "error": f"Téléchargement TGR interrompu : {exc}",
            }
        finally:
            await client.close()
            _TGR_DOWNLOAD_TASKS.pop(portal_id, None)

    task = asyncio.create_task(_runner(), name=f"tgr-dl-{portal_id}")
    _TGR_DOWNLOAD_TASKS[portal_id] = task
    return task


@router.get("/tenders/{portal_id}/attachment/ocr-status")
async def get_tender_ocr_status(
    portal_id: int,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Reports live background TGR download and OCR/text-extraction readiness for a tender's cached .zip archive."""
    import asyncio
    from src.scraper.attachment_worker import HAS_TESSERACT

    cache_file = Path("data/attachments") / f"tender_{portal_id}.zip"
    if not cache_file.exists() or cache_file.stat().st_size == 0:
        dl_prog = _TGR_DOWNLOAD_PROGRESS.get(portal_id)
        if dl_prog:
            return {
                "portal_id": portal_id,
                "status": dl_prog.get("status", "downloading"),
                "has_zip": False,
                "bytes_read": dl_prog.get("bytes_read", 0),
                "total_bytes": dl_prog.get("total_bytes", 0),
                "download_pct": dl_prog.get("download_pct", 5),
                "error": dl_prog.get("error"),
                "files_total": 0,
                "files_ready": 0,
                "pages_total": 0,
                "pages_read": 0,
                "chars_extracted": 0,
                "ocr_applied": False,
                "ocr_available": HAS_TESSERACT,
            }
        return {
            "portal_id": portal_id,
            "status": "no_archive",
            "has_zip": False,
            "files_total": 0,
            "files_ready": 0,
            "pages_total": 0,
            "pages_read": 0,
            "chars_extracted": 0,
            "ocr_applied": False,
            "ocr_available": HAS_TESSERACT,
        }

    in_flight = _OCR_PREWARM_TASKS.get(portal_id)
    running = in_flight is not None and not in_flight.done()

    info = await asyncio.to_thread(_inspect_ocr_status_sync, cache_file, is_running=running)
    files_total = info["files_total"]
    files_ready = info["files_ready"]
    chars_extracted = info["chars_extracted"]
    ocr_applied = info["ocr_applied"]
    is_scanned = info["is_scanned"]

    if running:
        status = "running"
    elif files_total == 0:
        status = "empty"
    elif files_ready >= files_total:
        status = "ready"
    elif not HAS_TESSERACT:
        status = "needs_ocr_unavailable"
    else:
        schedule_background_attachment_extraction(portal_id, cache_file)
        status = "running"

    return {
        "portal_id": portal_id,
        "status": status,
        "has_zip": True,
        "files_total": files_total,
        "files_ready": files_ready,
        "pages_total": info.get("pages_total", 0),
        "pages_read": info.get("pages_read", 0),
        "chars_extracted": chars_extracted,
        "ocr_applied": ocr_applied,
        "is_scanned": is_scanned,
        "ocr_available": HAS_TESSERACT,
    }


@router.post("/tenders/{portal_id}/attachment/upload")
async def upload_tender_attachment_archive(
    portal_id: int,
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Imports a consultation archive (.ZIP, e.g. AO DCE downloaded from Atexo) into local cache,
    enabling full Folder Discovery, inline PDF/image visualization, and OCR text preview just like Avis.
    """
    t = (await session.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    cache_dir = Path("data/attachments")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"tender_{portal_id}.zip"
    tmp_file = cache_dir / f".upload_tender_{portal_id}_{os.getpid()}.tmp"

    total_written = 0
    try:
        with tmp_file.open("wb") as out_fh:
            while True:
                chunk = await file.read(1024 * 1024)  # 1 MB streaming chunks (prevents RAM/OOM spikes)
                if not chunk:
                    break
                total_written += len(chunk)
                await asyncio.to_thread(out_fh.write, chunk)
        if total_written <= 0 or not await asyncio.to_thread(zipfile.is_zipfile, tmp_file):
            tmp_file.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="Le fichier importé doit être une archive .ZIP valide (DCE).")
        await asyncio.to_thread(tmp_file.replace, cache_file)
    except HTTPException:
        raise
    except Exception as exc:
        tmp_file.unlink(missing_ok=True)
        logger.exception("[AttachmentUpload] failed streaming ZIP for portal_id=%s: %s", portal_id, exc)
        raise HTTPException(status_code=500, detail="Erreur lors de l'enregistrement de l'archive .ZIP.")

    t.attachment_available = True
    await session.commit()

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    portal_direct_url = None
    if t_source == "ao":
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        if ao_row:
            from datetime import datetime as _dt, timezone as _tz
            ao_row.dce_status = "downloaded_cached"
            ao_row.dce_file_size = int(total_written)
            ao_row.dce_last_error = None
            ao_row.dce_updated_at = _dt.now(_tz.utc)
            await session.commit()
        portal_direct_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
    elif t.attachment_url:
        portal_direct_url = f"https://www.marchespublics.gov.ma{t.attachment_url}"

    # NEVER block the HTTP upload response on synchronous Tesseract OCR of scanned AO PDFs.
    # Background task extracts + caches text, reclassifies AO contract type, and indexes dce_chunks.
    schedule_background_attachment_extraction(portal_id, cache_file, is_ao=(t_source == "ao"))
    ft = create_file_access_token(user.email, user.role, portal_id)
    payload = _build_attachment_files_payload(cache_file, portal_id, portal_direct_url, file_token=ft)
    try:
        from src.services.workspace_activity import record_workspace_event
        n_files = len(payload.get("files") or [])
        fname = (file.filename or "archive.zip")[:80]
        await record_workspace_event(
            session,
            tenant_id=user.tenant_id,
            portal_id=portal_id,
            event_type="zip_uploaded",
            label=f"Archive ZIP importée ({n_files} fichier{'s' if n_files > 1 else ''})",
            user_id=getattr(user, "id", None),
            user_email=getattr(user, "email", None),
            step_url=f"/ao/{portal_id}" if t_source == "ao" else f"/avis/{portal_id}",
            meta={"filename": fname, "file_count": n_files, "size_bytes": int(total_written)},
            commit=True,
        )
    except Exception:
        pass
    return payload


@router.get("/tenders/{portal_id}/attachment/download-status")
async def get_ao_dce_download_status(
    portal_id: int,
    user: User = Depends(require_role(["admin", "analyst", "viewer"])),
) -> Dict[str, Any]:
    """Returns live step-by-step progress of an active or recent Playwright AO DCE download."""
    from src.ingestion.ao.dce_downloader import get_download_progress

    return get_download_progress(portal_id)


@router.post("/tenders/{portal_id}/attachment/auto-download")
async def auto_download_ao_dce(
    portal_id: int,
    interactive: bool = Query(False, description="Open visible Playwright browser for manual verification fallback"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    One-click Playwright persistent-context DCE downloader for Appels d'Offres.
    Uses saved real company profile (no hardcoded PII, no anti-bot evasion).
    """
    from src.ingestion.ao.dce_downloader import download_ao_dce_with_playwright

    t = (await session.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
    dce_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
    if not dce_url:
        return {
            "portal_id": portal_id,
            "available": False,
            "download_status": "error",
            "message": "Aucun lien DCE Atexo trouvé pour cet Appel d'Offres.",
            "files": [],
        }

    result = await download_ao_dce_with_playwright(
        portal_id=portal_id,
        dce_url=dce_url,
        interactive_fallback=interactive,
    )
    if result.status in ("downloaded", "already_cached") and result.file_path:
        cache_file = Path(result.file_path)
        if not t.attachment_available:
            t.attachment_available = True
            await session.commit()
        ft = create_file_access_token(user.email, user.role, portal_id)
        payload = _build_attachment_files_payload(cache_file, portal_id, dce_url, file_token=ft)
        payload["download_status"] = result.status
        payload["sha256"] = result.sha256
        payload["size_bytes"] = result.size_bytes
        try:
            from src.services.workspace_activity import record_workspace_event
            n_files = len(payload.get("files") or [])
            await record_workspace_event(
                session,
                tenant_id=user.tenant_id,
                portal_id=portal_id,
                event_type="dce_downloaded",
                label=f"DCE téléchargé automatiquement ({n_files} fichier{'s' if n_files > 1 else ''})",
                user_id=getattr(user, "id", None),
                user_email=getattr(user, "email", None),
                step_url=f"/ao/{portal_id}",
                meta={"file_count": n_files, "size_bytes": result.size_bytes},
                dedupe_seconds=120,
                commit=True,
            )
        except Exception:
            pass
        return payload

    return {
        "portal_id": portal_id,
        "available": False,
        "is_ao_dce": True,
        "dce_url": dce_url,
        "download_status": result.status,
        "message": result.error_message or "Téléchargement DCE impossible automatiquement.",
        "files": [],
    }


@router.post("/tenders/{portal_id}/attachment/fetch-server")
async def fetch_single_tender_attachment_on_server(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Loads a specific consultation's .ZIP archive onto the server:
    - For BDC: downloads directly from TGR into data/attachments/tender_{portal_id}.zip.
    - For AO: checks data/dce_inbox/ (and DCE_INBOX_DIR) to bind a matching DCE .zip if present.
    Returns the Folder Discovery payload so the UI displays PDFs/Word/Excel immediately.
    """
    t = (await session.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    cache_dir = Path("data/attachments")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"tender_{portal_id}.zip"

    portal_direct_url = None
    if t_source == "ao":
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        portal_direct_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
        if not cache_file.exists() or cache_file.stat().st_size == 0:
            from src.ingestion.ao.dce_inbox import scan_and_match_dce_for_tender
            from src.ingestion.ao.spider import AO_PORTAL_ID_OFFSET
            ref_c = (
                ao_row.ref_consultation
                if ao_row and ao_row.ref_consultation
                else (portal_id - AO_PORTAL_ID_OFFSET if portal_id > AO_PORTAL_ID_OFFSET else portal_id)
            )
            matched = scan_and_match_dce_for_tender(portal_id=portal_id, ref_consultation=ref_c, reference=t.reference)
            if not matched:
                return {
                    "portal_id": portal_id,
                    "available": False,
                    "is_ao_dce": True,
                    "dce_url": portal_direct_url,
                    "message": "Aucun .zip correspondant trouvé dans data/dce_inbox/ (Atexo bloque le téléchargement robotisé via HTTP 433). Téléchargez le DCE via Atexo ou déposez le .zip ici.",
                    "files": [],
                }
        t.attachment_available = True
        await session.commit()
    else:
        if not cache_file.exists() or cache_file.stat().st_size == 0:
            try:
                from src.services.workspace_activity import record_workspace_event
                await record_workspace_event(
                    session,
                    tenant_id=user.tenant_id,
                    portal_id=portal_id,
                    event_type="dce_download_started",
                    label="Téléchargement DCE lancé (TGR)",
                    user_id=getattr(user, "id", None),
                    user_email=getattr(user, "email", None),
                    step_url=f"/ao/{portal_id}" if (getattr(t, "source_type", "bdc") or "bdc").lower() == "ao" else f"/avis/{portal_id}",
                    dedupe_seconds=120,
                    commit=True,
                )
            except Exception:
                pass
            task = _ensure_background_tgr_download(
                portal_id,
                t.attachment_url,
                cache_file,
                tenant_id=user.tenant_id,
                user_id=getattr(user, "id", None),
                user_email=getattr(user, "email", None),
            )
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=8.0)
            except asyncio.TimeoutError:
                prog = _TGR_DOWNLOAD_PROGRESS.get(portal_id) or {"bytes_read": 0, "total_bytes": 0, "download_pct": 10}
                return {
                    "portal_id": portal_id,
                    "available": False,
                    "downloading": True,
                    "status": "downloading",
                    "bytes_read": prog.get("bytes_read", 0),
                    "total_bytes": prog.get("total_bytes", 0),
                    "download_pct": prog.get("download_pct", 10),
                    "files": [],
                }
            if not cache_file.exists() or cache_file.stat().st_size == 0:
                err_prog = _TGR_DOWNLOAD_PROGRESS.get(portal_id) or {}
                raise HTTPException(
                    status_code=502,
                    detail=err_prog.get("error") or "Impossible de récupérer les pièces depuis TGR.",
                )
        portal_direct_url = f"https://www.marchespublics.gov.ma{t.attachment_url}" if t.attachment_url else None

    schedule_background_attachment_extraction(portal_id, cache_file)
    ft = create_file_access_token(user.email, user.role, portal_id)
    return _build_attachment_files_payload(cache_file, portal_id, portal_direct_url, file_token=ft)


@router.get("/tenders/{portal_id}/attachment/files")
async def get_tender_attachment_files(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    Inspects the consultation archive and lists all documents (CPS PDF, Bordereau, RC, Avis).
    Works identically for BDC and cached/imported AO DCE archives.
    """
    stmt = select(Tender).where(Tender.portal_id == portal_id)
    res = await session.execute(stmt)
    t = res.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    t_source = getattr(t, "source_type", "bdc") or "bdc"
    cache_dir = Path("data/attachments")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"tender_{portal_id}.zip"

    portal_direct_url = None
    ao_row = None
    if t_source == "ao":
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        portal_direct_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
        if not cache_file.exists() or cache_file.stat().st_size == 0:
            from src.ingestion.ao.dce_inbox import scan_and_match_dce_for_tender

            matched_zip = scan_and_match_dce_for_tender(
                portal_id=portal_id,
                ref_consultation=ao_row.ref_consultation if ao_row else None,
                reference=t.reference,
            )
            if matched_zip and not t.attachment_available:
                t.attachment_available = True
                await session.commit()
    elif t.attachment_url:
        portal_direct_url = f"https://www.marchespublics.gov.ma{t.attachment_url}"

    if not cache_file.exists() or cache_file.stat().st_size == 0:
        if t_source == "ao":
            return {
                "portal_id": portal_id,
                "available": False,
                "is_ao_dce": True,
                "dce_url": portal_direct_url,
                "message": "Atexo protège le téléchargement automatisé du DCE (HTTP 433). Téléchargez le DCE .ZIP depuis Atexo ou déposez-le dans data/dce_inbox/ (ou glissez-le ici) pour activer la visualisation directe.",
                "files": []
            }
        if not t.attachment_url and not t.attachment_available:
            return {
                "portal_id": portal_id,
                "available": False,
                "message": "Aucune pièce jointe disponible pour cette consultation.",
                "files": []
            }
        # Pre-fetch and cache BDC archive (bounded to 12s so portal WAF never causes 524)
        import asyncio
        client = PortalHttpClient()
        try:
            async def _fetch_bdc_archive():
                attachment_url = t.attachment_url
                if not attachment_url:
                    spider = DetailSpider(client)
                    _, detail_data = await spider.fetch_detail(portal_id)
                    attachment_url = detail_data.get("attachment_url")
                    if attachment_url:
                        t.attachment_available = True
                        t.attachment_url = attachment_url
                        await session.commit()
                if attachment_url:
                    from src.scraper.attachment_worker import wrap_as_tender_zip
                    raw_bytes = await client.download_binary(attachment_url)
                    zip_bytes = wrap_as_tender_zip(raw_bytes, fallback_stem=f"tender_{portal_id}")
                    if zip_bytes:
                        cache_file.write_bytes(zip_bytes)

            await asyncio.wait_for(_fetch_bdc_archive(), timeout=12.0)
        except Exception as e:
            if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
                err_detail = "Délai dépassé (> 12 s) lors de la récupération sur marchespublics.gov.ma."
            else:
                err_detail = str(e).strip() or type(e).__name__
            logger.warning(f"Could not fetch attachment archive for #{portal_id}: {err_detail}")
            return {
                "portal_id": portal_id,
                "available": False,
                "message": f"Dossier non téléchargeable : {err_detail}",
                "files": []
            }
        finally:
            await client.close()

    if not cache_file.exists() or cache_file.stat().st_size == 0:
        return {
            "portal_id": portal_id,
            "available": False,
            "message": "Archive vide ou introuvable.",
            "files": []
        }

    schedule_background_attachment_extraction(portal_id, cache_file)
    ft = create_file_access_token(user.email, user.role, portal_id)
    return _build_attachment_files_payload(cache_file, portal_id, portal_direct_url, file_token=ft)

@router.get("/tenders/{portal_id}/attachment/file-token")
async def get_attachment_file_token(
    portal_id: int,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Issues a short-lived (300s) HMAC token strictly scoped to file access for this tender."""
    return {
        "ft": create_file_access_token(user.email, user.role, portal_id, ttl_seconds=300),
        "expires_in": 300,
    }


@router.get("/tenders/{portal_id}/attachment/file")
async def stream_tender_attachment_single_file(
    portal_id: int,
    path: str = Query(..., description="Internal path of the document inside the ZIP archive"),
    inline: bool = Query(True, description="Whether to view file in browser (inline) or download as attachment"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_file_download_user),
):
    """
    Extracts and streams a single file (e.g. CPS PDF, Word docx) directly from the archive.
    - PDF / TXT / Images: served inline for instant 1-click opening in browser tabs.
    - Word / Excel / Office: served with native application MIME types so clicking triggers Microsoft Word/Excel desktop application.
    """
    cache_dir = Path("data/attachments")
    cache_file = cache_dir / f"tender_{portal_id}.zip"

    # If not cached, trigger archive download first
    if not cache_file.exists():
        await download_tender_attachment(portal_id=portal_id, session=session, user=user)

    if not cache_file.exists():
        raise HTTPException(status_code=404, detail="Archive de consultation introuvable.")

    import asyncio

    def _read_zip_member_sync() -> bytes:
        with zipfile.ZipFile(cache_file, 'r') as zf:
            matching_names = [n for n in zf.namelist() if n == path or n.endswith(path) or path.endswith(n)]
            if not matching_names:
                raise KeyError(path)
            return zf.read(matching_names[0])

    try:
        file_bytes = await asyncio.to_thread(_read_zip_member_sync)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Fichier '{path}' introuvable dans l'archive.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur d'extraction du document: {e}")

    filename = path.split('/')[-1]
    ext = ('.' + filename.split('.')[-1].lower()) if '.' in filename else ""
    
    OFFICE_MIMES = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".doc": "application/msword",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xls": "application/vnd.ms-excel",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".ppt": "application/vnd.ms-powerpoint",
        ".txt": "text/plain; charset=utf-8",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".svg": "image/svg+xml",
    }
    BROWSER_RENDERABLE_EXTS = {".pdf", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp", ".html", ".htm"}

    mime_type = OFFICE_MIMES.get(ext)
    if not mime_type:
        mime_type, _ = mimetypes.guess_type(filename)
        mime_type = mime_type or "application/octet-stream"

    # For browser-renderable files, respect inline parameter.
    # For Word/Excel, force attachment so browser hands off to Microsoft Word/Excel!
    if inline and ext in BROWSER_RENDERABLE_EXTS:
        disposition_type = "inline"
    else:
        disposition_type = "attachment"

    resp_headers = {"Content-Disposition": build_content_disposition(disposition_type, filename)}
    if disposition_type == "inline" and ext in {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".txt"}:
        # Allow same-origin modal iframe preview on /avis and /ao while keeping DENY globally
        resp_headers["X-Frame-Options"] = "SAMEORIGIN"

    return Response(
        content=file_bytes,
        media_type=mime_type,
        headers=resp_headers,
    )

@router.get("/tenders/{portal_id}/jal-pdf")
async def stream_tender_jal_pdf(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_file_download_user),
) -> Response:
    """Serve the archived official JAL result PDF same-origin for inline popup preview.

    Falls back to redirecting to the official TGR `source_url` if no local PDF archive exists.
    """
    from fastapi.responses import RedirectResponse
    from src.models.tender import AoAwardLot, AoJalExtraction, Tender

    tender = (await session.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    lookup_ids = [int(portal_id)]
    if tender is not None and getattr(tender, "canonical_tender_id", None):
        cid = int(tender.canonical_tender_id)
        if cid not in lookup_ids:
            lookup_ids.append(cid)

    jal_row = (
        await session.execute(
            select(AoJalExtraction.pdf_local_path, AoJalExtraction.source_url)
            .where(AoJalExtraction.tender_id.in_(lookup_ids))
            .order_by(AoJalExtraction.anchor_verified.desc(), AoJalExtraction.created_at.desc())
            .limit(1)
        )
    ).first()
    local_path_str = jal_row[0] if jal_row else None
    source_url = jal_row[1] if jal_row else None
    if not source_url:
        lot_src = (
            await session.execute(
                select(AoAwardLot.source_url)
                .where(AoAwardLot.tender_id.in_(lookup_ids), AoAwardLot.source_url.isnot(None))
                .limit(1)
            )
        ).scalar_one_or_none()
        source_url = lot_src

    if local_path_str:
        p = Path(local_path_str)
        if not p.is_absolute():
            p = Path(".") / p
        if p.exists() and p.is_file():
            ext = p.suffix.lower() or ".pdf"
            mime_type = "application/pdf" if ext == ".pdf" else (mimetypes.guess_type(p.name)[0] or "application/octet-stream")
            headers = {
                "Content-Disposition": build_content_disposition("inline", p.name),
                "X-Frame-Options": "SAMEORIGIN",
            }
            return Response(content=p.read_bytes(), media_type=mime_type, headers=headers)

    if source_url and source_url.startswith(("http://", "https://")):
        return RedirectResponse(url=source_url, status_code=302)
    raise HTTPException(status_code=404, detail="Aucun avis PDF archivé pour cette consultation.")


def _build_page_blocks(page_text: str) -> List[Dict[str, str]]:
    """Faithfully groups raw OCR/native lines into heading, bullet, and paragraph blocks without mutating words."""
    import re

    blocks: List[Dict[str, str]] = []
    para_lines: List[str] = []

    def _flush_para() -> None:
        if para_lines:
            joined = " ".join(ln.strip() for ln in para_lines if ln.strip())
            if joined:
                blocks.append({"type": "paragraph", "text": joined})
            para_lines.clear()

    heading_re = re.compile(
        r"^(?:[A-Z]\.|ARTICLE\s+\d+|CHAPITRE\s+\d+|PHASE\s+\d+|LOT\s+\d+|N°\s*\d|AVIS\s+D['’]|OBJET\s*:)",
        re.IGNORECASE,
    )
    bullet_re = re.compile(r"^(?:[-•▪*●]\s+|\d{1,2}[.)]\s+)")

    for raw_line in (page_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            _flush_para()
            continue
        is_short_caps = (
            4 <= len(line) <= 95
            and any(c.isalpha() for c in line)
            and line.upper() == line
            and not bullet_re.match(line)
        )
        if heading_re.match(line) or is_short_caps:
            _flush_para()
            blocks.append({"type": "heading", "text": line})
        elif bullet_re.match(line):
            _flush_para()
            blocks.append({"type": "bullet", "text": line})
        else:
            para_lines.append(line)
    _flush_para()
    return blocks


def _split_text_into_pages(text: str) -> List[Dict[str, Any]]:
    """Splits AttachmentWorker output on '--- Page N ---' markers while preserving exact page text."""
    import re

    raw = text or ""
    marker_re = re.compile(r"(?:^|\n)---\s*Page\s+(\d+)\s*---\s*\n?", re.IGNORECASE)
    matches = list(marker_re.finditer(raw))
    if not matches:
        clean = raw.strip()
        if not clean:
            return []
        return [{
            "page_no": 1,
            "text": clean,
            "char_count": len(clean),
            "blocks": _build_page_blocks(clean),
        }]

    pages: List[Dict[str, Any]] = []
    for idx, m in enumerate(matches):
        page_no = int(m.group(1))
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
        body = raw[start:end].strip()
        pages.append({
            "page_no": page_no,
            "text": body,
            "char_count": len(body),
            "blocks": _build_page_blocks(body),
        })
    return pages


def _detect_ocr_verification_alerts(
    pages: List[Dict[str, Any]],
    *,
    is_scanned: bool,
    has_tables: bool,
) -> List[Dict[str, Any]]:
    """Returns impact-sorted deterministic verification flags with page pointers (no hallucinated fixes)."""
    import re

    alerts: List[Dict[str, Any]] = []
    seen: set[str] = set()

    def _add(priority: str, code: str, label: str, detail: str, page_no: Optional[int]) -> None:
        if code in seen:
            return
        seen.add(code)
        alerts.append({
            "priority": priority,
            "code": code,
            "label": label,
            "detail": detail,
            "page_no": page_no,
        })

    for pg in pages:
        pno = int(pg.get("page_no") or 1)
        txt = pg.get("text") or ""

        m_date = re.search(r"\b(\d{1,2}\s*/\s*\d{1,2}\s*/\s*\d{1,3})(?!\d)", txt)
        if m_date:
            _add(
                "critical",
                "ambiguous_date",
                "Date incomplète à vérifier",
                f"Extrait lu : « {m_date.group(1)} » — vérifiez l'année/date exacte sur le scan.",
                pno,
            )

        m_ref = re.search(r"\b(\d{1,4}\s*//\s*\d{2,4})\b", txt)
        if m_ref:
            _add(
                "critical",
                "double_slash_ref",
                "Référence incertaine (//)",
                f"Référence lue : « {m_ref.group(1)} » — vérifiez le séparateur sur l'original.",
                pno,
            )

        if re.search(r"(bureau\s+d['’]ordre|dépôt\s+physique|caution\s+(?:provisoire|définitive))", txt, re.IGNORECASE):
            _add(
                "high",
                "caution_procedure",
                "Caution / dépôt physique mentionné",
                "Séparez la soumission électronique du dépôt de la caution et vérifiez le libellé exact sur le scan.",
                pno,
            )

        if re.search(r"(travaux.{0,120}(?:estim[ée]|indicati)|(?:estim[ée]|indicati).{0,120}travaux)", txt, re.IGNORECASE) and re.search(r"\b\d[\d\s.,]{5,}\s*(?:dh|dhs|mad)", txt, re.IGNORECASE):
            _add(
                "high",
                "works_estimate",
                "Estimation indicative des travaux",
                "Ne pas confondre un montant estimatif de travaux avec le prix/honoraires de la prestation.",
                pno,
            )

        if is_scanned and not has_tables and re.search(r"\b(forfait|qt[ée]|quantit[ée]|désignation|prix\s+unitaire|bordereau)\b", txt, re.IGNORECASE):
            _add(
                "high",
                "flattened_table",
                "Tableau détecté à plat",
                "Vérifiez l'alignement des lignes, unités et quantités directement sur l'image originale.",
                pno,
            )

        if is_scanned and re.search(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}|www\.[a-zA-Z0-9.-]+|\+?\d{2,3}[\s.-]?\d{2}[\s.-]?\d{2}[\s.-]?\d{2})", txt):
            _add(
                "medium",
                "ocr_contacts",
                "Coordonnées extraites par OCR",
                "Vérifiez emails, URL et téléphones visuellement avant de les contacter.",
                pno,
            )

    order = {"critical": 0, "high": 1, "medium": 2}
    alerts.sort(key=lambda a: order.get(a["priority"], 9))
    return alerts


@router.get("/tenders/{portal_id}/attachment/text-preview")
async def get_attachment_document_text_preview(
    portal_id: int,
    path: str = Query(..., description="Document path inside the ZIP archive"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    Extracts text and tabular specifications from documents (.docx, .doc, .pdf, .txt)
    allowing instant browser preview without requiring Microsoft Word or desktop applications.
    """
    cache_dir = Path("data/attachments")
    cache_file = cache_dir / f"tender_{portal_id}.zip"

    if not cache_file.exists():
        await download_tender_attachment(portal_id=portal_id, session=session)

    if not cache_file.exists():
        raise HTTPException(status_code=404, detail="Archive introuvable.")

    try:
        with zipfile.ZipFile(cache_file, 'r') as zf:
            matching_names = [n for n in zf.namelist() if n == path or n.endswith(path) or path.endswith(n)]
            if not matching_names:
                raise HTTPException(status_code=404, detail=f"Fichier '{path}' introuvable dans l'archive.")
            target_name = matching_names[0]
            file_bytes = zf.read(target_name)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur d'extraction: {e}")

    filename = target_name.split('/')[-1]
    ext = filename.split('.')[-1].lower() if '.' in filename else ""
    dot_ext = f".{ext}"
    is_browser = dot_ext in BROWSER_RENDERABLE_EXTS

    import asyncio
    in_flight = _OCR_PREWARM_TASKS.get(portal_id)
    if in_flight is not None and not in_flight.done():
        try:
            await asyncio.wait_for(asyncio.shield(in_flight), timeout=45.0)
        except Exception:
            pass

    def _extract_single():
        worker = AttachmentWorker()
        return worker.extract_single_bytes(file_bytes, filename)

    ef = await asyncio.to_thread(_extract_single)
    if ef is None:
        raise HTTPException(status_code=400, detail=f"Format .{ext} non prévisualisable en mode texte.")

    clipped_text = ef.text[:35000]  # Up to 35k chars for instant reading
    pages = _split_text_into_pages(clipped_text)
    tables_out = ef.tables[:15] if ef.tables else []
    alerts = _detect_ocr_verification_alerts(
        pages,
        is_scanned=bool(ef.is_scanned),
        has_tables=bool(tables_out),
    )
    ft = create_file_access_token(user.email, user.role, portal_id)
    file_url = f"/api/tenders/{portal_id}/attachment/file?path={quote(target_name)}&inline={'true' if is_browser else 'false'}&ft={quote(ft)}"

    return {
        "portal_id": portal_id,
        "filename": filename,
        "raw_path": target_name,
        "extension": ext,
        "is_scanned": ef.is_scanned,
        "ocr_applied": ef.ocr_applied,
        "reader": getattr(ef, "reader", None) or ("tesseract" if ef.ocr_applied else "native"),
        "parse_status": getattr(ef, "parse_status", "PARSED"),
        "pages_total": int(getattr(ef, "pages_total", 0) or len(pages)),
        "pages_read": int(getattr(ef, "pages_read", 0) or len(pages)),
        "is_browser_renderable": is_browser,
        "file_url": file_url,
        "text": clipped_text,
        "text_length": len(ef.text),
        "pages": pages,
        "tables": tables_out,
        "alerts": alerts,
    }


def _abs_tgr_url(raw_url: str) -> str:
    u = (raw_url or "").strip()
    if not u:
        return ""
    if u.startswith(("http://", "https://")):
        return u
    return f"https://www.marchespublics.gov.ma{u if u.startswith('/') else '/' + u}"


def _classify_download_url(raw_url: str) -> tuple[str, str]:
    low = (raw_url or "").lower()
    if "annulation" in low or "/annul" in low:
        return "annulation", "Avis d'annulation"
    if any(k in low for k in ("rectif", "additif", "modif", "erratum")):
        return "rectificatif", "Avis rectificatif"
    return "avis_cps", "Avis / CPS"


def _fmt_iso_fr(raw_val: Optional[str]) -> str:
    if not raw_val:
        return "—"
    from datetime import datetime as _dt
    s = str(raw_val).strip()
    try:
        d = _dt.fromisoformat(s.replace("Z", "+00:00"))
        return d.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return s[:40]


def _fmt_mad_fr(raw_val: Optional[str]) -> str:
    if not raw_val:
        return "—"
    try:
        v = float(str(raw_val).replace(" ", "").replace(",", "."))
        return f"{v:,.0f} DH".replace(",", " ")
    except ValueError:
        return str(raw_val)[:32]


def _format_change_event(
    field_name: str,
    old_val: Optional[str],
    new_val: Optional[str],
    detected_at: Any,
) -> Dict[str, Any]:
    from datetime import datetime as _dt
    fn = (field_name or "").strip().lower()
    old_s = (old_val or "").strip() or None
    new_s = (new_val or "").strip() or None
    is_minor_tz_shift = False
    tone = "slate"
    label = fn
    old_disp = old_s or "—"
    new_disp = new_s or "—"
    doc_url = None
    doc_kind = None

    if fn == "deadline_at":
        label = "Date limite modifiée"
        old_disp = _fmt_iso_fr(old_s)
        new_disp = _fmt_iso_fr(new_s)
        tone = "amber"
        try:
            d1 = _dt.fromisoformat((old_s or "").replace("Z", "+00:00"))
            d2 = _dt.fromisoformat((new_s or "").replace("Z", "+00:00"))
            diff_sec = abs((d2 - d1).total_seconds())
            if diff_sec <= 3660:
                is_minor_tz_shift = True
                label = "Décalage horaire mineur (≤ 1h)"
                tone = "slate"
            elif d2 > d1:
                days = max(1, int(round(diff_sec / 86400.0)))
                label = f"Date limite reportée (+{days}j)" if diff_sec >= 43200 else "Date limite reportée"
        except ValueError:
            pass
    elif fn == "annulation_url":
        label = "Avis d'annulation publié"
        tone = "rose"
        doc_kind = "annulation"
        doc_url = _abs_tgr_url(new_s or "") or None
        old_disp = "—"
        new_disp = "Voir document"
    elif fn == "attachment_url":
        k_new, lbl_new = _classify_download_url(new_s or "")
        doc_kind = k_new
        doc_url = _abs_tgr_url(new_s or "") or None
        if k_new == "annulation":
            label = "Pièce d'annulation ajoutée"
            tone = "rose"
        elif k_new == "rectificatif":
            label = "Avis rectificatif ajouté"
            tone = "amber"
        elif not old_s:
            label = "Pièce jointe ajoutée"
            tone = "indigo"
        else:
            label = "Pièce jointe mise à jour"
            tone = "indigo"
        old_disp = "Ancienne pièce" if old_s else "—"
        new_disp = lbl_new if new_s else "Supprimée"
    elif fn == "line_item_count":
        label = "Bordereau (lignes) modifié"
        tone = "amber"
        old_disp = f"{old_s} ligne(s)" if old_s else "—"
        new_disp = f"{new_s} ligne(s)" if new_s else "—"
    elif fn == "estimation_mad":
        label = "Estimation MO modifiée"
        tone = "indigo"
        old_disp = _fmt_mad_fr(old_s)
        new_disp = _fmt_mad_fr(new_s)
    elif fn == "caution_provisoire_mad":
        label = "Caution provisoire modifiée"
        tone = "amber"
        old_disp = _fmt_mad_fr(old_s)
        new_disp = _fmt_mad_fr(new_s)
    elif fn == "procedure_type":
        label = "Procédure modifiée"
        tone = "amber"
    elif fn == "status":
        label = "Statut mis à jour"
        tone = "slate"
    elif fn == "title":
        label = "Objet modifié"
        tone = "amber"
        old_disp = (old_s[:80] + "…") if old_s and len(old_s) > 80 else (old_s or "—")
        new_disp = (new_s[:80] + "…") if new_s and len(new_s) > 80 else (new_s or "—")

    det_str = detected_at.strftime("%d/%m/%Y %H:%M") if hasattr(detected_at, "strftime") else ""
    return {
        "field_name": fn,
        "label": label,
        "old_display": old_disp,
        "new_display": new_disp,
        "tone": tone,
        "is_minor_tz_shift": is_minor_tz_shift,
        "doc_url": doc_url,
        "doc_kind": doc_kind,
        "detected_at": det_str,
    }


def _build_related_toks(raw_s: str, extra_stop: Optional[set[str]] = None) -> set[str]:
    import re as _re
    import unicodedata as _ud
    _stop = {
        "de", "du", "des", "la", "le", "les", "un", "une", "et", "ou", "en",
        "au", "aux", "pour", "dans", "avec", "sur", "par", "l", "d", "a",
        "acquisition", "achat", "fourniture", "travaux", "prestation", "profit",
        "commune", "province", "region", "rurale", "urbaine", "equivalent",
    }
    plain_s = "".join(
        c for c in _ud.normalize("NFKD", (raw_s or "").lower())
        if not _ud.combining(c)
    )
    stop_all = _stop | extra_stop if extra_stop else _stop
    return {tok for tok in _re.findall(r"[a-z0-9]{3,}", plain_s) if tok not in stop_all}


def assemble_tender_history_payload(
    *,
    portal_id: int,
    source_type: str,
    current_attachment_url: Optional[str],
    change_rows: list[Any],
    outcome_row: Any = None,
    related_tenders: Optional[list[Dict[str, Any]]] = None,
    prior_award: Optional[Dict[str, Any]] = None,
    extra_documents: Optional[list[Dict[str, Any]]] = None,
    decision_excerpt: Optional[str] = None,
) -> Dict[str, Any]:
    """Pure assembly helper for GET /api/tenders/{portal_id}/history (easy to unit-test offline)."""
    from collections.abc import Sequence as _Seq

    documents: list[Dict[str, Any]] = []
    seen_doc_urls: set[str] = set()

    def _add_doc(raw_url: Optional[str], custom_label: Optional[str] = None, detected_at: str = "") -> None:
        abs_u = _abs_tgr_url(raw_url or "")
        if not abs_u or abs_u in seen_doc_urls:
            return
        seen_doc_urls.add(abs_u)
        kind, base_lbl = _classify_download_url(abs_u)
        documents.append({
            "url": abs_u,
            "kind": kind,
            "label": custom_label or base_lbl,
            "detected_at": detected_at,
        })

    changes: list[Dict[str, Any]] = []
    for row in change_rows:
        if isinstance(row, (str, bytes)) or (not hasattr(row, "field_name") and not isinstance(row, _Seq)):
            continue
        fn = getattr(row, "field_name", None)
        old_v = getattr(row, "old_value", None)
        new_v = getattr(row, "new_value", None)
        det_at = getattr(row, "detected_at", None)
        ev = _format_change_event(str(fn or ""), old_v, new_v, det_at)
        changes.append(ev)
        if fn in ("attachment_url", "annulation_url"):
            if new_v:
                _add_doc(new_v, detected_at=ev["detected_at"])
            if old_v:
                k_old, lbl_old = _classify_download_url(old_v)
                _add_doc(old_v, custom_label=f"{lbl_old} (initial)" if k_new_differs(old_v, new_v) else lbl_old)

    # Always include current attachment_url if not already recorded via change log
    if current_attachment_url:
        _add_doc(current_attachment_url)

    # Include any linked sibling official decision PDFs (e.g. "Décision d'Annulation du BC 24/2026")
    for ed in (extra_documents or []):
        if isinstance(ed, dict) and ed.get("url"):
            documents.append(ed)

    # Order docs: annulation first for immediate attention, then rectificatif, then original CPS/Avis
    _kind_rank = {"annulation": 0, "rectificatif": 1, "avis_cps": 2}
    documents.sort(key=lambda d: _kind_rank.get(d["kind"], 9))

    has_annulation_doc = any(d["kind"] == "annulation" for d in documents)

    outcome_payload = None
    if outcome_row is not None and hasattr(outcome_row, "outcome_status"):
        st_code = str(getattr(outcome_row, "outcome_status") or "").lower()
        if st_code in ("annule", "infructueux", "replaced"):
            lbl_map = {"annule": "Annulé", "infructueux": "Infructueux", "replaced": "Remplacé"}
            sup_id = getattr(outcome_row, "superseded_by_portal_id", None)
            chk_at = getattr(outcome_row, "last_checked_at", None)
            outcome_payload = {
                "outcome_status": st_code,
                "status_label": lbl_map[st_code],
                "reason": (str(getattr(outcome_row, "cancellation_reason", None) or "").strip() or None),
                "decision_excerpt": (decision_excerpt or None),
                "prior_award": prior_award,
                "superseded_by_portal_id": int(sup_id) if sup_id is not None else None,
                "check_source": (str(getattr(outcome_row, "check_source", None) or "").strip() or None),
                "checked_at": chk_at.strftime("%d/%m/%Y") if hasattr(chk_at, "strftime") else "",
            }

    rel_list = list(related_tenders or [])
    major_changes = [c for c in changes if not c["is_minor_tz_shift"]]
    minor_tz_count = len(changes) - len(major_changes)
    has_updates = bool(major_changes or minor_tz_count > 0 or outcome_payload or rel_list or len(documents) > 1 or has_annulation_doc)

    return {
        "portal_id": portal_id,
        "source_type": source_type,
        "has_updates": has_updates,
        "has_annulation_doc": has_annulation_doc,
        "minor_tz_count": minor_tz_count,
        "changes": changes,
        "documents": documents,
        "outcome": outcome_payload,
        "related_tenders": rel_list,
    }


def _fmt_outcome_amount(amount: Optional[float], tax_basis: Optional[str]) -> Optional[str]:
    if amount is None:
        return None
    try:
        val = float(amount)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    basis = (tax_basis or "").strip().lower()
    suffix = " DH HT" if basis == "ht" else (" DH TTC" if basis == "ttc" else " DH")
    return f"{round(val):,}".replace(",", " ") + suffix


def enrich_related_tenders_with_outcomes(
    related_tenders: list[Dict[str, Any]],
    *,
    awards_by_tid: Dict[int, Any],
    outcomes_by_tid: Dict[int, Any],
    jal_by_tid: Dict[int, Any],
    lots_by_tid: Dict[int, list[Any]],
) -> list[Dict[str, Any]]:
    """Enriches related_tenders with verified outcome pills, compact summaries, and real PDF dates."""
    from src.ingestion.utils import is_non_company_winner

    def _safe_str_date(dt_val: Any) -> str:
        return dt_val.strftime("%d/%m/%Y") if hasattr(dt_val, "strftime") else ""

    def _short_reason(raw: Optional[str]) -> Optional[str]:
        s = (raw or "").strip()
        if not s:
            return None
        return (s[:95] + "…") if len(s) > 95 else s

    out_list: list[Dict[str, Any]] = []
    for item in related_tenders:
        tid = int(item["portal_id"])
        t_st = (item.get("status") or "").strip().lower()
        aw = awards_by_tid.get(tid)
        to = outcomes_by_tid.get(tid)
        jal = jal_by_tid.get(tid)
        lots = lots_by_tid.get(tid) or []

        o_status = None
        o_reason = None
        sup_id = None
        real_date = None

        if to is not None:
            to_st = (getattr(to, "outcome_status", None) or "").strip().lower()
            if to_st in ("attribue", "infructueux", "annule", "replaced"):
                o_status = to_st
            o_reason = getattr(to, "cancellation_reason", None)
            sup_id = getattr(to, "superseded_by_portal_id", None)
            real_date = getattr(to, "awarded_at", None) or real_date

        if aw is not None:
            ext_m = (getattr(aw, "extraction_method", None) or "").strip().lower()
            aw_st = (getattr(aw, "status", None) or "").strip().lower()
            if o_status is None:
                if ext_m == "jal_replaced":
                    o_status = "replaced"
                elif ext_m == "jal_annule" or "annul" in aw_st:
                    o_status = "annule"
                elif ext_m == "jal_infructueux" or "infruct" in aw_st:
                    o_status = "infructueux"
                elif "attrib" in aw_st:
                    o_status = "attribue"
            if real_date is None and ext_m in ("jal_llm_vision", "jal_llm_text", "jal_infructueux", "jal_annule", "jal_extrait_pv", "jal_ocr"):
                real_date = getattr(aw, "published_at", None)
            elif real_date is None and o_status == "attribue":
                real_date = getattr(aw, "published_at", None)

        if jal is not None:
            if o_status is None:
                j_out = (getattr(jal, "outcome", None) or "").strip().lower()
                if j_out in ("attribue", "infructueux", "annule"):
                    o_status = j_out
            if real_date is None:
                real_date = getattr(jal, "award_date", None) or getattr(jal, "opening_date", None)
            if not o_reason:
                rj = getattr(jal, "raw_json", None) or {}
                if isinstance(rj, dict):
                    o_reason = (
                        rj.get("cancellation_reason")
                        or rj.get("failure_reason")
                        or rj.get("infructueux_reason")
                    )

        if o_status is None:
            if t_st in ("awarded", "attribue"):
                o_status = "attribue"
            elif t_st in ("annule", "annulé", "cancelled"):
                o_status = "annule"
            elif t_st == "infructueux":
                o_status = "infructueux"
            elif t_st in ("withdrawn", "retire", "retiré"):
                o_status = "withdrawn"
            elif t_st == "closed":
                o_status = "awaiting"
            else:
                o_status = "open"

        label_tone_map = {
            "attribue": ("Attribué", "emerald"),
            "infructueux": ("Infructueux", "orange"),
            "annule": ("Annulé", "rose"),
            "withdrawn": ("Retiré", "slate"),
            "replaced": ("Remplacé", "slate"),
            "awaiting": ("En attente", "amber"),
            "open": ("En cours", "sky"),
        }
        o_label, o_tone = label_tone_map[o_status]
        summary: Optional[str] = None

        if o_status == "attribue":
            attrib_lots = [l for l in lots if (getattr(l, "lot_status", None) or "").lower() == "attribue"]
            if len(attrib_lots) > 1:
                lot_sum = sum(float(getattr(l, "amount_mad") or 0.0) for l in attrib_lots)
                bases = {(getattr(l, "tax_basis", None) or "").lower() for l in attrib_lots if getattr(l, "amount_mad", None)}
                eff_basis = next(iter(bases)) if len(bases) == 1 else "unknown"
                amt_txt = _fmt_outcome_amount(lot_sum, eff_basis) if lot_sum > 0 else None
                summary = f"{len(attrib_lots)} lots · {amt_txt}" if amt_txt else f"{len(attrib_lots)} lots attribués"
            else:
                raw_winner = (
                    (getattr(to, "winner_name", None) if to is not None else None)
                    or (getattr(aw, "winner_name", None) if aw is not None else None)
                    or (getattr(attrib_lots[0], "winner_name", None) if attrib_lots else None)
                )
                named_winner = raw_winner.strip() if (raw_winner and not is_non_company_winner(raw_winner)) else None

                # Respect tax_basis: never display 0 DH TTC for HT-only awards
                tax_basis = (getattr(jal, "tax_basis", None) if jal is not None else None) or ""
                aw_ttc = float(getattr(aw, "amount_ttc")) if (aw is not None and getattr(aw, "amount_ttc", None) is not None and float(getattr(aw, "amount_ttc")) > 0) else None
                to_ttc = float(getattr(to, "awarded_amount_ttc")) if (to is not None and getattr(to, "awarded_amount_ttc", None) is not None and float(getattr(to, "awarded_amount_ttc")) > 0) else None
                jal_amt = float(getattr(jal, "amount_mad")) if (jal is not None and getattr(jal, "amount_mad", None) is not None and float(getattr(jal, "amount_mad")) > 0) else None
                lot_amt = float(getattr(attrib_lots[0], "amount_mad")) if (attrib_lots and getattr(attrib_lots[0], "amount_mad", None) is not None and float(getattr(attrib_lots[0], "amount_mad")) > 0) else None

                eff_amt: Optional[float] = None
                eff_basis = tax_basis.lower()
                if to_ttc is not None:
                    eff_amt, eff_basis = to_ttc, eff_basis or "ttc"
                elif aw_ttc is not None:
                    eff_amt, eff_basis = aw_ttc, eff_basis or "ttc"
                elif jal_amt is not None:
                    eff_amt, eff_basis = jal_amt, eff_basis or "unknown"
                elif lot_amt is not None:
                    eff_amt = lot_amt
                    eff_basis = (getattr(attrib_lots[0], "tax_basis", None) or eff_basis or "unknown").lower()

                amt_txt = _fmt_outcome_amount(eff_amt, eff_basis)
                if amt_txt and named_winner:
                    summary = f"{amt_txt} · {named_winner}"
                elif amt_txt:
                    summary = f"{amt_txt} · titulaire non extrait"
                elif named_winner:
                    summary = f"Attribué à {named_winner} (montant non publié)"
                else:
                    summary = "Montant & titulaire non extraits"
        elif o_status == "replaced":
            summary = f"Remplacé par #{int(sup_id)}" if sup_id else (_short_reason(o_reason) or "Consultation remplacée")
        elif o_status in ("infructueux", "annule"):
            summary = _short_reason(o_reason)

        enriched = {
            **item,
            "outcome_status": o_status,
            "outcome_label": o_label,
            "outcome_tone": o_tone,
            "outcome_summary": summary,
        }
        rd_str = _safe_str_date(real_date)
        if rd_str:
            enriched["date_label"] = rd_str
        out_list.append(enriched)
    return out_list


def k_new_differs(old_v: Optional[str], new_v: Optional[str]) -> bool:
    return bool(old_v and new_v and old_v.strip() != new_v.strip())


@router.get("/tenders/{portal_id}/history")
async def get_tender_history(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Returns change timeline, all historical/annulation documents, outcome, and likely relaunches for a BDC or AO."""
    from sqlalchemy import desc as _desc
    from src.models.tender import Buyer, TenderChangeLog, TenderOutcome

    t = (await session.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    if t is None:
        raise HTTPException(status_code=404, detail="Consultation introuvable.")

    change_rows = (
        await session.execute(
            select(TenderChangeLog)
            .where(TenderChangeLog.portal_id == portal_id)
            .order_by(_desc(TenderChangeLog.detected_at))
            .limit(50)
        )
    ).scalars().all()

    outcome_row = (
        await session.execute(select(TenderOutcome).where(TenderOutcome.tender_id == portal_id))
    ).scalar_one_or_none()

    # Likely relaunches / related notices from the same buyer & source_type
    related_tenders: list[Dict[str, Any]] = []
    try:
        buyer_name = (
            await session.execute(select(Buyer.official_name).where(Buyer.id == t.buyer_id))
        ).scalar_one_or_none() if t.buyer_id else None
        buyer_toks = _build_related_toks(buyer_name or "")
        cur_toks = _build_related_toks(t.title or "", buyer_toks)
        if t.buyer_id is not None:
            from datetime import timedelta as _td
            src_l = (t.source_type or "bdc").lower()
            if src_l == "bdc":
                from src.engine.bdc_relations import BdcLineItem, BdcRelationRow, classify_bdc_relations
                from src.models.tender import LineItem

                peer_stmt = (
                    select(
                        Tender.portal_id,
                        Tender.reference,
                        Tender.title,
                        Tender.status,
                        Tender.published_at,
                        Tender.deadline_at,
                        Tender.last_seen_on_portal_at,
                    )
                    .where(
                        Tender.buyer_id == t.buyer_id,
                        Tender.source_type == "bdc",
                        Tender.portal_id != portal_id,
                    )
                )
                if t.published_at is not None:
                    peer_stmt = peer_stmt.where(
                        Tender.published_at >= t.published_at - _td(days=45),
                        Tender.published_at <= t.published_at + _td(days=45),
                    )
                peers = (await session.execute(peer_stmt.order_by(_desc(Tender.published_at)).limit(80))).all()
                if peers:
                    all_pids = [int(t.portal_id)] + [int(p.portal_id) for p in peers]
                    li_rows = (
                        await session.execute(
                            select(
                                LineItem.tender_id,
                                LineItem.designation,
                                LineItem.quantity,
                                LineItem.unit,
                                LineItem.technical_specs,
                            )
                            .where(LineItem.tender_id.in_(all_pids))
                            .order_by(LineItem.tender_id, LineItem.item_order)
                        )
                    ).all()
                    li_by_pid: Dict[int, list[BdcLineItem]] = {}
                    for tid, desig, qty, unit, specs in li_rows:
                        li_by_pid.setdefault(int(tid), []).append(
                            BdcLineItem(
                                designation=desig or "",
                                quantity=qty,
                                unit=unit,
                                technical_specs=specs,
                            )
                        )
                    t_row = BdcRelationRow(
                        portal_id=int(t.portal_id),
                        reference=t.reference or "",
                        title=t.title or "",
                        status=t.status or "",
                        published_at=t.published_at,
                        deadline_at=t.deadline_at,
                        last_seen_on_portal_at=getattr(t, "last_seen_on_portal_at", None),
                        source_type="bdc",
                        line_items=li_by_pid.get(int(t.portal_id), ()),
                    )
                    p_rows = [
                        BdcRelationRow(
                            portal_id=int(p.portal_id),
                            reference=p.reference or "",
                            title=p.title or "",
                            status=p.status or "",
                            published_at=p.published_at,
                            deadline_at=p.deadline_at,
                            last_seen_on_portal_at=p.last_seen_on_portal_at,
                            source_type="bdc",
                            line_items=li_by_pid.get(int(p.portal_id), ()),
                        )
                        for p in peers
                    ]
                    related_tenders = classify_bdc_relations(
                        t_row,
                        p_rows,
                        buyer_name=buyer_name or "",
                        max_results=6,
                        max_relaunch_days=45,
                    )
            elif len(cur_toks) >= 2:
                peers = (
                    await session.execute(
                        select(Tender.portal_id, Tender.reference, Tender.title, Tender.status, Tender.published_at, Tender.deadline_at)
                        .where(
                            Tender.buyer_id == t.buyer_id,
                            Tender.source_type == t.source_type,
                            Tender.portal_id != portal_id,
                        )
                        .order_by(_desc(Tender.published_at))
                        .limit(120)
                    )
                ).all()
                cur_ts = (t.published_at or t.deadline_at).timestamp() if (t.published_at or t.deadline_at) else 0.0
                for p in peers:
                    p_toks = _build_related_toks(p.title or "", buyer_toks)
                    if len(p_toks) < 2:
                        continue
                    union_sz = len(cur_toks | p_toks)
                    score = (len(cur_toks & p_toks) / union_sz) if union_sz else 0.0
                    if score < 0.60:
                        continue
                    p_dt = p.published_at or p.deadline_at
                    p_ts = p_dt.timestamp() if p_dt else 0.0
                    is_newer = p_ts > cur_ts if (p_ts and cur_ts) else (int(p.portal_id) > int(portal_id))
                    related_tenders.append({
                        "portal_id": int(p.portal_id),
                        "reference": p.reference or "",
                        "title": p.title or "",
                        "status": p.status or "",
                        "date_label": p_dt.strftime("%d/%m/%Y") if p_dt else "",
                        "similarity_pct": int(round(score * 100)),
                        "relation_label": "Relance probable (postérieur)" if is_newer else "Consultation antérieure liée",
                        "is_newer": is_newer,
                        "detail_url": f"/ao/{p.portal_id}" if src_l == "ao" else f"/avis/{p.portal_id}",
                    })
                related_tenders.sort(key=lambda x: (-x["similarity_pct"], -x["portal_id"]))
                related_tenders = related_tenders[:5]
            if related_tenders:
                from src.models.tender import AoAwardLot, AoJalExtraction, Award
                rel_pids = [x["portal_id"] for x in related_tenders]
                aw_rows = (
                    await session.execute(
                        select(Award)
                        .where(Award.tender_id.in_(rel_pids))
                        .order_by(_desc(Award.published_at))
                    )
                ).scalars().all()
                awards_by_tid: Dict[int, Any] = {}
                for aw_r in aw_rows:
                    awards_by_tid.setdefault(int(aw_r.tender_id), aw_r)

                to_rows = (
                    await session.execute(select(TenderOutcome).where(TenderOutcome.tender_id.in_(rel_pids)))
                ).scalars().all()
                outcomes_by_tid = {int(r.tender_id): r for r in to_rows}

                jal_rows = (
                    await session.execute(
                        select(AoJalExtraction)
                        .where(AoJalExtraction.tender_id.in_(rel_pids))
                        .order_by(_desc(AoJalExtraction.created_at))
                    )
                ).scalars().all()
                jal_by_tid: Dict[int, Any] = {}
                for jr in jal_rows:
                    jal_by_tid.setdefault(int(jr.tender_id), jr)

                lot_rows = (
                    await session.execute(
                        select(AoAwardLot).where(AoAwardLot.tender_id.in_(rel_pids))
                    )
                ).scalars().all()
                lots_by_tid: Dict[int, list[Any]] = {}
                for lr in lot_rows:
                    lots_by_tid.setdefault(int(lr.tender_id), []).append(lr)

                related_tenders = enrich_related_tenders_with_outcomes(
                    related_tenders,
                    awards_by_tid=awards_by_tid,
                    outcomes_by_tid=outcomes_by_tid,
                    jal_by_tid=jal_by_tid,
                    lots_by_tid=lots_by_tid,
                )
    except Exception:
        related_tenders = []

    # Look up any prior Award recorded directly for this tender (e.g. awarded before cancellation)
    prior_award: Optional[Dict[str, Any]] = None
    extra_documents: list[Dict[str, Any]] = []
    decision_excerpt: Optional[str] = None
    try:
        from sqlalchemy import text as _sa_text
        from src.models.tender import Award as _Award

        own_aw = (
            await session.execute(
                select(_Award).where(_Award.tender_id == portal_id).order_by(_desc(_Award.published_at)).limit(1)
            )
        ).scalar_one_or_none()
        if own_aw is not None and (own_aw.winner_name or own_aw.amount_ttc):
            aw_dt = getattr(own_aw, "published_at", None)
            prior_award = {
                "winner_name": (own_aw.winner_name or "").strip() or None,
                "amount_display": _fmt_outcome_amount(own_aw.amount_ttc, own_aw.tax_basis),
                "devis_received_count": int(own_aw.devis_received_count) if getattr(own_aw, "devis_received_count", None) else None,
                "awarded_at": aw_dt.strftime("%d/%m/%Y") if hasattr(aw_dt, "strftime") else "",
                "status": own_aw.status or "",
            }

        # Link any same-buyer cancellation notice whose title explicitly references this consultation (e.g. "24/2026")
        cur_ref = (t.reference or "").strip()
        if cur_ref and t.buyer_id is not None:
            ref_peers = (
                await session.execute(
                    select(Tender.portal_id, Tender.reference, Tender.title, Tender.status, Tender.published_at, Tender.attachment_url)
                    .where(
                        Tender.buyer_id == t.buyer_id,
                        Tender.source_type == t.source_type,
                        Tender.portal_id != portal_id,
                        Tender.title.ilike(f"%{cur_ref}%"),
                    )
                    .order_by(_desc(Tender.published_at))
                    .limit(5)
                )
            ).all()
            existing_rel_pids = {int(x["portal_id"]) for x in related_tenders}
            for rp in ref_peers:
                rp_title = rp.title or ""
                if not any(k in rp_title.lower() for k in ("annul", "rectif", "modif", "report")):
                    continue
                is_annul = "annul" in rp_title.lower()
                src_l = (t.source_type or "bdc").lower()
                det_url = f"/ao/{rp.portal_id}" if src_l == "ao" else f"/avis/{rp.portal_id}"
                if int(rp.portal_id) not in existing_rel_pids:
                    related_tenders.insert(0, {
                        "portal_id": int(rp.portal_id),
                        "reference": rp.reference or "",
                        "title": rp_title,
                        "status": rp.status or "",
                        "outcome_label": "Annulé" if is_annul else "Rectificatif",
                        "outcome_tone": "rose" if is_annul else "amber",
                        "date_label": rp.published_at.strftime("%d/%m/%Y") if rp.published_at else "",
                        "similarity_pct": 100,
                        "relation_label": "Décision d'annulation liée" if is_annul else "Avis rectificatif lié",
                        "is_newer": True,
                        "detail_url": det_url,
                    })
                    existing_rel_pids.add(int(rp.portal_id))
                if rp.attachment_url:
                    dl_url = rp.attachment_url if str(rp.attachment_url).startswith("http") else f"https://www.marchespublics.gov.ma{rp.attachment_url}"
                    extra_documents.append({
                        "kind": "annulation" if is_annul else "rectificatif",
                        "label": f"{'Décision d’annulation' if is_annul else 'Rectificatif'} ({rp.reference or f'#{rp.portal_id}'})",
                        "url": dl_url,
                        "detected_at": rp.published_at.strftime("%d/%m/%Y") if rp.published_at else "",
                    })
                if is_annul and not decision_excerpt:
                    dc_txt = (
                        await session.execute(
                            _sa_text("SELECT text FROM dce_chunks WHERE portal_id = :pid ORDER BY page ASC, chunk_idx ASC LIMIT 1"),
                            {"pid": int(rp.portal_id)},
                        )
                    ).scalar_one_or_none()
                    if dc_txt:
                        import re as _re
                        flat_dc = _re.sub(r"\s+", " ", str(dc_txt)).strip()
                        # Focus on the cancellation sentence ("suite au ...", "l'annulation ...")
                        m_suite = _re.search(r"(l['’]annulation.{0,380})", flat_dc, _re.I)
                        decision_excerpt = (m_suite.group(1) if m_suite else flat_dc)[:420]
    except Exception:
        pass

    return assemble_tender_history_payload(
        portal_id=portal_id,
        source_type=(t.source_type or "bdc").lower(),
        current_attachment_url=t.attachment_url,
        change_rows=list(change_rows),
        outcome_row=outcome_row,
        related_tenders=related_tenders,
        prior_award=prior_award,
        extra_documents=extra_documents,
        decision_excerpt=decision_excerpt,
    )

