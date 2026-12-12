"""Write-time enrichment of awards: persisted sector (`sector_slug`) and canonical company (`winner_key`).

One definition, computed once, shared by every Radar query/aggregate.
"""
from __future__ import annotations

from typing import Any, Dict

from src.ingestion.utils import company_group_key

_PLACEHOLDER_WINNERS = {"", "—", "-", "attribué (voir avis ao)"}


def compute_award_enrichment(title_raw: str | None, winner_name: str | None) -> Dict[str, Any]:
    """Pure function: returns the derived columns for one award."""
    from src.engine.competitor_radar import classify_award_sector, sector_catalog_version

    sector = classify_award_sector(title_raw)
    w = (winner_name or "").strip()
    key = None if w.lower() in _PLACEHOLDER_WINNERS else (company_group_key(w) or None)
    return {
        "sector_slug": sector["slug"],
        "sector_confidence": sector["confidence"],
        "sector_version": sector_catalog_version(),
        "winner_key": key,
    }


def enrich_award(award: Any) -> None:
    """Fills derived columns on an Award ORM instance (insert/update hook + backfill)."""
    values = compute_award_enrichment(getattr(award, "title_raw", None), getattr(award, "winner_name", None))
    for col, val in values.items():
        setattr(award, col, val)
