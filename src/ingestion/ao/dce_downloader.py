import asyncio
import hashlib
import logging
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from src.api.routes.company_profile import load_company_profile

logger = logging.getLogger(__name__)

ATTACHMENTS_CACHE_DIR = Path("data/attachments")
PLAYWRIGHT_PROFILE_DIR = Path("data/playwright_profile")
_DOWNLOAD_LOCK = asyncio.Lock()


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
    if status_code == 433:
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
    Saves directly to data/attachments/tender_{portal_id}.zip.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    ATTACHMENTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    target_zip = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"

    # Skip if already cached and valid
    if target_zip.exists() and target_zip.stat().st_size > 0 and zipfile.is_zipfile(target_zip):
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
        return DownloadResult(
            status="missing_profile",
            portal_id=portal_id,
            timestamp=now_iso,
            error_message=(
                "Profil entreprise incomplet (" + ", ".join(missing_fields) + "). "
                "Renseignez vos coordonnées dans Administration → Profil Entreprise & DCE."
            ),
        )

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return DownloadResult(
            status="error",
            portal_id=portal_id,
            timestamp=now_iso,
            error_message="Playwright n'est pas installé sur ce serveur.",
        )

    PLAYWRIGHT_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    async with _DOWNLOAD_LOCK:
        try:
            async with async_playwright() as p:
                context = await p.chromium.launch_persistent_context(
                    user_data_dir=str(PLAYWRIGHT_PROFILE_DIR),
                    headless=not interactive_fallback,
                    accept_downloads=True,
                )
                try:
                    page = context.pages[0] if context.pages else await context.new_page()
                    resp = await page.goto(dce_url, wait_until="domcontentloaded", timeout=45000)
                    html1 = await page.content()
                    gate = _detect_block_or_captcha(html1, resp.status if resp else None)

                    if gate and not interactive_fallback:
                        return DownloadResult(
                            status=gate,
                            portal_id=portal_id,
                            timestamp=now_iso,
                            error_message=(
                                "Atexo a bloqué la requête automatique (HTTP 433 / contrôle anti-bot). "
                                "Utilisez le mode manuel assisté."
                            ),
                        )

                    # Fill form using user's saved real company profile (if form is present)
                    if await page.locator("#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_nom").count() > 0:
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

                        if not interactive_fallback:
                            await page.click("#ctl0_CONTENU_PAGE_validateButton")
                            await page.wait_for_load_state("domcontentloaded", timeout=45000)

                    # Check Step 2 for block/captcha before triggering download
                    html2 = await page.content()
                    gate2 = _detect_block_or_captcha(html2)
                    if gate2 and not interactive_fallback:
                        return DownloadResult(
                            status=gate2,
                            portal_id=portal_id,
                            timestamp=now_iso,
                            error_message="Atexo a bloqué l'étape de téléchargement (HTTP 433). Utilisez le mode manuel assisté.",
                        )

                    download_timeout = 180000 if interactive_fallback else 90000
                    async with page.expect_download(timeout=download_timeout) as dl_info:
                        dl_btn = page.locator("#ctl0_CONTENU_PAGE_EntrepriseDownloadDce_completeDownload")
                        if not interactive_fallback and await dl_btn.count() > 0:
                            await dl_btn.click()

                    download = await dl_info.value
                    tmp_path = target_zip.with_suffix(".tmp")
                    await download.save_as(str(tmp_path))

                    if not tmp_path.exists() or tmp_path.stat().st_size == 0 or not zipfile.is_zipfile(tmp_path):
                        if tmp_path.exists():
                            tmp_path.unlink(missing_ok=True)
                        return DownloadResult(
                            status="blocked",
                            portal_id=portal_id,
                            timestamp=now_iso,
                            error_message="Le fichier reçu n'est pas une archive .ZIP valide (probablement bloqué par HTTP 433).",
                        )

                    tmp_path.replace(target_zip)
                    return DownloadResult(
                        status="downloaded",
                        portal_id=portal_id,
                        file_path=str(target_zip),
                        sha256=_compute_sha256(target_zip),
                        size_bytes=target_zip.stat().st_size,
                        timestamp=datetime.now(timezone.utc).isoformat(),
                    )
                finally:
                    await context.close()
        except Exception as e:
            logger.warning(f"Playwright DCE download failed for #{portal_id}: {e}")
            return DownloadResult(
                status="error",
                portal_id=portal_id,
                timestamp=now_iso,
                error_message=f"Échec téléchargement Playwright : {str(e)[:220]}",
            )
