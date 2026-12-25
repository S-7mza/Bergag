"""Automatic AO & BDC Tender-to-Vault Compliance Matcher.

Produces the 14-column compliance matrix linked to each AO/BDC analysis:
- Separates AO (Art. 27/28/29/43) and BDC (Art. 91 / Arrêté 1692-23) rulebooks.
- Evaluates document age/expiry against the ACTUAL future event date
  (submission, Art. 43 award delivery, BDC 24h confirmation, contract mobilisation/execution).
- Flags legal-vs-RC conflicts as `conflicting_requirements` rather than silently resolving them.
- Never equates `missing_from_hub` with "company does not own this document".
- Never marks an unverified document as `compliant`.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional
import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.compliance.bootstrap import ensure_primary_company_entity, seed_compliance_rules
from src.engine.compliance.taxonomy import get_label_for_doc_type, normalize_sector_codes
from src.engine.compliance.validity_engine import evaluate_document_validity
from src.models.agent import DossierRequirement
from src.models.documents_hub import (
    CompanyDocument,
    CompanyEntity,
    ComplianceRule,
    DocAcquisitionRequest,
    TenderDocMatch,
)

# Conservative default offsets when exact future procedural dates are not yet published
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
    ("healthcare_medical", re.compile(r"\b(m[eé]dical|dispositif\s+m[eé]dical|fongible|chirurgical|pharmaceutique|hospitalier|r[ée]actif|laboratoire\s+m[eé]dical)\b", re.I)),
    ("bet_lab_architecture", re.compile(r"\b(bureau\s+d['’][eé]tudes|\bbet\b|essais?\s+g[eé]otechniques?|laboratoire\s+btp|architecte|topograph|semac)\b", re.I)),
    ("transport_logistics", re.compile(r"\b(transport\s+routier|transport\s+scolaire|transport\s+du\s+personnel|logistique|fret|livraison\s+frigorifique)\b", re.I)),
    ("waste_management", re.compile(r"\b(d[eé]chets?\s+(?:dangereux|m[eé]dicaux|pharmaceutiques|hospitaliers)|dasri|assainissement)\b", re.I)),
)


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


def _compute_event_date(reference_event: str, submission_date: date, is_bdc: bool) -> date:
    if reference_event == "submission_date":
        return submission_date
    if reference_event == "bdc_confirmation_date":
        return submission_date + timedelta(days=DEFAULT_BDC_CONFIRM_OFFSET_DAYS)
    if reference_event == "award_delivery_date":
        return submission_date + timedelta(days=DEFAULT_BDC_CONFIRM_OFFSET_DAYS if is_bdc else DEFAULT_AO_AWARD_DELIVERY_OFFSET_DAYS)
    if reference_event in ("contract_start", "execution_cycle"):
        return submission_date + timedelta(days=DEFAULT_MOBILISATION_OFFSET_DAYS)
    return submission_date


def _pick_best_document(
    docs: List[CompanyDocument],
    doc_type_code: str,
    entity: CompanyEntity,
    required_scope_type: str,
) -> tuple[Optional[CompanyDocument], Optional[str]]:
    """Selects best matching non-archived reusable document for (entity, doc_type_code)."""
    same_type = [d for d in docs if d.document_type_code == doc_type_code and not d.is_tender_specific]
    if not same_type:
        return None, None

    same_entity = [d for d in same_type if d.entity_id == entity.id]
    if not same_entity:
        return same_type[0], "wrong_legal_entity"

    # Prefer confirmed, then latest expiry/issue date
    same_entity.sort(
        key=lambda d: (
            1 if d.verification_status == "confirmed" else 0,
            d.expiry_date or date.min,
            d.issue_date or date.min,
        ),
        reverse=True,
    )
    chosen = same_entity[0]
    if required_scope_type in ("person", "vehicle", "product", "site") and chosen.scope_type != required_scope_type:
        return chosen, "wrong_subject_scope"
    return chosen, None


def _default_workflow_path(rule: Optional[ComplianceRule]) -> str:
    if rule and isinstance(rule.authority_procedure_json, dict):
        wp = rule.authority_procedure_json.get("workflow_path")
        if wp in ("A_generate", "B_authority", "C_private_issuer", "D_internal_prep", "E_legal_review"):
            return wp
    return "E_legal_review"


async def match_tender_against_hub(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    portal_id: int,
    source_type: str,
    title: str,
    deadline_at: Any = None,
    dce_text: str = "",
    persist: bool = True,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Evaluates a tender (AO or BDC) against the tenant's Documents Hub and returns the 14-column matrix."""
    ref_today = today or date.today()
    is_bdc = (source_type or "bdc").lower() != "ao"
    proc_type = "bdc" if is_bdc else "ao"
    submission_date = _to_date(deadline_at) or (ref_today + timedelta(days=7 if is_bdc else 21))

    entity = await ensure_primary_company_entity(session, tenant_id)
    rules = (
        await session.execute(select(ComplianceRule).where(ComplianceRule.is_active.is_(True)))
    ).scalars().all()
    if not rules:
        await seed_compliance_rules(session)
        rules = (
            await session.execute(select(ComplianceRule).where(ComplianceRule.is_active.is_(True)))
        ).scalars().all()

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
    open_req_by_type = {r.document_type_code: r for r in open_reqs}

    dossier_reqs = (
        await session.execute(
            select(DossierRequirement).where(
                DossierRequirement.tenant_id == tenant_id,
                DossierRequirement.portal_id == portal_id,
            )
        )
    ).scalars().all()

    corpus = f"{title or ''}\n{(dce_text or '')[:16000]}"
    tender_sectors = detect_tender_sectors(corpus, fallback_sectors=list(entity.sectors or []))

    # Detect potential legal-vs-RC conflicts
    detected_conflicts: List[str] = []
    for pat, note in _CONFLICT_PATTERNS:
        if pat.search(corpus):
            detected_conflicts.append(note)

    matrix_rows: List[Dict[str, Any]] = []
    evidence_overrides: Dict[str, Dict[str, Any]] = {}

    applicable_rules = [
        r for r in rules
        if r.procedure_type in (proc_type, "both")
        and ("*" in (r.bidder_types or ["*"]) or entity.bidder_type in (r.bidder_types or []))
        and ("*" in (r.sectors or ["*"]) or bool(set(r.sectors or []) & set(tender_sectors)))
    ]

    for rule in applicable_rules:
        eval_date = _compute_event_date(rule.reference_event, submission_date, is_bdc)
        matched_doc, scope_err = _pick_best_document(docs, rule.document_type_code, entity, rule.scope_type)
        pending_req = open_req_by_type.get(rule.document_type_code)
        action_type = _default_workflow_path(rule)
        risk_level = "high" if rule.mandatory_by_default else "medium"
        required_action = ""
        compliance_status = "missing_from_hub"
        ev_snapshot: Dict[str, Any] = {}

        if scope_err in ("wrong_legal_entity", "wrong_subject_scope"):
            compliance_status = scope_err
            risk_level = "critical" if rule.mandatory_by_default else "high"
            required_action = (
                "Fournir une pièce au nom de la bonne entité juridique."
                if scope_err == "wrong_legal_entity"
                else f"Lier un document couvrant le bon périmètre ({rule.scope_type})."
            )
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
                "days_remaining": ev.days_remaining,
                "age_at_event_days": ev.age_at_event_days,
                "reasons": ev.reasons,
            }
            if compliance_status == "compliant":
                required_action = "Aucune action immédiate — pièce vérifiée."
            elif compliance_status == "awaiting_verification":
                required_action = "Vérifier et confirmer les métadonnées/dates du document."
            elif compliance_status in ("expired", "max_age_exceeded", "expiring_before_required_stage"):
                required_action = f"Renouveler avant le {eval_date.isoformat()} ({'; '.join(ev.reasons)})"
            else:
                required_action = "; ".join(ev.reasons) or "Mettre à jour la pièce."
        elif pending_req is not None:
            compliance_status = "pending_issuance_or_renewal"
            risk_level = "high" if rule.mandatory_by_default else "medium"
            required_action = f"Demande en cours ({pending_req.status}) — réf. {pending_req.reference_number or 'à compléter'}."
        else:
            compliance_status = "missing_from_hub"
            risk_level = "critical" if (rule.mandatory_by_default and rule.required_stage == "bid_submission") else "high"
            required_action = (
                "Non présent dans le coffre (vérifier si vous possédez déjà la pièce ou lancer la demande)."
            )

        action_deadline = eval_date - timedelta(days=rule.default_lead_time_days or 3)
        if action_deadline < ref_today:
            action_deadline = ref_today

        row_dict: Dict[str, Any] = {
            "match_key": f"rule:{rule.rule_code}",
            "requirement_id": None,
            "rule_code": rule.rule_code,
            "document_type_code": rule.document_type_code,
            "requirement": rule.title_fr,
            "source_category": rule.source_category,
            "source_ref": rule.source_reference,
            "source_page_clause": rule.source_reference,
            "required_stage": rule.required_stage,
            "is_mandatory": rule.mandatory_by_default,
            "entity_scope": f"{entity.legal_name} ({rule.scope_type})",
            "matched_document_id": str(matched_doc.id) if matched_doc else None,
            "matched_document_title": matched_doc.title if matched_doc else None,
            "matched_version_id": str(matched_doc.current_version_id) if (matched_doc and matched_doc.current_version_id) else None,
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

        # Populate V3 documentation register overrides seamlessly
        v3_key_map = {
            "devis_bdc": "DOC-SUB-DEVIS",
            "esign_certificate_meta": "DOC-SUB-ESIG",
            "acte_engagement": "DOC-SUB-FIN",
            "cautionnement_provisoire": "DOC-SUB-CAUTION",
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

    # Include any tender-specific `DossierRequirement` clauses extracted from RC/CPS
    for req in dossier_reqs:
        is_conflict = bool(req.is_conflict)
        matrix_rows.append({
            "match_key": f"req:{req.req_id}",
            "requirement_id": str(req.id),
            "rule_code": req.rule_code,
            "document_type_code": req.document_type_code,
            "requirement": req.text,
            "source_category": req.source_category or "tender_specific",
            "source_ref": req.source_file,
            "source_page_clause": f"{req.source_file} p.{req.source_page}" + (f" · {req.source_clause}" if req.source_clause else ""),
            "required_stage": req.required_stage or "bid_submission",
            "is_mandatory": req.req_class in ("eliminatory", "mandatory"),
            "entity_scope": req.entity_scope or entity.legal_name,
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
            "requirement": f"Conflit réglementaire potentiel #{idx}",
            "source_category": "tender_specific",
            "source_ref": "RC / CPS vs Législation",
            "source_page_clause": "À confirmer par revue humaine",
            "required_stage": "bid_submission",
            "is_mandatory": True,
            "entity_scope": entity.legal_name,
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
        "conflicts": sum(1 for r in matrix_rows if r["compliance_status"] == "conflicting_requirements"),
        "pending_requests": sum(1 for r in matrix_rows if r["compliance_status"] == "pending_issuance_or_renewal"),
    }

    return {
        "portal_id": portal_id,
        "procedure_type": proc_type,
        "bidder_type": entity.bidder_type,
        "entity_name": entity.legal_name,
        "detected_sectors": tender_sectors,
        "submission_reference_date": submission_date.isoformat(),
        "summary": summary,
        "rows": matrix_rows,
        "v3_evidence_overrides": evidence_overrides,
        "notice": (
            "Analyse indicative basée sur le coffre documentaire de l'entreprise. "
            "« Absent du coffre » ne signifie pas que l'entreprise ne possède pas la pièce."
        ),
    }
