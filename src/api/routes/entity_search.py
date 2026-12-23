"""Fast unified buyer & company search endpoint backed by `mv_entity_search_index`.

Powers the compact "Acheteurs et entreprises · tous secteurs" block on the Home (Offres) page
without aggregating raw `awards` on every keystroke.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any, Dict, List
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user
from src.database.session import get_db_session

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/search", tags=["Unified Search"])


def normalize_search_text(raw: str) -> str:
    """Lowercase, strip French diacritics, fold œ/æ, unify straight/curly apostrophes."""
    s = (raw or "").strip().lower()
    s = s.replace("’", "'").replace("ʼ", "'").replace("`", "'")
    s = s.replace("œ", "oe").replace("æ", "ae")
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).strip()


def escape_sql_like(val: str) -> str:
    """Escape SQL LIKE wildcards so %, _ and \\ are matched literally."""
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def build_entity_response_item(row: Any, *, can_open_radar: bool) -> Dict[str, Any]:
    etype = str(row.entity_type)
    name = str(row.display_name or "").strip()
    enc = quote(name, safe="")
    if etype == "buyer":
        return {
            "entity_type": "buyer",
            "entity_id": str(row.entity_id) if row.entity_id else None,
            "display_name": name,
            "active_offers": int(row.active_offers or 0),
            "past_publications": int(row.past_publications or 0),
            "total_wins": 0,
            "total_awarded_mad": round(float(row.total_awarded_mad or 0.0), 2),
            "dashboard_url": f"/radar/acheteur/{enc}" if can_open_radar else None,
        }
    return {
        "entity_type": "company",
        "entity_id": None,
        "display_name": name,
        "active_offers": 0,
        "past_publications": 0,
        "total_wins": int(row.total_wins or 0),
        "total_awarded_mad": round(float(row.total_awarded_mad or 0.0), 2),
        "dashboard_url": f"/radar/concurrent/{enc}" if can_open_radar else None,
    }


@router.get("/entities")
async def search_entities(
    q: str = Query(..., min_length=1, max_length=160, description="Search query (starts matching at 2 chars)"),
    limit: int = Query(3, ge=1, le=20),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Search all public buyers and awarded companies across all sectors/tabs/filters."""
    q_clean = (q or "").strip()
    q_norm = normalize_search_text(q_clean)
    can_open_radar = str(getattr(user, "role", "viewer")).lower() in ("admin", "analyst") or bool(
        getattr(user, "is_platform_admin", False)
    )

    if len(q_norm) < 2:
        return {
            "query": q_clean,
            "total_count": 0,
            "buyer_count": 0,
            "company_count": 0,
            "can_open_radar": can_open_radar,
            "items": [],
            "buyers_list_url": f"/radar/clients?q={quote(q_clean, safe='')}" if can_open_radar else None,
            "companies_list_url": f"/radar/concurrents?q={quote(q_clean, safe='')}" if can_open_radar else None,
        }

    esc = escape_sql_like(q_norm)
    contains_pat = f"%{esc}%"
    prefix_pat = f"{esc}%"
    word_pat = f"% {esc}%"
    slash_pat = f"%/{esc}%"
    dash_pat = f"%-{esc}%"
    apo_pat = f"%'{esc}%"

    sql = text("""
        WITH matched AS (
            SELECT
                entity_type,
                entity_id,
                display_name,
                norm_name,
                active_offers,
                past_publications,
                total_wins,
                total_awarded_mad,
                CASE
                    WHEN norm_name = :exact_q THEN 0
                    WHEN norm_name LIKE :prefix_pat ESCAPE '\\' THEN 1
                    WHEN norm_name LIKE :word_pat ESCAPE '\\'
                      OR norm_name LIKE :slash_pat ESCAPE '\\'
                      OR norm_name LIKE :dash_pat ESCAPE '\\'
                      OR norm_name LIKE :apo_pat ESCAPE '\\' THEN 2
                    ELSE 3
                END AS match_rank,
                CASE
                    WHEN entity_type = 'buyer' THEN (active_offers * 1000000.0 + past_publications)
                    ELSE (total_awarded_mad + total_wins * 1000.0)
                END AS activity_rank
            FROM mv_entity_search_index
            WHERE norm_name LIKE :contains_pat ESCAPE '\\'
        ),
        counts AS (
            SELECT
                COUNT(*)::int AS total_count,
                COUNT(*) FILTER (WHERE entity_type = 'buyer')::int AS buyer_count,
                COUNT(*) FILTER (WHERE entity_type = 'company')::int AS company_count
            FROM matched
        )
        SELECT
            m.entity_type,
            m.entity_id,
            m.display_name,
            m.active_offers,
            m.past_publications,
            m.total_wins,
            m.total_awarded_mad,
            c.total_count,
            c.buyer_count,
            c.company_count
        FROM matched m
        CROSS JOIN counts c
        ORDER BY m.match_rank ASC, m.activity_rank DESC, m.display_name ASC
        LIMIT :lim
    """)

    try:
        rows = (
            await session.execute(
                sql,
                {
                    "exact_q": q_norm,
                    "prefix_pat": prefix_pat,
                    "word_pat": word_pat,
                    "slash_pat": slash_pat,
                    "dash_pat": dash_pat,
                    "apo_pat": apo_pat,
                    "contains_pat": contains_pat,
                    "lim": limit,
                },
            )
        ).all()
    except Exception as exc:
        logger.warning("[search_entities] query failed: %s: %s", type(exc).__name__, str(exc)[:180])
        return {
            "query": q_clean,
            "total_count": 0,
            "buyer_count": 0,
            "company_count": 0,
            "can_open_radar": can_open_radar,
            "items": [],
            "error": "unavailable",
        }

    if not rows:
        return {
            "query": q_clean,
            "total_count": 0,
            "buyer_count": 0,
            "company_count": 0,
            "can_open_radar": can_open_radar,
            "items": [],
            "buyers_list_url": f"/radar/clients?q={quote(q_clean, safe='')}" if can_open_radar else None,
            "companies_list_url": f"/radar/concurrents?q={quote(q_clean, safe='')}" if can_open_radar else None,
        }

    first = rows[0]
    items: List[Dict[str, Any]] = [
        build_entity_response_item(r, can_open_radar=can_open_radar) for r in rows
    ]
    return {
        "query": q_clean,
        "total_count": int(first.total_count or len(items)),
        "buyer_count": int(first.buyer_count or 0),
        "company_count": int(first.company_count or 0),
        "can_open_radar": can_open_radar,
        "items": items,
        "buyers_list_url": f"/radar/clients?q={quote(q_clean, safe='')}" if can_open_radar else None,
        "companies_list_url": f"/radar/concurrents?q={quote(q_clean, safe='')}" if can_open_radar else None,
    }


@router.get("/scope-counts")
async def search_scope_counts(
    q: str = Query(..., min_length=1, max_length=160),
    source_type: str = Query("bdc", pattern="^(bdc|ao|all)$"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Quick counts of matching tenders in the other tab or among closed offers (never widens silently)."""
    q_norm = normalize_search_text(q)
    if len(q_norm) < 2:
        return {"other_tab": None, "other_tab_count": 0, "closed_count": 0}
    esc = escape_sql_like(q_norm)
    pat = f"%{esc}%"
    other_tab = "ao" if source_type == "bdc" else ("bdc" if source_type == "ao" else None)
    sql = text("""
        SELECT
            COUNT(*) FILTER (WHERE status = 'active' AND deadline_at > NOW() AND source_type = :other_tab)::int AS other_tab_count,
            COUNT(*) FILTER (WHERE (status <> 'active' OR deadline_at <= NOW()) AND (:src = 'all' OR source_type = :src))::int AS closed_count
        FROM tenders t
        LEFT JOIN buyers b ON t.buyer_id = b.id
        WHERE (
            TRANSLATE(REPLACE(REPLACE(LOWER(COALESCE(t.title, '')), 'œ', 'oe'), 'æ', 'ae'),
                'àáâãäåçèéêëìíîïñòóôõöùúûüýÿ’ʼ`', 'aaaaaaceeeeiiiinooooouuuuyy''' || '''' || '''') LIKE :pat ESCAPE '\\'
            OR TRANSLATE(REPLACE(REPLACE(LOWER(COALESCE(b.official_name, '')), 'œ', 'oe'), 'æ', 'ae'),
                'àáâãäåçèéêëìíîïñòóôõöùúûüýÿ’ʼ`', 'aaaaaaceeeeiiiinooooouuuuyy''' || '''' || '''') LIKE :pat ESCAPE '\\'
            OR LOWER(COALESCE(t.reference, '')) LIKE :pat ESCAPE '\\'
        )
    """)
    try:
        r = (await session.execute(sql, {"pat": pat, "other_tab": other_tab or "", "src": source_type})).one()
        return {
            "other_tab": other_tab,
            "other_tab_count": int(r.other_tab_count or 0) if other_tab else 0,
            "closed_count": int(r.closed_count or 0),
        }
    except Exception:
        return {"other_tab": other_tab, "other_tab_count": 0, "closed_count": 0}
