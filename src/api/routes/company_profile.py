import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from src.api.auth import User, require_role

logger = logging.getLogger(__name__)

COMPANY_PROFILE_PATH = Path("data/company_profile.json")

router = APIRouter(prefix="/api/admin/company-profile", tags=["Company Profile"])


class CompanyProfilePayload(BaseModel):
    nom: str = Field(default="", max_length=120)
    prenom: str = Field(default="", max_length=120)
    email: str = Field(default="", max_length=180)
    raison_social: str = Field(default="", max_length=200)
    ice: str = Field(default="", max_length=64)
    adresse: str = Field(default="", max_length=240)
    cp: str = Field(default="", max_length=20)
    ville: str = Field(default="", max_length=120)
    tel: str = Field(default="", max_length=40)
    fax: str = Field(default="", max_length=40)
    dce_inbox_dir: str = Field(default="", max_length=400)


def load_company_profile() -> Dict[str, Any]:
    default_downloads = str(Path.home() / "Downloads")
    defaults = CompanyProfilePayload(dce_inbox_dir=default_downloads).model_dump()
    if not COMPANY_PROFILE_PATH.exists():
        return defaults
    try:
        saved = json.loads(COMPANY_PROFILE_PATH.read_text(encoding="utf-8"))
        return {**defaults, **{k: v for k, v in saved.items() if k in defaults}}
    except Exception as e:
        logger.warning(f"Failed to read company profile: {e}")
        return defaults


def save_company_profile(payload: CompanyProfilePayload) -> Dict[str, Any]:
    COMPANY_PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    data = payload.model_dump()
    COMPANY_PROFILE_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return data


@router.get("")
async def get_company_profile(
    current_user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Returns the saved real company profile used for Atexo DCE autofill & Downloads watcher."""
    return {"success": True, "profile": load_company_profile()}


@router.put("")
async def update_company_profile(
    payload: CompanyProfilePayload,
    current_user: User = Depends(require_role(["admin"])),
) -> Dict[str, Any]:
    """Saves the organization's real company profile."""
    saved = save_company_profile(payload)
    return {"success": True, "profile": saved, "message": "Profil entreprise enregistré."}


def _render_userscript(profile: Dict[str, Any]) -> str:
    profile_json = json.dumps(
        {
            "nom": profile.get("nom", ""),
            "prenom": profile.get("prenom", ""),
            "email": profile.get("email", ""),
            "raison_social": profile.get("raison_social", ""),
            "ice": profile.get("ice", ""),
            "adresse": profile.get("adresse", ""),
            "cp": profile.get("cp", ""),
            "ville": profile.get("ville", ""),
            "tel": profile.get("tel", ""),
            "fax": profile.get("fax", ""),
        },
        ensure_ascii=False,
    )
    return f"""// ==UserScript==
// @name         Bergag - Assistant Retrait DCE Atexo
// @namespace    https://bergag.nexenflow.com/
// @version      1.0.0
// @description  Pré-remplit vos coordonnées réelles sur marchespublics.gov.ma et déclenche le téléchargement après votre clic sur Valider.
// @match        https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce*
// @grant        none
// ==/UserScript==

(function () {{
    'use strict';

    const PROFILE = {profile_json};

    function setVal(id, val) {{
        if (!val) return;
        const el = document.getElementById(id);
        if (el && !el.value) {{
            el.value = val;
            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
        }}
    }}

    // Step 2: If Atexo rendered the download link after you clicked Valider, trigger it automatically
    const completeLink = document.getElementById('ctl0_CONTENU_PAGE_EntrepriseDownloadDce_completeDownload');
    if (completeLink) {{
        setTimeout(() => completeLink.click(), 300);
        return;
    }}

    // Step 1: Pre-fill the withdrawal form with your saved real company profile
    const radioDce = document.getElementById('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_choixTelechargement');
    if (radioDce && !radioDce.checked) radioDce.click();

    const acceptBox = document.getElementById('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_accepterConditions');
    if (acceptBox && !acceptBox.checked) acceptBox.checked = true;

    const radioMaroc = document.getElementById('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_france');
    if (radioMaroc && !radioMaroc.checked) radioMaroc.click();

    setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_nom', PROFILE.nom);
    setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_prenom', PROFILE.prenom);
    setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_email', PROFILE.email);
    setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_raisonSocial', PROFILE.raison_social);
    setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_ICE', PROFILE.ice);
    setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_address', PROFILE.adresse);
    setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_cp', PROFILE.cp);
    setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_ville', PROFILE.ville);
    setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_tel', PROFILE.tel);
    setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_fax', PROFILE.fax);

    const validateBtn = document.getElementById('ctl0_CONTENU_PAGE_validateButton');
    if (validateBtn) {{
        validateBtn.style.outline = '3px solid #10b981';
        validateBtn.style.outlineOffset = '2px';
        validateBtn.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
    }}
}})();
"""


@router.get("/userscript.user.js")
async def download_company_userscript(
    request: Request,
    current_user: User = Depends(require_role(["admin", "analyst"])),
):
    """Serves a ready-to-install Tampermonkey userscript using the saved company profile."""
    profile = load_company_profile()
    script = _render_userscript(profile)
    return Response(
        content=script,
        media_type="application/javascript; charset=utf-8",
        headers={"Content-Disposition": 'inline; filename="bergag_atexo_dce.user.js"'},
    )
