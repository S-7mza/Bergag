"""Bidirectional FR <-> AR <-> Darija <-> Arabizi procurement glossary expansion."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List

import yaml

DEFAULT_GLOSSARY_PATH = Path(__file__).parent / "data" / "glossary_ma.yaml"


@lru_cache(maxsize=4)
def load_glossary(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    target = path or DEFAULT_GLOSSARY_PATH
    try:
        if not target.exists():
            return []
        data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        return [t for t in (data.get("terms") or []) if isinstance(t, dict)]
    except Exception:
        return []


def expand_query_terms(query: str, path: Optional[Path] = None) -> List[str]:
    """Return canonical French terms & tags matching Arabic/Darija/Arabizi mentions."""
    q_low = (query or "").lower()
    if not q_low:
        return []
    expanded: List[str] = []
    seen = set()
    for entry in load_glossary(path):
        variants: List[str] = []
        fr = entry.get("term_fr")
        if fr:
            variants.append(str(fr))
        for field in ("abbreviations", "ar", "darija", "latin"):
            variants.extend(str(v) for v in (entry.get(field) or []))

        matched = False
        for v in variants:
            vl = v.lower().strip()
            if not vl:
                continue
            if len(vl) <= 3:
                # Word-boundary match for short tokens like "ao", "cp", "ae", "bdc"
                tokens = q_low.replace("'", " ").replace("-", " ").split()
                if vl in tokens:
                    matched = True
                    break
            elif vl in q_low:
                matched = True
                break

        if matched:
            for candidate in [str(fr or ""), *(str(t) for t in (entry.get("tags") or []))]:
                c = candidate.strip()
                if c and c.lower() not in seen:
                    seen.add(c.lower())
                    expanded.append(c)
    return expanded


from typing import Optional  # noqa: E402
