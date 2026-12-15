"""Art. 91-style weighted commercial sector classifier (`src/profiles/configs/*.yaml`).

Shares Unicode normalization, French morphology/word-boundary regexes, title head vs.
trailing purpose-clause splitting, span masking, IDF weighting, contextual dampening,
and action-compatibility scoring with `src/engine/art91_mapping.py`.

Strict architectural invariant:
- Commercial `sector_slug` NEVER feeds legal Art. 91 `legal_nature_code`.
- Unambiguous Art. 91 `annexe4` categories declared in `radar.annexe4_codes` may serve
  strictly ONE-WAY as an auxiliary confidence boost / fallback for commercial sectors.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from src.engine.art91_mapping import (
    _ACTION_COMPAT,
    _build_group_pattern,
    _build_scoring_sections,
    _norm_surface_key,
    _spans_overlap,
    _strip_accents_lower,
    build_art91_text_bundle,
    detect_title_action,
    load_art91_mappings,
    match_annexe4_signals,
)

UNCLASSIFIED_SECTOR_SLUG = "autre"
UNCLASSIFIED_SECTOR_LABEL = "Autre / Divers"

_GENERIC_RADAR_STOPWORDS = frozenset({
    "achat", "acquisition", "fourniture", "fournitures", "materiel", "matériel",
    "equipement", "équipement", "equipements", "équipements", "prestation",
    "prestations", "service", "services", "divers", "installation", "produit", "produits",
})

_GENERIC_CROSS_SECTOR_TOKENS = frozenset({
    "maintenance", "entretien", "réparation", "reparation",
    "étude", "etude", "formation", "conseil", "accompagnement",
    "audit", "installation", "fourniture", "location", "travaux",
    "aménagement", "amenagement", "protection",
})

# Single words from catalog.synonyms_fr that must never promote to `strong` automatically
_WEAK_CATALOG_SINGLE_WORDS = frozenset({
    "porte", "portes", "dalle", "dalles", "ecran", "stand", "tableau", "bloc", "kit",
    "support", "gestion", "solution", "plateforme", "systeme", "equipement",
    "materiel", "produit", "produits", "article", "articles", "fourniture",
    "fournitures", "piece", "pieces", "acces", "reseau", "reseaux", "eau",
    "gaz", "air", "sol", "mur", "toit", "verre", "bois", "metal", "acier",
    "inox", "pvc", "led", "papier", "livre", "livres", "ouvrage", "ouvrages",
    "centre", "service", "services", "prestation", "prestations", "travaux",
    "entretien", "maintenance", "reparation", "installation", "achat",
    "acquisition", "location", "etude", "etudes", "conseil", "audit",
    "formation", "accompagnement", "diagnostic", "controle", "surveillance",
    "protection", "amenagement", "construction", "renovation", "rehabilitation",
    "impression", "edition", "communication", "transport", "hebergement",
    "reception", "mobilier", "bureau", "cuisine", "sanitaire", "electrique",
    "informatique", "technique", "scientifique", "agricole", "animal", "aliment",
    "accessoire", "accessoires", "coffret", "coffrets", "ronde", "rondes",
    "taille", "tailles", "pcs", "couleur", "couleurs", "batterie", "batteries",
    "pile", "piles", "uniforme", "multifonction", "fixe", "mobile", "pro",
    "professionnel", "professionnelle", "standard", "special", "generale",
    "complet", "complete", "simple", "double", "nouveau", "nouvelle",
})

_SECTOR_CATALOG_CACHE: Dict[str, Dict[str, Any]] = {}


def _clean_terms(terms: Iterable[Any]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for raw in terms:
        nt = re.sub(r"\s+", " ", _strip_accents_lower(str(raw or ""))).strip()
        if not nt or nt in seen:
            continue
        seen.add(nt)
        out.append(nt)
    return out


def _catalog_cache_key(catalog: List[Dict[str, Any]]) -> str:
    h = 0
    for sec in catalog:
        sigs = sec.get("signals") or {}
        tup = (
            sec.get("slug"),
            int(sec.get("order") or 100),
            float(sec.get("min_score") or 0.0),
            tuple(sec.get("keywords") or ()),
            tuple(sigs.get("priority") or ()),
            tuple(sigs.get("strong") or ()),
            tuple(sigs.get("contextual") or ()),
            tuple(sec.get("exclude_keywords") or ()),
            tuple(sec.get("title_exclusions") or ()),
            tuple(sec.get("line_item_exclusions") or ()),
            tuple(sec.get("negative_signals") or ()),
            tuple(sec.get("work_types") or ()),
            tuple(sec.get("annexe4_codes") or ()),
            tuple(sec.get("catalog_phrases") or ()),
        )
        h ^= hash(tup)
    return f"{len(catalog)}:{h}"


def _compile_sector_bundle(catalog: List[Dict[str, Any]]) -> Dict[str, Any]:
    ck = _catalog_cache_key(catalog)
    cached = _SECTOR_CATALOG_CACHE.get(ck)
    if cached is not None:
        return cached
    if len(_SECTOR_CATALOG_CACHE) >= 8:
        _SECTOR_CATALOG_CACHE.clear()

    generic_norm = {_strip_accents_lower(t) for t in _GENERIC_CROSS_SECTOR_TOKENS}
    stop_norm = {_strip_accents_lower(t) for t in _GENERIC_RADAR_STOPWORDS}

    raw_entries: List[Dict[str, Any]] = []
    annexe4_to_sector: Dict[str, str] = {}
    annexe4_conflicts: set[str] = set()

    for sec in catalog:
        slug = str(sec.get("slug") or "").strip()
        if not slug:
            continue

        sigs = sec.get("signals") if isinstance(sec.get("signals"), dict) else {}
        has_explicit_signals = any(sigs.get(k) for k in ("priority", "strong", "contextual"))

        if has_explicit_signals:
            p_terms = _clean_terms(sigs.get("priority") or [])
            s_terms = _clean_terms(sigs.get("strong") or [])
            c_terms = _clean_terms(sigs.get("contextual") or [])
        else:
            p_terms, s_terms, c_terms = [], [], []
            for kw in _clean_terms(sec.get("keywords") or []):
                if kw in stop_norm or len(kw) < 2:
                    continue
                if kw in generic_norm or kw in _WEAK_CATALOG_SINGLE_WORDS:
                    c_terms.append(kw)
                elif " " in kw or "-" in kw:
                    p_terms.append(kw)
                else:
                    s_terms.append(kw)

        # Pull safe multi-word phrases from profile catalog (never uncurated single words)
        if sec.get("use_catalog_phrases", True):
            for phrase in _clean_terms(sec.get("catalog_phrases") or []):
                if (" " in phrase or "-" in phrase) and phrase not in stop_norm:
                    s_terms.append(phrase)

        excls_all = set(
            _clean_terms(
                list(sec.get("exclude_keywords") or [])
                + list(sec.get("title_exclusions") or [])
                + list(sec.get("line_item_exclusions") or [])
                + list(sec.get("negative_signals") or [])
            )
        )

        p_set = set(p_terms) - excls_all
        s_set = (set(s_terms) - p_set) - excls_all
        c_set = (set(c_terms) - p_set - s_set) - excls_all

        title_excls = _clean_terms(list(sec.get("exclude_keywords") or []) + list(sec.get("title_exclusions") or []))
        line_excls = _clean_terms(sec.get("line_item_exclusions") or [])
        neg_sigs = _clean_terms(sec.get("negative_signals") or [])

        for a4 in (sec.get("annexe4_codes") or []):
            code_str = str(a4).strip()
            if not code_str:
                continue
            if code_str in annexe4_to_sector and annexe4_to_sector[code_str] != slug:
                annexe4_conflicts.add(code_str)
            else:
                annexe4_to_sector[code_str] = slug

        raw_entries.append({
            "slug": slug,
            "label": str(sec.get("label") or slug),
            "order": int(sec.get("order") or 100),
            "min_score": float(sec.get("min_score") or 0.0),
            "macro_categories": {_strip_accents_lower(m) for m in (sec.get("macro_categories") or []) if str(m).strip()},
            "work_types": {_strip_accents_lower(w) for w in (sec.get("work_types") or []) if str(w).strip()},
            "priority": sorted(p_set),
            "strong": sorted(s_set),
            "contextual": sorted(c_set),
            "title_excls": title_excls,
            "line_excls": line_excls,
            "neg_sigs": neg_sigs,
        })

    for conflict_code in annexe4_conflicts:
        annexe4_to_sector.pop(conflict_code, None)

    term_freq: Dict[str, set[str]] = defaultdict(set)
    for e in raw_entries:
        for t in e["priority"] + e["strong"] + e["contextual"]:
            sk = _norm_surface_key(t)
            if sk:
                term_freq[sk].add(e["slug"])
    idf_map: Dict[str, float] = {
        sk: 1.0 / math.log2(1.0 + len(owners))
        for sk, owners in term_freq.items()
    }

    compiled = []
    for e in raw_entries:
        compiled.append({
            **e,
            "priority_pat": _build_group_pattern(e["priority"]),
            "strong_pat": _build_group_pattern(e["strong"]),
            "ctx_pat": _build_group_pattern(e["contextual"]),
            "title_excl_pat": _build_group_pattern(e["title_excls"]),
            "line_excl_pat": _build_group_pattern(e["line_excls"]),
            "neg_pat": _build_group_pattern(e["neg_sigs"]),
        })

    bundle = {
        "entries": compiled,
        "idf_map": idf_map,
        "annexe4_to_sector": annexe4_to_sector,
    }
    _SECTOR_CATALOG_CACHE[ck] = bundle
    return bundle


def _collect_entry_hits(
    entry: Dict[str, Any],
    sections: List[Tuple[str, str, float]],
    idf_map: Dict[str, float],
) -> Dict[str, Any]:
    """Collects non-overlapping weighted signal hits across text sections for one sector."""
    tier_defs = (
        ("priority_pat", 5.0, True),
        ("strong_pat", 3.0, True),
        ("ctx_pat", 1.0, False),
    )
    strong_terms: Dict[str, float] = {}
    ctx_terms: Dict[str, float] = {}
    matched_display: List[str] = []
    seen_display: set[str] = set()
    strong_hits = 0
    contextual_hits = 0
    title_head_strong_hits = 0

    for sec_name, sec_txt, sec_mult in sections:
        occupied: List[Tuple[int, int]] = []
        for pat_key, base_w, is_strong in tier_defs:
            pat = entry[pat_key]
            if pat is None:
                continue
            for m in pat.finditer(sec_txt):
                sp = m.span()
                if any(_spans_overlap(sp, prev) for prev in occupied):
                    continue
                occupied.append(sp)
                raw_hit = m.group(0).strip()
                sk = _norm_surface_key(raw_hit)
                if not sk:
                    continue
                idf = idf_map.get(sk, 1.0)
                term_score = base_w * sec_mult * idf
                if is_strong:
                    if sk not in strong_terms:
                        strong_hits += 1
                    if sec_name in ("title_head", "combined"):
                        title_head_strong_hits += 1
                    if term_score > strong_terms.get(sk, 0.0):
                        strong_terms[sk] = term_score
                else:
                    if sk not in strong_terms and sk not in ctx_terms:
                        contextual_hits += 1
                    if term_score > ctx_terms.get(sk, 0.0):
                        ctx_terms[sk] = term_score
                if raw_hit not in seen_display:
                    seen_display.add(raw_hit)
                    matched_display.append(raw_hit)

    ctx_sorted = sorted(ctx_terms.values(), reverse=True)
    ctx_score = sum(v / (1.0 + 0.15 * idx) for idx, v in enumerate(ctx_sorted))
    raw_score = sum(strong_terms.values()) + ctx_score

    return {
        "raw_score": raw_score,
        "strong_hits": strong_hits,
        "contextual_hits": contextual_hits,
        "title_hits": title_head_strong_hits,
        "matched_display": matched_display,
    }


def _prepare_sector_scoring_context(
    title_raw: Optional[str],
    catalog: List[Dict[str, Any]],
    *,
    designations_text: Optional[str] = None,
    specs_text: Optional[str] = None,
    main_category: Optional[str] = None,
    legal_nature_code: Optional[str] = None,
    annexe4_catalog: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Normalizes input sections, resolves one-way Annexe 4 hints, and compiles sector patterns."""
    title_s = title_raw if isinstance(title_raw, str) else ""
    desig_s = designations_text if isinstance(designations_text, str) else ""
    specs_s = specs_text if isinstance(specs_text, str) else ""
    macro_raw = main_category if isinstance(main_category, str) else ""
    nat_code_s = legal_nature_code if isinstance(legal_nature_code, str) else None

    line_items_arg = None
    if desig_s or specs_s:
        line_items_arg = [{"designation": desig_s, "technical_specs": specs_s}]
    bundle = build_art91_text_bundle(title_s, line_items_arg)

    norm_txt = _strip_accents_lower(bundle["combined_text"])
    norm_title = _strip_accents_lower(bundle["title_text"])
    norm_desig = _strip_accents_lower(bundle["designations_text"])
    norm_specs = _strip_accents_lower(bundle["specs_text"])

    compiled_bundle = _compile_sector_bundle(catalog)
    entries = compiled_bundle["entries"]
    idf_map: Dict[str, float] = compiled_bundle["idf_map"]
    annexe4_to_sector: Dict[str, str] = compiled_bundle["annexe4_to_sector"]

    is_empty = not any(s.strip() for s in (norm_txt, norm_title, norm_desig, norm_specs))
    sections, full_norm, title_scope, title_head, has_sections = _build_scoring_sections(
        norm_txt, norm_title, norm_desig, norm_specs
    )
    detected_action = detect_title_action(title_scope) if title_scope else None
    macro_norm = _strip_accents_lower(macro_raw).strip()

    a4_sector_hint: Optional[str] = None
    a4_macro: Optional[str] = None
    a4_res: Optional[Dict[str, Any]] = None
    if not is_empty:
        if nat_code_s and nat_code_s in annexe4_to_sector:
            a4_sector_hint = annexe4_to_sector[nat_code_s]
        elif annexe4_to_sector:
            cat = (
                dict(annexe4_catalog)
                if annexe4_catalog is not None
                else dict(load_art91_mappings().get("annexe4_catalog") or {})
            )
            if cat:
                a4_res = match_annexe4_signals(
                    bundle["combined_text"],
                    cat,
                    macro_category_hint=macro_raw or None,
                    title_text=bundle["title_text"] or None,
                    designations_text=bundle["designations_text"] or None,
                    specs_text=bundle["specs_text"] or None,
                )
                if a4_res and a4_res.get("match_status") == "accepted":
                    a4_sector_hint = annexe4_to_sector.get(str(a4_res.get("code") or ""))
                    a4_macro = a4_res.get("macro_category")

    return {
        "is_empty": is_empty,
        "entries": entries,
        "idf_map": idf_map,
        "sections": sections,
        "full_norm": full_norm,
        "title_scope": title_scope,
        "title_head": title_head,
        "has_sections": has_sections,
        "detected_action": detected_action,
        "macro_norm": macro_norm,
        "main_category": macro_raw or None,
        "legal_nature_code": nat_code_s,
        "a4_sector_hint": a4_sector_hint,
        "a4_macro": a4_macro,
        "a4_res": a4_res,
    }


def _evaluate_sector_entry_details(entry: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Computes full signal, penalty, compatibility, acceptance, and diagnostic details for one sector."""
    title_scope: str = ctx["title_scope"]
    full_norm: str = ctx["full_norm"]
    detected_action: Optional[str] = ctx["detected_action"]
    macro_norm: str = ctx["macro_norm"]
    a4_sector_hint: Optional[str] = ctx["a4_sector_hint"]
    a4_macro: Optional[str] = ctx["a4_macro"]

    veto_terms: List[str] = []
    if title_scope:
        if entry["title_excl_pat"] is not None:
            veto_terms.extend(entry["title_excl_pat"].findall(title_scope))
        if entry["line_excl_pat"] is not None:
            veto_terms.extend(entry["line_excl_pat"].findall(title_scope))
    veto_terms = list(dict.fromkeys(v.strip() for v in veto_terms if v and v.strip()))

    hits = _collect_entry_hits(entry, ctx["sections"], ctx["idf_map"])
    raw_score = float(hits["raw_score"])
    strong_hits = int(hits["strong_hits"])
    contextual_hits = int(hits["contextual_hits"])
    title_hits = int(hits["title_hits"])
    matched_display: List[str] = hits["matched_display"]

    # Gate one-way Annexe 4 boost so a Travaux/purpose-clause match never hijacks
    # a non-Travaux title (e.g. "Fourniture de matériel électrique ... bâtiments administratifs").
    a4_boost = 0.0
    if a4_sector_hint == entry["slug"]:
        a4_mac_norm = _strip_accents_lower(a4_macro or "").strip()
        action_macro_conflict = detected_action == "fourniture" and a4_mac_norm == "travaux"
        if not action_macro_conflict:
            a4_boost = 1.75 if strong_hits > 0 else 1.5

    penalty_notes: List[str] = []
    if veto_terms:
        penalty_notes.append(f"Veto titre : {', '.join(veto_terms[:2])}")

    excl_penalty = 0.0
    if not veto_terms and entry["line_excl_pat"] is not None and full_norm:
        d_excl = list(dict.fromkeys(entry["line_excl_pat"].findall(full_norm)))
        if d_excl:
            excl_penalty = min(6.0, 3.0 * len(d_excl))
            penalty_notes.append(f"Exclusion détail : {', '.join(d_excl[:2])}")

    neg_penalty = 0.0
    if entry["neg_pat"] is not None and full_norm:
        n_hits = list(dict.fromkeys(entry["neg_pat"].findall(full_norm)))
        if n_hits:
            neg_penalty = min(6.0, 3.0 * len(n_hits))
            penalty_notes.append(f"Négatif : {', '.join(n_hits[:2])}")

    mac_adj = 0.0
    if macro_norm in ("travaux", "fournitures", "services") and entry["macro_categories"]:
        mac_adj = 0.8 if macro_norm in entry["macro_categories"] else -1.2
        if mac_adj < 0:
            penalty_notes.append(f"Macro '{ctx.get('main_category') or macro_norm}' (-1.2)")

    act_adj = 0.0
    if detected_action and entry["work_types"]:
        if detected_action in entry["work_types"]:
            act_adj = 0.8
        else:
            compat_penalty = _ACTION_COMPAT.get(detected_action, {})
            if compat_penalty and all(compat_penalty.get(wt, 0.0) < 0 for wt in entry["work_types"]):
                act_adj = -1.0
                penalty_notes.append(f"Action '{detected_action}' incompatible (-1.0)")

    compat = max(-1.8, mac_adj + act_adj)
    has_hits = raw_score > 0.0 or a4_boost > 0.0
    has_sufficient_hits = strong_hits > 0 or contextual_hits >= 2 or a4_boost > 0.0
    eff_floor = max(1.8, float(entry.get("min_score") or 0.0))

    if has_hits:
        score = raw_score + a4_boost - excl_penalty - neg_penalty + compat
        if not veto_terms and strong_hits >= 1 and excl_penalty == 0.0 and neg_penalty == 0.0 and score < 1.8:
            score = 1.8
        if veto_terms:
            score = min(score, -1.0)
    else:
        score = 0.0

    accepted = (not veto_terms) and has_sufficient_hits and (score >= eff_floor)
    if veto_terms:
        status = "vetoed"
    elif accepted:
        status = "accepted"
    elif has_hits:
        status = "near_miss"
    elif compat > 0:
        status = "compatible"
    else:
        status = "unmatched"

    return {
        "slug": entry["slug"],
        "label": entry["label"],
        "order": entry["order"],
        "score": round(score, 2),
        "raw_score": round(raw_score + a4_boost, 2),
        "compat_adj": round(compat, 2),
        "mac_adj": mac_adj,
        "act_adj": act_adj,
        "eff_floor": round(eff_floor, 2),
        "strong_hits": strong_hits,
        "contextual_hits": contextual_hits,
        "title_hits": title_hits,
        "matched_signals": matched_display[:5],
        "used_a4": a4_boost > 0.0,
        "veto_terms": veto_terms,
        "excl_penalty": excl_penalty,
        "neg_penalty": neg_penalty,
        "penalty_notes": penalty_notes,
        "accepted": accepted,
        "has_hits": has_hits,
        "status": status,
    }


def classify_sector_signals(
    title_raw: Optional[str],
    catalog: List[Dict[str, Any]],
    *,
    designations_text: Optional[str] = None,
    specs_text: Optional[str] = None,
    main_category: Optional[str] = None,
    legal_nature_code: Optional[str] = None,
    annexe4_catalog: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Classifies an award or consultation into a single canonical commercial sector.
    Returns `{slug, label, score, confidence, match_status, runner_up, margin, source, matched_signals, detected_action}`.
    """
    empty: Dict[str, Any] = {
        "slug": UNCLASSIFIED_SECTOR_SLUG,
        "label": UNCLASSIFIED_SECTOR_LABEL,
        "score": 0.0,
        "confidence": 0.0,
        "match_status": "unresolved",
        "runner_up": None,
        "margin": 0.0,
        "source": "none",
        "matched_signals": [],
        "detected_action": None,
    }

    ctx = _prepare_sector_scoring_context(
        title_raw,
        catalog,
        designations_text=designations_text,
        specs_text=specs_text,
        main_category=main_category,
        legal_nature_code=legal_nature_code,
        annexe4_catalog=annexe4_catalog,
    )
    if ctx["is_empty"]:
        return empty

    entries = ctx["entries"]
    detected_action = ctx["detected_action"]
    a4_sector_hint = ctx["a4_sector_hint"]
    a4_res = ctx["a4_res"]
    title_scope = ctx["title_scope"]

    candidates = [
        ev
        for entry in entries
        if (ev := _evaluate_sector_entry_details(entry, ctx))["accepted"]
    ]

    if not candidates:
        if a4_sector_hint:
            # Verify target entry is not explicitly title-excluded
            target_entry = next((e for e in entries if e["slug"] == a4_sector_hint), None)
            if target_entry is not None:
                excl_pat = target_entry["title_excl_pat"]
                if excl_pat is None or not title_scope or not excl_pat.search(title_scope):
                    fb_score = round(float(a4_res["score"]) * 0.5, 2) if a4_res else 3.0
                    return {
                        "slug": target_entry["slug"],
                        "label": target_entry["label"],
                        "score": fb_score,
                        "confidence": 0.72,
                        "match_status": "accepted",
                        "runner_up": None,
                        "margin": fb_score,
                        "source": f"annexe4_fallback:{a4_res['code']}" if a4_res else f"annexe4_fallback:{legal_nature_code}",
                        "matched_signals": list(a4_res.get("matched_signals") or [])[:4] if a4_res else [],
                        "detected_action": detected_action,
                    }
        empty["detected_action"] = detected_action
        return empty

    candidates.sort(key=lambda c: (-c["score"], -c["title_hits"], -c["strong_hits"], c["order"]))
    best = candidates[0]
    runner = candidates[1] if len(candidates) > 1 else None
    margin = round(best["score"] - (runner["score"] if runner else 0.0), 2)
    is_clear = best["score"] >= 3.5 and (runner is None or margin >= 1.2)
    confidence = round(min(0.99, max(0.35, 0.42 + 0.04 * best["score"] + 0.05 * min(margin, 4.0))), 2)

    return {
        "slug": best["slug"],
        "label": best["label"],
        "score": best["score"],
        "confidence": confidence,
        "match_status": "accepted" if is_clear else "review",
        "runner_up": runner["slug"] if runner else None,
        "margin": margin,
        "source": "hybrid_a4" if best["used_a4"] else "signals",
        "matched_signals": best["matched_signals"],
        "detected_action": detected_action,
    }


def diagnose_sector_near_miss(
    title_raw: Optional[str],
    catalog: List[Dict[str, Any]],
    *,
    designations_text: Optional[str] = None,
    specs_text: Optional[str] = None,
    main_category: Optional[str] = None,
    legal_nature_code: Optional[str] = None,
    annexe4_catalog: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Explains why an unclassified contract missed every Radar sector and surfaces the closest match."""
    no_signal: Dict[str, Any] = {
        "nearest_slug": None,
        "nearest_label": None,
        "nearest_raw_score": 0.0,
        "nearest_effective_score": 0.0,
        "nearest_confirmable": False,
        "nearest_incompatible": False,
        "nearest_signals": [],
        "veto_terms": [],
        "miss_reason_code": "no_signal",
        "miss_reason": "Aucun signal sectoriel YAML correspondant dans l'objet ni le bordereau",
        "fallback_slug": None,
        "fallback_label": None,
        "fallback_score": 0.0,
    }
    ctx = _prepare_sector_scoring_context(
        title_raw,
        catalog,
        designations_text=designations_text,
        specs_text=specs_text,
        main_category=main_category,
        legal_nature_code=legal_nature_code,
        annexe4_catalog=annexe4_catalog,
    )
    if ctx["is_empty"]:
        return no_signal

    best_miss: Optional[Dict[str, Any]] = None
    best_fallback: Optional[Dict[str, Any]] = None

    for entry in ctx["entries"]:
        ev = _evaluate_sector_entry_details(entry, ctx)
        if not ev["has_hits"] and not ev["veto_terms"]:
            continue

        veto_terms = ev["veto_terms"]
        strong_hits = ev["strong_hits"]
        contextual_hits = ev["contextual_hits"]
        eff_score = ev["score"]
        raw_score = ev["raw_score"]
        eff_floor = ev["eff_floor"]
        matched_display = ev["matched_signals"]
        penalties = ev["excl_penalty"] + ev["neg_penalty"]
        has_domain_mismatch = (ev["act_adj"] < 0) or (ev["mac_adj"] < 0)

        if veto_terms:
            reason_code = "title_veto"
            reason_txt = f"Veto titre (« {', '.join(veto_terms[:3])} »)"
        elif strong_hits == 0 and contextual_hits == 1 and not ev["used_a4"]:
            reason_code = "single_contextual_hit"
            reason_txt = (
                f"1 seul signal contextuel (« {matched_display[0] if matched_display else ''} ») "
                "— requiert ≥2 ou un signal strong"
            )
        elif penalties > 0 or has_domain_mismatch:
            reason_code = "penalized_below_floor"
            reason_txt = f"Sous le seuil après pénalités ({'; '.join(ev['penalty_notes'][:2])})"
        else:
            reason_code = "below_score_floor"
            reason_txt = f"Score insuffisant ({round(eff_score, 2)} < {eff_floor})"

        is_confirmable = bool((not veto_terms) and (not has_domain_mismatch) and (eff_score > 0.0))
        rank_tuple = (
            1 if is_confirmable else 0,
            1 if (not veto_terms and eff_score > 0.0) else 0,
            raw_score,
            strong_hits,
            contextual_hits,
            1 if veto_terms else 0,
            eff_score,
        )
        if best_miss is None or rank_tuple > best_miss["_rank"]:
            best_miss = {
                "nearest_slug": ev["slug"],
                "nearest_label": ev["label"],
                "nearest_raw_score": raw_score,
                "nearest_effective_score": eff_score,
                "nearest_confirmable": is_confirmable,
                "nearest_incompatible": bool(has_domain_mismatch or eff_score <= 0.0),
                "nearest_signals": matched_display[:4],
                "veto_terms": veto_terms[:4],
                "miss_reason_code": reason_code,
                "miss_reason": reason_txt,
                "_rank": rank_tuple,
            }

        if not veto_terms and not has_domain_mismatch and eff_score > 0.0:
            fb_rank = (eff_score, raw_score, strong_hits, contextual_hits)
            if best_fallback is None or fb_rank > best_fallback["_fb_rank"]:
                best_fallback = {
                    "fallback_slug": ev["slug"],
                    "fallback_label": ev["label"],
                    "fallback_score": round(max(0.5, eff_score), 2),
                    "_fb_rank": fb_rank,
                }

    if best_miss is None:
        return no_signal

    best_miss.pop("_rank", None)
    if best_fallback is not None:
        best_miss["fallback_slug"] = best_fallback["fallback_slug"]
        best_miss["fallback_label"] = best_fallback["fallback_label"]
        best_miss["fallback_score"] = best_fallback["fallback_score"]
    else:
        best_miss["fallback_slug"] = None
        best_miss["fallback_label"] = None
        best_miss["fallback_score"] = 0.0
    return best_miss


def rank_sector_candidates(
    title_raw: Optional[str],
    catalog: List[Dict[str, Any]],
    *,
    designations_text: Optional[str] = None,
    specs_text: Optional[str] = None,
    main_category: Optional[str] = None,
    legal_nature_code: Optional[str] = None,
    annexe4_catalog: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Ranks all Radar commercial sectors for a contract so admins can inspect ambiguity and override cleanly."""
    ctx = _prepare_sector_scoring_context(
        title_raw,
        catalog,
        designations_text=designations_text,
        specs_text=specs_text,
        main_category=main_category,
        legal_nature_code=legal_nature_code,
        annexe4_catalog=annexe4_catalog,
    )

    ranked: List[Dict[str, Any]] = []
    for entry in ctx["entries"]:
        ev = _evaluate_sector_entry_details(entry, ctx)
        tier_bucket = 2 if (ev["has_hits"] and not ev["veto_terms"]) else (1 if (not ev["veto_terms"] and ev["compat_adj"] >= 0) else 0)
        ranked.append({
            "slug": ev["slug"],
            "label": ev["label"],
            "score": ev["score"],
            "raw_score": ev["raw_score"],
            "compat_adj": ev["compat_adj"],
            "min_score": ev["eff_floor"],
            "used_a4": ev["used_a4"],
            "status": ev["status"],
            "matched_signals": ev["matched_signals"][:4],
            "penalties": ev["penalty_notes"][:3],
            "_sort": (
                tier_bucket,
                ev["score"],
                ev["compat_adj"],
                ev["title_hits"],
                ev["raw_score"],
                -ev["order"],
                ev["slug"],
            ),
        })

    ranked.sort(key=lambda c: (-c["_sort"][0], -c["_sort"][1], -c["_sort"][2], -c["_sort"][3], -c["_sort"][4], -c["_sort"][5], c["_sort"][6]))
    for idx, item in enumerate(ranked, 1):
        item.pop("_sort", None)
        item["rank"] = idx

    return {
        "detected_action": ctx["detected_action"],
        "candidates": ranked,
    }
