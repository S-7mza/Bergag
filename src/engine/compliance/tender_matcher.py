"""Automatic AO & BDC Tender-to-Vault Compliance Matcher (Wave 1 Hardened).

Produces the 14-column compliance matrix linked to each AO/BDC analysis:
- Separates AO (Art. 27/28/29/43) and BDC (Art. 91 / Arrêté 1692-23) rulebooks.
- Evaluates document age/expiry against the ACTUAL future event date
  (submission, configurable Art. 43 award delivery +30/+60/+90j, BDC 24h confirmation, mobilisation).
- Allows tender-specific documents (`is_tender_specific=True`) to match ONLY their own `source_portal_id`.
- Eliminates false `compliant` when `activity_covered` is missing on activity-scoped rules.
- Verifies multi-subject coverage (M/N active personnel, vehicles, sites, products).
- Verifies consortium members (`consortium_member`) & subcontractors separately.
- Compares `cautionnement_provisoire` amount against `AoDetail.caution_provisoire_mad`.
- Flags legal-vs-RC conflicts as `conflicting_requirements` for qualified human review.
- Never equates `missing_from_hub` with "company does not own this document".
- Never marks an unverified document as `compliant`.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.compliance.bootstrap import ensure_primary_company_entity, seed_compliance_rules
from src.engine.compliance.taxonomy import get_sensitivity_for_doc_type, normalize_sector_codes
from src.engine.compliance.validity_engine import evaluate_document_validity
from src.models.agent import DossierRequirement
from src.models.documents_hub import (
    CompanyAsset,
    CompanyDocument,
    CompanyEntity,
    CompanyPersonnel,
    CompanyProduct,
    CompanySite,
    ComplianceRule,
    DocAcquisitionRequest,
    TenderDocMatch,
)

DEFAULT_AO_AWARD_DELIVERY_OFFSET_DAYS = 30
DEFAULT_BDC_CONFIRM_OFFSET_DAYS = 3
DEFAULT_MOBILISATION_OFFSET_DAYS = 45

_CONFLICT_PATTERNS = (
    (
        re.compile(r"(mod[èe]le\s*9|extrait\s+du\s+rc).{0,40}(moins\s+de\s+3\s+mois|moins\s+de\s+6\s+mois|inf[ée]rieur\s+[àa]\s+3\s+mois)", re.I),
        "Le RC impose une limite d'âge (3 ou 6 mois) au Modèle 9 alors que l'Art. 28 du Décret 2-22-431 n'impose aucune durée maximale universelle — à vérifier par un juriste.",
    ),
    (
        re.compile(r"(barid\s*esign\s+exclusivement|uniquement\s+barid\s+al[\s-]maghrib)", re.I),
        "L'exigence exclusive Barid eSign contredit l'Avis CNCP n° 56/2025 (tout certificat conforme doit être accepté).",
    ),
    (
        re.compile(r"(auto[\s-]?entrepreneur).{0,50}(attestation\s+cnss)", re.I),
        "L'Art. 28 du Décret 2-22-431 ne demande pas l'attestation CNSS standard pour les auto-entrepreneurs — conflit potentiel à vérifier.",
    ),
)

_SECTOR_DETECT_MAP = (
    ("btp", re.compile(r"\b(btp|g[eé]nie\s+civil|voirie|travaux\s+de\s+construction|ma[cç]onnerie|r[eé]habilitation)\b", re.I)),
    ("it_telecom", re.compile(r"\b(informatique|logiciel|serveur|r[ée]seau|t[eé]l[eé]com|passi|cybers[ée]curit[eé]|site\s+web|portail|cloud|ia|licence)\b", re.I)),
    ("cleaning_security", re.compile(r"\b(gardiennage|surveillance|nettoyage|propret[eé]|jardinage|espaces\s+verts)\b", re.I)),
    ("food_catering", re.compile(r"\b(restauration|traiteur|denr[eé]es?\s+alimentaires?|repas|cantine|onssa)\b", re.I)),
    ("healthcare_medical", re.compile(r"\b(m[eé]dic(?:al|aux)|dispositifs?\s+m[eé]dic(?:al|aux)|fongibles?|chirurgic(?:al|aux)|pharmaceutiques?|hospitaliers?|r[ée]actifs?|laboratoire\s+m[eé]dical)\b", re.I)),
    ("bet_lab_architecture", re.compile(r"\b(bureau\s+d['’][eé]tudes|\bbet\b|essais?\s+g[eé]otechniques?|laboratoire\s+btp|architecte|topograph|semac)\b", re.I)),
    ("transport_logistics", re.compile(r"\b(transport\s+routier|transport\s+scolaire|transport\s+du\s+personnel|logistique|fret|livraison\s+frigorifique)\b", re.I)),
    ("waste_management", re.compile(r"\b(d[eé]chets?\s+(?:dangereux|m[eé]dicaux|pharmaceutiques|hospitaliers)|dasri|assainissement)\b", re.I)),
)

# Maps doc_type -> scoped object filter (kind) when verifying M/N operational coverage
_COVERAGE_TARGET_SPECS: Dict[str, Tuple[str, str]] = {
    "food_handler_medical": ("personnel", "food_handler"),
    "agent_carte_pro": ("personnel", "security_agent"),
    "passi_auditor": ("personnel", "auditor"),
    "transport_vehicle_auth": ("assets", "vehicle"),
    "visite_technique": ("assets", "vehicle"),
    "food_vehicle_sanitary": ("assets", "vehicle"),
    "medical_device_reg": ("products", "medical_device"),
    "anrt_equipment_approval": ("products", "telecom_terminal"),
}


# Conditional specialist rules must ONLY appear when explicitly triggered by the tender notice / DCE text
# (never blindly injected by a generic sector fallback).
_SPECIALIST_TRIGGER_MAP: Dict[str, re.Pattern[str]] = {
    "anrt_equipment_approval": re.compile(r"\b(anrt|agr[ée]ment\s+t[ée]l[ée]com|terminal\s+t[ée]l[ée]com|radio[ée]lectriq|wifi\s+industriel|talkie|routeur|modem|switch|gsm|4g|5g|fr[ée]quence\s+radio)\b", re.I),
    "passi_provider": re.compile(r"\b(passi|dgssi|audit\s+de\s+s[ée]curit[ée]|test\s+d['’]intrusion|pentest|syst[èe]me\s+d['’]information\s+sensible|iinf|cybers[ée]curit[ée])\b", re.I),
    "passi_auditor": re.compile(r"\b(passi|dgssi|auditeur\s+qualifi|audit\s+de\s+s[ée]curit[ée]|pentest|test\s+d['’]intrusion)\b", re.I),
    "oem_authorization": re.compile(r"\b(oem|maf|autorisation\s+(?:du\s+)?constructeur|lettre\s+constructeur|revendeur\s+(?:agr[ée][ée]|officiel)|certificat\s+partenaire|manufacturer\s+authorization)\b", re.I),
    "semac_iso_17025": re.compile(r"\b(semac|17025|15189|17020|accr[ée]ditation)\b", re.I),
    "lab_btp_qualification": re.compile(r"\b(laboratoire\s+btp|essais?\s+g[ée]otechniq|lpee|qualif.*laboratoire)\b", re.I),
    "medical_device_reg": re.compile(r"\b(dispositif\s+m[ée]dical|dispositifs\s+m[ée]dicaux|ammps|enregistrement\s+dm|fongibles?\s+m[ée]dicaux?)\b", re.I),
    "food_vehicle_sanitary": re.compile(r"\b(transport\s+(?:frigorifique|alimentaire|de\s+denr[ée]es)|v[ée]hicule\s+(?:frigorifique|isotherme))\b", re.I),
    "waste_hazardous_auth": re.compile(r"\b(d[ée]chets?\s+dangereux|d[ée]chets?\s+industriels?\s+sp[ée]ciaux|loi\s*28-00)\b", re.I),
    "waste_medical_auth": re.compile(r"\b(d[ée]chets?\s+m[ée]dicaux|d[ée]chets?\s+hospitaliers|d[ée]chets?\s+pharmaceutiques|dasri)\b", re.I),
    "transport_vehicle_auth": re.compile(r"\b(transport\s+routier|transport\s+de\s+marchandises|carte\s+d['’]autorisation)\b", re.I),
    "visite_technique": re.compile(r"\b(visite\s+technique|v[ée]hicule|camion|bus|autocar|benne|ambulance)\b", re.I),
    "architect_order_attestation": re.compile(r"\b(architecte|consultation\s+architecturale|concours\s+architectural|ordre\s+des\s+architectes)\b", re.I),
}


def _is_rule_triggered_by_corpus(rule: ComplianceRule, corpus: str) -> bool:
    if rule.mandatory_by_default:
        return True
    pat = _SPECIALIST_TRIGGER_MAP.get(rule.document_type_code)
    if pat is None:
        return True
    return bool(pat.search(corpus or ""))


def detect_tender_sectors(corpus: str, fallback_sectors: Optional[List[str]] = None) -> List[str]:
    found: List[str] = []
    for code, pat in _SECTOR_DETECT_MAP:
        if pat.search(corpus or ""):
            found.append(code)
    if not found and fallback_sectors:
        return normalize_sector_codes(fallback_sectors)
    return found


def _to_date(val: Any) -> Optional[date]:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except Exception:
        return None


def _compute_event_date(
    reference_event: str,
    submission_date: date,
    is_bdc: bool,
    award_delivery_offset_days: int = DEFAULT_AO_AWARD_DELIVERY_OFFSET_DAYS,
) -> date:
    if reference_event == "submission_date":
        return submission_date
    if reference_event == "bdc_confirmation_date":
        return submission_date + timedelta(days=DEFAULT_BDC_CONFIRM_OFFSET_DAYS)
    if reference_event == "award_delivery_date":
        return submission_date + timedelta(
            days=DEFAULT_BDC_CONFIRM_OFFSET_DAYS if is_bdc else max(7, int(award_delivery_offset_days or 30))
        )
    if reference_event in ("contract_start", "execution_cycle"):
        return submission_date + timedelta(days=DEFAULT_MOBILISATION_OFFSET_DAYS)
    return submission_date


def _pick_best_document(
    docs: List[CompanyDocument],
    doc_type_code: str,
    entity: CompanyEntity,
    required_scope_type: str,
    portal_id: int,
) -> tuple[Optional[CompanyDocument], Optional[str], List[CompanyDocument]]:
    """Selects best matching document for (entity, doc_type_code).

    Allows tender-specific files (`is_tender_specific=True`) ONLY when `source_portal_id == portal_id`.
    """
    eligible = [
        d for d in docs
        if d.document_type_code == doc_type_code
        and (not d.is_tender_specific or d.source_portal_id == portal_id)
    ]
    if not eligible:
        return None, None, []

    same_entity = [d for d in eligible if d.entity_id == entity.id]
    if not same_entity:
        return eligible[0], "wrong_legal_entity", []

    # Prefer exact tender-bound version for this portal, then confirmed, then latest expiry/issue
    same_entity.sort(
        key=lambda d: (
            1 if (d.is_tender_specific and d.source_portal_id == portal_id) else 0,
            1 if d.verification_status == "confirmed" else 0,
            d.expiry_date or date.min,
            d.issue_date or date.min,
        ),
        reverse=True,
    )
    chosen = same_entity[0]
    if required_scope_type in ("person", "vehicle", "product", "site") and chosen.scope_type != required_scope_type:
        return chosen, "wrong_subject_scope", same_entity
    return chosen, None, same_entity


def _default_workflow_path(rule: Optional[ComplianceRule]) -> str:
    if rule and isinstance(rule.authority_procedure_json, dict):
        wp = rule.authority_procedure_json.get("workflow_path")
        if wp in ("A_generate", "B_authority", "C_private_issuer", "D_internal_prep", "E_legal_review"):
            return wp
    return "E_legal_review"


async def _load_entity_coverage_targets(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    entity_id: uuid.UUID,
) -> Dict[str, List[Tuple[uuid.UUID, str, str]]]:
    """Loads active scoped objects for M/N compliance coverage checks."""
    personnel = (
        await session.execute(
            select(CompanyPersonnel).where(
                CompanyPersonnel.tenant_id == tenant_id,
                CompanyPersonnel.entity_id == entity_id,
                CompanyPersonnel.is_active.is_(True),
            )
        )
    ).scalars().all()
    assets = (
        await session.execute(
            select(CompanyAsset).where(
                CompanyAsset.tenant_id == tenant_id,
                CompanyAsset.entity_id == entity_id,
                CompanyAsset.is_active.is_(True),
            )
        )
    ).scalars().all()
    products = (
        await session.execute(
            select(CompanyProduct).where(
                CompanyProduct.tenant_id == tenant_id,
                CompanyProduct.entity_id == entity_id,
                CompanyProduct.is_active.is_(True),
            )
        )
    ).scalars().all()
    sites = (
        await session.execute(
            select(CompanySite).where(
                CompanySite.tenant_id == tenant_id,
                CompanySite.entity_id == entity_id,
                CompanySite.is_active.is_(True),
            )
        )
    ).scalars().all()
    return {
        "personnel": [(p.id, p.full_name, p.person_category) for p in personnel],
        "assets": [(a.id, a.name, a.asset_type) for a in assets],
        "products": [(pr.id, pr.product_name, pr.product_category) for pr in products],
        "sites": [(s.id, s.site_name, s.site_type) for s in sites],
    }


def _check_multi_subject_coverage(
    doc_type_code: str,
    entity_docs: List[CompanyDocument],
    targets: Dict[str, List[Tuple[uuid.UUID, str, str]]],
    eval_date: date,
    ref_today: date,
    rule: ComplianceRule,
) -> Optional[Tuple[int, int, List[str]]]:
    """Returns `(covered, total, missing_labels)` if scoped operational objects exist for this rule."""
    spec = _COVERAGE_TARGET_SPECS.get(doc_type_code)
    if not spec:
        return None
    bucket_key, kind_prefix = spec
    items = [it for it in targets.get(bucket_key, []) if kind_prefix in (it[2] or "").lower()]
    if not items:
        return None

    fk_attr = {
        "personnel": "person_id",
        "assets": "asset_id",
        "products": "product_id",
        "sites": "site_id",
    }[bucket_key]

    covered = 0
    missing: List[str] = []
    for obj_id, obj_name, _ in items:
        matching_obj_docs = [d for d in entity_docs if getattr(d, fk_attr, None) == obj_id]
        ok = False
        for d in matching_obj_docs:
            ev = evaluate_document_validity(
                verification_status=d.verification_status,
                validity_rule_type=rule.validity_rule_type or d.validity_rule_type,
                issue_date=d.issue_date,
                expiry_date=d.expiry_date,
                next_review_date=d.next_review_date,
                max_age_days=rule.max_age_days,
                target_date=eval_date,
                today=ref_today,
            )
            if ev.status == "compliant":
                ok = True
                break
        if ok:
            covered += 1
        else:
            missing.append(obj_name)
    return covered, len(items), missing


async def match_tender_against_hub(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    portal_id: int,
    source_type: str,
    title: str,
    deadline_at: Any = None,
    dce_text: str = "",
    caution_required_mad: Optional[float] = None,
    award_delivery_offset_days: int = DEFAULT_AO_AWARD_DELIVERY_OFFSET_DAYS,
    persist: bool = True,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Evaluates a tender (AO or BDC) against the tenant's Documents Hub and returns the 14-column matrix."""
    ref_today = today or date.today()
    is_bdc = (source_type or "bdc").lower() != "ao"
    proc_type = "bdc" if is_bdc else "ao"
    submission_date = _to_date(deadline_at) or (ref_today + timedelta(days=7 if is_bdc else 21))

    primary_entity = await ensure_primary_company_entity(session, tenant_id)
    all_entities = (
        await session.execute(
            select(CompanyEntity).where(
                CompanyEntity.tenant_id == tenant_id,
                CompanyEntity.is_active.is_(True),
            )
        )
    ).scalars().all()
    eval_entities: List[CompanyEntity] = [primary_entity]
    if primary_entity.bidder_type == "consortium":
        for ent in all_entities:
            if ent.id != primary_entity.id and ent.entity_role in ("consortium_member", "subcontractor"):
                eval_entities.append(ent)

    rules = (
        await session.execute(select(ComplianceRule).where(ComplianceRule.is_active.is_(True)))
    ).scalars().all()
    if not rules:
        # Read-safe fallback: only seed if running outside tenant RLS or test sqlite
        try:
            await seed_compliance_rules(session)
            rules = (
                await session.execute(select(ComplianceRule).where(ComplianceRule.is_active.is_(True)))
            ).scalars().all()
        except Exception:
            rules = []

    docs = (
        await session.execute(
            select(CompanyDocument).where(
                CompanyDocument.tenant_id == tenant_id,
                CompanyDocument.archived_at.is_(None),
            )
        )
    ).scalars().all()

    open_reqs = (
        await session.execute(
            select(DocAcquisitionRequest).where(
                DocAcquisitionRequest.tenant_id == tenant_id,
                DocAcquisitionRequest.status.in_(
                    ("to_prepare", "ready_for_submission", "submitted", "awaiting_info", "under_review")
                ),
            )
        )
    ).scalars().all()
    open_req_by_key = {(r.entity_id, r.document_type_code): r for r in open_reqs}
    open_req_by_type = {r.document_type_code: r for r in open_reqs}

    dossier_reqs = (
        await session.execute(
            select(DossierRequirement).where(
                DossierRequirement.tenant_id == tenant_id,
                DossierRequirement.portal_id == portal_id,
            )
        )
    ).scalars().all()

    targets_by_entity: Dict[uuid.UUID, Dict[str, List[Tuple[uuid.UUID, str, str]]]] = {}
    for ent in eval_entities:
        targets_by_entity[ent.id] = await _load_entity_coverage_targets(session, tenant_id, ent.id)

    corpus = f"{title or ''}\n{(dce_text or '')[:24000]}"
    # Never blindly inherit the company's own sectors onto unrelated tenders (e.g. SEO/marketing BDC)
    tender_sectors = detect_tender_sectors(corpus, fallback_sectors=None)

    # Detect potential legal-vs-RC conflicts
    detected_conflicts: List[str] = []
    for pat, note in _CONFLICT_PATTERNS:
        if pat.search(corpus):
            detected_conflicts.append(note)

    matrix_rows: List[Dict[str, Any]] = []
    evidence_overrides: Dict[str, Dict[str, Any]] = {}

    # Track whether caution is explicitly required by AoDetail
    caution_is_required = bool(caution_required_mad and float(caution_required_mad) > 0)

    for ent in eval_entities:
        applicable_rules = [
            r for r in rules
            if r.procedure_type in (proc_type, "both")
            and ("*" in (r.bidder_types or ["*"]) or ent.bidder_type in (r.bidder_types or []))
            and ("*" in (r.sectors or ["*"]) or bool(set(r.sectors or []) & set(tender_sectors)))
            and _is_rule_triggered_by_corpus(r, corpus)
        ]
        # Avoid duplicating groupement/global tender-only rules for non-primary members
        if ent.id != primary_entity.id:
            applicable_rules = [
                r for r in applicable_rules
                if r.document_type_code not in ("convention_groupement", "acte_engagement", "bpde", "cautionnement_provisoire", "devis_bdc")
            ]

        for rule in applicable_rules:
            eval_date = _compute_event_date(
                rule.reference_event, submission_date, is_bdc, award_delivery_offset_days=award_delivery_offset_days
            )
            matched_doc, scope_err, entity_docs = _pick_best_document(
                docs, rule.document_type_code, ent, rule.scope_type, portal_id
            )
            pending_req = open_req_by_key.get((ent.id, rule.document_type_code)) or (
                open_req_by_type.get(rule.document_type_code) if ent.id == primary_entity.id else None
            )
            action_type = _default_workflow_path(rule)
            is_mandatory = bool(rule.mandatory_by_default)
            if rule.document_type_code == "cautionnement_provisoire" and caution_is_required:
                is_mandatory = True

            risk_level = "high" if is_mandatory else "medium"
            required_action = ""
            compliance_status = "missing_from_hub"
            ev_snapshot: Dict[str, Any] = {}
            coverage_note = ""

            # 1. Check multi-subject operational coverage (M/N personnel/vehicles/products)
            cov = _check_multi_subject_coverage(
                rule.document_type_code, entity_docs, targets_by_entity.get(ent.id, {}), eval_date, ref_today, rule
            )

            if scope_err in ("wrong_legal_entity", "wrong_subject_scope"):
                compliance_status = scope_err
                risk_level = "critical" if is_mandatory else "high"
                required_action = (
                    f"Fournir une pièce au nom de {ent.legal_name}."
                    if scope_err == "wrong_legal_entity"
                    else f"Lier un document couvrant le bon périmètre ({rule.scope_type})."
                )
            elif cov is not None and cov[0] < cov[1]:
                covered_cnt, total_cnt, missing_names = cov
                sample = ", ".join(missing_names[:4]) + ("..." if len(missing_names) > 4 else "")
                compliance_status = "wrong_subject_scope"
                risk_level = "critical" if is_mandatory else "high"
                coverage_note = f"{covered_cnt}/{total_cnt} couvert(s)"
                required_action = f"Couverture incomplète ({covered_cnt}/{total_cnt}) — manquants/expirés : {sample}."
                ev_snapshot = {"coverage": f"{covered_cnt}/{total_cnt}", "missing": missing_names[:10]}
            elif matched_doc is not None:
                ev = evaluate_document_validity(
                    verification_status=matched_doc.verification_status,
                    validity_rule_type=rule.validity_rule_type or matched_doc.validity_rule_type,
                    issue_date=matched_doc.issue_date,
                    expiry_date=matched_doc.expiry_date,
                    next_review_date=matched_doc.next_review_date,
                    max_age_days=rule.max_age_days,
                    estimated_lead_time_days=matched_doc.estimated_lead_time_days or rule.default_lead_time_days,
                    needs_review_reason=matched_doc.needs_review_reason,
                    target_date=eval_date,
                    today=ref_today,
                )
                compliance_status = ev.status
                risk_level = ev.risk_level
                ev_snapshot = {
                    "issue_date": matched_doc.issue_date.isoformat() if matched_doc.issue_date else None,
                    "expiry_date": matched_doc.expiry_date.isoformat() if matched_doc.expiry_date else None,
                    "verification_status": matched_doc.verification_status,
                    "activity_covered": matched_doc.activity_covered or "",
                    "days_remaining": ev.days_remaining,
                    "age_at_event_days": ev.age_at_event_days,
                    "reasons": list(ev.reasons),
                }

                # Guardrail: caution amount verification against AoDetail.caution_provisoire_mad
                if (
                    compliance_status == "compliant"
                    and rule.document_type_code == "cautionnement_provisoire"
                    and caution_is_required
                ):
                    doc_amt = (matched_doc.metadata_json or {}).get("amount_mad")
                    if doc_amt is None:
                        compliance_status = "awaiting_verification"
                        risk_level = "high"
                        required_action = f"Vérifier que le montant de la caution couvre {int(caution_required_mad):,} DH (montant non renseigné)."
                    elif float(doc_amt) < float(caution_required_mad):
                        compliance_status = "wrong_activity_or_scope"
                        risk_level = "critical"
                        required_action = f"Montant caution insuffisant : {int(float(doc_amt)):,} DH < {int(float(caution_required_mad)):,} DH requis par l'avis/RC."

                # Guardrail: activity-scoped certificates with empty activity_covered must not silently read 'compliant'
                elif (
                    compliance_status == "compliant"
                    and rule.scope_type == "activity"
                    and not (matched_doc.activity_covered or "").strip()
                ):
                    compliance_status = "awaiting_verification"
                    risk_level = "medium"
                    required_action = "Activité / classe / domaine couvert non renseigné — vérifier la correspondance avec l'objet du marché."

                if not required_action:
                    if compliance_status == "compliant":
                        required_action = "Aucune action immédiate — pièce vérifiée."
                    elif compliance_status == "awaiting_verification":
                        required_action = "; ".join(ev.reasons) or "Vérifier et confirmer les métadonnées/dates du document."
                    elif compliance_status in ("expired", "max_age_exceeded", "expiring_before_required_stage"):
                        required_action = f"Renouveler avant le {eval_date.isoformat()} ({'; '.join(ev.reasons)})"
                    else:
                        required_action = "; ".join(ev.reasons) or "Mettre à jour la pièce."
            elif pending_req is not None:
                compliance_status = "pending_issuance_or_renewal"
                risk_level = "high" if is_mandatory else "medium"
                required_action = f"Demande en cours ({pending_req.status}) — réf. {pending_req.reference_number or 'à compléter'}."
            else:
                compliance_status = "missing_from_hub"
                risk_level = "critical" if (is_mandatory and rule.required_stage == "bid_submission") else "high"
                required_action = "Non présent dans le coffre (vérifier si vous possédez déjà la pièce ou lancer la demande)."

            action_deadline = eval_date - timedelta(days=rule.default_lead_time_days or 3)
            if action_deadline < ref_today:
                action_deadline = ref_today

            mk = f"rule:{rule.rule_code}" if ent.id == primary_entity.id else f"rule:{rule.rule_code}:{ent.id}"
            entity_label = f"{ent.legal_name} ({ent.entity_role if not ent.is_primary else rule.scope_type})"
            if coverage_note:
                entity_label = f"{entity_label} · {coverage_note}"

            row_dict: Dict[str, Any] = {
                "match_key": mk,
                "requirement_id": None,
                "rule_code": rule.rule_code,
                "document_type_code": rule.document_type_code,
                "entity_id": str(ent.id),
                "requirement": rule.title_fr,
                "source_category": rule.source_category,
                "source_ref": rule.source_reference,
                "source_page_clause": rule.source_reference,
                "required_stage": rule.required_stage,
                "is_mandatory": is_mandatory,
                "entity_scope": entity_label,
                "matched_document_id": str(matched_doc.id) if matched_doc else None,
                "matched_document_title": matched_doc.title if matched_doc else None,
                "matched_version_id": str(matched_doc.current_version_id) if (matched_doc and matched_doc.current_version_id) else None,
                "sensitivity_level": (
                    matched_doc.sensitivity_level
                    if matched_doc
                    else get_sensitivity_for_doc_type(rule.document_type_code)
                ),
                "document_issue_date": matched_doc.issue_date.isoformat() if (matched_doc and matched_doc.issue_date) else None,
                "document_expiry_condition": (
                    matched_doc.expiry_date.isoformat()
                    if (matched_doc and matched_doc.expiry_date)
                    else (f"< {rule.max_age_days} j ({rule.reference_event})" if rule.max_age_days else rule.validity_rule_type)
                ),
                "verification_status": matched_doc.verification_status if matched_doc else "not_found_in_hub",
                "compliance_status": compliance_status,
                "risk_level": risk_level,
                "evaluated_against_date": eval_date.isoformat(),
                "evaluated_event": rule.reference_event,
                "action_type": action_type,
                "required_action": required_action,
                "action_deadline": action_deadline.isoformat(),
                "evidence_snapshot": ev_snapshot,
            }
            matrix_rows.append(row_dict)

            if ent.id == primary_entity.id:
                v3_key_map = {
                    "devis_bdc": "DOC-SUB-DEVIS",
                    "esign_certificate_meta": "DOC-SUB-ESIG",
                    "acte_engagement": "DOC-SUB-FIN",
                    "cautionnement_provisoire": "DOC-SUB-CAUTION",
                    "declaration_honneur": "DOC-SUB-DH",
                    "bpde": "DOC-SUB-BPDE",
                    "cps_rc_signed": "DOC-SUB-CPS",
                    "attestation_fiscale": "DOC-AWARD-FISC",
                    "attestation_cnss": "DOC-AWARD-CNSS",
                    "rc_modele_9": "DOC-AWARD-RC",
                    "statuts_societe": "DOC-COND-STATUTS",
                    "procuration_pouvoirs": "DOC-COND-POUVOIRS",
                    "technical_reference": "DOC-TECH-REF",
                    "cv_diploma": "DOC-TECH-CV",
                    "assurance_rc_pro": "DOC-AWARD-ASSUR",
                    "btp_qualification": "DOC-COND-QUALIF",
                }
                v3_doc_id = v3_key_map.get(rule.document_type_code)
                if v3_doc_id:
                    if compliance_status == "compliant":
                        ev_st = "PROVIDED_AND_VALID"
                    elif compliance_status in ("expired", "max_age_exceeded", "expiring_before_required_stage"):
                        ev_st = "PROVIDED_BUT_EXPIRED"
                    elif compliance_status in ("wrong_legal_entity", "wrong_subject_scope", "wrong_activity_or_scope"):
                        ev_st = "PROVIDED_BUT_SCOPE_MISMATCH"
                    else:
                        ev_st = "NOT_PROVIDED"
                    evidence_overrides[v3_doc_id] = {
                        "evidence_status": ev_st,
                        "issuer": matched_doc.issuing_authority if matched_doc else None,
                        "notes": required_action,
                    }

    # Include tender-specific DossierRequirement clauses extracted from RC/CPS
    for req in dossier_reqs:
        is_conflict = bool(req.is_conflict)
        matrix_rows.append({
            "match_key": f"req:{req.req_id}",
            "requirement_id": str(req.id),
            "rule_code": req.rule_code,
            "document_type_code": req.document_type_code,
            "entity_id": str(primary_entity.id),
            "requirement": req.text,
            "source_category": req.source_category or "tender_specific",
            "source_ref": req.source_file,
            "source_page_clause": f"{req.source_file} p.{req.source_page}" + (f" · {req.source_clause}" if req.source_clause else ""),
            "required_stage": req.required_stage or "bid_submission",
            "is_mandatory": req.req_class in ("eliminatory", "mandatory"),
            "entity_scope": req.entity_scope or primary_entity.legal_name,
            "matched_document_id": None,
            "matched_document_title": None,
            "matched_version_id": None,
            "document_issue_date": None,
            "document_expiry_condition": "Selon RC/CPS",
            "verification_status": "pending_review",
            "compliance_status": "conflicting_requirements" if is_conflict else "not_uploaded_unknown",
            "risk_level": "critical" if is_conflict or req.req_class == "eliminatory" else "medium",
            "evaluated_against_date": submission_date.isoformat(),
            "evaluated_event": "submission_date",
            "action_type": "E_legal_review" if is_conflict else "D_internal_prep",
            "required_action": req.conflict_note if is_conflict and req.conflict_note else "Vérifier l'exigence dans le RC/CPS et lier la pièce justificative.",
            "action_deadline": submission_date.isoformat(),
            "evidence_snapshot": {},
        })

    # Surface detected legal-vs-RC conflicts explicitly
    for idx, note in enumerate(detected_conflicts, 1):
        matrix_rows.append({
            "match_key": f"conflict:{idx}",
            "requirement_id": None,
            "rule_code": None,
            "document_type_code": None,
            "entity_id": str(primary_entity.id),
            "requirement": f"Conflit réglementaire potentiel #{idx}",
            "source_category": "tender_specific",
            "source_ref": "RC / CPS vs Législation",
            "source_page_clause": "À confirmer par revue humaine",
            "required_stage": "bid_submission",
            "is_mandatory": True,
            "entity_scope": primary_entity.legal_name,
            "matched_document_id": None,
            "matched_document_title": None,
            "matched_version_id": None,
            "document_issue_date": None,
            "document_expiry_condition": "Revue juridique requise",
            "verification_status": "pending_review",
            "compliance_status": "conflicting_requirements",
            "risk_level": "critical",
            "evaluated_against_date": submission_date.isoformat(),
            "evaluated_event": "submission_date",
            "action_type": "E_legal_review",
            "required_action": note,
            "action_deadline": ref_today.isoformat(),
            "evidence_snapshot": {"conflict": True},
        })

    if persist:
        existing = {
            m.match_key: m
            for m in (
                await session.execute(
                    select(TenderDocMatch).where(
                        TenderDocMatch.tenant_id == tenant_id,
                        TenderDocMatch.portal_id == portal_id,
                    )
                )
            ).scalars().all()
        }
        for row in matrix_rows:
            mk = row["match_key"]
            rec = existing.get(mk)
            if rec is None:
                rec = TenderDocMatch(tenant_id=tenant_id, portal_id=portal_id, match_key=mk)
                session.add(rec)
            rec.requirement_id = uuid.UUID(row["requirement_id"]) if row["requirement_id"] else None
            rec.rule_code = row["rule_code"]
            rec.document_type_code = row["document_type_code"]
            rec.requirement_label = row["requirement"]
            rec.source_category = row["source_category"]
            rec.source_ref = row["source_ref"][:255]
            rec.source_page_clause = row["source_page_clause"][:160]
            rec.required_stage = row["required_stage"]
            rec.is_mandatory = bool(row["is_mandatory"])
            rec.entity_scope_label = row["entity_scope"][:255]
            rec.matched_document_id = uuid.UUID(row["matched_document_id"]) if row["matched_document_id"] else None
            rec.matched_version_id = uuid.UUID(row["matched_version_id"]) if row["matched_version_id"] else None
            rec.compliance_status = row["compliance_status"]
            rec.risk_level = row["risk_level"]
            rec.evaluated_against_date = _to_date(row["evaluated_against_date"])
            rec.evaluated_event = row["evaluated_event"]
            rec.action_type = row["action_type"]
            rec.required_action = row["required_action"]
            rec.action_deadline = _to_date(row["action_deadline"])
            rec.evidence_snapshot_json = row["evidence_snapshot"]
        await session.flush()

    summary = {
        "total": len(matrix_rows),
        "compliant": sum(1 for r in matrix_rows if r["compliance_status"] == "compliant"),
        "missing_from_hub": sum(1 for r in matrix_rows if r["compliance_status"] == "missing_from_hub"),
        "expired_or_at_risk": sum(
            1 for r in matrix_rows if r["compliance_status"] in ("expired", "max_age_exceeded", "expiring_before_required_stage")
        ),
        "awaiting_verification": sum(1 for r in matrix_rows if r["compliance_status"] in ("awaiting_verification", "not_uploaded_unknown")),
        "scope_issues": sum(
            1 for r in matrix_rows if r["compliance_status"] in ("wrong_legal_entity", "wrong_activity_or_scope", "wrong_subject_scope")
        ),
        "conflicts": sum(1 for r in matrix_rows if r["compliance_status"] == "conflicting_requirements"),
        "pending_requests": sum(1 for r in matrix_rows if r["compliance_status"] == "pending_issuance_or_renewal"),
    }

    return {
        "portal_id": portal_id,
        "procedure_type": proc_type,
        "bidder_type": primary_entity.bidder_type,
        "entity_name": primary_entity.legal_name,
        "entities_checked": len(eval_entities),
        "detected_sectors": tender_sectors,
        "dce_text_analyzed": bool((dce_text or "").strip()),
        "award_delivery_offset_days": int(award_delivery_offset_days or 30),
        "caution_required_mad": float(caution_required_mad) if caution_is_required else None,
        "submission_reference_date": submission_date.isoformat(),
        "summary": summary,
        "rows": matrix_rows,
        "v3_evidence_overrides": evidence_overrides,
        "notice": (
            "Analyse indicative basée sur le coffre documentaire de l'entreprise. "
            "« Absent du coffre » ne signifie pas que l'entreprise ne possède pas la pièce."
        ),
    }
