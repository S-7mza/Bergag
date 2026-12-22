"""Deterministic-first spoken/text confirmation classifier for server-side action proposals.

Design rules:
- Loads multilingual lexicon from `data/voice_confirm_lexicon.yaml` (FR / AR / Darija / EN).
- Negation always beats yes ("oui mais non" -> no).
- Ambiguous positive words ("safi", "ok", "mzyan") count as yes ONLY for risk_tier <= 1.
- Tier 3 requires an explicit confirmation keyword ("confirme"/"confirm"/"أكد") + key value repeat.
- Optional cheap LLM fallback is used ONLY for `modify` value extraction or `unclear` replies.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import yaml

_LEXICON_PATH = Path(__file__).resolve().parent / "data" / "voice_confirm_lexicon.yaml"

_CONFIRME_TIER3_TOKENS = ("confirme", "je confirme", "confirm", "i confirm", "أكد", "أؤكد", "أوكد", "مؤكد")


@lru_cache(maxsize=1)
def load_confirm_lexicon() -> Dict[str, List[str]]:
    raw = yaml.safe_load(_LEXICON_PATH.read_text(encoding="utf-8")) or {}
    out: Dict[str, List[str]] = {}
    for bucket in ("yes_explicit", "yes_ambiguous_tier1_only", "no", "modify_cues", "undo_cues"):
        items: List[str] = []
        section = raw.get(bucket) or {}
        if isinstance(section, dict):
            for vals in section.values():
                if isinstance(vals, list):
                    items.extend(str(v).strip().lower() for v in vals if str(v).strip())
        # Sort longest first so multi-word expressions match cleanly
        out[bucket] = sorted(set(items), key=len, reverse=True)
    return out


def _normalize(text: str) -> str:
    s = (text or "").strip().lower()
    # Normalize apostrophes/punctuation without stripping Arabic script or digits
    s = s.replace("’", "'").replace("ـ", "")
    s = re.sub(r"[,.;:!?\(\)\[\]\"«»]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _matches_phrase(norm_text: str, phrase: str) -> bool:
    if not phrase:
        return False
    p = _normalize(phrase)
    if not p:
        return False
    if " " in p or "'" in p:
        return p in norm_text
    # Word boundary that works for both Latin/digits and Arabic words
    pat = rf"(?:^|[\s'\"-]){re.escape(p)}(?:$|[\s'\"-])"
    return bool(re.search(pat, norm_text))


def _extract_numbers(text: str) -> List[float]:
    s = (text or "").replace("\u00a0", " ").replace("\u202f", " ")
    # Collapse French spaced thousands like "12 000" -> "12000"
    s = re.sub(r"(\d)\s+(?=\d{3}\b)", r"\1", s)
    nums: List[float] = []
    for m in re.findall(r"\d+(?:[.,]\d+)?", s):
        try:
            nums.append(float(m.replace(",", ".")))
        except ValueError:
            pass
    return nums


def spell_digits_grouped(value: Any) -> str:
    """Format IDs/amounts into grouped digits for safer voice readback (e.g. '00 12 34 56')."""
    raw = re.sub(r"\s+", "", str(value or ""))
    if not raw:
        return ""
    if raw.isdigit() and len(raw) >= 6:
        return " ".join(raw[i:i + 2] for i in range(0, len(raw), 2))
    return raw


def is_undo_utterance(transcript: str) -> bool:
    norm = _normalize(transcript)
    if not norm:
        return False
    lex = load_confirm_lexicon()
    return any(_matches_phrase(norm, p) for p in lex.get("undo_cues") or [])


def _tier3_key_value_matched(norm_text: str, pending: Optional[Dict[str, Any]]) -> bool:
    if not pending:
        return False
    key_vals = pending.get("key_values") or []
    if not key_vals:
        return True
    flat_text = re.sub(r"\s+", "", norm_text)
    nums = _extract_numbers(norm_text)
    for kv in key_vals:
        kv_str = re.sub(r"\s+", "", str(kv).lower())
        if kv_str and kv_str in flat_text:
            return True
        try:
            kv_num = float(str(kv).replace(",", ".").replace(" ", ""))
            if any(abs(n - kv_num) < 0.01 for n in nums):
                return True
        except ValueError:
            pass
    return False


async def classify_reply(
    transcript: str,
    lang_hint: str = "fr",
    pending: Optional[Dict[str, Any]] = None,
    llm_fn: Optional[Callable[[str, str], Awaitable[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Classify a user's spoken/typed reply to a pending action proposal.

    Returns: {"decision": "yes"|"no"|"modify"|"unclear", "confidence": float, "reason": str, "corrected_values": dict|None}
    """
    raw = (transcript or "").strip()
    norm = _normalize(raw)
    if not norm:
        return {"decision": "unclear", "confidence": 0.0, "reason": "empty", "corrected_values": None}

    lex = load_confirm_lexicon()
    tier = int((pending or {}).get("risk_tier", 2))
    nums = _extract_numbers(raw)

    matched_no = any(_matches_phrase(norm, p) for p in lex.get("no") or [])
    matched_yes_exp = any(_matches_phrase(norm, p) for p in lex.get("yes_explicit") or [])
    matched_yes_amb = any(_matches_phrase(norm, p) for p in lex.get("yes_ambiguous_tier1_only") or [])
    matched_modify = any(_matches_phrase(norm, p) for p in lex.get("modify_cues") or [])

    # 1. Modify with explicit number beats plain yes/no (e.g. "non, mets 12 000", "plutôt 15000")
    if matched_modify and nums:
        corrected: Dict[str, Any] = {"raw_numbers": nums, "raw_text": raw}
        if llm_fn is not None:
            try:
                llm_out = await llm_fn(raw, lang_hint)
                if isinstance(llm_out, dict) and isinstance(llm_out.get("corrected_values"), dict):
                    corrected.update(llm_out["corrected_values"])
            except Exception:
                pass
        return {
            "decision": "modify",
            "confidence": 0.90,
            "reason": "modify_with_number",
            "corrected_values": corrected,
        }

    # 2. Negation ALWAYS beats yes ("oui mais non", "d'accord mais annule")
    if matched_no:
        return {"decision": "no", "confidence": 0.95, "reason": "lexicon_no", "corrected_values": None}

    # 3. Explicit confirmation
    if matched_yes_exp:
        if tier >= 3:
            has_confirme = any(_matches_phrase(norm, p) for p in _CONFIRME_TIER3_TOKENS)
            has_key = _tier3_key_value_matched(norm, pending)
            if not (has_confirme and has_key):
                return {
                    "decision": "unclear",
                    "confidence": 0.55,
                    "reason": "tier3_missing_keyword_or_value",
                    "corrected_values": None,
                }
        return {"decision": "yes", "confidence": 0.95, "reason": "lexicon_yes_explicit", "corrected_values": None}

    # 4. Ambiguous positives ("safi", "ok", "mzyan") -> YES only for tier <= 1
    if matched_yes_amb:
        if tier <= 1:
            return {"decision": "yes", "confidence": 0.88, "reason": "lexicon_yes_tier1", "corrected_values": None}
        return {
            "decision": "unclear",
            "confidence": 0.60,
            "reason": "ambiguous_for_tier",
            "corrected_values": None,
        }

    # 5. Optional cheap LLM fallback for modify/unclear replies only
    if llm_fn is not None:
        try:
            llm_out = await llm_fn(raw, lang_hint)
            if isinstance(llm_out, dict):
                dec = str(llm_out.get("decision") or "unclear").lower()
                if dec in ("yes", "no", "modify", "unclear"):
                    return {
                        "decision": dec,
                        "confidence": max(0.0, min(1.0, float(llm_out.get("confidence") or 0.5))),
                        "reason": "llm_fallback",
                        "corrected_values": llm_out.get("corrected_values"),
                    }
        except Exception:
            pass

    if matched_modify:
        return {"decision": "modify", "confidence": 0.70, "reason": "lexicon_modify_no_number", "corrected_values": None}

    return {"decision": "unclear", "confidence": 0.30, "reason": "no_match", "corrected_values": None}
