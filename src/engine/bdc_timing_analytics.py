"""BDC Timing & Preparation Optimization Analytics Engine.

Pure SQL + deterministic Python helpers (no LLM calls, zero fabricated metrics).
All timestamps are normalized to `Africa/Casablanca` wall-clock time (handles UTC+1
and Ramadan UTC+0 automatically). Day-of-week and week-of-month rates are ALWAYS
normalized per distinct calendar day so unequal weekday counts never distort rankings.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from html import unescape
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.data_trust import non_test_tender_sql_clause

_CASABLANCA_TZ = ZoneInfo("Africa/Casablanca")

DAY_LABELS_FR = {
    1: "Lun",
    2: "Mar",
    3: "Mer",
    4: "Jeu",
    5: "Ven",
    6: "Sam",
    7: "Dim",
}

DAY_FULL_FR = {
    1: "Lundi",
    2: "Mardi",
    3: "Mercredi",
    4: "Jeudi",
    5: "Vendredi",
    6: "Samedi",
    7: "Dimanche",
}

# Canonical sector exclusion rules for cloned legacy profile slugs
_EXCLUDED_CLONE_SUFFIXES = ("-morocco",)
_EXCLUDED_SLUGS = {"hamza-solutions"}

_DEPOSIT_POS_RE = re.compile(
    r"(?:cautionnement|caution)\s+provisoire|caution\s+bancaire|ch[èe]que\s+certifi[ée]|"
    r"garantie\s+bancaire|caution\s*(?:de|:|d['’]un\s+montant)\s*[1-9]",
    re.IGNORECASE,
)
_DEPOSIT_NEG_RE = re.compile(
    r"(?:pas\s+de|aucune?|sans|non\s+exig[ée]?e?|dispens|exemp).{0,25}(?:caution|garantie)",
    re.IGNORECASE,
)
_DEPOSIT_AMT_RE = re.compile(
    r"([1-9][\d\s.,]{1,14})\s*(?:dh|dhs|mad|dirhams?)\b|(\d+(?:[.,]\d+)?\s*%)",
    re.IGNORECASE,
)
_RETENUE_RE = re.compile(r"retenue\s+de\s+garantie[^.;]{0,95}", re.IGNORECASE)
_SAMPLE_RE = re.compile(r"[ée]chantillon|prototype|maquette", re.IGNORECASE)
_VISIT_RE = re.compile(r"visite\s+des?\s+lieux|attestation\s+de\s+visite", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_SPLIT_RE = re.compile(r"</tr>|</div>\s*<div[^>]*class=[\"'][^\"']*form|Copyright", re.IGNORECASE)


# Fixed statutory Moroccan civil public holidays (MM-DD); variable lunar holidays noted separately in UI.
_MOROCCO_FIXED_HOLIDAYS = {
    (1, 1),    # Nouvel An
    (1, 11),   # Manifeste de l'Indépendance
    (1, 14),   # Yennayer (Nouvel An Amazigh)
    (5, 1),    # Fête du Travail
    (7, 30),   # Fête du Trône
    (8, 14),   # Oued Ed-Dahab
    (8, 20),   # Révolution du Roi et du Peuple
    (8, 21),   # Fête de la Jeunesse
    (11, 6),   # Marche Verte
    (11, 18),  # Fête de l'Indépendance
}

_EMAIL_CHANNEL_RE = re.compile(r"@|\bpar\s+e-?mail\b|\bcourriel\b|\badresse\s+[ée]lectronique\b", re.IGNORECASE)
_PHYSICAL_CHANNEL_RE = re.compile(
    r"bureau\s+d['’]ordre|d[ée]p[ôo]t\s+physique|papier|service\s+des\s+march[ée]s|en\s+main\s+propre|si[èe]ge\s+de",
    re.IGNORECASE,
)

# Real caution enforcement sub-type classifier (precedence: POST_OPENING > PRE_OPENING > CHANNEL_ONLY > AMBIGUOUS_VAGUE).
# Includes OCR/buyer typo tolerance ("apprès"/"appres" seen in real PMP notices e.g. #421539).
_POST_OPENING_RE = re.compile(
    r"concurrent\s+retenu|attributaire|adjudicataire|app?r[èe]s\s+la\s+confirmation|"
    r"app?r[èe]s\s+notification|app?r[èe]s\s+ouverture|en\s+cas\s+d['’]attribution|"
    r"une\s+fois\s+retenu|si\s+(?:votre\s+offre|il)\s+est\s+retenu|app?r[èe]s\s+le\s+choix|"
    r"app?r[èe]s\s+l['’]avis\s+de\s+la\s+commission|"
    r"dans\s+(?:un\s+)?d[ée]lai\s+de\s+\d+\s*(?:h|heures?|j|jours?)\s*app?r[èe]s",
    re.IGNORECASE,
)
_PRE_OPENING_EXPLICIT_TIME_RE = re.compile(
    r"avant\s+(?:l['’]ouverture|la\s+date\s+limite|l['’]heure\s+limite|le\s+d[ée]p[ôo]t\s+des\s+plis|"
    r"la\s+s[ée]ance|1\s*h|une\s+heure|l['’]expiration)|"
    r"au\s+plus\s+tard\s+(?:le\b|la\s+veille|\d+\s*h?\s+avant)",
    re.IGNORECASE,
)
_PRE_OPENING_PENALTY_RE = re.compile(
    r"sous\s+peine\s+(?:de\s+rejet|d['’][ée]limination|d['’][ée]cartement)|"
    r"d[ée]pos[ée]e?\s+(?:obligatoirement\s+)?avant|obligatoirement\s+joint|"
    r"jointe?\s+(?:obligatoirement\s+)?[àa]\s+(?:l['’]offre|la\s+soumission|au\s+pli)",
    re.IGNORECASE,
)

ENFORCEMENT_TYPE_ORDER: Tuple[str, ...] = (
    "PRE_OPENING_HARD_CHANNEL",
    "PRE_OPENING_HARD_TEXT",
    "CHANNEL_ONLY_AMBIGUOUS",
    "AMBIGUOUS_VAGUE",
    "POST_OPENING_SOFT",
)

ENFORCEMENT_TYPE_META: Dict[str, Dict[str, str]] = {
    "PRE_OPENING_HARD_CHANNEL": {
        "label": "Pré-ouverture · Canal imposé",
        "short_label": "Barrière dure (canal)",
        "tone": "danger",
        "action_hint": "Dépôt email/bureau exigé avant clôture : vérifiez immédiatement la banque avant de préparer l'offre.",
    },
    "PRE_OPENING_HARD_TEXT": {
        "label": "Pré-ouverture · Clause stricte",
        "short_label": "Barrière dure (texte)",
        "tone": "danger",
        "action_hint": "Échéance pré-ouverture ou sanction de rejet mentionnée : confirmez le canal exact auprès de l'acheteur.",
    },
    "CHANNEL_ONLY_AMBIGUOUS": {
        "label": "Canal séparé · Échéance floue",
        "short_label": "Canal flou",
        "tone": "warning",
        "action_hint": "Email ou bureau mentionné sans délai clair (avant vs après ouverture). Ouvrez le PDF ou appelez.",
    },
    "AMBIGUOUS_VAGUE": {
        "label": "Clause vague · Vérifier PDF",
        "short_label": "Vague (PDF ?)",
        "tone": "muted",
        "action_hint": "Le portail n'affiche qu'un libellé court (souvent un montant seul). L'exigence réelle peut être dans le PDF.",
    },
    "POST_OPENING_SOFT": {
        "label": "Post-ouverture · Retenu uniquement",
        "short_label": "Post-ouverture (sûr)",
        "tone": "safe",
        "action_hint": "Demandée au concurrent retenu après ouverture : aucun blocage bancaire pour déposer le devis.",
    },
}


def classify_caution_enforcement_type(
    text_val: Optional[str],
    delivery_channel: Optional[str] = None,
) -> str:
    """Classify WHEN a BDC provisional caution is actually enforced.

    Fixed precedence verified against real PMP notices:
      1. POST_OPENING_SOFT overrides penalty wording (e.g. #419983 "concurrent retenu ... sous peine de rejet",
         #421539 "24h appres la confirmation") unless an explicit pre-opening deadline is also present.
      2. Explicit pre-opening deadline or penalty clause -> PRE_OPENING_HARD_CHANNEL / PRE_OPENING_HARD_TEXT.
      3. Separate email/physical channel with no clear timing -> CHANNEL_ONLY_AMBIGUOUS.
      4. Everything else (e.g. #428854 "Caution de 1 000 dhs") -> AMBIGUOUS_VAGUE.
    """
    t = (text_val or "").strip()
    if delivery_channel is None:
        delivery_channel, _ = detect_guarantee_channel_and_basis(t)
    has_post = bool(_POST_OPENING_RE.search(t))
    has_pre_explicit = bool(_PRE_OPENING_EXPLICIT_TIME_RE.search(t))
    has_pre_penalty = bool(_PRE_OPENING_PENALTY_RE.search(t))
    has_channel = delivery_channel in ("EMAIL_SEPARATE", "PHYSICAL_OFFICE")

    if has_post and not has_pre_explicit:
        return "POST_OPENING_SOFT"
    if has_pre_explicit or has_pre_penalty:
        return "PRE_OPENING_HARD_CHANNEL" if has_channel else "PRE_OPENING_HARD_TEXT"
    if has_channel:
        return "CHANNEL_ONLY_AMBIGUOUS"
    return "AMBIGUOUS_VAGUE"


def parse_bank_hhmm(raw: Optional[str], default: Tuple[int, int]) -> Tuple[int, int]:
    """Parse 'HH:MM' safely within 06:00..20:00."""
    if not raw:
        return default
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(raw))
    if not m:
        return default
    h, mi = int(m.group(1)), int(m.group(2))
    if 6 <= h <= 20 and 0 <= mi <= 59:
        return h, mi
    return default


def classify_banking_risk(bank_hours: float) -> str:
    """Bergag operational accessibility tier (NOT a statutory SLA)."""
    bh = float(bank_hours or 0.0)
    if bh <= 0.0:
        return "CRITICAL"
    if bh <= 4.0:
        return "HIGH"
    if bh <= 8.0:
        return "ELEVATED"
    return "NORMAL"


def detect_guarantee_channel_and_basis(text_val: Optional[str]) -> Tuple[str, str]:
    """Detect separate delivery channel discrepancy & amount basis inside a BDC guarantee clause."""
    t = (text_val or "").strip()
    if _EMAIL_CHANNEL_RE.search(t):
        channel = "EMAIL_SEPARATE"
    elif _PHYSICAL_CHANNEL_RE.search(t):
        channel = "PHYSICAL_OFFICE"
    else:
        channel = "PORTAL_OR_UNSPECIFIED"

    if re.search(r"\b\d+(?:[.,]\d+)?\s*%", t):
        basis = "PERCENT_OF_ESTIMATE"
    elif _DEPOSIT_AMT_RE.search(t):
        basis = "FIXED_AMOUNT"
    else:
        basis = "UNSPECIFIED"
    return channel, basis


def bank_hours_between(
    pub_dt: Optional[datetime],
    dl_dt: Optional[datetime],
    *,
    open_hhmm: Tuple[int, int] = (8, 30),
    close_hhmm: Tuple[int, int] = (16, 30),
) -> float:
    """Exact Moroccan bank working hours (Mon-Fri, excl. fixed civil holidays, Africa/Casablanca)."""
    if not pub_dt or not dl_dt or dl_dt <= pub_dt:
        return 0.0
    if close_hhmm <= open_hhmm:
        open_hhmm, close_hhmm = (8, 30), (16, 30)
    p = pub_dt.astimezone(_CASABLANCA_TZ)
    d = dl_dt.astimezone(_CASABLANCA_TZ)
    total = 0.0
    cur = p.replace(hour=0, minute=0, second=0, microsecond=0)
    end_day = d.replace(hour=0, minute=0, second=0, microsecond=0)
    while cur <= end_day:
        if cur.weekday() < 5 and (cur.month, cur.day) not in _MOROCCO_FIXED_HOLIDAYS:
            a = max(p, cur.replace(hour=open_hhmm[0], minute=open_hhmm[1]))
            b = min(d, cur.replace(hour=close_hhmm[0], minute=close_hhmm[1]))
            if b > a:
                total += (b - a).total_seconds() / 3600.0
        cur += timedelta(days=1)
    return round(total, 1)


def extract_garanties_text(raw_slice: Optional[str]) -> str:
    """Strip HTML tags from the raw TGR portal 'Garanties exigées' snippet."""
    if not raw_slice:
        return ""
    chunk = _HTML_SPLIT_RE.split(raw_slice, maxsplit=1)[0]
    cleaned = unescape(_HTML_TAG_RE.sub(" ", chunk))
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_bdc_caution_fields(html_or_slice: Optional[str]) -> Dict[str, Optional[str]]:
    """Extract compact precomputed BDC caution columns from raw detail HTML or snippet."""
    if not html_or_slice:
        return {
            "bdc_deposit_status": "none_or_other",
            "bdc_deposit_amount": None,
            "bdc_delivery_channel": "PORTAL_OR_UNSPECIFIED",
            "bdc_basis_hint": "UNSPECIFIED",
            "bdc_enforcement_type": None,
            "bdc_garantie_excerpt": "",
        }
    pos = html_or_slice.find("Garanties exig")
    snippet = html_or_slice[pos : pos + 1100] if pos >= 0 else ""
    if not snippet:
        return {
            "bdc_deposit_status": "none_or_other",
            "bdc_deposit_amount": None,
            "bdc_delivery_channel": "PORTAL_OR_UNSPECIFIED",
            "bdc_basis_hint": "UNSPECIFIED",
            "bdc_enforcement_type": None,
            "bdc_garantie_excerpt": "",
        }
    gtxt = extract_garanties_text(snippet)
    d_stat, d_amt = classify_deposit_requirement(gtxt)
    if d_stat == "bank_deposit":
        d_ch, d_basis = detect_guarantee_channel_and_basis(gtxt)
        d_enf = classify_caution_enforcement_type(gtxt, d_ch)
    else:
        d_ch, d_basis, d_enf = "PORTAL_OR_UNSPECIFIED", "UNSPECIFIED", None
    return {
        "bdc_deposit_status": d_stat[:24],
        "bdc_deposit_amount": d_amt[:64] if d_amt else None,
        "bdc_delivery_channel": d_ch[:32],
        "bdc_basis_hint": d_basis[:32],
        "bdc_enforcement_type": d_enf[:32] if d_enf else None,
        "bdc_garantie_excerpt": gtxt[:240],
    }


def classify_deposit_requirement(text_val: Optional[str]) -> Tuple[str, Optional[str]]:
    """Classify upfront bank deposit requirement (strictly excludes post-award retenue de garantie).

    Returns (status, amount_label) where status ∈ {'bank_deposit', 'sample', 'visit', 'none_or_other', 'unknown'}.
    """
    raw = (text_val or "").strip()
    if not raw:
        return "none_or_other", None
    t_clean = _RETENUE_RE.sub(" ", raw)
    if _DEPOSIT_POS_RE.search(t_clean) and not _DEPOSIT_NEG_RE.search(t_clean):
        amt_lbl: Optional[str] = None
        m_pos = _DEPOSIT_POS_RE.search(t_clean)
        window = t_clean[max(0, m_pos.start() - 15) : m_pos.end() + 90] if m_pos else t_clean
        m_amt = _DEPOSIT_AMT_RE.search(window)
        if m_amt:
            if m_amt.group(1):
                amt_lbl = f"{re.sub(r'\s+', ' ', m_amt.group(1)).strip()} DH"
            elif m_amt.group(2):
                amt_lbl = m_amt.group(2).strip()
        return "bank_deposit", amt_lbl
    if _SAMPLE_RE.search(t_clean):
        return "sample", None
    if _VISIT_RE.search(t_clean):
        return "visit", None
    return "none_or_other", None


def two_proportion_z_test(k1: int, n1: int, k2: int, n2: int) -> Dict[str, Any]:
    """Two-sided two-proportion z-test with Risk Ratio and 95% Wald log CI."""
    if n1 <= 0 or n2 <= 0:
        return {"rr": None, "ci95_low": None, "ci95_high": None, "z": 0.0, "p_value": 1.0}
    p1, p2 = k1 / n1, k2 / n2
    p = (k1 + k2) / (n1 + n2)
    se = math.sqrt(max(1e-12, p * (1.0 - p) * (1.0 / n1 + 1.0 / n2)))
    z = (p1 - p2) / se
    pval = math.erfc(abs(z) / math.sqrt(2.0))
    if p2 <= 0:
        return {"rr": None, "ci95_low": None, "ci95_high": None, "z": round(z, 2), "p_value": round(pval, 6)}
    rr = p1 / p2
    if k1 > 0 and k2 > 0:
        se_ln = math.sqrt((1.0 / k1 - 1.0 / n1) + (1.0 / k2 - 1.0 / n2))
        ci_lo = round(math.exp(math.log(rr) - 1.96 * se_ln), 2)
        ci_hi = round(math.exp(math.log(rr) + 1.96 * se_ln), 2)
    else:
        ci_lo, ci_hi = None, None
    return {
        "rr": round(rr, 2),
        "ci95_low": ci_lo,
        "ci95_high": ci_hi,
        "z": round(z, 2),
        "p_value": round(pval, 6),
    }


def build_friday_trap_audit(
    records: Sequence[Dict[str, Any]],
    *,
    max_cases: int = 12,
    bank_schedule_label: str = "08:30–16:30",
) -> Dict[str, Any]:
    """Compute BDC-only Caution Legal Review & Banking Accessibility forensic audit.

    Strictly scoped to BDC (Decree 2-22-431 Art. 91 + Arrêté 1692-23 Art. 43-45).
    NEVER applies AO Article 24 2% compliance verdict to BDC notices.
    """
    groups: Dict[str, List[Dict[str, Any]]] = {
        "fri_pm": [],
        "fri_am": [],
        "wkday_pm": [],
        "wkday_am": [],
        "weekend": [],
    }
    counts = {"bank_deposit": 0, "sample": 0, "visit": 0, "none_or_other": 0, "unknown": 0}
    risk_counts = {"CRITICAL": 0, "HIGH": 0, "ELEVATED": 0, "NORMAL": 0}
    channel_counts = {"EMAIL_SEPARATE": 0, "PHYSICAL_OFFICE": 0, "PORTAL_OR_UNSPECIFIED": 0}
    enf_buckets: Dict[str, List[Dict[str, Any]]] = {k: [] for k in ENFORCEMENT_TYPE_ORDER}
    for r in records:
        st = str(r.get("deposit_status") or "unknown")
        counts[st] = counts.get(st, 0) + 1
        if st == "bank_deposit":
            rk = classify_banking_risk(float(r.get("bank_hours") or 0.0))
            risk_counts[rk] = risk_counts.get(rk, 0) + 1
            ch = str(r.get("delivery_channel") or "PORTAL_OR_UNSPECIFIED")
            channel_counts[ch] = channel_counts.get(ch, 0) + 1
            et = str(r.get("enforcement_type") or "")
            if et not in enf_buckets:
                et = classify_caution_enforcement_type(r.get("garantie_excerpt"), ch)
            enf_buckets[et].append(r)
        wd = int(r["weekday_py"])  # 0=Mon..4=Fri..6=Sun
        hr = int(r["hr"])
        if wd == 4 and hr >= 15:
            groups["fri_pm"].append(r)
        elif wd == 4:
            groups["fri_am"].append(r)
        elif wd < 4 and hr >= 15:
            groups["wkday_pm"].append(r)
        elif wd < 4:
            groups["wkday_am"].append(r)
        else:
            groups["weekend"].append(r)

    def _stats(items: List[Dict[str, Any]], label: str) -> Dict[str, Any]:
        n = len(items)
        if n == 0:
            return {
                "label": label, "n": 0, "n_deposit": 0, "pct_deposit": 0.0,
                "n_trap_4h": 0, "pct_trap_4h": 0.0, "trap_rate_among_cautions_pct": 0.0,
                "n_zero_bank": 0, "med_bank_h": None,
            }
        n_dep = sum(1 for x in items if x.get("deposit_status") == "bank_deposit")
        n_t4 = sum(1 for x in items if x.get("deposit_status") == "bank_deposit" and float(x.get("bank_hours") or 0.0) <= 4.0)
        n_zb = sum(1 for x in items if float(x.get("bank_hours") or 0.0) <= 0.0)
        bhs = sorted(float(x.get("bank_hours") or 0.0) for x in items)
        return {
            "label": label,
            "n": n,
            "n_deposit": n_dep,
            "pct_deposit": round(100.0 * n_dep / n, 2),
            "n_trap_4h": n_t4,
            "pct_trap_4h": round(100.0 * n_t4 / n, 2),
            "trap_rate_among_cautions_pct": round(100.0 * n_t4 / n_dep, 1) if n_dep > 0 else 0.0,
            "n_zero_bank": n_zb,
            "med_bank_h": round(bhs[n // 2], 1),
        }

    s_fp = _stats(groups["fri_pm"], "Ven 15h–23h")
    s_fa = _stats(groups["fri_am"], "Ven 00h–14h")
    s_wp = _stats(groups["wkday_pm"], "Lun–Jeu 15h–23h")
    s_wa = _stats(groups["wkday_am"], "Lun–Jeu 00h–14h")
    s_we = _stats(groups["weekend"], "Sam–Dim")

    ztest = two_proportion_z_test(s_fp["n_deposit"], s_fp["n"], s_wp["n_deposit"], s_wp["n"])
    rr = ztest["rr"]
    pv = ztest["p_value"]
    if s_fp["n"] < 20 or s_wp["n"] < 20:
        verdict_code = "LOW_SAMPLE"
        verdict_title = "Échantillon trop réduit pour conclure"
        verdict_detail = f"Ven 15h–23h : n={s_fp['n']} · Lun–Jeu 15h–23h : n={s_wp['n']}. Élargissez la période ou le secteur."
    elif rr is not None and rr > 1.25 and pv < 0.05:
        verdict_code = "HIGHER_RATE_SIG"
        verdict_title = "Sur-risque statistiquement significatif de caution le vendredi soir"
        verdict_detail = f"Taux de caution {rr}× plus élevé (p={pv}). Parmi les cautions du vendredi soir, {s_fp['trap_rate_among_cautions_pct']}% n'offrent que ≤ 4 h bancaires."
    elif rr is not None and rr < 0.85 and pv < 0.05:
        verdict_code = "LOWER_RATE_SIG"
        verdict_title = "Fréquence plus basse le vendredi soir — mais accès bancaire critique"
        verdict_detail = f"{s_fp['pct_deposit']}% le vendredi soir vs {s_wp['pct_deposit']}% en semaine (RR={rr}, p={pv}). En revanche, {s_fp['trap_rate_among_cautions_pct']}% des cautions du vendredi soir ({s_fp['n_trap_4h']}/{s_fp['n_deposit']}) laissent ≤ 4 h bancaires."
    else:
        verdict_code = "NO_EXTRA_RATE"
        verdict_title = "Pas de sur-taux le vendredi soir — MAIS piège d'accessibilité bancaire réel"
        verdict_detail = f"Fréquence similaire ({s_fp['pct_deposit']}% vs {s_wp['pct_deposit']}%, RR={rr}, p={pv}). En revanche, {s_fp['trap_rate_among_cautions_pct']}% des BDC à caution du vendredi soir ({s_fp['n_trap_4h']}/{s_fp['n_deposit']}) laissent ≤ 4 h bancaires (vs 0% Lun–Jeu)."

    total_cautions = max(0, counts["bank_deposit"])
    enforcement_breakdown: List[Dict[str, Any]] = []
    for sub in ENFORCEMENT_TYPE_ORDER:
        items = enf_buckets[sub]
        n_sub = len(items)
        devis_vals = sorted(
            int(x["devis_received_count"])
            for x in items
            if x.get("devis_received_count") is not None and int(x["devis_received_count"]) > 0
        )
        fri_pm_items = [x for x in items if int(x.get("weekday_py", -1)) == 4 and int(x.get("hr", -1)) >= 15]
        fri_pm_devis = [
            int(x["devis_received_count"])
            for x in fri_pm_items
            if x.get("devis_received_count") is not None and int(x["devis_received_count"]) > 0
        ]
        infruct_n = sum(1 for x in items if "infruct" in str(x.get("award_status") or "").lower())
        att_n = sum(1 for x in items if bool(x.get("has_pdf")))
        meta = ENFORCEMENT_TYPE_META[sub]
        med_devis: Optional[float] = None
        if devis_vals:
            mid = len(devis_vals) // 2
            med_devis = float(devis_vals[mid]) if len(devis_vals) % 2 == 1 else round((devis_vals[mid - 1] + devis_vals[mid]) / 2.0, 1)
        enforcement_breakdown.append({
            "subtype": sub,
            "label": meta["label"],
            "short_label": meta["short_label"],
            "tone": meta["tone"],
            "action_hint": meta["action_hint"],
            "n": n_sub,
            "share_pct": round(100.0 * n_sub / total_cautions, 1) if total_cautions > 0 else 0.0,
            "awarded_n": len(devis_vals),
            "avg_devis": round(sum(devis_vals) / len(devis_vals), 1) if devis_vals else None,
            "med_devis": med_devis,
            "fri_pm_n": len(fri_pm_items),
            "fri_pm_devis_n": len(fri_pm_devis),
            "fri_pm_avg_devis": round(sum(fri_pm_devis) / len(fri_pm_devis), 1) if fri_pm_devis else None,
            "infruct_n": infruct_n,
            "infruct_pct": round(100.0 * infruct_n / n_sub, 1) if n_sub > 0 else 0.0,
            "pct_att": round(100.0 * att_n / n_sub, 1) if n_sub > 0 else 0.0,
        })

    # Concrete weekend-lockout bank-deposit cases (sorted tightest bank_hours first)
    trap_cases = sorted(
        [
            x for x in groups["fri_pm"] + groups["fri_am"] + groups["weekend"]
            if x.get("deposit_status") == "bank_deposit" and float(x.get("bank_hours") or 0.0) <= 8.0
        ],
        key=lambda x: (float(x.get("bank_hours") or 0.0), str(x.get("pub_fr") or "")),
    )[:max_cases]

    def _case_payload(c: Dict[str, Any]) -> Dict[str, Any]:
        ch = c.get("delivery_channel") or "PORTAL_OR_UNSPECIFIED"
        et = str(c.get("enforcement_type") or classify_caution_enforcement_type(c.get("garantie_excerpt"), ch))
        meta = ENFORCEMENT_TYPE_META.get(et, ENFORCEMENT_TYPE_META["AMBIGUOUS_VAGUE"])
        rk = classify_banking_risk(float(c.get("bank_hours") or 0.0))
        return {
            "portal_id": c["portal_id"],
            "buyer": str(c.get("buyer") or "Acheteur public")[:60],
            "pub_fr": c.get("pub_fr"),
            "dl_fr": c.get("dl_fr"),
            "bank_hours": c.get("bank_hours"),
            "amount_label": c.get("deposit_amount"),
            "excerpt": str(c.get("garantie_excerpt") or "")[:140],
            "operational_risk": rk,
            "delivery_channel": ch,
            "enforcement_type": et,
            "enforcement_label": meta["short_label"],
            "enforcement_tone": meta["tone"],
            "has_pdf": bool(c.get("has_pdf")),
            "devis_received_count": c.get("devis_received_count"),
            "award_status": c.get("award_status"),
            "provisional_guarantee": {
                "required": True,
                "amount_label": c.get("deposit_amount"),
                "basis_hint": c.get("basis_hint") or "UNSPECIFIED",
                "applicable_legal_regime": "BDC_ART_91",
                "legal_rule": "DECREE_2_22_431_ART_91_ARRETE_1692_23_ART_43_45",
                "legal_status": "CAUTION_LEGAL_REVIEW",
                "enforcement_type": et,
                "submission_channel": ch,
                "banking_hours_available": c.get("bank_hours"),
                "operational_risk": rk,
                "financial_burden_note": "Montant facial distinct des frais bancaires, du blocage cash et de la ligne de caution.",
            },
        }

    return {
        "scope": "BDC_ONLY",
        "legal_framework": "Décret 2-22-431 Art. 91 · Arrêté 1692-23 Art. 43–45 (hors Art. 24 AO)",
        "bank_schedule": bank_schedule_label,
        "rows": [s_fp, s_fa, s_wp, s_wa, s_we],
        "comparison": {
            "base": "Ven 15h–23h",
            "ref": "Lun–Jeu 15h–23h",
            **ztest,
        },
        "fri_pm_trap_rate_among_cautions_pct": s_fp["trap_rate_among_cautions_pct"],
        "verdict_code": verdict_code,
        "verdict_title": verdict_title,
        "verdict_detail": verdict_detail,
        "deposit_counts": counts,
        "risk_counts": risk_counts,
        "channel_counts": channel_counts,
        "enforcement_breakdown": enforcement_breakdown,
        "total_known_html": sum(counts[k] for k in ("bank_deposit", "sample", "visit", "none_or_other")),
        "trap_cases": [_case_payload(c) for c in trap_cases],
    }

# Heuristic preparation effort tiers (transparently tagged HEURISTIQUE)
EFFORT_TIER_META: Dict[str, Dict[str, Any]] = {
    "S": {"label": "Rapide (S)", "est_time": "30–45 min", "desc": "1–2 lignes, sans PJ lourde"},
    "M": {"label": "Standard (M)", "est_time": "1–2 h", "desc": "3–5 lignes ou PJ requise"},
    "L": {"label": "Soutenue (L)", "est_time": "3–4 h", "desc": "6–15 lignes + PJ / devis"},
    "XL": {"label": "Lourde (XL)", "est_time": "½ journée+", "desc": "16+ lignes + PJ / RFQ fournisseur"},
}


def is_canonical_profile_slug(slug: Optional[str]) -> bool:
    s = str(slug or "").strip().lower()
    if not s or s in _EXCLUDED_SLUGS:
        return False
    return not any(s.endswith(sfx) for sfx in _EXCLUDED_CLONE_SUFFIXES)


def classify_effort_tier(line_item_count: int, attachment_available: bool) -> str:
    """Deterministic effort proxy based on line count and attachment requirement."""
    n = max(1, int(line_item_count or 1))
    if n >= 16:
        return "XL" if attachment_available else "L"
    if n >= 6:
        return "L" if attachment_available else "M"
    if n >= 3:
        return "M"
    return "M" if attachment_available else "S"


def compute_confidence_badge(n_records: int, n_days: int, n_months: int, *, verified_only: bool) -> Dict[str, str]:
    """Explicit sample-depth & verification honesty label."""
    if not verified_only:
        return {
            "level": "UNVERIFIED_MIX",
            "label": f"INCL. NON VÉRIFIÉS · {n_months} mois ({n_days} j)",
            "note": "Inclut des timestamps Oct–Nov non vérifiés (published_at_verified = false) : utile en tendance directionnelle uniquement.",
        }
    if n_months >= 3 and n_days >= 60 and n_records >= 500:
        return {
            "level": "FIABLE",
            "label": f"FIABLE · {n_months} mois ({n_days} j)",
            "note": "Échantillon multi-mois vérifié couvrant au moins 3 mois complets.",
        }
    if n_days >= 14 and n_records >= 200:
        return {
            "level": "PROVISOIRE",
            "label": f"PROVISOIRE · {n_months} mois ({n_days} j)",
            "note": "Basé sur les semaines vérifiées disponibles (hors cycle annuel complet / Ramadan UTC+0). S'affine automatiquement chaque mois.",
        }
    return {
        "level": "FAIBLE",
        "label": f"ÉCHANTILLON FAIBLE · n={n_records} ({n_days} j)",
        "note": "Volume insuffisant pour une règle stable : élargissez le filtre secteur ou la période.",
    }


def compute_checkin_slots(hour_rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Compute share & urgency captured by the 3 optimal Moroccan daily check-in slots."""
    by_hr = {int(r["hr"]): r for r in hour_rows}
    total = sum(int(r.get("n") or 0) for r in hour_rows) or 1

    def _agg(hours: List[int]) -> Tuple[int, float, float]:
        n = sum(int((by_hr.get(h) or {}).get("n") or 0) for h in hours)
        urg = sum(int((by_hr.get(h) or {}).get("n_urgent") or 0) for h in hours)
        share = round(100.0 * n / total, 1)
        urg_pct = round(100.0 * urg / n, 1) if n > 0 else 0.0
        return n, share, urg_pct

    n_am, pct_am, urg_am = _agg(list(range(7, 13)))
    n_pm, pct_pm, urg_pm = _agg(list(range(13, 17)))
    n_ev, pct_ev, urg_ev = _agg(list(range(17, 24)) + list(range(0, 7)))

    return [
        {
            "id": "midday",
            "time": "13:00",
            "hour": 13,
            "minute": 0,
            "window_label": "07h–12h59",
            "title": "Vague matinale urgente",
            "action": "Prioriser les BDC ≤ 52 h (souvent clôture à 10h/12h dans 2 jours).",
            "count": n_am,
            "share_pct": pct_am,
            "urgent_pct": urg_am,
            "priority": "CRITICAL",
        },
        {
            "id": "afternoon",
            "time": "16:45",
            "hour": 16,
            "minute": 45,
            "window_label": "13h–16h59",
            "title": "Pic principal de l'après-midi",
            "action": "Capturer le pic de publication quotidien avant la fin de journée.",
            "count": n_pm,
            "share_pct": pct_pm,
            "urgent_pct": urg_pm,
            "priority": "HIGH",
        },
        {
            "id": "morning",
            "time": "09:15",
            "hour": 9,
            "minute": 15,
            "window_label": "17h–06h59 + clôtures 10h/12h",
            "title": "Balayage soir & clôtures du jour",
            "action": "Revoir les publications de la soirée et sécuriser les dépôts 10h/12h.",
            "count": n_ev,
            "share_pct": pct_ev,
            "urgent_pct": urg_ev,
            "priority": "MEDIUM",
        },
    ]


def build_heatmap_7x17(
    cell_rows: Sequence[Dict[str, Any]],
    days_per_dow: Dict[int, int],
    *,
    hours: Sequence[int] = tuple(range(7, 24)),
    total_n: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Build normalized 7x17 (Mon..Sun x 07h..23h) grid with volume, % share, urgency, complexity & priority score."""
    lookup: Dict[Tuple[int, int], Dict[str, Any]] = {}
    max_per_day = 0.0
    cells_sum_n = 0
    for r in cell_rows:
        d = int(r["isodow"])
        h = int(r["hr"])
        nd = max(1, int(days_per_dow.get(d) or 1))
        n = int(r.get("n") or 0)
        cells_sum_n += n
        per_day = n / nd
        if per_day > max_per_day:
            max_per_day = per_day
        lookup[(d, h)] = r

    denom_n = int(total_n) if (total_n is not None and int(total_n) > 0) else max(1, cells_sum_n)
    out: List[Dict[str, Any]] = []
    for d in range(1, 8):
        nd = max(1, int(days_per_dow.get(d) or 1))
        for h in hours:
            r = lookup.get((d, h)) or {}
            n = int(r.get("n") or 0)
            per_day = round(n / nd, 1)
            share_pct = round(100.0 * n / denom_n, 2) if n > 0 else 0.0
            n_urg = int(r.get("n_urgent") or 0)
            n_xl = int(r.get("n_l_xl") or 0)
            n_att = int(r.get("n_att") or 0)
            pct_urg = round(100.0 * n_urg / n, 1) if n > 0 else 0.0
            pct_xl = round(100.0 * n_xl / n, 1) if n > 0 else 0.0
            pct_att = round(100.0 * n_att / n, 1) if n > 0 else 0.0
            med_win = round(float(r["med_win_h"]), 1) if r.get("med_win_h") is not None else None
            # Priority score (0..100): combines normalized posting volume (65%) + urgency ratio (35%)
            vol_norm = (per_day / max_per_day) if max_per_day > 0 else 0.0
            urg_norm = min(1.0, pct_urg / 70.0) if n > 0 else 0.0
            priority = round((0.65 * vol_norm + 0.35 * urg_norm) * 100.0, 1) if n > 0 else 0.0
            out.append({
                "isodow": d,
                "day_label": DAY_LABELS_FR[d],
                "day_full": DAY_FULL_FR[d],
                "hr": h,
                "n": n,
                "n_days": nd,
                "per_day": per_day,
                "share_pct": share_pct,
                "n_urgent": n_urg,
                "n_l_xl": n_xl,
                "n_att": n_att,
                "med_win_h": med_win,
                "pct_le_52h": pct_urg,
                "pct_l_xl": pct_xl,
                "pct_att": pct_att,
                "priority_score": priority,
            })
    return out


def compute_best_windows_summary(
    dow_rows: Sequence[Dict[str, Any]],
    hour_rows: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Identify peak weekday (normalized/day) and peak hour safely."""
    best_dow = max(dow_rows, key=lambda r: float(r.get("per_day") or 0.0), default=None)
    best_hr = max(hour_rows, key=lambda r: int(r.get("n") or 0), default=None)
    return {
        "best_day": best_dow["day_full"] if best_dow else "—",
        "best_day_short": best_dow["day_label"] if best_dow else "—",
        "best_day_per_day": float(best_dow["per_day"]) if best_dow else 0.0,
        "best_hour": int(best_hr["hr"]) if best_hr else None,
        "best_hour_label": f"{int(best_hr['hr']):02d}:00" if best_hr else "—",
        "best_hour_share_pct": float(best_hr["share_pct"]) if best_hr else 0.0,
    }


def _parse_iso_date(raw: Optional[str]) -> Optional[date]:
    if not raw or not str(raw).strip():
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


async def compute_bdc_timing_analytics(
    session: AsyncSession,
    *,
    tenant_id: str,
    profile_slug: Optional[str] = None,
    verified_only: bool = True,
    wom: Optional[int] = None,
    category: Optional[str] = None,
    size_bucket: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    deposit_filter: Optional[str] = None,
    bank_open: Optional[str] = None,
    bank_close: Optional[str] = None,
) -> Dict[str, Any]:
    """Query PostgreSQL and build the complete BDC Timing & Preparation payload."""
    # 1. Load canonical active sectors for the tenant
    prof_rows = (
        await session.execute(
            text("""
                SELECT id, profile_slug, profile_name
                FROM company_profiles
                WHERE tenant_id = :tid AND is_active = true
                ORDER BY profile_name ASC
            """),
            {"tid": tenant_id},
        )
    ).mappings().all()

    sectors: List[Dict[str, Any]] = []
    seen_slugs = set()
    for pr in prof_rows:
        slug = str(pr["profile_slug"] or "").strip()
        if not is_canonical_profile_slug(slug) or slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        sectors.append({"slug": slug, "name": str(pr["profile_name"] or slug)})

    # If user explicitly passed a slug that exists (even clone), allow it; else keep None ("all")
    eff_slug: Optional[str] = None
    if profile_slug and profile_slug.strip().lower() not in ("all", "tous", ""):
        raw_s = profile_slug.strip()
        valid_all = {str(pr["profile_slug"] or "").strip() for pr in prof_rows}
        if raw_s in valid_all:
            eff_slug = raw_s

    # Build filtered CTE parameters
    params: Dict[str, Any] = {"tid": tenant_id}
    where_clauses = [
        "lower(COALESCE(t.source_type, 'bdc')) = 'bdc'",
        "t.published_at IS NOT NULL",
        "t.deadline_at IS NOT NULL",
        "t.deadline_at > t.published_at",
        "NOT (EXTRACT(HOUR FROM (t.published_at AT TIME ZONE 'Africa/Casablanca')) = 0 AND EXTRACT(MINUTE FROM (t.published_at AT TIME ZONE 'Africa/Casablanca')) = 0)",
        non_test_tender_sql_clause("t"),
    ]
    d_from = _parse_iso_date(date_from)
    d_to = _parse_iso_date(date_to)
    if d_from and d_to and d_from > d_to:
        d_from, d_to = d_to, d_from

    if verified_only:
        where_clauses.append("t.published_at_verified = true")
        # Exclude sparse pre-December backfill outliers only when no custom period is requested
        if d_from is None and d_to is None:
            where_clauses.append("DATE(t.published_at AT TIME ZONE 'Africa/Casablanca') >= '2026-12-07'")
    if d_from is not None:
        params["date_from"] = d_from
        where_clauses.append("DATE(t.published_at AT TIME ZONE 'Africa/Casablanca') >= :date_from")
    if d_to is not None:
        params["date_to"] = d_to
        where_clauses.append("DATE(t.published_at AT TIME ZONE 'Africa/Casablanca') <= :date_to")
    if wom is not None and 1 <= int(wom) <= 5:
        params["wom"] = int(wom)
        where_clauses.append("CEIL(EXTRACT(DAY FROM (t.published_at AT TIME ZONE 'Africa/Casablanca')) / 7.0)::int = :wom")
    if category and category.strip().lower() not in ("all", "tous", ""):
        params["cat"] = category.strip()
        where_clauses.append("lower(COALESCE(t.main_category, '')) = lower(:cat)")
    if size_bucket in ("1-2", "3-5", "6-15", "16+"):
        if size_bucket == "1-2":
            where_clauses.append("COALESCE(t.line_item_count, 1) <= 2")
        elif size_bucket == "3-5":
            where_clauses.append("COALESCE(t.line_item_count, 1) BETWEEN 3 AND 5")
        elif size_bucket == "6-15":
            where_clauses.append("COALESCE(t.line_item_count, 1) BETWEEN 6 AND 15")
        else:
            where_clauses.append("COALESCE(t.line_item_count, 1) >= 16")

    if eff_slug:
        params["pslug"] = eff_slug
        base_cte = f"""
            WITH filtered AS (
                SELECT DISTINCT t.portal_id,
                       (t.published_at AT TIME ZONE 'Africa/Casablanca') AS pub_ma,
                       (t.deadline_at AT TIME ZONE 'Africa/Casablanca') AS dl_ma,
                       EXTRACT(EPOCH FROM (t.deadline_at - t.published_at)) / 3600.0 AS win_h,
                       COALESCE(t.main_category, 'Autre') AS cat,
                       COALESCE(t.line_item_count, 1) AS line_cnt,
                       COALESCE(t.attachment_available, false) AS has_att,
                       t.created_at,
                       t.published_at
                FROM profile_matches pm
                JOIN company_profiles cp ON cp.id = pm.profile_id
                JOIN tenders t ON t.portal_id = pm.tender_id
                WHERE cp.tenant_id = :tid
                  AND cp.profile_slug = :pslug
                  AND pm.overall_score >= 45
                  AND {" AND ".join(where_clauses)}
            )
        """
    else:
        base_cte = f"""
            WITH filtered AS (
                SELECT t.portal_id,
                       (t.published_at AT TIME ZONE 'Africa/Casablanca') AS pub_ma,
                       (t.deadline_at AT TIME ZONE 'Africa/Casablanca') AS dl_ma,
                       EXTRACT(EPOCH FROM (t.deadline_at - t.published_at)) / 3600.0 AS win_h,
                       COALESCE(t.main_category, 'Autre') AS cat,
                       COALESCE(t.line_item_count, 1) AS line_cnt,
                       COALESCE(t.attachment_available, false) AS has_att,
                       t.created_at,
                       t.published_at
                FROM tenders t
                WHERE {" AND ".join(where_clauses)}
            )
        """

    # 2. Overall meta & KPIs
    meta_row = (
        await session.execute(
            text(base_cte + """
                SELECT COUNT(*) AS n,
                       COUNT(DISTINCT DATE(pub_ma)) AS n_days,
                       COUNT(DISTINCT TO_CHAR(pub_ma, 'YYYY-MM')) AS n_months,
                       MIN(DATE(pub_ma)) AS min_date,
                       MAX(DATE(pub_ma)) AS max_date,
                       ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY win_h)::numeric, 1) AS med_win_h,
                       ROUND(PERCENTILE_CONT(0.1) WITHIN GROUP (ORDER BY win_h)::numeric, 1) AS p10_win_h,
                       ROUND(100.0 * SUM(CASE WHEN win_h <= 52 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS pct_le_52h,
                       ROUND(100.0 * SUM(CASE WHEN has_att THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS pct_att,
                       ROUND(100.0 * SUM(CASE WHEN line_cnt >= 6 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS pct_l_xl,
                       ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (
                           ORDER BY CASE WHEN created_at >= published_at THEN EXTRACT(EPOCH FROM (created_at - published_at))/60.0 END
                       )::numeric, 1) AS lag_p50_min
                FROM filtered
            """),
            params,
        )
    ).mappings().first() or {}

    n_total = int(meta_row.get("n") or 0)
    n_days = int(meta_row.get("n_days") or 0)
    n_months = int(meta_row.get("n_months") or 0)
    confidence = compute_confidence_badge(n_total, n_days, n_months, verified_only=verified_only)

    # 3. Day-of-week (normalized per distinct calendar day!)
    dow_sql = (
        await session.execute(
            text(base_cte + """
                SELECT EXTRACT(ISODOW FROM pub_ma)::int AS isodow,
                       COUNT(*) AS n,
                       COUNT(DISTINCT DATE(pub_ma)) AS n_days,
                       ROUND(COUNT(*)::numeric / NULLIF(COUNT(DISTINCT DATE(pub_ma)), 0), 1) AS per_day,
                       ROUND(100.0 * SUM(CASE WHEN win_h <= 52 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS pct_le_52h,
                       ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY win_h)::numeric, 1) AS med_win_h
                FROM filtered
                GROUP BY 1 ORDER BY 1
            """),
            params,
        )
    ).mappings().all()

    dow_by_id = {int(r["isodow"]): r for r in dow_sql}
    days_per_dow: Dict[int, int] = {}
    dow_rows: List[Dict[str, Any]] = []
    for d in range(1, 8):
        r = dow_by_id.get(d) or {}
        nd = int(r.get("n_days") or 0)
        days_per_dow[d] = max(1, nd)
        n = int(r.get("n") or 0)
        dow_rows.append({
            "isodow": d,
            "day_label": DAY_LABELS_FR[d],
            "day_full": DAY_FULL_FR[d],
            "n": n,
            "n_days": nd,
            "per_day": float(r["per_day"]) if r.get("per_day") is not None else 0.0,
            "share_pct": round(100.0 * n / n_total, 1) if n_total > 0 else 0.0,
            "pct_le_52h": float(r["pct_le_52h"]) if r.get("pct_le_52h") is not None else 0.0,
            "med_win_h": float(r["med_win_h"]) if r.get("med_win_h") is not None else None,
        })

    # 4. Week-of-month (S1..S5, normalized/day)
    wom_sql = (
        await session.execute(
            text(base_cte + """
                SELECT CEIL(EXTRACT(DAY FROM pub_ma) / 7.0)::int AS wom,
                       COUNT(*) AS n,
                       COUNT(DISTINCT DATE(pub_ma)) AS n_days,
                       ROUND(COUNT(*)::numeric / NULLIF(COUNT(DISTINCT DATE(pub_ma)), 0), 1) AS per_day,
                       ROUND(100.0 * SUM(CASE WHEN win_h <= 52 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS pct_le_52h
                FROM filtered
                GROUP BY 1 ORDER BY 1
            """),
            params,
        )
    ).mappings().all()
    wom_rows = [
        {
            "wom": int(r["wom"]),
            "label": f"S{int(r['wom'])}",
            "n": int(r["n"] or 0),
            "n_days": int(r["n_days"] or 0),
            "per_day": float(r["per_day"] or 0.0),
            "pct_le_52h": float(r["pct_le_52h"] or 0.0),
        }
        for r in wom_sql
        if 1 <= int(r["wom"]) <= 5
    ]

    # 5. Hour-of-day (0..23)
    hr_sql = (
        await session.execute(
            text(base_cte + """
                SELECT EXTRACT(HOUR FROM pub_ma)::int AS hr,
                       COUNT(*) AS n,
                       SUM(CASE WHEN win_h <= 52 THEN 1 ELSE 0 END) AS n_urgent,
                       ROUND(100.0 * SUM(CASE WHEN win_h <= 52 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS pct_le_52h,
                       ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY win_h)::numeric, 1) AS med_win_h
                FROM filtered
                GROUP BY 1 ORDER BY 1
            """),
            params,
        )
    ).mappings().all()
    hour_rows = [
        {
            "hr": int(r["hr"]),
            "n": int(r["n"] or 0),
            "n_urgent": int(r["n_urgent"] or 0),
            "share_pct": round(100.0 * int(r["n"] or 0) / n_total, 1) if n_total > 0 else 0.0,
            "pct_le_52h": float(r["pct_le_52h"] or 0.0),
            "med_win_h": float(r["med_win_h"]) if r.get("med_win_h") is not None else None,
        }
        for r in hr_sql
    ]

    # 6. 7x17 Heatmap cells (Mon..Sun x 07h..23h)
    cell_sql = (
        await session.execute(
            text(base_cte + """
                SELECT EXTRACT(ISODOW FROM pub_ma)::int AS isodow,
                       EXTRACT(HOUR FROM pub_ma)::int AS hr,
                       COUNT(*) AS n,
                       SUM(CASE WHEN win_h <= 52 THEN 1 ELSE 0 END) AS n_urgent,
                       SUM(CASE WHEN line_cnt >= 6 THEN 1 ELSE 0 END) AS n_l_xl,
                       SUM(CASE WHEN has_att THEN 1 ELSE 0 END) AS n_att,
                       ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY win_h)::numeric, 1) AS med_win_h
                FROM filtered
                WHERE EXTRACT(HOUR FROM pub_ma)::int BETWEEN 7 AND 23
                GROUP BY 1, 2
            """),
            params,
        )
    ).mappings().all()
    heatmap = build_heatmap_7x17(cell_sql, days_per_dow, total_n=n_total)
    heatmap_total_n = sum(c["n"] for c in heatmap)
    heatmap_total_share_pct = round(100.0 * heatmap_total_n / n_total, 1) if n_total > 0 else 0.0

    # 7. Effort × Deadline Feasibility Matrix (S / M / L / XL by category)
    eff_sql = (
        await session.execute(
            text(base_cte + """
                SELECT cat,
                       CASE
                         WHEN line_cnt >= 16 AND has_att THEN 'XL'
                         WHEN line_cnt >= 16 OR (line_cnt >= 6 AND has_att) THEN 'L'
                         WHEN line_cnt >= 3 OR has_att THEN 'M'
                         ELSE 'S'
                       END AS tier,
                       COUNT(*) AS n,
                       ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY win_h)::numeric, 1) AS med_win_h,
                       ROUND(100.0 * SUM(CASE WHEN win_h <= 52 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS pct_le_52h,
                       ROUND(100.0 * SUM(CASE WHEN has_att THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS pct_att
                FROM filtered
                GROUP BY 1, 2
            """),
            params,
        )
    ).mappings().all()

    effort_matrix: List[Dict[str, Any]] = []
    tier_order = {"S": 0, "M": 1, "L": 2, "XL": 3}
    for r in sorted(eff_sql, key=lambda x: (str(x["cat"]), tier_order.get(str(x["tier"]), 9))):
        tier = str(r["tier"])
        med_w = float(r["med_win_h"]) if r.get("med_win_h") is not None else 0.0
        pct_u = float(r["pct_le_52h"] or 0.0)
        # Crunch flag: L/XL effort squeezed into short deadline
        crunch = (tier == "XL" and med_w <= 54.0) or (tier == "L" and med_w <= 51.0)
        effort_matrix.append({
            "category": str(r["cat"]),
            "tier": tier,
            "tier_label": EFFORT_TIER_META[tier]["label"],
            "est_time": EFFORT_TIER_META[tier]["est_time"],
            "n": int(r["n"] or 0),
            "share_pct": round(100.0 * int(r["n"] or 0) / n_total, 1) if n_total > 0 else 0.0,
            "med_win_h": med_w,
            "pct_le_52h": pct_u,
            "pct_att": float(r["pct_att"] or 0.0),
            "is_crunch": crunch,
        })

    tier_totals: Dict[str, int] = {"S": 0, "M": 0, "L": 0, "XL": 0}
    for em in effort_matrix:
        tier_totals[em["tier"]] = tier_totals.get(em["tier"], 0) + em["n"]

    # 7b. Real portal HTML 'Garanties exigées' audit (deposit requirement & weekend bank-hour trap)
    conn = await session.connection()
    # Restrict raw HTML lookup to the exact filtered cohort (fast on single sectors!)
    awards_join = """
        LEFT JOIN (
            SELECT DISTINCT ON (tender_id) tender_id, devis_received_count, status AS award_status
            FROM awards
            ORDER BY tender_id, published_at DESC NULLS LAST
        ) a ON a.tender_id = t.portal_id
    """
    if eff_slug:
        cohort_sql = f"""
            SELECT DISTINCT t.portal_id, t.published_at, t.deadline_at, b.official_name AS buyer,
                   COALESCE(t.attachment_available, false) AS has_att,
                   t.bdc_deposit_status, t.bdc_deposit_amount, t.bdc_delivery_channel,
                   t.bdc_basis_hint, t.bdc_enforcement_type, t.bdc_garantie_excerpt,
                   a.devis_received_count, a.award_status
            FROM profile_matches pm
            JOIN company_profiles cp ON cp.id = pm.profile_id
            JOIN tenders t ON t.portal_id = pm.tender_id
            LEFT JOIN buyers b ON b.id = t.buyer_id
            {awards_join}
            WHERE cp.tenant_id = :tid AND cp.profile_slug = :pslug AND pm.overall_score >= 45
              AND {" AND ".join(where_clauses)}
        """
    else:
        cohort_sql = f"""
            SELECT t.portal_id, t.published_at, t.deadline_at, b.official_name AS buyer,
                   COALESCE(t.attachment_available, false) AS has_att,
                   t.bdc_deposit_status, t.bdc_deposit_amount, t.bdc_delivery_channel,
                   t.bdc_basis_hint, t.bdc_enforcement_type, t.bdc_garantie_excerpt,
                   a.devis_received_count, a.award_status
            FROM tenders t
            LEFT JOIN buyers b ON b.id = t.buyer_id
            {awards_join}
            WHERE {" AND ".join(where_clauses)}
        """
    cohort_rows = (await session.execute(text(cohort_sql), params)).mappings().all()
    # Only touch raw_ingestion_log TOAST for BDCs that don't yet have precomputed columns!
    missing_pids = [int(r["portal_id"]) for r in cohort_rows if not r.get("bdc_deposit_status")]

    gar_by_pid: Dict[int, str] = {}
    if missing_pids:
        html_res = await conn.exec_driver_sql(
            """
            SELECT DISTINCT ON (portal_id) portal_id,
                   CASE WHEN POSITION('Garanties exig' IN html_content) > 0
                        THEN SUBSTR(html_content, POSITION('Garanties exig' IN html_content), 1100)
                        ELSE '' END AS g_raw
            FROM raw_ingestion_log
            WHERE page_type = 'detail' AND portal_id = ANY($1)
            ORDER BY portal_id, fetched_at DESC
            """,
            (missing_pids,),
        )
        for pid_h, g_raw in html_res.fetchall():
            gar_by_pid[int(pid_h)] = g_raw or ""

    deposit_records: List[Dict[str, Any]] = []
    dep_by_cell: Dict[Tuple[int, int], int] = {}
    dep_filter_norm = str(deposit_filter or "all").strip().lower()
    allowed_pids: Optional[set] = None
    if dep_filter_norm in ("deposit", "no_deposit", "trap_4h"):
        allowed_pids = set()

    open_hm = parse_bank_hhmm(bank_open, (8, 30))
    close_hm = parse_bank_hhmm(bank_close, (16, 30))
    if close_hm <= open_hm:
        open_hm, close_hm = (8, 30), (16, 30)
    sched_lbl = f"{open_hm[0]:02d}:{open_hm[1]:02d}–{close_hm[0]:02d}:{close_hm[1]:02d}"

    for cr in cohort_rows:
        pid_i = int(cr["portal_id"])
        pub_dt = cr["published_at"]
        dl_dt = cr["deadline_at"]
        p_ma = pub_dt.astimezone(_CASABLANCA_TZ)
        d_ma = dl_dt.astimezone(_CASABLANCA_TZ)
        bh = bank_hours_between(pub_dt, dl_dt, open_hhmm=open_hm, close_hhmm=close_hm)
        pre_stat = cr.get("bdc_deposit_status")
        if pre_stat:
            d_stat = str(pre_stat)
            d_amt = cr.get("bdc_deposit_amount")
            d_ch = str(cr.get("bdc_delivery_channel") or "PORTAL_OR_UNSPECIFIED")
            d_basis = str(cr.get("bdc_basis_hint") or "UNSPECIFIED")
            d_enf = cr.get("bdc_enforcement_type")
            gtxt = str(cr.get("bdc_garantie_excerpt") or "")
        elif pid_i in gar_by_pid:
            gtxt = extract_garanties_text(gar_by_pid[pid_i])
            d_stat, d_amt = classify_deposit_requirement(gtxt)
            if d_stat == "bank_deposit":
                d_ch, d_basis = detect_guarantee_channel_and_basis(gtxt)
                d_enf = classify_caution_enforcement_type(gtxt, d_ch)
            else:
                d_ch, d_basis, d_enf = "PORTAL_OR_UNSPECIFIED", "UNSPECIFIED", None
        else:
            gtxt, d_stat, d_amt, d_ch, d_basis, d_enf = "", "unknown", None, "PORTAL_OR_UNSPECIFIED", "UNSPECIFIED", None

        rec = {
            "portal_id": pid_i,
            "buyer": cr.get("buyer") or "",
            "weekday_py": p_ma.weekday(),
            "isodow": p_ma.isoweekday(),
            "hr": p_ma.hour,
            "pub_fr": p_ma.strftime("%a %d/%m %H:%M"),
            "dl_fr": d_ma.strftime("%a %d/%m %H:%M"),
            "bank_hours": bh,
            "deposit_status": d_stat,
            "deposit_amount": d_amt,
            "delivery_channel": d_ch,
            "basis_hint": d_basis,
            "enforcement_type": d_enf,
            "has_pdf": bool(cr.get("has_att")),
            "devis_received_count": int(cr["devis_received_count"]) if cr.get("devis_received_count") is not None else None,
            "award_status": cr.get("award_status"),
            "garantie_excerpt": gtxt[:140],
        }
        deposit_records.append(rec)
        if d_stat == "bank_deposit":
            dep_by_cell[(p_ma.isoweekday(), p_ma.hour)] = dep_by_cell.get((p_ma.isoweekday(), p_ma.hour), 0) + 1
        if allowed_pids is not None:
            if dep_filter_norm == "deposit" and d_stat == "bank_deposit":
                allowed_pids.add(pid_i)
            elif dep_filter_norm == "no_deposit" and d_stat in ("none_or_other", "sample", "visit"):
                allowed_pids.add(pid_i)
            elif dep_filter_norm == "trap_4h" and d_stat == "bank_deposit" and bh <= 4.0:
                allowed_pids.add(pid_i)

    friday_trap_audit = build_friday_trap_audit(deposit_records, bank_schedule_label=sched_lbl)

    # Enrich heatmap cells with exact upfront bank-deposit count & % (plus trap filter count)
    for hc in heatmap:
        n_dep = dep_by_cell.get((hc["isodow"], hc["hr"]), 0)
        hc["n_deposit"] = n_dep
        hc["pct_deposit"] = round(100.0 * n_dep / hc["n"], 1) if hc["n"] > 0 else 0.0

    # If user picked a deposit_filter, adjust heatmap cell display counts accurately
    if allowed_pids is not None:
        filt_by_cell: Dict[Tuple[int, int], int] = {}
        for r in deposit_records:
            if r["portal_id"] in allowed_pids:
                k = (r["isodow"], r["hr"])
                filt_by_cell[k] = filt_by_cell.get(k, 0) + 1
        filt_total = max(1, sum(filt_by_cell.values()))
        for hc in heatmap:
            fn = filt_by_cell.get((hc["isodow"], hc["hr"]), 0)
            nd = max(1, int(hc["n_days"] or 1))
            hc["n"] = fn
            hc["per_day"] = round(fn / nd, 1)
            hc["share_pct"] = round(100.0 * fn / filt_total, 2) if fn > 0 else 0.0
            hc["n_deposit"] = fn if dep_filter_norm in ("deposit", "trap_4h") else 0
            hc["pct_deposit"] = 100.0 if (dep_filter_norm in ("deposit", "trap_4h") and fn > 0) else 0.0
        heatmap_total_n = sum(hc["n"] for hc in heatmap)
        heatmap_total_share_pct = round(100.0 * heatmap_total_n / max(1, len(allowed_pids)), 1)

    # 8. Closing hours (deadline_at clock, 08h..18h)
    dl_sql = (
        await session.execute(
            text(base_cte + """
                SELECT EXTRACT(HOUR FROM dl_ma)::int AS hr,
                       COUNT(*) AS n
                FROM filtered
                WHERE EXTRACT(HOUR FROM dl_ma)::int BETWEEN 8 AND 19
                GROUP BY 1 ORDER BY 1
            """),
            params,
        )
    ).mappings().all()
    dl_tot = sum(int(r["n"] or 0) for r in dl_sql) or 1
    closing_hours = [
        {"hr": int(r["hr"]), "label": f"{int(r['hr']):02d}h", "n": int(r["n"] or 0), "share_pct": round(100.0 * int(r["n"] or 0) / dl_tot, 1)}
        for r in dl_sql
    ]

    # 9. Top 3 hours per weekday (for mobile day-tap view)
    dow_top_hrs: Dict[int, List[Dict[str, Any]]] = {}
    for d in range(1, 8):
        cells_d = [c for c in heatmap if c["isodow"] == d and c["n"] > 0]
        cells_d.sort(key=lambda c: c["n"], reverse=True)
        dow_top_hrs[d] = [
            {"hr": c["hr"], "label": f"{c['hr']:02d}h", "per_day": c["per_day"], "share_pct": c["share_pct"], "pct_le_52h": c["pct_le_52h"]}
            for c in cells_d[:3]
        ]

    best = compute_best_windows_summary(dow_rows, hour_rows)
    checkin_slots = compute_checkin_slots(hour_rows)
    sm_pct = round(100.0 * (tier_totals["S"] + tier_totals["M"]) / n_total, 1) if n_total > 0 else 0.0
    lxl_pct = round(100.0 * (tier_totals["L"] + tier_totals["XL"]) / n_total, 1) if n_total > 0 else 0.0

    return {
        "meta": {
            "timezone": "Africa/Casablanca",
            "profile_slug": eff_slug or "all",
            "verified_only": bool(verified_only),
            "wom": wom,
            "category": category or "all",
            "size_bucket": size_bucket or "all",
            "deposit_filter": dep_filter_norm,
            "date_from": d_from.isoformat() if d_from else None,
            "date_to": d_to.isoformat() if d_to else None,
            "heatmap_total_n": heatmap_total_n,
            "heatmap_total_share_pct": heatmap_total_share_pct,
            "n_records": len(allowed_pids) if allowed_pids is not None else n_total,
            "n_cohort_total": n_total,
            "n_days": n_days,
            "n_months": n_months,
            "min_date": str(meta_row.get("min_date") or "") or None,
            "max_date": str(meta_row.get("max_date") or "") or None,
            "ingestion_lag_p50_min": float(meta_row["lag_p50_min"]) if meta_row.get("lag_p50_min") is not None else None,
            "confidence": confidence,
            "effort_provenance": "HEURISTIQUE",
        },
        "sectors": sectors,
        "kpis": {
            **best,
            "avg_per_day": round(n_total / n_days, 1) if n_days > 0 else 0.0,
            "med_win_h": float(meta_row["med_win_h"]) if meta_row.get("med_win_h") is not None else None,
            "p10_win_h": float(meta_row["p10_win_h"]) if meta_row.get("p10_win_h") is not None else None,
            "pct_le_52h": float(meta_row["pct_le_52h"]) if meta_row.get("pct_le_52h") is not None else 0.0,
            "pct_att": float(meta_row["pct_att"]) if meta_row.get("pct_att") is not None else 0.0,
            "sm_fast_pct": sm_pct,
            "lxl_heavy_pct": lxl_pct,
        },
        "checkin_slots": checkin_slots,
        "dow_rows": dow_rows,
        "dow_top_hours": dow_top_hrs,
        "wom_rows": wom_rows,
        "hour_rows": hour_rows,
        "heatmap_7x17": heatmap,
        "effort_matrix": effort_matrix,
        "effort_tiers": [
            {"tier": k, **EFFORT_TIER_META[k], "n": tier_totals.get(k, 0), "share_pct": round(100.0 * tier_totals.get(k, 0) / n_total, 1) if n_total > 0 else 0.0}
            for k in ("S", "M", "L", "XL")
        ],
        "closing_hours": closing_hours,
        "friday_trap_audit": friday_trap_audit,
    }


async def get_bdc_caution_badge_for_portal(
    session: AsyncSession,
    portal_id: int,
    *,
    open_hhmm: Tuple[int, int] = (8, 30),
    close_hhmm: Tuple[int, int] = (16, 30),
) -> Optional[Dict[str, Any]]:
    """Return BDC-only Caution Enforcement & Banking Accessibility badge payload for `/avis/{portal_id}`.

    Returns None when:
      - tender does not exist or is NOT a BDC (`source_type != 'bdc'`),
      - no raw detail HTML exists, or
      - the portal 'Garanties exigées' clause does not request an upfront bank caution.
    Never applies AO Article 24 2% ceiling rules to BDCs.
    """
    t_row = (
        await session.execute(
            text(
                "SELECT source_type, published_at, deadline_at, COALESCE(attachment_available, false) AS has_att, "
                "bdc_deposit_status, bdc_deposit_amount, bdc_delivery_channel, bdc_basis_hint, "
                "bdc_enforcement_type, bdc_garantie_excerpt "
                "FROM tenders WHERE portal_id = :pid"
            ),
            {"pid": int(portal_id)},
        )
    ).mappings().first()
    if not t_row:
        return None
    if str(t_row.get("source_type") or "bdc").lower() != "bdc":
        return None

    # Fast path: use precomputed columns on `tenders` (avoids raw_ingestion_log TOAST read!)
    pre_stat = t_row.get("bdc_deposit_status")
    if pre_stat:
        if str(pre_stat) != "bank_deposit":
            return None
        d_amt = t_row.get("bdc_deposit_amount")
        ch = str(t_row.get("bdc_delivery_channel") or "PORTAL_OR_UNSPECIFIED")
        basis = str(t_row.get("bdc_basis_hint") or "UNSPECIFIED")
        enf = str(t_row.get("bdc_enforcement_type") or "AMBIGUOUS_VAGUE")
        gtxt = str(t_row.get("bdc_garantie_excerpt") or "")
    else:
        conn = await session.connection()
        raw_res = await conn.exec_driver_sql(
            """
            SELECT CASE WHEN POSITION('Garanties exig' IN html_content) > 0
                        THEN SUBSTR(html_content, POSITION('Garanties exig' IN html_content), 1100)
                        ELSE '' END AS g_raw
            FROM raw_ingestion_log
            WHERE page_type = 'detail' AND portal_id = $1
            ORDER BY fetched_at DESC
            LIMIT 1
            """,
            (int(portal_id),),
        )
        row_raw = raw_res.fetchone()
        if not row_raw or not row_raw[0]:
            return None

        gtxt = extract_garanties_text(row_raw[0])
        d_stat, d_amt = classify_deposit_requirement(gtxt)
        if d_stat != "bank_deposit":
            return None

        ch, basis = detect_guarantee_channel_and_basis(gtxt)
        enf = classify_caution_enforcement_type(gtxt, ch)
    meta = ENFORCEMENT_TYPE_META.get(enf, ENFORCEMENT_TYPE_META["AMBIGUOUS_VAGUE"])
    bh = bank_hours_between(t_row.get("published_at"), t_row.get("deadline_at"), open_hhmm=open_hhmm, close_hhmm=close_hhmm)
    rk = classify_banking_risk(bh)
    return {
        "scope": "BDC_ONLY",
        "legal_status": "CAUTION_LEGAL_REVIEW",
        "applicable_legal_regime": "BDC_ART_91",
        "enforcement_type": enf,
        "label": meta["label"],
        "short_label": meta["short_label"],
        "tone": meta["tone"],
        "advice": meta["action_hint"],
        "amount_label": d_amt,
        "basis_hint": basis,
        "delivery_channel": ch,
        "bank_hours": bh,
        "operational_risk": rk,
        "has_pdf": bool(t_row.get("has_att")),
        "excerpt": gtxt[:220],
    }
