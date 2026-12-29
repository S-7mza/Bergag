"""Deterministic 15-section Pre-Sales Report, Q&A, and v3.0 JSON assembler."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from src.engine.v3.schema import BergagReportV3

# Moroccan fixed national public holidays (month, day). Lunar holidays require annual table update.
_MOROCCO_FIXED_HOLIDAYS = frozenset({
    (1, 1),   # Nouvel An
    (1, 11),  # Manifeste de l'Indépendance
    (1, 14),  # Nouvel An Amazigh (Yennayer)
    (5, 1),   # Fête du Travail
    (7, 30),  # Fête du Trône
    (8, 14),  # Allégeance Oued Eddahab
    (8, 20),  # Révolution du Roi et du Peuple
    (8, 21),  # Fête de la Jeunesse
    (11, 6),  # Marche Verte
    (11, 18), # Fête de l'Indépendance
})


def compute_moroccan_working_days(
    deadline_str: Optional[str],
    *,
    today: Optional[date] = None,
) -> Optional[int]:
    """Count working days (Mon–Fri excluding fixed Moroccan public holidays) until `deadline_str`."""
    if not deadline_str:
        return None
    try:
        dl = datetime.fromisoformat(str(deadline_str).replace("Z", "+00:00")).date()
    except Exception:
        return None
    ref = today or datetime.now(timezone.utc).date()
    if dl <= ref:
        return 0
    count = 0
    cur = ref + timedelta(days=1)
    while cur <= dl:
        if cur.weekday() < 5 and (cur.month, cur.day) not in _MOROCCO_FIXED_HOLIDAYS:
            count += 1
        cur += timedelta(days=1)
    return count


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

    _verdict_fr = {
        "GO": "GO — Participer",
        "GO_WITH_CONDITIONS": "GO sous conditions — À sécuriser",
        "STUDY": "À approfondir",
        "NO_GO": "NO-GO — Ne pas répondre en l'état",
    }
    _conf_fr = {"HIGH": "Élevée", "MEDIUM": "Moyenne", "LOW": "Faible", "INSUFFICIENT": "Insuffisante"}
    _match_fr = {
        "oui": "Oui — aligné avec le profil",
        "partiel": "Partiel — vérification ou partenaire conseillé",
        "non": "Non — hors périmètre actuel (partenaire requis)",
    }
    _margin_basis_fr = {
        "PRICE": "Marge sur prix de vente",
        "SELLING_PRICE": "Marge sur prix de vente",
        "COST": "Marge sur coût d'achat",
        "MARKUP": "Marge sur coût d'achat",
    }

    def _fmt_dh(val: float, decimals: int = 2) -> str:
        s = f"{float(val or 0):,.{decimals}f}"
        return s.replace(",", " ").replace(".", ",") + " DH"

    sub_docs = documentation.get("submission_documents") or []
    cond_docs = documentation.get("conditional_eligibility_documents") or []
    margin_label = _margin_basis_fr.get(str(economics.get("margin_basis") or "").upper(), "Marge appliquée")
    profile_label = str(profile_name or "Non précisé").replace("_", " ").strip()
    match_raw = str(gate.get("profile_match") or "").lower()
    match_label = _match_fr.get(match_raw, "À vérifier selon votre profil")

    qna = [
        ("Q01", "Quel est l'objet de cette opportunité ?", title, f"Consultation {reference or portal_id} publiée par {buyer_name}.", "opportunity"),
        ("Q02", "Devons-nous participer ?", _verdict_fr.get(verdict, verdict), one_liner, "executive_decision"),
        ("Q03", "Pourquoi ce verdict ?", f"Confiance : {_conf_fr.get(conf, conf)}", " · ".join(reasons) if reasons else one_liner, "executive_decision"),
        ("Q04", "Quels documents sont obligatoires au dépôt ?", f"{len(sub_docs)} document(s) obligatoire(s)" if sub_docs else "À vérifier dans l'avis", ", ".join(d["document_name"] for d in sub_docs) or "Consultez l'avis ou le RC.", "documentation"),
        ("Q05", "Quels documents sont conditionnels ?", f"{len(cond_docs)} document(s) conditionnel(s)" if cond_docs else "Aucun", ", ".join(d["document_name"] for d in cond_docs) or "Aucun identifié dans les pièces lues.", "documentation"),
        ("Q06", "Quelles pièces manquent aujourd'hui ?", f"{len(gaps)} pièce(s) à récupérer" if gaps else "Aucune manquante", ", ".join(gaps) if gaps else "Aucune pièce majeure manquante détectée.", "documentation"),
        ("Q07", "Notre profil est-il éligible ?", match_label, f"Profil actif : {profile_label}.", "eligibility"),
        ("Q08", "Combien de devis fournisseurs sont prioritaires ?", f"{len(crit_quotes)} devis prioritaire(s)" if crit_quotes else "Aucun devis urgent", ", ".join(f"Ligne {q['line_id']} ({_fmt_dh(q['cost_exposure_mad'], 0)})" for q in crit_quotes[:5]) or "Aucun devis critique en attente.", "sourcing"),
        ("Q09", "Quel est le coût complet estimé HT ?", f"{_fmt_dh(bal['full_cost_ht'])} HT", f"Achat probable {_fmt_dh(bal['purchase_cost_ht'])} + charges {_fmt_dh(bal['external_charges_ht'])} HT.", "financial_analysis"),
        ("Q10", "Quel prix de vente HT / TTC est recommandé ?", f"{_fmt_dh(bal['selling_price_ht'])} HT · {_fmt_dh(bal['selling_price_ttc'])} TTC", f"{margin_label} ({str(economics['target_margin_pct']).replace('.', ',')} %).", "financial_analysis"),
        ("Q11", "Quelle est l'espérance de gain (EV) ?", _fmt_dh(economics["expected_value"]), f"Chances de gain {str(round(economics['win_probability']*100, 1)).replace('.', ',')} % × marge {_fmt_dh(bal['margin_amount'], 0)} − préparation {_fmt_dh(economics['preparation_cost'], 0)}.", "financial_analysis"),
        ("Q12", "Quelle est la prochaine action urgente ?", "Action prioritaire", most_urgent, "action_plan"),
    ]
    questions_and_answers = [
        {"question_id": qid, "question": q, "short_answer": sa, "detailed_answer": da, "evidence": [], "confidence": conf, "related_section": sec}
        for qid, q, sa, da, sec in qna
    ]

    _proc_fr = {
        "BDC_ART_91": "Bon de Commande (Décret 2-22-431, Art. 91)",
        "AO_OUVERT": "Appel d'Offres Ouvert",
        "AO_SIMPLIFIE": "Appel d'Offres Ouvert Simplifié",
        "AO_RESTREINT": "Appel d'Offres Restreint",
    }
    _route_fr = {
        "ELECTRONIC": "Dépôt électronique (marchespublics.gov.ma — Arrêté 1692-23)",
        "PHYSICAL": "Dépôt physique (sous pli fermé)",
        "MIXED_CHECK_NOTICE": "Mixte — vérifier l'avis exact",
        "UNKNOWN": "Non précisé dans les pièces lues (à vérifier)",
    }
    _risk_fr = {"faible": "Faible", "moyen": "Moyen", "eleve": "Élevé", "CRITICAL": "Critique", "HIGH": "Élevé", "MEDIUM": "Moyen", "LOW": "Faible"}
    _ready_fr = {
        "READY": "Prêt",
        "READY_WITH_CONDITIONS": "Prêt sous conditions",
        "NOT_READY": "Non prêt",
        "NOT_VERIFIED": "Non vérifié",
        "NOT_APPLICABLE": "Non applicable",
    }
    _ev_fr = {
        "NOT_PROVIDED": "Non fournie",
        "PROVIDED_AND_VALID": "Fournie & valide",
        "PROVIDED_BUT_EXPIRED": "Fournie mais expirée",
        "PROVIDED_BUT_INCOMPLETE": "Fournie mais incomplète",
        "PROVIDED_BUT_SCOPE_MISMATCH": "Hors périmètre",
        "NOT_APPLICABLE": "Non applicable",
    }
    _party_fr = {
        "BIDDER": "Votre entreprise",
        "BUYER": "Acheteur public",
        "BIDDER_AND_BUYER": "Vous & Acheteur",
        "BIDDER_OR_PARTNER": "Vous ou partenaire",
        "SUPPLIER_OR_MANUFACTURER": "Fournisseur / Fabricant",
        "INTERNAL_TEAM": "Équipe interne",
        "PRE_SALES": "Avant-vente",
    }
    _cat_fr = {
        "submission": "Soumission obligatoire",
        "conditional_eligibility": "Éligibilité conditionnelle",
        "after_award": "Après attribution",
        "delivery_acceptance_payment": "Livraison / Réception / Paiement",
        "internal_pre_sales": "Interne avant-vente",
    }

    feas_code = "FEASIBLE" if (days_left is not None and days_left >= 2) else ("INFEASIBLE" if (days_left is not None and days_left < 1) else "NEEDS_CONFIRMATION")
    feas_fr = {"FEASIBLE": "Faisable (sous réserve de confirmation fournisseur)", "INFEASIBLE": "Très critique (< 24h restantes)", "NEEDS_CONFIRMATION": "À confirmer (délai serré ou inconnu)"}[feas_code]
    proc_label = _proc_fr.get(str(procurement_compliance.get("applicable_procedure")), str(procurement_compliance.get("applicable_procedure") or "Non précisée"))
    route_label = _route_fr.get(str(procurement_compliance.get("submission_route")), "Non précisé")
    match_label = _match_fr.get(str(gate.get("profile_match") or "").lower(), "À confirmer")
    reg_label = _risk_fr.get(str(gate.get("regulatory_risk") or "").lower(), "À vérifier")
    days_txt = f"{days_left:.1f} jour(s)" if days_left is not None else "Non calculable"
    comp_items = list(comparables_summary.get("kept") or [])
    comp_findings = [
        f"{c.get('title') or c.get('reference') or 'Marché similaire'} — {c.get('winner_name') or 'Attributaire non précisé'} : {float(c['amount_ttc']):,.0f} DH TTC"
        for c in comp_items[:5]
        if c.get("amount_ttc") is not None
    ]
    tech_findings = [
        f"Ligne {ln.get('n', '?')} ({ln.get('pack_unit') or 'unité'}) — {ln.get('spec_norm') or 'Spécification à confirmer'}"
        + (f" | Ambiguïtés : {', '.join(ln.get('ambiguities') or [])}" if ln.get("ambiguities") else "")
        for ln in (stage1.get("lines") or [])[:12]
    ]
    sourcing_findings = [
        f"Ligne {q['line_id']} : {q['description'][:80]} — exposition coût {q['cost_exposure_mad']:,.0f} DH (fourchette {q.get('pu_ht_min') or '—'}–{q.get('pu_ht_max') or '—'} DH HT)"
        for q in crit_quotes[:8]
    ]
    risk_findings = [
        f"[{_risk_fr.get(rk['severity'], rk['severity'])}] {rk['risk_id']} — {rk['description']} (Action : {rk['mitigation']})"
        for rk in risk_register
    ]
    qna_findings = [f"{q['question_id']} — {q['question']} → {q['short_answer']} ({q['detailed_answer']})" for q in questions_and_answers]

    sections = [
        {"section_id": "executive_decision", "title": "1. Décision Exécutive", "display_order": 1, "visibility": "VISIBLE", "short_answer": f"{_verdict_fr.get(verdict, verdict)} (Priorité {tier} · Confiance {_conf_fr.get(conf, conf)})", "explanation": one_liner, "key_findings": reasons, "tables": [], "warnings": [b.get("detail", "") for b in economics["critical_blockers"]], "recommendations": conds, "evidence_references": []},
        {"section_id": "opportunity_understanding", "title": "2. Compréhension de l'Opportunité", "display_order": 2, "visibility": "VISIBLE", "short_answer": f"{reference or portal_id} — {buyer_name}", "explanation": f"Objet : {title}\nAcheteur public : {buyer_name} · Lieu de livraison : {delivery_location or 'Non précisé'} · Clôture : {deadline_str or 'Non précisée'} ({days_txt} restant(s)).", "key_findings": [f"Type de procédure : {proc_label}", f"Délai de paiement estimé : {payment_days} jours", f"Délai de livraison : {f'{delivery_days} jours' if delivery_days else 'Non précisé dans les pièces lues'}"], "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "buyer_requirements", "title": "3. Exigences & Incohérences", "display_order": 3, "visibility": "VISIBLE", "short_answer": f"{len(conflicts)} incohérence(s), {len(gaps)} pièce(s) absente(s)", "explanation": "Une pièce absente (ex. CPS, BPDE, additif) ne signifie pas que l'obligation n'existe pas : elle doit être vérifiée avant le dépôt.", "key_findings": conflicts or ["Aucune incohérence OCR / bordereau détectée."], "tables": [], "warnings": [f"Pièce absente ou non lue : {g}" for g in gaps], "recommendations": ["Demander à l'acheteur toute pièce manquante référencée dans l'avis."], "evidence_references": []},
        {"section_id": "legal_compliance", "title": "4. Cadre Légal & Procédure", "display_order": 4, "visibility": "VISIBLE", "short_answer": proc_label, "explanation": f"Mode de dépôt : {route_label}. Mode d'attribution : {procurement_compliance.get('award_method') or 'À vérifier dans l’avis'}.", "key_findings": list(procurement_compliance.get("legal_framework") or []), "tables": [], "warnings": list(procurement_compliance.get("legal_unknowns") or []), "recommendations": ["Vérifier si le dépôt est électronique (Arrêté 1692-23 : signature électronique et confirmation sous 24h après classement)."], "evidence_references": [s["source_name"] for s in (procurement_compliance.get("legal_sources") or [])]},
        {"section_id": "eligibility", "title": "5. Éligibilité & Capacité Entreprise", "display_order": 5, "visibility": "VISIBLE", "short_answer": match_label, "explanation": f"Profil analysé : {profile_name or 'Non renseigné'}. Risque réglementaire : {reg_label}.", "key_findings": [f"Partenaire / cotraitant recommandé : {'Oui' if gate.get('profile_match') == 'non' else 'Non / à confirmer'}"], "tables": [], "warnings": ["Vérifier toute autorisation sectorielle ou agrément spécifique avant de s'engager."] if str(gate.get("regulatory_risk") or "").lower() in ("eleve", "moyen") else [], "recommendations": conds[:2], "evidence_references": []},
        {"section_id": "technical_compliance", "title": "6. Conformité Technique", "display_order": 6, "visibility": "VISIBLE", "short_answer": f"{len(price_rows)} ligne(s) analysée(s)", "explanation": "Vérification des conditionnements (unité de vente vs unités par boîte/pack) et des ambiguïtés pouvant faire varier le prix de plus de 15 %.", "key_findings": tech_findings or ["Aucune précision technique supplémentaire détectée — se référer aux pièces jointes."], "tables": [], "warnings": [], "recommendations": ["Valider les fiches techniques et marques équivalentes auprès de vos fournisseurs."], "evidence_references": []},
        {"section_id": "documentation", "title": "7. Intelligence Documentaire (4+1 Catégories)", "display_order": 7, "visibility": "VISIBLE", "short_answer": f"Soumission : {_ready_fr.get(sub_ready, sub_ready)} · Éligibilité : {_ready_fr.get(documentation.get('eligibility_readiness'), documentation.get('eligibility_readiness'))}", "explanation": "Les pièces sont classées en 4 catégories externes (dépôt, éligibilité, après attribution, livraison/paiement) + 1 catégorie interne avant-vente. Mettez à jour les statuts dans l'onglet Documents pour recalculer le verdict sans coût IA.", "key_findings": list(documentation.get("document_actions") or []), "tables": [{"table_id": "documentation_register", "title": "Registre des documents", "columns": [{"key": "document", "label": "Document"}, {"key": "category", "label": "Catégorie"}, {"key": "responsible", "label": "Responsable"}, {"key": "status", "label": "Statut"}], "rows": [{"document": r["document"], "category": _cat_fr.get(r["category"], r["category"]), "responsible": _party_fr.get(r["responsible"], r["responsible"]), "status": _ev_fr.get(r["status"], r["status"])} for r in doc_rows]}], "warnings": list(documentation.get("documentation_warnings") or []), "recommendations": [], "evidence_references": []},
        {"section_id": "sourcing", "title": "8. Sourcing Fournisseurs & RFQ", "display_order": 8, "visibility": "VISIBLE", "short_answer": f"{len(crit_quotes)} ligne(s) à coter en priorité", "explanation": "Priorisation des demandes de devis fournisseurs selon l'exposition coût = quantité × (prix max − prix min).", "key_findings": sourcing_findings or ["Aucune ligne critique identifiée."], "tables": [], "warnings": [], "recommendations": ["Solliciter au moins 2 fournisseurs sur chaque ligne marquée RFQ."], "evidence_references": []},
        {"section_id": "delivery_feasibility", "title": "9. Faisabilité & Délais", "display_order": 9, "visibility": "VISIBLE", "short_answer": feas_fr, "explanation": f"Temps restant avant clôture : {days_txt} · Délai de livraison : {f'{delivery_days} jours' if delivery_days else 'Non précisé'} · Délai de paiement estimé : {payment_days} jours.", "key_findings": [f"Effort de préparation estimé : {economics['preparation_effort_jh']} jour(s)-homme ({economics['preparation_cost']:,.0f} DH HT)", f"Trésorerie engagée avant paiement (HT) : {bal['full_cost_ht']:,.0f} DH"], "tables": [], "warnings": ["Vérifier la disponibilité immédiate en stock avant de vous engager sur le délai."] if (days_left is not None and days_left < 4) else [], "recommendations": [], "evidence_references": []},
        {"section_id": "financial_analysis", "title": "10. Analyse Financière & Prix", "display_order": 10, "visibility": "VISIBLE", "short_answer": f"Prix équilibré HT : {bal['selling_price_ht']:,.2f} DH (TTC : {bal['selling_price_ttc']:,.2f} DH)", "explanation": f"Coût complet HT : {bal['full_cost_ht']:,.2f} DH (achat {bal['purchase_cost_ht']:,.2f} + charges {bal['external_charges_ht']:,.2f}). Marge cible : {economics['target_margin_pct']}% ({economics['margin_basis']}). Espérance de gain (EV) : {economics['expected_value']:,.2f} DH.", "key_findings": list(economics.get("tax_assumptions") or []), "tables": [{"table_id": "line_costs", "title": "Fourchettes d'achat unitaires HT", "columns": [{"key": "line", "label": "#"}, {"key": "description", "label": "Article"}, {"key": "qty", "label": "Qté"}, {"key": "pu_min", "label": "Min HT"}, {"key": "pu_likely", "label": "Probable HT"}, {"key": "pu_max", "label": "Max HT"}, {"key": "exposure", "label": "Exposition"}], "rows": price_rows}], "warnings": [], "recommendations": ["Remplacer les estimations de marché par vos vrais devis fournisseurs avant dépôt."], "evidence_references": []},
        {"section_id": "competition", "title": "11. Concurrence & Positionnement", "display_order": 11, "visibility": "VISIBLE", "short_answer": f"Moyenne observée : {avg_bidders:.1f} devis/BDC", "explanation": (comparables_summary.get("summary") or "Comparables filtrés sur échelle 0.3×–3×.") + " Attention : les montants historiques sont des totaux globaux non normalisés par quantité unitaire.", "key_findings": comp_findings or ["Aucun comparable historique détaillé disponible."], "tables": [], "warnings": [], "recommendations": ["Ajuster votre prix selon la marge plancher et la concurrence observée."], "evidence_references": []},
        {"section_id": "risk_analysis", "title": "12. Registre des Risques", "display_order": 12, "visibility": "VISIBLE", "short_answer": f"{len(risk_register)} risque(s) identifié(s)", "explanation": "Chaque risque critique ou majeur doit être couvert par une vérification documentaire, un devis fournisseur ou un partenariat.", "key_findings": risk_findings or ["Aucun risque majeur remonté."], "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "action_plan", "title": "13. Plan d'Action", "display_order": 13, "visibility": "VISIBLE", "short_answer": most_urgent, "explanation": "Actions séquencées avant validation interne, avant dépôt, après attribution et pendant l'exécution.", "key_findings": list(stage1.get("checklist") or []), "tables": [], "warnings": [], "recommendations": conds, "evidence_references": []},
        {"section_id": "questions_and_answers", "title": "14. Questions / Réponses Avant-Vente", "display_order": 14, "visibility": "VISIBLE", "short_answer": f"{len(questions_and_answers)} réponses structurées", "explanation": "Synthèse rapide des 12 questions clés qu'un ingénieur avant-vente ou dirigeant se pose avant de décider.", "key_findings": qna_findings, "tables": [], "warnings": [], "recommendations": [], "evidence_references": []},
        {"section_id": "final_recommendation", "title": "15. Recommandation Finale", "display_order": 15, "visibility": "VISIBLE", "short_answer": _verdict_fr.get(verdict, verdict), "explanation": one_liner, "key_findings": conds, "tables": [], "warnings": [], "recommendations": [most_urgent], "evidence_references": []},
    ]

    # Preserve Stage 1 extracted execution_days when delivery_days wasn't passed (fixes Douanes 180d -> null drop!)
    _ple = stage1.get("pricing_limits_evidence") if isinstance(stage1.get("pricing_limits_evidence"), dict) else {}
    _eff_exec_days = delivery_days
    if _eff_exec_days is None and _ple.get("execution_days"):
        try:
            _eff_exec_days = int(_ple["execution_days"])
        except (TypeError, ValueError):
            _eff_exec_days = None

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
            "delivery_deadline": f"{_eff_exec_days} jours" if _eff_exec_days else None,
            "payment_terms_days": payment_days,
            "contract_duration": f"{_eff_exec_days} jours" if _eff_exec_days else None,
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
            "calendar_days_remaining": days_left,
            "working_days_remaining": compute_moroccan_working_days(deadline_str),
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
        "milestones": [
            {
                "type": str(m.get("type") or "").strip().lower(),
                "date_iso": m.get("date_iso"),
                "mandatory": bool(m.get("mandatory", True)),
                "detail": str(m.get("detail") or "")[:120],
            }
            for m in (stage1.get("milestones") or [])
            if isinstance(m, dict) and m.get("type")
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
    """Render the complete human-readable 15-section Moroccan Pre-Sales Report + backward-compatible `system_updates` JSON."""
    import json

    dec = report["decision"]
    comm = report["commercial_analysis"]
    bal = comm.get("recommended_price") or {}
    meta = report.get("meta") or {}
    full_rep = report.get("full_report") or {}

    parts: List[str] = [
        f"# {full_rep.get('title') or 'Rapport Avant-Vente Mostachar v3.0'}",
        f"**{full_rep.get('subtitle') or meta.get('report_title') or ''}**",
        f"> **Acheteur :** {meta.get('buyer_name') or 'N/R'} · **Date d'analyse :** {str(meta.get('analysis_date') or '')[:10]} · **Moteur :** Mostachar v3.0",
        "---",
    ]
    for sec in (full_rep.get("sections") or []):
        parts.append(f"## {sec.get('title') or ''} — *{sec.get('short_answer') or ''}*")
        if sec.get("explanation"):
            parts.append(str(sec["explanation"]))
        if sec.get("key_findings"):
            parts.append("\n".join(f"- {kf}" for kf in sec["key_findings"]))
        if sec.get("warnings"):
            parts.append("\n".join(f"> ⚠️ {w}" for w in sec["warnings"]))
        if sec.get("recommendations"):
            parts.append("**Actions / Recommandations :**\n" + "\n".join(f"- [ ] {rec}" for rec in sec["recommendations"]))
        for tbl in (sec.get("tables") or []):
            cols = tbl.get("columns") or []
            rows = tbl.get("rows") or []
            if cols and rows:
                header = "| " + " | ".join(str(c.get("label") or c.get("key") or "") for c in cols) + " |"
                sep = "| " + " | ".join("---" for _ in cols) + " |"
                body = [
                    "| " + " | ".join(str(r.get(c.get("key"), "—")) if r.get(c.get("key")) is not None else "—" for c in cols) + " |"
                    for r in rows[:20]
                ]
                parts.append("\n".join([f"**{tbl.get('title') or 'Tableau'}**", header, sep] + body))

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
    return "\n\n".join(parts) + "\n\n```json\n" + json.dumps(compat_json, ensure_ascii=False) + "\n```"
