"""Deterministic 15-section Pre-Sales Report, Q&A, and v3.0 JSON assembler."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.engine.v3.schema import BergagReportV3


def build_v3_report(
    *,
    portal_id: int,
    reference: Optional[str],
    title: str,
    buyer_name: str,
    source_type: str,
    deadline_str: Optional[str],
    delivery_location: Optional[str],
    payment_days: int,
    delivery_days: Optional[int],
    days_left: Optional[float],
    avg_bidders: float,
    profile_name: Optional[str],
    procurement_compliance: Dict[str, Any],
    documentation: Dict[str, Any],
    economics: Dict[str, Any],
    stage1: Dict[str, Any],
    stage2: Dict[str, Any],
    source_inventory: List[Dict[str, Any]],
    comparables_summary: Dict[str, Any],
    model_info: Dict[str, Any],
    language: str = "fr",
) -> Dict[str, Any]:
    """Assemble and validate the full BergagReportV3 JSON with zero contradictions."""
    now_iso = datetime.now(timezone.utc).isoformat()
    verdict = str(economics["verdict"])
    tier = str(economics["priority_tier"])
    conf = str(economics["confidence"])
    sub_ready = str(economics["submission_readiness"])
    bal = economics["recommended_price"]
    blockers = list(stage1.get("blockers") or [])
    conflicts = list(stage1.get("conflicts") or [])
    coverage = stage1.get("coverage") if isinstance(stage1.get("coverage"), dict) else {"files_read": [], "gaps": []}
    gaps = list(coverage.get("gaps") or [])
    conds = list(economics.get("conditions_to_go") or [])
    crit_quotes = list(economics.get("critical_quotes_required") or [])
    reasons = [str(x) for x in (stage2.get("reasons") or []) if str(x).strip()]
    gate = stage1.get("gate_inputs") if isinstance(stage1.get("gate_inputs"), dict) else {}

    one_liner = {
        "GO": f"Participer : offre viable (EV {economics['expected_value']:,.0f} DH) et dossier conforme.",
        "GO_WITH_CONDITIONS": f"Participer sous réserve de lever {len(conds)} condition(s) avant dépôt.",
        "STUDY": "Approfondir avant décision : des données clés (prix, pièces ou délai) restent à confirmer.",
        "NO_GO": "Ne pas participer en l'état : un blocage critique ou un écart d'éligibilité/délai a été détecté.",
    }.get(verdict, "Approfondir avant décision.")

    most_urgent = (
        conds[0] if conds else (
            f"Demander un devis fournisseur sur {len(crit_quotes)} ligne(s) critique(s)." if crit_quotes else "Valider le devis final et préparer le dépôt."
        )
    )

    doc_rows = [
        {
            "document": d["document_name"],
            "category": d["document_category"],
            "responsible": d["responsible_party"],
            "requirement": d["requirement_status"],
            "status": d["evidence_status"],
        }
        for d in (
            documentation.get("submission_documents", [])
            + documentation.get("conditional_eligibility_documents", [])
            + documentation.get("after_award_documents", [])
        )
    ]

    price_rows = [
        {
            "line": lc["line_id"],
            "description": lc["description"][:80],
            "qty": lc["quantity"],
            "unit": lc["pack_unit"],
            "pu_min": lc["pu_ht_min"],
            "pu_likely": lc["pu_ht_likely"],
            "pu_max": lc["pu_ht_max"],
            "exposure": lc["cost_exposure_mad"],
            "source": lc["source"],
            "needs_quote": lc["needs_quote"],
        }
        for lc in (economics.get("line_costs") or [])
    ]

    risk_register: List[Dict[str, Any]] = []
    for idx, b in enumerate(blockers, start=1):
        sev_map = {"bloquant": "CRITICAL", "majeur": "HIGH", "mineur": "MEDIUM"}
        risk_register.append({
            "risk_id": f"RSK-{idx:02d}",
            "category": str(b.get("type") or "other").upper(),
            "description": str(b.get("detail") or ""),
            "likelihood": "UNKNOWN",
            "impact": sev_map.get(str(b.get("severity") or "").lower(), "MEDIUM"),
            "severity": sev_map.get(str(b.get("severity") or "").lower(), "MEDIUM"),
            "evidence": [str(b.get("source") or "Analyse DCE")],
            "mitigation": "Vérifier la pièce source ou confirmer auprès de l'acheteur avant dépôt.",
            "owner": "PRE_SALES",
            "deadline": deadline_str,
            "decision_impact": verdict,
        })

    qna = [
        ("Q01", "Quel est l'objet de cette opportunité ?", title, f"Consultation {reference or portal_id} publiée par {buyer_name}.", "opportunity"),
        ("Q02", "Devons-nous participer ?", verdict, one_liner, "executive_decision"),
        ("Q03", "Pourquoi ce verdict ?", conf, " · ".join(reasons) if reasons else one_liner, "executive_decision"),
        ("Q04", "Quels documents sont obligatoires au dépôt ?", str(len(documentation.get("submission_documents") or [])), ", ".join(d["document_name"] for d in (documentation.get("submission_documents") or [])) or "À vérifier dans l'avis.", "documentation"),
        ("Q05", "Quels documents sont conditionnels ?", str(len(documentation.get("conditional_eligibility_documents") or [])), ", ".join(d["document_name"] for d in (documentation.get("conditional_eligibility_documents") or [])) or "Aucun identifié.", "documentation"),
        ("Q06", "Quelles pièces manquent aujourd'hui ?", str(len(gaps)), ", ".join(gaps) if gaps else "Aucune pièce majeure manquante détectée.", "documentation"),
        ("Q07", "Notre profil est-il éligible ?", str(gate.get("profile_match") or "UNKNOWN"), f"Profil actif : {profile_name or 'Non précisé'}.", "eligibility"),
        ("Q08", "Combien de devis fournisseurs sont prioritaires ?", str(len(crit_quotes)), ", ".join(f"L{q['line_id']} ({q['cost_exposure_mad']:,.0f} DH)" for q in crit_quotes[:5]) or "Aucun devis critique en attente.", "sourcing"),
        ("Q09", "Quel est le coût complet estimé HT ?", f"{bal['full_cost_ht']:,.2f} MAD", f"Achat probable {bal['purchase_cost_ht']:,.2f} + charges {bal['external_charges_ht']:,.2f} MAD HT.", "financial_analysis"),
        ("Q10", "Quel prix de vente HT / TTC est recommandé ?", f"{bal['selling_price_ht']:,.2f} / {bal['selling_price_ttc']:,.2f} MAD", f"Base de marge : {economics['margin_basis']} ({economics['target_margin_pct']}%).", "financial_analysis"),
        ("Q11", "Quelle est l'espérance de gain (EV) ?", f"{economics['expected_value']:,.2f} MAD", f"P(gain) réf. {economics['win_probability']*100:.1f}% × marge {bal['margin_amount']:,.0f} − prép. {economics['preparation_cost']:,.0f} MAD.", "financial_analysis"),
        ("Q12", "Quelle est la prochaine action urgente ?", most_urgent, most_urgent, "action_plan"),
    ]
    questions_and_answers = [
        {"question_id": qid, "question": q, "short_answer": sa, "detailed_answer": da, "evidence": [], "confidence": conf, "related_section": sec}
        for qid, q, sa, da, sec in qna
    ]

    sections = [
        {"section_id": "executive_decision", "title": "1. Décision Exécutive", "display_order": 1, "visibility": "VISIBLE", "short_answer": f"{verdict} ({tier} · Confiance {conf})", "explanation": one_liner, "key_findings": reasons, "tables": [], "warnings": [b.get("detail", "") for b in economics["critical_blockers"]], "recommendations": conds, "evidence_references": []},
        {"section_id": "opportunity_understanding", "title": "2. Compréhension de l'Opportunité", "display_order": 2, "visibility": "VISIBLE", "short_answer": title, "explanation": f"Acheteur : {buyer_name} · Livraison : {delivery_location or 'Non précisée'} · Clôture : {deadline_str or 'N/C'}", "key_findings": [], "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "buyer_requirements", "title": "3. Exigences & Incohérences", "display_order": 3, "visibility": "VISIBLE", "short_answer": f"{len(conflicts)} incohérence(s), {len(gaps)} pièce(s) absente(s)", "explanation": None, "key_findings": conflicts, "tables": [], "warnings": [f"Pièce absente : {g}" for g in gaps], "recommendations": [], "evidence_references": []},
        {"section_id": "legal_compliance", "title": "4. Cadre Légal & Procédure", "display_order": 4, "visibility": "VISIBLE", "short_answer": str(procurement_compliance.get("applicable_procedure")), "explanation": f"Dépôt : {procurement_compliance.get('submission_route')} · Attribution : {procurement_compliance.get('award_method')}", "key_findings": list(procurement_compliance.get("legal_framework") or []), "tables": [], "warnings": list(procurement_compliance.get("legal_unknowns") or []), "recommendations": [], "evidence_references": [s["source_name"] for s in (procurement_compliance.get("legal_sources") or [])]},
        {"section_id": "eligibility", "title": "5. Éligibilité & Capacité Entreprise", "display_order": 5, "visibility": "VISIBLE", "short_answer": str(gate.get("profile_match") or "UNKNOWN"), "explanation": f"Risque réglementaire : {gate.get('regulatory_risk') or 'UNKNOWN'}", "key_findings": [], "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "technical_compliance", "title": "6. Conformité Technique", "display_order": 6, "visibility": "VISIBLE", "short_answer": f"{len(price_rows)} ligne(s) analysée(s)", "explanation": None, "key_findings": [], "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "documentation", "title": "7. Intelligence Documentaire (4+1 Catégories)", "display_order": 7, "visibility": "VISIBLE", "short_answer": f"Soumission : {sub_ready} · Éligibilité : {documentation.get('eligibility_readiness')}", "explanation": None, "key_findings": list(documentation.get("document_actions") or []), "tables": [{"table_id": "documentation_register", "title": "Registre des documents", "columns": [{"key": "document", "label": "Document"}, {"key": "category", "label": "Catégorie"}, {"key": "responsible", "label": "Responsable"}, {"key": "status", "label": "Statut"}], "rows": doc_rows}], "warnings": list(documentation.get("documentation_warnings") or []), "recommendations": [], "evidence_references": []},
        {"section_id": "sourcing", "title": "8. Sourcing Fournisseurs & RFQ", "display_order": 8, "visibility": "VISIBLE", "short_answer": f"{len(crit_quotes)} ligne(s) à coter en priorité", "explanation": None, "key_findings": [], "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "delivery_feasibility", "title": "9. Faisabilité & Délais", "display_order": 9, "visibility": "VISIBLE", "short_answer": "FEASIBLE" if (days_left is not None and days_left >= 2) else ("INFEASIBLE" if (days_left is not None and days_left < 1) else "NEEDS_CONFIRMATION"), "explanation": f"Jours restants : {days_left if days_left is not None else 'N/C'} · Délai livraison : {delivery_days or 'N/C'} j · Paiement : {payment_days} j", "key_findings": [], "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "financial_analysis", "title": "10. Analyse Financière & Prix", "display_order": 10, "visibility": "VISIBLE", "short_answer": f"Prix équilibré HT : {bal['selling_price_ht']:,.2f} MAD ({economics['target_margin_pct']}%)", "explanation": f"EV : {economics['expected_value']:,.2f} MAD (coût préparation {economics['preparation_cost']:,.2f} MAD)", "key_findings": list(economics.get("tax_assumptions") or []), "tables": [{"table_id": "line_costs", "title": "Fourchettes d'achat unitaires HT", "columns": [{"key": "line", "label": "#"}, {"key": "description", "label": "Article"}, {"key": "qty", "label": "Qté"}, {"key": "pu_min", "label": "Min HT"}, {"key": "pu_likely", "label": "Probable HT"}, {"key": "pu_max", "label": "Max HT"}, {"key": "exposure", "label": "Exposition"}], "rows": price_rows}], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "competition", "title": "11. Concurrence & Positionnement", "display_order": 11, "visibility": "VISIBLE", "short_answer": f"Moyenne {avg_bidders:.1f} devis/BDC", "explanation": comparables_summary.get("summary") or "Comparables filtrés sur échelle 0.3×–3×.", "key_findings": [], "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "risk_analysis", "title": "12. Registre des Risques", "display_order": 12, "visibility": "VISIBLE", "short_answer": f"{len(risk_register)} risque(s) identifié(s)", "explanation": None, "key_findings": [], "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "action_plan", "title": "13. Plan d'Action", "display_order": 13, "visibility": "VISIBLE", "short_answer": most_urgent, "explanation": None, "key_findings": list(stage1.get("checklist") or []), "tables": [], "warnings": [], "recommendations": conds, "evidence_references": []},
        {"section_id": "questions_and_answers", "title": "14. Questions / Réponses Avant-Vente", "display_order": 14, "visibility": "VISIBLE", "short_answer": f"{len(questions_and_answers)} réponses structurées", "explanation": None, "key_findings": [], "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "final_recommendation", "title": "15. Recommandation Finale", "display_order": 15, "visibility": "VISIBLE", "short_answer": verdict, "explanation": one_liner, "key_findings": conds, "tables": [], "warnings": [], "recommendations": [most_urgent], "evidence_references": []},
    ]

    payload = {
        "meta": {
            "schema_version": "3.0",
            "analysis_id": None,
            "opportunity_id": str(portal_id),
            "portal_id": portal_id,
            "analysis_date": now_iso,
            "report_language": language,
            "currency": "MAD",
            "procurement_type": "BDC" if (source_type or "bdc").lower() != "ao" else "AO",
            "procedure_type": procurement_compliance.get("applicable_procedure"),
            "buyer_name": buyer_name,
            "report_title": title,
            "documents_analysed_count": len(source_inventory),
            "external_sources_checked": False,
            "legal_verification_date": procurement_compliance.get("legal_verification_date"),
            "data_completeness": "PARTIAL" if gaps else "GOOD",
            "models": model_info,
        },
        "decision": {
            "verdict": verdict,
            "priority_tier": tier,
            "confidence": conf,
            "submission_readiness": sub_ready,
            "one_sentence_recommendation": one_liner,
            "reasons": reasons,
            "critical_blockers": economics["critical_blockers"],
            "conditions_to_go": conds,
            "reasons_for_participation": reasons if verdict in ("GO", "GO_WITH_CONDITIONS") else [],
            "reasons_against_participation": [b.get("detail", "") for b in blockers if b.get("detail")],
            "manual_approval_required": True,
        },
        "executive_summary": {
            "what_is_requested": title,
            "what_the_company_must_do": one_liner,
            "can_participate": gate.get("profile_match"),
            "estimated_contract_value": bal["selling_price_ttc"],
            "estimated_full_cost": bal["full_cost_ht"],
            "recommended_price_ht": bal["selling_price_ht"],
            "recommended_price_ttc": bal["selling_price_ttc"],
            "estimated_margin_pct": bal["margin_pct"],
            "expected_value": economics["expected_value"],
            "delivery_feasibility": "FEASIBLE" if (days_left is not None and days_left >= 2) else "NEEDS_CONFIRMATION",
            "main_risk": (risk_register[0]["description"] if risk_register else None),
            "missing_critical_information": gaps,
            "next_three_actions": (conds + list(stage1.get("checklist") or []))[:3],
        },
        "source_inventory": source_inventory,
        "opportunity": {
            "reference": reference,
            "title": title,
            "buyer": buyer_name,
            "buyer_type": None,
            "procedure": procurement_compliance.get("applicable_procedure"),
            "legal_basis": ", ".join(procurement_compliance.get("legal_framework") or []),
            "publication_date": None,
            "submission_deadline": deadline_str,
            "submission_method": procurement_compliance.get("submission_route"),
            "opening_date": None,
            "estimated_amount_ht": None,
            "estimated_amount_ttc": None,
            "delivery_location": delivery_location,
            "delivery_deadline": f"{delivery_days} jours" if delivery_days else None,
            "payment_terms_days": payment_days,
            "contract_duration": None,
            "guarantee_conditions": None,
            "penalties": None,
            "samples_required": None,
            "scope_summary": title,
            "excluded_scope": [],
            "clarifications_required": conflicts,
        },
        "buyer_requirements": {
            "requirements_summary": [],
            "requirements_matrix": [],
            "document_inconsistencies": conflicts,
            "missing_specifications": gaps,
            "buyer_questions": [],
        },
        "procurement_compliance": procurement_compliance,
        "eligibility": {
            "overall_status": gate.get("profile_match"),
            "corporate_eligibility": None,
            "activity_match": gate.get("profile_match"),
            "technical_capability": None,
            "financial_capability": None,
            "regulatory_eligibility": gate.get("regulatory_risk"),
            "professional_authorizations": [],
            "certifications": [],
            "experience_requirements": [],
            "partner_required": gate.get("profile_match") == "non",
            "partner_requirements": [],
            "eligibility_conditions": conds,
            "eligibility_blockers": economics["critical_blockers"],
        },
        "technical_compliance": {
            "overall_status": "UNKNOWN" if not stage1.get("lines") else "PARTIALLY_COMPLIANT",
            "compliance_coverage_pct": None,
            "critical_non_compliances": [],
            "items": list(stage1.get("lines") or []),
        },
        "documentation": documentation,
        "sourcing": {
            "sourcing_status": "QUOTES_REQUIRED" if crit_quotes else "READY",
            "supplier_strategy": "Prioriser les devis sur les lignes à plus forte exposition coût (qté × (max − min)).",
            "supplier_dependencies": [],
            "critical_quotes_required": crit_quotes,
            "items": economics["line_costs"],
            "rfq_messages": [],
        },
        "delivery_execution": {
            "overall_feasibility": "FEASIBLE" if (days_left is not None and days_left >= 2) else "NEEDS_CONFIRMATION",
            "working_days_remaining": days_left,
            "preparation_days_required": economics["preparation_effort_jh"],
            "supplier_lead_time_days": None,
            "delivery_deadline_days": delivery_days,
            "delivery_buffer_days": None,
            "cash_before_delivery": bal["full_cost_ht"],
            "resources_required": [],
            "execution_dependencies": [],
            "critical_path": [],
            "operational_risks": [],
            "required_confirmations": gaps,
        },
        "commercial_analysis": {
            "price_confidence": conf,
            "target_margin_pct": economics["target_margin_pct"],
            "margin_basis": economics["margin_basis"],
            "preparation_effort_jh": economics["preparation_effort_jh"],
            "preparation_cost": economics["preparation_cost"],
            "daily_rate": economics["daily_rate"],
            "financing_rate": None,
            "payment_days": payment_days,
            "tax_assumptions": economics["tax_assumptions"],
            "external_charges": economics["external_charges"],
            "cost_scenarios": economics["cost_scenarios"],
            "line_costs": economics["line_costs"],
            "pricing_scenarios": economics["pricing_scenarios"],
            "recommended_price": bal,
            "working_capital": economics["working_capital"],
            "expected_contribution": economics["expected_contribution"],
            "win_probability": economics["win_probability"],
            "expected_value": economics["expected_value"],
            "break_even_win_probability": economics["break_even_win_probability"],
            "maximum_preparation_effort": economics["maximum_preparation_effort"],
            "financial_risks": [],
        },
        "competition": {
            "competition_level": "HIGH" if avg_bidders >= 8 else ("MEDIUM" if avg_bidders >= 4 else "LOW"),
            "historical_bidder_count": avg_bidders,
            "historical_win_price_comparables": comparables_summary.get("kept") or [],
            "price_position": None,
            "competitive_advantages": [],
            "competitive_weaknesses": [],
            "win_probability_method": "Référence naïve 1 / nombre moyen de devis (à calibrer).",
            "win_probability_assumptions": [f"Moyenne historique : {avg_bidders:.1f} soumissionnaires."],
            "winning_strategy": one_liner,
        },
        "risk_register": risk_register,
        "submission_checklist": [
            {"task_id": f"CHK-{i:02d}", "task": str(c), "category": "PRE_SUBMISSION", "priority": "HIGH", "responsible_party": "PRE_SALES", "required_evidence": None, "deadline": deadline_str, "status": "PENDING", "decision_dependency": verdict}
            for i, c in enumerate(stage1.get("checklist") or [], start=1)
        ],
        "action_plan": {
            "before_internal_approval": conds,
            "before_submission": list(stage1.get("checklist") or []),
            "after_submission": [],
            "after_award": [d["document_name"] for d in (documentation.get("after_award_documents") or [])],
            "during_execution": [d["document_name"] for d in (documentation.get("delivery_acceptance_payment_documents") or [])],
            "most_urgent_action": most_urgent,
        },
        "questions_and_answers": questions_and_answers,
        "full_report": {
            "title": f"Rapport d'analyse avant-vente — {reference or portal_id}",
            "subtitle": title,
            "generated_date": now_iso[:10],
            "language": language,
            "reading_guide": "Niveau 1 : Décision exécutive · Niveau 2 : Analyse opérationnelle · Niveau 3 : Audit & preuves.",
            "executive_verdict": verdict,
            "executive_explanation": one_liner,
            "sections": sections,
            "final_recommendation": one_liner,
            "glossary": [
                {"term": "BDC (Art. 91)", "definition": "Bon de commande ≤ 500 000 DH TTC/an par nature et par ordonnateur."},
                {"term": "EV", "definition": "Espérance de gain = P(gain) × marge − coût de préparation."},
            ],
            "limitations": gaps + (["Vérification juridique basée sur le référentiel daté intégré."] if not procurement_compliance.get("external_sources_checked") else []),
        },
        "sources": list(procurement_compliance.get("legal_sources") or []),
        "open_questions": gaps,
        "analysis_limitations": conflicts,
    }
    validated = BergagReportV3.model_validate(payload)
    return validated.model_dump()


def render_v3_brief_markdown(report: Dict[str, Any]) -> str:
    """Render concise markdown + backward-compatible `system_updates` JSON for `extract_ai_proposals`."""
    dec = report["decision"]
    es = report["executive_summary"]
    comm = report["commercial_analysis"]
    bal = comm.get("recommended_price") or {}
    lines = [
        f"### Bergag Analysis Engine v3.0 · **{dec['verdict']}** ({dec['priority_tier']} · Confiance {dec['confidence']})",
        dec["one_sentence_recommendation"],
        f"**Coût complet HT :** {bal.get('full_cost_ht', 0):,.2f} DH · **Prix équilibré HT :** {bal.get('selling_price_ht', 0):,.2f} DH · **EV :** {comm.get('expected_value', 0):,.2f} DH · **Soumission :** {dec['submission_readiness']}",
    ]
    if dec.get("conditions_to_go"):
        lines.append("**Conditions GO :**\n" + "\n".join(f"- {c}" for c in dec["conditions_to_go"][:5]))
    if es.get("missing_critical_information"):
        lines.append("**Pièces absentes :** " + ", ".join(es["missing_critical_information"][:5]))

    compat_verdict = "GO" if dec["verdict"] == "GO" else ("NO-GO" if dec["verdict"] == "NO_GO" else "STUDY")
    compat_json = {
        "schema_version": "3.0",
        "verdict": compat_verdict,
        "verdict_v3": dec["verdict"],
        "priority_tier": dec["priority_tier"],
        "why_reasons": dec.get("reasons") or [],
        "system_updates": {
            "line_costs_ht": {str(lc["line_id"]): lc["pu_ht_likely"] for lc in (comm.get("line_costs") or []) if lc.get("pu_ht_likely") is not None},
            "external_charges": comm.get("external_charges") or [],
            "logistics_ht": sum(float(c.get("amount_ht") or 0.0) for c in (comm.get("external_charges") or [])),
            "target_margin_pct": comm.get("target_margin_pct") or 25.0,
            "scenario_name": "Équilibré",
            "references_requises": [],
            "checklist": [t["task"] for t in (report.get("submission_checklist") or [])][:6],
            "sourcing_specs": [{"line": q["line_id"], "spec": q["description"][:120], "estimated_pu_ht": q["pu_ht_likely"]} for q in ((report.get("sourcing") or {}).get("critical_quotes_required") or [])],
        },
    }
    import json
    return "\n\n".join(lines) + "\n\n```json\n" + json.dumps(compat_json, ensure_ascii=False) + "\n```"
