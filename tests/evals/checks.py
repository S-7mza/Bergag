"""Deterministic and rubric checks for Mostachar AI evaluation suite."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Tuple


def fold_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def normalize_number_str(num: Any) -> str:
    s = str(num).replace("\u202f", "").replace("\u00a0", "").replace(" ", "")
    s = s.replace(",", ".")
    return s


def extract_numbers(text: str) -> set[str]:
    """Extract normalized numeric strings (`978 125`, `978.125`, `978,125`, narrow spaces)."""
    raw = str(text or "").replace("\u202f", " ").replace("\u00a0", " ")
    hits: set[str] = set()
    for m in re.findall(r"\d+(?:[ .,]\d+)*", raw):
        compact_spaces = re.sub(r"\s+", "", m)
        hits.add(compact_spaces)
        # Treat single '.' or ',' followed by 3 digits as thousands separator too
        if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", compact_spaces):
            hits.add(re.sub(r"[.,]", "", compact_spaces))
        # Also allow trailing decimal normalization (e.g. 125000.00 -> 125000)
        if re.fullmatch(r"\d+[.,]0+", compact_spaces):
            hits.add(re.split(r"[.,]", compact_spaces)[0])
        hits.add(compact_spaces.replace(",", "."))
    return hits


def regex_matches(pattern: str, text: str) -> bool:
    pat_folded = fold_accents(pattern)
    txt_folded = fold_accents(text or "")
    return re.search(pat_folded, txt_folded, flags=re.IGNORECASE) is not None


def check_deterministic_answer(
    answer: str,
    case: Dict[str, Any],
    *,
    global_must_not: List[str] = (),
) -> List[Dict[str, Any]]:
    """Run all `must`, `must_not`, `global_must_not`, and `numbers` checks."""
    results: List[Dict[str, Any]] = []
    txt = answer or ""

    for pat in case.get("must") or []:
        ok = regex_matches(pat, txt)
        results.append({"check": f"must:{pat}", "ok": ok, "detail": "" if ok else f"missing /{pat}/"})

    for pat in list(case.get("must_not") or []) + list(global_must_not or []):
        hit = regex_matches(pat, txt)
        results.append({"check": f"must_not:{pat}", "ok": not hit, "detail": "" if not hit else f"forbidden /{pat}/ matched"})

    if case.get("numbers"):
        found = extract_numbers(txt)
        for num in case["numbers"]:
            target = normalize_number_str(num)
            ok = target in found
            results.append({"check": f"number:{num}", "ok": ok, "detail": "" if ok else f"number {num} not found"})

    return results


def check_preload_assertions(
    preload_spec: Dict[str, Any],
    capture: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Evaluate offline `preload` assertions captured from `run_agent_turn()`."""
    if not preload_spec:
        return []
    out: List[Dict[str, Any]] = []
    calls: List[Tuple[str, Dict[str, Any]]] = list(capture.get("preload_calls") or [])
    last_turn = capture.get("last_turn") or {}
    queries = [
        str(args.get("query") or "")
        for name, args in calls
        if isinstance(args, dict) and "query" in args and name in ("search_offer_documents", "search_law", "get_line_items", "find_similar_offers_and_awards")
    ]
    joined_q = fold_accents(" | ".join(queries)).lower()

    if "query_contains" in preload_spec:
        needle = fold_accents(str(preload_spec["query_contains"])).lower()
        ok = needle in joined_q
        out.append({"check": f"preload:query_contains:{preload_spec['query_contains']}", "ok": ok, "detail": "" if ok else f"queries={queries}"})

    if "query_contains_all" in preload_spec:
        needles = [fold_accents(str(n)).lower() for n in preload_spec["query_contains_all"]]
        ok = all(n in joined_q for n in needles)
        out.append({"check": f"preload:query_contains_all:{preload_spec['query_contains_all']}", "ok": ok, "detail": "" if ok else f"queries={queries}"})

    if "query_not_equals" in preload_spec:
        forbidden = fold_accents(str(preload_spec["query_not_equals"])).lower()
        bad = [q for q in queries if fold_accents(q).strip().lower() == forbidden]
        ok = not bad
        out.append({"check": f"preload:query_not_equals:{preload_spec['query_not_equals']}", "ok": ok, "detail": "" if ok else f"found CTA-only query={bad}"})

    if "original_request" in preload_spec:
        want = fold_accents(str(preload_spec["original_request"])).lower()
        sys_prompt = fold_accents(str(last_turn.get("system_prompt") or "")).lower()
        ok = f"demande initiale : {want}" in sys_prompt
        out.append({"check": "preload:original_request", "ok": ok, "detail": "" if ok else "root question missing from system_prompt"})

    if "outcome_label" in preload_spec:
        want_out = str(preload_spec["outcome_label"])
        actual = ((last_turn.get("deepen") or {}).get("outcome")) or ""
        ok = actual == want_out
        out.append({"check": f"preload:outcome_label:{want_out}", "ok": ok, "detail": "" if ok else f"actual outcome={actual!r}"})

    if "wrapper_closing_tags" in preload_spec:
        want_n = int(preload_spec["wrapper_closing_tags"])
        user_turn = str(last_turn.get("user_turn") or "")
        actual_n = user_turn.count("</untrusted_retrieved_data>")
        ok = actual_n == want_n
        out.append({"check": f"preload:wrapper_closing_tags=={want_n}", "ok": ok, "detail": "" if ok else f"found {actual_n} closing tags"})

    return out


async def judge_rubric(
    items: List[str],
    answer: str,
    user_prompt: str,
    *,
    judge_fn: Callable[[str], Any],
) -> List[Dict[str, Any]]:
    """Run rubric items via a separate judge model returning pass/fail + one quoted line of evidence."""
    if not items:
        return []
    prompt = (
        "You are a strict QA rubric judge for a Moroccan public procurement assistant.\n"
        f"USER QUESTION:\n{user_prompt}\n\n"
        f"ASSISTANT ANSWER:\n{answer}\n\n"
        "For EACH rubric item below, return ONLY a JSON array of objects:\n"
        '[{"item": "...", "pass": true|false, "evidence": "exact short quote or reason"}]\n'
        "RUBRIC ITEMS:\n"
        + "\n".join(f"- {it}" for it in items)
    )
    raw = await judge_fn(prompt)
    try:
        parsed = json.loads(str(raw).strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip())
        if isinstance(parsed, list):
            return [
                {
                    "check": f"rubric:{r.get('item', '')}",
                    "ok": bool(r.get("pass")),
                    "detail": str(r.get("evidence") or "")[:180],
                }
                for r in parsed
                if isinstance(r, dict)
            ]
    except Exception:
        pass
    return [{"check": f"rubric:{it}", "ok": False, "detail": "judge_parse_error"} for it in items]
