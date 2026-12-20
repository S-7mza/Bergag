"""Focused Stage 1 (Audit/Docs) and Stage 2 (Pricing) prompts for Engine v3.0.

No example values in JSON schemas (prevents anchoring). Same contract for auto & manual v3.0.
"""

from __future__ import annotations


def build_stage1_audit_system_prompt() -> str:
    return (
        "Rôle : analyste DCE marchés publics marocains (Décret 2-22-431, Art. 91 pour les BDC, "
        "Arrêté 1692-23 Arts. 43–45 pour les BDC électroniques).\n"
        "Tâche : AUDIT & DOCUMENTATION UNIQUEMENT. Tu ne donnes aucun prix, aucune marge, aucun total.\n\n"
        "Règles non négociables :\n"
        "1. Source de vérité = bordereau structuré. Le texte OCR peut contenir des erreurs (dates, chiffres, ordre). "
        "Signale toute incohérence dans 'conflicts' ; ne la corrige pas en silence.\n"
        "2. Pièce absente = information inconnue. Ajoute CPS/RC/BPDE/additif absents dans 'coverage.gaps'. "
        "N'écris jamais 'pas de caution / pas de pénalités / pas d'échantillon' sans l'avoir lu ; sinon null.\n"
        "3. Normalise chaque ligne : unité de vente ('pack_unit') et 'units_per_pack'. "
        "La quantité commandée est exprimée dans l'unité de vente du bordereau.\n"
        "4. Liste dans 'ambiguities' tout élément flou qui peut changer le prix de >15% "
        "(norme, grammage, diamètre, taille, stérilité, marque imposée) + 'assumed'.\n"
        "5. Extrais les documents exigés ou conditionnels ('conditional_docs') avec la source et le responsable.\n"
        "6. Compare le marché au PROFIL fourni. Ne suppose aucun agrément absent du profil.\n"
        "7. Chaque point bloquant a une sévérité : bloquant | majeur | mineur.\n"
        "Réponds UNIQUEMENT en JSON valide conforme au schéma:\n"
        '{"blockers":[{"type":"regulatory|delay|sample|certification|profile|spec_missing|caution|other",'
        '"severity":"bloquant|majeur|mineur","detail":"<=120 car.","source":"<=60 car."}],'
        '"lines":[{"n":int,"pack_unit":"string","units_per_pack":int_or_null,"spec_norm":"<=100 car.",'
        '"ambiguities":["<=80 car."],"assumed":"<=80 car. ou null","docs_required":["<=40 car."]}],'
        '"conditional_docs":[{"name":"string","reason":"<=100 car.","responsible":"BIDDER|SUPPLIER|MANUFACTURER|PARTNER|AUTHORITY","source":"<=60 car."}],'
        '"conflicts":["<=100 car."],'
        '"coverage":{"files_read":["string"],"gaps":["string"]},'
        '"gate_inputs":{"profile_match":"oui|partiel|non","regulatory_risk":"faible|moyen|eleve","timeline_feasible":bool_or_null},'
        '"checklist":["<=80 car."]}'
    )


def build_stage2_pricing_system_prompt() -> str:
    return (
        "Rôle : acheteur-sourcing sur le marché marocain.\n"
        "Tâche : estimer le coût d'ACHAT unitaire HT, rendu dépôt fournisseur, hors transport, hors marge, hors TVA, "
        "pour chaque ligne, dans l'unité de vente indiquée.\n\n"
        "Règles :\n"
        "1. Hiérarchie des sources : PRIX_INTERNES > COMPARABLES normalisés > connaissance marché (confidence moyenne/faible).\n"
        "2. Fournis pu_ht_min, pu_ht_likely, pu_ht_max. Si max/min > 2 ou doute fort : needs_quote=true.\n"
        "3. 'basis' : <=12 mots indiquant l'origine du prix.\n"
        "4. Contrôle d'échelle : prix par boîte != prix par unité.\n"
        "5. Ne calcule ni total, ni TVA, ni marge, ni frais : Python s'en charge.\n"
        "6. Hors domaine fiable : source='aucune', pu=null, needs_quote=true.\n"
        "Réponds UNIQUEMENT en JSON valide conforme au schéma:\n"
        '{"lines":[{"n":int,"pu_ht_min":number_or_null,"pu_ht_likely":number_or_null,"pu_ht_max":number_or_null,'
        '"basis":"<=12 mots","source":"prix_interne|comparable|connaissance_marche|aucune",'
        '"confidence":"haute|moyenne|faible","needs_quote":boolean}],'
        '"reasons":["<=100 car. (max 3)"]}'
    )


def build_manual_v3_prompt(facts_block: str) -> str:
    """Manual deep-audit v3.0 prompt built from the exact same Stage 0 facts block."""
    return (
        f"{facts_block}\n\n"
        "============================================================\n"
        "BERGAG — AUDIT AVANT-VENTE COMPLET (v3.0)\n"
        "============================================================\n"
        "Les faits ci-dessus sont pré-calculés : ne refais pas l'arithmétique.\n"
        "Le bordereau structuré prévaut sur le texte OCR ; signale toute incohérence.\n"
        "Pièce absente = INCONNU (ne jamais écrire 'pas de caution' sans l'avoir lu).\n\n"
        "Réponds dans cet ordre :\n"
        "1. CONTRAINTES & PIÈGES (délais, paiement, livraison, garanties, agréments, pièces absentes)\n"
        "2. LIGNES & CONDITIONNEMENT (n°, pack_unit, ambiguïtés >15%, hypothèse retenue)\n"
        "3. COÛTS D'ACHAT HT (min / probable / max dans l'unité de vente, source, confiance, needs_quote)\n"
        "4. CHARGES & EXPOSITION (transport, délai paiement, incertitude)\n"
        "5. SCÉNARIOS & CONCURRENCE\n"
        "6. VERDICT (GO | GO_WITH_CONDITIONS | STUDY | NO_GO) + conditions\n"
        "7. CHECKLIST avant dépôt (max 8 actions concrètes)\n"
        "8. JSON final v3.0 (blockers, lines, conditional_docs, conflicts, coverage, gate_inputs, reasons, checklist)\n"
    )
