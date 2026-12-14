import asyncio
import hashlib
import logging
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.api.routes.company_profile import load_company_profile

logger = logging.getLogger(__name__)

ATTACHMENTS_CACHE_DIR = Path("data/attachments")
PLAYWRIGHT_PROFILE_DIR = Path("data/playwright_profile")
_DOWNLOAD_LOCK = asyncio.Lock()

DOWNLOAD_STEPS = [
    ("cache_check", "1. Vérification du cache local (.ZIP)"),
    ("browser_init", "2. Démarrage du navigateur Playwright"),
    ("portal_open", "3. Ouverture du formulaire Atexo"),
    ("form_fill", "4. Remplissage coordonnées & CGU"),
    ("form_submit", "5. Validation & génération du lien DCE"),
    ("zip_capture", "6. Capture & vérification de l'archive .ZIP"),
]

_DOWNLOAD_PROGRESS: Dict[int, Dict[str, Any]] = {}


def _set_progress(
    portal_id: int,
    step_key: str,
    status: str = "running",
    error_message: Optional[str] = None,
) -> None:
    keys = [k for k, _ in DOWNLOAD_STEPS]
    idx = keys.index(step_key) if step_key in keys else 0
    steps_state: List[Dict[str, str]] = []
    for i, (k, label) in enumerate(DOWNLOAD_STEPS):
        if status in ("downloaded", "already_cached"):
            st = "done"
        elif status in ("blocked", "captcha", "missing_profile", "error"):
            st = "done" if i < idx else ("failed" if i == idx else "pending")
        else:
            st = "done" if i < idx else ("in_progress" if i == idx else "pending")
        steps_state.append({"key": k, "label": label, "status": st})

    total = len(DOWNLOAD_STEPS)
    if status in ("downloaded", "already_cached"):
        pct = 100
        next_label = "Terminé — Ouverture des documents"
    elif status in ("blocked", "captcha", "missing_profile", "error"):
        pct = round((idx / total) * 100)
        next_label = "Action manuelle requise" if status in ("blocked", "captcha", "missing_profile") else "Arrêté sur erreur"
    else:
        pct = round(((idx + 0.5) / total) * 100)
        next_label = DOWNLOAD_STEPS[idx + 1][1] if idx + 1 < total else "Ouverture de l'explorateur de fichiers"

    _DOWNLOAD_PROGRESS[int(portal_id)] = {
        "portal_id": int(portal_id),
        "status": status,
        "current_step_index": idx + 1,
        "total_steps": total,
        "current_step_key": step_key,
        "current_step_label": DOWNLOAD_STEPS[idx][1],
        "next_step_label": next_label,
        "percent": pct,
        "steps": steps_state,
        "error_message": error_message,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


async def _persist_dce_state(
    portal_id: int,
    *,
    status: str,
    sha256: Optional[str] = None,
    size_bytes: Optional[int] = None,
    error_message: Optional[str] = None,
) -> None:
    """Persists first-class DCE state machine fields onto `ao_details` (G8)."""
    try:
        from sqlalchemy import update
        from src.database.session import async_session_factory
        from src.models.tender import AoDetail

        mapped_status = {
            "downloaded": "downloaded_cached",
            "already_cached": "downloaded_cached",
            "blocked": "manual_action_required",
            "captcha": "manual_action_required",
            "missing_profile": "manual_action_required",
            "error": "failed_permanent",
        }.get(status, status)
        async with async_session_factory() as sess:
            await sess.execute(
                update(AoDetail)
                .where(AoDetail.tender_id == int(portal_id))
                .values(
                    dce_status=mapped_status,
                    dce_sha256=sha256,
                    dce_file_size=size_bytes,
                    dce_last_error=error_message[:500] if error_message else None,
                    dce_updated_at=datetime.now(timezone.utc),
                )
            )
            if mapped_status == "downloaded_cached":
                try:
                    from src.ingestion.ao.dce_inbox import reclassify_ao_from_dce
                    await reclassify_ao_from_dce(int(portal_id), session=sess, commit=False)
                except Exception as cls_err:
                    logger.debug(f"[DceDownloader] Reclassification skipped for #{portal_id}: {cls_err}")
            await sess.commit()
    except Exception as e:
        logger.debug(f"[DceDownloader] DB state persist skipped for #{portal_id}: {e}")


def get_download_progress(portal_id: int) -> Dict[str, Any]:
    return _DOWNLOAD_PROGRESS.get(
        int(portal_id),
        {
            "portal_id": int(portal_id),
            "status": "idle",
            "current_step_index": 0,
            "total_steps": len(DOWNLOAD_STEPS),
            "current_step_key": None,
            "current_step_label": "En attente",
            "next_step_label": DOWNLOAD_STEPS[0][1],
            "percent": 0,
            "steps": [{"key": k, "label": label, "status": "pending"} for k, label in DOWNLOAD_STEPS],
            "error_message": None,
        },
    )


@dataclass
class DownloadResult:
    status: str  # "downloaded" | "already_cached" | "missing_profile" | "blocked" | "captcha" | "error"
    portal_id: int
    file_path: Optional[str] = None
    sha256: Optional[str] = None
    size_bytes: int = 0
    timestamp: str = ""
    error_message: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _detect_block_or_captcha(html_text: str, status_code: Optional[int] = None) -> Optional[str]:
    if status_code in (403, 433, 888) or (status_code is not None and status_code >= 400):
        return "blocked"
    low = (html_text or "").lower()
    if "accès refusé" in low or "acces refuse" in low or "http 433" in low:
        return "blocked"
    if any(tok in low for tok in ("g-recaptcha", "h-captcha", "cf-turnstile", "captcha")):
        return "captcha"
    return None


async def download_ao_dce_with_playwright(
    portal_id: int,
    dce_url: str,
    interactive_fallback: bool = False,
) -> DownloadResult:
    """
    One-click Atexo DCE downloader using a persistent Playwright Chromium context
    and the user's saved real company profile (no hardcoded PII, no evasion/stealth).
    Updates live step-by-step progress in _DOWNLOAD_PROGRESS[portal_id].
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    ATTACHMENTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    target_zip = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"

    _set_progress(portal_id, "cache_check", "running")

    # Skip if already cached and valid
    if target_zip.exists() and target_zip.stat().st_size > 0 and zipfile.is_zipfile(target_zip):
        _set_progress(portal_id, "cache_check", "already_cached")
        return DownloadResult(
            status="already_cached",
            portal_id=portal_id,
            file_path=str(target_zip),
            sha256=_compute_sha256(target_zip),
            size_bytes=target_zip.stat().st_size,
            timestamp=now_iso,
        )

    profile = load_company_profile()
    missing_fields = [
        k for k in ("nom", "prenom", "email", "raison_social")
        if not (profile.get(k) or "").strip()
    ]
    if missing_fields:
        msg = (
            "Profil entreprise incomplet (" + ", ".join(missing_fields) + "). "
            "Renseignez vos coordonnées dans Administration → Profil Entreprise & DCE."
        )
        _set_progress(portal_id, "cache_check", "missing_profile", msg)
        return DownloadResult(
            status="missing_profile",
            portal_id=portal_id,
            timestamp=now_iso,
            error_message=msg,
        )

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        msg = "Playwright n'est pas installé sur ce serveur."
        _set_progress(portal_id, "browser_init", "error", msg)
        return DownloadResult(
            status="error",
            portal_id=portal_id,
            timestamp=now_iso,
            error_message=msg,
        )

    PLAYWRIGHT_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    from src.core.redis_bus import acquire_ingestion_lock, release_ingestion_lock, set_cached_json

    lock_owner = f"dce:{portal_id}:{now_iso}"
    await acquire_ingestion_lock("dce:playwright", lock_owner, ttl_seconds=300)
    try:
        async with _DOWNLOAD_LOCK:
            current_stage = "browser_init"
            try:
                _set_progress(portal_id, "browser_init", "running")
                await set_cached_json(f"bergag:dce:progress:{portal_id}", _DOWNLOAD_PROGRESS[int(portal_id)], ttl_seconds=300)
                async with async_playwright() as p:
                    context = await p.chromium.launch_persistent_context(
                        user_data_dir=str(PLAYWRIGHT_PROFILE_DIR),
                        headless=not interactive_fallback,
                        accept_downloads=True,
                    )
                    try:
                        page = context.pages[0] if context.pages else await context.new_page()

                        current_stage = "portal_open"
                        _set_progress(portal_id, "portal_open", "running")
                        resp = await page.goto(dce_url, wait_until="domcontentloaded", timeout=45000)
                        html1 = await page.content()
                        gate = _detect_block_or_captcha(html1, resp.status if resp else None)

                        if gate and not interactive_fallback:
                            status_num = resp.status if resp else "WAF"
                            msg = f"Atexo a bloqué la requête automatique (HTTP {status_num}). Utilisez le mode manuel assisté ou Télécharger DCE (Atexo) ↗."
                            _set_progress(portal_id, "portal_open", gate, msg)
                            await _persist_dce_state(portal_id, status=gate, error_message=msg)
                            return DownloadResult(status=gate, portal_id=portal_id, timestamp=now_iso, error_message=msg)

                        # Fill form using user's saved real company profile (if form is present)
                        if await page.locator("#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_nom").count() > 0:
                            current_stage = "form_fill"
                            _set_progress(portal_id, "form_fill", "running")

                            radio_dce = page.locator("#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_choixTelechargement")
                            if await radio_dce.count() > 0:
                                await radio_dce.check()

                            accept_box = page.locator("#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_accepterConditions")
                            if await accept_box.count() > 0 and not await accept_box.is_checked():
                                await accept_box.check()

                            radio_ma = page.locator("#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_france")
                            if await radio_ma.count() > 0:
                                await radio_ma.check()

                            field_map = {
                                "#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_nom": profile.get("nom", ""),
                                "#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_prenom": profile.get("prenom", ""),
                                "#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_email": profile.get("email", ""),
                                "#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_raisonSocial": profile.get("raison_social", ""),
                                "#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_ICE": profile.get("ice", ""),
                                "#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_address": profile.get("adresse", ""),
                                "#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_cp": profile.get("cp", ""),
                                "#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_ville": profile.get("ville", ""),
                                "#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_tel": profile.get("tel", ""),
                                "#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_fax": profile.get("fax", ""),
                            }
                            for sel, val in field_map.items():
                                if val and await page.locator(sel).count() > 0:
                                    await page.fill(sel, str(val))

                            current_stage = "form_submit"
                            _set_progress(portal_id, "form_submit", "running")
                            if not interactive_fallback:
                                await page.click("#ctl0_CONTENU_PAGE_validateButton")
                                await page.wait_for_load_state("domcontentloaded", timeout=45000)

                        # Check Step 2 for block/captcha before triggering download
                        html2 = await page.content()
                        gate2 = _detect_block_or_captcha(html2)
                        if gate2 and not interactive_fallback:
                            msg = "Atexo a bloqué l'étape de téléchargement (HTTP 433). Utilisez le mode manuel assisté."
                            _set_progress(portal_id, "form_submit", gate2, msg)
                            await _persist_dce_state(portal_id, status=gate2, error_message=msg)
                            return DownloadResult(status=gate2, portal_id=portal_id, timestamp=now_iso, error_message=msg)

                        dl_btn = page.locator("#ctl0_CONTENU_PAGE_EntrepriseDownloadDce_completeDownload")
                        if not interactive_fallback and await dl_btn.count() == 0:
                            msg = "Lien de téléchargement introuvable après validation (blocage WAF ou erreur formulaire). Utilisez Télécharger DCE (Atexo) ↗."
                            _set_progress(portal_id, "form_submit", "blocked", msg)
                            await _persist_dce_state(portal_id, status="blocked", error_message=msg)
                            return DownloadResult(status="blocked", portal_id=portal_id, timestamp=now_iso, error_message=msg)

                        current_stage = "zip_capture"
                        _set_progress(portal_id, "zip_capture", "running")
                        download_timeout = 180000 if interactive_fallback else 90000
                        async with page.expect_download(timeout=download_timeout) as dl_info:
                            if not interactive_fallback and await dl_btn.count() > 0:
                                await dl_btn.click()

                        download = await dl_info.value
                        tmp_path = target_zip.with_suffix(".tmp")
                        await download.save_as(str(tmp_path))

                        zip_ok = False
                        if tmp_path.exists() and tmp_path.stat().st_size > 0 and zipfile.is_zipfile(tmp_path):
                            try:
                                with zipfile.ZipFile(tmp_path, "r") as zf:
                                    zip_ok = zf.testzip() is None
                            except Exception:
                                zip_ok = False
                        if not zip_ok:
                            if tmp_path.exists():
                                tmp_path.unlink(missing_ok=True)
                            msg = "Le fichier reçu n'est pas une archive .ZIP valide ou est corrompu."
                            _set_progress(portal_id, "zip_capture", "blocked", msg)
                            await _persist_dce_state(portal_id, status="blocked", error_message=msg)
                            return DownloadResult(status="blocked", portal_id=portal_id, timestamp=now_iso, error_message=msg)

                        tmp_path.replace(target_zip)
                        sha = _compute_sha256(target_zip)
                        fsize = target_zip.stat().st_size
                        _set_progress(portal_id, "zip_capture", "downloaded")
                        await _persist_dce_state(portal_id, status="downloaded", sha256=sha, size_bytes=fsize)
                        return DownloadResult(
                            status="downloaded",
                            portal_id=portal_id,
                            file_path=str(target_zip),
                            sha256=sha,
                            size_bytes=fsize,
                            timestamp=datetime.now(timezone.utc).isoformat(),
                        )
                    finally:
                        await context.close()
            except Exception as e:
                logger.warning(f"Playwright DCE download failed for #{portal_id}: {e}")
                msg = f"Échec téléchargement Playwright : {str(e)[:220]}"
                _set_progress(portal_id, current_stage, "error", msg)
                await _persist_dce_state(portal_id, status="error", error_message=msg)
                return DownloadResult(
                    status="error",
                    portal_id=portal_id,
                    timestamp=now_iso,
                    error_message=msg,
                )
    finally:
        await release_ingestion_lock("dce:playwright", owner=lock_owner)
