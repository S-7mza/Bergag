"""Persistent 3-layer profile context builder (User + Sector + Company).

Ensures every thread (offer-scoped or general) starts with and refreshes the
non-secret profile of the user speaking — zero reliance on chat history.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional

import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.profile import CompanyProfile, ProfileMatch
from src.models.tenant import Tenant

# Strict allowlist of non-secret company_details fields safe to include in LLM context.
# NEVER include passwords, tokens, API keys, bank RIB/IBAN, or personal CIN numbers here.
_SAFE_COMPANY_FIELDS = (
    "legal_form",
    "forme_juridique",
    "city",
    "ville",
    "region",
    "sectors",
    "secteurs",
    "certifications",
    "qualifications",
    "agrements",
    "ca_band",
    "chiffre_affaires",
    "employees_band",
    "effectif",
    "activity_description",
    "activite",
)

_RECOMMENDED_COMPANY_KEYS = (
    ("ville", ("city", "ville")),
    ("secteurs", ("sectors", "secteurs")),
    ("certifications/qualifications", ("certifications", "qualifications", "agrements")),
    ("chiffre d'affaires", ("ca_band", "chiffre_affaires")),
)


def _extract_yaml_summary(config_yaml: Optional[str]) -> Dict[str, Any]:
    if not config_yaml:
        return {}
    try:
        parsed = yaml.safe_load(config_yaml) or {}
    except Exception:
        return {}
    if not isinstance(parsed, dict):
        return {}
    kw = parsed.get("keywords") or {}
    include_terms: List[str] = []
    if isinstance(kw, dict):
        for v in kw.values():
            if isinstance(v, list):
                include_terms.extend(str(x) for x in v[:6])
    elif isinstance(kw, list):
        include_terms.extend(str(x) for x in kw[:12])
    excl = parsed.get("exclusions") or parsed.get("negative_keywords") or []
    if isinstance(excl, dict):
        excl_list: List[str] = []
        for v in excl.values():
            if isinstance(v, list):
                excl_list.extend(str(x) for x in v[:6])
    elif isinstance(excl, list):
        excl_list = [str(x) for x in excl[:10]]
    else:
        excl_list = []
    return {
        "display_name": parsed.get("display_name") or parsed.get("name"),
        "description": str(parsed.get("description") or "")[:240] or None,
        "core_terms": include_terms[:12],
        "exclusions": excl_list[:10],
    }


def resolve_active_profile_slug(
    *,
    user_default_profile: Optional[str],
    allowed_profiles: Optional[List[str]],
    requested_slug: Optional[str] = None,
    thread_slug: Optional[str] = None,
) -> Optional[str]:
    """Pick the active sector profile slug strictly respecting `allowed_profiles`."""
    allowed = list(allowed_profiles or ["*"])
    allow_all = "*" in allowed

    for candidate in (requested_slug, thread_slug, user_default_profile):
        slug = (candidate or "").strip()
        if not slug:
            continue
        if allow_all or slug in allowed:
            return slug
    if not allow_all and allowed:
        return allowed[0]
    return None


def compute_profile_snapshot_hash(card: Dict[str, Any]) -> str:
    canonical = json.dumps(card, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def format_profile_card_for_prompt(card: Dict[str, Any]) -> str:
    """Render a compact (~150-250 tok) non-secret profile header for every turn."""
    u = card.get("user") or {}
    s = card.get("sector_profile") or {}
    c = card.get("company") or {}
    lines = [
        "USER & COMPANY PROFILE (server-injected, non-secret, fresh from DB):",
        f"- User role: {u.get('role') or 'viewer'}" + (f" ({u['title']})" if u.get("title") else ""),
        f"- Active sector profile: {s.get('slug') or 'none'}" + (f" — {s['display_name']}" if s.get("display_name") else ""),
    ]
    if s.get("core_terms"):
        lines.append(f"- Sector focus: {', '.join(s['core_terms'][:10])}")
    if s.get("exclusions"):
        lines.append(f"- Sector exclusions: {', '.join(s['exclusions'][:8])}")
    if s.get("offer_match_score") is not None:
        lines.append(f"- Offer match score: {s['offer_match_score']}/100")
    if c.get("company_name"):
        lines.append(f"- Company: {c['company_name']}")
    details = c.get("details") or {}
    if details:
        compact_pairs = [f"{k}={v}" for k, v in list(details.items())[:8]]
        lines.append(f"- Verified profile facts: {'; '.join(compact_pairs)}")
    missing = card.get("missing_fields") or []
    if missing:
        lines.append(
            f"- Missing profile fields (do NOT guess; mention Settings if relevant): {', '.join(missing)}"
        )
    return "\n".join(lines)


async def build_profile_card(
    session: AsyncSession,
    *,
    tenant_id: Any,
    user: Any,
    portal_id: Optional[int] = None,
    requested_profile_slug: Optional[str] = None,
    thread_profile_slug: Optional[str] = None,
) -> Dict[str, Any]:
    """Load fresh 3-layer non-secret profile snapshot from DB."""
    allowed_profiles = list(getattr(user, "allowed_profiles", None) or ["*"])
    active_slug = resolve_active_profile_slug(
        user_default_profile=getattr(user, "default_profile", None),
        allowed_profiles=allowed_profiles,
        requested_slug=requested_profile_slug,
        thread_slug=thread_profile_slug,
    )

    # Layer 2: Active sector CompanyProfile + optional offer match score
    sector_info: Dict[str, Any] = {
        "slug": active_slug,
        "display_name": None,
        "core_terms": [],
        "exclusions": [],
        "offer_match_score": None,
    }
    if active_slug:
        prof_stmt = select(CompanyProfile).where(
            CompanyProfile.tenant_id == tenant_id,
            CompanyProfile.profile_slug == active_slug,
        )
        prof_row = (await session.execute(prof_stmt)).scalar_one_or_none()
        if prof_row is not None:
            summary = _extract_yaml_summary(getattr(prof_row, "config_yaml", None))
            sector_info["display_name"] = summary.get("display_name") or prof_row.profile_name
            sector_info["core_terms"] = summary.get("core_terms") or []
            sector_info["exclusions"] = summary.get("exclusions") or []
            if portal_id is not None:
                m_stmt = select(ProfileMatch).where(
                    ProfileMatch.tenant_id == tenant_id,
                    ProfileMatch.profile_id == prof_row.id,
                    ProfileMatch.tender_id == portal_id,
                )
                m_row = (await session.execute(m_stmt)).scalar_one_or_none()
                if m_row is not None and getattr(m_row, "overall_score", None) is not None:
                    sector_info["offer_match_score"] = round(float(m_row.overall_score), 1)

    # Layer 3: Tenant company legal/capability profile (strict non-secret allowlist)
    tenant_row = (await session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    company_name = getattr(tenant_row, "company_name", None) if tenant_row is not None else None
    raw_details = getattr(tenant_row, "company_details", None) if tenant_row is not None else {}
    safe_details: Dict[str, Any] = {}
    if isinstance(raw_details, dict):
        for k in _SAFE_COMPANY_FIELDS:
            val = raw_details.get(k)
            if val is not None and val != "" and val != []:
                safe_details[k] = val

    missing_fields: List[str] = []
    if not company_name:
        missing_fields.append("raison sociale")
    for label, keys in _RECOMMENDED_COMPANY_KEYS:
        if not any(k in safe_details for k in keys):
            missing_fields.append(label)

    card: Dict[str, Any] = {
        "user": {
            "role": getattr(user, "role", "viewer"),
            "title": getattr(user, "title", None),
            "default_profile": getattr(user, "default_profile", None),
            "allowed_profiles": allowed_profiles,
        },
        "sector_profile": sector_info,
        "company": {
            "company_name": company_name,
            "details": safe_details,
        },
        "missing_fields": missing_fields,
    }
    card["profile_snapshot_hash"] = compute_profile_snapshot_hash(card)
    return card
