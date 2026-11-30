from pathlib import Path
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(include_in_schema=False)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """Dedicated authentication page."""
    return templates.TemplateResponse(request, "pages/login.html", {"active_nav": "login"})


@router.get("/profil", response_class=HTMLResponse)
async def user_profile_page(request: Request):
    """Dedicated mobile-first user profile & preferences hub."""
    return templates.TemplateResponse(request, "pages/profile.html", {"active_nav": "profile"})


@router.get("/ao/{portal_id}", response_class=HTMLResponse)
async def ao_detail_page(portal_id: int, request: Request):
    """Dedicated full-page Appel d'Offres (AO) dossier."""
    return templates.TemplateResponse(
        request,
        "pages/ao_detail.html",
        {"active_nav": "feed", "portal_id": portal_id},
    )


@router.get("/pipeline", response_class=HTMLResponse)
async def pipeline_page(request: Request):
    """Founder CRM Pipeline page."""
    return templates.TemplateResponse(request, "pages/pipeline.html", {"active_nav": "pipeline"})


@router.get("/radar", response_class=HTMLResponse)
async def radar_page(request: Request):
    """Market Radar & Competitor Intelligence page."""
    return templates.TemplateResponse(request, "pages/radar.html", {"active_nav": "radar"})


@router.get("/tuner", response_class=HTMLResponse)
async def tuner_page(request: Request):
    """Active Learning Swipe & Tune Studio page."""
    return templates.TemplateResponse(request, "pages/tuner.html", {"active_nav": "tuner"})


@router.get("/chiffrage", response_class=HTMLResponse)
async def pricing_page(request: Request):
    """Pricing & Margin Simulator page."""
    return templates.TemplateResponse(request, "pages/pricing.html", {"active_nav": "pricing"})


@router.get("/admin/ingestion", response_class=HTMLResponse)
async def admin_ingestion_page(request: Request):
    """Admin Ingestion, Coverage & Batches page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/ingestion.html",
        {"active_nav": "admin", "admin_section": "ingestion"},
    )


@router.get("/admin/profils", response_class=HTMLResponse)
async def admin_profiles_page(request: Request):
    """Admin YAML Sector Profiles page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/profiles.html",
        {"active_nav": "admin", "admin_section": "profiles"},
    )


@router.get("/admin/equipe", response_class=HTMLResponse)
async def admin_team_page(request: Request):
    """Admin Team & RBAC Management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/team.html",
        {"active_nav": "admin", "admin_section": "team"},
    )


@router.get("/admin/crawler", response_class=HTMLResponse)
async def admin_crawler_page(request: Request):
    """Admin Crawler Operations & WAF Telemetry page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/crawler.html",
        {"active_nav": "admin", "admin_section": "crawler"},
    )


@router.get("/admin/emails", response_class=HTMLResponse)
async def admin_emails_page(request: Request):
    """Standalone Admin Email Digest & Alert History console page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/emails.html",
        {"active_nav": "admin", "admin_section": "emails"},
    )


@router.get("/admin/profil-entreprise", response_class=HTMLResponse)
async def admin_company_profile_page(request: Request):
    """Admin Real Company Profile & Tampermonkey DCE Assistant page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/company_profile.html",
        {"active_nav": "admin", "admin_section": "company_profile"},
    )
