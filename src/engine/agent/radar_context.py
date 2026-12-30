"""Pure URL/page context parser for Radar & Feed pages (Dual-Context support).

Parses `location.pathname + location.search` sent by both Live Voice and Text Chat so
Mostachar automatically locks onto the active buyer/competitor and active URL filters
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


_BUYER_SUBTABS = {"art91", "contrats", "contracts", "winners", "overview"}
_COMPETITOR_SUBTABS = {"marches", "wins", "rivaux", "rivals", "overview"}


def _split_entity_and_subtab(raw_tail: str, known_subtabs: set[str]) -> tuple[Optional[str], Optional[str]]:
    parts = [p for p in str(raw_tail or "").split("/") if p]
    if not parts:
        return None, None
    last_low = parts[-1].strip().lower()
    subtab: Optional[str] = None
    if len(parts) >= 2 and last_low in known_subtabs:
        subtab = last_low
        parts = parts[:-1]
    name = _safe_str("/".join(parts), 200)
    return name, subtab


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

    m_buyer = re.match(r"^/radar/acheteur/(.+?)/?$", path, re.IGNORECASE)
    if m_buyer:
        name, raw_sub = _split_entity_and_subtab(m_buyer.group(1), _BUYER_SUBTABS)
        if name:
            subtab = "contracts" if raw_sub in ("contrats", "contracts") else raw_sub
            b_yr_raw = _q("b_year") or _q("year")
            b_yr = 0 if (b_yr_raw is not None and str(b_yr_raw).strip() == "0") else _safe_int(b_yr_raw, _YEAR_MIN, _YEAR_MAX)
            ctx = {
                "page_kind": "radar_buyer",
                "entity_type": "buyer",
                "entity_name": name,
                "default_view": "buyer_detail",
                "sub_tab": subtab,
                "year": b_yr,
                "all_years": b_yr == 0,
                "source_type": _safe_source(_q("source_type") or _q("b_src")) or "all",
                "sector": _safe_str(_q("b_sec"), 64),
                "month": _safe_int(_q("b_mo"), 1, 12),
                "amount_band": _safe_str(_q("b_amt"), 48),
                "devis_band": _safe_str(_q("b_dev"), 48),
                "discount_band": _safe_str(_q("b_disc"), 48),
                "raw_path": f"{path}?{parsed.query}"[:300] if parsed.query else path[:300],
            }
    else:
        m_comp = re.match(r"^/radar/concurrent/(.+?)/?$", path, re.IGNORECASE)
        if m_comp:
            name, raw_sub = _split_entity_and_subtab(m_comp.group(1), _COMPETITOR_SUBTABS)
            if name:
                subtab = "wins" if raw_sub == "marches" else ("rivals" if raw_sub == "rivaux" else raw_sub)
                c_yr_raw = _q("c_year") or _q("year")
                c_yr = 0 if (c_yr_raw is not None and str(c_yr_raw).strip() == "0") else _safe_int(c_yr_raw, _YEAR_MIN, _YEAR_MAX)
                ctx = {
                    "page_kind": "radar_competitor",
                    "entity_type": "competitor",
                    "entity_name": name,
                    "default_view": "competitor_detail",
                    "sub_tab": subtab,
                    "year": c_yr,
                    "all_years": c_yr == 0,
                    "source_type": _safe_source(_q("c_src") or _q("source_type")) or "all",
                    "nature": _safe_str(_q("c_nat"), 64),
                    "month": _safe_int(_q("c_mo"), 1, 12),
                    "amount_band": _safe_str(_q("c_amt"), 48),
                    "devis_band": _safe_str(_q("c_dev"), 48),
                    "discount_band": _safe_str(_q("c_disc"), 48),
                    "raw_path": f"{path}?{parsed.query}"[:300] if parsed.query else path[:300],
                }
        elif path.startswith("/documents"):
            ctx = {
                "page_kind": "documents",
                "entity_type": None,
                "entity_name": None,
                "default_view": None,
                "tab": _safe_str(_q("tab"), 32) or "readiness",
                "folder": _safe_str(_q("folder"), 96),
                "doc": _safe_str(_q("doc"), 80),
                "action": _safe_str(_q("action"), 32),
                "raw_path": f"{path}?{parsed.query}"[:300] if parsed.query else path[:300],
            }
        elif path.startswith("/pipeline"):
            ctx = {
                "page_kind": "pipeline",
                "entity_type": None,
                "entity_name": None,
                "default_view": None,
                "raw_path": path[:300],
            }
        elif re.match(r"^/dossier/\d+/preparer", path, re.IGNORECASE):
            ctx = {
                "page_kind": "preparation",
                "entity_type": None,
                "entity_name": None,
                "default_view": None,
                "raw_path": path[:300],
            }
        elif path.startswith("/tuner") or path.startswith("/admin/company-profile"):
            ctx = {
                "page_kind": "settings",
                "entity_type": None,
                "entity_name": None,
                "default_view": None,
                "raw_path": path[:300],
            }
        elif path.startswith("/profile") or path.startswith("/notifications"):
            ctx = {
                "page_kind": "profile" if path.startswith("/profile") else "notifications",
                "entity_type": None,
                "entity_name": None,
                "default_view": None,
                "raw_path": path[:300],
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
            from src.engine.agent.feed_filter_service import normalize_filter_dict

            raw_f = {
                "source_type": _q("source_type") or _q("type"),
                "search": _q("q") or _q("search"),
                "buyer_id": _q("buyer_id"),
                "region": _q("region"),
                "category": _q("category"),
                "segment": _q("segment"),
                "urgency": _q("urgency"),
                "published_within": _q("published_within"),
                "status_filter": _q("status_filter") or _q("status"),
                "min_score": _q("min_score"),
                "alignment_filter": _q("alignment_filter"),
                "studio_filter": _q("studio_filter"),
                "integrity_filter": _q("integrity_filter"),
                "ao_type": _q("ao_type"),
                "sort_by": _q("sort_by"),
                "min_estimation": _q("min_estimation"),
                "max_estimation": _q("max_estimation"),
            }
            clean_filters = normalize_filter_dict({k: v for k, v in raw_f.items() if v is not None})
            total_vis = _safe_int(_q("total_visible"), 0, 1000000)
            ctx = {
                "page_kind": "feed",
                "entity_type": None,
                "entity_name": None,
                "default_view": None,
                "filters": clean_filters,
                "keyword": clean_filters.get("search") or None,
                "source_type": clean_filters.get("source_type") or "all",
                "category": clean_filters.get("category") if clean_filters.get("category") != "all" else None,
                "region": clean_filters.get("region") if clean_filters.get("region") != "all" else None,
                "status": clean_filters.get("status_filter") or None,
                "total_visible": total_vis,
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
        if radar_ctx.get("all_years") or radar_ctx.get("year") == 0:
            parts.append("year=all (0)")
        elif radar_ctx.get("year"):
            parts.append(f"year={radar_ctx['year']}")
        if radar_ctx.get("sub_tab"):
            parts.append(f"sub_tab={radar_ctx['sub_tab']}")
        if radar_ctx.get("source_type") and radar_ctx["source_type"] != "all":
            parts.append(f"source_type={radar_ctx['source_type']}")
        if radar_ctx.get("sector"):
            parts.append(f"sector={radar_ctx['sector']}")
        if radar_ctx.get("month"):
            parts.append(f"month={radar_ctx['month']}")
        line = " | ".join(parts)
        rule = (
            "Pronouns like 'this buyer', 'this company', 'ce client', 'cette entreprise', 'had l'entreprise', 'هاد المشتري', 'هاد الشركة', or bare year questions (e.g. '2023') "
            "refer to THIS displayed buyer (NOT the user's own workspace profile). "
            "Call `query_radar_data(view='buyer_detail')` — query/year/source_type default automatically to this screen (pass year=0 for all years or year=2023 for a specific year). "
            "All BDC/AO contracts, titles, amounts, Art. 91 lines, and winners shown on Radar are PUBLIC portal awards — NEVER say BDCs are private."
        )
        if pinned_portal_id and pinned_buyer_name and pinned_buyer_name.strip().lower() not in radar_ctx["entity_name"].lower():
            rule += f" NOTE: Current Radar buyer differs from pinned offer #{pinned_portal_id} ({pinned_buyer_name}) — keep figures strictly separate!"
        return f"{line}\n{rule}"

    if kind == "radar_competitor" and radar_ctx.get("entity_name"):
        parts.append(f"Active competitor on screen (left pane): {radar_ctx['entity_name']}")
        if radar_ctx.get("all_years") or radar_ctx.get("year") == 0:
            parts.append("year=all (0)")
        elif radar_ctx.get("year"):
            parts.append(f"year={radar_ctx['year']}")
        if radar_ctx.get("sub_tab"):
            parts.append(f"sub_tab={radar_ctx['sub_tab']}")
        if radar_ctx.get("source_type") and radar_ctx["source_type"] != "all":
            parts.append(f"source_type={radar_ctx['source_type']}")
        if radar_ctx.get("nature"):
            parts.append(f"nature={radar_ctx['nature']}")
        if radar_ctx.get("month"):
            parts.append(f"month={radar_ctx['month']}")
        line = " | ".join(parts)
        rule = (
            "Pronouns like 'this competitor', 'this company', 'ce concurrent', 'cette société', 'هاد الشركة' (even if ASR transcribes a distorted name like 'izod'/'izo') "
            "refer to THIS displayed competitor (NOT the user's own workspace profile). "
            "Call `query_radar_data(view='competitor_detail')` — query/year/source_type default automatically. "
            "It returns public awarded BDC/AO contracts (`recent_wins`), product/sector breakdown (`top_sectors`/`product_families`), buyers (`top_buyers`), and direct competitors (`direct_rivals`). "
            "For BPDE line items inside a won contract that has `tender_id`, call `get_line_items(portal_id=...)`. All Radar BDC/AO data is PUBLIC — NEVER claim BDCs are private."
        )
        return f"{line}\n{rule}"

    if kind == "documents":
        parts.append("ACTIVE PAGE: Company Documents Hub (/documents)")
        for k in ("tab", "folder", "doc", "action"):
            if radar_ctx.get(k):
                parts.append(f"{k}={radar_ctx[k]}")
        return (
            " | ".join(parts)
            + "\nThe user is inside their Company Documents Hub. ALWAYS call `query_company_documents` for expiry/status/upload questions, "
            "`get_documents_readiness_summary` for readiness/queue questions, and `get_document_renewal_guide` for renewal/how-to questions. "
            "Never invent expiry dates or say a document is missing without querying the vault first."
        )

    if kind == "pipeline":
        return "ACTIVE PAGE: Mes Dossiers (/pipeline) — Focus on active tender deadlines, TGR follow-up statuses, and document blockers from the Documents Hub."

    if kind == "feed":
        f = radar_ctx.get("filters") if isinstance(radar_ctx.get("filters"), dict) else {}
        f_parts = []
        for k, v in f.items():
            if v in (None, "", "all", 0, "score_desc") and k != "source_type":
                continue
            f_parts.append(f"{k}={v}")
        if radar_ctx.get("total_visible") is not None:
            f_parts.append(f"visible_on_screen={radar_ctx['total_visible']}")
        summary = " | ".join(f_parts) if f_parts else "default view"
        return (
            f"ACTIVE PAGE: Home Opportunities Feed (/) — Active filters: {summary}\n"
            "When the user asks about offers/products/counts OR asks to filter/sort/keep specific BDC or AO types, "
            "ALWAYS call `search_and_filter_offers` (use mode='query_only' for questions, 'merge' to refine current filters, "
            "'replace' to apply a new filter set live without reload, or 'reset' to clear filters). "
            "It searches title, reference, buyer, AND line item designations & technical specs."
        )

    if kind == "preparation":
        return "ACTIVE PAGE: Tender Preparation Workspace (/dossier/.../preparer) — Focus on BPDE pricing lines, compliance matrix, missing administrative docs, and Pack Administratif AO ZIP."

    if kind == "settings":
        return "ACTIVE PAGE: Company Settings / Identity — Focus on Art. 29 company profile fields (ICE, RC, IF, CNSS, RIB), scoring preferences, and sector configuration."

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
