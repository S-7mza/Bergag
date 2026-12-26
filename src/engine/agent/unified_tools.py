"""Unified read-only Radar & BDC/AO dossier query tools for Mostachar AI.

Keeps Live Voice lean (~15 tools total instead of 34) while giving BOTH Live Voice and
Text Chat full access to:
- Every Radar/Analytics page (`market_pulse`, `opportunities`, `buyers_ranking`, `active_buyers`,
  `buyer_detail` with year/Art. 91 cap, `competitors_ranking`, `competitor_detail`,
  `seasonality`, `sector_overview`, `ao_awards`, `data_quality`, `award_detail`).
- Every BDC/AO dossier surface (`overview`, `ai_analysis`, `preparation`, `ao_detail`,
  `deliverables`, `search_tenders`, `profile_matches`, `studies`, `pipeline`,
  `outcomes`, `notifications`, `recent_changes`, `company_profiles`).
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, func, or_, select

from src.models.preparation import TenderPreparation
from src.models.tender import AoDetail, Buyer, LineItem, Tender

logger = logging.getLogger(__name__)

_PLACEHOLDER_WINNERS = {
    "infructueux",
    "-",
    "none",
    "non précisé",
    "non precise",
    "attribué (voir avis ao)",
    "attribue (voir avis ao)",
}


def _is_real_winner(name: Any) -> bool:
    s = str(name or "").strip().lower()
    return bool(s) and s not in _PLACEHOLDER_WINNERS and "voir avis" not in s


def _trim_dict_list(items: Any, limit: int, keys: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for raw in (items or [])[: max(1, limit)]:
        if not isinstance(raw, dict):
            continue
        if keys:
            out.append({k: raw[k] for k in keys if k in raw and raw[k] is not None})
        else:
            out.append({k: v for k, v in raw.items() if v is not None})
    return out


class QueryRadarDataArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view: Literal[
        "market_pulse",
        "opportunities",
        "buyers_ranking",
        "active_buyers",
        "buyer_detail",
        "competitors_ranking",
        "competitor_detail",
        "seasonality",
        "sector_overview",
        "ao_awards",
        "keyword_winners",
        "data_quality",
        "award_detail",
    ] = Field(description="Which Radar / Analytics view to read. Use `keyword_winners` when asked which companies/suppliers/vendors sell or win contracts for a product, software, AI tool, license, or service (with deduplicated company names and total sales).")
    source_type: Literal["all", "bdc", "ao"] = Field(default="all")
    query: Optional[str] = Field(
        default=None,
        max_length=200,
        description="Buyer name, competitor name, keyword, or award_id depending on view.",
    )
    year: Optional[int] = Field(
        default=None,
        ge=0,
        le=2035,
        description="Filter by calendar year (e.g. 2023), or 0 for all years.",
    )
    months: Optional[int] = Field(default=None, ge=1, le=60)
    window_months: int = Field(default=12, ge=6, le=24)
    mode: Optional[Literal["rolling", "overall", "year", "active"]] = None
    level: Optional[Literal["segment", "sector", "category", "region"]] = None
    nature: Optional[str] = Field(default=None, max_length=64)
    limit: int = Field(default=8, ge=1, le=20)


class GetDossierDataArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view: Literal[
        "overview",
        "ai_analysis",
        "preparation",
        "ao_detail",
        "deliverables",
        "search_tenders",
        "profile_matches",
        "studies",
        "pipeline",
        "outcomes",
        "notifications",
        "recent_changes",
        "company_profiles",
    ] = Field(description="Which BDC/AO dossier section, live DB view, or search to read.")
    portal_id: Optional[int] = Field(default=None, description="Defaults to active tender when omitted.")
    query: Optional[str] = Field(default=None, max_length=200, description="Keyword/buyer/city/action filter.")
    source_type: Literal["all", "bdc", "ao"] = Field(default="all")
    status: Literal["active", "closed", "all"] = Field(default="active")
    section: Optional[str] = Field(
        default=None,
        max_length=64,
        description="Optional AI analysis section (verdict, pricing, risks, documents, qa, executive_summary, sourcing, legal).",
    )
    limit: int = Field(default=6, ge=1, le=15)


_PRONOUN_ENTITY_QUERIES = {
    "this", "this buyer", "this client", "this competitor", "this company", "current", "current buyer",
    "ce client", "cet acheteur", "ce concurrent", "cette entreprise", "cette société", "lui", "elle",
    "had l'entreprise", "had charika", "had acheteur", "هاد المشتري", "هاد الشركة", "هاد الكليان", "هادا", "هادي",
}


_AR_TO_LAT_MAP = str.maketrans({
    "ا": "a", "أ": "a", "إ": "i", "آ": "a", "ب": "b", "ت": "t", "ث": "t",
    "ج": "j", "ح": "h", "خ": "kh", "د": "d", "ذ": "d", "ر": "r", "ز": "z",
    "س": "s", "ش": "ch", "ص": "s", "ض": "d", "ط": "t", "ظ": "z", "ع": "a",
    "غ": "gh", "ف": "f", "ق": "q", "ك": "k", "ل": "l", "م": "m", "ن": "n",
    "ه": "h", "و": "o", "ي": "i", "ى": "a", "ة": "a", "ؤ": "o", "ئ": "i",
})


def _looks_like_phonetic_alias(query: str, target: str) -> bool:
    """Detect ASR phonetic distortions of the active screen entity (e.g. 'izod' / 'ايزو' for 'ISOMED')."""
    raw_q = (query or "").strip().lower()
    if not raw_q:
        return False
    # Check Latin first, then rough Arabic transliteration (for ASR like 'ايزو' / 'إيزوميد')
    q_lat = re.sub(r"[^a-z0-9]", "", raw_q.translate(_AR_TO_LAT_MAP))
    if q_lat.startswith("ai") and len(q_lat) >= 3:
        q_lat = q_lat[1:]  # Arabic prosthetic alif before ya: 'ايزو' -> 'izo'
    q_al = re.sub(r"[^a-z0-9]", "", raw_q) or q_lat
    t_al = re.sub(r"[^a-z0-9]", "", (target or "").lower())
    if not q_al or not t_al:
        return False
    # Normalize z/s phonetic equivalence (izod/izo vs iso)
    q_norm = q_al.replace("z", "s")
    t_norm = t_al.replace("z", "s")
    if len(q_norm) >= 3 and (q_norm in t_norm or t_norm in q_norm):
        return True
    from difflib import SequenceMatcher
    if len(q_norm) <= 12 and q_norm[0] == t_norm[0] and SequenceMatcher(None, q_norm, t_norm).ratio() >= 0.45:
        return True
    return SequenceMatcher(None, q_norm, t_norm).ratio() >= 0.65


_KW_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "those", "these", "their",
    "into", "about", "like", "etc", "ect", "want", "need", "give", "list", "show",
    "find", "search", "database", "data", "companies", "company", "suppliers", "supplier",
    "vendors", "vendor", "resellers", "reseller", "competitors", "competitor", "winners",
    "winner", "selling", "sell", "sales", "revenue", "turnover", "business", "type",
    "expert", "experts", "who", "which", "what", "won", "win", "winning", "contracts",
    "contract", "awards", "award", "morocco", "maroc", "public", "procurement", "offers",
    "offer", "tenders", "tender", "also", "all", "any", "more", "most", "top", "best",
    "les", "des", "une", "aux", "par", "sur", "dans", "pour", "avec", "sans", "plus",
    "qui", "que", "quoi", "est", "sont", "leur", "leurs", "liste", "societe", "societes",
    "entreprise", "entreprises", "fournisseur", "fournisseurs", "revendeur", "revendeurs",
    "concurrent", "concurrents", "attributaire", "attributaires", "vente", "vendent",
    "chiffre", "affaires", "marche", "marches", "publics", "gagnent", "gagne", "base",
    "donnees", "comme", "type", "domaine", "secteur", "bdc", "ao", "de", "du", "la", "le", "et", "ou", "en",
    "volume", "volumes", "montant", "montants", "total", "totale", "ranked", "principaux",
    "sans", "doublon", "doublons", "duplicate", "duplicates", "deduplique", "dedupliquee",
    "dédupliqué", "dédupliquée", "affaires", "achats", "achat", "renouvellement", "renewal",
    "abonnement", "abonnements", "chkoun", "chkon", "shkoun", "homa", "houma", "charikat",
    "charika", "li", "rab7o", "rabho", "rebro", "daw", "sfa9at", "sfaqa", "safqa",
    "dyal", "dial", "dyalhom", "dialhom", "ch7al", "chhal", "b7al", "bhal", "wa", "w", "f", "fi",
    "mn", "men", "3la", "ila", "had", "hado", "hadchi",
})

_KW_SYNONYM_GROUPS = {
    "licence": ("licence", "licences", "license", "licenses"),
    "licences": ("licence", "licences", "license", "licenses"),
    "license": ("licence", "licences", "license", "licenses"),
    "licenses": ("licence", "licences", "license", "licenses"),
}


_KW_COMPOUND_PHRASE_RE = re.compile(
    r"\b(?:microsoft\s*365|office\s*365|ms\s*365|power\s*bi|google\s*cloud|google\s*workspace|"
    r"creative\s*cloud|claude\s*(?:pro|team|ia|enterprise)|chatgpt\s*(?:plus|business|enterprise|4|5)|"
    r"gemini\s*(?:ai|pro|enterprise)|cursor\s*ai|arc\s*gis)\b",
    re.IGNORECASE,
)


def _extract_keyword_winner_terms(query: str) -> List[str]:
    """Extract clean, deduplicated product/brand/service keywords from a natural-language query."""
    raw = str(query or "").strip()
    if not raw:
        return []
    tokens: List[str] = []
    seen: set[str] = set()

    def _add_term(val: str) -> None:
        tok = re.sub(r"\s+", " ", val.strip()).lower()
        if not tok or tok in seen:
            return
        seen.add(tok)
        tokens.append(tok)

    # 1. Preserve known multi-word product names (e.g. "office 365", "microsoft 365") before splitting
    remainder = raw
    for m in _KW_COMPOUND_PHRASE_RE.finditer(raw):
        _add_term(m.group(0))
    remainder = _KW_COMPOUND_PHRASE_RE.sub(" ", remainder)

    # 2. Keep quoted phrases intact; split the rest on punctuation/whitespace; drop pure numbers like "365"
    for part in re.findall(r'"([^"]+)"|([^,;|/\s]+)', remainder):
        phrase = (part[0] or part[1] or "").strip(" .?!:;()[]{}'\"`")
        phrase = re.sub(r"^(?:[ldLD]['’]|(?:el|al|l)-)", "", phrase)
        if not phrase:
            continue
        low = phrase.lower()
        if low.isdigit():
            continue
        if low in _KW_STOPWORDS or (len(low) < 2) or (len(low) == 2 and low not in {"ia", "ai"}):
            continue
        expanded = _KW_SYNONYM_GROUPS.get(low, (low,))
        for tok in expanded:
            _add_term(tok)
        if len(tokens) >= 12:
            break
    return tokens[:12]


_SPACED_LEGAL_SUFFIX_RE = re.compile(
    r"(?:\s+(?:S\.?\s*A\.?\s*R\.?\s*L\.?(?:\s+A\.?\s*U\.?)?|SARL\s+A\.?\s*U\.?|S\.?\s*A\.?|S\.?\s*N\.?\s*C\.?|S\.?\s*C\.?\s*S\.?))+\s*$",
    re.IGNORECASE,
)


def _clean_winner_label_and_key(raw_name: str, company_group_key_fn: Any, clean_display_fn: Any) -> tuple[str, str]:
    """Normalize spaced Moroccan legal suffixes (e.g. 'CASANET S A' == 'CASANET', 'X SARL A U' == 'X')."""
    base = re.sub(r"\s+", " ", str(raw_name or "").strip())
    stripped = _SPACED_LEGAL_SUFFIX_RE.sub("", base).strip(" ,.-") or base
    return clean_display_fn(stripped), company_group_key_fn(stripped)


def _term_matches_title(title: str, terms: List[str]) -> bool:
    low = (title or "").lower()
    for tok in terms:
        if len(tok) <= 5 or " " not in tok:
            if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", low):
                return True
        elif tok in low:
            return True
    return False


async def tool_query_radar_data(ctx: Any, args: QueryRadarDataArgs) -> Dict[str, Any]:
    """Unified read-only gateway to all Mostachar Radar & Analytics engines (indicatif)."""
    from src.engine.buyer_radar import BuyerRadar
    from src.engine.competitor_radar import CompetitorRadar

    view = args.view
    st = args.source_type or "all"
    q = (args.query or "").strip() or None
    yr = args.year
    rc = getattr(ctx, "radar_context", None) or {}
    if isinstance(rc, dict) and rc:
        rc_kind = rc.get("page_kind")
        rc_entity = (rc.get("entity_name") or "").strip() or None
        is_pronoun = bool(q and q.lower() in _PRONOUN_ENTITY_QUERIES)
        if view == "buyer_detail" and rc_kind == "radar_buyer" and rc_entity and (
            not q or is_pronoun or _looks_like_phonetic_alias(q, rc_entity)
        ):
            q = rc_entity
        elif view == "competitor_detail" and rc_kind == "radar_competitor" and rc_entity and (
            not q or is_pronoun or _looks_like_phonetic_alias(q, rc_entity)
        ):
            q = rc_entity
        if yr is None and view in ("buyer_detail", "competitor_detail", "buyers_ranking", "competitors_ranking", "opportunities", "keyword_winners"):
            if rc.get("all_years"):
                yr = 0
            elif rc.get("year") is not None:
                yr = int(rc["year"])
        if st == "all" and rc.get("source_type") in ("bdc", "ao"):
            st = rc["source_type"]

    # Normalize year=0 ("all years"): get_buyer_dossier takes 0=all, others take None=all.
    yr_explicit = args.year
    eff_yr_other: Optional[int] = None if (yr is None or yr == 0) else int(yr)
    eff_yr_buyer: Optional[int] = int(yr) if yr is not None else None

    lim = max(1, min(20, int(args.limit)))
    ref = f"radar:{view}:{st}:{yr or 'all'}:{(q or '')[:40]}"
    ctx.retrieved_source_refs.add(ref)

    buyer_radar = BuyerRadar(ctx.session)
    comp_radar = CompetitorRadar(ctx.session)

    try:
        if view == "market_pulse":
            from src.core.redis_bus import get_cached_json
            cached = await get_cached_json("bergag:market_pulse")
            if isinstance(cached, dict):
                return {"found": True, "view": view, "source": "cache", "data": cached, "label": "indicatif"}
            act_bdc = int((await ctx.session.execute(select(func.count(Tender.portal_id)).where(Tender.status == "active", Tender.source_type == "bdc"))).scalar() or 0)
            act_ao = int((await ctx.session.execute(select(func.count(Tender.portal_id)).where(Tender.status == "active", Tender.source_type == "ao"))).scalar() or 0)
            from src.models.tender import Award
            aw_cnt = int((await ctx.session.execute(select(func.count(Award.id)))).scalar() or 0)
            return {
                "found": True,
                "view": view,
                "active_bdc": act_bdc,
                "active_ao": act_ao,
                "total_awards": aw_cnt,
                "label": "indicatif",
            }

        if view == "opportunities":
            from src.engine.radar_opportunities import get_radar_opportunities
            eff_st = "ao" if st == "ao" else "bdc"
            eff_mode = args.mode or ("year" if eff_yr_other else "rolling")
            eff_level = args.level or "sector"
            win_m = 6 if args.window_months <= 6 else (24 if args.window_months >= 24 else 12)
            # Load active profile if available
            active_profile = None
            if getattr(ctx, "active_profile_slug", None):
                try:
                    from src.engine.profile_loader import load_profile
                    active_profile = load_profile(ctx.active_profile_slug, tenant_id=ctx.tenant_id)
                except Exception:
                    active_profile = None
            res = await asyncio.wait_for(
                get_radar_opportunities(
                    ctx.session,
                    profile=active_profile,
                    source_type=eff_st,
                    window_months=win_m,
                    mode=eff_mode,
                    year=eff_yr_other,
                    level=eff_level,
                    scope="profile" if active_profile is not None else "all",
                    search_query=q,
                ),
                timeout=12.0,
            )
            niches = []
            for n in (res.get("niches") or [])[:lim]:
                k = n.get("kpis") or {}
                niches.append({
                    "id": n.get("id"),
                    "label": n.get("label"),
                    "verdict": n.get("verdict"),
                    "score": n.get("score"),
                    "n_awards": k.get("n"),
                    "volume_mad": k.get("v"),
                    "median_mad": k.get("p50"),
                    "avg_bidders": k.get("q_mean"),
                    "growth_v": k.get("growth_v"),
                    "hhi": k.get("hhi"),
                    "timing": n.get("timing"),
                })
            return {
                "found": bool(niches),
                "view": view,
                "source_type": eff_st,
                "mode": eff_mode,
                "year": yr,
                "level": eff_level,
                "niches": niches,
                "meta": {k: (res.get("meta") or {}).get(k) for k in ("total_awards", "window_months", "scope", "computed_at")},
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "active_buyers":
            rows = await buyer_radar.get_active_target_buyers(
                source_type=st,
                nature=args.nature,
                buyer_keyword=q,
                limit=lim,
            )
            return {
                "found": bool(rows),
                "view": view,
                "source_type": st,
                "buyers": _trim_dict_list(rows, lim, ["buyer_name", "active_count", "historical_count", "historical_total_mad", "latest_deadline", "art91_status"]),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "buyers_ranking":
            eff_st = st if st in ("bdc", "ao") else "bdc"
            res = await buyer_radar.get_buyer_spending_velocity(
                year=eff_yr_other,
                months=args.months,
                buyer_keyword=q,
                nature=args.nature,
                limit=lim,
                source_type=eff_st,
            )
            items = res if isinstance(res, list) else (res.get("buyers") or res.get("items") or [])
            return {
                "found": bool(items),
                "view": view,
                "source_type": eff_st,
                "year": eff_yr_other,
                "buyers": _trim_dict_list(
                    items,
                    lim,
                    [
                        "buyer_name", "year", "source_type", "bdc_count", "ao_count",
                        "total_spent_mad", "total_mad", "avg_bdc_mad", "budget_exhaustion_pct",
                        "cap_pct", "remaining_cap_mad", "cap_status", "alert_level",
                        "ao_total_mad", "distinct_winners_count", "competition_verdict",
                        "top_winner_name", "top_winner_share_pct", "top_ligne",
                        "contracts_count", "ytd_spend_mad", "avg_devis",
                    ],
                ),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "buyer_detail":
            if not q:
                return {"found": False, "view": view, "error": "Précisez le nom de l'acheteur dans `query`."}
            dossier = await buyer_radar.get_buyer_dossier(
                buyer_name=q,
                year=eff_yr_buyer,
                source_type=st,
            )
            # Fuzzy canonical buyer fallback if literal ilike returned not found
            if not dossier.get("found") and not (dossier.get("years_available") or []):
                try:
                    cands = await buyer_radar.search_buyers(query=q, limit=3)
                    best_b = next((c.get("buyer_name") for c in (cands or []) if isinstance(c, dict) and c.get("buyer_name")), None)
                    if best_b and best_b.strip().lower() != q.lower():
                        q = best_b.strip()
                        dossier = await buyer_radar.get_buyer_dossier(
                            buyer_name=q,
                            year=eff_yr_buyer,
                            source_type=st,
                        )
                except Exception:
                    pass
            # If user asked without explicit year and current default year is empty while older years exist, inspect all years (0)
            if not dossier.get("found") and yr_explicit is None and eff_yr_buyer is None and (dossier.get("years_available") or []):
                dossier_all = await buyer_radar.get_buyer_dossier(buyer_name=q, year=0, source_type=st)
                if dossier_all.get("found"):
                    dossier = dossier_all

            top_w_clean = [
                w for w in (dossier.get("top_winners") or [])
                if _is_real_winner(w.get("winner_name") or w.get("name"))
            ][:8]
            art91_raw_lines = dossier.get("art91_yaml_lines") or dossier.get("lignes_budgetaires") or []
            art91_lines_trimmed = _trim_dict_list(
                art91_raw_lines,
                8,
                [
                    "legal_nature_code", "ligne_label", "macro_category", "bdc_count",
                    "total_spent_mad", "remaining_mad", "exhaustion_pct", "cap_status",
                    "is_unresolved", "top_winner_name", "top_winner_share_pct", "competition_verdict",
                ],
            )
            eff_year_out = dossier.get("active_year") if dossier.get("active_year") is not None else eff_yr_other
            ctx.collected_citations.append({
                "source_type": "radar",
                "source_ref": ref,
                "page_or_article": f"Radar Acheteur · {q[:48]}" + (f" ({eff_year_out})" if eff_year_out else ""),
                "excerpt_preview": f"Dossier acheteur {dossier.get('buyer_name') or q} (type={st}, année={eff_year_out or 'toutes'}).",
                "verification_status": "INDICATIF",
                "verified": False,
            })
            rec_info = dossier.get("reconciliation") if isinstance(dossier.get("reconciliation"), dict) else {}
            act_cnt = dossier.get("active_tenders_count")
            if act_cnt is None:
                act_cnt = dossier.get("active_count")
            if act_cnt is None:
                act_cnt = rec_info.get("active_tenders_count")
            summary_out = dossier.get("summary") or dossier.get("kpis") or dossier.get("summary_kpis")
            return {
                "found": bool(dossier.get("found", True)) or bool(dossier.get("years_available")),
                "has_records_in_scope": bool(dossier.get("found", True)),
                "view": view,
                "buyer_name": dossier.get("buyer_name") or q,
                "source_type": st,
                "year": eff_year_out,
                "years_available": list(dossier.get("years_available") or []),
                "summary": summary_out,
                "channel_mix": dossier.get("channel_mix"),
                "price_corridor": dossier.get("price_corridor"),
                "ao_analytics": dossier.get("ao_analytics"),
                "art91_cap": dossier.get("art91") or dossier.get("art91_status") or dossier.get("cap_status") or dossier.get("art91_summary"),
                "art91_lines": art91_lines_trimmed,
                "concentration": dossier.get("concentration") or dossier.get("supplier_concentration") or dossier.get("overall_concentration"),
                "yearly_breakdown": _trim_dict_list(dossier.get("yearly_breakdown") or dossier.get("by_year"), 6),
                "monthly_breakdown": _trim_dict_list(dossier.get("monthly_breakdown") or dossier.get("monthly") or dossier.get("monthly_seasonality"), 12),
                "top_winners_named": _trim_dict_list(top_w_clean, 8),
                "top_sectors": _trim_dict_list(dossier.get("top_sectors") or dossier.get("sectors") or dossier.get("sector_breakdown"), 8),
                "active_tenders_count": act_cnt,
                "active_tenders": _trim_dict_list(dossier.get("active_tenders"), 6, ["portal_id", "reference", "title", "source_type", "deadline_at", "detail_url"]),
                "before_sales_insights": _trim_dict_list(dossier.get("before_sales_insights"), 6),
                "recent_awards": _trim_dict_list(
                    dossier.get("recent_awards") or dossier.get("awards"),
                    lim,
                    [
                        "award_id", "tender_id", "reference", "title", "title_raw",
                        "winner_name", "amount_ttc", "estimation_mad", "awarded_at",
                        "published_at", "devis_count", "devis_received_count",
                        "source_type", "ligne_label", "award_status", "status",
                    ],
                ),
                "radar_url": f"/radar/acheteur/{quote(str(dossier.get('buyer_name') or q), safe='')}",
                "label": "indicatif",
            }

        if view == "competitors_ranking":
            rows = await comp_radar.get_top_competitors(
                limit=lim,
                title_keyword=q,
                year=eff_yr_other,
                months=args.months,
                nature=args.nature,
                source_type=st,
            )
            items = rows if isinstance(rows, list) else (rows.get("competitors") or rows.get("items") or [])
            return {
                "found": bool(items),
                "view": view,
                "source_type": st,
                "year": eff_yr_other,
                "competitors": _trim_dict_list(
                    items,
                    lim,
                    [
                        "winner_name", "total_wins", "wins_count", "ao_wins", "bdc_wins",
                        "total_awarded_mad", "total_mad", "avg_contract_mad", "avg_mad",
                        "ao_total_mad", "bdc_total_mad", "total_devis", "avg_devis",
                        "distinct_buyers", "top_sector",
                    ],
                ),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "competitor_detail":
            if not q:
                return {"found": False, "view": view, "error": "Précisez le nom du concurrent dans `query`."}
            prof = await comp_radar.get_competitor_profile(
                winner_name=q,
                year=eff_yr_other,
                months=args.months,
                nature=args.nature,
                source_type=st,
            )
            # Fuzzy canonical competitor lookup if exact winner_name/key missed
            if not prof.get("found") and not (prof.get("years_available") or []):
                try:
                    cands = await comp_radar.get_top_competitors(winner_keyword=q, limit=5, source_type=st)
                    cand_items = cands if isinstance(cands, list) else (cands.get("competitors") or cands.get("items") or [])
                    best_w = next((c.get("winner_name") for c in cand_items if isinstance(c, dict) and c.get("winner_name")), None)
                    if best_w and best_w.strip().lower() != q.lower():
                        q = best_w.strip()
                        prof = await comp_radar.get_competitor_profile(
                            winner_name=q,
                            year=eff_yr_other,
                            months=args.months,
                            nature=args.nature,
                            source_type=st,
                        )
                except Exception:
                    pass

            resolved_name = prof.get("winner_name") or q
            yearly_raw = (
                prof.get("yearly_breakdown")
                or prof.get("by_year")
                or ((prof.get("yearly_trend") or {}).get("years") if isinstance(prof.get("yearly_trend"), dict) else None)
            )
            kpis_out = prof.get("kpis") or prof.get("summary") or {
                "total_recorded_wins": prof.get("total_recorded_wins"),
                "priced_wins_count": prof.get("priced_wins_count"),
                "unpriced_wins_count": prof.get("unpriced_wins_count"),
                "total_awarded_mad": prof.get("total_awarded_mad"),
                "avg_amount_mad": prof.get("avg_amount_mad"),
                "unique_buyers_count": prof.get("unique_buyers_count"),
                "ao_summary": prof.get("ao_summary"),
                "bdc_summary": prof.get("bdc_summary"),
                "channel_mix": prof.get("channel_mix"),
                "price_corridor": prof.get("price_corridor"),
                "competition_profile": prof.get("competition_profile"),
                "buyer_concentration": prof.get("buyer_concentration"),
                "yoy_momentum": (prof.get("yearly_trend") or {}).get("momentum_label") if isinstance(prof.get("yearly_trend"), dict) else None,
            }
            kpis_out = {k: v for k, v in kpis_out.items() if v is not None} if isinstance(kpis_out, dict) else kpis_out
            wins_raw = prof.get("recent_wins") or prof.get("recent_awards") or prof.get("awards") or []
            sectors_raw = prof.get("nature_breakdown") or prof.get("top_sectors") or prof.get("sectors") or []
            buyers_raw = prof.get("top_client_buyers_detail") or prof.get("top_buyers") or prof.get("buyers") or []
            rivals_raw = prof.get("rivals_summary") or []
            ctx.collected_citations.append({
                "source_type": "radar",
                "source_ref": ref,
                "page_or_article": f"Radar Concurrent · {str(resolved_name)[:48]}" + (f" ({eff_yr_other})" if eff_yr_other else ""),
                "excerpt_preview": f"Profil concurrent {resolved_name} ({prof.get('total_recorded_wins', len(wins_raw))} marché(s), type={st}, année={eff_yr_other or 'toutes'}).",
                "verification_status": "INDICATIF",
                "verified": False,
            })
            return {
                "found": bool(prof.get("found", True)) or bool(prof.get("years_available")),
                "has_records_in_scope": bool(prof.get("found", True)),
                "view": view,
                "winner_name": resolved_name,
                "source_type": st,
                "year": prof.get("active_year") if prof.get("active_year") is not None else eff_yr_other,
                "years_available": list(prof.get("years_available") or []),
                "kpis": kpis_out,
                "yearly_breakdown": _trim_dict_list(yearly_raw, 8),
                "top_buyers": _trim_dict_list(
                    buyers_raw,
                    8,
                    ["buyer_name", "wins_count", "bdc_count", "ao_count", "total_mad", "avg_mad", "share_pct", "share_count_pct"],
                ),
                "top_sectors": _trim_dict_list(
                    sectors_raw,
                    8,
                    ["nature", "sector", "label", "count", "bdc_count", "ao_count", "total_mad", "avg_mad", "share_pct", "share_count_pct"],
                ),
                "product_families": _trim_dict_list(prof.get("product_families"), 8),
                "direct_rivals": _trim_dict_list(
                    rivals_raw,
                    8,
                    ["winner_name", "wins_count", "same_sector_wins", "total_mad", "same_sector"],
                ),
                "rival_recent_awards": _trim_dict_list(
                    prof.get("rival_awards_at_buyers"),
                    6,
                    ["award_id", "reference", "title", "buyer", "winner_name", "amount_ttc", "nature", "same_sector", "awarded_at"],
                ),
                "before_sales_insights": _trim_dict_list(prof.get("before_sales_insights"), 6),
                "recent_awards": _trim_dict_list(
                    wins_raw,
                    lim,
                    [
                        "award_id", "tender_id", "reference", "title", "title_raw",
                        "nature", "source_type", "buyer", "buyer_name_raw",
                        "amount_ttc", "estimation_mad", "discount_vs_est_pct",
                        "devis_count", "devis_received_count", "awarded_at",
                        "published_at", "award_year",
                    ],
                ),
                "radar_url": f"/radar/concurrent/{quote(str(resolved_name), safe='')}",
                "label": "indicatif",
            }

        if view == "seasonality":
            res = await buyer_radar.get_seasonality_radar(
                nature=args.nature,
                title_keyword=q,
                year=eff_yr_other,
                months=args.months,
                source_type=st,
                date_basis="award",
            )
            monthly_rows = ((res.get("monthly_distribution") or res.get("monthly")) if isinstance(res, dict) else []) or []
            return {
                "found": bool(res) and not bool(res.get("is_filtered_empty") if isinstance(res, dict) else False),
                "view": view,
                "source_type": st,
                "year": eff_yr_other,
                "date_basis": res.get("date_basis") if isinstance(res, dict) else "award",
                "peak_month": res.get("peak_month") if isinstance(res, dict) else None,
                "sweet_spot_month": res.get("sweet_spot_month") if isinstance(res, dict) else None,
                "q4_concentration_pct": res.get("q4_concentration_pct") if isinstance(res, dict) else None,
                "q4_awards_pct": res.get("q4_awards_pct") if isinstance(res, dict) else None,
                "total_awards": res.get("total_awards") if isinstance(res, dict) else None,
                "total_mad": res.get("total_mad") if isinstance(res, dict) else None,
                "seasonality_insight": res.get("seasonality_insight") if isinstance(res, dict) else None,
                "monthly": _trim_dict_list(monthly_rows, 12),
                "by_year": _trim_dict_list((res.get("by_year") if isinstance(res, dict) else []) or [], 6),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "sector_overview":
            eff_st = st if st in ("bdc", "ao") else "bdc"
            res = await comp_radar.get_sector_market_overview(
                title_keyword=q,
                year=eff_yr_other,
                months=args.months,
                source_type=eff_st,
            )
            sectors = (res.get("sectors") if isinstance(res, dict) else res) or []
            return {
                "found": bool(sectors),
                "view": view,
                "source_type": eff_st,
                "year": eff_yr_other,
                "sectors": _trim_dict_list(
                    sectors,
                    lim,
                    [
                        "nature", "sector", "label", "awards_count", "count",
                        "total_mad", "avg_ticket_mad", "avg_ticket", "median_ticket_mad",
                        "median_mad", "share_pct", "distinct_winners", "distinct_buyers",
                        "avg_devis", "peak_month", "sweet_spot_month", "q4_share_pct",
                    ],
                ),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "ao_awards":
            res = await comp_radar.get_ao_awards(
                title_keyword=q,
                year=eff_yr_other,
                months=args.months,
                nature=args.nature,
                limit=lim,
            )
            items = (res.get("items") or res.get("awards") or []) if isinstance(res, dict) else (res or [])
            summary_ao = res.get("summary") if isinstance(res, dict) and res.get("summary") is not None else (
                {
                    k: res[k]
                    for k in ("total_count", "priced_count", "unpriced_count", "named_winner_count", "estimated_count", "total_amount_mad", "total_estimation_mad")
                    if k in res
                }
                if isinstance(res, dict) else None
            )
            return {
                "found": bool(items),
                "view": view,
                "year": eff_yr_other,
                "summary": summary_ao,
                "awards": _trim_dict_list(
                    items,
                    lim,
                    [
                        "award_id", "id", "tender_id", "reference", "title", "title_raw",
                        "nature", "buyer_name", "buyer_name_raw", "winner_name",
                        "amount_ttc", "estimation_mad", "procedure_type", "awarded_at",
                        "published_at", "sector_slug",
                    ],
                ),
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "keyword_winners":
            from collections import Counter
            from sqlalchemy import and_, or_
            from src.engine.company_aliases import clean_display_name, load_company_alias_map
            from src.engine.competitor_radar import (
                _is_ao_award_expr,
                _is_bdc_award_expr,
                _is_postgres_session,
                _named_winner_expr,
            )
            from src.ingestion.utils import company_group_key, is_non_company_winner
            from src.models.tender import Award

            terms = _extract_keyword_winner_terms(q or "")
            if not terms:
                return {
                    "found": False,
                    "view": view,
                    "error": "Précisez des mots-clés produit/service/marque dans `query` (ex: `claude chatgpt gemini`, `office 365`, `veeam`).",
                    "label": "indicatif",
                }
            is_pg = _is_postgres_session(ctx.session)
            filters: List[Any] = [
                Award.status == "Attribué",
                Award.amount_ttc.isnot(None),
                Award.amount_ttc > 0,
                Award.title_raw.isnot(None),
                _named_winner_expr(is_pg=is_pg),
            ]
            if st == "ao":
                filters.append(_is_ao_award_expr())
            elif st == "bdc":
                filters.append(_is_bdc_award_expr())
            if eff_yr_other:
                from datetime import datetime, timezone
                start_dt = datetime(int(eff_yr_other), 1, 1, tzinfo=timezone.utc)
                end_dt = datetime(int(eff_yr_other) + 1, 1, 1, tzinfo=timezone.utc)
                filters.append(and_(Award.published_at >= start_dt, Award.published_at < end_dt))
            if is_pg:
                term_exprs = []
                for tok in terms:
                    esc_re = r"\s*".join(re.escape(p) for p in tok.split()) if " " in tok else re.escape(tok)
                    term_exprs.append(Award.title_raw.op("~*")(rf"\m{esc_re}\M"))
                filters.append(or_(*term_exprs))
            else:
                filters.append(or_(*[Award.title_raw.ilike(f"%{tok}%") for tok in terms]))

            rows = (
                await ctx.session.execute(
                    select(
                        Award.id,
                        Award.compound_ref_key,
                        Award.winner_name,
                        Award.title_raw,
                        Award.amount_ttc,
                        Award.published_at,
                    )
                    .where(*filters)
                    .order_by(Award.published_at.desc())
                    .limit(1500)
                )
            ).all()

            alias_map = await load_company_alias_map(ctx.session)
            seen_award_keys: set[tuple] = set()
            duplicates_merged = 0
            dedup_award_count = 0
            total_volume_ttc = 0.0
            buckets: Dict[str, Dict[str, Any]] = {}

            for aid, comp_ref, w_raw, t_raw, amt_raw, pub_dt in rows:
                title_s = str(t_raw or "").strip()
                if not is_pg and not _term_matches_title(title_s, terms):
                    continue
                winner_s = re.sub(r"\s+", " ", str(w_raw or "").strip())
                if not winner_s or is_non_company_winner(winner_s):
                    continue
                display_label, gk = _clean_winner_label_and_key(winner_s, company_group_key, clean_display_name)
                if not gk:
                    continue
                if gk in alias_map:
                    canon_key, alias_display = alias_map[gk]
                else:
                    canon_key, alias_display = gk, ""
                try:
                    amt = float(amt_raw or 0.0)
                except Exception:
                    amt = 0.0
                if amt <= 0:
                    continue
                ref_norm = str(comp_ref or "").strip().lower()
                row_dedup_key = (ref_norm, canon_key, round(amt, 2)) if ref_norm else (str(aid),)
                if row_dedup_key in seen_award_keys:
                    duplicates_merged += 1
                    continue
                seen_award_keys.add(row_dedup_key)

                dedup_award_count += 1
                total_volume_ttc += amt
                pub_str = pub_dt.strftime("%Y-%m-%d") if pub_dt is not None else ""
                b = buckets.get(canon_key)
                if b is None:
                    b = {
                        "canonical_key": canon_key,
                        "alias_display": alias_display,
                        "display_counts": Counter(),
                        "raw_variants": set(),
                        "award_count": 0,
                        "total_amount_ttc": 0.0,
                        "last_award_date": "",
                        "sample_titles": [],
                        "sample_title_keys": set(),
                    }
                    buckets[canon_key] = b
                elif alias_display and not b["alias_display"]:
                    b["alias_display"] = alias_display
                b["display_counts"][display_label] += 1
                b["raw_variants"].add(winner_s)
                b["award_count"] += 1
                b["total_amount_ttc"] += amt
                if pub_str and pub_str > b["last_award_date"]:
                    b["last_award_date"] = pub_str
                t_norm = re.sub(r"\s+", " ", title_s.lower())[:140]
                if t_norm and t_norm not in b["sample_title_keys"] and len(b["sample_titles"]) < 3:
                    b["sample_title_keys"].add(t_norm)
                    b["sample_titles"].append(title_s[:160])

            winners_out: List[Dict[str, Any]] = []
            merged_name_variants = 0
            for b in buckets.values():
                if b["alias_display"]:
                    best_name = b["alias_display"]
                else:
                    # Prefer most frequent cleaned display name; tie-break by shortest clean name
                    best_name = sorted(b["display_counts"].items(), key=lambda kv: (-kv[1], len(kv[0]), kv[0]))[0][0]
                variants = sorted(b["raw_variants"])
                if len(variants) > 1:
                    merged_name_variants += len(variants) - 1
                cnt = int(b["award_count"])
                tot = round(float(b["total_amount_ttc"]), 2)
                entry: Dict[str, Any] = {
                    "company_name": best_name,
                    "canonical_key": b["canonical_key"],
                    "award_count": cnt,
                    "total_amount_ttc": tot,
                    "avg_amount_ttc": round(tot / cnt, 2) if cnt else 0.0,
                    "last_award_date": b["last_award_date"] or None,
                    "sample_titles": b["sample_titles"],
                }
                if len(variants) > 1:
                    entry["merged_variants"] = variants[:4]
                winners_out.append(entry)

            winners_out.sort(key=lambda x: (-x["total_amount_ttc"], -x["award_count"], x["company_name"]))
            return {
                "found": bool(winners_out),
                "view": view,
                "query": q,
                "matched_terms": terms,
                "source_type": st,
                "year": eff_yr_other or "all",
                "deduplicated_awards_count": dedup_award_count,
                "unique_companies_count": len(winners_out),
                "total_volume_ttc": round(total_volume_ttc, 2),
                "duplicates_merged": duplicates_merged,
                "name_variants_merged": merged_name_variants,
                "truncated_scan": len(rows) >= 1500,
                "winners": winners_out[:lim],
                "radar_url": "/radar",
                "label": "indicatif",
            }

        if view == "data_quality":
            eff_st = st if st in ("bdc", "ao") else "bdc"
            res = await comp_radar.get_data_quality(source_type=eff_st, top_unclassified=min(lim, 8))
            return {
                "found": bool(res),
                "view": view,
                "source_type": eff_st,
                "data": res,
                "label": "indicatif",
            }

        if view == "award_detail":
            if not q:
                return {"found": False, "view": view, "error": "Précisez l'UUID `award_id` dans `query`."}
            res = await comp_radar.get_award_detail(q)
            if isinstance(res, dict) and res.get("linked") and res.get("tender_id"):
                try:
                    tid_int = int(res["tender_id"])
                    t_row = (
                        await ctx.session.execute(
                            select(Tender, Buyer.official_name)
                            .outerjoin(Buyer, Tender.buyer_id == Buyer.id)
                            .where(Tender.portal_id == tid_int)
                        )
                    ).first()
                    li_rows = (
                        await ctx.session.execute(
                            select(LineItem)
                            .where(LineItem.tender_id == tid_int)
                            .order_by(LineItem.item_order)
                            .limit(15)
                        )
                    ).scalars().all()
                    if t_row:
                        t_obj, b_name = t_row
                        res["tender"] = {
                            "portal_id": int(t_obj.portal_id),
                            "source_type": t_obj.source_type,
                            "reference": t_obj.reference,
                            "title": t_obj.title,
                            "buyer_name": b_name,
                            "status": t_obj.status,
                            "url": f"/{'ao' if (t_obj.source_type or '').lower() == 'ao' else 'avis'}/{int(t_obj.portal_id)}",
                        }
                    res["line_items"] = [
                        {
                            "line_no": int(li.item_order),
                            "designation": (li.designation or "")[:200],
                            "technical_specs": (li.technical_specs or "")[:260] if li.technical_specs else None,
                            "unit": li.unit,
                            "quantity": float(li.quantity) if li.quantity is not None else None,
                        }
                        for li in li_rows
                    ]
                except Exception:
                    pass
            return {"found": bool(res and res.get("found", True)), "view": view, "award": res, "label": "indicatif"}

        return {"found": False, "error": f"Vue Radar non supportée : {view}"}
    except asyncio.TimeoutError:
        return {"found": False, "view": view, "error": "Le calcul Radar a dépassé le délai (12s) — précisez un filtre (acheteur, année ou mot-clé)."}
    except Exception as exc:
        logger.warning("[query_radar_data] view=%s err=%s:%s", view, type(exc).__name__, str(exc)[:200])
        return {"found": False, "view": view, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


async def tool_get_dossier_data(ctx: Any, args: GetDossierDataArgs) -> Dict[str, Any]:
    """Unified read-only gateway to all BDC/AO dossier data (AI analysis, Prep, AO details, Deliverables, Search)."""
    view = args.view
    pid = int(ctx.portal_id) if (ctx.portal_id is not None and args.portal_id is None) else (int(args.portal_id) if args.portal_id is not None else None)
    lim = max(1, min(15, int(args.limit)))

    if view == "search_tenders":
        stmt = select(Tender, Buyer.official_name).outerjoin(Buyer, Tender.buyer_id == Buyer.id)
        if args.source_type in ("bdc", "ao"):
            stmt = stmt.where(Tender.source_type == args.source_type)
        if args.status == "active":
            stmt = stmt.where(Tender.status == "active")
        elif args.status == "closed":
            stmt = stmt.where(Tender.status != "active")
        q = (args.query or "").strip()
        if q:
            pat = f"%{q}%"
            stmt = stmt.where(or_(Tender.title.ilike(pat), Tender.reference.ilike(pat), Tender.execution_location.ilike(pat), Buyer.official_name.ilike(pat)))
        stmt = stmt.order_by(desc(Tender.published_at)).limit(lim)
        rows = (await ctx.session.execute(stmt)).all()
        results = [
            {
                "portal_id": int(t.portal_id),
                "source_type": t.source_type,
                "reference": t.reference,
                "title": (t.title or "")[:140],
                "buyer_name": bname,
                "location": t.execution_location,
                "status": t.status,
                "deadline_at": t.deadline_at.isoformat() if t.deadline_at else None,
                "url": f"/{'ao' if (t.source_type or '').lower() == 'ao' else 'avis'}/{int(t.portal_id)}",
            }
            for t, bname in rows
        ]
        return {"found": bool(results), "view": view, "count": len(results), "offers": results}

    # ── New live DB views that work with or without an active portal_id ──
    if view == "company_profiles":
        try:
            from src.models.profile import CompanyProfile
            stmt = select(CompanyProfile).where(CompanyProfile.tenant_id == ctx.tenant_id)
            if args.status == "active":
                stmt = stmt.where(CompanyProfile.is_active.is_(True))
            stmt = stmt.order_by(CompanyProfile.profile_name).limit(lim)
            rows = (await ctx.session.execute(stmt)).scalars().all()
            return {
                "found": bool(rows),
                "view": view,
                "count": len(rows),
                "profiles": [
                    {
                        "id": str(p.id),
                        "profile_name": p.profile_name,
                        "profile_slug": p.profile_slug,
                        "parent_slug": p.parent_slug,
                        "is_active": bool(p.is_active),
                    }
                    for p in rows
                ],
            }
        except Exception as exc:
            logger.warning("[get_dossier_data] company_profiles failed: %s", type(exc).__name__)
            return {"found": False, "view": view, "error": str(exc)[:140]}

    if view == "notifications":
        try:
            from src.models.notification import Notification
            stmt = select(Notification).where(Notification.tenant_id == ctx.tenant_id, Notification.archived_at.is_(None))
            if getattr(ctx, "user_email", None):
                stmt = stmt.where(Notification.user_email == ctx.user_email)
            if pid is not None:
                stmt = stmt.where(Notification.portal_id == pid)
            if args.query:
                qpat = f"%{args.query.strip()}%"
                stmt = stmt.where(or_(Notification.title.ilike(qpat), Notification.body.ilike(qpat), Notification.category.ilike(qpat)))
            if args.status == "active":
                stmt = stmt.where(Notification.is_read.is_(False))
            stmt = stmt.order_by(desc(Notification.created_at)).limit(lim)
            rows = (await ctx.session.execute(stmt)).scalars().all()
            return {
                "found": bool(rows),
                "view": view,
                "count": len(rows),
                "notifications": [
                    {
                        "priority": n.priority,
                        "category": n.category,
                        "event_type": n.event_type,
                        "portal_id": int(n.portal_id) if n.portal_id is not None else None,
                        "title": (n.title or "")[:140],
                        "body": (n.body or "")[:200],
                        "is_read": bool(n.is_read),
                        "action_url": n.action_url,
                        "created_at": n.created_at.isoformat() if getattr(n, "created_at", None) else None,
                    }
                    for n in rows
                ],
            }
        except Exception as exc:
            logger.warning("[get_dossier_data] notifications failed: %s", type(exc).__name__)
            return {"found": False, "view": view, "error": str(exc)[:140]}

    if view == "pipeline":
        try:
            from src.models.profile import UserTenderAction
            stmt = (
                select(UserTenderAction, Tender.reference, Tender.title, Tender.source_type, Tender.deadline_at)
                .outerjoin(Tender, UserTenderAction.tender_id == Tender.portal_id)
                .where(UserTenderAction.tenant_id == ctx.tenant_id)
            )
            if pid is not None:
                stmt = stmt.where(UserTenderAction.tender_id == pid)
            if args.query:
                stmt = stmt.where(UserTenderAction.action.ilike(f"%{args.query.strip()}%"))
            stmt = stmt.order_by(desc(UserTenderAction.actioned_at)).limit(lim)
            rows = (await ctx.session.execute(stmt)).all()
            return {
                "found": bool(rows),
                "view": view,
                "count": len(rows),
                "actions": [
                    {
                        "portal_id": int(a.tender_id),
                        "source_type": st_val,
                        "reference": ref_val,
                        "title": (t_title or "")[:120],
                        "action": a.action,
                        "rejection_reason": a.rejection_reason,
                        "user_notes": (a.user_notes or "")[:200] if a.user_notes else None,
                        "user_email": a.user_email,
                        "actioned_at": a.actioned_at.isoformat() if a.actioned_at else None,
                        "deadline_at": dl.isoformat() if dl else None,
                    }
                    for a, ref_val, t_title, st_val, dl in rows
                ],
            }
        except Exception as exc:
            logger.warning("[get_dossier_data] pipeline failed: %s", type(exc).__name__)
            return {"found": False, "view": view, "error": str(exc)[:140]}

    if view == "recent_changes":
        try:
            from src.models.tender import TenderChangeLog
            stmt = select(TenderChangeLog)
            if pid is not None:
                stmt = stmt.where(TenderChangeLog.portal_id == pid)
            if args.query:
                qpat = f"%{args.query.strip()}%"
                stmt = stmt.where(or_(TenderChangeLog.field_name.ilike(qpat), TenderChangeLog.new_value.ilike(qpat)))
            stmt = stmt.order_by(desc(TenderChangeLog.detected_at)).limit(lim)
            rows = (await ctx.session.execute(stmt)).scalars().all()
            return {
                "found": bool(rows),
                "view": view,
                "portal_id": pid,
                "count": len(rows),
                "changes": [
                    {
                        "portal_id": int(c.portal_id),
                        "field_name": c.field_name,
                        "old_value": (c.old_value or "")[:160] if c.old_value else None,
                        "new_value": (c.new_value or "")[:160] if c.new_value else None,
                        "detected_at": c.detected_at.isoformat() if c.detected_at else None,
                    }
                    for c in rows
                ],
            }
        except Exception as exc:
            logger.warning("[get_dossier_data] recent_changes failed: %s", type(exc).__name__)
            return {"found": False, "view": view, "error": str(exc)[:140]}

    if view == "outcomes":
        try:
            from src.models.tender import TenderOutcome
            stmt = (
                select(TenderOutcome, Tender.reference, Tender.title, Tender.source_type)
                .outerjoin(Tender, TenderOutcome.tender_id == Tender.portal_id)
            )
            if pid is not None:
                stmt = stmt.where(TenderOutcome.tender_id == pid)
            elif args.query:
                qpat = f"%{args.query.strip()}%"
                stmt = stmt.where(or_(TenderOutcome.outcome_status.ilike(qpat), TenderOutcome.winner_name.ilike(qpat), Tender.title.ilike(qpat)))
            stmt = stmt.order_by(desc(TenderOutcome.last_checked_at)).limit(lim)
            rows = (await ctx.session.execute(stmt)).all()
            return {
                "found": bool(rows),
                "view": view,
                "count": len(rows),
                "outcomes": [
                    {
                        "portal_id": int(o.tender_id),
                        "source_type": st_val,
                        "reference": ref_val,
                        "title": (t_title or "")[:120],
                        "outcome_status": o.outcome_status,
                        "winner_name": o.winner_name,
                        "awarded_amount_ttc": float(o.awarded_amount_ttc) if o.awarded_amount_ttc is not None else None,
                        "devis_count": o.devis_count,
                        "awarded_at": o.awarded_at.isoformat() if o.awarded_at else None,
                        "cancellation_mode": o.cancellation_mode,
                        "cancellation_reason": (o.cancellation_reason or "")[:200] if o.cancellation_reason else None,
                    }
                    for o, ref_val, t_title, st_val in rows
                ],
            }
        except Exception as exc:
            logger.warning("[get_dossier_data] outcomes failed: %s", type(exc).__name__)
            return {"found": False, "view": view, "error": str(exc)[:140]}

    if view == "studies":
        try:
            from src.models.tenant import TenderStudy
            stmt = select(TenderStudy).where(TenderStudy.tenant_id == ctx.tenant_id)
            if pid is not None:
                stmt = stmt.where(TenderStudy.portal_id == pid)
            if args.query:
                stmt = stmt.where(TenderStudy.study_status.ilike(f"%{args.query.strip()}%"))
            stmt = stmt.order_by(desc(TenderStudy.updated_at)).limit(lim)
            rows = (await ctx.session.execute(stmt)).scalars().all()
            return {
                "found": bool(rows),
                "view": view,
                "count": len(rows),
                "studies": [
                    {
                        "portal_id": int(s.portal_id),
                        "source_type": s.source_type,
                        "study_status": s.study_status,
                        "ai_diagnosis": s.ai_diagnosis if isinstance(s.ai_diagnosis, dict) else None,
                        "study_markdown_preview": (s.study_markdown or "")[:600] if s.study_markdown else None,
                        "created_by_email": s.created_by_email,
                    }
                    for s in rows
                ],
            }
        except Exception as exc:
            logger.warning("[get_dossier_data] studies failed: %s", type(exc).__name__)
            return {"found": False, "view": view, "error": str(exc)[:140]}

    if view == "profile_matches":
        try:
            from src.models.profile import CompanyProfile, ProfileMatch
            stmt = (
                select(ProfileMatch, CompanyProfile.profile_name, CompanyProfile.profile_slug, Tender.reference, Tender.title)
                .outerjoin(CompanyProfile, ProfileMatch.profile_id == CompanyProfile.id)
                .outerjoin(Tender, ProfileMatch.tender_id == Tender.portal_id)
                .where(ProfileMatch.tenant_id == ctx.tenant_id)
            )
            if pid is not None:
                stmt = stmt.where(ProfileMatch.tender_id == pid)
            else:
                if args.status == "active":
                    stmt = stmt.where(Tender.status == "active")
                if args.source_type in ("bdc", "ao"):
                    stmt = stmt.where(Tender.source_type == args.source_type)
            if args.query:
                qpat = f"%{args.query.strip()}%"
                stmt = stmt.where(or_(CompanyProfile.profile_name.ilike(qpat), CompanyProfile.profile_slug.ilike(qpat), Tender.title.ilike(qpat)))
            stmt = stmt.order_by(desc(ProfileMatch.overall_score)).limit(lim)
            rows = (await ctx.session.execute(stmt)).all()
            return {
                "found": bool(rows),
                "view": view,
                "portal_id": pid,
                "count": len(rows),
                "matches": [
                    {
                        "portal_id": int(m.tender_id),
                        "reference": ref_val,
                        "title": (t_title or "")[:120],
                        "profile_name": pname,
                        "profile_slug": pslug,
                        "overall_score": float(m.overall_score) if m.overall_score is not None else None,
                        "coverage_score": float(m.coverage_score) if m.coverage_score is not None else None,
                        "semantic_score": float(m.semantic_score) if m.semantic_score is not None else None,
                        "feasibility_score": float(m.feasibility_score) if m.feasibility_score is not None else None,
                        "commercial_score": float(m.commercial_score) if m.commercial_score is not None else None,
                        "ai_matching_rate": float(m.ai_matching_rate) if m.ai_matching_rate is not None else None,
                        "recommendation": m.decision_recommendation,
                        "red_flags": list(m.red_flags or [])[:5],
                        "reasoning_preview": (m.llm_reasoning or "")[:240] if m.llm_reasoning else None,
                    }
                    for m, pname, pslug, ref_val, t_title in rows
                ],
            }
        except Exception as exc:
            logger.warning("[get_dossier_data] profile_matches failed: %s", type(exc).__name__)
            return {"found": False, "view": view, "error": str(exc)[:140]}

    if pid is None:
        return {"found": False, "view": view, "error": "Aucune offre active (`portal_id` manquant)."}

    async def _load_ai_summary() -> Optional[Dict[str, Any]]:
        try:
            from src.models.ai_auto import AiAnalysisRun
            run = (
                await ctx.session.execute(
                    select(AiAnalysisRun)
                    .where(AiAnalysisRun.tenant_id == ctx.tenant_id, AiAnalysisRun.portal_id == pid)
                    .order_by(desc(AiAnalysisRun.created_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if run is None:
                return None
            from src.engine.agent.orchestrator import load_latest_analysis_digest
            _cta, digest = await load_latest_analysis_digest(ctx.session, tenant_id=ctx.tenant_id, portal_id=pid)
            rjson = run.result_json if isinstance(run.result_json, dict) else {}
            return {
                "run_id": str(run.id),
                "status": getattr(run, "status", None),
                "model": getattr(run, "model", None),
                "schema_version": getattr(run, "schema_version", None),
                "created_at": run.created_at.isoformat() if getattr(run, "created_at", None) else None,
                "digest": digest,
                "available_sections": sorted(rjson.keys())[:24] if rjson else [],
                "_result_json": rjson,
            }
        except Exception as exc:
            logger.debug("[get_dossier_data] ai_analysis lookup failed: %s", type(exc).__name__)
            return None

    async def _load_annexe_a_sim(saved_override: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        try:
            from src.engine.cost_estimator import CostEstimator
            from src.models.tender import LineItem

            t = (await ctx.session.execute(select(Tender).where(Tender.portal_id == pid))).scalar_one_or_none()
            if t is None:
                return None
            li_rows = list(
                (
                    await ctx.session.execute(
                        select(LineItem).where(LineItem.tender_id == pid).order_by(LineItem.item_order)
                    )
                ).scalars().all()
            )
            t_source = getattr(t, "source_type", "bdc") or "bdc"
            ao_est = None
            if t_source == "ao":
                ao_row = (await ctx.session.execute(select(AoDetail).where(AoDetail.tender_id == pid))).scalar_one_or_none()
                if ao_row and ao_row.estimation_mad is not None and float(ao_row.estimation_mad) > 0:
                    ao_est = float(ao_row.estimation_mad)
            est = CostEstimator.estimate_tender(
                portal_id=pid,
                source_type=t_source,
                title=t.title or "",
                line_items=li_rows,
                ao_estimation_mad=ao_est,
                target_margin_pct=25.0,
                default_logistics_mad=1500.0,
                default_tva_rate=20.0,
                saved_override=saved_override,
            )
            return {
                "estimation_source": est.get("estimation_source"),
                "amount_semantics": est.get("amount_semantics"),
                "is_sourced": est.get("is_sourced"),
                "is_priceable": est.get("is_priceable"),
                "is_complete_estimate": est.get("is_complete_estimate"),
                "priced_lines_count": est.get("priced_lines_count"),
                "verified_lines_count": est.get("verified_lines_count"),
                "unresolved_lines_count": est.get("unresolved_lines_count"),
                "invalid_lines_count": est.get("invalid_lines_count"),
                "confidence": est.get("confidence"),
                "confidence_dimensions": est.get("confidence_dimensions"),
                "cost_min_ht": est.get("cost_min_ht"),
                "base_cost_ht": est.get("base_cost_ht"),
                "cost_max_ht": est.get("cost_max_ht"),
                "logistics_cost_mad": est.get("logistics_cost_mad"),
                "cost_breakdown_mode": est.get("cost_breakdown_mode"),
                "cost_components_ht": est.get("cost_components_ht"),
                "cost_total_ht": round(float(est.get("base_cost_ht") or 0) + float(est.get("logistics_cost_mad") or 0), 2),
                "target_margin_pct": est.get("target_margin_pct"),
                "margin_basis": est.get("margin_basis"),
                "markup_on_cost_pct": est.get("markup_on_cost_pct"),
                "gross_margin_on_price_pct": est.get("gross_margin_on_price_pct"),
                "tva_rate": est.get("tva_rate"),
                "floor_price_ttc": est.get("floor_price_ttc"),
                "selling_price_ht": est.get("selling_price_ht"),
                "recommended_bid_ttc": est.get("recommended_bid_ttc"),
                "gross_margin_mad": est.get("gross_margin_mad"),
                "pricing_warning_type": est.get("pricing_warning_type"),
                "article_91_compliance": est.get("article_91_compliance"),
                "price_zone_rules": est.get("price_zone_rules"),
                "line_estimates": [
                    {
                        "item_order": le.get("item_order"),
                        "designation": (le.get("designation") or "")[:120],
                        "unit": le.get("unit"),
                        "quantity": le.get("quantity"),
                        "quantity_invalid": le.get("quantity_invalid"),
                        "unit_min_ht": le.get("unit_min_ht"),
                        "unit_cost_ht": le.get("unit_cost_ht"),
                        "unit_max_ht": le.get("unit_max_ht"),
                        "line_total_ht": le.get("line_total_ht"),
                        "category": le.get("category"),
                        "pricing_basis": le.get("pricing_basis"),
                        "price_status": le.get("price_status"),
                        "match_trace": le.get("match_trace"),
                        "evidence": le.get("evidence"),
                        "confidence_dimensions": le.get("confidence_dimensions"),
                        "rationale": le.get("rationale"),
                        "is_overridden": le.get("is_overridden"),
                    }
                    for le in (est.get("line_estimates") or [])[:15]
                ],
                "warnings": est.get("warnings") or [],
            }
        except Exception as exc:
            logger.debug("[get_dossier_data] annexe_a simulation failed: %s", type(exc).__name__)
            return None

    async def _load_prep() -> Optional[Dict[str, Any]]:
        prep = (
            await ctx.session.execute(
                select(TenderPreparation)
                .where(TenderPreparation.tenant_id == ctx.tenant_id, TenderPreparation.portal_id == pid)
            )
        ).scalar_one_or_none()
        meta = dict(prep.analysis_meta or {}) if prep is not None else {}
        annexe_a = await _load_annexe_a_sim(meta.get("pricing_override"))
        if prep is None:
            if annexe_a is None:
                return None
            return {
                "source_type": annexe_a.get("source_type") or "bdc",
                "pricing_override": None,
                "annexe_a_simulation": annexe_a,
                "checklist_total": 0,
                "checklist_done": 0,
                "checklist_preview": [],
                "sourcing_items": [],
                "profiles_count": 0,
                "equipment_count": 0,
                "notes": "",
                "updated_by": None,
            }
        chk = list(prep.checklist or [])
        done_cnt = sum(1 for c in chk if isinstance(c, dict) and c.get("status") == "done")
        return {
            "source_type": prep.source_type,
            "pricing_override": meta.get("pricing_override"),
            "annexe_a_simulation": annexe_a,
            "checklist_total": len(chk),
            "checklist_done": done_cnt,
            "checklist_preview": [
                {"title": c.get("title"), "status": c.get("status"), "blocking": bool(c.get("blocking"))}
                for c in chk[:8]
                if isinstance(c, dict)
            ],
            "sourcing_items": [
                {
                    "item_order": s.get("item_order"),
                    "designation": (s.get("designation") or "")[:90],
                    "qty": s.get("quantity"),
                    "buy_price_ht": s.get("buy_price_ht"),
                    "margin_pct": s.get("margin_pct"),
                    "sell_price_ht": s.get("sell_price_ht"),
                    "supplier_name": s.get("supplier_name"),
                }
                for s in (prep.sourcing_items or [])[:10]
                if isinstance(s, dict)
            ],
            "profiles_count": len(prep.profiles_needed or []),
            "equipment_count": len(prep.equipment_needed or []),
            "notes": (prep.notes or "")[:300],
            "updated_by": prep.updated_by,
        }

    async def _load_ao() -> Optional[Dict[str, Any]]:
        ao = (await ctx.session.execute(select(AoDetail).where(AoDetail.tender_id == pid))).scalar_one_or_none()
        if ao is None:
            return None
        return {
            "procedure_type": ao.procedure_type,
            "procedure_label": ao.procedure_label,
            "attribution_mode": ao.attribution_mode,
            "contract_form": ao.contract_form,
            "is_alloti": ao.is_alloti,
            "lots_count": ao.lots_count,
            "lots": _trim_dict_list(ao.lots or [], 10),
            "estimation_mad": float(ao.estimation_mad) if ao.estimation_mad is not None else None,
            "caution_provisoire_mad": float(ao.caution_provisoire_mad) if ao.caution_provisoire_mad is not None else None,
            "visite_obligatoire": bool(ao.visite_obligatoire),
            "visite_date": ao.visite_date,
            "references_requises": list(ao.references_requises or [])[:6],
            "dce_status": ao.dce_status,
            "dce_url": ao.dce_url,
        }

    if view == "ai_analysis":
        ai = await _load_ai_summary()
        if ai is None:
            return {"found": False, "view": view, "portal_id": pid, "status": "not_run_yet", "results_url": f"/dossier/{pid}/analyse"}
        rjson = ai.pop("_result_json", {}) or {}
        if args.section:
            sec = args.section.strip().lower()
            matched: Dict[str, Any] = {}
            if isinstance(ai.get("digest"), dict):
                matched.update({k: v for k, v in ai["digest"].items() if sec in k.lower()})
            if isinstance(rjson, dict):
                for k, v in rjson.items():
                    if sec in k.lower() and k not in matched:
                        import json as _json
                        raw_s = _json.dumps(v, ensure_ascii=False, default=str)
                        matched[k] = v if len(raw_s) <= 2400 else raw_s[:2400] + "…"
            if matched:
                ctx.retrieved_source_refs.add(f"v3:{pid}:{sec}")
                return {"found": True, "view": view, "portal_id": pid, "section": sec, "data": matched}
        ctx.retrieved_source_refs.add(f"v3:{pid}:digest")
        return {"found": True, "view": view, "portal_id": pid, "ai_analysis": ai, "results_url": f"/dossier/{pid}/analyse"}

    if view == "preparation":
        prep = await _load_prep()
        if prep is None:
            return {"found": False, "view": view, "portal_id": pid, "status": "not_initialized", "prep_url": f"/dossier/{pid}/preparer"}
        return {"found": True, "view": view, "portal_id": pid, "preparation": prep, "prep_url": f"/dossier/{pid}/preparer"}

    if view == "ao_detail":
        ao = await _load_ao()
        return {"found": ao is not None, "view": view, "portal_id": pid, "ao_detail": ao}

    if view == "deliverables":
        from src.engine.agent.tools import OfferIdArgs, _tool_get_available_deliverables
        return await _tool_get_available_deliverables(ctx, OfferIdArgs(portal_id=pid))

    # overview bundle
    ai = await _load_ai_summary()
    prep = await _load_prep()
    ao = await _load_ao()
    li_cnt = int((await ctx.session.execute(select(func.count(LineItem.id)).where(LineItem.tender_id == pid))).scalar() or 0)
    return {
        "found": True,
        "view": "overview",
        "portal_id": pid,
        "line_items_count": li_cnt,
        "has_ai_analysis": ai is not None,
        "ai_digest": (ai or {}).get("digest"),
        "has_preparation": prep is not None,
        "preparation_summary": (
            {
                "checklist_done": prep["checklist_done"],
                "checklist_total": prep["checklist_total"],
                "pricing_override": prep["pricing_override"],
                "sourcing_count": len(prep["sourcing_items"]),
            }
            if prep
            else None
        ),
        "ao_detail": ao,
    }
