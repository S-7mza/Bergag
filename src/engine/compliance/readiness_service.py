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
        item = {
            "kind": "document",
            "document_id": str(d.id),
            "document_type_code": d.document_type_code,
            "title": d.title,
            "status": ev.status,
            "risk_level": ev.risk_level,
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
        queues["critical"].append({
            "kind": "missing_rule",
            "rule_code": rule.rule_code,
            "document_type_code": rule.document_type_code,
            "title": rule.title_fr or get_label_for_doc_type(rule.document_type_code),
            "status": "missing_from_hub",
            "risk_level": "critical" if rule.required_stage == "bid_submission" else "high",
            "required_stage": rule.required_stage,
            "source_reference": rule.source_reference,
            "source_category": rule.source_category,
            "due_date": None,
            "reasons": [f"Absent du coffre (stage : {rule.required_stage}, source : {rule.source_reference})."],
            "next_action": "Téléverser si déjà disponible ou lancer la demande guidée.",
            "consequence": "Peut bloquer le dépôt ou l'attribution Art. 43 / BDC.",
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
        "queues": queues,
        "calendar_events": calendar_events[:40],
    }
