"""Company-wide Documentation Readiness Dashboard & Priority Queue Service."""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.compliance.bootstrap import ensure_primary_company_entity, seed_compliance_rules
from src.engine.compliance.taxonomy import get_label_for_doc_type, normalize_sector_codes
from src.engine.compliance.validity_engine import evaluate_document_validity
from src.models.documents_hub import (
    CompanyDocument,
    CompanyEntity,
    ComplianceRule,
    DocAcquisitionRequest,
)


_STAGE_ORDER: Dict[str, int] = {
    "bid_submission": 1,
    "provisional_award": 2,
    "pre_mobilisation": 3,
    "execution": 4,
    "renewal": 5,
}

_STAGE_MISSING_REASON: Dict[str, str] = {
    "bid_submission": "Pièce absente du coffre — requise dès le dépôt de l'offre.",
    "provisional_award": "Pièce absente du coffre — à fournir sous délai court en cas d'attribution (Art. 43 / BDC).",
    "pre_mobilisation": "Pièce absente du coffre — requise avant le démarrage ou la mobilisation.",
    "execution": "Pièce absente du coffre — requise pendant l'exécution du marché.",
    "renewal": "Pièce absente du coffre — requise pour le renouvellement.",
}

_STAGE_CONSEQUENCE: Dict[str, str] = {
    "bid_submission": "Risque de rejet de l'offre dès l'ouverture des plis.",
    "provisional_award": "Risque de retrait de l'attribution provisoire faute de réponse dans le délai légal.",
    "pre_mobilisation": "Peut bloquer l'ordre de service ou la mobilisation.",
    "execution": "Peut bloquer les attachements, paiements ou réceptions.",
}

_PROC_ORDER: Dict[str, int] = {"both": 0, "ao": 1, "bdc": 2}


def _phase_key_for_item(item: Dict[str, Any]) -> str:
    if item.get("kind") == "document" and item.get("status") in (
        "expired",
        "max_age_exceeded",
        "expiring_before_required_stage",
    ):
        return "expired_docs"
    return str(item.get("required_stage") or "bid_submission")


def _rule_matches_entity(rule: ComplianceRule, entity: CompanyEntity, sectors: List[str]) -> bool:
    bt = rule.bidder_types or ["*"]
    if "*" not in bt and entity.bidder_type not in bt:
        return False
    rs = rule.sectors or ["*"]
    if "*" not in rs and not (set(rs) & set(sectors)):
        return False
    return True


async def compute_company_readiness(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Computes full readiness KPIs, 5 priority queues, missing baseline docs, and renewal calendar."""
    ref_today = today or date.today()
    entity = await ensure_primary_company_entity(session, tenant_id)
    sectors = normalize_sector_codes(list(entity.sectors or []))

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
                CompanyDocument.is_tender_specific.is_(False),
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

    queues: Dict[str, List[Dict[str, Any]]] = {
        "critical": [],
        "urgent": [],
        "upcoming": [],
        "pending": [],
        "review_needed": [],
    }
    calendar_events: List[Dict[str, Any]] = []

    counts = {
        "total_documents": len(docs),
        "valid_verified": 0,
        "approaching_expiry": 0,
        "expired": 0,
        "awaiting_verification": 0,
        "missing_baseline": 0,
        "pending_requests": len(open_reqs),
    }

    rule_by_doc_type: Dict[str, ComplianceRule] = {}
    for rl in rules:
        if rl.document_type_code not in rule_by_doc_type or rl.max_age_days is not None:
            rule_by_doc_type[rl.document_type_code] = rl

    present_doc_types = set()
    for d in docs:
        present_doc_types.add((d.entity_id, d.document_type_code))
        matched_rule = rule_by_doc_type.get(d.document_type_code)
        eff_rule_type = d.validity_rule_type
        if eff_rule_type == "no_fixed_expiry_status_check" and matched_rule and matched_rule.validity_rule_type:
            eff_rule_type = matched_rule.validity_rule_type
        ev = evaluate_document_validity(
            verification_status=d.verification_status,
            validity_rule_type=eff_rule_type,
            issue_date=d.issue_date,
            expiry_date=d.expiry_date,
            next_review_date=d.next_review_date,
            max_age_days=matched_rule.max_age_days if matched_rule else None,
            estimated_lead_time_days=d.estimated_lead_time_days or (matched_rule.default_lead_time_days if matched_rule else None),
            needs_review_reason=d.needs_review_reason,
            is_tender_specific=d.is_tender_specific,
            today=ref_today,
        )
        due = d.expiry_date or d.next_review_date or d.required_renewal_date
        rule_sectors = list(matched_rule.sectors or ["*"]) if matched_rule else ["*"]
        item = {
            "kind": "document",
            "document_id": str(d.id),
            "document_type_code": d.document_type_code,
            "title": d.title,
            "status": ev.status,
            "risk_level": ev.risk_level,
            "required_stage": matched_rule.required_stage if matched_rule else None,
            "procedure_type": matched_rule.procedure_type if matched_rule else "both",
            "scope_type": matched_rule.scope_type if matched_rule else (d.scope_type or "company"),
            "rule_sectors": rule_sectors,
            "is_sector_specific": bool(rule_sectors and "*" not in rule_sectors),
            "source_reference": matched_rule.source_reference if matched_rule else None,
            "source_category": matched_rule.source_category if matched_rule else None,
            "due_date": due.isoformat() if due else None,
            "days_remaining": ev.days_remaining,
            "lead_time_breached": ev.lead_time_breached,
            "reasons": ev.reasons,
            "next_action": (
                f"Renouveler {d.title}" if ev.status in ("expired", "max_age_exceeded", "expiring_before_required_stage")
                else f"Vérifier & confirmer {d.title}" if ev.status == "awaiting_verification"
                else f"Surveiller l'échéance de {d.title}"
            ),
            "consequence": "Risque d'élimination ou blocage à l'attribution / exécution",
        }

        if ev.status == "compliant":
            counts["valid_verified"] += 1
        elif ev.status in ("expired", "max_age_exceeded"):
            counts["expired"] += 1
        elif ev.status == "awaiting_verification":
            counts["awaiting_verification"] += 1

        if ev.urgency_bucket in ("urgent", "upcoming"):
            counts["approaching_expiry"] += 1

        if ev.urgency_bucket in queues:
            queues[ev.urgency_bucket].append(item)

        if due:
            calendar_events.append({
                "date": due.isoformat(),
                "document_id": str(d.id),
                "title": d.title,
                "status": ev.status,
                "risk_level": ev.risk_level,
                "days_remaining": ev.days_remaining,
            })

    # Detect missing mandatory baseline documents for the primary company's legal form & sectors
    seen_missing = set()
    for rule in rules:
        if not rule.mandatory_by_default:
            continue
        if rule.validity_rule_type == "tender_specific":
            continue
        if not _rule_matches_entity(rule, entity, sectors):
            continue
        if (entity.id, rule.document_type_code) in present_doc_types:
            continue
        if rule.document_type_code in seen_missing:
            continue
        seen_missing.add(rule.document_type_code)

        req = open_req_by_type.get(rule.document_type_code)
        if req:
            continue  # Already tracked in pending queue
        counts["missing_baseline"] += 1
        rule_sectors = list(rule.sectors or ["*"])
        is_sector_specific = bool(rule_sectors and "*" not in rule_sectors)
        stage_key = rule.required_stage or "bid_submission"
        queues["critical"].append({
            "kind": "missing_rule",
            "rule_code": rule.rule_code,
            "document_type_code": rule.document_type_code,
            "title": rule.title_fr or get_label_for_doc_type(rule.document_type_code),
            "status": "missing_from_hub",
            "risk_level": "critical" if stage_key == "bid_submission" else "high",
            "required_stage": stage_key,
            "phase_key": stage_key,
            "procedure_type": rule.procedure_type or "both",
            "scope_type": rule.scope_type or "company",
            "rule_sectors": rule_sectors,
            "is_sector_specific": is_sector_specific,
            "source_reference": rule.source_reference,
            "source_category": rule.source_category,
            "due_date": None,
            "reasons": [_STAGE_MISSING_REASON.get(stage_key, "Pièce absente du coffre.")],
            "next_action": "Téléverser si déjà disponible ou lancer la demande guidée.",
            "consequence": _STAGE_CONSEQUENCE.get(
                stage_key, "Peut bloquer le dépôt ou l'attribution Art. 43 / BDC."
            ),
        })

    for req in open_reqs:
        queues["pending"].append({
            "kind": "request",
            "request_id": str(req.id),
            "document_type_code": req.document_type_code,
            "title": req.title,
            "status": req.status,
            "risk_level": "medium",
            "due_date": (req.expected_response_at or req.due_date).isoformat() if (req.expected_response_at or req.due_date) else None,
            "authority_name": req.authority_name,
            "reference_number": req.reference_number,
            "next_action": "Suivre l'avancement auprès de l'émetteur et téléverser la pièce reçue.",
        })

    for item in queues["critical"]:
        item.setdefault("phase_key", _phase_key_for_item(item))

    queues["critical"].sort(
        key=lambda x: (
            0 if x.get("phase_key") == "expired_docs" else _STAGE_ORDER.get(str(x.get("phase_key") or ""), 9),
            1 if x.get("is_sector_specific") else 0,
            _PROC_ORDER.get(str(x.get("procedure_type") or "both"), 9),
            str(x.get("title") or "").lower(),
        )
    )

    critical_by_phase: Dict[str, int] = {
        "expired_docs": 0,
        "bid_submission": 0,
        "provisional_award": 0,
        "pre_mobilisation": 0,
        "execution": 0,
    }
    for x in queues["critical"]:
        pk = str(x.get("phase_key") or "bid_submission")
        critical_by_phase[pk] = critical_by_phase.get(pk, 0) + 1

    calendar_events.sort(key=lambda e: e["date"])

    # Readiness score (transparent, conservative: missing/expired mandatory docs penalize heavily)
    total_tracked = max(1, counts["valid_verified"] + counts["expired"] + counts["awaiting_verification"] + counts["missing_baseline"])
    readiness_score = round((counts["valid_verified"] / total_tracked) * 100.0, 1)

    return {
        "entity": {
            "id": str(entity.id),
            "legal_name": entity.legal_name,
            "legal_form": entity.legal_form,
            "bidder_type": entity.bidder_type,
            "sectors": sectors,
        },
        "as_of_date": ref_today.isoformat(),
        "readiness_score_pct": readiness_score,
        "counts": counts,
        "critical_by_phase": critical_by_phase,
        "queues": queues,
        "calendar_events": calendar_events[:40],
    }
