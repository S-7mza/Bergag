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
    rc: str = Field(default="", max_length=64)
    rc_ville: str = Field(default="", max_length=120)
    cnss: str = Field(default="", max_length=64)
    patente: str = Field(default="", max_length=64)
    identifiant_fiscal: str = Field(default="", max_length=64)
    representant_qualite: str = Field(default="Gérant", max_length=120)
    representant_cin: str = Field(default="", max_length=40)
    capital_mad: str = Field(default="", max_length=64)
    rib: str = Field(default="", max_length=80)
    # Moroccan procurement extensions (Décret 2-22-431 Art. 28, 29, 150 & Arrêté 1689-23)
    forme_juridique: str = Field(default="", max_length=80)
    banque_nom: str = Field(default="", max_length=120)
    banque_agence: str = Field(default="", max_length=120)
    statut_concurrent: str = Field(default="standard", max_length=40)
    participation_mode: str = Field(default="solo", max_length=40)


def _tenant_company_profile_path(tenant_id: Optional[object] = None) -> Path:
    from src.core.tenant_context import tenant_scoped_path
    return tenant_scoped_path(COMPANY_PROFILE_PATH, tenant_id)


def load_company_profile(tenant_id: Optional[object] = None) -> Dict[str, Any]:
    default_downloads = str(Path.home() / "Downloads")
    defaults = CompanyProfilePayload(dce_inbox_dir=default_downloads).model_dump()
    target_path = _tenant_company_profile_path(tenant_id)
    if not target_path.exists():
        return defaults
    try:
        saved = json.loads(target_path.read_text(encoding="utf-8"))
        return {**defaults, **{k: v for k, v in saved.items() if k in defaults}}
    except Exception as e:
        logger.warning(f"Failed to read company profile: {e}")
        return defaults


def save_company_profile(payload: CompanyProfilePayload, tenant_id: Optional[object] = None) -> Dict[str, Any]:
    target_path = _tenant_company_profile_path(tenant_id)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    data = payload.model_dump()
    target_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return data


async def load_company_profile_db(session: Any, tenant_id: Optional[object] = None) -> Dict[str, Any]:
    """Reads Tenant.company_details from PostgreSQL with per-tenant JSON file fallback."""
    from sqlalchemy import select
    from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid
    from src.models.tenant import Tenant

    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
    defaults = CompanyProfilePayload(dce_inbox_dir=str(Path.home() / "Downloads")).model_dump()
    try:
        tenant = (await session.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
        if tenant is not None and isinstance(tenant.company_details, dict) and tenant.company_details:
            return {**defaults, **{k: v for k, v in tenant.company_details.items() if k in defaults}}
    except Exception:
        pass
    return load_company_profile(tenant_id=tid)


async def save_company_profile_db(
    session: Any,
    payload: CompanyProfilePayload,
    tenant_id: Optional[object] = None,
) -> Dict[str, Any]:
    """Persists Tenant.company_details to PostgreSQL alongside per-tenant JSON fallback."""
    from sqlalchemy import select
    from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid
    from src.models.tenant import Tenant

    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
    data = save_company_profile(payload, tenant_id=tid)
    try:
        tenant = (await session.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
        if tenant is not None:
            tenant.company_details = data
            if payload.raison_social.strip():
                tenant.company_name = payload.raison_social.strip()[:255]
            await session.commit()
    except Exception as exc:
        logger.debug("DB save_company_profile_db fallback: %s", exc)
    return data


@router.get("")
async def get_company_profile(
    current_user: User = Depends(require_role(["admin"])),
) -> Dict[str, Any]:
    """Returns the saved real company profile for the authenticated tenant workspace."""
    from src.database.session import async_session_factory
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(current_user.tenant_id)
    try:
        async with async_session_factory() as session:
            return {"success": True, "profile": await load_company_profile_db(session, tid)}
    except Exception:
        return {"success": True, "profile": load_company_profile(tenant_id=tid)}


@router.put("")
async def update_company_profile(
    payload: CompanyProfilePayload,
    current_user: User = Depends(require_role(["admin"])),
) -> Dict[str, Any]:
    """Saves the authenticated tenant organization's real company profile."""
    from src.database.session import async_session_factory
    from src.core.tenant_context import parse_tenant_uuid

    tid = parse_tenant_uuid(current_user.tenant_id)
    try:
        async with async_session_factory() as session:
            saved = await save_company_profile_db(session, payload, tid)
            flagged_docs = 0
            try:
                from sqlalchemy import select
                from src.engine.compliance.bootstrap import ensure_primary_company_entity, ensure_tenant_folders, _normalize_bidder_type, _normalize_legal_form
                from src.engine.compliance.validity_engine import compute_entity_change_flags
                from src.models.documents_hub import CompanyDocument
                ent = await ensure_primary_company_entity(session, tid)
                mapping = {
                    "legal_name": str(saved.get("raison_social") or ent.legal_name),
                    "legal_form": _normalize_legal_form(str(saved.get("forme_juridique") or "")),
                    "bidder_type": _normalize_bidder_type(str(saved.get("statut_concurrent") or "standard"), str(saved.get("participation_mode") or "solo")),
                    "ice": str(saved.get("ice") or ""),
                    "rc": str(saved.get("rc") or ""),
                    "rc_ville": str(saved.get("rc_ville") or ""),
                    "cnss": str(saved.get("cnss") or ""),
                    "patente": str(saved.get("patente") or ""),
                    "identifiant_fiscal": str(saved.get("identifiant_fiscal") or ""),
                    "rib": str(saved.get("rib") or ""),
                    "address": str(saved.get("adresse") or ""),
                    "city": str(saved.get("ville") or ""),
                    "representant_name": f"{saved.get('prenom', '')} {saved.get('nom', '')}".strip(),
                    "representant_qualite": str(saved.get("representant_qualite") or "Gérant"),
                    "representant_cin": str(saved.get("representant_cin") or ""),
                    "banque_nom": str(saved.get("banque_nom") or ""),
                    "banque_agence": str(saved.get("banque_agence") or ""),
                }
                changed = []
                for attr, val in mapping.items():
                    if getattr(ent, attr) != val:
                        setattr(ent, attr, val)
                        changed.append(attr)
                if changed:
                    docs = (await session.execute(select(CompanyDocument).where(CompanyDocument.tenant_id == tid, CompanyDocument.entity_id == ent.id, CompanyDocument.archived_at.is_(None)))).scalars().all()
                    for d in docs:
                        reason = compute_entity_change_flags(d.document_type_code, d.validity_rule_type, changed)
                        if reason:
                            d.needs_review_reason = reason
                            if d.verification_status == "confirmed":
                                d.verification_status = "pending_review"
                            flagged_docs += 1
                    await session.commit()
            except Exception as sync_exc:
                logger.debug(f"CompanyEntity sync skipped: {sync_exc}")
            return {"success": True, "profile": saved, "flagged_documents": flagged_docs, "message": "Profil entreprise enregistré."}
    except Exception:
        saved = save_company_profile(payload, tenant_id=tid)
        return {"success": True, "profile": saved, "message": "Profil entreprise enregistré."}


def _render_userscript(profile: Dict[str, Any], server_url: str = "") -> str:
    from urllib.parse import urlparse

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
    clean_server = (server_url or "").strip().rstrip("/")
    parsed_host = urlparse(clean_server).hostname if clean_server else None
    connect_hosts = []
    for h in [parsed_host, "localhost", "127.0.0.1"]:
        if h and h not in connect_hosts:
            connect_hosts.append(h)
    connect_lines = "\n".join(f"// @connect      {h}" for h in connect_hosts)
    update_lines = ""
    if clean_server:
        script_url = f"{clean_server}/api/admin/company-profile/userscript.user.js"
        update_lines = f"// @updateURL    {script_url}\n// @downloadURL  {script_url}\n"

    return f"""// ==UserScript==
// @name         Mostachar - Assistant Retrait DCE Atexo
// @namespace    https://mostachar.ma/
// @version      1.3.0
// @description  Pré-remplit vos coordonnées réelles sur marchespublics.gov.ma et transfère automatiquement le DCE ZIP vers Bergag.
// @match        https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce*
{update_lines}{connect_lines}
// @grant        GM_xmlhttpRequest
// ==/UserScript==

(function () {{
    'use strict';

    const PROFILE = {profile_json};
    const STORAGE_KEY = 'bergag_dce_ctx';

    function showBanner(text, tone) {{
        let box = document.getElementById('bergag-dce-banner');
        if (!box) {{
            box = document.createElement('div');
            box.id = 'bergag-dce-banner';
            box.style.cssText = 'position:fixed;bottom:18px;right:18px;z-index:999999;padding:12px 16px;border-radius:10px;font-family:system-ui,-apple-system,sans-serif;font-size:13px;font-weight:600;box-shadow:0 10px 25px rgba(0,0,0,0.28);max-width:380px;line-height:1.4;color:#fff;';
            document.body.appendChild(box);
        }}
        const colors = {{
            info: '#0f172a',
            success: '#059669',
            warn: '#d97706',
            error: '#dc2626',
        }};
        box.style.background = colors[tone] || colors.info;
        box.textContent = text;
    }}

    function readHashContext() {{
        const raw = (window.location.hash || '').replace(/^#/, '');
        if (!raw) return null;
        const params = new URLSearchParams(raw);
        const ao = params.get('ao');
        const t = params.get('t');
        const s = params.get('s');
        if (ao && t && s) {{
            const ctx = {{ ao, t, s: s.replace(/\\/+$/, ''), ts: Date.now() }};
            try {{
                sessionStorage.setItem(STORAGE_KEY, JSON.stringify(ctx));
            }} catch (e) {{}}
            try {{
                history.replaceState(null, '', window.location.pathname + window.location.search);
            }} catch (e) {{}}
            return ctx;
        }}
        return null;
    }}

    function getContext() {{
        const fromHash = readHashContext();
        if (fromHash) return fromHash;
        try {{
            const raw = sessionStorage.getItem(STORAGE_KEY);
            if (!raw) return null;
            const ctx = JSON.parse(raw);
            if (ctx && ctx.ao && ctx.t && ctx.s && (Date.now() - (ctx.ts || 0)) < 20 * 60 * 1000) {{
                return ctx;
            }}
        }} catch (e) {{}}
        return null;
    }}

    function parseFilename(disposition, fallbackName) {{
        if (!disposition) return fallbackName;
        const utf8Match = disposition.match(/filename\\*=UTF-8''([^;\\n]+)/i);
        if (utf8Match && utf8Match[1]) {{
            try {{
                return decodeURIComponent(utf8Match[1].trim());
            }} catch (e) {{}}
        }}
        const plainMatch = disposition.match(/filename="?([^";\\n]+)"?/i);
        if (plainMatch && plainMatch[1]) {{
            return plainMatch[1].trim();
        }}
        return fallbackName;
    }}

    function setVal(id, val) {{
        if (!val) return;
        const el = document.getElementById(id);
        if (el && !el.value) {{
            el.value = val;
            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
        }}
    }}

    const ctx = getContext();

    // Step 2: If Atexo rendered the download link after clicking Valider, capture ZIP and forward to Mostachar
    const completeLink = document.getElementById('ctl0_CONTENU_PAGE_EntrepriseDownloadDce_completeDownload');
    if (completeLink) {{
        if (!ctx || typeof GM_xmlhttpRequest !== 'function') {{
            setTimeout(() => completeLink.click(), 300);
            return;
        }}

        (async function captureAndForward() {{
            try {{
                showBanner('⏳ Téléchargement du DCE depuis Atexo...', 'info');
                const form = completeLink.closest('form') || document.getElementById('main_form') || document.querySelector('form');
                if (!form) {{
                    throw new Error('Formulaire PRADO introuvable');
                }}
                const fd = new FormData(form);
                fd.set('PRADO_POSTBACK_TARGET', 'ctl0$CONTENU_PAGE$EntrepriseDownloadDce$completeDownload');
                fd.set('PRADO_POSTBACK_PARAMETER', '');

                const actionAttr = form.getAttribute('action');
                const actionUrl = actionAttr ? new URL(actionAttr, window.location.href).href : window.location.href;
                const resp = await fetch(actionUrl, {{
                    method: 'POST',
                    body: fd,
                    credentials: 'include',
                }});
                if (!resp.ok) {{
                    throw new Error('HTTP ' + resp.status);
                }}
                const buf = await resp.arrayBuffer();
                const bytes = new Uint8Array(buf);
                if (bytes.length < 4 || bytes[0] !== 0x50 || bytes[1] !== 0x4B) {{
                    throw new Error('Réponse non-ZIP reçue');
                }}

                const filename = parseFilename(resp.headers.get('Content-Disposition'), `dce_${{ctx.ao}}.zip`);
                showBanner('🚀 Envoi du DCE vers Bergag...', 'info');

                const uploadForm = new FormData();
                uploadForm.append('ao_id', String(ctx.ao));
                uploadForm.append('filename', filename);
                uploadForm.append('file', new Blob([buf], {{ type: 'application/zip' }}), filename);

                GM_xmlhttpRequest({{
                    method: 'POST',
                    url: `${{ctx.s}}/api/dce/ingest`,
                    headers: {{ 'X-Ingest-Token': ctx.t }},
                    data: uploadForm,
                    onload: function (res) {{
                        if (res.status >= 200 && res.status < 300) {{
                            try {{ sessionStorage.removeItem(STORAGE_KEY); }} catch (e) {{}}
                            showBanner('✅ DCE reçu par Mostachar ! Fermeture...', 'success');
                            setTimeout(() => {{
                                try {{ window.close(); }} catch (e) {{}}
                            }}, 900);
                        }} else {{
                            showBanner(`❌ Envoi Mostachar refusé (HTTP ${{res.status}}).`, 'error');
                        }}
                    }},
                    onerror: function () {{
                        showBanner('❌ Erreur réseau lors de l\\'envoi vers Bergag.', 'error');
                    }},
                }});
            }} catch (err) {{
                showBanner('⚠️ Capture auto impossible — téléchargement navigateur classique déclenché.', 'warn');
                setTimeout(() => completeLink.click(), 300);
            }}
        }})();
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
    if (radioMaroc && radioMaroc.checked) {{
        setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_ICE', PROFILE.ice);
    }} else {{
        setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_address', PROFILE.adresse);
        setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_cp', PROFILE.cp);
        setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_ville', PROFILE.ville);
        setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_tel', PROFILE.tel);
        setVal('ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_fax', PROFILE.fax);
    }}

    const validateBtn = document.getElementById('ctl0_CONTENU_PAGE_validateButton');
    if (validateBtn) {{
        validateBtn.style.outline = '3px solid #10b981';
        validateBtn.style.outlineOffset = '2px';
        validateBtn.scrollIntoView({{ behavior: 'smooth', block: 'center' }});

        if (ctx && !ctx.submitted) {{
            const reqIds = [
                'ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_nom',
                'ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_prenom',
                'ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_email',
                'ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_raisonSocial',
            ];
            const allFilled = reqIds.every((id) => {{
                const el = document.getElementById(id);
                return el && el.value && el.value.trim().length > 0;
            }});
            const termsOk = !!(acceptBox && acceptBox.checked);

            if (allFilled && termsOk) {{
                ctx.submitted = true;
                try {{ sessionStorage.setItem(STORAGE_KEY, JSON.stringify(ctx)); }} catch (e) {{}}
                showBanner('⏳ Validation automatique du formulaire Atexo...', 'info');
                setTimeout(() => validateBtn.click(), 350);
            }} else {{
                showBanner('⚠️ Profil incomplet : vérifiez les champs requis puis cliquez sur Valider.', 'warn');
            }}
        }} else if (ctx && ctx.submitted) {{
            showBanner('⚠️ Validation déjà tentée : vérifiez le formulaire puis cliquez sur Valider.', 'warn');
        }}
    }}
}})();
"""


@router.get("/userscript.user.js")
async def download_company_userscript(
    request: Request,
    current_user: User = Depends(require_role(["admin"])),
):
    """Serves a ready-to-install Tampermonkey userscript using the caller tenant's company profile."""
    profile = load_company_profile(tenant_id=current_user.tenant_id)
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    if forwarded_proto and forwarded_host:
        server_url = f"{forwarded_proto}://{forwarded_host}"
    else:
        server_url = str(request.base_url).rstrip("/")
    script = _render_userscript(profile, server_url=server_url)
    return Response(
        content=script,
        media_type="application/javascript; charset=utf-8",
        headers={"Content-Disposition": 'inline; filename="mostachar_atexo_dce.user.js"'},
    )
