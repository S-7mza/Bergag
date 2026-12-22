"""Pure URL/page context parser for Radar & Feed pages (Dual-Context support).

Parses `location.pathname + location.search` sent by both Live Voice and Text Chat so
Moustashar automatically locks onto the active buyer/competitor and active URL filters
(e.g. `?b_year=2023`, `?c_year=2024&c_src=bdc&c_nat=fournitures`) while keeping any
pinned BDC/AO anchor intact.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, unquote, urlparse

_ALLOWED_SOURCES = {"all", "bdc", "ao"}
_YEAR_MIN, _YEAR_MAX = 2020, 2035


def _safe_int(raw: Optional[str], lo: int, hi: int) -> Optional[int]:
    if not raw:
        return None
    try:
        v = int(str(raw).strip())
        return v if lo <= v <= hi else None
    except (TypeError, ValueError):
        return None


def _safe_source(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    v = str(raw).strip().lower()
    return v if v in _ALLOWED_SOURCES else None


def _safe_str(raw: Optional[str], max_len: int = 200) -> Optional[str]:
    if not raw:
        return None
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw)).strip()
    return s[:max_len] if s else None


def parse_radar_page_context(page_ctx: Optional[str]) -> Optional[Dict[str, Any]]:
    """Parse a same-origin path+query string into a validated Radar/Feed context dict."""
    raw = (page_ctx or "").strip()
    if not raw or not raw.startswith("/"):
        return None
    # Strip any accidental full origin or scheme while preserving path + query
    parsed = urlparse(raw[:512])
    path = unquote(parsed.path or "").strip()
    qs = parse_qs(parsed.query or "", keep_blank_values=False)

    def _q(key: str) -> Optional[str]:
        vals = qs.get(key)
        return vals[0] if vals else None

    ctx: Optional[Dict[str, Any]] = None

    m_buyer = re.match(r"^/radar/acheteur/([^/]+?)/?$", path, re.IGNORECASE)
    if m_buyer:
        name = _safe_str(m_buyer.group(1), 200)
        if name:
            ctx = {
                "page_kind": "radar_buyer",
                "entity_type": "buyer",
                "entity_name": name,
                "default_view": "buyer_detail",
                "year": _safe_int(_q("b_year") or _q("year"), _YEAR_MIN, _YEAR_MAX),
                "source_type": _safe_source(_q("source_type") or _q("b_src")) or "all",
                "sector": _safe_str(_q("b_sec"), 64),
                "month": _safe_int(_q("b_mo"), 1, 12),
                "amount_band": _safe_str(_q("b_amt"), 48),
                "devis_band": _safe_str(_q("b_dev"), 48),
                "discount_band": _safe_str(_q("b_disc"), 48),
                "raw_path": f"{path}?{parsed.query}"[:300] if parsed.query else path[:300],
            }
    else:
        m_comp = re.match(r"^/radar/concurrent/([^/]+?)/?$", path, re.IGNORECASE)
        if m_comp:
            name = _safe_str(m_comp.group(1), 200)
            if name:
                ctx = {
                    "page_kind": "radar_competitor",
                    "entity_type": "competitor",
                    "entity_name": name,
                    "default_view": "competitor_detail",
                    "year": _safe_int(_q("c_year") or _q("year"), _YEAR_MIN, _YEAR_MAX),
                    "source_type": _safe_source(_q("c_src") or _q("source_type")) or "all",
                    "nature": _safe_str(_q("c_nat"), 64),
                    "month": _safe_int(_q("c_mo"), 1, 12),
                    "amount_band": _safe_str(_q("c_amt"), 48),
                    "devis_band": _safe_str(_q("c_dev"), 48),
                    "discount_band": _safe_str(_q("c_disc"), 48),
                    "raw_path": f"{path}?{parsed.query}"[:300] if parsed.query else path[:300],
                }
        elif path.startswith("/radar"):
            ctx = {
                "page_kind": "radar_home",
                "entity_type": None,
                "entity_name": None,
                "default_view": "opportunities",
                "year": _safe_int(_q("year") or _q("b_year") or _q("c_year"), _YEAR_MIN, _YEAR_MAX),
                "source_type": _safe_source(_q("source_type")) or "all",
                "keyword": _safe_str(_q("q"), 120),
                "buyer": _safe_str(_q("buyer"), 160),
                "winner": _safe_str(_q("winner"), 160),
                "alert": _safe_str(_q("alert"), 48),
                "raw_path": f"{path}?{parsed.query}"[:300] if parsed.query else path[:300],
            }
        elif path in ("/", "/app") or path.startswith("/offres"):
            kw = _safe_str(_q("q") or _q("search"), 120)
            st = _safe_source(_q("source_type") or _q("type"))
            if kw or st or _q("category") or _q("region") or _q("status"):
                ctx = {
                    "page_kind": "feed",
                    "entity_type": None,
                    "entity_name": None,
                    "default_view": None,
                    "keyword": kw,
                    "source_type": st or "all",
                    "category": _safe_str(_q("category"), 64),
                    "region": _safe_str(_q("region"), 64),
                    "status": _safe_str(_q("status"), 32),
                    "raw_path": f"{path}?{parsed.query}"[:300] if parsed.query else path[:300],
                }

    if ctx is None:
        return None
    return {k: v for k, v in ctx.items() if v is not None}


def format_radar_context_for_prompt(
    radar_ctx: Optional[Dict[str, Any]],
    *,
    pinned_portal_id: Optional[int] = None,
    pinned_buyer_name: Optional[str] = None,
) -> str:
    """Format a compact, high-signal prompt block pinning active Radar/Feed context alongside any pinned offer."""
    if not radar_ctx:
        return ""
    kind = radar_ctx.get("page_kind")
    parts = []
    if kind == "radar_buyer" and radar_ctx.get("entity_name"):
        parts.append(f"Active buyer on screen (left pane): {radar_ctx['entity_name']}")
        if radar_ctx.get("year"):
            parts.append(f"year={radar_ctx['year']}")
        if radar_ctx.get("source_type") and radar_ctx["source_type"] != "all":
            parts.append(f"source_type={radar_ctx['source_type']}")
        if radar_ctx.get("sector"):
            parts.append(f"sector={radar_ctx['sector']}")
        if radar_ctx.get("month"):
            parts.append(f"month={radar_ctx['month']}")
        line = " | ".join(parts)
        rule = (
            "Pronouns like 'this buyer', 'ce client', 'had l'entreprise', 'هاد المشتري', or bare year questions "
            "refer to THIS buyer & year filter. Call `query_radar_data(view='buyer_detail')` — query/year/source_type "
            "default automatically to this screen."
        )
        if pinned_portal_id and pinned_buyer_name and pinned_buyer_name.strip().lower() not in radar_ctx["entity_name"].lower():
            rule += f" NOTE: Current Radar buyer differs from pinned offer #{pinned_portal_id} ({pinned_buyer_name}) — keep figures strictly separate!"
        return f"{line}\n{rule}"

    if kind == "radar_competitor" and radar_ctx.get("entity_name"):
        parts.append(f"Active competitor on screen (left pane): {radar_ctx['entity_name']}")
        if radar_ctx.get("year"):
            parts.append(f"year={radar_ctx['year']}")
        if radar_ctx.get("source_type") and radar_ctx["source_type"] != "all":
            parts.append(f"source_type={radar_ctx['source_type']}")
        if radar_ctx.get("nature"):
            parts.append(f"nature={radar_ctx['nature']}")
        if radar_ctx.get("month"):
            parts.append(f"month={radar_ctx['month']}")
        line = " | ".join(parts)
        rule = (
            "Pronouns like 'this competitor', 'ce concurrent', 'هاد الشركة' refer to THIS competitor & year filter. "
            "Call `query_radar_data(view='competitor_detail')` — query/year/source_type default automatically."
        )
        return f"{line}\n{rule}"

    if kind == "radar_home":
        parts.append("ACTIVE PAGE: /radar")
        for k in ("source_type", "year", "keyword", "buyer", "winner", "alert"):
            if radar_ctx.get(k):
                parts.append(f"{k}={radar_ctx[k]}")
        return " | ".join(parts)

    if kind == "feed":
        parts.append("ACTIVE PAGE: Offres feed")
        for k in ("source_type", "keyword", "category", "region", "status"):
            if radar_ctx.get(k):
                parts.append(f"{k}={radar_ctx[k]}")
        return " | ".join(parts)

    return ""
