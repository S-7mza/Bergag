"""Write-time enrichment of awards: persisted sector (`sector_slug`) and canonical company (`winner_key`).

One definition, computed once, shared by every Radar query/aggregate.
"""
from __future__ import annotations

from typing import Any, Dict

from src.ingestion.utils import company_group_key

_PLACEHOLDER_WINNERS = {"", "—", "-", "attribué (voir avis ao)"}


def compute_award_enrichment(
    title_raw: str | None,
    winner_name: str | None,
    *,
    designations_text: str | None = None,
    specs_text: str | None = None,
    main_category: str | None = None,
    legal_nature_code: str | None = None,
) -> Dict[str, Any]:
    """Pure function: returns the derived columns for one award."""
    from src.engine.competitor_radar import classify_award_sector, sector_catalog_version

    sector = classify_award_sector(
        title_raw,
        designations_text=designations_text,
        specs_text=specs_text,
        main_category=main_category,
        legal_nature_code=legal_nature_code,
    )
    w = (winner_name or "").strip()
    key = None if w.lower() in _PLACEHOLDER_WINNERS else (company_group_key(w) or None)
    return {
        "sector_slug": sector["slug"],
        "sector_confidence": sector["confidence"],
        "sector_version": sector_catalog_version(),
        "sector_source": str(sector.get("source") or "none")[:24],
        "sector_score": float(sector.get("score") or 0.0),
        "sector_margin": float(sector.get("margin") or 0.0),
        "sector_runner_up": str(sector["runner_up"])[:64] if sector.get("runner_up") else None,
        "sector_match_status": str(sector.get("match_status") or "unresolved")[:16],
        "winner_key": key,
    }


def enrich_award(
    award: Any,
    *,
    designations_text: str | None = None,
    specs_text: str | None = None,
    main_category: str | None = None,
    legal_nature_code: str | None = None,
) -> None:
    """Fills derived columns on an Award ORM instance (preserving manual sector overrides)."""
    values = compute_award_enrichment(
        getattr(award, "title_raw", None),
        getattr(award, "winner_name", None),
        designations_text=designations_text,
        specs_text=specs_text,
        main_category=main_category,
        legal_nature_code=legal_nature_code or getattr(award, "legal_nature_code", None),
    )
    if getattr(award, "sector_source", None) == "manual":
        award.winner_key = values["winner_key"]
        return
    for col, val in values.items():
        setattr(award, col, val)
