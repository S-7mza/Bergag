"""Structured per-thread Fact & Contradiction Register (Layer 2 — zero DB migration).

Tracks five explicit engineering buckets across turns so Moustashar remembers what is
established, what the user declared, what is missing, what contradicts another source,
and what has been decided — instead of contradicting itself or re-asking resolved items.

Persistence: stored as a compact JSON block inside `AgentThread.rolling_summary`
delimited by `<!--FACT_REGISTER-->...<!--/FACT_REGISTER-->` (zero migration needed).
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

REGISTER_START = "<!--FACT_REGISTER-->"
REGISTER_END = "<!--/FACT_REGISTER-->"
_REGISTER_RE = re.compile(
    re.escape(REGISTER_START) + r"(.*?)" + re.escape(REGISTER_END),
    re.DOTALL,
)

BUCKET_KEYS = (
    "confirmed_facts",
    "declared_info",
    "missing_info",
    "contradictions",
    "decisions",
)


def empty_fact_register() -> Dict[str, List[str]]:
    return {k: [] for k in BUCKET_KEYS}


def load_fact_register(rolling_summary: Optional[str]) -> Dict[str, List[str]]:
    """Extract the 5-bucket register from `AgentThread.rolling_summary`."""
    reg = empty_fact_register()
    if not rolling_summary:
        return reg
    m = _REGISTER_RE.search(rolling_summary)
    if not m:
        return reg
    try:
        raw = json.loads(m.group(1).strip())
    except Exception:
        return reg
    if isinstance(raw, dict):
        for k in BUCKET_KEYS:
            vals = raw.get(k)
            if isinstance(vals, list):
                reg[k] = [str(v).strip()[:200] for v in vals if str(v).strip()][:12]
    return reg


def dump_fact_register(rolling_summary: Optional[str], register: Dict[str, List[str]]) -> str:
    """Persist the 5-bucket register into `AgentThread.rolling_summary`, preserving any prose summary."""
    clean = {k: [str(v).strip()[:200] for v in (register.get(k) or []) if str(v).strip()][:12] for k in BUCKET_KEYS}
    block = f"{REGISTER_START}{json.dumps(clean, ensure_ascii=False)}{REGISTER_END}"
    base = (rolling_summary or "").strip()
    if _REGISTER_RE.search(base):
        return _REGISTER_RE.sub(block, base).strip()
    return f"{base}\n\n{block}".strip() if base else block


def _add_unique(bucket: List[str], item: str, max_items: int = 12) -> None:
    txt = str(item or "").strip()[:200]
    if not txt:
        return
    low = txt.lower()
    if any(existing.lower() == low for existing in bucket):
        return
    bucket.append(txt)
    if len(bucket) > max_items:
        del bucket[:-max_items]


def update_fact_register_from_context(
    register: Dict[str, List[str]],
    *,
    document_inventory: Optional[Dict[str, Any]] = None,
    analysis_digest: Optional[Dict[str, Any]] = None,
    bpde_count: int = 0,
    title: Optional[str] = None,
    bpde_designations: Optional[List[str]] = None,
    user_message: Optional[str] = None,
) -> Dict[str, List[str]]:
    """Deterministically refresh confirmed/missing/contradiction buckets from grounded tool data."""
    reg = {k: list(register.get(k) or []) for k in BUCKET_KEYS}

    bpde_n = int(bpde_count or 0)
    if bpde_n > 0:
        _add_unique(reg["confirmed_facts"], f"BPDE/BOQ disponible ({bpde_n} lignes extraites)")
    if isinstance(document_inventory, dict):
        if str(document_inventory.get("cps_separe") or "").startswith("NOT_IDENTIFIED"):
            _add_unique(reg["missing_info"], "CPS séparé non identifié dans les pièces jointes")
        if str(document_inventory.get("plans_execution") or "") == "NOT_IDENTIFIED":
            _add_unique(reg["missing_info"], "Plans d'exécution / profil en long non identifiés")

    # Detect classic BDC 33/2026 contradiction: report claims BPDE absent while lines are extracted!
    if isinstance(analysis_digest, dict):
        verdict = analysis_digest.get("verdict")
        if verdict:
            _add_unique(reg["decisions"], f"Verdict analyse actuel : {verdict}")
        blockers_txt = " ".join(str(b) for b in (analysis_digest.get("top_blockers") or [])).lower()
        if bpde_n > 0 and "bpde" in blockers_txt and ("absen" in blockers_txt or "manqu" in blockers_txt):
            _add_unique(
                reg["contradictions"],
                f"Rapport signale BPDE absent alors que {bpde_n} lignes BOQ sont extraites — BPDE est DISPONIBLE.",
            )

    # Generic title-vs-BOQ scope gap detection (reuses token extractor; zero hardcoded keywords)
    if title and bpde_designations:
        try:
            from src.engine.award_similarity import extract_meaningful_tokens

            title_tokens = extract_meaningful_tokens(title)
            boq_tokens = extract_meaningful_tokens(" ".join(bpde_designations[:30]))
            uncovered = [tok for tok in title_tokens if len(tok) >= 5 and tok not in boq_tokens][:3]
            if uncovered:
                _add_unique(
                    reg["missing_info"],
                    f"Vérifier la couverture BPDE des termes du titre : {', '.join(uncovered)}",
                )
        except Exception:
            pass

    # Detect user-declared supplier/equipment/duration assertions (kept distinct from confirmed facts)
    if user_message:
        um = user_message.lower()
        if any(k in um for k in ("fournisseur", "devis", "3andi", "j'ai", "nous avons", "m3ana", "sous-trait")):
            _add_unique(reg["declared_info"], f"Déclaré par l'utilisateur : {user_message.strip()[:140]}")

    return reg


def format_fact_register_for_prompt(register: Dict[str, List[str]]) -> str:
    """Compact system-prompt injection so Moustashar keeps cross-turn consistency."""
    labels = (
        ("confirmed_facts", "CONFIRMED_FACTS"),
        ("declared_info", "USER_DECLARED"),
        ("missing_info", "MISSING_INFO"),
        ("contradictions", "DETECTED_CONTRADICTIONS"),
        ("decisions", "DECISIONS"),
    )
    sections: List[str] = []
    for key, label in labels:
        items = register.get(key) or []
        if items:
            sections.append(f"- {label}: " + " | ".join(items[:6]))
    if not sections:
        return ""
    return "CONVERSATION_FACT_REGISTER (keep consistent across turns; do not contradict or repeat resolved items):\n" + "\n".join(sections)
