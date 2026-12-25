"""Date-stamped Moroccan public procurement legal rules for Analysis Engine v3.0.

Enforces:
- Décret n° 2-22-431, Art. 91 (BDC ≤ 500,000 MAD TTC/yr per ordonnateur, same nature, Annexe 4)
- Arrêté n° 1692-23, Arts. 43–45 (electronic BDC rules: portal quote, e-signature, 24h confirmation)
- Sector-specific regulatory check triggers (e.g., Law 84-12 / AMMPS for medical devices) as
  verification items — never blind automatic rejections.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

DEFAULT_LEGAL_VERIFICATION_DATE = "2026-12-20"
ART91_CEILING_TTC = 500000.0

_MEDICAL_DEVICE_RE = re.compile(
    r"(st[eé]rile|seringue|aiguille|cath[eé]ter|edta|pr[eé]l[eè]vement|bowie[\s-]?dick|"
    r"champs?\s+st[eé]rile|chirurgical|masque\s+chirurgical|housse\s+mortuaire|"
    r"dispositif\s+m[eé]dical|consommable\s+m[eé]dical|autoclavable|aspiration\s+silicone)",
    re.IGNORECASE,
)

_SECTOR_CHECK_PATTERNS = (
    (
        re.compile(r"\b(btp|g[eé]nie\s+civil|voirie|travaux\s+de\s+construction|r[eé]habilitation\s+de\s+b[aâ]timent|ma[cç]onnerie|rev[eê]tement)\b", re.IGNORECASE),
        "BTP_CLASSIFICATION",
        "Qualification & classification BTP (5 ans / vérif. biennale)",
        "Vérifier l'activité, la catégorie, la classe et le maintien biennal des critères d'encadrement et masse salariale.",
    ),
    (
        re.compile(r"\b(passi|pentest|test\s+d['’]intrusion|audit\s+de\s+s[eé]curit[eé]\s+des?\s+si|syst[eè]me\s+d['’]information\s+sensible)\b", re.IGNORECASE),
        "IT_PASSI_DGSSI",
        "Qualification PASSI — DGSSI (max 3 ans + auditeur)",
        "Vérifier si le SI entre dans le périmètre réglementé DGSSI ; contrôler à la fois le prestataire et l'auditeur nommé.",
    ),
    (
        re.compile(r"\b(onssa|denr[eé]es?\s+alimentaires?|restauration\s+collective|traiteur|repas|cantines?)\b", re.IGNORECASE),
        "FOOD_ONSSA",
        "ONSSA & Arrêté conjoint n° 983-13",
        "Vérifier l'agrément sanitaire de l'établissement exact, la surveillance médicale semestrielle (6 mois) des manipulateurs et le type de véhicule.",
    ),
    (
        re.compile(r"\b(gardiennage|surveillance\s+priv[eé]e|agent\s+de\s+s[eé]curit[eé])\b", re.IGNORECASE),
        "GARDIENNAGE",
        "Autorisation Wali & cartes professionnelles",
        "Vérifier l'autorisation de la société (Wali, modifications sous 7j) et séparément les cartes/déclarations des agents déployés.",
    ),
    (
        re.compile(r"\b(d[eé]chets?\s+(?:dangereux|m[eé]dicaux|pharmaceutiques|hospitaliers|biom[eé]dicaux)|dasri)\b", re.IGNORECASE),
        "WASTE_LAW_28_00",
        "Loi n° 28-00 (collecte & transport, max 5 ans)",
        "Vérifier l'autorisation spécifique par catégorie de déchets (distincte des installations de traitement), la RC et les bordereaux de suivi.",
    ),
    (
        re.compile(r"\b(transport\s+routier\s+de\s+marchandises|transport\s+scolaire|transport\s+du\s+personnel|fret\s+routier)\b", re.IGNORECASE),
        "TRANSPORT_ORDER_664_03",
        "Arrêté n° 664-03 Art. 11 (carte véhicule & visite technique)",
        "Vérifier la carte d'autorisation, la visite technique et l'assurance pour chaque véhicule déployé.",
    ),
    (
        re.compile(r"\b(bureau\s+d['’][eé]tudes\s+techniques|\bbet\b|ma[iî]trise\s+d['’][ooe]uvre\s+technique)\b", re.IGNORECASE),
        "BET_AGREMENT",
        "Agrément BET (3 ans — exclut architectes/IGT)",
        "Vérifier les domaines d'agrément couverts et la notification des changements ; le réexamen annuel reste facultatif.",
    ),
    (
        re.compile(r"\b(laboratoire\s+btp|essais?\s+g[eé]otechniques?|iso[\s/]*iec\s*17025|iso\s*15189|iso[\s/]*iec\s*17020|semac)\b", re.IGNORECASE),
        "LAB_SEMAC",
        "Qualification labo BTP / Accréditation SEMAC",
        "Distinguer la qualification labo BTP de l'accréditation SEMAC et vérifier la portée exacte des essais/analyses demandés.",
    ),
)

_ELECTRONIC_PORTAL_RE = re.compile(
    r"(voie\s+[eé]lectronique|portail\s+des\s+march[eé]s|signature\s+[eé]lectronique|"
    r"marchespublics\.gov\.ma|d[eé]p[oô]t\s+[eé]lectronique|devis\s+g[eé]n[eé]r[eé])",
    re.IGNORECASE,
)

_PHYSICAL_SUBMISSION_RE = re.compile(
    r"(d[eé]p[oô]t\s+physique|sous\s+pli|enveloppe\s+ferm[eé]e|bureau\s+d'ordre|remise\s+en\s+main)",
    re.IGNORECASE,
)


def evaluate_moroccan_legal_compliance(
    *,
    source_type: str,
    title: str,
    line_texts: List[str],
    dce_text: str,
    art91_info: Optional[Dict[str, Any]] = None,
    legal_verification_date: str = DEFAULT_LEGAL_VERIFICATION_DATE,
) -> Dict[str, Any]:
    """Produce deterministic `procurement_compliance` findings with explicit unknowns."""
    st = (source_type or "bdc").lower()
    is_bdc = st != "ao"
    corpus = " ".join([title or "", *(line_texts or []), (dce_text or "")[:12000]])

    # Submission route detection
    has_elec = bool(_ELECTRONIC_PORTAL_RE.search(corpus))
    has_phys = bool(_PHYSICAL_SUBMISSION_RE.search(corpus))
    if has_elec and not has_phys:
        submission_route = "ELECTRONIC"
    elif has_phys and not has_elec:
        submission_route = "PHYSICAL"
    elif has_elec and has_phys:
        submission_route = "MIXED_CHECK_NOTICE"
    else:
        submission_route = "UNKNOWN"

    legal_framework: List[str] = [
        "Décret n° 2-22-431 relatif aux marchés publics (texte publié)",
    ]
    legal_sources: List[Dict[str, Any]] = [
        {
            "source_id": "LEG-DECRET-2-22-431",
            "source_name": "Décret n° 2-22-431 relatif aux marchés publics",
            "source_type": "OFFICIAL_LEGISLATION",
            "organization": "Trésorerie Générale du Royaume (TGR)",
            "url": "https://www.tgr.gov.ma",
            "consultation_date": legal_verification_date,
            "page_or_article": "Article 91 & Annexe 4" if is_bdc else "Procédures d'appel d'offres",
            "authority_level": "PRIMARY",
        }
    ]

    legal_unknowns: List[str] = []
    legal_blockers: List[str] = []
    integrity_risks: List[str] = []
    electronic_confirmation_required: Optional[bool] = None

    if is_bdc:
        legal_framework.append("Article 91 (BDC ≤ 500 000 MAD TTC/an, même nature, par ordonnateur)")
        if submission_route == "ELECTRONIC":
            legal_framework.append("Arrêté n° 1692-23, Articles 43–45 (BDC électronique)")
            electronic_confirmation_required = True
            legal_sources.append({
                "source_id": "LEG-ARRETE-1692-23",
                "source_name": "Arrêté n° 1692-23 (Procédures électroniques)",
                "source_type": "OFFICIAL_LEGISLATION",
                "organization": "TGR / Portail des Marchés Publics",
                "url": "https://www.tgr.gov.ma",
                "consultation_date": legal_verification_date,
                "page_or_article": "Articles 43–45",
                "authority_level": "PRIMARY",
            })
        elif submission_route == "UNKNOWN":
            legal_unknowns.append("Mode de dépôt (électronique vs physique) non confirmé dans les pièces lues.")
        award_method = "Moins-disant (classement par prix TTC, confirmation 24h si électronique)"
    else:
        award_method = "Selon RC (moins-disant / mieux-disant / évaluation technique)"

    art91 = art91_info if isinstance(art91_info, dict) else {}
    consumed_pct = art91.get("consumed_pct")
    remaining = art91.get("remaining_ttc")
    cumulative = art91.get("cumulative_ttc")
    if is_bdc and remaining is None:
        legal_unknowns.append("Solde exact Art. 91 (ordonnateur + même nature) non vérifiable sans cumul exhaustif.")
    elif is_bdc and consumed_pct is not None and float(consumed_pct) >= 85.0:
        integrity_risks.append(f"Seuil Art. 91 fortement consommé ({round(float(consumed_pct), 1)}%) — risque de dépassement.")

    sector_regulatory_checks: List[Dict[str, str]] = []
    if _MEDICAL_DEVICE_RE.search(corpus):
        sector_regulatory_checks.append({
            "sector": "DISPOSITIFS_MEDICAUX",
            "framework": "Loi 84-12 / Décret 2-14-607 / AMMPS",
            "note": "Vérifier l'applicabilité des autorisations d'établissement, enregistrement AMMPS (5 ans) et certificats produit selon la classification exacte (ne pas supposer CE/ISO 13485 obligatoire sans vérification).",
        })
    for pat, sec_key, framework, note in _SECTOR_CHECK_PATTERNS:
        if pat.search(corpus):
            sector_regulatory_checks.append({
                "sector": sec_key,
                "framework": framework,
                "note": note,
            })

    return {
        "applicable_procedure": "BDC_ART_91" if is_bdc else "APPEL_OFFRES",
        "legal_framework": legal_framework,
        "legal_verification_status": "DATE_STAMPED_RULEBOOK",
        "legal_verification_date": legal_verification_date,
        "article_91_applicable": is_bdc,
        "annex_4_eligibility": "CHECK_REQUIRED" if is_bdc else "NOT_APPLICABLE",
        "ceiling_ttc": ART91_CEILING_TTC if is_bdc else None,
        "annual_cumulative_amount": cumulative,
        "cumulative_data_coverage": "PARTIAL_OBSERVED" if cumulative is not None else "UNKNOWN",
        "remaining_ceiling": remaining,
        "same_nature_assessment": "TO_VERIFY_BY_ORDONNATEUR" if is_bdc else "NOT_APPLICABLE",
        "authorising_officer": art91.get("ordonnateur"),
        "publication_compliance": "UNKNOWN",
        "submission_route": submission_route,
        "award_method": award_method,
        "electronic_confirmation_required": electronic_confirmation_required,
        "integrity_risks": integrity_risks,
        "legal_blockers": legal_blockers,
        "legal_unknowns": legal_unknowns,
        "sector_regulatory_checks": sector_regulatory_checks,
        "legal_sources": legal_sources,
    }
