import asyncio
import io
import logging
import mimetypes
import os
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional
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


def _build_attachment_files_payload(
    cache_file: Path,
    portal_id: int,
    portal_direct_url: Optional[str],
    file_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Inspects a cached consultation ZIP archive and returns Folder Discovery metadata for browser/Office viewing."""
    BROWSER_RENDERABLE_EXTS = {".pdf", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp", ".html", ".htm"}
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


def schedule_background_attachment_extraction(portal_id: int, cache_file: Path) -> None:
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
            if already_done:
                return

            def _extract_sync():
                worker = AttachmentWorker()
                worker.extract_from_zip_bytes(cache_file.read_bytes(), archive_name=cache_file.name)

            await asyncio.to_thread(_extract_sync)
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


def _inspect_ocr_status_sync(cache_file: Path) -> Dict[str, Any]:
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


@router.get("/tenders/{portal_id}/attachment/ocr-status")
async def get_tender_ocr_status(
    portal_id: int,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Reports live background OCR/text-extraction readiness for a tender's cached .zip archive."""
    import asyncio
    from src.scraper.attachment_worker import HAS_TESSERACT

    cache_file = Path("data/attachments") / f"tender_{portal_id}.zip"
    if not cache_file.exists() or cache_file.stat().st_size == 0:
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

    info = await asyncio.to_thread(_inspect_ocr_status_sync, cache_file)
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
        try:
            from src.ingestion.ao.dce_inbox import reclassify_ao_from_dce
            await reclassify_ao_from_dce(int(portal_id), session=session, commit=True)
        except Exception:
            pass
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        portal_direct_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, portal_id)
    elif t.attachment_url:
        portal_direct_url = f"https://www.marchespublics.gov.ma{t.attachment_url}"

    schedule_background_attachment_extraction(portal_id, cache_file)
    ft = create_file_access_token(user.email, user.role, portal_id)
    return _build_attachment_files_payload(cache_file, portal_id, portal_direct_url, file_token=ft)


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
            attachment_url = t.attachment_url
            client = PortalHttpClient()
            try:
                if not attachment_url:
                    spider = DetailSpider(client)
                    _, detail_data = await spider.fetch_detail(portal_id)
                    attachment_url = detail_data.get("attachment_url")
                    if attachment_url:
                        t.attachment_url = attachment_url
                if not attachment_url:
                    raise HTTPException(status_code=404, detail="Aucune pièce jointe disponible sur TGR pour cet avis.")
                from src.scraper.attachment_worker import wrap_as_tender_zip
                raw_bytes = await client.download_binary(attachment_url)
                zip_bytes = wrap_as_tender_zip(raw_bytes, fallback_stem=f"tender_{portal_id}")
                if not zip_bytes:
                    raise HTTPException(status_code=502, detail="Le fichier reçu depuis TGR n'est ni une archive valide (.ZIP/.RAR) ni un document exploitable (.PDF/.DOC/.DOCX/Image).")
                cache_file.write_bytes(zip_bytes)
                t.attachment_available = True
                await session.commit()
            finally:
                await client.close()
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
            logger.warning(f"Could not fetch attachment archive for #{portal_id}: {e}")
            return {
                "portal_id": portal_id,
                "available": False,
                "message": f"Dossier non téléchargeable: {e}",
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

    return Response(
        content=file_bytes,
        media_type=mime_type,
        headers={"Content-Disposition": build_content_disposition(disposition_type, filename)}
    )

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

    filename = path.split('/')[-1]
    ext = filename.split('.')[-1].lower() if '.' in filename else ""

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

    return {
        "portal_id": portal_id,
        "filename": filename,
        "extension": ext,
        "is_scanned": ef.is_scanned,
        "ocr_applied": ef.ocr_applied,
        "text": ef.text[:35000], # Up to 35k chars for instant reading
        "text_length": len(ef.text),
        "tables": ef.tables[:15] if ef.tables else []
    }

