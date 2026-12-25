"""Idempotent bootstrap & sync helpers for ComplianceRule, primary CompanyEntity, and dynamic DocFolders."""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.routes.company_profile import load_company_profile
from src.engine.compliance.taxonomy import (
    build_proposed_folder_plan,
    load_moroccan_compliance_rules,
    normalize_sector_codes,
)
from src.models.documents_hub import CompanyEntity, ComplianceRule, DocFolder
from src.models.tenant import Tenant


def _parse_date(val: Any) -> Optional[date]:
    if not val:
        return None
    if isinstance(val, date):
        return val
    try:
        return date.fromisoformat(str(val)[:10])
    except Exception:
        return None


def _normalize_bidder_type(raw_statut: str, participation_mode: str = "solo") -> str:
    if (participation_mode or "").lower() in ("groupement", "consortium"):
        return "consortium"
    s = (raw_statut or "standard").lower().strip()
    if s in ("auto_entrepreneur", "auto-entrepreneur", "ae"):
        return "auto_entrepreneur"
    if s in ("cooperative", "coopérative", "union_cooperatives"):
        return "cooperative"
    if s in ("public_establishment", "etablissement_public", "établissement_public"):
        return "public_establishment"
    if s in ("foreign", "etranger", "étranger"):
        return "foreign"
    return "standard"


def _normalize_legal_form(raw_form: str) -> str:
    s = (raw_form or "").lower().strip().replace(" ", "_")
    if s in ("sarl", "sarl_au", "sarlau", "sa", "auto_entrepreneur", "cooperative", "public_establishment", "foreign"):
        return "sarl_au" if s == "sarlau" else s
    if "sarl" in s and "au" in s:
        return "sarl_au"
    if "sarl" in s:
        return "sarl"
    if s in ("societe_anonyme", "s.a", "s.a."):
        return "sa"
    return "sarl" if not s else "other"


async def seed_compliance_rules(session: AsyncSession) -> int:
    """Upserts all versioned Moroccan procurement rules from YAML into `compliance_rules`."""
    yaml_rules = load_moroccan_compliance_rules()
    if not yaml_rules:
        return 0
    existing = {
        r.rule_code: r
        for r in (await session.execute(select(ComplianceRule))).scalars().all()
    }
    count = 0
    for item in yaml_rules:
        code = str(item["rule_code"]).strip()
        row = existing.get(code)
        if row is None:
            row = ComplianceRule(rule_code=code)
            session.add(row)
        row.procedure_type = str(item.get("procedure_type") or "ao")
        row.document_type_code = str(item.get("document_type_code") or "")
        row.title_fr = str(item.get("title_fr") or code)[:255]
        row.description_fr = str(item.get("description_fr") or "")
        row.bidder_types = list(item.get("bidder_types") or ["*"])
        row.sectors = list(item.get("sectors") or ["*"])
        row.required_stage = str(item.get("required_stage") or "bid_submission")
        row.mandatory_by_default = bool(item.get("mandatory_by_default", True))
        row.scope_type = str(item.get("scope_type") or "company")
        row.validity_rule_type = str(item.get("validity_rule_type") or "no_fixed_expiry_status_check")
        row.max_age_days = int(item["max_age_days"]) if item.get("max_age_days") is not None else None
        row.reference_event = str(item.get("reference_event") or "submission_date")
        row.periodic_review_months = (
            int(item["periodic_review_months"]) if item.get("periodic_review_months") is not None else None
        )
        row.default_lead_time_days = (
            int(item["default_lead_time_days"]) if item.get("default_lead_time_days") is not None else None
        )
        row.source_category = str(item.get("source_category") or "legal_rule")
        row.source_reference = str(item.get("source_reference") or "")[:255]
        row.source_url = item.get("source_url")
        row.authority_procedure_json = dict(item.get("authority_procedure_json") or {})
        row.effective_from = _parse_date(item.get("effective_from"))
        row.last_verified_at = _parse_date(item.get("last_verified_at")) or date.today()
        row.is_active = bool(item.get("is_active", True))
        count += 1
    await session.flush()
    return count


async def ensure_primary_company_entity(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    default_sectors: Optional[List[str]] = None,
) -> CompanyEntity:
    """Ensures the tenant has a primary `CompanyEntity` seeded from existing company profile."""
    stmt = (
        select(CompanyEntity)
        .where(CompanyEntity.tenant_id == tenant_id, CompanyEntity.is_primary.is_(True))
        .limit(1)
    )
    entity = (await session.execute(stmt)).scalar_one_or_none()
    if entity is not None:
        return entity

    tenant = (await session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    profile_json = load_company_profile(tenant_id)
    details: Dict[str, Any] = {}
    if tenant and isinstance(tenant.company_details, dict):
        details.update(tenant.company_details)
    # Prefer non-empty values from JSON fallback for backward compatibility
    for k, v in (profile_json or {}).items():
        if v not in (None, "") and not details.get(k):
            details[k] = v

    legal_name = (
        str(details.get("raison_social") or "").strip()
        or (tenant.company_name if tenant else "")
        or "Mon Entreprise"
    )
    rep_name = f"{details.get('prenom', '')} {details.get('nom', '')}".strip()
    sectors = normalize_sector_codes(default_sectors or details.get("sectors") or [])
    entity = CompanyEntity(
        tenant_id=tenant_id,
        entity_role="primary",
        legal_name=legal_name[:255],
        legal_form=_normalize_legal_form(str(details.get("forme_juridique") or "")),
        bidder_type=_normalize_bidder_type(
            str(details.get("statut_concurrent") or "standard"),
            str(details.get("participation_mode") or "solo"),
        ),
        ice=str(details.get("ice") or "")[:64],
        rc=str(details.get("rc") or "")[:64],
        rc_ville=str(details.get("rc_ville") or "")[:120],
        cnss=str(details.get("cnss") or "")[:64],
        patente=str(details.get("patente") or "")[:64],
        identifiant_fiscal=str(details.get("identifiant_fiscal") or "")[:64],
        rib=str(details.get("rib") or "")[:80],
        address=str(details.get("adresse") or "")[:255],
        city=str(details.get("ville") or "")[:120],
        country="MA",
        representant_name=rep_name[:180],
        representant_qualite=str(details.get("representant_qualite") or "Gérant")[:120],
        representant_cin=str(details.get("representant_cin") or "")[:40],
        email=str(details.get("email") or "")[:180],
        phone=str(details.get("tel") or "")[:64],
        capital_mad=str(details.get("capital_mad") or "")[:64],
        banque_nom=str(details.get("banque_nom") or "")[:120],
        banque_agence=str(details.get("banque_agence") or "")[:120],
        sectors=sectors,
        activities=list(details.get("activities") or []),
        is_primary=True,
        is_active=True,
    )
    session.add(entity)
    await session.flush()
    return entity


async def ensure_tenant_folders(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    sectors: Optional[List[str]] = None,
) -> List[DocFolder]:
    """Creates missing system taxonomy folders + dynamic sector subfolders without overwriting user renames.

    Uses a transaction-scoped PostgreSQL advisory lock so concurrent calls (e.g. parallel
    `/api/documents/readiness` and `/api/documents/folders` on page load) never double-seed.
    """
    try:
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                {"lock_key": f"doc_folders:{tenant_id}"},
            )
    except Exception:
        pass

    existing = (
        await session.execute(select(DocFolder).where(DocFolder.tenant_id == tenant_id))
    ).scalars().all()
    by_tax: Dict[str, DocFolder] = {f.taxonomy_code: f for f in existing if f.taxonomy_code}

    norm_sectors = normalize_sector_codes(sectors or [])
    plan = build_proposed_folder_plan(norm_sectors)
    created: List[DocFolder] = []

    # Pass 1: top-level categories
    for item in plan:
        if item["parent_taxonomy_code"] is not None:
            continue
        code = item["taxonomy_code"]
        if code in by_tax:
            continue
        folder = DocFolder(
            tenant_id=tenant_id,
            parent_id=None,
            taxonomy_code=code,
            display_name=item["display_name"],
            sector_code=item["sector_code"],
            sort_order=item["sort_order"],
            is_system=True,
        )
        session.add(folder)
        await session.flush()
        by_tax[code] = folder
        created.append(folder)

    # Pass 2: dynamic sector subfolders
    for item in plan:
        if item["parent_taxonomy_code"] is None:
            continue
        code = item["taxonomy_code"]
        if code in by_tax:
            continue
        parent = by_tax.get(item["parent_taxonomy_code"])
        folder = DocFolder(
            tenant_id=tenant_id,
            parent_id=parent.id if parent else None,
            taxonomy_code=code,
            display_name=item["display_name"],
            sector_code=item["sector_code"],
            sort_order=item["sort_order"],
            is_system=True,
        )
        session.add(folder)
        await session.flush()
        by_tax[code] = folder
        created.append(folder)

    return created
