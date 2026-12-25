"""Deterministic Document Validity, Forecasting & Lead-Time Engine.

Handles all 10 lifecycle rule types from `docs/domain/ao-document-compliance.md`:
1. fixed_expiry
2. max_age_from_event (strict `< max_age_days` calculated against the target procedural event!)
3. periodic_review (e.g. biennial BTP staffing check, 6-month food-handler medical exam)
4. recurring_compliance
5. event_driven (invalidated/flagged when entity/site/person/product/vehicle data changes)
6. tender_specific
7. contract_period
8. no_fixed_expiry_status_check
9. issuer_dependent
10. scoped_entity

Hard invariants:
- Never treat an unverified upload (`pending_review` / `unconfirmed`) as `compliant`.
- Never invent an expiry date when `expiry_date` is None.
- Escalate immediately when remaining days <= `estimated_lead_time_days`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

DEFAULT_REMINDER_THRESHOLDS = (90, 60, 30, 7)


@dataclass
class ValidityEvaluation:
    """Result of evaluating one document against one rule at a target date."""

    status: str  # compliant | expired | max_age_exceeded | expiring_before_required_stage | awaiting_verification | pending_review | unknown
    risk_level: str  # critical | high | medium | low
    urgency_bucket: str  # critical | urgent | upcoming | pending | review_needed | ok
    days_remaining: Optional[int] = None
    age_at_event_days: Optional[int] = None
    evaluated_against_date: Optional[date] = None
    lead_time_breached: bool = False
    reasons: List[str] = field(default_factory=list)


def evaluate_document_validity(
    *,
    verification_status: str,
    validity_rule_type: str,
    issue_date: Optional[date] = None,
    expiry_date: Optional[date] = None,
    next_review_date: Optional[date] = None,
    max_age_days: Optional[int] = None,
    estimated_lead_time_days: Optional[int] = None,
    needs_review_reason: Optional[str] = None,
    is_tender_specific: bool = False,
    target_date: Optional[date] = None,
    today: Optional[date] = None,
    reminder_thresholds: tuple[int, ...] = DEFAULT_REMINDER_THRESHOLDS,
) -> ValidityEvaluation:
    """Pure deterministic evaluation of document validity on `target_date` (default: `today`)."""
    ref_today = today or date.today()
    ref_target = target_date or ref_today
    vstatus = (verification_status or "pending_review").lower()
    rtype = (validity_rule_type or "no_fixed_expiry_status_check").lower()
    lead = int(estimated_lead_time_days) if estimated_lead_time_days and estimated_lead_time_days > 0 else 0
    reasons: List[str] = []

    if vstatus == "rejected":
        return ValidityEvaluation(
            status="expired",
            risk_level="critical",
            urgency_bucket="critical",
            evaluated_against_date=ref_target,
            reasons=["Document rejeté lors de la vérification."],
        )
    if vstatus == "superseded":
        return ValidityEvaluation(
            status="expired",
            risk_level="high",
            urgency_bucket="review_needed",
            evaluated_against_date=ref_target,
            reasons=["Version remplacée par une version plus récente."],
        )
    if needs_review_reason:
        return ValidityEvaluation(
            status="awaiting_verification",
            risk_level="high",
            urgency_bucket="review_needed",
            evaluated_against_date=ref_target,
            reasons=[needs_review_reason],
        )

    # 1. Fixed expiry date (also applies whenever an explicit expiry_date is set on periodic/issuer/scoped docs)
    if rtype == "fixed_expiry":
        if expiry_date is None:
            return ValidityEvaluation(
                status="awaiting_verification",
                risk_level="high",
                urgency_bucket="review_needed",
                evaluated_against_date=ref_target,
                reasons=["Date d'expiration absente — confirmation manuelle requise."],
            )
        days_to_today = (expiry_date - ref_today).days
        days_to_target = (expiry_date - ref_target).days
        lead_breach = lead > 0 and days_to_today <= lead
        if expiry_date < ref_today:
            return ValidityEvaluation(
                status="expired",
                risk_level="critical",
                urgency_bucket="critical",
                days_remaining=days_to_today,
                evaluated_against_date=ref_target,
                lead_time_breached=True,
                reasons=[f"Expiré depuis {abs(days_to_today)} jour(s) ({expiry_date.isoformat()})."],
            )
        if days_to_target < 0:
            return ValidityEvaluation(
                status="expiring_before_required_stage",
                risk_level="critical",
                urgency_bucket="urgent",
                days_remaining=days_to_today,
                evaluated_against_date=ref_target,
                lead_time_breached=True,
                reasons=[f"Valide aujourd'hui mais expirera le {expiry_date.isoformat()}, avant l'échéance ({ref_target.isoformat()})."],
            )
        if lead_breach:
            reasons.append(
                f"Délai d'obtention estimé ({lead} j) ≥ temps restant ({days_to_today} j) — renouvellement immédiat."
            )
            bucket = "urgent"
            risk = "high"
        elif days_to_today <= min(reminder_thresholds, default=7):
            bucket = "urgent"
            risk = "high"
            reasons.append(f"Expire dans {days_to_today} jour(s) ({expiry_date.isoformat()}).")
        elif days_to_today <= 30:
            bucket = "urgent"
            risk = "high"
            reasons.append(f"Expire dans {days_to_today} jour(s) ({expiry_date.isoformat()}).")
        elif days_to_today <= max(reminder_thresholds, default=90):
            bucket = "upcoming"
            risk = "medium"
            reasons.append(f"Expiration prévue dans {days_to_today} jour(s) ({expiry_date.isoformat()}).")
        else:
            bucket = "ok"
            risk = "low"

        if vstatus != "confirmed":
            return ValidityEvaluation(
                status="awaiting_verification",
                risk_level="medium" if risk == "low" else risk,
                urgency_bucket="review_needed" if bucket == "ok" else bucket,
                days_remaining=days_to_today,
                evaluated_against_date=ref_target,
                lead_time_breached=lead_breach,
                reasons=reasons + ["Document téléversé mais non encore vérifié."],
            )
        return ValidityEvaluation(
            status="compliant",
            risk_level=risk,
            urgency_bucket=bucket,
            days_remaining=days_to_today,
            evaluated_against_date=ref_target,
            lead_time_breached=lead_breach,
            reasons=reasons,
        )

    # 2. Max age from defined procedural event (e.g., strictly < 365 days at delivery to buyer)
    if rtype == "max_age_from_event":
        if issue_date is None:
            return ValidityEvaluation(
                status="awaiting_verification",
                risk_level="high",
                urgency_bucket="review_needed",
                evaluated_against_date=ref_target,
                reasons=["Date d'émission absente — impossible de calculer l'ancienneté."],
            )
        if not max_age_days or max_age_days <= 0:
            return ValidityEvaluation(
                status="awaiting_verification",
                risk_level="medium",
                urgency_bucket="review_needed",
                evaluated_against_date=ref_target,
                reasons=["Règle d'ancienneté maximale non précisée."],
            )
        age_today = (ref_today - issue_date).days
        age_at_event = (ref_target - issue_date).days
        max_valid_date = issue_date + timedelta(days=max_age_days - 1)  # strictly LESS than max_age_days
        days_left = (max_valid_date - ref_today).days
        lead_breach = lead > 0 and days_left <= lead

        if age_today >= max_age_days:
            return ValidityEvaluation(
                status="max_age_exceeded",
                risk_level="critical",
                urgency_bucket="critical",
                days_remaining=days_left,
                age_at_event_days=age_at_event,
                evaluated_against_date=ref_target,
                lead_time_breached=True,
                reasons=[f"Ancienneté ({age_today} j) ≥ limite légale (< {max_age_days} j)."],
            )
        if age_at_event >= max_age_days:
            return ValidityEvaluation(
                status="expiring_before_required_stage",
                risk_level="critical",
                urgency_bucket="urgent",
                days_remaining=days_left,
                age_at_event_days=age_at_event,
                evaluated_against_date=ref_target,
                lead_time_breached=True,
                reasons=[
                    f"Conforme aujourd'hui ({age_today} j) mais aura {age_at_event} j à la remise prévue ({ref_target.isoformat()}), dépassant la limite (< {max_age_days} j)."
                ],
            )

        if lead_breach or days_left <= 30:
            bucket, risk = "urgent", "high"
            reasons.append(f"Limite d'âge (< {max_age_days} j) atteinte dans {days_left} jour(s) ({max_valid_date.isoformat()}).")
        elif days_left <= max(reminder_thresholds, default=90):
            bucket, risk = "upcoming", "medium"
            reasons.append(f"Limite d'âge (< {max_age_days} j) atteinte dans {days_left} jour(s).")
        else:
            bucket, risk = "ok", "low"

        if vstatus != "confirmed":
            return ValidityEvaluation(
                status="awaiting_verification",
                risk_level="medium" if risk == "low" else risk,
                urgency_bucket="review_needed" if bucket == "ok" else bucket,
                days_remaining=days_left,
                age_at_event_days=age_at_event,
                evaluated_against_date=ref_target,
                lead_time_breached=lead_breach,
                reasons=reasons + ["Document téléversé mais non encore vérifié."],
            )
        return ValidityEvaluation(
            status="compliant",
            risk_level=risk,
            urgency_bucket=bucket,
            days_remaining=days_left,
            age_at_event_days=age_at_event,
            evaluated_against_date=ref_target,
            lead_time_breached=lead_breach,
            reasons=reasons,
        )

    # 3. Periodic review / recurring compliance (e.g., BTP biennial check, 6-month food-handler medical exam)
    if rtype in ("periodic_review", "recurring_compliance"):
        if expiry_date is not None and expiry_date < ref_today:
            return ValidityEvaluation(
                status="expired",
                risk_level="critical",
                urgency_bucket="critical",
                days_remaining=(expiry_date - ref_today).days,
                evaluated_against_date=ref_target,
                lead_time_breached=True,
                reasons=[f"Certificat expiré le {expiry_date.isoformat()}."],
            )
        if expiry_date is not None and expiry_date < ref_target:
            return ValidityEvaluation(
                status="expiring_before_required_stage",
                risk_level="critical",
                urgency_bucket="urgent",
                days_remaining=(expiry_date - ref_today).days,
                evaluated_against_date=ref_target,
                lead_time_breached=True,
                reasons=[f"Expirera le {expiry_date.isoformat()} avant l'échéance ({ref_target.isoformat()})."],
            )
        check_date = next_review_date or expiry_date
        if check_date is None:
            return ValidityEvaluation(
                status="awaiting_verification",
                risk_level="medium",
                urgency_bucket="review_needed",
                evaluated_against_date=ref_target,
                reasons=["Date de révision périodique non renseignée."],
            )
        days_left = (check_date - ref_today).days
        lead_breach = lead > 0 and days_left <= lead
        if check_date < ref_today:
            return ValidityEvaluation(
                status="expired",
                risk_level="high",
                urgency_bucket="critical",
                days_remaining=days_left,
                evaluated_against_date=ref_target,
                lead_time_breached=True,
                reasons=[f"Contrôle périodique dépassé depuis {abs(days_left)} jour(s) ({check_date.isoformat()})."],
            )
        if check_date < ref_target or lead_breach or days_left <= 30:
            bucket, risk = "urgent", "high"
            reasons.append(f"Contrôle périodique dû le {check_date.isoformat()} ({days_left} j).")
        elif days_left <= max(reminder_thresholds, default=90):
            bucket, risk = "upcoming", "medium"
            reasons.append(f"Contrôle périodique prévu le {check_date.isoformat()}.")
        else:
            bucket, risk = "ok", "low"

        if vstatus != "confirmed":
            return ValidityEvaluation(
                status="awaiting_verification",
                risk_level="medium" if risk == "low" else risk,
                urgency_bucket="review_needed" if bucket == "ok" else bucket,
                days_remaining=days_left,
                evaluated_against_date=ref_target,
                lead_time_breached=lead_breach,
                reasons=reasons + ["Document non encore vérifié."],
            )
        return ValidityEvaluation(
            status="compliant",
            risk_level=risk,
            urgency_bucket=bucket,
            days_remaining=days_left,
            evaluated_against_date=ref_target,
            lead_time_breached=lead_breach,
            reasons=reasons,
        )

    # 4. Remaining rule types (event_driven, tender_specific, contract_period, no_fixed_expiry_status_check, issuer_dependent, scoped_entity)
    if expiry_date is not None:
        days_left = (expiry_date - ref_today).days
        if expiry_date < ref_today:
            return ValidityEvaluation(
                status="expired",
                risk_level="critical",
                urgency_bucket="critical",
                days_remaining=days_left,
                evaluated_against_date=ref_target,
                lead_time_breached=True,
                reasons=[f"Expiré le {expiry_date.isoformat()}."],
            )
        if expiry_date < ref_target:
            return ValidityEvaluation(
                status="expiring_before_required_stage",
                risk_level="critical",
                urgency_bucket="urgent",
                days_remaining=days_left,
                evaluated_against_date=ref_target,
                lead_time_breached=True,
                reasons=[f"Expirera le {expiry_date.isoformat()} avant l'échéance ({ref_target.isoformat()})."],
            )
    else:
        days_left = None

    if vstatus != "confirmed":
        return ValidityEvaluation(
            status="awaiting_verification",
            risk_level="medium",
            urgency_bucket="review_needed",
            days_remaining=days_left,
            evaluated_against_date=ref_target,
            reasons=["Statut sous-jacent à confirmer (vérification manuelle requise)."],
        )

    if days_left is not None and lead > 0 and days_left <= lead:
        return ValidityEvaluation(
            status="compliant",
            risk_level="high",
            urgency_bucket="urgent",
            days_remaining=days_left,
            evaluated_against_date=ref_target,
            lead_time_breached=True,
            reasons=[f"Délai d'obtention ({lead} j) ≥ temps restant ({days_left} j)."],
        )
    if days_left is not None and days_left <= 30:
        return ValidityEvaluation(
            status="compliant",
            risk_level="high",
            urgency_bucket="urgent",
            days_remaining=days_left,
            evaluated_against_date=ref_target,
            reasons=[f"Échéance proche ({expiry_date.isoformat()})."],
        )
    if days_left is not None and days_left <= max(reminder_thresholds, default=90):
        return ValidityEvaluation(
            status="compliant",
            risk_level="medium",
            urgency_bucket="upcoming",
            days_remaining=days_left,
            evaluated_against_date=ref_target,
            reasons=[f"Échéance dans {days_left} jour(s)."],
        )

    return ValidityEvaluation(
        status="compliant",
        risk_level="low",
        urgency_bucket="ok",
        days_remaining=days_left,
        evaluated_against_date=ref_target,
        reasons=reasons,
    )


def compute_entity_change_flags(
    doc_type_code: str,
    validity_rule_type: str,
    changed_fields: List[str],
) -> Optional[str]:
    """Returns a review reason if an entity attribute change invalidates/impacts this document."""
    if not changed_fields:
        return None
    changed = set(changed_fields)
    identity_fields = {"legal_name", "address", "city", "rc", "rc_ville", "legal_form", "ice"}
    signatory_fields = {"representant_name", "representant_qualite", "representant_cin"}
    bank_fields = {"rib", "banque_nom", "banque_agence"}
    activity_fields = {"activities", "sectors", "patente"}
    bidder_type_docs = {
        "declaration_honneur",
        "attestation_fiscale",
        "attestation_cnss",
        "rc_modele_9",
        "auto_entrepreneur_reg",
        "cooperative_reg",
        "public_est_auth_text",
        "foreign_origin_equiv",
    }

    if "bidder_type" in changed and doc_type_code in bidder_type_docs:
        return "Changement de statut du soumissionnaire (Art. 28 Décret 2-22-431) — vérifier l'applicabilité et la validité de cette pièce."
    if doc_type_code in ("procuration_pouvoirs", "pv_nomination", "statuts_societe", "esign_certificate_meta") and (
        changed & (signatory_fields | identity_fields)
    ):
        return f"Changement société/signataire détecté ({', '.join(sorted(changed & (signatory_fields | identity_fields)))}) — vérifier la validité."
    if doc_type_code == "rib" and (changed & (bank_fields | {"legal_name"})):
        return "Coordonnées bancaires ou dénomination modifiées — renouveler le RIB."
    if doc_type_code == "gardiennage_autorisation" and (changed & (identity_fields | signatory_fields)):
        return "Modification du dossier d'autorisation gardiennage — notification Wali requise sous 7 jours."
    if doc_type_code == "medical_establishment_decl" and (changed & (identity_fields | activity_fields)):
        return "Modification établissement dispositifs médicaux — mise à jour AMMPS requise sous 1 mois (Décret 2-14-607)."
    if validity_rule_type == "event_driven" and (changed & (identity_fields | signatory_fields | activity_fields)):
        return f"Mise à jour requise suite à modification de l'entité ({', '.join(sorted(changed & (identity_fields | signatory_fields | activity_fields)))})."
    return None
