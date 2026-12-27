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
    "jours", "mois", "exigences techniques",
)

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
    """Quick deterministic signals from attached DCE docs (warranty, delay, penalty, team mentions)."""
    low = (all_text or "").lower()
    signals: Dict[str, Any] = {}
    m_w = re.search(r"garantie\s+(?:de\s+)?(\d{1,2})\s*mois", low)
    if m_w:
        signals["warranty_months"] = int(m_w.group(1))
    m_d = re.search(r"d[ée]lai\s+d['’]ex[ée]cution\s*(?:est\s+fix[ée]\s+[àa]|de|:)?\s*(\d{1,3})\s*(jours?|mois)", low)
    if m_d:
        signals["execution_delay"] = f"{m_d.group(1)} {m_d.group(2)}"
    m_p = re.search(r"paiement\s*(?:sous|de|:)?\s*(\d{2,3})\s*jours", low)
    if m_p:
        signals["payment_days"] = int(m_p.group(1))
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
    max_excerpts: int = 6,
    snippet_chars: int = 900,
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

        capped = txt[:45000]
        step = max(350, snippet_chars - 180)
        for start in range(0, len(capped), step):
            win = capped[start : start + snippet_chars].strip()
            if len(win) < 50:
                continue
            w_low = win.lower()
            matched_line = [kw for kw in line_kws if kw in w_low]
            matched_bg = [bg for bg in bigrams if bg in w_low]
            matched_cross = [ct for ct in _CROSS_CUTTING_TERMS if ct in w_low]
            # Must hit at least one line keyword OR bigram OR strong cross-cutting term (profiles/warranty)
            if not matched_line and not matched_bg and len(matched_cross) < 2:
                continue
            score = (
                file_bonus
                + len(matched_bg) * 8
                + len(matched_line) * 4
                + min(4, len(matched_cross)) * 2
            )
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
3. Ne fais AUCUN calcul monétaire total final. Décompose l'effort en tâches concrètes (`wbs_tasks`) en Jours-Hommes (`min_jh` = réutilisation/CMS/rapide, `likely_jh` = réaliste, `max_jh` = sur-mesure/SLA strict) UNIQUEMENT pour les prestations/services/développement (`EFFORT_WBS`).
   - ATTENTION : si `unit` est `"Jours*Hommes"` / `"J/H"` / `"Jour"` et `qty > 1`, il s'agit d'un tarif unitaire par jour-homme : laisse `wbs_tasks: []` et indique dans `unit_estimate_ht` le coût HT d'**1 seul jour-homme** (et le profil exigé par le PDF).
   - Si `unit` est `"Ensemble"` / `"Forfait"` / `qty == 1`, décompose en 3 à 8 tâches `wbs_tasks` couvrant tout ce que le CPS demande (cadrage, UX/UI, développement, sécurité/intégration, recette, formation, déploiement, garantie).
4. Pour les fournitures/licences/médias/main-d'œuvre (`SKU_HARDWARE`, `SAAS_LICENSE`, `AD_MEDIA_SPEND`, `LABOR_FTE_FLOOR`, `PER_DIEM_UNIT`), renseigne `unit_estimate_ht` pour **1 unité BPDE** (coût d'achat HT, pas le prix de vente).
5. Retourne UNIQUEMENT un JSON valide (aucun markdown autour) :
{
  "archetype": "EFFORT_WBS|SKU_HARDWARE|SAAS_LICENSE|AD_MEDIA_SPEND|LABOR_FTE_FLOOR|PER_DIEM_UNIT|WORKS_SDP",
  "scope_summary": "2 phrases claires en français simple résumant ce que demandent les PDF pour cette ligne.",
  "requirements": [
    {"source_file": "CPS.pdf", "article": "ARTICLE 31", "requirement": "exigence concrète issue de l'extrait"}
  ],
  "wbs_tasks": [
    {"task": "nom clair de la tâche", "profile": "junior|confirmed|senior|lead", "min_jh": 2, "likely_jh": 5, "max_jh": 8, "pdf_basis": "ex: CPS Art. 31"}
  ],
  "unit_estimate_ht": {"min": 0, "base": 0, "max": 0, "rationale": "court motif"},
  "hidden_cost_flags": ["ex: Garantie 12 mois", "ex: Formation des utilisateurs"],
  "missing_from_pdf": ["ex: Nombre exact d'écrans/modules non chiffré"],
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


def compute_line_plan_totals(
    plan: Dict[str, Any],
    *,
    qty: float = 1.0,
    tjm_grid: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Deterministically calculate unit & line HT totals in Python from a line's WBS tasks or unit estimate."""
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

    for wt in raw_tasks[:12]:
        if not isinstance(wt, dict):
            continue
        prof = str(wt.get("profile") or "confirmed").strip().lower()
        if prof not in _VALID_PROFILES:
            prof = "confirmed"
        tjm = float(grid[prof])
        min_jh = max(0.0, float(_safe_float(wt.get("min_jh"), 0.0) or 0.0))
        lik_jh = max(min_jh, float(_safe_float(wt.get("likely_jh"), min_jh) or min_jh))
        max_jh = max(lik_jh, float(_safe_float(wt.get("max_jh"), lik_jh) or lik_jh))
        low_ht = round(min_jh * tjm, 2)
        base_ht = round(lik_jh * tjm, 2)
        high_ht = round(max_jh * tjm, 2)
        sum_min += low_ht
        sum_base += base_ht
        sum_max += high_ht
        total_jh_min += min_jh
        total_jh_base += lik_jh
        total_jh_max += max_jh
        tasks_out.append({
            "task": str(wt.get("task") or "Tâche")[:160],
            "profile": prof,
            "min_jh": round(min_jh, 1),
            "likely_jh": round(lik_jh, 1),
            "max_jh": round(max_jh, 1),
            "tjm_ht": tjm,
            "low_ht": low_ht,
            "base_ht": base_ht,
            "high_ht": high_ht,
            "pdf_basis": str(wt.get("pdf_basis") or "")[:120] or None,
        })

    if tasks_out and sum_base > 0:
        # WBS gives total effort cost for the whole line; PU = total / eff_qty
        pu_min = round(sum_min / eff_qty, 2)
        pu_base = round(sum_base / eff_qty, 2)
        pu_max = round(sum_max / eff_qty, 2)
        return {
            **plan,
            "wbs_tasks": tasks_out,
            "total_jh_min": round(total_jh_min, 1),
            "total_jh_base": round(total_jh_base, 1),
            "total_jh_max": round(total_jh_max, 1),
            "pu_ht_min": pu_min,
            "pu_ht_base": pu_base,
            "pu_ht_max": pu_max,
            "line_total_min_ht": round(sum_min, 2),
            "line_total_base_ht": round(sum_base, 2),
            "line_total_max_ht": round(sum_max, 2),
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
        "pu_ht_min": round(u_min, 2) if u_base > 0 else None,
        "pu_ht_base": round(u_base, 2) if u_base > 0 else None,
        "pu_ht_max": round(u_max, 2) if u_base > 0 else None,
        "line_total_min_ht": round(u_min * eff_qty, 2) if u_base > 0 else None,
        "line_total_base_ht": round(u_base * eff_qty, 2) if u_base > 0 else None,
        "line_total_max_ht": round(u_max * eff_qty, 2) if u_base > 0 else None,
        "tjm_grid_used": grid,
    }


async def analyze_bpde_line_from_pdfs(
    *,
    ref: str,
    designation: str,
    unit: Optional[str],
    qty: float,
    excerpts: List[Dict[str, Any]],
    title: str = "",
    config: Optional[Dict[str, Any]] = None,
    stage_caller: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Run fast PDF-grounded breakdown for a single BPDE line and compute deterministic HT totals."""
    from src.engine.v3.pipeline import _call_gemini_stage

    cfg = config or {}
    tjm_grid = _resolve_tjm_grid(cfg)
    model = str(cfg.get("v3_stage2_model") or cfg.get("default_model") or "gemini-3.5-flash-lite")
    caller = stage_caller or _call_gemini_stage

    excerpts_block = "\n\n".join(
        f"--- [{ex.get('file')}] {ex.get('article') or ''} ---\n{ex.get('snippet')}"
        for ex in (excerpts or [])[:6]
        if str(ex.get("snippet") or "").strip()
    ) or "(Aucun extrait PDF correspondant trouvé dans le dossier.)"

    user_payload = (
        f"APPEL D'OFFRES / BDC : {title}\n"
        f"LIGNE BPDE À ANALYSER : {ref}\n"
        f"DÉSIGNATION : {designation}\n"
        f"UNITÉ : {unit or '—'}\n"
        f"QUANTITÉ : {qty:g}\n\n"
        f"EXTRAITS RÉELS DES PIÈCES PDF :\n{excerpts_block}"
    )

    t0 = time.perf_counter()
    res = await asyncio.wait_for(
        caller(
            system_instruction=BPDE_LINE_ANALYZE_SYSTEM_PROMPT,
            user_payload=user_payload,
            model=model,
            max_output_tokens=1800,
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
    if not excerpts:
        conf = "LOW"

    clean_plan = {
        "ref": ref,
        "designation": designation,
        "unit": unit,
        "qty": qty,
        "archetype": arch,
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
        "unit_estimate_ht": parsed.get("unit_estimate_ht") if isinstance(parsed.get("unit_estimate_ht"), dict) else {},
        "hidden_cost_flags": [str(x)[:160] for x in (parsed.get("hidden_cost_flags") or [])[:6] if str(x).strip()],
        "missing_from_pdf": [str(x)[:180] for x in (parsed.get("missing_from_pdf") or [])[:6] if str(x).strip()],
        "confidence": conf,
        "model": res.get("model") or model,
        "cost_usd": round(float(res.get("cost_usd") or 0.0), 6),
        "latency_ms": lat_ms,
        "source_files": sorted({str(e.get("file") or "") for e in (excerpts or []) if e.get("file")}),
    }
    return compute_line_plan_totals(clean_plan, qty=qty, tjm_grid=tjm_grid)


async def analyze_all_bpde_lines_from_pdfs(
    *,
    dce_bundle: Optional[Dict[str, Any]],
    bpde_lines: List[Dict[str, Any]],
    existing_plans: Optional[Dict[str, Any]] = None,
    title: str = "",
    config: Optional[Dict[str, Any]] = None,
    max_lines: int = 6,
    force: bool = False,
    stage_caller: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Analyze up to `max_lines` BPDE lines in parallel against REAL DCE PDF excerpts.

    Skips lines already cached in `existing_plans` (unless `force=True`).
    Never fails the parent pipeline: per-line exceptions are logged and skipped safely.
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
        if not (ev.get("excerpts") or []):
            continue
        to_run.append((rk, b, ev))

    if not to_run:
        return plans_out, {"analyzed": 0, "cached": cached_hits, "cost_usd": 0.0, "latency_ms": 0}

    t0 = time.perf_counter()

    async def _one(rk: str, b: Dict[str, Any], ev: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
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

