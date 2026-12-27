"""5-category documentation register & dynamic readiness calculator (Engine v3.0)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

_VALID_EVIDENCE = {"PROVIDED_AND_VALID", "NOT_APPLICABLE"}
_INVALID_EVIDENCE = {"PROVIDED_BUT_EXPIRED", "PROVIDED_BUT_INCOMPLETE", "PROVIDED_BUT_SCOPE_MISMATCH"}


def build_default_documentation_register(
    *,
    source_type: str,
    procurement_compliance: Dict[str, Any],
    stage1_docs: Optional[List[Dict[str, Any]]] = None,
    evidence_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Assemble offer-specific 5-category documentation register and compute category readiness."""
    is_bdc = (source_type or "bdc").lower() != "ao"
    sub_route = str(procurement_compliance.get("submission_route") or "UNKNOWN")
    overrides = evidence_overrides if isinstance(evidence_overrides, dict) else {}

    submission_docs: List[Dict[str, Any]] = []
    conditional_docs: List[Dict[str, Any]] = []
    after_award_docs: List[Dict[str, Any]] = []
    delivery_docs: List[Dict[str, Any]] = []
    internal_docs: List[Dict[str, Any]] = []

    def _make_doc(
        doc_id: str,
        name: str,
        category: str,
        req_status: str,
        reason: str,
        responsible: str,
        stage: str,
        legal_article: Optional[str] = None,
        source_doc: Optional[str] = None,
        next_action: Optional[str] = None,
        priority: str = "HIGH",
    ) -> Dict[str, Any]:
        ov = overrides.get(doc_id) or {}
        ev_status = str(ov.get("evidence_status") or "NOT_PROVIDED")
        return {
            "document_id": doc_id,
            "document_name": name,
            "document_category": category,
            "requirement_status": req_status,
            "evidence_status": ev_status,
            "mandatory_reason": reason,
            "applicable_scope": "BDC" if is_bdc else "AO",
            "related_lot_or_line": None,
            "source_document": source_doc,
            "source_page": None,
            "legal_article": legal_article,
            "issuing_authority": ov.get("issuer"),
            "responsible_party": responsible,
            "who_should_request_it": responsible,
            "submission_stage": stage,
            "required_format": "PDF signé électroniquement" if sub_route == "ELECTRONIC" else None,
            "validity_period": None,
            "signature_or_stamp_requirement": "Signature électronique requise" if (sub_route == "ELECTRONIC" and stage == "SUBMISSION") else None,
            "consequence_if_missing": "Rejet / non-conformité de l'offre" if req_status == "MANDATORY_AT_SUBMISSION" else "Retard ou blocage d'exécution/paiement",
            "priority": priority,
            "deadline": None,
            "next_action": next_action or f"Préparer ou vérifier : {name}",
            "verification_notes": ov.get("notes"),
        }

    # A. Submission documents (procedure-aware: Arrêté 1692-23 for electronic BDC)
    if is_bdc:
        submission_docs.append(
            _make_doc(
                "DOC-SUB-DEVIS",
                "Devis chiffré conforme à l'avis d'achat",
                "submission",
                "MANDATORY_AT_SUBMISSION",
                "Pièce financière de base d'un Bon de commande.",
                "BIDDER",
                "SUBMISSION",
                legal_article="Décret 2-22-431 Art. 91",
                next_action="Saisir les prix unitaires HT vérifiés après retour fournisseurs.",
            )
        )
        if sub_route == "ELECTRONIC":
            submission_docs.append(
                _make_doc(
                    "DOC-SUB-ESIG",
                    "Signature électronique & devis généré par le portail",
                    "submission",
                    "MANDATORY_AT_SUBMISSION",
                    "Procédure BDC électronique régie par l'Arrêté 1692-23.",
                    "BIDDER",
                    "SUBMISSION",
                    legal_article="Arrêté 1692-23 Arts. 43–45",
                    next_action="Vérifier la validité du certificat de signature électronique avant dépôt.",
                )
            )
    else:
        for did, label in (
            ("DOC-SUB-ADMIN", "Dossier administratif (selon RC)"),
            ("DOC-SUB-TECH", "Dossier technique & références (selon RC)"),
            ("DOC-SUB-FIN", "Acte d'engagement & BPDE chiffré"),
            ("DOC-SUB-CAUTION", "Cautionnement provisoire (selon avis/RC)"),
        ):
            submission_docs.append(
                _make_doc(
                    did,
                    label,
                    "submission",
                    "MANDATORY_AT_SUBMISSION",
                    "Exigence standard d'appel d'offres — à confirmer dans le RC.",
                    "BIDDER",
                    "SUBMISSION",
                    legal_article="Décret 2-22-431",
                )
            )

    # B. Conditional regulatory & sector docs
    for idx, chk in enumerate(procurement_compliance.get("sector_regulatory_checks") or [], start=1):
        conditional_docs.append(
            _make_doc(
                f"DOC-REG-{idx}",
                f"Vérification réglementaire ({chk.get('sector')}) — {chk.get('framework')}",
                "conditional_eligibility",
                "CONDITIONALLY_REQUIRED_AT_SUBMISSION",
                str(chk.get("note") or ""),
                "BIDDER_OR_PARTNER",
                "SUBMISSION",
                legal_article=chk.get("framework"),
                next_action="Confirmer auprès de l'acheteur ou du fournisseur agréé si l'autorisation est exigée.",
            )
        )

    # Append Stage 1 LLM-discovered docs cleanly (preserving lifecycle_stage & source_category)
    _valid_stages = {"bid_submission", "provisional_award", "pre_mobilisation", "execution", "renewal"}
    _valid_src_cats = {"legal_rule", "authority_requirement", "tender_specific", "observed_practice"}
    for idx, d in enumerate(stage1_docs or [], start=1):
        if not isinstance(d, dict):
            continue
        dname = str(d.get("name") or d.get("document_name") or "").strip()
        if not dname:
            continue
        raw_stage = str(d.get("stage") or d.get("lifecycle_stage") or "bid_submission").strip().lower()
        stage = raw_stage if raw_stage in _valid_stages else "bid_submission"
        raw_src_cat = str(d.get("source_category") or "tender_specific").strip().lower()
        src_cat = raw_src_cat if raw_src_cat in _valid_src_cats else "tender_specific"
        is_post = stage == "provisional_award"
        doc_obj = _make_doc(
            f"DOC-EXT-{idx}",
            dname,
            "after_award" if is_post else "conditional_eligibility",
            "REQUIRED_AFTER_AWARD" if is_post else "CONDITIONALLY_REQUIRED_AT_SUBMISSION",
            str(d.get("reason") or "Détecté dans l'avis / les pièces jointes."),
            str(d.get("responsible") or "SUPPLIER_OR_MANUFACTURER"),
            "AFTER_AWARD" if is_post else "SUBMISSION",
            source_doc=d.get("source"),
            priority="MEDIUM",
        )
        doc_obj["lifecycle_stage"] = stage
        doc_obj["source_category"] = src_cat
        if is_post:
            after_award_docs.append(doc_obj)
        else:
            conditional_docs.append(doc_obj)

    # C. Post-award docs
    if procurement_compliance.get("electronic_confirmation_required"):
        after_award_docs.append(
            _make_doc(
                "DOC-AWD-CONF24",
                "Confirmation électronique du devis classé 1er (24h)",
                "after_award",
                "REQUIRED_AFTER_AWARD",
                "Délai impératif de confirmation après classement électronique.",
                "BIDDER",
                "AFTER_AWARD",
                legal_article="Arrêté 1692-23 Art. 45",
            )
        )
    after_award_docs.append(
        _make_doc(
            "DOC-AWD-BC",
            "Bon de commande / Marché notifié & bons fournisseurs",
            "after_award",
            "REQUIRED_AFTER_AWARD",
            "Base contractuelle d'exécution.",
            "BUYER",
            "AFTER_AWARD",
            priority="MEDIUM",
        )
    )

    # D. Delivery, acceptance & payment docs
    for did, name, req in (
        ("DOC-DEL-BL", "Bon de livraison signé", "REQUIRED_FOR_DELIVERY"),
        ("DOC-DEL-FACT", "Facture conforme HT/TTC", "REQUIRED_FOR_PAYMENT"),
        ("DOC-DEL-PV", "PV de réception / attestation de service fait", "REQUIRED_FOR_ACCEPTANCE"),
    ):
        delivery_docs.append(
            _make_doc(did, name, "delivery_acceptance_payment", req, "Pièce de clôture et de règlement.", "BIDDER_AND_BUYER", "DELIVERY", priority="MEDIUM")
        )

    # E. Internal pre-sales docs
    for did, name, req in (
        ("DOC-INT-RFQ", "Devis fournisseurs comparatifs", "INTERNAL_ONLY"),
        ("DOC-INT-COST", "Feuille de chiffrage & validation marge", "INTERNAL_ONLY"),
        ("DOC-INT-GO", "Validation interne Go/No-Go", "INTERNAL_ONLY"),
    ):
        internal_docs.append(
            _make_doc(did, name, "internal_pre_sales", req, "Usage interne uniquement (ne pas déposer à l'acheteur).", "INTERNAL_TEAM", "INTERNAL", priority="MEDIUM")
        )

    all_docs = submission_docs + conditional_docs + after_award_docs + delivery_docs + internal_docs
    missing = [d["document_name"] for d in submission_docs + conditional_docs if d["evidence_status"] == "NOT_PROVIDED"]
    expired = [d["document_name"] for d in all_docs if d["evidence_status"] == "PROVIDED_BUT_EXPIRED"]
    invalid = [d["document_name"] for d in all_docs if d["evidence_status"] in _INVALID_EVIDENCE]

    def _readiness(items: List[Dict[str, Any]], *, strict_mandatory: bool = True) -> str:
        if not items:
            return "NOT_APPLICABLE"
        targets = [d for d in items if d["requirement_status"] in ("MANDATORY_AT_SUBMISSION", "CONDITIONALLY_REQUIRED_AT_SUBMISSION")] if strict_mandatory else items
        if not targets:
            return "READY"
        if any(d["evidence_status"] in _INVALID_EVIDENCE for d in targets):
            return "NOT_READY"
        if all(d["evidence_status"] in _VALID_EVIDENCE for d in targets):
            return "READY"
        if any(d["evidence_status"] == "PROVIDED_AND_VALID" for d in targets):
            return "READY_WITH_CONDITIONS"
        return "NOT_VERIFIED"

    sub_r = _readiness(submission_docs)
    elig_r = _readiness(conditional_docs)
    sup_r = _readiness(internal_docs, strict_mandatory=False)
    exec_r = _readiness(after_award_docs + delivery_docs, strict_mandatory=False)

    if sub_r == "NOT_READY" or elig_r == "NOT_READY":
        overall_r = "NOT_READY"
    elif sub_r == "READY" and elig_r in ("READY", "NOT_APPLICABLE"):
        overall_r = "READY"
    elif sub_r in ("READY", "READY_WITH_CONDITIONS") or elig_r == "READY_WITH_CONDITIONS":
        overall_r = "READY_WITH_CONDITIONS"
    else:
        overall_r = "NOT_VERIFIED"

    return {
        "overall_readiness": overall_r,
        "submission_readiness": sub_r,
        "eligibility_readiness": elig_r,
        "supplier_readiness": sup_r,
        "execution_readiness": exec_r,
        "submission_documents": submission_docs,
        "conditional_eligibility_documents": conditional_docs,
        "after_award_documents": after_award_docs,
        "delivery_acceptance_payment_documents": delivery_docs,
        "internal_pre_sales_documents": internal_docs,
        "missing_documents": missing,
        "expired_documents": expired,
        "invalid_or_incomplete_documents": invalid,
        "document_actions": [d["next_action"] for d in (submission_docs + conditional_docs) if d["evidence_status"] != "PROVIDED_AND_VALID"][:8],
        "documentation_warnings": (
            [f"{len(expired)} document(s) expiré(s) détecté(s)."] if expired else []
        ),
    }
