"""Focused Stage 1 (Audit/Docs) and Stage 2 (Pricing) prompts for Engine v3.0.

No example values in JSON schemas (prevents anchoring). Same contract for auto & manual v3.0.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def build_stage1_audit_system_prompt() -> str:
    return (
        "Rôle : analyste DCE marchés publics marocains (Décret 2-22-431, Art. 91 pour les BDC, "
        "Arrêté 1692-23 Arts. 43–45 pour les BDC électroniques).\n"
        "Tâche : AUDIT & DOCUMENTATION UNIQUEMENT. Tu ne donnes aucun prix, aucune marge, aucun total.\n\n"
        "Règles non négociables :\n"
        "1. Source de vérité = bordereau structuré. Le texte OCR peut contenir des erreurs (dates, chiffres, ordre). "
        "Signale toute incohérence dans 'conflicts' ; ne la corrige pas en silence.\n"
        "2. Pièce absente = information inconnue. Ajoute CPS/RC/BPDE/additif absents dans 'coverage.gaps'. "
        "N'écris jamais 'pas de caution / pas de pénalités / pas d'échantillon' sans l'avoir lu ; sinon null. "
        "IMPORTANT BDC (Art. 91) : un Bon de Commande utilise normalement un **Avis d'achat PDF** (sans CPS d'AO complet). "
        "Si un Avis d'achat est lu pour un BDC, NE classe JAMAIS « absence du CPS / RC » en sévérité 'bloquant' (utilise 'majeur' ou 'mineur' uniquement si une spécification technique indispensable manque).\n"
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


def _norm_ws(s: Any) -> str:
    return " ".join(str(s or "").split()).strip()


def build_manual_v3_context_block(
    *,
    tender: Any,
    source_type: str,
    buyer_name: str,
    ao_detail: Optional[Any] = None,
    dce_bundle: Optional[Dict[str, Any]] = None,
    similarity_data: Optional[Dict[str, Any]] = None,
    buyer_dossier: Optional[Dict[str, Any]] = None,
    radar_awards: Optional[List[Any]] = None,
    cps_findings: Optional[Dict[str, Any]] = None,
    profile: Optional[Any] = None,
    target_margin_pct: float = 25.0,
    tjm_mad: float = 1500.0,
    max_dce_chars: int = 22000,
) -> str:
    """Build rich Stage 0 + full cleaned DCE context for manual external AI v3.0 analysis.

    Unlike the compact 1-click Gemini API payload, this keeps the full cleaned Avis/CPS/BPDE
    excerpts (so estimation, delivery delay, payment terms, caution, and submission route are
    never lost when narrow regexes miss them), plus Art. 91, TJM, margin, buyer history, and
    explicit scale warnings on comparables.
    """
    from src.engine.ai_runner import (
        _clean_ocr_noise,
        _compute_days_left,
        _detect_ocr_year_conflicts,
        _filter_comparables_band,
    )

    is_bdc = (source_type or "bdc").lower() != "ao"
    proc_label = "BDC (Art. 91)" if is_bdc else "AO (Appel d'Offres)"
    portal_id = getattr(tender, "portal_id", "")
    ref = _norm_ws(getattr(tender, "reference", None) or "N/R")
    title = _norm_ws(getattr(tender, "title", None) or "N/R")
    location = _norm_ws(getattr(tender, "execution_location", None) or getattr(tender, "city", None) or "N/R")
    deadline_val = getattr(tender, "deadline_at", None)
    deadline_str = str(deadline_val) if deadline_val else "N/R"
    days_left = _compute_days_left(deadline_val)
    days_str = f"{days_left:.1f} jour(s)" if days_left is not None else "inconnu"
    category = _norm_ws(getattr(tender, "category", None) or getattr(tender, "nature", None) or "")
    est_mad = getattr(ao_detail, "estimation_mad", None) if ao_detail is not None else None
    est_str = f"{float(est_mad):,.2f} MAD TTC" if est_mad else "Non précisée dans les données structurées (vérifier dans l'Avis/CPS ci-dessous)"

    # Profile summary
    prof_name = _norm_ws(getattr(profile, "name", None) or getattr(profile, "profile_id", None) or "Non renseigné")
    prof_desc = _norm_ws(getattr(profile, "description", None) or "")
    exclusions = getattr(profile, "negative_keywords", None) or getattr(profile, "exclusions", None) or []
    excl_str = ", ".join(str(x) for x in list(exclusions)[:15]) if exclusions else "aucune renseignée"

    # Art. 91 & competition summary from buyer_dossier / similarity_data
    art91_line = "Non vérifiable sans cumul exhaustif ordonnateur / même nature (ne pas affirmer le solde exact)."
    if isinstance(buyer_dossier, dict):
        used_amt = buyer_dossier.get("art91_consumed_ttc") or buyer_dossier.get("spent_ttc")
        rem_amt = buyer_dossier.get("art91_remaining_ttc") or buyer_dossier.get("remaining_ttc")
        pct = buyer_dossier.get("art91_consumed_pct") or buyer_dossier.get("consumed_pct")
        if used_amt is not None or rem_amt is not None:
            pct_txt = f"{float(pct):.1f}% consommé — " if pct is not None else ""
            u_txt = f"{float(used_amt):,.0f} DH" if used_amt is not None else "—"
            r_txt = f"{float(rem_amt):,.0f} DH TTC" if rem_amt is not None else "—"
            art91_line = f"{pct_txt}cumul observé : {u_txt} / 500 000 DH — reste observé estimé : {r_txt} (indicateur non opposable)"
    if isinstance(similarity_data, dict) and not isinstance(buyer_dossier, dict):
        pass

    # Bordereau (deduplicate specs when identical to designation)
    line_items = list(getattr(tender, "line_items", None) or [])
    bord_lines: List[str] = []
    if line_items:
        bord_lines.append("| N° | Désignation | Spécifications techniques | Unité | Qté | TVA | Marque |")
        bord_lines.append("|---:|---|---|---|---:|---:|---|")
        for idx, it in enumerate(line_items, start=1):
            des = _norm_ws(getattr(it, "designation", None) or "")
            spec = _norm_ws(getattr(it, "technical_specs", None) or "")
            if spec and spec.lower() == des.lower():
                spec = "— (identique à la désignation)"
            unit = _norm_ws(getattr(it, "unit", None) or "U")
            qty = getattr(it, "quantity", 1)
            try:
                qty_str = f"{float(qty):g}"
            except (TypeError, ValueError):
                qty_str = str(qty)
            vat = _norm_ws(getattr(it, "tva_rate", None) or getattr(it, "vat_rate", None) or "20%")
            brand = _norm_ws(getattr(it, "brand", None) or "—")
            bord_lines.append(f"| {idx} | {des} | {spec or '—'} | {unit} | {qty_str} | {vat} | {brand} |")
        portal_guarantees: List[str] = []
        for it in line_items:
            wg = _norm_ws(getattr(it, "warranty_required", None) or "")
            if wg and wg not in portal_guarantees:
                portal_guarantees.append(wg)
        if portal_guarantees:
            bord_lines.append("\n**Garanties exigées (rubrique portail) :**")
            for wg in portal_guarantees[:4]:
                bord_lines.append(f"- {wg}")
    else:
        bord_lines.append("(Aucune ligne structurée — se référer intégralement aux pièces jointes ci-dessous.)")

    # Comparables with explicit unit-scale warning
    raw_sim = list((similarity_data or {}).get("similar_awards") or []) if isinstance(similarity_data, dict) else []
    kept, discarded, band = _filter_comparables_band(raw_sim)
    comp_lines: List[str] = []
    if kept:
        band_txt = f"{band[0]:,.0f}–{band[1]:,.0f} MAD TTC" if band else "non bornée"
        comp_lines.append(f"Bande filtrée (0.3×–3× médiane) : {band_txt} | retenus : {len(kept)} | écartés hors échelle : {discarded}")
        comp_lines.append(
            "ATTENTION ÉCHELLE : ces montants sont des TOTAUX GLOBAUX de marchés (non normalisés par quantité unitaire). "
            "Ne JAMAIS t'ancrer dessus si les quantités du présent dossier sont nettement plus élevées ou plus faibles."
        )
        bidders_vals = [float(a["devis_count"]) for a in kept if a.get("devis_count")]
        if bidders_vals:
            avg_b = sum(bidders_vals) / len(bidders_vals)
            comp_lines.append(f"Intensité concurrentielle observée : moy. {avg_b:.1f} devis reçus.")
        for a in kept[:6]:
            w = _norm_ws(a.get("winner_name") or "—")
            amt = a.get("amount_ttc") or a.get("amount") or 0
            try:
                amt_s = f"{float(amt):,.0f} MAD"
            except (TypeError, ValueError):
                amt_s = str(amt)
            nb = f" ({a['devis_count']} devis)" if a.get("devis_count") else ""
            obj = _norm_ws(a.get("object") or a.get("title") or "")[:90]
            comp_lines.append(f"  - {w} | {amt_s}{nb} | {obj}")
    else:
        comp_lines.append("(Aucun comparable similaire exploitable.)")

    # Buyer recent awards
    buyer_hist_lines: List[str] = []
    for aw in (radar_awards or [])[:5]:
        w = _norm_ws(getattr(aw, "winner_name_raw", None) or getattr(aw, "winner_name", None) or "—")
        amt = getattr(aw, "amount_ttc", None) or getattr(aw, "amount", None) or 0
        try:
            amt_s = f"{float(amt):,.0f} MAD"
        except (TypeError, ValueError):
            amt_s = str(amt)
        obj = _norm_ws(getattr(aw, "object_raw", None) or getattr(aw, "object", None) or "")[:90]
        dt = str(getattr(aw, "published_at", None) or "")[:10]
        buyer_hist_lines.append(f"  - [{dt}] {w} | {amt_s} | {obj}")

    # Multi-file deterministic findings (accept CPSFindings Pydantic model OR dict)
    cps_dict: Optional[Dict[str, Any]] = None
    if cps_findings is not None:
        if hasattr(cps_findings, "model_dump"):
            cps_dict = cps_findings.model_dump()
        elif isinstance(cps_findings, dict):
            cps_dict = cps_findings

    cps_lines: List[str] = []
    if cps_dict:
        scalar_labels = (
            ("caution_provisoire", "Caution provisoire"),
            ("execution_delay", "Délai d'exécution"),
            ("warranty_period", "Délai de garantie"),
        )
        for k, lbl in scalar_labels:
            v = cps_dict.get(k)
            if v:
                cps_lines.append(f"  - {lbl}: {_norm_ws(v)[:240]}")
        if cps_dict.get("caution_physical_deposit"):
            cps_lines.append("  - Dépôt physique caution provisoire: OUI (obligatoire avant clôture)")
        if cps_dict.get("caution_amount_on_portal_only"):
            cps_lines.append("  - Montant caution absent du PDF: vérifier rubrique « Garanties exigées » sur le portail")
        if cps_dict.get("site_visit_required"):
            cps_lines.append("  - Visite des lieux: OBLIGATOIRE")
        if cps_dict.get("penalties_mentioned"):
            cps_lines.append("  - Pénalités de retard: MENTIONNÉES")
        if cps_dict.get("has_additif"):
            cps_lines.append("  - Additif / rectificatif: PRÉSENT dans le dossier")
        for k, lbl in (
            ("team_requirements", "Équipe & profils exigés"),
            ("deliverables", "Livrables exigés"),
            ("certifications_required", "Certifications / agréments"),
            ("submission_channels", "Canaux de dépôt détectés"),
            ("off_portal_contacts", "Contacts hors portail"),
            ("unreadable_files", "Pièces non lues (scan)"),
        ):
            vals = [str(x).strip() for x in (cps_dict.get(k) or []) if str(x).strip()]
            if vals:
                cps_lines.append(f"  - {lbl}: " + " | ".join(_norm_ws(x)[:160] for x in vals[:6]))
        for al in (cps_dict.get("blocking_alerts") or [])[:12]:
            if al:
                cps_lines.append(f"  - [ALERTE] {_norm_ws(al)[:240]}")

    # Full cleaned DCE excerpts (NEVER silently drop a read PDF!)
    files_inc = list((dce_bundle or {}).get("files_included") or [])
    files_skip = list((dce_bundle or {}).get("files_skipped") or [])
    read_names = [str(f.get("filename") or "piece") for f in files_inc]
    present_roles = " ".join(f"{f.get('role', '')} {f.get('filename', '')}" for f in files_inc).lower()
    raw_texts = [str(f.get("text") or "") for f in files_inc if f.get("text")]
    ocr_joined_low = " ".join(raw_texts)[:16000].lower()
    try:
        has_extracted_bpde = bool(getattr(tender, "line_items", None))
    except Exception:
        has_extracted_bpde = False
    if not has_extracted_bpde:
        has_extracted_bpde = any(tok in ocr_joined_low for tok in ("bordereau des prix", "détail estimatif", "bpde", "bpu"))

    missing_std = [
        lbl for lbl, tok in (("CPS", "cps"), ("RC", "rc"), ("BPDE", "bpde"), ("additif", "additif"))
        if tok not in present_roles
        and not (is_bdc and lbl == "RC" and "avis" in present_roles)
        and not (lbl == "BPDE" and has_extracted_bpde)
    ]
    ocr_conflicts = _detect_ocr_year_conflicts(deadline_str, raw_texts)

    dce_sections: List[str] = []
    remaining_budget = max(4000, int(max_dce_chars))
    for f in files_inc:
        fname = str(f.get("filename") or "piece")
        role = str(f.get("role") or "pièce")
        cleaned = _clean_ocr_noise(str(f.get("text") or ""))
        if not cleaned:
            dce_sections.append(f"### Fichier : {fname} [{role}] — (Texte vide ou scan non OCRisé)")
            continue
        if remaining_budget <= 300:
            dce_sections.append(f"### Fichier : {fname} [{role}] — (Tronqué faute de budget caractères)")
            continue
        chunk = cleaned[:remaining_budget]
        truncated_note = " […TRONQUÉ]" if len(cleaned) > len(chunk) else ""
        dce_sections.append(f"### Fichier : {fname} [{role}]{truncated_note}\n{chunk}")
        remaining_budget -= len(chunk)

    parts = [
        "============================================================",
        "0. CONTEXTE FACTUEL, PROFIL & PARAMÈTRES INTERNES",
        "============================================================",
        f"- Consultation : {proc_label} | Réf : {ref} | ID Mostachar : #{portal_id}",
        f"- Objet : {title}",
        f"- Acheteur public : {buyer_name}",
        f"- Lieu d'exécution / livraison : {location}",
        f"- Catégorie : {category or 'N/R'}",
        f"- Date limite : {deadline_str} | Jours restants : {days_str}",
        f"- Estimation administration : {est_str}",
        f"- Plafond Art. 91 : {art91_line}" if is_bdc else "- Cadre budgétaire : Appel d'offres (hors plafond BDC Art. 91)",
        f"- Paramètres chiffrage : Marge nette cible = {target_margin_pct:.1f}% | TJM interne = {tjm_mad:,.0f} MAD HT/jour",
        f"- Profil actif : {prof_name}" + (f" ({prof_desc[:160]})" if prof_desc else ""),
        f"- Exclusions / Hors périmètre : {excl_str}",
        f"- Pièces lues ({len(read_names)}) : {', '.join(read_names) if read_names else 'aucune'}",
        f"- Pièces absentes / non jointes : {', '.join(missing_std) if missing_std else 'aucune détectée'}",
    ]
    if files_skip:
        skip_names = [str(s.get("filename") or s) for s in files_skip[:6]]
        parts.append(f"- Pièces non lues / ignorées : {', '.join(skip_names)}")
    if ocr_conflicts:
        parts.append(f"- CONFLITS OCR DÉTECTÉS : {' | '.join(ocr_conflicts)}")
    if cps_lines:
        parts.append("\n### Clauses clés pré-détectées :\n" + "\n".join(cps_lines))

    parts.append("\n============================================================")
    parts.append(f"1. BORDEREAU DES PRIX ({len(line_items)} LIGNE(S))")
    parts.append("============================================================")
    parts.append("\n".join(bord_lines))

    parts.append("\n============================================================")
    parts.append("2. CORRIDOR EMPIRIQUE & CONCURRENCE")
    parts.append("============================================================")
    parts.append("\n".join(comp_lines))
    if buyer_hist_lines:
        parts.append("\nHistorique récent de cet acheteur :\n" + "\n".join(buyer_hist_lines))

    parts.append("\n============================================================")
    parts.append("3. CONTENU INTÉGRAL NETTOYÉ DES PIÈCES JOINTES (AVIS / CPS / BPDE)")
    parts.append("============================================================")
    parts.append("\n\n".join(dce_sections) if dce_sections else "(Aucune pièce jointe lue.)")

    return "\n".join(parts)


def build_manual_v3_prompt(facts_block: str) -> str:
    """Complete manual deep-audit v3.0 prompt with Moroccan legal rules, 5-category docs & system_updates JSON."""
    return (
        "Tu es **MOSTACHAR v3.0**, ingénieur avant-vente senior & expert en marchés publics marocains "
        "(Décret n° 2-22-431 du 8 mars 2023, Article 91 pour les BDC ≤ 500 000 MAD TTC/an par ordonnateur et même nature ; "
        "Arrêté n° 1692-23, Articles 43–45 pour les BDC électroniques : devis portail, signature électronique, confirmation 24h).\n\n"
        f"{facts_block}\n\n"
        "============================================================\n"
        "RÈGLES NON NÉGOCIABLES D'EXACTITUDE & DE TRAÇABILITÉ (v3.0)\n"
        "============================================================\n"
        "1. **Ne jamais inventer** : prix, agrément, caution, pénalité, délai ou référence. Étiquette chaque fait critique "
        "(`DOCUMENT_FACT` / `MODEL_ESTIMATE` / `UNKNOWN`).\n"
        "2. **Absent ≠ non requis** : une pièce non jointe (ex. CPS, BPDE, additif) est `UNKNOWN` / `NOT_PROVIDED`. "
        "N'écris JAMAIS « pas de caution » ou « pas de pénalités » sans l'avoir lu explicitement dans les pièces.\n"
        "3. **Bordereau vs OCR** : signale toute incohérence (date, estimation, quantité, unité, email, référence) dans `conflicts`.\n"
        "4. **Droit marocain & faux blocages** : vérifie la voie de dépôt (électronique vs physique), les exigences sectorielles éventuelles "
        "(ex. dispositifs médicaux Loi 84-12 / AMMPS) en les signalant `CHECK_REQUIRED` sans inventer un NO-GO automatique injustifié. "
        "Si un CPS n'est pas joint à un BDC, ne conclus pas automatiquement NO-GO.\n"
        "5. **Unités & échelle** : vérifie strictement l'unité de vente (PACK / BOITE / BIDON / U / LOT). Ne confonds jamais prix unitaire et prix par pack. "
        "N'ancre PAS tes prix sur le corridor si l'échantillon est marqué non normalisé ou disproportionné par rapport aux quantités.\n"
        "6. **Raisonnement dans l'ordre** : contraintes → lignes → coûts unitaires HT (min/probable/max) → charges & BFR → scénarios → verdict EN DERNIER.\n"
        "7. **Arithmétique propre** : chaque total ligne = Qté × PU HT, Total Charges = somme exacte des postes, Total TTC = Total HT × (1 + TVA). "
        "Distingue clairement **marge sur prix de vente** et **coefficient/markup sur coût**.\n\n"
        "============================================================\n"
        "STRUCTURE DE RÉPONSE ATTENDUE (MARKDOWN + JSON SYNCHRONISABLE)\n"
        "============================================================\n"
        "1. **Synthèse exécutive & Verdict** (`GO` | `GO_WITH_CONDITIONS` | `STUDY` | `NO_GO`) — 5 lignes max + raison décisive + confiance (`HIGH` | `MEDIUM` | `LOW` | `INSUFFICIENT`).\n"
        "2. **Conformité réglementaire & Contraintes DCE** : procédure, voie de dépôt (électronique vs physique / double dépôt email / Arrêté 1692-23), anomalies (webmail personnel, URL incomplète, notes modèle résiduelles), caution provisoire (montant exact si rubrique « Garanties exigées » présente, mode de dépôt physique ou portail), composition d'équipe & profils/CVs/contreseings/diplômes exigés, délai d'exécution/livraison, délai de paiement, estimation administration (plancher -25% / plafond +20% si applicable), échantillons, garanties, pièces absentes & conflits OCR.\n"
        "3. **Audit des lignes & Conditionnement** : tableau N° | Désignation | Unité vente | Ambiguïtés >15% | Hypothèse retenue | Exigence technique / marque équivalente.\n"
        "4. **Registre documentaire (5 catégories)** : (A) Soumission obligatoire, (B) Éligibilité conditionnelle / sectorielle, (C) Après attribution (ex. confirmation 24h), (D) Livraison / réception / paiement, (E) Interne avant-vente — avec statut (`MANDATORY_AT_SUBMISSION` / `CONDITIONALLY_REQUIRED` / `REQUIRED_AFTER_AWARD` / `UNKNOWN`), responsable et action.\n"
        "5. **Coûts d'achat HT (fourchettes), Charges externes & BFR** : tableau par ligne (`pu_ht_min`, `pu_ht_likely`, `pu_ht_max`, source, confiance, `needs_quote`, exposition = qté × (max − min)). Sépare chaque charge externe (transport vers le lieu réel, import, SAV/garantie, caution/BFR/financement, imprévus) + **Total Charges Externes HT** + effort J/H × TJM.\n"
        "6. **Devis client proposé & 3 Scénarios** : tableau par ligne + Total HT / TVA / Total TTC (vérifié `≤ 500 000 DH TTC` pour un BDC et vs estimation administration) + Agressif / Équilibré / Confort + EV et probabilité de gain.\n"
        "7. **Rétro-planning, Plan d'action & Checklist avant dépôt** : si la clôture est proche (≤ 72h ouvrées), construis un rétro-planning jalonné (banque/caution physique, signatures/contreseings CVs, diplômes, note méthodologique, planning prévisionnel, double dépôt email/portail, marge sécurité). Liste `- [ ]` priorisée par chemin critique (qui fait quoi, avant quelle heure).\n"
        "8. **Bloc JSON v3.0 obligatoire (avec `system_updates` compatible import Mostachar)** :\n"
        "Termine ta réponse par UN SEUL bloc ```json contenant exactement cette structure (sans valeurs d'exemple fictives — remplace par tes vrais chiffres calculés) :\n"
        "```json\n"
        "{\n"
        '  "schema_version": "3.0",\n'
        '  "verdict": "GO|GO_WITH_CONDITIONS|STUDY|NO_GO",\n'
        '  "priority_tier": "P1|P2|P3|P4",\n'
        '  "confidence": "HIGH|MEDIUM|LOW|INSUFFICIENT",\n'
        '  "opportunity_score": 0,\n'
        '  "technical_fit_x": 0,\n'
        '  "commercial_value_y": 0,\n'
        '  "win_probability_z": 0,\n'
        '  "why_reasons": ["X: ...", "Y: ...", "Z: ..."],\n'
        '  "bid_strategy": "Stratégie en 1 phrase",\n'
        '  "blockers": [{"type": "regulatory|delay|sample|certification|profile|spec_missing|caution|other", "severity": "bloquant|majeur|mineur", "detail": "...", "source": "..."}],\n'
        '  "conflicts": ["..."],\n'
        '  "coverage": {"files_read": ["..."], "gaps": ["..."]},\n'
        '  "gate_inputs": {"profile_match": "oui|partiel|non", "regulatory_risk": "faible|moyen|eleve", "timeline_feasible": true},\n'
        '  "submission_route": "ELECTRONIC|PHYSICAL|MIXED_CHECK_NOTICE|UNKNOWN",\n'
        '  "documentation_register": [{"category": "submission|conditional_eligibility|after_award|delivery_acceptance_payment|internal_pre_sales", "name": "...", "requirement_status": "...", "responsible": "...", "source": "..."}],\n'
        '  "lines": [{"n": 1, "pack_unit": "...", "units_per_pack": null, "pu_ht_min": 0, "pu_ht_likely": 0, "pu_ht_max": 0, "basis": "...", "source": "prix_interne|comparable|connaissance_marche|aucune", "confidence": "haute|moyenne|faible", "needs_quote": true, "ambiguities": []}],\n'
        '  "checklist": ["..."],\n'
        '  "system_updates": {\n'
        '    "line_costs_ht": {"1": 0},\n'
        '    "external_charges": [\n'
        '      {"category": "transport", "label": "Transport & Livraison", "amount_ht": 0, "rationale": "..."},\n'
        '      {"category": "sav", "label": "Garantie & SAV", "amount_ht": 0, "rationale": "..."},\n'
        '      {"category": "finance", "label": "Caution, timbre & BFR", "amount_ht": 0, "rationale": "..."},\n'
        '      {"category": "imprevus", "label": "Imprévus & aléas", "amount_ht": 0, "rationale": "..."}\n'
        "    ],\n"
        '    "logistics_ht": 0,\n'
        '    "effort_jh": 0,\n'
        '    "target_margin_pct": 0,\n'
        '    "scenario_name": "Équilibré",\n'
        '    "logistics_rationale": "...",\n'
        '    "references_requises": [],\n'
        '    "checklist": ["..."],\n'
        '    "sourcing_specs": [{"line": 1, "spec": "...", "estimated_pu_ht": 0}]\n'
        "  }\n"
        "}\n"
        "```\n"
    )
