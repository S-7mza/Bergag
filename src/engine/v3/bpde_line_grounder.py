"""Per-BPDE Line PDF Evidence Extractor & Grounded Cost Breakdown (Mostachar v3.x).

Purpose:
- Let pre-sales engineers inspect ONE BPDE line at a time alongside the REAL verbatim
  excerpts from the attached DCE documents (CPS, RC, Avis, BPDE/Excel).
- Run a fast, strictly grounded LLM breakdown (`gemini-3.5-flash-lite` by default)
  using ONLY those real excerpts — never hallucinating missing specs.
- Compute ALL task/line costs deterministically in Python from the tenant's Moroccan
  TJM grid (never trusting LLM arithmetic).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from src.engine.v3.cost_grounding import DEFAULT_MOROCCAN_TJM_GRID_HT, _resolve_tjm_grid, _safe_float

logger = logging.getLogger(__name__)

_STOPWORDS_FR = {
    "les", "des", "une", "pour", "par", "dans", "sur", "avec", "sans", "plus",
    "tout", "tous", "toute", "toutes", "cette", "cet", "ces", "son", "ses", "leur",
    "leurs", "aux", "est", "sont", "etre", "être", "mise", "place", "nouveau",
    "nouvelle", "relatif", "relative", "profit", "cadre", "objet", "lot", "unique",
    "prix", "achat", "fourniture", "prestation", "prestations", "service", "services",
    "assistance", "technique", "realisation", "réalisation", "prise", "charge",
}

_ARTICLE_HEADING_RE = re.compile(
    r"(ARTICLE\s+\d+(?:er)?\s*[:\-–.]?\s*[^\n]{0,70}|CHAPITRE\s+[IVX0-9]+[^\n]{0,60})",
    re.IGNORECASE,
)

_CROSS_CUTTING_TERMS = (
    "profil", "intervenant", "équipe", "equipe", "consultant", "chef de projet",
    "expert", "ingénieur", "ingenieur", "développeur", "developpeur", "livrable",
    "garantie", "délai", "delai", "pénalité", "penalite", "formation", "hébergement",
    "hebergement", "maintenance", "réception", "reception", "retenue", "caution",
    "jours", "mois", "exigences techniques", "tma", "mco", "sla", "évolutif", "evolutif",
    "correctif", "ticket", "anomalie", "astreinte", "réversibilité", "reversibilite",
    "environnement", "préproduction", "preproduction", "recette", "module", "api",
    "sso", "ldap", "migration", "sécurité", "securite", "backlog", "sprint",
    "unité d'œuvre", "unite d'oeuvre", "rétablissement", "retablissement",
)

_BOILERPLATE_ADMIN_TERMS = (
    "cautionnement provisoire", "cautionnement définitif", "tribunal compétent",
    "force majeure", "résiliation", "resiliation", "droit de timbre",
    "impôts et taxes", "impots et taxes", "nanti", "nantissement",
    "élection de domicile", "election de domicile",
)

_VALID_SERVICE_ARCHETYPES = {
    "tma_corrective_evolutive",
    "forfait_project",
    "regie_fte",
    "audit_study",
}

_COMPLEXITY_MULT = {"S": 0.7, "M": 1.0, "L": 1.45}
_SLA_MULT = {"standard": 1.0, "4h": 1.25, "24_7": 1.55}
_CONF_RISK_BUFFER = {"HIGH": 0.06, "MEDIUM": 0.15, "LOW": 0.25}

_VALID_PROFILES = {"junior", "confirmed", "senior", "lead"}
_VALID_ARCHETYPES = {
    "EFFORT_WBS",
    "SKU_HARDWARE",
    "SAAS_LICENSE",
    "AD_MEDIA_SPEND",
    "LABOR_FTE_FLOOR",
    "PER_DIEM_UNIT",
    "WORKS_SDP",
}


def _norm_ref(ref: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(ref or "").upper())


def _tokenize_line_keywords(designation: str) -> List[str]:
    clean = re.sub(r"[^a-zA-ZÀ-ÿ0-9]+", " ", (designation or "").lower())
    out: List[str] = []
    seen = set()
    for tok in clean.split():
        if len(tok) < 4 or tok in _STOPWORDS_FR or tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
    return out[:14]


def _extract_contract_signals(all_text: str) -> Dict[str, Any]:
    """Quick deterministic signals from attached DCE docs (warranty, delay, SLA, TMA, team, volumes)."""
    low = (all_text or "").lower()
    signals: Dict[str, Any] = {}
    m_w = re.search(r"garantie\s+(?:de\s+)?(\d{1,2})\s*mois", low)
    if m_w:
        signals["warranty_months"] = int(m_w.group(1))
    m_d = re.search(
        r"d[ée]lai\s+d['’]ex[ée]cution\s*(?:est\s+fix[ée]\s+[àa]|de|:)?\s*(\d{1,3})\s*(jours?|mois|an(?:s|n[ée]e)?)",
        low,
    )
    if m_d:
        unit_d = m_d.group(2)
        val_d = int(m_d.group(1))
        signals["execution_delay"] = f"{val_d} {unit_d}"
        if "mois" in unit_d:
            signals["duration_months"] = val_d
        elif "an" in unit_d:
            signals["duration_months"] = val_d * 12
        elif "jour" in unit_d and val_d >= 20:
            signals["duration_months"] = max(1, round(val_d / 30))
    if "duration_months" not in signals:
        m_dur = re.search(
            r"dur[ée]e\s+(?:du\s+march[ée]|de\s+la\s+prestation|contractuelle)\s*(?:est\s+fix[ée]e\s+[àa]|de|:)?\s*(\d{1,2})\s*(mois|an(?:s|n[ée]e)?)",
            low,
        )
        if m_dur:
            v_dur = int(m_dur.group(1))
            signals["duration_months"] = v_dur * 12 if "an" in m_dur.group(2) else v_dur

    m_p = re.search(r"paiement\s*(?:sous|de|:)?\s*(\d{2,3})\s*jours", low)
    if m_p:
        signals["payment_days"] = int(m_p.group(1))
    m_rg = re.search(r"retenue\s+de\s+garantie\s*(?:de\s*)?(\d{1,2}(?:[.,]\d+)?)\s*%", low)
    if m_rg:
        signals["retenue_garantie_pct"] = float(m_rg.group(1).replace(",", "."))

    # SLA & TMA signals
    m_sla = re.search(r"(?:d[ée]lai\s+(?:d['’]intervention|de\s+r[ée]solution|de\s+r[ée]tablissement)|sla)[^.\n]{0,40}?(\d{1,2})\s*h(?:eures?)?", low)
    if m_sla:
        signals["sla_hours"] = int(m_sla.group(1))
    signals["is_24_7"] = bool(re.search(r"\b(24\s*[h/x×]\s*7|h24|24/24|astreinte)\b", low))
    signals["has_evo_and_corr"] = bool(
        re.search(r"(?:évolutif|evolutif|évolutive|evolutive)", low)
        and re.search(r"(?:correctif|corrective|anomalie|maintenance\s+corrective)", low)
    )
    signals["has_reversibility"] = bool(re.search(r"r[ée]versibilit[ée]|transfert\s+de\s+comp[ée]tences", low))
    m_tk = re.search(r"(\d{1,4})\s*(?:tickets?|incidents?|anomalies?|demandes?)\s*(?:/|par)\s*mois", low)
    if m_tk:
        signals["tickets_per_month"] = int(m_tk.group(1))
    m_jh = re.search(r"(\d{2,4})\s*(?:j\s*/\s*h|jh|jours[\s\-*]+hommes?)", low)
    if m_jh:
        signals["explicit_jh_cap"] = int(m_jh.group(1))
    m_apps = re.search(r"(\d{1,2})\s*(?:applications?|plateformes?|portails?|syst[èe]mes?)", low)
    if m_apps:
        signals["app_count"] = int(m_apps.group(1))
    signals["on_site_required"] = bool(re.search(r"\b(pr[ée]sence\s+sur\s+site|sur\s+site|r[ée]sident|in\s+situ)\b", low))
    signals["mentions_profiles"] = bool(re.search(r"\b(profil(?:s)?|cv\s+des|chef\s+de\s+projet|intervenants?)\b", low))
    signals["mentions_training"] = "formation" in low
    signals["mentions_hosting"] = bool(re.search(r"\b(h[ée]bergement|cloud|serveur|datacenter)\b", low))
    return signals


def _find_nearest_article(text: str, pos: int) -> Optional[str]:
    window_start = max(0, pos - 900)
    matches = list(_ARTICLE_HEADING_RE.finditer(text[window_start:pos + 80]))
    if not matches:
        return None
    raw = re.sub(r"\s+", " ", matches[-1].group(1)).strip()
    return raw[:80]


def extract_bpde_line_pdf_evidence(
    dce_bundle: Optional[Dict[str, Any]],
    *,
    ref: str,
    designation: str,
    unit: Optional[str] = None,
    qty: Optional[float] = None,
    max_excerpts: int = 8,
    snippet_chars: int = 1100,
) -> Dict[str, Any]:
    """Deterministically pull the highest-relevance VERBATIM excerpts from DCE files for ONE BPDE line."""
    files = list((dce_bundle or {}).get("files_included") or [])
    line_kws = _tokenize_line_keywords(designation)
    # Also boost exact bigrams like "portail internet" or "portail intranet"
    desig_low = (designation or "").lower()
    bigrams: List[str] = []
    words = [w for w in re.sub(r"[^a-zA-ZÀ-ÿ0-9]+", " ", desig_low).split() if len(w) >= 3]
    for i in range(len(words) - 1):
        bg = f"{words[i]} {words[i + 1]}"
        if words[i] not in _STOPWORDS_FR or words[i + 1] not in _STOPWORDS_FR:
            bigrams.append(bg)
    bigrams = bigrams[:8]

    candidates: List[Tuple[int, int, Dict[str, Any]]] = []
    combined_for_signals: List[str] = []
    seq = 0

    for f in files[:12]:
        fname = str(f.get("filename") or "piece")
        txt = str(f.get("text") or "").strip()
        if not txt:
            continue
        combined_for_signals.append(txt[:20000])
        fn_low = fname.lower()
        file_bonus = 4 if "cps" in fn_low else (3 if any(k in fn_low for k in ("rc", "bpde", "bpu", "détail", "detail", "xlsx")) else 1)

        capped = txt[:100000]
        step = max(400, snippet_chars - 220)
        for start in range(0, len(capped), step):
            win = capped[start : start + snippet_chars].strip()
            if len(win) < 50:
                continue
            w_low = win.lower()
            matched_line = [kw for kw in line_kws if kw in w_low]
            matched_bg = [bg for bg in bigrams if bg in w_low]
            matched_cross = [ct for ct in _CROSS_CUTTING_TERMS if ct in w_low]
            matched_admin = [at for at in _BOILERPLATE_ADMIN_TERMS if at in w_low]
            # Must hit at least one line keyword OR bigram OR strong cross-cutting term (profiles/warranty)
            if not matched_line and not matched_bg and len(matched_cross) < 2:
                continue
            admin_penalty = 5 if (matched_admin and not matched_bg and len(matched_line) < 2) else 0
            score = (
                file_bonus
                + len(matched_bg) * 8
                + len(matched_line) * 4
                + min(6, len(matched_cross)) * 2
                - admin_penalty
            )
            if score <= 0:
                continue
            article = _find_nearest_article(capped, start)
            clean_snip = re.sub(r"[ \t]+", " ", win).strip()
            candidates.append((
                score,
                seq,
                {
                    "file": fname,
                    "article": article,
                    "snippet": clean_snip,
                    "matched_terms": (matched_bg + matched_line + matched_cross[:2])[:6],
                    "relevance_score": score,
                },
            ))
            seq += 1

    # Deduplicate overlapping snippets from the same file keeping highest score
    chosen: List[Dict[str, Any]] = []
    seen_prefixes = set()
    for _, _, item in sorted(candidates, key=lambda x: (-x[0], x[1])):
        prefix = f"{item['file']}:{item['snippet'][:90].lower()}"
        if prefix in seen_prefixes:
            continue
        # Require some diversity across files (at most 4 from same file if others exist)
        same_file = sum(1 for c in chosen if c["file"] == item["file"])
        if same_file >= 4 and len(chosen) < max_excerpts:
            continue
        seen_prefixes.add(prefix)
        chosen.append(item)
        if len(chosen) >= max_excerpts:
            break

    return {
        "ref": ref,
        "designation": designation,
        "unit": unit,
        "qty": qty,
        "files_scanned": [str(f.get("filename") or "piece") for f in files[:12] if str(f.get("text") or "").strip()],
        "total_matches": len(candidates),
        "keywords_used": (bigrams[:3] + line_kws[:5])[:6],
        "excerpts": chosen,
        "contract_signals": _extract_contract_signals("\n".join(combined_for_signals)),
    }


BPDE_LINE_ANALYZE_SYSTEM_PROMPT = """Tu es un ingénieur chiffreur senior en marchés publics marocains (AO & BDC).
MISSION : Analyser UNE SEULE ligne du BPDE à partir UNIQUEMENT des extraits PDF fournis (CPS, RC, Avis, BPDE).
RÈGLES ANTI-HALLUCINATION STRICTES :
1. Cite uniquement des exigences réellement présentes dans les extraits (`requirements` avec `source_file` et `article`).
2. Si un élément indispensable au chiffrage (nombre d'utilisateurs, charge exacte, hébergement, licences tierces, quantités détaillées, périmètre fonctionnel) est ABSENT des extraits, mets-le honnêtement dans `missing_from_pdf`. N'invente JAMAIS.
3. Ne fais AUCUN calcul monétaire total final. Décompose l'effort en tâches concrètes (`wbs_tasks`) en Jours-Hommes (`min_jh`, `likely_jh`, `max_jh`) UNIQUEMENT pour les prestations/services/développement (`EFFORT_WBS`), en calibrant selon `scale_tier` (`BDC_LEAN` vs `AO_STANDARD` / `AO_ENTERPRISE`) et en assignant à chaque tâche sa spécialité exacte (`role_specialty` dans `allowed_role_specialties`), `seniority` (`junior|confirmed|senior|principal_expert`) et `sourcing_mode` (`INTERNAL_LOADED|EXTERNAL_FREELANCE|PARTNER_SUBCONTRACT`).
   - ATTENTION : si `unit` est `"Jours*Hommes"` / `"J/H"` / `"Jour"` et `qty > 1`, laisse `wbs_tasks: []`, NE devine AUCUN montant en DH, et remplis `daily_profile_spec` (`role_specialty`, `seniority`, `sourcing_mode`, `certifications`, `pdf_basis`) afin que Python calcule le TJM exact depuis la grille tarifaire.
   - Si `unit` est `"Ensemble"` / `"Forfait"` / `qty == 1`, décompose en tâches `wbs_tasks` couvrant tout ce que le CPS demande réellement (cadrage, build, sécurité/conformité, recette, déploiement/formation, gouvernance/PMO, garantie/réversibilité).
4. Pour les fournitures/licences/médias/main-d'œuvre (`SKU_HARDWARE`, `SAAS_LICENSE`, `AD_MEDIA_SPEND`, `LABOR_FTE_FLOOR`, `PER_DIEM_UNIT`), renseigne `unit_estimate_ht` pour **1 unité BPDE** (coût d'achat HT grossiste/canal B2B, pas le prix de vente).
5. Retourne UNIQUEMENT un JSON valide (aucun markdown autour, aucune valeur d'exemple recopiée) :
{
  "archetype": "EFFORT_WBS|SKU_HARDWARE|SAAS_LICENSE|AD_MEDIA_SPEND|LABOR_FTE_FLOOR|PER_DIEM_UNIT|WORKS_SDP",
  "scope_summary": "2 phrases claires en français simple résumant ce que demandent les PDF pour cette ligne.",
  "required_cps_profiles": [
    {"title_verbatim": "string", "role_specialty": "string", "seniority": "junior|confirmed|senior|principal_expert", "certifications": ["string"], "sourcing_mode": "INTERNAL_LOADED|EXTERNAL_FREELANCE|PARTNER_SUBCONTRACT"}
  ],
  "daily_profile_spec": {"role_specialty": "string|null", "seniority": "junior|confirmed|senior|principal_expert|null", "sourcing_mode": "INTERNAL_LOADED|EXTERNAL_FREELANCE|PARTNER_SUBCONTRACT|null", "certifications": ["string"], "pdf_basis": "string|null"},
  "requirements": [
    {"source_file": "string", "article": "string", "requirement": "string"}
  ],
  "wbs_tasks": [
    {"task": "string", "phase": "cadrage|build|security_compliance|qa_recette|deploy_training|governance_pmo|warranty_reversibility", "role_specialty": "string", "seniority": "junior|confirmed|senior|principal_expert", "profile": "junior|confirmed|senior|lead", "sourcing_mode": "INTERNAL_LOADED|EXTERNAL_FREELANCE|PARTNER_SUBCONTRACT", "min_jh": "number", "likely_jh": "number", "max_jh": "number", "pdf_basis": "string"}
  ],
  "unit_estimate_ht": {"min": "number|null", "base": "number|null", "max": "number|null", "rationale": "string"},
  "hidden_cost_flags": ["string"],
  "missing_from_pdf": ["string"],
  "confidence": "HIGH|MEDIUM|LOW"
}"""


def _parse_json_obj(raw_text: str) -> Dict[str, Any]:
    txt = (raw_text or "").strip()
    if not txt:
        return {}
    m = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", txt, re.IGNORECASE)
    if m:
        txt = m.group(1)
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        m2 = re.search(r"(\{[\s\S]*\})", txt)
        if m2:
            try:
                obj = json.loads(m2.group(1))
                return obj if isinstance(obj, dict) else {}
            except Exception:
                pass
    return {}


def classify_service_billing_archetype(
    designation: str,
    unit: Optional[str] = None,
    qty: Optional[float] = None,
    combined_text: str = "",
) -> str:
    """Classify an IT/service BPDE line into its real billing/costing archetype."""
    u = (unit or "").strip().lower()
    des = (designation or "").strip().lower()
    blob = f"{des}\n{(combined_text or '')[:6000].lower()}"

    if re.search(r"\b(j\s*/\s*h|jh|jour(?:s)?[\s\-*]+homme(?:s)?|h\s*/\s*j|mois[\s\-/]*homme|homme[\s\-/]*mois)\b", u):
        return "regie_fte"
    if re.search(r"(tma|tierce\s+maintenance|maintenance\s+[ée]volutive|maintenance\s+corrective|mco|volet\s+[ée]volutif|volets?\s+[ée]volutifs?\s+et\s+correctifs?)", blob):
        return "tma_corrective_evolutive"
    if re.search(r"(audit|diagnostic|sch[ée]ma\s+directeur|[ée]tude\s+technique|conseil|assistance\s+[àa]\s+ma[îi]trise\s+d['’]ouvrage|amoa|formation\s+des)", des):
        return "audit_study"
    if re.search(r"(mise\s+[àa]\s+disposition|r[ée]sident|r[ée]gie|renfort\s+d['’][ée]quipe)", des):
        return "regie_fte"
    return "forfait_project"


def compute_loaded_moroccan_tjm_grid(
    base_grid: Optional[Dict[str, float]] = None,
    *,
    utilization_rate: float = 1.0,
    overhead_pct: float = 0.0,
) -> Dict[str, float]:
    """Adjust base salary÷20 TJM grid for real productive utilization (e.g. 0.75) and overhead."""
    util = max(0.45, min(1.0, float(_safe_float(utilization_rate, 1.0) or 1.0)))
    ov = max(0.0, min(0.60, float(_safe_float(overhead_pct, 0.0) or 0.0)))
    grid = dict(DEFAULT_MOROCCAN_TJM_GRID_HT)
    if isinstance(base_grid, dict):
        for k in ("junior", "confirmed", "senior", "lead"):
            v = _safe_float(base_grid.get(k), None)
            if v and v > 0:
                grid[k] = float(v)
    mult = (1.0 / util) * (1.0 + ov)
    return {k: round(v * mult, 2) for k, v in grid.items()}


def extract_default_sizing_drivers(
    service_archetype: str,
    contract_signals: Optional[Dict[str, Any]] = None,
    *,
    designation: str = "",
    unit: Optional[str] = None,
    qty: float = 1.0,
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Build explicit editable sizing drivers and tag each as 'CPS' (extracted) or 'ASSUMPTION'."""
    sig = contract_signals or {}
    sources: Dict[str, str] = {}

    if sig.get("duration_months"):
        duration_months = max(1, min(60, int(sig["duration_months"])))
        sources["duration_months"] = "CPS"
    else:
        duration_months = 12 if service_archetype == "tma_corrective_evolutive" else 3
        sources["duration_months"] = "ASSUMPTION"

    if sig.get("is_24_7"):
        sla_tier = "24_7"
        sources["sla_tier"] = "CPS"
    elif sig.get("sla_hours") and int(sig["sla_hours"]) <= 4:
        sla_tier = "4h"
        sources["sla_tier"] = "CPS"
    else:
        sla_tier = "standard"
        sources["sla_tier"] = "CPS" if sig.get("sla_hours") else "ASSUMPTION"

    if sig.get("tickets_per_month"):
        tickets_per_month = max(1, min(500, int(sig["tickets_per_month"])))
        sources["tickets_per_month"] = "CPS"
    else:
        tickets_per_month = 8
        sources["tickets_per_month"] = "ASSUMPTION"

    if sig.get("explicit_jh_cap"):
        evolutive_jh = max(5, min(2000, int(sig["explicit_jh_cap"])))
        sources["evolutive_jh"] = "CPS"
    elif service_archetype == "regie_fte" and qty > 1:
        evolutive_jh = int(round(qty))
        sources["evolutive_jh"] = "CPS"
    else:
        evolutive_jh = 50 if service_archetype == "tma_corrective_evolutive" else 40
        sources["evolutive_jh"] = "ASSUMPTION"

    if sig.get("app_count"):
        app_count = max(1, min(20, int(sig["app_count"])))
        sources["app_count"] = "CPS"
    else:
        app_count = 1
        sources["app_count"] = "ASSUMPTION"

    drivers: Dict[str, Any] = {
        "duration_months": duration_months,
        "complexity": "M",
        "sla_tier": sla_tier,
        "app_count": app_count,
        "tickets_per_month": tickets_per_month,
        "evolutive_jh": evolutive_jh,
        "module_count": 4,
        "integration_count": 2,
        "include_transition": service_archetype == "tma_corrective_evolutive",
        "include_reversibility": bool(sig.get("has_reversibility", False)),
        "include_warranty": bool(sig.get("warranty_months", 0) >= 6),
        "include_training": bool(sig.get("mentions_training", False)),
        "utilization_rate": 0.78,
        "overhead_pct": 0.12,
        "risk_buffer_pct": 0.15,
    }
    sources.setdefault("complexity", "ASSUMPTION")
    sources.setdefault("module_count", "ASSUMPTION")
    sources.setdefault("integration_count", "ASSUMPTION")
    if sig.get("has_reversibility"):
        sources["include_reversibility"] = "CPS"
    if sig.get("warranty_months"):
        sources["include_warranty"] = "CPS"
    if sig.get("mentions_training"):
        sources["include_training"] = "CPS"
    return drivers, sources


def _make_pert_task(
    task: str,
    profile: str,
    likely_jh: float,
    *,
    low_ratio: float = 0.75,
    high_ratio: float = 1.45,
    basis_type: str = "PARAMETRIC",
    pdf_basis: str = "",
) -> Dict[str, Any]:
    m = round(max(0.5, float(likely_jh)), 1)
    o = round(max(0.5, m * low_ratio), 1)
    p = round(max(m + 0.5, m * high_ratio), 1)
    return {
        "task": task,
        "profile": profile if profile in _VALID_PROFILES else "confirmed",
        "min_jh": o,
        "likely_jh": m,
        "max_jh": p,
        "basis_type": basis_type,
        "pdf_basis": pdf_basis or None,
    }


def build_parametric_wbs(
    service_archetype: str,
    drivers: Dict[str, Any],
    *,
    driver_sources: Optional[Dict[str, str]] = None,
    contract_signals: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Deterministic, zero-drift WBS builder with locked profile mix & PERT bands."""
    d_src = driver_sources or {}
    sig = contract_signals or {}
    arch = service_archetype if service_archetype in _VALID_SERVICE_ARCHETYPES else "forfait_project"
    comp = _COMPLEXITY_MULT.get(str(drivers.get("complexity") or "M").upper(), 1.0)
    sla_key = str(drivers.get("sla_tier") or "standard").lower()
    sla_mult = _SLA_MULT.get(sla_key, 1.0)
    months = max(1, min(60, int(_safe_float(drivers.get("duration_months"), 12) or 12)))
    apps = max(1, min(20, int(_safe_float(drivers.get("app_count"), 1) or 1)))
    tickets_mo = max(0, min(500, int(_safe_float(drivers.get("tickets_per_month"), 8) or 8)))
    evo_jh = max(0.0, float(_safe_float(drivers.get("evolutive_jh"), 40) or 40))
    modules = max(1, min(40, int(_safe_float(drivers.get("module_count"), 4) or 4)))
    integrations = max(0, min(20, int(_safe_float(drivers.get("integration_count"), 2) or 2)))

    tasks: List[Dict[str, Any]] = []
    if arch == "tma_corrective_evolutive":
        if drivers.get("include_transition", True):
            trans_jh = round((6.0 + 3.0 * apps) * comp, 1)
            tasks.append(_make_pert_task(
                "Transition-in : audit du code, environnements & prise en main",
                "senior",
                trans_jh,
                low_ratio=0.75,
                high_ratio=1.50,
                basis_type="PARAMETRIC",
                pdf_basis=f"{apps} app(s) × prise en main",
            ))
        if tickets_mo > 0:
            corr_jh = round(months * tickets_mo * 0.35 * comp * sla_mult, 1)
            b_type = "CPS" if (d_src.get("duration_months") == "CPS" and d_src.get("tickets_per_month") == "CPS") else "ASSUMPTION"
            tasks.append(_make_pert_task(
                f"MCO & Maintenance corrective ({months} mois, ~{tickets_mo} tickets/mois, SLA {sla_key})",
                "confirmed",
                corr_jh,
                low_ratio=0.65,
                high_ratio=1.60,
                basis_type=b_type,
                pdf_basis=f"{months}m × {tickets_mo} tk/m × 0.35j × {sla_mult} SLA",
            ))
        if evo_jh > 0:
            evo_b_type = "CPS" if d_src.get("evolutive_jh") == "CPS" else "ASSUMPTION"
            tasks.append(_make_pert_task(
                "Volet évolutif — cadrage, conception & revue d'architecture (12%)",
                "senior",
                max(2.0, evo_jh * 0.12),
                low_ratio=0.80,
                high_ratio=1.35,
                basis_type="PARAMETRIC",
                pdf_basis="Ratio standard 12% du build évolutif",
            ))
            tasks.append(_make_pert_task(
                "Volet évolutif — développement & intégration (enveloppe build)",
                "confirmed",
                evo_jh,
                low_ratio=0.75 if evo_b_type == "ASSUMPTION" else 0.90,
                high_ratio=1.50 if evo_b_type == "ASSUMPTION" else 1.20,
                basis_type=evo_b_type,
                pdf_basis="Enveloppe JH évolutif (CPS)" if evo_b_type == "CPS" else "Hypothèse JH évolutif à confirmer",
            ))
            tasks.append(_make_pert_task(
                "QA, tests de non-régression & recette (22%)",
                "confirmed",
                max(2.0, evo_jh * 0.22),
                low_ratio=0.80,
                high_ratio=1.40,
                basis_type="PARAMETRIC",
                pdf_basis="Ratio standard 22% du build",
            ))
            tasks.append(_make_pert_task(
                "Déploiement, CI/CD, mise en production & doc (8%)",
                "senior",
                max(1.5, evo_jh * 0.08),
                low_ratio=0.80,
                high_ratio=1.35,
                basis_type="PARAMETRIC",
                pdf_basis="Ratio standard 8% du build",
            ))
        # Governance / COPIL scales with duration
        gov_jh = round(max(2.0, months * 0.75), 1)
        tasks.append(_make_pert_task(
            f"Pilotage, COPIL mensuel & reporting SLA ({months} mois)",
            "lead",
            gov_jh,
            low_ratio=0.80,
            high_ratio=1.30,
            basis_type="PARAMETRIC",
            pdf_basis="0.75 JH/mois de gouvernance",
        ))
        if drivers.get("include_reversibility"):
            tasks.append(_make_pert_task(
                "Réversibilité & transfert de compétences",
                "senior",
                round(max(4.0, 3.0 * apps * comp), 1),
                low_ratio=0.75,
                high_ratio=1.40,
                basis_type="CPS" if sig.get("has_reversibility") else "PARAMETRIC",
                pdf_basis="Clause de réversibilité CPS" if sig.get("has_reversibility") else "Option réversibilité",
            ))
    elif arch == "audit_study":
        base_study = round((10.0 + 3.0 * apps) * comp, 1)
        tasks = [
            _make_pert_task("Cadrage, collecte documentaire & entretiens", "lead", base_study * 0.25, basis_type="PARAMETRIC", pdf_basis="25% charge étude"),
            _make_pert_task("Diagnostic & analyse technique / fonctionnelle", "senior", base_study * 0.45, basis_type="PARAMETRIC", pdf_basis="45% charge étude"),
            _make_pert_task("Ateliers de restitution & plan d'action", "senior", base_study * 0.20, basis_type="PARAMETRIC", pdf_basis="20% charge étude"),
            _make_pert_task("Rédaction des livrables finaux", "confirmed", max(2.0, base_study * 0.15), basis_type="PARAMETRIC", pdf_basis="15% charge étude"),
        ]
    else:
        # forfait_project (or regie_fte fallback when WBS requested)
        build_jh = round((modules * 8.0 + integrations * 5.0) * comp, 1)
        tasks = [
            _make_pert_task("Cadrage fonctionnel, UX/UI & architecture", "senior", max(3.0, build_jh * 0.15), basis_type="PARAMETRIC", pdf_basis="Ratio 15% du build"),
            _make_pert_task(f"Développement ({modules} modules) & intégrations ({integrations})", "confirmed", build_jh, low_ratio=0.70, high_ratio=1.55, basis_type="ASSUMPTION", pdf_basis=f"{modules} mod. × 8j + {integrations} int. × 5j"),
            _make_pert_task("Sécurité, performance & revue de code", "senior", max(2.0, build_jh * 0.10), basis_type="PARAMETRIC", pdf_basis="Ratio 10% du build"),
            _make_pert_task("QA, tests & accompagnement recette", "confirmed", max(3.0, build_jh * 0.22), basis_type="PARAMETRIC", pdf_basis="Ratio 22% du build"),
            _make_pert_task("Déploiement, mise en production & documentation", "senior", max(2.0, build_jh * 0.08), basis_type="PARAMETRIC", pdf_basis="Ratio 8% du build"),
        ]
        if drivers.get("include_training"):
            tasks.append(_make_pert_task("Formation des utilisateurs & administrateurs", "confirmed", round(max(2.0, 2.0 * comp), 1), basis_type="CPS" if sig.get("mentions_training") else "PARAMETRIC", pdf_basis="Formation exigée CPS"))
        if drivers.get("include_warranty"):
            w_m = sig.get("warranty_months") or 12
            tasks.append(_make_pert_task(f"Réserve garantie corrective ({w_m} mois)", "confirmed", max(2.0, build_jh * 0.10), low_ratio=0.50, high_ratio=1.60, basis_type="CPS" if sig.get("warranty_months") else "PARAMETRIC", pdf_basis=f"Ratio 10% build · garantie {w_m}m"))
    return tasks


def evaluate_costing_sanity_checks(
    *,
    total_jh_min: float,
    total_jh_base: float,
    total_jh_max: float,
    senior_share_pct: float,
    confidence: str,
    contract_signals: Optional[Dict[str, Any]] = None,
    sizing_drivers: Optional[Dict[str, Any]] = None,
    missing_from_pdf: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    """Deterministic engineering sanity checks on effort, profile mix, spread & feasibility."""
    checks: List[Dict[str, str]] = []
    sig = contract_signals or {}
    drv = sizing_drivers or {}

    if total_jh_min > 0 and (total_jh_max / total_jh_min) >= 2.0:
        checks.append({
            "code": "wide_spread",
            "severity": "warning",
            "message": f"Forte incertitude : fourchette max/min = {total_jh_max / total_jh_min:.1f}×. Demander éclaircissement écrit ou provisionner P80.",
        })

    months = _safe_float(drv.get("duration_months") or sig.get("duration_months"), None)
    if months and months >= 3 and total_jh_base > 0:
        fte = total_jh_base / (months * 20.0)
        if fte < 0.35:
            checks.append({
                "code": "low_fte_density",
                "severity": "info",
                "message": f"Densité faible ({fte:.2f} ETP sur {int(months)} mois) — vérifier si le CPS exige une présence dédiée / sur site.",
            })
        elif fte > 4.0:
            checks.append({
                "code": "high_fte_density",
                "severity": "warning",
                "message": f"Charge lourde ({fte:.1f} ETP sur {int(months)} mois) — vérifier la capacité de staffing et le délai d'exécution.",
            })

    if total_jh_base >= 15:
        if senior_share_pct > 50.0:
            checks.append({
                "code": "heavy_senior_mix",
                "severity": "warning",
                "message": f"Mix Senior/Lead élevé ({senior_share_pct:.0f}%) — risque de sur-chiffrage si les tâches de dev sont exécutables en Confirmé.",
            })
        elif senior_share_pct < 10.0:
            checks.append({
                "code": "light_senior_mix",
                "severity": "warning",
                "message": f"Encadrement Senior/Lead faible ({senior_share_pct:.0f}%) — sous-risque qualité/architecture.",
            })

    missing_cnt = len(missing_from_pdf or [])
    if missing_cnt >= 2 or confidence == "LOW":
        checks.append({
            "code": "low_confidence_gate",
            "severity": "danger",
            "message": f"Confiance faible ({missing_cnt} donnée(s) manquante(s) dans le PDF) : ne pas soumettre un forfait ferme sur la valeur moyenne seule — utiliser P80 + réserve risque.",
        })
    return checks


def compute_line_plan_totals(
    plan: Dict[str, Any],
    *,
    qty: float = 1.0,
    tjm_grid: Optional[Dict[str, float]] = None,
    utilization_rate: Optional[float] = None,
    overhead_pct: Optional[float] = None,
    risk_buffer_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """Deterministically calculate PERT (O/E/P/P80/P90) unit & line HT totals in Python."""
    if utilization_rate is not None or overhead_pct is not None:
        grid = compute_loaded_moroccan_tjm_grid(
            tjm_grid,
            utilization_rate=utilization_rate if utilization_rate is not None else 1.0,
            overhead_pct=overhead_pct if overhead_pct is not None else 0.0,
        )
    else:
        grid = dict(DEFAULT_MOROCCAN_TJM_GRID_HT)
        if isinstance(tjm_grid, dict):
            for k in ("junior", "confirmed", "senior", "lead"):
                v = _safe_float(tjm_grid.get(k), None)
                if v and v > 0:
                    grid[k] = float(v)

    eff_qty = qty if (qty and qty > 0) else 1.0
    raw_tasks = list(plan.get("wbs_tasks") or [])
    tasks_out: List[Dict[str, Any]] = []
    sum_min = sum_base = sum_max = 0.0
    total_jh_min = total_jh_base = total_jh_max = 0.0
    pert_jh_sum = 0.0
    pert_ht_sum = 0.0
    pert_var_ht_sum = 0.0
    senior_jh_sum = 0.0

    from src.engine.v3.rate_cards import resolve_specialist_tjm_ht

    rate_warnings_all: List[str] = []
    for wt in raw_tasks[:12]:
        if not isinstance(wt, dict):
            continue
        role_spec = str(wt.get("role_specialty") or "").strip().lower() or None
        src_mode = str(wt.get("sourcing_mode") or "INTERNAL_LOADED").strip().upper()
        phase_val = str(wt.get("phase") or "").strip().lower() or None
        rate_src = "LEGACY_4TIER_GRID"
        task_warns: List[str] = []
        if role_spec:
            raw_sen = str(wt.get("seniority") or wt.get("profile") or "confirmed").strip().lower()
            spec_res = resolve_specialist_tjm_ht(
                role_spec,
                raw_sen,
                src_mode,
                required_certifications=wt.get("certifications"),
                utilization_rate=utilization_rate if utilization_rate is not None else 0.78,
                overhead_pct=overhead_pct if overhead_pct is not None else 0.12,
            )
            prof = spec_res["seniority"]
            src_mode = spec_res["sourcing_mode"]
            tjm = float(spec_res["tjm_ht"])
            rate_src = spec_res["source"]
            task_warns = list(spec_res["warnings"])
            rate_warnings_all.extend(task_warns)
        else:
            prof = str(wt.get("profile") or "confirmed").strip().lower()
            if prof not in _VALID_PROFILES:
                prof = "confirmed"
            tjm = float(grid[prof])
        min_jh = max(0.0, float(_safe_float(wt.get("min_jh"), 0.0) or 0.0))
        lik_jh = max(min_jh, float(_safe_float(wt.get("likely_jh"), min_jh) or min_jh))
        max_jh = max(lik_jh, float(_safe_float(wt.get("max_jh"), lik_jh) or lik_jh))
        pert_jh = (min_jh + 4.0 * lik_jh + max_jh) / 6.0
        sigma_jh = (max_jh - min_jh) / 6.0
        low_ht = round(min_jh * tjm, 2)
        base_ht = round(lik_jh * tjm, 2)
        high_ht = round(max_jh * tjm, 2)
        pert_ht = round(pert_jh * tjm, 2)
        sigma_ht = sigma_jh * tjm

        sum_min += low_ht
        sum_base += base_ht
        sum_max += high_ht
        total_jh_min += min_jh
        total_jh_base += lik_jh
        total_jh_max += max_jh
        pert_jh_sum += pert_jh
        pert_ht_sum += pert_ht
        pert_var_ht_sum += sigma_ht * sigma_ht
        if prof in ("senior", "lead", "principal_expert"):
            senior_jh_sum += lik_jh

        basis_type = str(wt.get("basis_type") or "").upper()
        if basis_type not in ("CPS", "PARAMETRIC", "ASSUMPTION"):
            basis_type = "CPS" if wt.get("pdf_basis") else "ASSUMPTION"

        tasks_out.append({
            "task": str(wt.get("task") or "Tâche")[:160],
            "profile": prof,
            "role_specialty": role_spec,
            "sourcing_mode": src_mode,
            "phase": phase_val,
            "min_jh": round(min_jh, 1),
            "likely_jh": round(lik_jh, 1),
            "max_jh": round(max_jh, 1),
            "pert_jh": round(pert_jh, 1),
            "tjm_ht": tjm,
            "low_ht": low_ht,
            "base_ht": base_ht,
            "high_ht": high_ht,
            "pert_ht": pert_ht,
            "basis_type": basis_type,
            "rate_source": rate_src,
            "rate_warnings": task_warns,
            "pdf_basis": str(wt.get("pdf_basis") or "")[:120] or None,
        })

    conf = str(plan.get("confidence") or "MEDIUM").upper()
    rec_risk_pct = _CONF_RISK_BUFFER.get(conf, 0.15)
    applied_risk_pct = max(0.0, min(0.50, float(risk_buffer_pct))) if risk_buffer_pct is not None else 0.0

    if tasks_out and sum_base > 0:
        pert_sigma_ht = math.sqrt(pert_var_ht_sum)
        p80_ht = round(pert_ht_sum + 0.84 * pert_sigma_ht, 2)
        p90_ht = round(pert_ht_sum + 1.28 * pert_sigma_ht, 2)
        recommended_bid_ht = round(p80_ht * (1.0 + applied_risk_pct), 2)
        senior_share_pct = round((senior_jh_sum / total_jh_base) * 100.0, 1) if total_jh_base > 0 else 0.0
        blended_tjm_ht = round(sum_base / total_jh_base, 2) if total_jh_base > 0 else 0.0
        band_ratio = round(sum_max / sum_min, 2) if sum_min > 0 else None
        pu_min = round(sum_min / eff_qty, 2)
        pu_base = round(sum_base / eff_qty, 2)
        pu_max = round(sum_max / eff_qty, 2)
        sanity_checks = evaluate_costing_sanity_checks(
            total_jh_min=total_jh_min,
            total_jh_base=total_jh_base,
            total_jh_max=total_jh_max,
            senior_share_pct=senior_share_pct,
            confidence=conf,
            contract_signals=plan.get("contract_signals"),
            sizing_drivers=plan.get("sizing_drivers"),
            missing_from_pdf=plan.get("missing_from_pdf"),
        )
        return {
            **plan,
            "wbs_tasks": tasks_out,
            "total_jh_min": round(total_jh_min, 1),
            "total_jh_base": round(total_jh_base, 1),
            "total_jh_max": round(total_jh_max, 1),
            "pert_total_jh": round(pert_jh_sum, 1),
            "pert_total_ht": round(pert_ht_sum, 2),
            "pert_sigma_ht": round(pert_sigma_ht, 2),
            "p80_total_ht": p80_ht,
            "p90_total_ht": p90_ht,
            "recommended_bid_ht": recommended_bid_ht,
            "blended_tjm_ht": blended_tjm_ht,
            "senior_share_pct": senior_share_pct,
            "confidence_band_ratio": band_ratio,
            "risk_buffer_pct_recommended": rec_risk_pct,
            "risk_buffer_pct_applied": applied_risk_pct,
            "utilization_rate_applied": utilization_rate,
            "overhead_pct_applied": overhead_pct,
            "sanity_checks": sanity_checks,
            "pu_ht_min": pu_min,
            "pu_ht_base": pu_base,
            "pu_ht_max": pu_max,
            "line_total_min_ht": round(sum_min, 2),
            "line_total_base_ht": round(sum_base, 2),
            "line_total_max_ht": round(sum_max, 2),
            "tjm_grid_used": grid,
        }

    # Deterministic 3D rate-card pricing for J/H lines via `daily_profile_spec` (eliminates LLM MAD guessing!)
    dps = plan.get("daily_profile_spec") if isinstance(plan.get("daily_profile_spec"), dict) else None
    if dps and dps.get("role_specialty"):
        spec_res = resolve_specialist_tjm_ht(
            dps.get("role_specialty"),
            dps.get("seniority") or "senior",
            dps.get("sourcing_mode") or "INTERNAL_LOADED",
            required_certifications=dps.get("certifications"),
            utilization_rate=utilization_rate if utilization_rate is not None else 0.78,
            overhead_pct=overhead_pct if overhead_pct is not None else 0.12,
        )
        u_base = float(spec_res["tjm_ht"])
        u_min = round(u_base * 0.85, 2)
        u_max = round(u_base * 1.20, 2)
        return {
            **plan,
            "wbs_tasks": tasks_out,
            "daily_profile_resolved": spec_res,
            "total_jh_min": round(eff_qty, 1),
            "total_jh_base": round(eff_qty, 1),
            "total_jh_max": round(eff_qty, 1),
            "pu_ht_min": u_min,
            "pu_ht_base": u_base,
            "pu_ht_max": u_max,
            "line_total_min_ht": round(u_min * eff_qty, 2),
            "line_total_base_ht": round(u_base * eff_qty, 2),
            "line_total_max_ht": round(u_max * eff_qty, 2),
            "tjm_grid_used": grid,
        }

    ue = plan.get("unit_estimate_ht") if isinstance(plan.get("unit_estimate_ht"), dict) else {}
    u_base = max(0.0, float(_safe_float(ue.get("base"), 0.0) or 0.0))
    u_min = max(0.0, float(_safe_float(ue.get("min"), u_base * 0.85) or (u_base * 0.85)))
    u_max = max(u_base, float(_safe_float(ue.get("max"), u_base * 1.2) or (u_base * 1.2)))
    if u_min > u_base and u_base > 0:
        u_min = round(u_base * 0.85, 2)
    return {
        **plan,
        "wbs_tasks": tasks_out,
        "total_jh_min": 0.0,
        "total_jh_base": 0.0,
        "total_jh_max": 0.0,
        "pert_total_jh": 0.0,
        "pert_total_ht": round(u_base * eff_qty, 2) if u_base > 0 else None,
        "pert_sigma_ht": 0.0,
        "p80_total_ht": round(u_max * eff_qty, 2) if u_base > 0 else None,
        "p90_total_ht": round(u_max * eff_qty, 2) if u_base > 0 else None,
        "recommended_bid_ht": round(u_max * eff_qty * (1.0 + applied_risk_pct), 2) if u_base > 0 else None,
        "blended_tjm_ht": 0.0,
        "senior_share_pct": 0.0,
        "confidence_band_ratio": round(u_max / u_min, 2) if u_min > 0 else None,
        "risk_buffer_pct_recommended": rec_risk_pct,
        "risk_buffer_pct_applied": applied_risk_pct,
        "sanity_checks": [],
        "pu_ht_min": round(u_min, 2) if u_base > 0 else None,
        "pu_ht_base": round(u_base, 2) if u_base > 0 else None,
        "pu_ht_max": round(u_max, 2) if u_base > 0 else None,
        "line_total_min_ht": round(u_min * eff_qty, 2) if u_base > 0 else None,
        "line_total_base_ht": round(u_base * eff_qty, 2) if u_base > 0 else None,
        "line_total_max_ht": round(u_max * eff_qty, 2) if u_base > 0 else None,
        "tjm_grid_used": grid,
    }


def compute_parametric_bpde_line_plan(
    *,
    ref: str,
    designation: str,
    unit: Optional[str],
    qty: float,
    service_archetype: Optional[str] = None,
    drivers: Optional[Dict[str, Any]] = None,
    contract_signals: Optional[Dict[str, Any]] = None,
    existing_plan: Optional[Dict[str, Any]] = None,
    tjm_grid: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Zero-LLM deterministic recalculation of a service BPDE line from explicit sizing drivers."""
    sig = contract_signals or (existing_plan.get("contract_signals") if isinstance(existing_plan, dict) else None) or {}
    arch = (service_archetype or "").strip().lower()
    if arch not in _VALID_SERVICE_ARCHETYPES:
        arch = classify_service_billing_archetype(designation, unit, qty, json.dumps(sig, ensure_ascii=False))
    def_drv, d_src = extract_default_sizing_drivers(arch, sig, designation=designation, unit=unit, qty=qty)
    merged_drv = {**def_drv, **(drivers or {})}
    if isinstance(existing_plan, dict) and isinstance(existing_plan.get("driver_sources"), dict):
        for k, v in existing_plan["driver_sources"].items():
            if k not in (drivers or {}):
                d_src[k] = v
    for k in (drivers or {}):
        d_src[k] = "USER"

    tasks = build_parametric_wbs(arch, merged_drv, driver_sources=d_src, contract_signals=sig)
    missing = list((existing_plan or {}).get("missing_from_pdf") or [])
    conf = str((existing_plan or {}).get("confidence") or "MEDIUM").upper()
    assumed_cnt = sum(1 for v in d_src.values() if v == "ASSUMPTION")
    if assumed_cnt >= 3 and len(missing) >= 2:
        conf = "LOW"
    elif assumed_cnt == 0 and len(missing) == 0:
        conf = "HIGH"

    util = _safe_float(merged_drv.get("utilization_rate"), None)
    ov = _safe_float(merged_drv.get("overhead_pct"), None)
    risk = _safe_float(merged_drv.get("risk_buffer_pct"), None)

    plan_base: Dict[str, Any] = {
        **(existing_plan or {}),
        "ref": ref,
        "designation": designation,
        "unit": unit,
        "qty": qty,
        "archetype": "EFFORT_WBS",
        "service_archetype": arch,
        "sizing_drivers": merged_drv,
        "driver_sources": d_src,
        "contract_signals": sig,
        "wbs_tasks": tasks,
        "estimation_mode": "PARAMETRIC_ZERO_LLM",
        "confidence": conf,
        "missing_from_pdf": missing,
    }
    return compute_line_plan_totals(
        plan_base,
        qty=qty,
        tjm_grid=tjm_grid,
        utilization_rate=util,
        overhead_pct=ov,
        risk_buffer_pct=risk,
    )


def anchor_line_plan_to_supplier_quotes(
    plan: Optional[Dict[str, Any]],
    supplier_quotes: Optional[List[Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    """Deterministically anchor a non-WBS supply/hardware line plan to live verified Moroccan supplier quotes.

    Priority:
      1. User-selected (`is_selected=True`) quote's HT price
      2. Median of `exact` match quotes
      3. Median of all valid HT quotes
    Never alters service/WBS plans (`wbs_tasks` non-empty).
    """
    if not isinstance(plan, dict) or not supplier_quotes:
        return plan
    if plan.get("wbs_tasks"):
        return plan

    valid = []
    for q in supplier_quotes:
        if not isinstance(q, dict):
            continue
        ht = _safe_float(q.get("price_ht_normalized") or q.get("unit_ht_mad"), 0.0)
        if ht and ht > 0:
            valid.append({**q, "_ht": float(ht)})
    if not valid:
        return plan

    def _median(vals: List[float]) -> float:
        s = sorted(vals)
        n = len(s)
        return s[n // 2] if n % 2 == 1 else (s[n // 2 - 1] + s[n // 2]) / 2.0

    selected = next((q for q in valid if q.get("is_selected")), None)
    exacts = [q for q in valid if str(q.get("match_type") or "").lower() == "exact"]

    if selected is not None:
        base_ht = round(selected["_ht"])
        pool = [q["_ht"] for q in (exacts if exacts else valid)]
        lo_ht = round(min(pool + [base_ht]))
        hi_ht = round(max(pool + [base_ht]))
        sup = str(selected.get("supplier_name") or "Fournisseur")
        mref = str(selected.get("model_ref") or selected.get("query_ref") or "")
        rationale = f"Ancré sur la référence retenue ({sup}{(' · ' + mref) if mref else ''}) : {base_ht:,} DH HT (fourchette marché Maroc : {lo_ht:,} – {hi_ht:,} DH HT).".replace(",", " ")
    elif exacts:
        pool = [q["_ht"] for q in exacts]
        base_ht = round(_median(pool))
        lo_ht = round(min(pool))
        hi_ht = round(max(pool))
        rationale = f"Ancré sur la médiane de {len(exacts)} offre(s) exacte(s) Maroc vérifiée(s) : {base_ht:,} DH HT ({lo_ht:,} – {hi_ht:,} DH HT).".replace(",", " ")
    else:
        pool = [q["_ht"] for q in valid]
        base_ht = round(_median(pool))
        lo_ht = round(min(pool))
        hi_ht = round(max(pool))
        rationale = f"Ancré sur la médiane de {len(valid)} référence(s) Maroc vérifiée(s) : {base_ht:,} DH HT ({lo_ht:,} – {hi_ht:,} DH HT).".replace(",", " ")

    out = dict(plan)
    qty = _safe_float(out.get("qty"), 1.0) or 1.0
    out["unit_estimate_ht"] = {
        "min": lo_ht,
        "base": base_ht,
        "max": hi_ht,
        "rationale": rationale,
        "anchored_to_supplier_quotes": True,
    }
    out["pu_ht_min"] = lo_ht
    out["pu_ht_base"] = base_ht
    out["pu_ht_max"] = hi_ht
    out["line_total_min_ht"] = round(lo_ht * qty, 2)
    out["line_total_base_ht"] = round(base_ht * qty, 2)
    out["line_total_max_ht"] = round(hi_ht * qty, 2)
    return out


async def analyze_bpde_line_from_pdfs(
    *,
    ref: str,
    designation: str,
    unit: Optional[str],
    qty: float,
    excerpts: List[Dict[str, Any]],
    title: str = "",
    source_type: str = "ao",
    sector: str = "",
    estimation_mad: Optional[float] = None,
    supplier_quotes: Optional[List[Dict[str, Any]]] = None,
    config: Optional[Dict[str, Any]] = None,
    stage_caller: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Run fast PDF-grounded breakdown for a single BPDE line and compute deterministic HT totals."""
    from src.engine.v3.pipeline import _call_gemini_stage
    from src.engine.v3.rate_cards import ROLE_SPECIALTIES, classify_tender_scale_tier

    cfg = config or {}
    tjm_grid = _resolve_tjm_grid(cfg)
    model = str(cfg.get("v3_stage2_model") or cfg.get("default_model") or "gemini-3.5-flash-lite")
    caller = stage_caller or _call_gemini_stage

    excerpts_block = "\n\n".join(
        f"--- [{ex.get('file')}] {ex.get('article') or ''} ---\n{ex.get('snippet')}"
        for ex in (excerpts or [])[:6]
        if str(ex.get("snippet") or "").strip()
    ) or "(Aucun extrait PDF correspondant trouvé dans le dossier.)"

    scale_info = classify_tender_scale_tier(
        source_type=source_type,
        estimation_mad=estimation_mad,
        dce_text=excerpts_block,
    )
    quotes_block = ""
    if supplier_quotes:
        q_lines = []
        for sq in supplier_quotes[:8]:
            ht_v = _safe_float(sq.get("price_ht_normalized") or sq.get("unit_ht_mad"), 0.0)
            if not ht_v or ht_v <= 0:
                continue
            tag = " [RETENU]" if sq.get("is_selected") else ""
            q_lines.append(
                f"- {sq.get('supplier_name') or 'Fournisseur'} | {sq.get('model_ref') or sq.get('query_ref') or '—'} "
                f"| match={sq.get('match_type') or 'exact'} | {round(ht_v)} DH HT{tag}"
            )
        if q_lines:
            quotes_block = (
                "\n\nPREUVES & DEVIS FOURNISSEURS MAROC (VÉRIFIÉS — À PRIORISER POUR `unit_estimate_ht` ; "
                "écarter toute équivalence non conforme aux exigences PDF) :\n" + "\n".join(q_lines)
            )

    user_payload = (
        f"PROCÉDURE : {source_type.upper()} | ÉCHELLE : {scale_info['scale_tier']} ({scale_info['label']})\n"
        f"SECTEUR : {sector or 'non précisé'}\n"
        f"APPEL D'OFFRES / BDC : {title}\n"
        f"SPÉCIALITÉS AUTORISÉES (`allowed_role_specialties`) : {', '.join(ROLE_SPECIALTIES)}\n"
        f"ÉQUIPE INTERNE TENANT : {', '.join(cfg.get('internal_roles') or []) or 'non renseignée'}\n"
        f"LIGNE BPDE À ANALYSER : {ref}\n"
        f"DÉSIGNATION : {designation}\n"
        f"UNITÉ : {unit or '—'}\n"
        f"QUANTITÉ : {qty:g}\n\n"
        f"EXTRAITS RÉELS DES PIÈCES PDF :\n{excerpts_block}{quotes_block}"
    )

    t0 = time.perf_counter()
    res = await asyncio.wait_for(
        caller(
            system_instruction=BPDE_LINE_ANALYZE_SYSTEM_PROMPT,
            user_payload=user_payload,
            model=model,
            max_output_tokens=2600,
            temperature=0.1,
            timeout_s=25,
            config=cfg,
        ),
        timeout=30,
    )
    lat_ms = int(res.get("latency_ms") or (time.perf_counter() - t0) * 1000)
    parsed = res.get("parsed") if isinstance(res.get("parsed"), dict) else _parse_json_obj(str(res.get("text") or ""))

    arch = str(parsed.get("archetype") or "EFFORT_WBS").upper()
    if arch not in _VALID_ARCHETYPES:
        arch = "EFFORT_WBS"

    conf = str(parsed.get("confidence") or "MEDIUM").upper()
    if conf not in ("HIGH", "MEDIUM", "LOW"):
        conf = "MEDIUM"
    missing_items = [str(x)[:180] for x in (parsed.get("missing_from_pdf") or [])[:6] if str(x).strip()]
    confidence_capped_reason: Optional[str] = None
    if not excerpts:
        conf = "LOW"
        confidence_capped_reason = "Aucun extrait PDF correspondant."
    elif len(missing_items) >= 2 and conf != "LOW":
        conf = "LOW"
        confidence_capped_reason = f"{len(missing_items)} données essentielles absentes du PDF."

    combined_excerpts_text = "\n".join(str(e.get("snippet") or "") for e in (excerpts or []))
    contract_signals = _extract_contract_signals(combined_excerpts_text)
    svc_arch = classify_service_billing_archetype(designation, unit, qty, combined_excerpts_text)
    sizing_drivers, driver_sources = extract_default_sizing_drivers(
        svc_arch, contract_signals, designation=designation, unit=unit, qty=qty
    )

    clean_plan = {
        "ref": ref,
        "designation": designation,
        "unit": unit,
        "qty": qty,
        "archetype": arch,
        "service_archetype": svc_arch,
        "sizing_drivers": sizing_drivers,
        "driver_sources": driver_sources,
        "contract_signals": contract_signals,
        "estimation_mode": "AI_PDF_GROUNDED",
        "scope_summary": str(parsed.get("scope_summary") or "").strip()[:500],
        "requirements": [
            {
                "source_file": str(r.get("source_file") or "")[:80],
                "article": str(r.get("article") or "")[:80],
                "requirement": str(r.get("requirement") or "")[:240],
            }
            for r in (parsed.get("requirements") or [])[:8]
            if isinstance(r, dict) and str(r.get("requirement") or "").strip()
        ],
        "wbs_tasks": list(parsed.get("wbs_tasks") or []),
        "required_cps_profiles": list(parsed.get("required_cps_profiles") or []),
        "daily_profile_spec": parsed.get("daily_profile_spec") if isinstance(parsed.get("daily_profile_spec"), dict) else None,
        "scale_tier": scale_info["scale_tier"],
        "unit_estimate_ht": parsed.get("unit_estimate_ht") if isinstance(parsed.get("unit_estimate_ht"), dict) else {},
        "hidden_cost_flags": [str(x)[:160] for x in (parsed.get("hidden_cost_flags") or [])[:6] if str(x).strip()],
        "missing_from_pdf": missing_items,
        "confidence": conf,
        "confidence_capped_reason": confidence_capped_reason,
        "model": res.get("model") or model,
        "cost_usd": round(float(res.get("cost_usd") or 0.0), 6),
        "latency_ms": lat_ms,
        "source_files": sorted({str(e.get("file") or "") for e in (excerpts or []) if e.get("file")}),
    }
    has_3d_roles = any(isinstance(t, dict) and t.get("role_specialty") for t in clean_plan["wbs_tasks"]) or bool(
        (clean_plan.get("daily_profile_spec") or {}).get("role_specialty")
    )
    eff_util = _safe_float(cfg.get("tjm_utilization_rate"), 0.78 if has_3d_roles else None)
    eff_ov = _safe_float(cfg.get("tjm_overhead_pct"), 0.12 if has_3d_roles else None)
    computed = compute_line_plan_totals(
        clean_plan,
        qty=qty,
        tjm_grid=tjm_grid,
        utilization_rate=eff_util,
        overhead_pct=eff_ov,
    )
    return anchor_line_plan_to_supplier_quotes(computed, supplier_quotes) or computed


async def analyze_all_bpde_lines_from_pdfs(
    *,
    dce_bundle: Optional[Dict[str, Any]],
    bpde_lines: List[Dict[str, Any]],
    existing_plans: Optional[Dict[str, Any]] = None,
    title: str = "",
    config: Optional[Dict[str, Any]] = None,
    source_type: str = "ao",
    sector: str = "",
    estimation_mad: Optional[float] = None,
    staffing_excerpts: Optional[List[str]] = None,
    max_lines: int = 20,
    force: bool = False,
    stage_caller: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Analyze up to `max_lines` BPDE lines in parallel (semaphore=4) against REAL DCE PDF excerpts.

    Skips lines already locked by `manual_quote` or cached in `existing_plans` (unless `force=True`).
    Forwards `source_type`, `sector`, `estimation_mad`, and CPS staffing excerpts so 3D rate cards
    and scale tiers (BDC_LEAN / AO_STANDARD / AO_ENTERPRISE) calibrate every line accurately.
    """
    plans_out: Dict[str, Dict[str, Any]] = {
        _norm_ref(k): v
        for k, v in (existing_plans or {}).items()
        if isinstance(v, dict) and _norm_ref(k)
    }
    valid_lines = [b for b in (bpde_lines or []) if isinstance(b, dict) and _norm_ref(b.get("ref"))]
    if not valid_lines or not ((dce_bundle or {}).get("files_included") or []):
        return plans_out, {"analyzed": 0, "cached": len(plans_out), "cost_usd": 0.0, "latency_ms": 0}

    to_run: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
    cached_hits = 0
    for b in valid_lines[:max_lines]:
        rk = _norm_ref(b.get("ref"))
        if str(b.get("pu_source") or "").lower() == "manual_quote" and b.get("pu_ht") is not None:
            continue
        if not force and rk in plans_out:
            cached_hits += 1
            continue
        ev = extract_bpde_line_pdf_evidence(
            dce_bundle,
            ref=str(b.get("ref")),
            designation=str(b.get("designation") or b.get("ref")),
            unit=b.get("unit"),
            qty=_safe_float(b.get("qty"), 1.0),
        )
        ex_list = list(ev.get("excerpts") or [])
        if staffing_excerpts:
            for st_ex in staffing_excerpts[:2]:
                if isinstance(st_ex, str) and st_ex.strip():
                    ex_list.append({"filename": "CPS/RC (Profils requis)", "text": st_ex[:900], "score": 1.0})
        if not ex_list:
            continue
        ev["excerpts"] = ex_list
        to_run.append((rk, b, ev))

    if not to_run:
        return plans_out, {"analyzed": 0, "cached": cached_hits, "cost_usd": 0.0, "latency_ms": 0}

    t0 = time.perf_counter()
    sem = asyncio.Semaphore(4)

    async def _one(rk: str, b: Dict[str, Any], ev: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
        async with sem:
            try:
                qty = float(_safe_float(b.get("qty"), 1.0) or 1.0)
                p = await analyze_bpde_line_from_pdfs(
                    ref=str(b.get("ref")),
                    designation=str(b.get("designation") or b.get("ref")),
                    unit=b.get("unit"),
                    qty=qty,
                    excerpts=ev.get("excerpts") or [],
                    title=title,
                    config=config,
                    source_type=source_type,
                    sector=sector,
                    estimation_mad=estimation_mad,
                    stage_caller=stage_caller,
                )
                return rk, p
            except Exception as exc:
                logger.warning("Auto BPDE line PDF analysis skipped for %s: %s", b.get("ref"), exc)
                return rk, None

    results = await asyncio.gather(*(_one(rk, b, ev) for rk, b, ev in to_run))
    analyzed = 0
    tot_cost = 0.0
    for rk, p in results:
        if p is not None:
            plans_out[rk] = p
            analyzed += 1
            tot_cost += float(p.get("cost_usd") or 0.0)

    return plans_out, {
        "analyzed": analyzed,
        "cached": cached_hits,
        "cost_usd": round(tot_cost, 6),
        "latency_ms": int((time.perf_counter() - t0) * 1000),
    }


def attach_bpde_line_plans_to_grounded_cost(
    grounded_cost: Optional[Dict[str, Any]],
    bpde_line_plans: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Enrich `grounded_cost.lines` with real PDF-grounded `wbs_tasks`, `scope_summary`, `requirements`, and gaps."""
    if not isinstance(grounded_cost, dict) or not isinstance(bpde_line_plans, dict) or not bpde_line_plans:
        return grounded_cost
    norm_plans = {_norm_ref(k): v for k, v in bpde_line_plans.items() if isinstance(v, dict)}
    lines = list(grounded_cost.get("lines") or [])
    if not lines:
        return grounded_cost

    updated_lines: List[Dict[str, Any]] = []
    for ln in lines:
        if not isinstance(ln, dict):
            updated_lines.append(ln)
            continue
        rk = _norm_ref(ln.get("ref") or "")
        pl = norm_plans.get(rk)
        if not pl:
            updated_lines.append(ln)
            continue
        merged = dict(ln)
        merged["wbs_tasks"] = list(pl.get("wbs_tasks") or merged.get("wbs_tasks") or [])
        merged["pdf_scope_summary"] = pl.get("scope_summary") or ""
        merged["pdf_requirements"] = list(pl.get("requirements") or [])
        merged["pdf_hidden_cost_flags"] = list(pl.get("hidden_cost_flags") or [])
        merged["pdf_missing_from_pdf"] = list(pl.get("missing_from_pdf") or [])
        merged["pdf_confidence"] = pl.get("confidence")
        merged["pdf_source_files"] = list(pl.get("source_files") or [])
        merged["pdf_pu_ht_base"] = pl.get("pu_ht_base")
        merged["pdf_unit_estimate_ht"] = pl.get("unit_estimate_ht")
        merged["pdf_total_jh_base"] = pl.get("total_jh_base")
        if merged["wbs_tasks"] and merged.get("archetype") in ("AI_BPDE_ESTIMATE", "SKU_HARDWARE", None, ""):
            merged["archetype"] = str(pl.get("archetype") or "EFFORT_WBS")
        updated_lines.append(merged)

    out = dict(grounded_cost)
    out["lines"] = updated_lines
    return out

