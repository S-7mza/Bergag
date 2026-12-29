"""Date-stamped Moroccan public procurement legal rules for Analysis Engine v3.0.

Enforces:
- Décret n° 2-22-431, Art. 91 (BDC ≤ 500,000 MAD TTC/yr per ordonnateur, same nature, Annexe 4)
- Arrêté n° 1692-23, Arts. 43–45 (electronic BDC rules: portal quote, e-signature, 24h confirmation)
- Sector-specific regulatory check triggers (e.g., Law 84-12 / AMMPS for medical devices) as
  verification items — never blind automatic rejections.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional

DEFAULT_LEGAL_VERIFICATION_DATE = "2026-12-20"
ART91_CEILING_TTC = 500000.0

_ABROGATED_DECREE_RE = re.compile(r"\b2[\-\s\.]+12[\-\s\.]+349\b")
_STUDIES_CATEGORY_RE = re.compile(
    r"\b([eé]tudes?|ma[iî]trise\s+d['’]œuvre|assistance\s+[àa]\s+ma[iî]trise|"
    r"conseil|audit\s+(?:technique|financier|organisationnel)|sch[eé]ma\s+directeur|"
    r"mission\s+d['’][eé]tude|ami\b|manifestation\s+d['’]int[eé]r[eê]t)\b",
    re.IGNORECASE,
)
_WORKS_CATEGORY_RE = re.compile(r"\b(travaux|btp|g[eé]nie\s+civil|voirie|assainissement)\b", re.IGNORECASE)
_DONOR_AFD_RE = re.compile(r"\b(afd|agence\s+fran[cç]aise\s+de\s+d[eé]veloppement|directives\s+.*afd)\b", re.IGNORECASE)
_AMI_RE = re.compile(r"\b(appel\s+[àa]\s+manifestation(?:s)?\s+d['’]int[eé]r[eê]t|\bami\b)\b", re.IGNORECASE)


def simulate_art44_reference_price(
    emo_ttc: Optional[float],
    *,
    contract_category: str = "SERVICES_NON_STUDY",
    competitor_mean_low_ratio: float = 0.85,
    competitor_mean_high_ratio: float = 1.00,
) -> Optional[Dict[str, Any]]:
    """Deterministic Décret n° 2-22-431 Art. 44 Prix de Référence simulator: P = (EMO + M) / 2.

    Admissible offers lie within [-20%, +20%] (WORKS) or [-25%, +20%] (SUPPLIES/SERVICES_NON_STUDY).
    For STUDIES, Art. 44 automatic reference-price attribution does not apply (Art. 144 technico-financial).
    """
    if emo_ttc is None or float(emo_ttc) <= 0:
        return None
    cat = str(contract_category or "SERVICES_NON_STUDY").strip().upper()
    if cat == "STUDIES":
        return {
            "applicable": False,
            "reason": "NOT_APPLICABLE_STUDY_ROUTE",
            "formula": "Évaluation technico-financière (Art. 144) — Prix de Référence Art. 44 non applicable.",
        }
    from src.engine.pricing_math import q2, to_dec

    emo_d = q2(to_dec(emo_ttc))
    low_pct = Decimal("-20") if cat == "WORKS" else Decimal("-25")
    hi_pct = Decimal("20")
    legal_low_d = q2(emo_d * (Decimal("1") + low_pct / Decimal("100")))
    legal_hi_d = q2(emo_d * (Decimal("1") + hi_pct / Decimal("100")))

    m_low_r = max(Decimal("1") + low_pct / Decimal("100"), min(Decimal("1.20"), to_dec(competitor_mean_low_ratio)))
    m_hi_r = max(m_low_r, min(Decimal("1.20"), to_dec(competitor_mean_high_ratio)))
    m_low_d = q2(emo_d * m_low_r)
    m_hi_d = q2(emo_d * m_hi_r)
    p_low_d = q2((emo_d + m_low_d) / Decimal("2"))
    p_hi_d = q2((emo_d + m_hi_d) / Decimal("2"))

    return {
        "applicable": True,
        "contract_category": cat,
        "emo_ttc": float(emo_d),
        "legal_low_ttc": float(legal_low_d),
        "legal_ceiling_ttc": float(legal_hi_d),
        "assumed_competitor_mean_low_ttc": float(m_low_d),
        "assumed_competitor_mean_high_ttc": float(m_hi_d),
        "reference_price_low_ttc": float(p_low_d),
        "reference_price_high_ttc": float(p_hi_d),
        "formula": "P = (EMO + Moyenne des offres recevables) / 2 — offre gagnante = la plus proche par défaut de P (Art. 44).",
    }


def resolve_procurement_rule(
    *,
    buyer_type: str = "UNKNOWN",
    legal_regime: str = "UNKNOWN",
    procedure_type: str = "UNKNOWN",
    contract_category: str = "UNKNOWN",
    consultation_stage: str = "BID_SUBMISSION",
    publication_date: Optional[date | str] = None,
    funding_source: str = "UNKNOWN",
    dce_text: str = "",
    title: str = "",
    visite_date: Optional[date | str] = None,
    deadline_date: Optional[date | str] = None,
) -> Dict[str, Any]:
    """Deterministic effective-date legal rule applicability resolver (Blueprint v3 B-4).

    Explains explicitly which rules APPLY, which are SKIPPED, and WHY — never applies
    a single hardcoded corridor blindly across Works, Supplies, Services, Studies, SDLs,
    or Donor/AMI tenders. Draft BO reforms (e.g., ±15% / moins-disante project) stay INACTIVE
    until promulgated with an effective date.
    """
    corpus = f"{title or ''}\n{dce_text or ''}"
    bt = str(buyer_type or "UNKNOWN").strip().upper()
    reg = str(legal_regime or "UNKNOWN").strip().upper()
    proc = str(procedure_type or "UNKNOWN").strip().upper()
    cat = str(contract_category or "UNKNOWN").strip().upper()
    stage = str(consultation_stage or "BID_SUBMISSION").strip().upper()
    fund = str(funding_source or "UNKNOWN").strip().upper()

    # Auto-detect clear documentary signals ONLY when caller left field UNKNOWN
    if fund == "UNKNOWN" and _DONOR_AFD_RE.search(corpus):
        fund = "AFD"
    if reg == "UNKNOWN":
        if fund == "AFD":
            reg = "DONOR_AFD"
        elif re.search(r"r[èe]glement\s+des\s+march[ée]s\s+de\s+(?:la\s+soci[ée]t[ée]\s+)?(?!.*2[\-\s]22[\-\s]431)", corpus, re.IGNORECASE):
            reg = "INTERNAL_SDL"
            if bt == "UNKNOWN":
                bt = "SDL"
        elif re.search(r"2[\-\s\.]?22[\-\s\.]?431", corpus):
            reg = "DECREE_2_22_431"
    if proc == "UNKNOWN":
        if _AMI_RE.search(corpus):
            proc = "AMI"
        elif re.search(r"appel\s+d['’]offres\s+ouvert\s+international|\baooi\b", corpus, re.IGNORECASE):
            proc = "AOOI"
        elif re.search(r"appel\s+d['’]offres\s+ouvert|\baoo\b|\baoon\b", corpus, re.IGNORECASE):
            proc = "AOO"
    if proc == "AMI" and stage == "BID_SUBMISSION":
        stage = "SCREENING_AMI"
    if cat == "UNKNOWN":
        if _WORKS_CATEGORY_RE.search(title or ""):
            cat = "WORKS"
        elif _STUDIES_CATEGORY_RE.search(title or ""):
            cat = "STUDIES"
        elif title:
            cat = "SERVICES_NON_STUDY"

    applied: List[Dict[str, str]] = []
    skipped: List[Dict[str, str]] = []
    anomalies: List[Dict[str, str]] = []
    unknowns: List[str] = []

    # 1. Abrogated decree check (always runs on Moroccan text)
    if _ABROGATED_DECREE_RE.search(corpus):
        anomalies.append({
            "code": "ABROGATED_DECREE_CITATION",
            "severity": "S1",
            "detail": "Le DCE cite le décret n° 2-12-349 (abrogé par le décret n° 2-22-431) — à clarifier auprès du maître d'ouvrage.",
        })

    # 2. Pricing applicability
    if proc == "AMI" or stage == "SCREENING_AMI":
        pricing_applicability = "NOT_APPLICABLE"
        skipped.append({
            "rule_id": "MA_STATE_ART44_TOTAL_THRESHOLDS",
            "reason": "Stade AMI / présélection : aucune offre financière déposée à ce stade.",
        })
    else:
        pricing_applicability = "APPLICABLE"

    # 3. Art. 44 total-offer thresholds (effective Decree 2-22-431, NOT draft ±15% reform)
    low_pct: Optional[Decimal] = None
    high_pct: Optional[Decimal] = None
    thresholds_status = "UNKNOWN"
    award_mode_rule = "UNKNOWN"
    if pricing_applicability == "NOT_APPLICABLE":
        thresholds_status = "NOT_APPLICABLE"
        award_mode_rule = "NOT_APPLICABLE"
    elif reg == "DECREE_2_22_431":
        if cat == "WORKS":
            low_pct, high_pct = Decimal("-20"), Decimal("20")
            thresholds_status = "APPLICABLE_DECREE_2_22_431"
            award_mode_rule = "DERIVED_FROM_RULE_MIEUX_DISANTE"
            applied.append({
                "rule_id": "MA_STATE_ART44_WORKS",
                "reason": "Travaux sous Décret 2-22-431 : anormalement basse < -20%, excessive > +20% (prix de référence).",
            })
        elif cat in ("SUPPLIES", "SERVICES_NON_STUDY"):
            low_pct, high_pct = Decimal("-25"), Decimal("20")
            thresholds_status = "APPLICABLE_DECREE_2_22_431"
            award_mode_rule = "DERIVED_FROM_RULE_MIEUX_DISANTE"
            applied.append({
                "rule_id": "MA_STATE_ART44_SUPPLIES_SERVICES",
                "reason": "Fournitures / services (hors études) sous Décret 2-22-431 : < -25% / > +20% (prix de référence).",
            })
        elif cat == "STUDIES":
            thresholds_status = "NOT_APPLICABLE_STUDY_ROUTE"
            award_mode_rule = "DERIVED_FROM_RULE_TECHNO_FINANCIAL"
            skipped.append({
                "rule_id": "MA_STATE_ART44_TOTAL_THRESHOLDS",
                "reason": "Prestation d'études : évaluation technico-financière (Art. 144) — seuils Art. 44B non applicables.",
            })
        else:
            unknowns.append("Catégorie de marché (travaux / fournitures / services / études) non résolue pour Art. 44.")
    elif reg == "INTERNAL_SDL":
        thresholds_status = "SDL_INTERNAL_RULE_REQUIRED"
        skipped.append({
            "rule_id": "MA_STATE_ART44_TOTAL_THRESHOLDS",
            "reason": "Acheteur SDL soumis à son règlement interne — vérifier le RC avant d'appliquer -25%/-20% ou +20%.",
        })
        unknowns.append("Règlement interne SDL : confirmer seuils d'offre anormalement basse/excessive et mode d'attribution dans le RC.")
    elif reg == "DONOR_AFD" or fund == "AFD":
        thresholds_status = "DONOR_FRAMEWORK_REQUIRED"
        skipped.append({
            "rule_id": "MA_STATE_ART44_TOTAL_THRESHOLDS",
            "reason": "Marché financé par l'AFD : directives bailleur applicables (ne pas appliquer automatiquement Art. 44).",
        })
    else:
        unknowns.append("Régime juridique non résolu — seuils Art. 44 et mode d'attribution non appliqués par défaut.")

    # 4. Site-visit rules: Art. 26 (attendance) vs Art. 23(I)(1)(i) (5-day schedule)
    site_visit_rule: Dict[str, Any] = {
        "attendance_mandatory_by_law": False if (reg == "DECREE_2_22_431" and proc in ("AOO", "AOON", "AOOI")) else None,
        "absence_eliminatory": False if (reg == "DECREE_2_22_431" and proc in ("AOO", "AOON", "AOOI")) else None,
        "min_days_before_opening": 5 if (reg == "DECREE_2_22_431" and proc in ("AOO", "AOON", "AOOI")) else None,
        "schedule_anomaly": None,
        "source_article": "Décret 2-22-431 Arts. 23(I)(1)(i) & 26" if reg == "DECREE_2_22_431" else None,
    }
    if reg == "DECREE_2_22_431" and proc in ("AOO", "AOON", "AOOI"):
        applied.append({
            "rule_id": "MA_STATE_ART26_SITE_VISIT",
            "reason": "Absence à la visite des lieux non éliminatoire à elle seule sur appel d'offres ouvert de l'État.",
        })
        if visite_date and deadline_date:
            try:
                vd = visite_date if isinstance(visite_date, date) else date.fromisoformat(str(visite_date)[:10])
                dd = deadline_date if isinstance(deadline_date, date) else date.fromisoformat(str(deadline_date)[:10])
                gap_days = (dd - vd).days
                if gap_days < 5:
                    site_visit_rule["schedule_anomaly"] = (
                        f"Visite ({vd.isoformat()}) prévue à {gap_days} jour(s) de l'ouverture ({dd.isoformat()}) "
                        "— inférieur au délai de 5 jours de l'Art. 23(I)(1)(i) (vérifier date ou irrégularité)."
                    )
                    anomalies.append({
                        "code": "ART23_SITE_VISIT_SCHEDULE",
                        "severity": "S1",
                        "detail": site_visit_rule["schedule_anomaly"],
                    })
            except Exception:
                pass
    elif reg == "INTERNAL_SDL":
        unknowns.append("Visite des lieux SDL : vérifier dans le règlement interne / RC si la présence est éliminatoire.")

    # 5. Art. 24 provisional guarantee cap (State only — flag > 2%, do NOT force on SDL)
    caution_cap_pct = Decimal("2.0") if reg == "DECREE_2_22_431" else None
    if caution_cap_pct is not None:
        applied.append({
            "rule_id": "MA_STATE_ART24_CAUTION_CAP",
            "reason": "Plafond indicatif du cautionnement provisoire : 2% de l'estimation (État).",
        })

    # 6. Draft reform explicitly kept inactive (effective-date control)
    skipped.append({
        "rule_id": "MA_DRAFT_REFORM_PM15",
        "reason": "Projet de réforme (±15% / moins-disante) non promulgué au BO : INACTIF en production.",
    })

    return {
        "ruleset_version": "2026-12-28",
        "buyer_type": bt,
        "legal_regime": reg,
        "procedure_type": proc,
        "contract_category": cat,
        "consultation_stage": stage,
        "funding_source": fund,
        "publication_date": str(publication_date)[:10] if publication_date else None,
        "pricing_applicability": pricing_applicability,
        "thresholds_status": thresholds_status,
        "abnormally_low_pct": float(low_pct) if low_pct is not None else None,
        "excessive_high_pct": float(high_pct) if high_pct is not None else None,
        "award_mode_rule": award_mode_rule,
        "caution_cap_pct": float(caution_cap_pct) if caution_cap_pct is not None else None,
        "site_visit_rule": site_visit_rule,
        "applied_rules": applied,
        "skipped_rules": skipped,
        "legal_anomalies": anomalies,
        "blocking_unknowns": unknowns,
    }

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
