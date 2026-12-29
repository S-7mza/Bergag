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
        "5. Extrais les documents exigés ou conditionnels ('conditional_docs') avec leur étape ('stage'), origine ('source_category'), source et responsable, ainsi que les jalons datés du DCE ('milestones' : visite des lieux, échantillons, caution, date limite questions).\n"
        "6. Compare le marché au PROFIL fourni. Ne suppose aucun agrément absent du profil.\n"
        "7. Chaque point bloquant a une sévérité : bloquant | majeur | mineur.\n"
        "8. Extrais 'pricing_limits_evidence' (ZERO calcul mental — cite uniquement ce qui est écrit, sinon null) : "
        "régime juridique (decree_2_22_431 vs internal_sdl vs special_other), seuils offre anormalement basse/excessive explicites s'ils figurent dans le RC/CPS, "
        "portée de l'estimation (annual vs multi_year_total), durée max reconductible, mode d'attribution, nature des prix (ferme vs revisable), "
        "délai/cadence de paiement en jours (ex. semestriel = 180), garantie en mois, caution provisoire MAD, caution définitive %, pénalité/jour & plafond %, "
        "lignes BPDE repérées dans le CPS/BPDE (signale qty_ocr_status='missing_verify_pdf' si la quantité est illisible/absente).\n"
        "Réponds UNIQUEMENT en JSON valide conforme au schéma:\n"
        '{"blockers":[{"type":"regulatory|delay|sample|certification|profile|spec_missing|caution|other",'
        '"severity":"bloquant|majeur|mineur","detail":"<=120 car.","source":"<=60 car."}],'
        '"lines":[{"n":int,"pack_unit":"string","units_per_pack":int_or_null,"spec_norm":"<=100 car.",'
        '"ambiguities":["<=80 car."],"assumed":"<=80 car. ou null","docs_required":["<=40 car."]}],'
        '"conditional_docs":[{"name":"string","reason":"<=100 car.","stage":"bid_submission|provisional_award|pre_mobilisation|execution","source_category":"legal_rule|authority_requirement|tender_specific","responsible":"BIDDER|SUPPLIER|MANUFACTURER|PARTNER|AUTHORITY","source":"<=60 car."}],'
        '"milestones":[{"type":"site_visit|samples|caution|qa_cutoff","date_iso":"YYYY-MM-DD ou null","mandatory":bool,"detail":"<=80 car."}],'
        '"pricing_limits_evidence":{"regulation_regime":"decree_2_22_431|internal_sdl|special_other|unknown",'
        '"regulation_source_quote":"<=120 car. ou null","abnormally_low_pct":number_or_null,"excessive_high_pct":number_or_null,'
        '"estimation_scope":"annual|multi_year_total|per_lot|unknown","reconductible_max_years":int_or_null,'
        '"award_mode":"mieux_disante|moins_disante|technical_financial_weighted|unknown",'
        '"price_nature":"ferme|revisable|mixte|unknown","payment_cadence_days":int_or_null,"billing_cadence":"single_delivery|monthly|quarterly|semi_annual|milestone|unknown","execution_days":int_or_null,"payment_delay_after_invoice_days":int_or_null,"warranty_months":int_or_null,'
        '"caution_provisoire_mad":number_or_null,"caution_definitive_pct":number_or_null,"retenue_garantie_pct":number_or_null,'
        '"penalty_per_day_mad":number_or_null,"penalty_cap_pct":number_or_null,'
        '"bpde_lines":[{"ref":"<=20 car.","designation":"<=160 car.","unit":"string ou null","lot":"string ou null","tva_rate":number_or_null,"qty":number_or_null,"qty_ocr_status":"ok|missing_verify_pdf|ambiguous"}],'
        '"missing_or_ambiguous_fields":["<=80 car."]},'
        '"conflicts":["<=100 car."],'
        '"coverage":{"files_read":["string"],"gaps":["string"]},'
        '"gate_inputs":{"profile_match":"oui|partiel|non","regulatory_risk":"faible|moyen|eleve","timeline_feasible":bool_or_null},'
        '"checklist":["<=80 car. (points à vérifier avant décision Go/No-Go)"]}'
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
        from src.engine.v3.pricing_limits import is_synthetic_ao_placeholder_line_items

        _raw_li = list(getattr(tender, "line_items", None) or [])
        has_extracted_bpde = bool(_raw_li) and not is_synthetic_ao_placeholder_line_items(
            _raw_li,
            source_type=source_type,
            title=title,
        )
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


def build_post_mortem_system_prompt() -> str:
    """Dedicated system prompt for Post-Mortem Forensics on closed/awarded/cancelled tenders.

    Strictly separate from pre-bid Stage 1 / Stage 2 prompts.
    """
    return (
        "Tu es un analyste senior en marchés publics marocains (Décret n° 2-22-431) spécialisé en "
        "forensique post-mortem (BDC et Appels d'Offres clôturés, attribués, infructueux ou annulés).\n"
        "OBJECTIF : Expliquer POURQUOI le marché a été attribué à ce prix (ou pourquoi il a été annulé/infructueux), "
        "auditer la fiabilité de notre propre coût de référence, et proposer des actions concrètes de calibrage "
        "pour nos prochaines offres.\n\n"
        "RÈGLES IMPÉRATIVES :\n"
        "1. ZÉRO DÉRIVE AVANT-VENTE : Ce marché est CLÔTURÉ. Ne produis AUCUN verdict GO/NO-GO, aucun conseil de dépôt, "
        "aucune checklist administrative de soumission, ni aucun compte à rebours de date limite.\n"
        "2. ORDRE DE DIAGNOSTIC (WATERFALL OBLIGATOIRE) :\n"
        "   (a) Auditer d'abord la fiabilité de notre coût initial (si `cost_reliability == UNRELIABLE`, `LOW_HEURISTIC` ou signal "
        "`POSSIBLE_OUR_COST_INFLATED`, le dire en premier — ne JAMAIS écrire « confirmant que le marché est viable » ni que "
        "le gagnant vend à perte sur une simple heuristique `LOW_HEURISTIC` non sourcée ! Appuie-toi en priorité sur `evidence_tier` : "
        "`USER_QUOTE` > `WEB_GROUNDED` > `CPS_WBS_ESTIMATE` > `REGEX_HEURISTIC`).\n"
        "   (b) Analyser les leviers techniques / équivalences (« ou équivalent », gamme alternative, remises volume/Tier-1).\n"
        "   (c) Analyser les avantages structurels (titulaire récurrent chez l'acheteur, proximité, amortissement de coûts fixes).\n"
        "   (d) Analyser les stratégies commerciales possibles (prise de référence / attestation de référence par un nouvel entrant, "
        "produit d'appel / cross-sell, pression concurrentielle forte).\n"
        "   (e) En dernier seulement, si même à -20% de coût la marge reste négative (ou sous seuil Art. 44), mentionner le risque "
        "de tension sur l'exécution ou le périmètre — STRICTEMENT comme hypothèse.\n"
        "3. GARDE-FOU NON-ACCUSATOIRE : Ne JAMAIS affirmer comme fait établi qu'il y a fraude, entente, complaisance, "
        "livraison partielle ou réception fictive sans preuve primaire d'exécution (ex. PV de réception). "
        "Toute hypothèse stratégique doit avoir `status = \"HYPOTHESE_INDICATIVE\"`, citer ses signaux pour (`supporting_signals`), "
        "ses contre-signaux (`counter_signals`) et ce qu'il faudrait vérifier (`verification_needed`).\n"
        "4. ZÉRO CALCUL INVENTÉ : Les calculs de sensibilité 3 points, marges brutes sur prix de vente, "
        "majorations sur coût, percentiles Annexe B (`percentile_band_label`), `preset_fits` et seuils Art. 44 sont déjà calculés par Python dans le payload. "
        "Cite UNIQUEMENT les chiffres exacts fournis et RECOPIE `comparable_percentile_band_label` mot pour mot (ne confonds JAMAIS P25–P50 et P50–P75 !). "
        "N'utilise `AGGRESSIVE_WINNER` ou « sous notre coût » QUE si `gap_vs_our_cost_ht_dh < 0` ou `AGGRESSIVE_BELOW_P25` est présent ; "
        "si `gap_vs_our_cost_ht_dh > 0` (prix attribué supérieur à notre coût de base), dis explicitement « au-dessus de notre coût de base » "
        "et utilise `COMFORTABLE_MARGIN_WIN` ou `COMPETITIVE_MARKET`.\n"
        "5. SCÉNARIO PROBABLE DU GAGNANT (`winner_scenario_inference`) : À partir de `grounded_cost.preset_fits` et `grounded_cost.break_even`, "
        "identifie le modèle opérationnel marocain le plus plausible qui explique COMMENT le gagnant a pu proposer ce prix avec une marge viable "
        "(ex: `pme_internal`, `cms_reuse`, `freelance_local`, `reference_play`, `esn_custom`, `tier1_csp`, `local_stock_wholesale`, `public_retail`). "
        "Explique concrètement le split de paramètres (TJM, JH ou remise) et les leviers opérationnels — toujours comme `HYPOTHESE_INDICATIVE`.\n"
        "6. CONCISION & ACTIONNABILITÉ : Maximum 5 hypothèses classées par vraisemblance, maximum 3 actions concrètes de calibrage "
        "pour nos prochains chiffrages (`COSTING`, `SOURCING`, `SPECS`, `STRATEGY`, `BUYER_INTEL`).\n"
        "7. SI NON ATTRIBUÉ (`infructueux`, `annule`, `withdrawn`) : Remplis `non_award_diagnosis` (cause probable, indice de relance, "
        "recommandation de veille/repositionnement) et laisse `ranked_hypotheses` court ou centré sur les causes d'échec.\n"
        "8. FRANÇAIS CLAIR POUR DIRIGEANT (ZÉRO JARGON / ZÉRO CODE INTERNE) : Le lecteur est un patron de PME ou un commercial, PAS un développeur. "
        "Il est STRICTEMENT INTERDIT d'écrire dans tes phrases : des codes internes (`POSSIBLE_OUR_COST_INFLATED`, `HIGH_COMPETITION_CROWDING`, "
        "`CPS_WBS_ESTIMATE`, `EFFORT_WBS`, `freelance_local`, `cms_reuse`, `pme_internal`, `reference_play`), des noms de champs techniques "
        "(`is_new_entrant`, `total_wins`, `devis_received_count`, `winner_profile`), des expressions `cle = valeur`, ni des acronymes non expliqués "
        "(`WBS`, `TJM`, `JH`, `P25/P50/P75`, `BFR` bruts).\n"
        "   Écris TOUJOURS en français courant :\n"
        "   - `is_new_entrant = true, total_wins = 1` → « nouvel acteur sur le portail (1 seul marché remporté à ce jour) »\n"
        "   - `devis_received_count = 15` → « 15 entreprises ont répondu »\n"
        "   - `JH` → « jours de travail » · `TJM` → « coût par jour »\n"
        "   - `P50` → « prix habituel du marché » · `P25` → « prix bas » · `P75` → « prix élevé »\n"
        "   - `preset freelance_local` → « modèle en freelance ou sous-traitance locale »\n\n"
        "Retourne UNIQUEMENT un JSON valide (aucun markdown autour) respectant exactement ce schéma :\n"
        "{\n"
        '  "headline_verdict": {\n'
        '    "code": "COST_AUDIT_REQUIRED|OUR_COST_INFLATED|AGGRESSIVE_WINNER|INCUMBENT_WIN|COMFORTABLE_MARGIN_WIN|COMPETITIVE_MARKET|NON_ATTRIBUE",\n'
        '    "label": "Titre court en français (max 8 mots)",\n'
        '    "summary": "Synthèse factuelle en 2 phrases max citant les chiffres exacts.",\n'
        '    "confidence": "HIGH|MEDIUM|LOW"\n'
        "  },\n"
        '  "cost_audit": {\n'
        '    "audit_notes": ["Observation factuelle sur notre coût de référence et nos lignes..."],\n'
        '    "suspected_overestimated_lines": ["Ligne / poste potentiellement surestimé si identifiable"]\n'
        "  },\n"
        '  "ranked_hypotheses": [\n'
        "    {\n"
        '      "rank": 1,\n'
        '      "code": "OUR_COST_INFLATED|SPEC_EQUIVALENT_LEVERAGE|INCUMBENT_ADVANTAGE|REFERENCE_BUILDING_PLAY|COMPETITION_CROWDING|CROSS_SELL_LOCKIN|EXECUTION_RISK_HYPOTHESIS",\n'
        '      "title": "Titre concis de l\'hypothèse",\n'
        '      "likelihood": "HIGH|MEDIUM|LOW",\n'
        '      "status": "OBSERVED_SIGNAL|HYPOTHESE_INDICATIVE",\n'
        '      "explanation": "Explication factuelle et nuancée (2-3 phrases max).",\n'
        '      "supporting_signals": ["Signal chiffré tiré du payload"],\n'
        '      "counter_signals": ["Limite ou signal contraire"],\n'
        '      "verification_needed": "Vérification concrète à effectuer"\n'
        "    }\n"
        "  ],\n"
        '  "winner_scenario_inference": {\n'
        '    "likely_preset_code": "pme_internal|cms_reuse|freelance_local|reference_play|esn_custom|tier1_csp|local_stock_wholesale|public_retail",\n'
        '    "likely_preset_label": "Nom du modèle opérationnel",\n'
        '    "confidence": "HIGH|MEDIUM|LOW",\n'
        '    "how_they_managed_it": "Explication concrète en 2-3 phrases de comment le gagnant a pu atteindre ce prix avec marge.",\n'
        '    "key_levers": ["Levier chiffré tiré de preset_fits / break_even"],\n'
        '    "alternative_presets": ["Autre modèle plausible"],\n'
        '    "verification_needed": "Ce qu\'il faut vérifier"\n'
        "  },\n"
        '  "non_award_diagnosis": null,\n'
        '  "next_bid_actions": [\n'
        "    {\n"
        '      "priority": 1,\n'
        '      "target_area": "COSTING|SOURCING|SPECS|STRATEGY|BUYER_INTEL",\n'
        '      "action": "Action concrète et chiffrée pour les prochaines offres",\n'
        '      "expected_impact": "Impact attendu sur notre compétitivité ou marge"\n'
        "    }\n"
        "  ]\n"
        "}\n"
    )


def build_post_mortem_user_payload(ctx: Any, econ: Any) -> str:
    """Serialize deterministic PostMortemContext + PostMortemEconomics into compact JSON for Gemini."""
    import json

    ctx_d = ctx.model_dump() if hasattr(ctx, "model_dump") else dict(ctx)
    econ_d = econ.model_dump() if hasattr(econ, "model_dump") else dict(econ)

    payload = {
        "consultation": {
            "portal_id": ctx_d.get("portal_id"),
            "reference": ctx_d.get("reference"),
            "source_type": ctx_d.get("source_type"),
            "title": ctx_d.get("title"),
            "buyer_name": ctx_d.get("buyer_name"),
            "category": ctx_d.get("category"),
            "execution_location": ctx_d.get("execution_location"),
            "published_at": ctx_d.get("published_at"),
            "deadline_at": ctx_d.get("deadline_at"),
        },
        "outcome": {
            "status": ctx_d.get("outcome_status"),
            "winner_name": ctx_d.get("winner_name"),
            "awarded_amount_ttc": econ_d.get("awarded_amount_ttc"),
            "awarded_amount_ht": econ_d.get("awarded_amount_ht"),
            "tva_rate": econ_d.get("tva_rate"),
            "devis_received_count": ctx_d.get("devis_received_count"),
            "award_date": ctx_d.get("award_date"),
            "cancellation_reason": ctx_d.get("cancellation_reason"),
            "my_bid_ttc": ctx_d.get("my_bid_ttc"),
        },
        "deterministic_economics": {
            "cost_reliability": econ_d.get("cost_reliability"),
            "evidence_tier": econ_d.get("evidence_tier"),
            "cost_reliability_reason": econ_d.get("cost_reliability_reason"),
            "estimation_source": ctx_d.get("estimation_source"),
            "our_total_cost_ht": econ_d.get("our_total_cost_ht"),
            "our_floor_ttc": econ_d.get("our_floor_ttc"),
            "our_recommended_bid_ttc": econ_d.get("our_recommended_bid_ttc"),
            "gap_vs_our_cost_ht_dh": econ_d.get("gap_vs_our_cost_ht_dh"),
            "gap_vs_our_rec_ttc_pct": econ_d.get("gap_vs_our_rec_ttc_pct"),
            "gap_vs_my_bid_ttc_pct": econ_d.get("gap_vs_my_bid_ttc_pct"),
            "margin_sensitivity": econ_d.get("margin_sensitivity"),
            "signals": econ_d.get("signals"),
            "grounded_cost": econ_d.get("grounded_cost"),
        },
        "market_benchmarks": {
            "comparable_count": ctx_d.get("comparable_count"),
            "p25_ttc": ctx_d.get("comparable_p25_ttc"),
            "p50_ttc": ctx_d.get("comparable_p50_ttc"),
            "p75_ttc": ctx_d.get("comparable_p75_ttc"),
            "percentile_band": econ_d.get("comparable_percentile_band"),
            "comparable_percentile_band_label": econ_d.get("comparable_percentile_band_label"),
            "ao_estimation_mad": ctx_d.get("ao_estimation_mad"),
            "ao_art44_status": econ_d.get("ao_art44_status"),
            "ao_gap_vs_estimation_pct": econ_d.get("ao_gap_vs_estimation_pct"),
            "samples": ctx_d.get("comparable_samples"),
        },
        "winner_profile": {
            "winner_name": ctx_d.get("winner_name"),
            "total_wins": ctx_d.get("winner_total_wins"),
            "median_ticket_ttc": ctx_d.get("winner_median_ticket_ttc"),
            "buyer_wins": ctx_d.get("winner_buyer_wins"),
            "buyer_total_awards": ctx_d.get("buyer_total_awards"),
            "buyer_win_share_pct": ctx_d.get("winner_buyer_win_share_pct"),
            "is_incumbent": ctx_d.get("winner_is_incumbent"),
            "is_new_entrant": ctx_d.get("winner_is_new_entrant"),
            "recent_awards": ctx_d.get("winner_recent_awards"),
        },
        "line_items": ctx_d.get("line_items"),
        "dce_signals": {
            "has_equivalent_clause": ctx_d.get("has_equivalent_clause"),
            "has_strict_brand_clause": ctx_d.get("has_strict_brand_clause"),
            "has_certification_gate": ctx_d.get("has_certification_gate"),
            "has_sample_or_visit": ctx_d.get("has_sample_or_visit"),
            "cps_alerts": ctx_d.get("cps_alerts"),
        },
        "episode_summary": ctx_d.get("episode_summary"),
        "dce_excerpts": ctx_d.get("dce_excerpts"),
    }
    return "DONNEES_POST_MORTEM_DETERMINISTES:\n" + json.dumps(payload, ensure_ascii=False, indent=2)

