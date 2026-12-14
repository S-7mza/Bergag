"""Deterministic classifier for Moroccan Public Procurement AO types (Decree 2-22-431 / 2023).

Distinguishes the 7 procurement contract mechanisms across 4 orthogonal axes so
compound contracts (e.g. Alloti + Marché-cadre, or Dialogue compétitif + Tranches
conditionnelles) are never collapsed into a single lossy enum:

1. Procedure (`procedure_type`): AOO, AOOS, AOR, PRESELECTION, CONCOURS,
   DIALOGUE_COMPETITIF, NEGOCIE, AUTRE
2. Contract form (`contract_form`): non_determine, ordinaire, cadre,
   reconductible, tranches_conditionnelles, conception_realisation
3. Allotment (`is_alloti`, `lots_count`): True (alloti), False (lot unique),
   None (undetermined without DCE)
4. Origin (`is_offre_spontanee`): True / False
"""

import re
from typing import Any, Dict, List, Optional, Tuple


CONTRACT_FORM_LABELS: Dict[str, str] = {
    "non_determine": "À vérifier (DCE)",
    "ordinaire": "Marché ordinaire",
    "cadre": "Marché-cadre",
    "reconductible": "Marché reconductible",
    "tranches_conditionnelles": "Tranches conditionnelles",
    "conception_realisation": "Conception-réalisation",
}

PROCEDURE_LABELS: Dict[str, str] = {
    "AOO": "Appel d'offres ouvert",
    "AOOS": "Appel d'offres ouvert simplifié",
    "AOR": "Appel d'offres restreint",
    "PRESELECTION": "Appel d'offres avec présélection",
    "CONCOURS": "Concours",
    "DIALOGUE_COMPETITIF": "Dialogue compétitif",
    "NEGOCIE": "Procédure négociée",
    "AUTRE": "Autre procédure",
}

AO_TYPE_FILTER_TAGS = {
    "cadre",
    "marche_cadre",
    "reconductible",
    "marche_reconductible",
    "tranches_conditionnelles",
    "conception_realisation",
    "alloti",
    "lot_unique",
    "dialogue_competitif",
    "offre_spontanee",
    "ordinaire",
    "non_determine",
}

_IT_NON_ART10_RE = re.compile(
    r"\b(?:site\s+web|portail\s+web|application\s+(?:web|mobile|informatique|m[ée]tier)|"
    r"syst[èe]me\s+d['’]information|logiciel|progiciel|plateforme\s+(?:web|num[ée]rique|en\s+ligne)|"
    r"charte\s+graphique|campagne\s+de\s+communication|film\s+institutionnel|capsule\s+vid[ée]o)\b",
    re.IGNORECASE,
)

_ART10_CONTEXT_RE = re.compile(
    r"\b(?:article\s*10|art\.?\s*10|concours|groupement\s+d['’]entreprises|"
    r"chef\s+du\s+gouvernement|ouvrage\s+(?:complexe|d['’]art)|infrastructure|barrage|"
    r"b[âa]timent|g[ée]nie\s+civil|station\s+de\s+traitement|centrale)\b",
    re.IGNORECASE,
)


def _norm_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def _snippet(text: str, start: int, end: int, radius: int = 75) -> str:
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    frag = _norm_spaces(text[lo:hi])
    return frag[:220]


def normalize_procedure_type(
    raw_procedure: Optional[str] = None,
    raw_mode: Optional[str] = None,
    title: Optional[str] = None,
    dce_text: Optional[str] = None,
) -> str:
    """Normalizes Atexo portal procedure text into a canonical code."""
    primary = _norm_spaces(f"{raw_procedure or ''} {raw_mode or ''}").lower()
    fallback = _norm_spaces(f"{title or ''} {(dce_text or '')[:2500]}").lower()

    for blob in (primary, fallback):
        if not blob:
            continue
        if "dialogue" in blob and ("compétitif" in blob or "competitif" in blob):
            return "DIALOGUE_COMPETITIF"
        if re.search(r"\bconcours\b", blob):
            return "CONCOURS"
        if re.search(r"\b(?:ouvert\s+simplifi[ée]|aoos)\b", blob):
            return "AOOS"
        if re.search(r"\b(?:appel\s+d['’]offres\s+restreint|aor)\b", blob) or (
            blob == primary and "restreint" in blob
        ):
            return "AOR"
        if re.search(r"\bpr[ée]s[ée]lection\b", blob):
            return "PRESELECTION"
        if re.search(r"\b(?:proc[ée]dure\s+n[ée]goci[ée]e|march[ée]\s+n[ée]goci[ée])\b", blob):
            return "NEGOCIE"
        if re.search(r"\b(?:appel\s+d['’]offres\s+ouvert|aoo)\b", blob):
            return "AOO"

    if primary and primary not in ("-", "ao", "a.o", "aoo"):
        return "AOO" if "ouvert" in primary else "AUTRE"
    return "AOO"


def _strip_negated_clauses(text: str, neg_patterns: Tuple[str, ...]) -> str:
    cleaned = text
    for pat in neg_patterns:
        cleaned = re.sub(pat, " ", cleaned, flags=re.IGNORECASE)
    return cleaned


def _detect_cadre(corpus: str) -> Optional[Dict[str, Any]]:
    safe = _strip_negated_clauses(
        corpus,
        (
            r"\bne\s+s['’]agit\s+pas\s+d['’]un\s+march[ée][\s\-]+cadre\b",
            r"\bnon\s+march[ée][\s\-]+cadre\b",
            r"\bhors\s+march[ée][\s\-]+cadre\b",
        ),
    )
    patterns = (
        r"\bmarch[ée]s?[\s\-]+cadres?\b",
        r"\b(?:montant|quantit[ée]s?)\s+minimum\b.{0,80}\b(?:montant|quantit[ée]s?)\s+maximum\b",
        r"\bminimum\s+et\s+(?:un\s+)?maximum\b.{0,80}\b(?:article\s*5|reconduction|ann[ée]e)\b",
    )
    for pat in patterns:
        m = re.search(pat, safe, re.IGNORECASE)
        if m:
            details: Dict[str, Any] = {}
            win = safe[max(0, m.start() - 120) : min(len(safe), m.end() + 260)]
            m_min = re.search(r"minimum\s*(?:de\s*|[:\-]\s*)?(\d[\d\s.,]{1,20})\s*(?:dh|dhs|mad)", win, re.IGNORECASE)
            m_max = re.search(r"maximum\s*(?:de\s*|[:\-]\s*)?(\d[\d\s.,]{1,20})\s*(?:dh|dhs|mad)", win, re.IGNORECASE)
            if m_min:
                details["min_raw"] = _norm_spaces(m_min.group(1))
            if m_max:
                details["max_raw"] = _norm_spaces(m_max.group(1))
            return {"evidence": _snippet(safe, m.start(), m.end()), "details": details}
    return None


def _detect_reconductible(corpus: str) -> Optional[Dict[str, Any]]:
    safe = _strip_negated_clauses(
        corpus,
        (
            r"\bnon[\s\-]+reconductible\b",
            r"\bn['’]est\s+pas\s+reconductible\b",
            r"\bsans\s+(?:tacite\s+)?reconduction\b",
            r"\bnon\s+renouvelable\b",
        ),
    )
    patterns = (
        r"\bmarch[ée]s?\s+reconductibles?\b",
        r"\b(?:tacite|expresse)\s+reconduction\b",
        r"\breconduction\s+(?:annuelle|tacite|expresse|du\s+march[ée]|possible)\b",
        r"\brenouvelable\s+par\s+tacite\s+reconduction\b",
        r"\barticle\s*6\b.{0,60}\breconductible\b",
    )
    for pat in patterns:
        m = re.search(pat, safe, re.IGNORECASE)
        if m:
            details: Dict[str, Any] = {}
            win = safe[max(0, m.start() - 80) : min(len(safe), m.end() + 220)]
            m_dur = re.search(
                r"(?:dur[ée]e(?:\s+(?:totale|globale|maximale))?(?:\s+de)?|pendant|dans\s+la\s+limite\s+de)\s*[:\-]?\s*(\d+\s*(?:ans?|ann[ée]es?|mois))",
                win,
                re.IGNORECASE,
            )
            if m_dur:
                details["duration_hint"] = _norm_spaces(m_dur.group(1))
            return {"evidence": _snippet(safe, m.start(), m.end()), "details": details}
    return None


def _detect_tranches_conditionnelles(corpus: str) -> Optional[Dict[str, Any]]:
    safe = _strip_negated_clauses(
        corpus,
        (
            r"\bsans\s+tranches?\s+conditionnelles?\b",
            r"\bn['’]est\s+pas\s+[àa]\s+tranches?\b",
        ),
    )
    patterns = (
        r"\bmarch[ée]s?\s+[àa]\s+tranches?\s+conditionnelles?\b",
        r"\btranches?\s+conditionnelles?\b",
        r"\btranche\s+ferme\b.{0,120}\b(?:tranche|conditionnelle|affermissement|ordre\s+de\s+service)\b",
    )
    for pat in patterns:
        m = re.search(pat, safe, re.IGNORECASE)
        if m:
            cond_matches = re.findall(r"\btranche\s+conditionnelle\s*(?:n[°o]?\s*)?(\d+)\b", safe, re.IGNORECASE)
            details: Dict[str, Any] = {}
            if cond_matches:
                details["tranches_cond_count"] = len(set(cond_matches))
            return {"evidence": _snippet(safe, m.start(), m.end()), "details": details}
    return None


def _detect_conception_realisation(corpus: str, procedure_type: str) -> Optional[Dict[str, Any]]:
    safe = _strip_negated_clauses(
        corpus,
        (
            r"\bne\s+constitue\s+pas\s+un\s+march[ée]\s+de\s+conception[\s\-]+r[ée]alisation\b",
        ),
    )
    # 1. Explicit legal / hyphenated naming
    m_explicit = re.search(
        r"\bmarch[ée]s?\s+(?:de\s+)?conception[\s\-]+r[ée]alisation\b|\bconception-r[ée]alisation\b",
        safe,
        re.IGNORECASE,
    )
    if m_explicit:
        return {"evidence": _snippet(safe, m_explicit.start(), m_explicit.end()), "details": {}}

    # 2. Unhyphenated "conception et réalisation" requires Art. 10 / Concours / Ouvrage context and NOT plain web/IT dev
    m_pair = re.search(r"\bconception\s+et\s+(?:de\s+)?r[ée]alisation\b", safe, re.IGNORECASE)
    if m_pair:
        win = safe[max(0, m_pair.start() - 120) : min(len(safe), m_pair.end() + 180)]
        has_art10_ctx = procedure_type == "CONCOURS" or bool(_ART10_CONTEXT_RE.search(win))
        is_plain_it = bool(_IT_NON_ART10_RE.search(win))
        if has_art10_ctx and not is_plain_it:
            return {"evidence": _snippet(safe, m_pair.start(), m_pair.end()), "details": {}}

    return None


def _detect_offre_spontanee(corpus: str) -> Optional[Dict[str, Any]]:
    safe = _strip_negated_clauses(
        corpus,
        (
            r"\bhors\s+offre\s+spontan[ée]e\b",
            r"\bn['’]est\s+pas\s+une?\s+offre\s+spontan[ée]e\b",
        ),
    )
    patterns = (
        r"\boffres?\s+spontan[ée]es?\b",
        r"\bporteur\s+(?:de\s+l['’]id[ée]e|du\s+projet)\b.{0,80}\b(?:r[ée]mun[ée]r|pr[ée]f[ée]rence|appel\s+d['’]offres)\b",
        r"\barticles?\s*(?:13|92|93|94|95)\b.{0,80}\boffre\s+spontan[ée]e\b",
    )
    for pat in patterns:
        m = re.search(pat, safe, re.IGNORECASE)
        if m:
            return {"evidence": _snippet(safe, m.start(), m.end()), "details": {}}
    return None


def _detect_allotissement(
    lots: Optional[List[Dict[str, Any]]],
    title: str,
    html_text: str,
    dce_text: str,
    has_dce: bool,
) -> Tuple[Optional[bool], int, Optional[str]]:
    lots_list = list(lots or [])
    if len(lots_list) > 1:
        return True, len(lots_list), f"{len(lots_list)} lots extraits"

    blob = _norm_spaces(f"{title}\n{html_text}\n{dce_text[:12000]}")
    if re.search(r"\b(?:lot\s+unique|march[ée]\s+unique|sans\s+allotissement|non\s+alloti)\b", blob, re.IGNORECASE):
        return False, max(len(lots_list), 1), "Lot unique"

    m_n_lots = re.search(
        r"\b(?:en|compos[ée]\s+de|divis[ée]\s+en|r[ée]parti\s+en|alloti\s+en)\s+(\d{1,2})\s+lots?\b",
        blob,
        re.IGNORECASE,
    )
    if m_n_lots:
        n = int(m_n_lots.group(1))
        if n >= 2:
            return True, max(n, len(lots_list)), f"Alloti en {n} lots"

    if re.search(r"\bmarch[ée]s?\s+allotis?\b", blob, re.IGNORECASE):
        return True, max(len(lots_list), 2), "Marché alloti"

    lot_nums = {
        int(m.group(1))
        for m in re.finditer(r"\blot\s*(?:n[°o]?\s*)?(\d{1,2})\s*[:\-–]", blob, re.IGNORECASE)
        if 1 <= int(m.group(1)) <= 50
    }
    if len(lot_nums) > 1:
        return True, max(len(lot_nums), len(lots_list)), f"{len(lot_nums)} lots identifiés"

    if len(lots_list) == 1:
        return False, 1, "1 lot extrait"
    if has_dce:
        return False, 1, "Lot unique (vérifié DCE)"
    return None, 0, None


def classify_ao_contract(
    *,
    title: str = "",
    procedure_raw: Optional[str] = None,
    mode_passation_raw: Optional[str] = None,
    procedure_type_hint: Optional[str] = None,
    lots: Optional[List[Dict[str, Any]]] = None,
    html_text: str = "",
    dce_text: str = "",
    dce_sources: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Classifies an AO across all 4 Decree 2-22-431 dimensions.

    Returns a dictionary ready to persist onto `AoDetail` and serialize to UI:
    `procedure_type`, `procedure_label`, `mode_passation_raw`, `contract_form`,
    `is_alloti`, `lots_count`, `is_offre_spontanee`, `ao_type_tags`, `ao_type_meta`.
    """
    clean_dce = (dce_text or "").strip()
    has_dce = len(clean_dce) >= 25
    clean_html = (html_text or "").strip()

    proc_type = normalize_procedure_type(
        raw_procedure=procedure_raw or procedure_type_hint,
        raw_mode=mode_passation_raw,
        title=title,
        dce_text=clean_dce,
    )

    lot_titles = " ".join(str(l.get("title") or "") for l in (lots or []))
    # Priority order for evidence attribution: DCE text first, then title/lots, then portal HTML summary.
    sources_ordered: List[Tuple[str, str]] = []
    if has_dce:
        sources_ordered.append(("dce_text", clean_dce))
    if title or lot_titles:
        sources_ordered.append(("title", f"{title}\n{lot_titles}".strip()))
    if procedure_raw or mode_passation_raw or clean_html:
        sources_ordered.append(
            ("portal_html", f"{procedure_raw or ''}\n{mode_passation_raw or ''}\n{clean_html}".strip())
        )

    def _run_first(detector) -> Optional[Tuple[str, Dict[str, Any]]]:
        for src_name, txt in sources_ordered:
            res = detector(txt)
            if res is not None:
                return src_name, res
        return None

    cadre_hit = _run_first(_detect_cadre)
    recond_hit = _run_first(_detect_reconductible)
    tranches_hit = _run_first(_detect_tranches_conditionnelles)
    concep_hit = None
    for src_name, txt in sources_ordered:
        res = _detect_conception_realisation(txt, proc_type)
        if res is not None:
            concep_hit = (src_name, res)
            break
    spont_hit = _run_first(_detect_offre_spontanee)

    # Determine primary contract_form with explicit priority (special legal mechanisms first)
    contract_form = "ordinaire" if has_dce else "non_determine"
    primary_source = "dce_verified" if has_dce else "unverified"
    primary_evidence = None
    details: Dict[str, Any] = {}

    candidates = [
        ("tranches_conditionnelles", tranches_hit),
        ("cadre", cadre_hit),
        ("reconductible", recond_hit),
        ("conception_realisation", concep_hit),
    ]
    matched_forms = [(name, hit) for name, hit in candidates if hit is not None]
    if matched_forms:
        contract_form, (src_name, hit_data) = matched_forms[0]
        primary_source = "dce_verified" if src_name == "dce_text" else (
            "portal_confirmed" if src_name == "portal_html" else "title_inferred"
        )
        primary_evidence = hit_data.get("evidence")
        details.update(hit_data.get("details") or {})
        if len(matched_forms) > 1:
            details["secondary_forms"] = [name for name, _ in matched_forms[1:]]

    is_alloti, lots_count, lot_evidence = _detect_allotissement(
        lots=lots,
        title=title,
        html_text=clean_html,
        dce_text=clean_dce,
        has_dce=has_dce,
    )

    is_offre_spontanee = spont_hit is not None
    if spont_hit is not None:
        details["offre_spontanee_evidence"] = spont_hit[1].get("evidence")

    tags: List[str] = []
    if contract_form == "cadre" or cadre_hit is not None:
        tags.append("marche_cadre")
    if contract_form == "reconductible" or recond_hit is not None:
        tags.append("marche_reconductible")
    if contract_form == "tranches_conditionnelles" or tranches_hit is not None:
        tags.append("tranches_conditionnelles")
    if contract_form == "conception_realisation" or concep_hit is not None:
        tags.append("conception_realisation")
    if is_alloti is True:
        tags.append("alloti")
    elif is_alloti is False:
        tags.append("lot_unique")
    if proc_type == "DIALOGUE_COMPETITIF":
        tags.append("dialogue_competitif")
    if is_offre_spontanee:
        tags.append("offre_spontanee")
    if contract_form == "ordinaire":
        tags.append("ordinaire")
    elif contract_form == "non_determine":
        tags.append("non_determine")

    # Preserve canonical display label for UI
    if contract_form == "non_determine":
        form_display = "Ordinaire (présumé — DCE non lu)"
        form_short = "À vérifier (DCE)"
    else:
        form_display = CONTRACT_FORM_LABELS.get(contract_form, contract_form)
        form_short = form_display

    meta: Dict[str, Any] = {
        "confidence": primary_source,
        "dce_verified": has_dce,
        "form_display": form_display,
        "form_short": form_short,
        "procedure_display": PROCEDURE_LABELS.get(proc_type, proc_type),
        "evidence": primary_evidence or lot_evidence,
        "details": details,
        "dce_files": list(dce_sources or [])[:12],
    }

    return {
        "procedure_type": proc_type,
        "procedure_label": _norm_spaces(procedure_raw) or None,
        "mode_passation_raw": _norm_spaces(mode_passation_raw) or None,
        "contract_form": contract_form,
        "is_alloti": is_alloti,
        "lots_count": lots_count,
        "is_offre_spontanee": is_offre_spontanee,
        "ao_type_tags": tags,
        "ao_type_meta": meta,
    }
