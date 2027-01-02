from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from src.api.auth import User, get_optional_current_user

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(include_in_schema=False)


def _page_ctx(ssr_user: Optional[User], **extra: Any) -> Dict[str, Any]:
    return {
        "ssr_user": ssr_user,
        "has_compiled_tailwind": (STATIC_DIR / "css" / "tailwind.min.css").exists(),
        **extra,
    }


@router.get("/login", response_class=HTMLResponse)
@router.get("/connexion", response_class=HTMLResponse)
async def login_page(request: Request):
    """Dedicated authentication page."""
    return templates.TemplateResponse(request, "pages/login.html", _page_ctx(None, active_nav="login"))


@router.get("/mot-de-passe-oublie", response_class=HTMLResponse)
async def forgot_password_page(request: Request):
    """Password recovery & reset page."""
    return templates.TemplateResponse(request, "pages/forgot_password.html", _page_ctx(None, active_nav="login"))


@router.get("/decouvrir", response_class=HTMLResponse)
async def discover_bergag_page(request: Request):
    """Interface 2 — Voluntary, jargon-free commercial presentation of Bergag."""
    from src.api.routes.auth import _list_public_signup_sectors

    return templates.TemplateResponse(
        request,
        "pages/decouvrir.html",
        _page_ctx(None, active_nav="discover", public_sectors=_list_public_signup_sectors()),
    )


@router.get("/fonctionnalites", include_in_schema=False)
async def redirect_fonctionnalites():
    return RedirectResponse(url="/decouvrir#fonctionnalites", status_code=301)


@router.get("/tarifs", include_in_schema=False)
async def redirect_tarifs():
    return RedirectResponse(url="/decouvrir#offres", status_code=301)


@router.get("/contact", response_class=HTMLResponse)
async def contact_demo_page(request: Request):
    """Dedicated B2B Commercial Contact & Demo Request page."""
    return templates.TemplateResponse(request, "pages/contact.html", _page_ctx(None, active_nav="contact"))


@router.get("/conditions", response_class=HTMLResponse)
async def terms_page(request: Request):
    """Public terms of use page."""
    return templates.TemplateResponse(request, "pages/conditions.html", _page_ctx(None, active_nav="legal"))


@router.get("/confidentialite", response_class=HTMLResponse)
async def privacy_page(request: Request):
    """Public privacy & data isolation policy page."""
    return templates.TemplateResponse(request, "pages/confidentialite.html", _page_ctx(None, active_nav="legal"))


@router.get("/app/aide", response_class=HTMLResponse)
async def app_help_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Persistent in-app help & onboarding reopen hub."""
    return templates.TemplateResponse(
        request,
        "pages/help.html",
        _page_ctx(ssr_user, active_nav="help"),
        headers={"X-Robots-Tag": "noindex, nofollow"},
    )


@router.get("/inscription", response_class=HTMLResponse)
async def signup_landing_page(request: Request, lang: Optional[str] = None):
    """Dedicated shareable landing page with embedded 3-step social-style subscription."""
    is_ar = (lang or "").strip().lower() == "ar"
    ctx = _page_ctx(None, active_nav="signup")
    if is_ar:
        from src.api.routes.seo_pages import AR_PAGES

        ctx.update(
            {
                "initial_lang": "ar",
                "html_lang": "ar",
                "html_dir": "rtl",
                "ar_page": AR_PAGES.get("inscription"),
            }
        )
    else:
        ctx.update({"initial_lang": "fr", "html_lang": "fr", "html_dir": None})
    return templates.TemplateResponse(request, "pages/signup.html", ctx)


@router.get("/bienvenue", include_in_schema=False)
async def redirect_bienvenue(request: Request):
    qs = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/inscription{qs}", status_code=301)


@router.get("/abonnement", response_class=HTMLResponse)
async def workspace_billing_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Workspace B2B plan, usage telemetry, onboarding checklist, and invoice request hub."""
    return templates.TemplateResponse(
        request,
        "pages/billing.html",
        _page_ctx(ssr_user, active_nav="admin", admin_section="billing"),
    )


@router.get("/profil", response_class=HTMLResponse)
@router.get("/profil/{tab}", response_class=HTMLResponse)
async def user_profile_page(
    request: Request,
    tab: Optional[str] = None,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Dedicated mobile-first user profile & preferences hub."""
    return templates.TemplateResponse(request, "pages/profile.html", _page_ctx(ssr_user, active_nav="profile"))


@router.get("/notifications", response_class=HTMLResponse)
@router.get("/notifications/{tab}", response_class=HTMLResponse)
async def notifications_page(
    request: Request,
    tab: Optional[str] = None,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Full LinkedIn/Facebook-style Notification Center inbox."""
    return templates.TemplateResponse(
        request,
        "pages/notifications.html",
        _page_ctx(ssr_user, active_nav="notifications"),
    )


@router.get("/ao/{portal_id}", response_class=HTMLResponse)
async def ao_detail_page(
    portal_id: int,
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Dedicated full-page Appel d'Offres (AO) dossier."""
    return templates.TemplateResponse(
        request,
        "pages/ao_detail.html",
        _page_ctx(ssr_user, active_nav="feed", portal_id=portal_id),
    )


@router.get("/dossier/{portal_id}/preparer", response_class=HTMLResponse)
async def dossier_preparation_page(
    portal_id: int,
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Dedicated Interactive Bid Preparation Studio (Checklist, Sourcing, CVs, Docs)."""
    return templates.TemplateResponse(
        request,
        "pages/dossier_prep.html",
        _page_ctx(ssr_user, active_nav="pipeline", portal_id=portal_id),
    )


@router.get("/dossier/{portal_id}/analyse", response_class=HTMLResponse)
@router.get("/avis/{portal_id}/analyse", response_class=HTMLResponse)
@router.get("/ao/{portal_id}/analyse", response_class=HTMLResponse)
async def offer_analysis_page(
    portal_id: int,
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Dedicated Pre-Sales AI Analysis Report page (Mostachar Analysis Engine v3.0)."""
    return templates.TemplateResponse(
        request,
        "pages/offer_analysis.html",
        _page_ctx(ssr_user, active_nav="feed", portal_id=portal_id),
    )


@router.get("/pipeline", response_class=HTMLResponse)
async def pipeline_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Founder CRM Pipeline page."""
    return templates.TemplateResponse(request, "pages/pipeline.html", _page_ctx(ssr_user, active_nav="pipeline"))


@router.get("/radar/timing", response_class=HTMLResponse)
async def radar_timing_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """BDC Posting Timing, Urgency & Preparation Optimization Dashboard."""
    return templates.TemplateResponse(
        request,
        "pages/radar_timing.html",
        _page_ctx(ssr_user, active_nav="radar"),
    )


@router.get("/radar", response_class=HTMLResponse)
@router.get("/radar/{subpath:path}", response_class=HTMLResponse)
async def radar_page(
    request: Request,
    subpath: Optional[str] = None,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Market Radar & Competitor Intelligence page."""
    from src.engine.competitor_radar import get_radar_sector_tags

    return templates.TemplateResponse(
        request,
        "pages/radar.html",
        _page_ctx(ssr_user, active_nav="radar", radar_sectors=get_radar_sector_tags()),
    )


@router.get("/tuner", response_class=HTMLResponse)
async def tuner_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Active Learning Swipe & Tune Studio page."""
    return templates.TemplateResponse(request, "pages/tuner.html", _page_ctx(ssr_user, active_nav="tuner"))


@router.get("/chiffrage", response_class=HTMLResponse)
async def pricing_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Pricing & Margin Simulator page."""
    return templates.TemplateResponse(request, "pages/pricing.html", _page_ctx(ssr_user, active_nav="pricing"))


_VALID_DOCUMENTS_TABS = {"readiness", "dossiers", "vault", "requests", "entities", "audit"}


@router.get("/documents", response_class=HTMLResponse)
@router.get("/documents/{tab}", response_class=HTMLResponse)
async def documents_hub_page(
    request: Request,
    tab: str = "readiness",
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Company Documents Hub & Procurement Readiness Engine page."""
    normalized_tab = (tab or "readiness").strip().lower()
    if normalized_tab not in _VALID_DOCUMENTS_TABS or (request.url.path == "/documents/readiness"):
        qs = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(url=f"/documents{qs}", status_code=302)
    return templates.TemplateResponse(
        request,
        "pages/documents_hub.html",
        _page_ctx(ssr_user, active_nav="documents", initial_tab=normalized_tab),
    )


@router.get("/admin/ingestion", response_class=HTMLResponse)
async def admin_ingestion_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Admin Ingestion, Coverage & Batches page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/ingestion.html",
        _page_ctx(ssr_user, active_nav="admin", admin_section="ingestion"),
    )


@router.get("/admin/profils", response_class=HTMLResponse)
async def admin_profiles_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Admin YAML Sector Profiles page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/profiles.html",
        _page_ctx(ssr_user, active_nav="admin", admin_section="profiles"),
    )


@router.get("/admin/equipe", response_class=HTMLResponse)
async def admin_team_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Admin Team & RBAC Management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/team.html",
        _page_ctx(ssr_user, active_nav="admin", admin_section="team"),
    )


@router.get("/admin/crawler", response_class=HTMLResponse)
async def admin_crawler_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Admin Crawler Operations & WAF Telemetry page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/crawler.html",
        _page_ctx(ssr_user, active_nav="admin", admin_section="crawler"),
    )


@router.get("/admin/emails", response_class=HTMLResponse)
async def admin_emails_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Standalone Admin Email Digest & Alert History console page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/emails.html",
        _page_ctx(ssr_user, active_nav="admin", admin_section="emails"),
    )


@router.get("/admin/profil-entreprise", response_class=HTMLResponse)
async def admin_company_profile_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Admin Real Company Profile & Tampermonkey DCE Assistant page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/company_profile.html",
        _page_ctx(ssr_user, active_nav="admin", admin_section="company_profile"),
    )


@router.get("/admin/platform", response_class=HTMLResponse)
async def admin_platform_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Platform Super-Admin console: manage all tenants, suspend fraudulent accounts, edit company sectors/plans."""
    return templates.TemplateResponse(
        request,
        "pages/admin/platform.html",
        _page_ctx(ssr_user, active_nav="admin", admin_section="platform"),
        headers={"X-Robots-Tag": "noindex, nofollow"},
    )
