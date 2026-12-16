from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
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
async def login_page(request: Request):
    """Dedicated authentication page."""
    return templates.TemplateResponse(request, "pages/login.html", _page_ctx(None, active_nav="login"))


@router.get("/inscription", response_class=HTMLResponse)
@router.get("/bienvenue", response_class=HTMLResponse)
async def signup_landing_page(request: Request):
    """Dedicated shareable landing page with embedded 3-step social-style subscription."""
    return templates.TemplateResponse(request, "pages/signup.html", _page_ctx(None, active_nav="signup"))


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


@router.get("/pipeline", response_class=HTMLResponse)
async def pipeline_page(
    request: Request,
    ssr_user: Optional[User] = Depends(get_optional_current_user),
):
    """Founder CRM Pipeline page."""
    return templates.TemplateResponse(request, "pages/pipeline.html", _page_ctx(ssr_user, active_nav="pipeline"))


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
