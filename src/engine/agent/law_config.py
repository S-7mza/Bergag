"""Dated legal rulebook loader & temporal search (Slice 1B).

Enforces:
- Temporal filtering by `ref_date` (usually `tender.published_at`).
- Explicit preservation of `verified` / `verification_status` / `source_url`.
- Deterministic content hashing for idempotent seeding into `legal_chunks`.
"""

from __future__ import annotations

from datetime import date
import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

DEFAULT_RULES_PATH = Path(__file__).parent / "data" / "legal" / "rules_index.yaml"


def _parse_iso_date(raw: Any) -> Optional[date]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, date):
        return raw
    return date.fromisoformat(str(raw).strip()[:10])


def compute_chunk_hash(source_id: str, article: str, text: str) -> str:
    payload = f"{source_id}|{article}|{text.strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_legal_rules(path: Optional[Path] = None) -> Dict[str, Any]:
    target = path or DEFAULT_RULES_PATH
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    entries: List[Dict[str, Any]] = []
    for item in raw.get("entries") or []:
        if not isinstance(item, dict):
            continue
        norm = dict(item)
        norm["in_force_from_date"] = _parse_iso_date(item.get("in_force_from"))
        norm["in_force_to_date"] = _parse_iso_date(item.get("in_force_to"))
        norm["verified"] = bool(item.get("verified", False))
        norm["verification_status"] = str(
            item.get("verification_status") or ("VERIFIED" if norm["verified"] else "PENDING_REVIEW")
        )
        norm["content_hash"] = compute_chunk_hash(
            str(item.get("source_id") or ""),
            str(item.get("article") or ""),
            str(item.get("text") or ""),
        )
        entries.append(norm)
    return {
        "law_watch_owner": raw.get("law_watch_owner"),
        "last_reviewed": raw.get("last_reviewed"),
        "entries": entries,
    }


def is_in_force(entry: Dict[str, Any], ref_date: Optional[date]) -> bool:
    if ref_date is None:
        return True
    start = entry.get("in_force_from_date") or _parse_iso_date(entry.get("in_force_from"))
    end = entry.get("in_force_to_date") or _parse_iso_date(entry.get("in_force_to"))
    if start is not None and ref_date < start:
        return False
    if end is not None and ref_date > end:
        return False
    return True


def get_config_value(key: str, ref_date: Optional[date] = None, path: Optional[Path] = None) -> Dict[str, Any]:
    """Return dated config value + verification status (never strips `verified` flag)."""
    data = load_legal_rules(path)
    matches = [
        e for e in data["entries"]
        if e.get("config_key") == key and is_in_force(e, ref_date)
    ]
    if not matches:
        return {"found": False, "key": key, "value": None, "verified": False, "label": "inconnu"}
    # Latest effective date wins
    matches.sort(key=lambda e: str(e.get("in_force_from") or ""), reverse=True)
    top = matches[0]
    return {
        "found": True,
        "key": key,
        "value": top.get("config_value"),
        "verified": bool(top.get("verified")),
        "verification_status": top.get("verification_status"),
        "source_url": top.get("source_url"),
        "in_force_from": top.get("in_force_from"),
        "label": "vérifié" if top.get("verified") else "indicatif — à vérifier",
    }


def search_legal_rules(
    query: str,
    *,
    ref_date: Optional[date] = None,
    top_k: int = 5,
    path: Optional[Path] = None,
    expanded_terms: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Deterministic lexical + tag search filtered by `ref_date` (SQLite/offline safe)."""
    data = load_legal_rules(path)
    q_tokens = {tok for tok in (query or "").lower().replace("-", " ").split() if len(tok) >= 2}
    if expanded_terms:
        for term in expanded_terms:
            q_tokens.update(t for t in term.lower().replace("-", " ").split() if len(t) >= 2)

    scored: List[tuple[float, Dict[str, Any]]] = []
    for entry in data["entries"]:
        if not is_in_force(entry, ref_date):
            continue
        tags = {str(t).lower().replace("-", " ") for t in (entry.get("topic_tags") or [])}
        hay = " ".join([
            str(entry.get("source_name") or ""),
            str(entry.get("article") or ""),
            str(entry.get("section_title") or ""),
            str(entry.get("text") or ""),
            " ".join(tags),
        ]).lower()

        score = 0.0
        for tok in q_tokens:
            if tok in tags:
                score += 3.0
            if tok in hay:
                score += 1.0
        if score > 0:
            # Slight tie-break preference for verified entries
            if entry.get("verified"):
                score += 0.25
            scored.append((score, entry))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [
        {
            "id": e["id"],
            "source_id": e["source_id"],
            "source_name": e["source_name"],
            "article": e.get("article"),
            "in_force_from": e.get("in_force_from"),
            "in_force_to": e.get("in_force_to"),
            "authority_level": e.get("authority_level"),
            "verified": bool(e.get("verified")),
            "verification_status": e.get("verification_status"),
            "source_url": e.get("source_url"),
            "text": e.get("text"),
            "content_hash": e["content_hash"],
            "score": round(s, 2),
        }
        for s, e in scored[: max(1, min(10, int(top_k)))]
    ]
