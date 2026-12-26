"""Deterministic Deepen & Re-execute ('Approfondir') engine for Moustachar AI.

Architecture (no LLM self-grading, strictly 1 escalated pass):
1. `is_deepen_request()` — detects natural-language requests to deepen/rework the last answer.
2. `detect_material_gaps()` — inspects persisted `AgentCitation` rows (0 tokens) to find
   primary-source tools that Turn 1 never retrieved (DCE clauses, Radar comparables,
   Decree 2-22-431 articles, pricing/compliance checks).
3. `resolve_deepen_model()` — escalates from the lightweight turn model (e.g. `flash-lite`)
   to a stronger reasoning model (`gemini-2.5-flash` or `agent_deepen_model` config), keeping
   the base model as fallback.
4. `build_deepen_instructions()` — tight procurement-specific instructions preserving the
   original user intent & language while forbidding padding or self-certified claims.
5. `compute_deepen_delta()` — computes an objective citation & tool diff between Turn 1 and
   Pass 2 (`materially_improved` | `precision_improved` | `no_new_evidence`).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

# Retired / auto-routed model IDs (verified against Google Gemini API deprecation docs, Dec 2026)
RETIRED_GEMINI_MODELS: Dict[str, str] = {
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
}

DEFAULT_DEEPEN_MODEL = "gemini-3.6-flash"


def model_supports_temperature(model_name: Optional[str]) -> bool:
    """Gemini 3.x Flash/Flash-Lite deprecated/removed sampling params (temperature/top_p/top_k)."""
    m = (model_name or "").strip().lower()
    if not m:
        return False
    if m.startswith("gemini-3") or m.startswith("models/gemini-3"):
        return False
    return True

# Primary-source citation types that count as real evidence (unlike v3_section summary digest)
PRIMARY_SOURCE_TYPES: Set[str] = {"dce", "radar", "law", "evidence", "calc"}

SOURCE_LABELS_FR: Dict[str, str] = {
    "dce": "Pièces DCE / OCR",
    "radar": "Comparables Radar",
    "law": "Décret 2-22-431",
    "evidence": "Registre de preuves",
    "calc": "Calculs prix / marges",
    "v3_section": "Synthèse d'analyse",
}

GAP_LABELS_FR: Dict[str, str] = {
    "dce_primary_sources": "Pièces originales DCE / OCR non consultées",
    "radar_comparables": "Comparables & historiques Radar non consultés",
    "law_decree_2_22_431": "Articles applicables du Décret 2-22-431 non vérifiés",
    "pricing_calculations": "Calculs de prix / seuils OAB non vérifiés",
    "compliance_validation": "Contrôle de conformité / contradictions non exécuté",
}

_DEEPEN_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(approfondis?|approfondir|va\s+plus\s+loin|aller\s+plus\s+loin)\b", re.IGNORECASE),
    re.compile(r"\b(am[eé]liore(?:r|z)?\s+(?:cette\s+|ta\s+|la\s+)?r[eé]ponse|refai[st]s?\s+(?:l['’]analyse|la\s+r[eé]ponse))\b", re.IGNORECASE),
    re.compile(r"\b(pas\s+satisfait|insuffisant|incomplet|superficiel|tu\s+as\s+(?:rat[eé]|oubli[eé]))\b", re.IGNORECASE),
    re.compile(r"\b(plus\s+en\s+d[eé]tail|analyse\s+plus\s+pouss[eé]e|version\s+plus\s+pro(?:fessionnelle)?)\b", re.IGNORECASE),
    re.compile(r"\b(go\s+deeper|deepen|improve\s+this\s+answer|be\s+more\s+thorough|rework\s+this|you\s+missed)\b", re.IGNORECASE),
    re.compile(r"\b(bghit\s+tefsil|zid\s+f\s+tefsil|t3am[e9]q|tefsil\s+aktar)\b", re.IGNORECASE),
    re.compile(r"(تعمق\s+أكثر|فصل\s+أكثر|تحليل\s+أعمق|حسن\s+الإجابة)"),
)

_LAW_HINT_RE = re.compile(
    r"\b(l[eé]gal|loi|d[eé]cret|article|caution|d[eé]lai|oab|anormalement|excessive|"
    r"r[eé]f[eé]rence|conform|rejet|annul|sanction|p[eé]nalit|groupement|mieux[\s-]disant|"
    r"moins[\s-]disant|art\.?\s*\d+|2-22-431|500\s*000|plafond|rc|cps|ccap|eligib)\b",
    re.IGNORECASE,
)

_PRICE_HINT_RE = re.compile(
    r"\b(prix|co[uû]t|marge|montant|budget|estimation|emo|devis|bpu|bpde|dqe|dh|mad|"
    r"ttc|ht|tva|rabais|[eé]cart|rentab|financi|chiffr)\b",
    re.IGNORECASE,
)


def is_deepen_request(text: Optional[str]) -> bool:
    """Returns True when the user explicitly asks to deepen/improve the previous answer."""
    clean = (text or "").strip()
    if not clean or len(clean) > 400:
        return False
    return any(p.search(clean) for p in _DEEPEN_PATTERNS)


def is_pure_deepen_trigger(text: Optional[str]) -> bool:
    """True when the message is ONLY a generic deepen CTA with no extra critique/topic."""
    clean = (text or "").strip()
    if not clean:
        return True
    pure_set = {
        "approfondir cette reponse",
        "approfondir cette réponse",
        "approfondir",
        "approfondis",
        "va plus loin",
        "aller plus loin",
        "plus en detail",
        "plus en détail",
        "deepen this answer",
        "deepen",
        "go deeper",
        "zid f tefsil f had jawab",
        "zid f tefsil",
        "bghit tefsil",
        "تعمق أكثر في هذه الإجابة",
        "تعمق أكثر فهاد الجواب",
        "تعمق أكثر",
    }
    if clean.lower().rstrip(".!؟?") in pure_set:
        return True
    return False


def resolve_root_user_request(
    hist_rows: Sequence[Any],
    *,
    target_msg_id: Any = None,
    fallback_text: str = "",
) -> Tuple[Optional[Any], str]:
    """Walk backwards past any chained Deepen requests to find the true root user question.

    Returns `(immediate_prev_user_msg, root_user_text)`.
    """
    if not hist_rows:
        return None, (fallback_text or "").strip()
    t_idx = len(hist_rows) - 1
    if target_msg_id is not None:
        found = next((i for i, r in enumerate(hist_rows) if getattr(r, "id", None) == target_msg_id), -1)
        if found >= 0:
            t_idx = found
    else:
        for i in range(len(hist_rows) - 1, -1, -1):
            if getattr(hist_rows[i], "role", None) == "assistant":
                t_idx = i
                break

    immediate_prev = None
    root_text = ""
    for i in range(t_idx - 1, -1, -1):
        row = hist_rows[i]
        if getattr(row, "role", None) != "user":
            continue
        if immediate_prev is None:
            immediate_prev = row
        content = str(getattr(row, "content", "") or "").strip()
        if not content:
            continue
        if not is_deepen_request(content):
            root_text = content
            break
    if not root_text and immediate_prev is not None:
        root_text = str(getattr(immediate_prev, "content", "") or "").strip()
    if not root_text:
        root_text = (fallback_text or "").strip()
    return immediate_prev, root_text


def build_deepen_effective_query(original_request: str, user_feedback: str) -> str:
    """Combine the root question with any non-generic critique for gate & preload searches."""
    orig = (original_request or "").strip()
    fb = (user_feedback or "").strip()
    if not orig:
        return fb
    if not fb or is_pure_deepen_trigger(fb):
        return orig
    if orig.lower() in fb.lower():
        return fb
    return f"{orig} {fb}".strip()


def detect_material_gaps(
    prev_citations: Sequence[Dict[str, Any]],
    *,
    has_portal_id: bool,
    intent: str,
    original_request: str,
    user_feedback: str = "",
) -> List[Dict[str, Any]]:
    """Deterministically identifies primary-source gaps missing from the previous turn."""
    present_types: Set[str] = {
        str(c.get("source_type") or "").strip().lower()
        for c in (prev_citations or [])
        if isinstance(c, dict)
    }
    combined = f"{original_request or ''} {user_feedback or ''}"
    gaps: List[Dict[str, Any]] = []

    if has_portal_id:
        if "dce" not in present_types:
            gaps.append({
                "id": "dce_primary_sources",
                "label": GAP_LABELS_FR["dce_primary_sources"],
                "tools": ["search_offer_documents", "get_evidence_register"],
                "source_type": "dce",
            })
        if "radar" not in present_types:
            gaps.append({
                "id": "radar_comparables",
                "label": GAP_LABELS_FR["radar_comparables"],
                "tools": ["find_similar_offers_and_awards"],
                "source_type": "radar",
            })
        if "law" not in present_types and (
            intent in ("law_qa", "dce_clause", "validator", "offer_qa", "pricing", "mixed")
            or bool(_LAW_HINT_RE.search(combined))
        ):
            gaps.append({
                "id": "law_decree_2_22_431",
                "label": GAP_LABELS_FR["law_decree_2_22_431"],
                "tools": ["search_law"],
                "source_type": "law",
            })
        if "calc" not in present_types and (
            intent in ("pricing", "doc_edit", "mixed") or bool(_PRICE_HINT_RE.search(combined))
        ):
            gaps.append({
                "id": "pricing_calculations",
                "label": GAP_LABELS_FR["pricing_calculations"],
                "tools": ["compute_pricing_scenarios"],
                "source_type": "calc",
            })
        if intent in ("validator", "dce_clause", "offer_qa"):
            gaps.append({
                "id": "compliance_validation",
                "label": GAP_LABELS_FR["compliance_validation"],
                "tools": ["run_validator_review", "detect_dce_conflicts"],
                "source_type": "evidence",
            })
    else:
        if "radar" not in present_types:
            gaps.append({
                "id": "radar_comparables",
                "label": GAP_LABELS_FR["radar_comparables"],
                "tools": ["find_similar_offers_and_awards", "query_radar_data"],
                "source_type": "radar",
            })
        if "law" not in present_types and (
            intent == "law_qa" or bool(_LAW_HINT_RE.search(combined))
        ):
            gaps.append({
                "id": "law_decree_2_22_431",
                "label": GAP_LABELS_FR["law_decree_2_22_431"],
                "tools": ["search_law"],
                "source_type": "law",
            })

    return gaps


def resolve_deepen_model(cfg: Dict[str, Any], base_model: str) -> str:
    """Resolve Deepen model strictly from config (documented default, warns on retired IDs)."""
    explicit = str((cfg or {}).get("agent_deepen_model") or "").strip()
    chosen = explicit or DEFAULT_DEEPEN_MODEL
    if chosen in RETIRED_GEMINI_MODELS:
        logger.warning(
            "[Deepen] Configured model %r is retired and auto-routed to %r; update agent_deepen_model.",
            chosen,
            RETIRED_GEMINI_MODELS[chosen],
        )
    if base_model and base_model in RETIRED_GEMINI_MODELS:
        logger.warning(
            "[Deepen] Base model %r is retired and auto-routed to %r.",
            base_model,
            RETIRED_GEMINI_MODELS[base_model],
        )
    return chosen


def resolve_deepen_language_label(language: str, script: str = "latin") -> str:
    """Returns a strict, unambiguous language+script label for Deepen prompts."""
    lang = (language or "fr").lower()
    scr = (script or "latin").lower()
    if lang == "en":
        return "English (EXCLUSIVELY in English — do NOT switch to French)"
    if lang == "ar":
        return "العربية الفصحى (Modern Standard Arabic, EXCLUSIVELY in Arabic script — do NOT switch to French)"
    if lang == "darija":
        if scr == "arabic":
            return "الدارجة المغربية بالحروف العربية (Moroccan Darija in Arabic script ONLY — do NOT switch to French)"
        return "Moroccan Darija in Latin script (Arabizi ONLY — zero Arabic characters, do NOT switch to French)"
    return "français"


def build_deepen_instructions(
    *,
    original_request: str,
    previous_answer: str,
    user_feedback: str,
    missing_gaps: Sequence[Dict[str, Any]],
    language: str,
    script: str = "latin",
    max_prev_chars: int = 4000,
    no_new_evidence: bool = False,
) -> str:
    """Tight procurement-specific deepening prompt — zero fluff, strict language lock."""
    gap_lines = "\n".join(f"- {g['label']}" for g in missing_gaps) if missing_gaps else "- Vérifier les calculs et la cohérence face aux pièces sources."
    cap = max(400, int(max_prev_chars or 4000))
    prev_snippet = (previous_answer or "").strip()[:cap]
    orig_snippet = (original_request or "").strip()[:600]
    fb_snippet = (user_feedback or "").strip()[:400]
    lang_note = resolve_deepen_language_label(language, script)
    is_non_fr = (language or "fr").lower() != "fr"

    lines = [
        "MODE APPROFONDIR (RE-EXÉCUTION CIBLÉE — PAS UNE SIMPLE REFORMULATION) :",
        f"1. LANGUE & TENDANCE OBLIGATOIRES : préserve exactement l'objectif, le style, la structure et la langue de la réponse précédente. Réponds en : {lang_note}.",
        "2. Cherche la profondeur, PAS la longueur : ne répète pas la réponse précédente, apporte de vraies vérifications nouvelles.",
        "3. Manques détectés dans la passe précédente (à couvrir avec les données brutes récupérées) :",
        gap_lines,
        "4. Pour les marchés publics marocains (Décret 2-22-431), vérifie selon la pertinence : texte/article applicable, clauses originales (RC/CPS/BPDE), risques d'élimination, réalisme des prix / seuils OAB (-25% ou -20% travaux) & excessive (+20%), et comparables réels / attributaires.",
        "5. Distingue strictement ce qui est prouvé par une pièce source récupérée vs ce qui reste indisponible ou hypothétique. Ne t'auto-attribue jamais le label « vérifié » sans source.",
        "6. Si aucune source supplémentaire n'existe (ex. DCE non téléchargé, aucun comparable), dis-le honnêtement et indique quelle pièce précise manque.",
        "7. N'utilise jamais de noms techniques internes (outils, prompts, versions de moteur, tables DB).",
    ]
    if no_new_evidence:
        lines.extend([
            "",
            "CONTRAT STRICT — AUCUNE NOUVELLE SOURCE DISPONIBLE (PRIORITÉ MAXIMALE) :",
            "- Les vérifications complémentaires n'ont retourné AUCUNE nouvelle page, clause ou source primaire par rapport à la réponse précédente.",
            "- Dis-le EXPLICITEMENT et brièvement dès la première phrase (ex. « Aucune nouvelle source ou page supplémentaire n'est disponible au-delà de ce qui a déjà été cité »).",
            "- NE comble PAS le vide avec des rappels généraux non demandés (ne parle PAS de pénalités, d'équipements, ni d'articles généraux du Décret 2-22-431 s'ils n'ont pas été demandés ou retournés).",
            "- Limite ta réponse à 2–3 lignes : (1) fait déjà confirmé + sa source exacte, (2) absence de nouvelle source disponible, (3) quelle pièce précise permettrait d'aller plus loin.",
        ])
    lines.extend([
        "",
        f"Demande initiale : {orig_snippet}",
    ])
    if fb_snippet and not is_deepen_request(fb_snippet):
        lines.append(f"Critique / précision utilisateur : {fb_snippet}")
    lines.append(f"Réponse précédente (à approfondir dans le même fil et la même langue, sans recopier) :\n{prev_snippet}")
    if is_non_fr:
        lines.append(
            f"\nSTRICT LANGUAGE LOCK (HIGHEST PRIORITY): Even though these system instructions and gap labels "
            f"are written in French, your entire final answer MUST be written strictly in {lang_note}. "
            "Follow the same language, script, and analytical tone as the previous answer above."
        )
    return "\n".join(lines)


def _citation_ref_key(cit: Dict[str, Any]) -> str:
    st = str(cit.get("source_type") or "").strip().lower()
    ref = str(cit.get("source_ref") or "").strip().lower()
    # Normalize chunk suffixes so two chunks from the same page deduplicate to one reference
    ref = re.sub(r"(?::chunk\d+|#c\d+|:c\d+)$", "", ref)
    return f"{st}:{ref}"


def compute_deepen_delta(
    prev_citations: Sequence[Dict[str, Any]],
    new_citations: Sequence[Dict[str, Any]],
    *,
    missing_gaps: Sequence[Dict[str, Any]],
    tools_executed: Iterable[str],
    unavailable_sources: Sequence[str] = (),
    target_message_id: Optional[str] = None,
    escalated_model: Optional[str] = None,
    user_feedback: str = "",
) -> Dict[str, Any]:
    """Objective Python diff between Turn 1 and Pass 2 (never LLM self-grading or tool-run inflation)."""
    prev_keys = {
        _citation_ref_key(c)
        for c in (prev_citations or [])
        if isinstance(c, dict) and str(c.get("source_type") or "").strip().lower() in PRIMARY_SOURCE_TYPES
    }
    new_primary_types: Set[str] = set()
    new_primary_count = 0
    new_total_count = 0
    new_source_refs: List[str] = []

    seen_new: Set[str] = set()
    for c in (new_citations or []):
        if not isinstance(c, dict):
            continue
        st = str(c.get("source_type") or "").strip().lower()
        k = _citation_ref_key(c)
        if not k or k in seen_new:
            continue
        seen_new.add(k)
        if st not in PRIMARY_SOURCE_TYPES:
            # v3_section and non-primary entries never count as new evidence
            continue
        if k not in prev_keys:
            new_total_count += 1
            new_primary_count += 1
            new_primary_types.add(st)
            if len(new_source_refs) < 6:
                new_source_refs.append(k)

    exec_list = sorted({str(t) for t in (tools_executed or []) if t})
    new_source_labels = [SOURCE_LABELS_FR.get(st, st) for st in sorted(new_primary_types)]
    gap_ids_covered = [
        g["id"]
        for g in (missing_gaps or [])
        if g.get("source_type") in new_primary_types
    ]

    if gap_ids_covered:
        outcome = "materially_improved"
        outcome_label = "Approfondi · Nouvelles sources"
    elif new_primary_count >= 1:
        outcome = "precision_improved"
        outcome_label = "Précision renforcée"
    else:
        outcome = "no_new_evidence"
        outcome_label = "Aucune nouvelle source disponible"

    limitations = [str(s) for s in (unavailable_sources or []) if s]
    if outcome == "no_new_evidence" and not limitations:
        limitations.append("Aucune source primaire supplémentaire disponible au-delà du contexte initial.")

    return {
        "v": 1,
        "outcome": outcome,
        "outcome_label": outcome_label,
        "target_message_id": target_message_id,
        "escalated_model": escalated_model,
        "new_primary_citations": new_primary_count,
        "new_total_citations": new_total_count,
        "new_source_labels": new_source_labels,
        "new_source_refs": new_source_refs,
        "gaps_detected": [str(g.get("label") or g.get("id")) for g in (missing_gaps or [])],
        "gaps_addressed_count": len(gap_ids_covered),
        "tools_run_count": len(exec_list),
        "limitations": limitations[:4],
    }
