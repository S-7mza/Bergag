"""Shared canonical home-feed filter normalization, URL builder, and live DB search.

Single source of truth reused by:
- `search_and_filter_offers` tool (Text Chat SSE + Gemini Live Voice)
- `get_dossier_data(view="search_tenders")`
- `navigate_to_page(page="offers")`
- `radar_context.py` (active home filter parsing & prompt summary)

Searches title, reference, execution location, buyer official name, AND
`LineItem.designation` / `LineItem.technical_specs` with French accent &
apostrophe normalization and Decree 2-22-431 `ao_type` filtering.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlencode
import uuid

from sqlalchemy import and_, asc, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.tender import AoDetail, Buyer, LineItem, Tender

ALLOWED_SOURCE_TYPES = ("bdc", "ao", "all")
ALLOWED_STATUS_FILTERS = ("open", "closed", "cancelled", "all")
ALLOWED_CATEGORIES = ("all", "Fournitures", "Services", "Travaux", "both")
ALLOWED_URGENCY = ("1d", "2d", "3d", "4d", "1w", "2w", "1m", "gt_1m", "urgent_24h", "urgent_48h")
ALLOWED_PUBLISHED_WITHIN = ("all", "24h", "48h", "7d")
ALLOWED_ALIGNMENT = ("all", "aligned", "misaligned", "unreviewed")
ALLOWED_STUDIO = ("all", "studied", "pending", "p1", "p2", "go", "consider", "nogo")
ALLOWED_INTEGRITY = ("all", "hide_arranged", "suspects_only")
ALLOWED_AO_TYPES = (
    "all",
    "cadre",
    "reconductible",
    "tranches_conditionnelles",
    "conception_realisation",
    "alloti",
    "lot_unique",
    "dialogue_competitif",
    "offre_spontanee",
    "ordinaire",
    "non_determine",
)
ALLOWED_SORT = (
    "score_desc",
    "score_asc",
    "deadline_asc",
    "deadline_desc",
    "estimation_desc",
    "estimation_asc",
    "id_desc",
    "id_asc",
    "items_desc",
    "items_asc",
)

# Shared Moroccan French accent equivalence map (mirrors feed.py).
_FRENCH_ACCENT_EQUIV: Dict[str, List[str]] = {
    "developpement": ["developpement", "développement"],
    "etude": ["etude", "étude", "etudes", "études"],
    "etudes": ["etudes", "études"],
    "systeme": ["systeme", "système"],
    "systemes": ["systemes", "systèmes"],
    "securite": ["securite", "sécurité"],
    "reseau": ["reseau", "réseau"],
    "reseaux": ["reseaux", "réseaux"],
    "materiel": ["materiel", "matériel"],
    "numerisation": ["numerisation", "numérisation"],
    "dematerialisation": ["dematerialisation", "dématérialisation"],
    "hebergement": ["hebergement", "hébergement"],
    "ingenierie": ["ingenierie", "ingénierie"],
    "geographique": ["geographique", "géographique"],
    "electronique": ["electronique", "électronique"],
    "decisionnel": ["decisionnel", "décisionnel"],
    "donnees": ["donnees", "données"],
    "interoperabilite": ["interoperabilite", "interopérabilité"],
    "etancheite": ["etancheite", "étanchéité"],
    "telecommunication": ["telecommunication", "télécommunication"],
    "imprimante": ["imprimante", "imprimantes"],
    "serveur": ["serveur", "serveurs"],
    "ordinateur": ["ordinateur", "ordinateurs", "pc"],
    "licence": ["licence", "licences", "license", "licenses"],
    "climatiseur": ["climatiseur", "climatiseurs", "climatisation"],
}

_URGENCY_INTERVALS: Dict[str, Tuple[float, Optional[float]]] = {
    "urgent_24h": (0, 1),
    "1d": (0, 1),
    "urgent_48h": (0, 2),
    "2d": (0, 2),
    "3d": (0, 3),
    "4d": (0, 4),
    "1w": (0, 7),
    "2w": (0, 14),
    "1m": (0, 30),
    "gt_1m": (30, None),
}

DEFAULT_FILTERS: Dict[str, Any] = {
    "source_type": "all",
    "status_filter": "open",
    "search": "",
    "buyer_id": "",
    "buyer_name": "",
    "region": "all",
    "category": "all",
    "segment": "all",
    "urgency": "",
    "published_within": "all",
    "min_score": 0,
    "alignment_filter": "all",
    "studio_filter": "all",
    "integrity_filter": "all",
    "ao_type": "all",
    "sort_by": "score_desc",
    "min_estimation": None,
    "max_estimation": None,
}


def _strip_accents(value: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", value or "") if not unicodedata.combining(c)
    )


def _esc_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def expand_search_word_variants(word: str) -> List[str]:
    """Expand a single search token to accented, plain, and common French/EN synonyms."""
    w_low = (word or "").strip().lower()
    if not w_low:
        return []
    plain = _strip_accents(w_low)
    variants = {w_low, plain}
    if plain in _FRENCH_ACCENT_EQUIV:
        variants.update(_FRENCH_ACCENT_EQUIV[plain])
    for v in list(variants):
        if "'" in v:
            variants.add(v.replace("'", "’"))
        if "’" in v:
            variants.add(v.replace("’", "'"))
    return sorted(v for v in variants if v)


def normalize_region_value(raw: Optional[str]) -> str:
    s = str(raw or "").strip()
    if not s or s.lower() == "all":
        return "all"
    low = _strip_accents(s).lower()
    mapping = [
        ("casablanca", "Casablanca"),
        ("casa", "Casablanca"),
        ("rabat", "Rabat"),
        ("fes", "Fès"),
        ("meknes", "Fès"),
        ("marrakech", "Marrakech"),
        ("tanger", "Tanger"),
        ("tetouan", "Tanger"),
        ("souss", "Souss"),
        ("agadir", "Souss"),
        ("oriental", "Oriental"),
        ("oujda", "Oriental"),
        ("beni mellal", "Béni Mellal"),
        ("draa", "Drâa"),
        ("laayoune", "Laâyoune"),
        ("guelmim", "Guelmim"),
        ("dakhla", "Dakhla"),
    ]
    for needle, canon in mapping:
        if needle in low:
            return canon
    return s[:64]


def normalize_category_value(raw: Optional[str]) -> str:
    s = str(raw or "").strip()
    if not s or s.lower() == "all":
        return "all"
    low = _strip_accents(s).lower().replace("-", "_")
    if low in ("fourniture", "fournitures", "materiel", "supply", "supplies"):
        return "Fournitures"
    if low in ("service", "services", "prestation", "prestations", "etude", "etudes"):
        return "Services"
    if low in ("travaux", "work", "works", "btp"):
        return "Travaux"
    if low in ("both", "materiel_services", "fournitures_services"):
        return "both"
    return "all"


def normalize_ao_type_value(raw: Optional[str]) -> str:
    s = _strip_accents(str(raw or "").strip()).lower().replace("-", "_").replace(" ", "_")
    if not s or s == "all":
        return "all"
    aliases = {
        "marche_cadre": "cadre",
        "cadre": "cadre",
        "marche_reconductible": "reconductible",
        "reconductible": "reconductible",
        "tranche_conditionnelle": "tranches_conditionnelles",
        "tranches_conditionnelles": "tranches_conditionnelles",
        "tranches": "tranches_conditionnelles",
        "conception_realisation": "conception_realisation",
        "alloti": "alloti",
        "multi_lots": "alloti",
        "lot_unique": "lot_unique",
        "dialogue_competitif": "dialogue_competitif",
        "offre_spontanee": "offre_spontanee",
        "ordinaire": "ordinaire",
        "non_determine": "non_determine",
    }
    if s in aliases:
        return aliases[s]
    return s if s in ALLOWED_AO_TYPES else "all"


def normalize_urgency_value(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple, set)):
        parts = [str(p).strip().lower() for p in raw]
    else:
        parts = [p.strip().lower() for p in str(raw).split(",")]
    clean = [p for p in parts if p in ALLOWED_URGENCY]
    return ",".join(dict.fromkeys(clean))


def normalize_filter_dict(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate and canonicalize a partial or full home-feed filter dictionary."""
    out: Dict[str, Any] = {}
    if not isinstance(raw, dict):
        return out

    if "source_type" in raw and raw["source_type"] is not None:
        st = str(raw["source_type"]).strip().lower()
        if st in ALLOWED_SOURCE_TYPES:
            out["source_type"] = st

    if "status_filter" in raw and raw["status_filter"] is not None:
        sf = str(raw["status_filter"]).strip().lower()
        if sf in ("active", "en_cours", "ouvert"):
            sf = "open"
        elif sf in ("cloture", "expired", "expire"):
            sf = "closed"
        elif sf in ("annule", "withdrawn"):
            sf = "cancelled"
        if sf in ALLOWED_STATUS_FILTERS:
            out["status_filter"] = sf

    if "search" in raw and raw["search"] is not None:
        out["search"] = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw["search"])).strip()[:200]

    if "buyer_id" in raw and raw["buyer_id"] is not None:
        bid = str(raw["buyer_id"]).strip()
        if not bid:
            out["buyer_id"] = ""
        else:
            try:
                out["buyer_id"] = str(uuid.UUID(bid))
            except (ValueError, TypeError):
                pass

    if "buyer_name" in raw and raw["buyer_name"] is not None:
        out["buyer_name"] = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw["buyer_name"])).strip()[:160]

    if "region" in raw and raw["region"] is not None:
        out["region"] = normalize_region_value(raw["region"])

    if "category" in raw and raw["category"] is not None:
        out["category"] = normalize_category_value(raw["category"])

    if "segment" in raw and raw["segment"] is not None:
        seg = str(raw["segment"]).strip()
        out["segment"] = seg[:96] if seg else "all"

    if "urgency" in raw and raw["urgency"] is not None:
        u = str(raw["urgency"]).strip().lower() if not isinstance(raw["urgency"], (list, tuple, set)) else raw["urgency"]
        out["urgency"] = "" if u == "all" else normalize_urgency_value(u)

    if "published_within" in raw and raw["published_within"] is not None:
        pw = str(raw["published_within"]).strip().lower()
        if pw == "1w":
            pw = "7d"
        if pw in ALLOWED_PUBLISHED_WITHIN:
            out["published_within"] = pw

    if "min_score" in raw and raw["min_score"] is not None:
        try:
            ms = int(round(float(raw["min_score"])))
            out["min_score"] = max(0, min(100, ms))
        except (TypeError, ValueError):
            pass

    if "alignment_filter" in raw and raw["alignment_filter"] is not None:
        af = str(raw["alignment_filter"]).strip().lower()
        if af in ALLOWED_ALIGNMENT:
            out["alignment_filter"] = af

    if "studio_filter" in raw and raw["studio_filter"] is not None:
        sf = str(raw["studio_filter"]).strip().lower()
        if sf in ALLOWED_STUDIO:
            out["studio_filter"] = sf

    if "integrity_filter" in raw and raw["integrity_filter"] is not None:
        ig = str(raw["integrity_filter"]).strip().lower()
        if ig in ALLOWED_INTEGRITY:
            out["integrity_filter"] = ig

    if "ao_type" in raw and raw["ao_type"] is not None:
        out["ao_type"] = normalize_ao_type_value(raw["ao_type"])

    if "sort_by" in raw and raw["sort_by"] is not None:
        sb = str(raw["sort_by"]).strip().lower()
        if sb in ALLOWED_SORT:
            out["sort_by"] = sb

    for num_key in ("min_estimation", "max_estimation"):
        if num_key in raw:
            val = raw[num_key]
            if val is None or val == "":
                out[num_key] = None
            else:
                try:
                    n = float(val)
                    out[num_key] = max(0.0, n) if n >= 0 else None
                except (TypeError, ValueError):
                    pass

    return out


def merge_feed_filters(
    current: Optional[Dict[str, Any]],
    delta: Optional[Dict[str, Any]],
    mode: str = "merge",
) -> Dict[str, Any]:
    """Combine current home filters with requested changes according to mode."""
    norm_mode = (mode or "merge").strip().lower()
    if norm_mode == "reset":
        return dict(DEFAULT_FILTERS)
    clean_delta = normalize_filter_dict(delta)
    if norm_mode == "replace":
        base = dict(DEFAULT_FILTERS)
        base.update(clean_delta)
        return base
    # query_only or merge: preserve current active filters, overlay explicitly provided fields
    base = dict(DEFAULT_FILTERS)
    if isinstance(current, dict):
        base.update(normalize_filter_dict(current))
    base.update(clean_delta)
    return base


def build_offers_url(filters: Optional[Dict[str, Any]]) -> str:
    """Build canonical `/app?...` deep link preserving ALL active home filters."""
    f = merge_feed_filters(None, filters, mode="replace")
    params: Dict[str, str] = {}
    if f.get("source_type") and f["source_type"] != "all":
        params["source_type"] = str(f["source_type"])
    elif f.get("source_type") == "all":
        params["source_type"] = "all"
    if f.get("search"):
        params["q"] = str(f["search"])
    if f.get("buyer_id"):
        params["buyer_id"] = str(f["buyer_id"])
    if f.get("region") and f["region"] != "all":
        params["region"] = str(f["region"])
    if f.get("category") and f["category"] != "all":
        params["category"] = str(f["category"])
    if f.get("segment") and f["segment"] != "all":
        params["segment"] = str(f["segment"])
    if f.get("urgency"):
        params["urgency"] = str(f["urgency"])
    if f.get("published_within") and f["published_within"] != "all":
        params["published_within"] = str(f["published_within"])
    if f.get("status_filter") and f["status_filter"] != "open":
        params["status_filter"] = str(f["status_filter"])
    if f.get("min_score"):
        params["min_score"] = str(int(f["min_score"]))
    if f.get("alignment_filter") and f["alignment_filter"] != "all":
        params["alignment_filter"] = str(f["alignment_filter"])
    if f.get("studio_filter") and f["studio_filter"] != "all":
        params["studio_filter"] = str(f["studio_filter"])
    if f.get("integrity_filter") and f["integrity_filter"] != "all":
        params["integrity_filter"] = str(f["integrity_filter"])
    if f.get("ao_type") and f["ao_type"] != "all":
        params["ao_type"] = str(f["ao_type"])
    if f.get("sort_by") and f["sort_by"] != "score_desc":
        params["sort_by"] = str(f["sort_by"])
    if f.get("min_estimation") is not None:
        params["min_estimation"] = str(int(f["min_estimation"]))
    if f.get("max_estimation") is not None:
        params["max_estimation"] = str(int(f["max_estimation"]))
    return "/app" + (f"?{urlencode(params)}" if params else "")


def summarize_filter_label(filters: Dict[str, Any]) -> str:
    """Short human-readable French label describing the active filter set."""
    parts: List[str] = []
    st = filters.get("source_type")
    parts.append({"bdc": "BDC", "ao": "AO", "all": "BDC & AO"}.get(st or "all", "Offres"))
    if filters.get("ao_type") and filters["ao_type"] != "all":
        parts.append(str(filters["ao_type"]).replace("_", " "))
    if filters.get("search"):
        parts.append(f"« {filters['search']} »")
    if filters.get("region") and filters["region"] != "all":
        parts.append(str(filters["region"]))
    if filters.get("category") and filters["category"] != "all":
        parts.append(str(filters["category"]))
    if filters.get("urgency"):
        parts.append(f"≤ {filters['urgency']}")
    if filters.get("published_within") and filters["published_within"] != "all":
        parts.append(f"pub. {filters['published_within']}")
    if filters.get("min_score"):
        parts.append(f"≥ {filters['min_score']}%")
    if filters.get("status_filter") and filters["status_filter"] != "open":
        parts.append(str(filters["status_filter"]))
    return " · ".join(parts)


def matches_ao_type_row(ao_detail: Optional[AoDetail], ao_type: str) -> bool:
    key = (ao_type or "all").strip().lower()
    if not key or key == "all":
        return True
    if ao_detail is None:
        return key == "non_determine"
    cform = (getattr(ao_detail, "contract_form", None) or "").strip().lower()
    proc = (getattr(ao_detail, "procedure_type", None) or "").strip().lower()
    tags = {str(t).strip().lower() for t in (getattr(ao_detail, "ao_type_tags", None) or []) if t}
    is_alloti = getattr(ao_detail, "is_alloti", None)
    is_spont = bool(getattr(ao_detail, "is_offre_spontanee", False))

    if key in ("cadre", "marche_cadre"):
        return cform == "cadre" or "marche_cadre" in tags
    if key in ("reconductible", "marche_reconductible"):
        return cform == "reconductible" or "marche_reconductible" in tags
    if key == "tranches_conditionnelles":
        return cform == "tranches_conditionnelles" or "tranches_conditionnelles" in tags
    if key == "conception_realisation":
        return cform == "conception_realisation" or "conception_realisation" in tags
    if key == "alloti":
        return is_alloti is True or "alloti" in tags
    if key == "lot_unique":
        return is_alloti is False or "lot_unique" in tags
    if key == "dialogue_competitif":
        return proc == "dialogue_competitif" or "dialogue_competitif" in tags
    if key == "offre_spontanee":
        return is_spont or "offre_spontanee" in tags
    if key == "ordinaire":
        return cform == "ordinaire"
    if key == "non_determine":
        return cform in ("", "non_determine")
    return True


def _build_base_clauses(
    filters: Dict[str, Any],
    *,
    now_utc: datetime,
    ignore_keys: Sequence[str] = (),
) -> List[Any]:
    skip = set(ignore_keys)
    clauses: List[Any] = []

    search_raw = "" if "search" in skip else str(filters.get("search") or "").strip()
    is_exact_id = search_raw.lstrip("#").strip().isdigit()

    if not is_exact_id:
        clauses.append(Tender.canonical_tender_id.is_(None))

    source_type = "all" if "source_type" in skip else str(filters.get("source_type") or "all").lower()
    if source_type in ("bdc", "ao"):
        clauses.append(Tender.source_type == source_type)

    status_filter = "all" if "status_filter" in skip else str(filters.get("status_filter") or "open").lower()
    if status_filter == "open":
        clauses.append(Tender.status == "active")
        clauses.append(or_(Tender.deadline_at.is_(None), Tender.deadline_at >= now_utc))
    elif status_filter == "closed":
        clauses.append(or_(Tender.status != "active", Tender.deadline_at < now_utc))
    elif status_filter == "cancelled":
        clauses.append(Tender.status.in_(["cancelled", "withdrawn", "annule"]))

    buyer_id = "" if "buyer_id" in skip else str(filters.get("buyer_id") or "").strip()
    if buyer_id:
        try:
            clauses.append(Tender.buyer_id == uuid.UUID(buyer_id))
        except (ValueError, TypeError):
            clauses.append(Tender.portal_id == -1)

    region = "all" if "region" in skip else str(filters.get("region") or "all").strip()
    if region and region.lower() != "all":
        r_pat = f"%{_esc_like(region)}%"
        clauses.append(
            or_(
                Tender.execution_location.ilike(r_pat, escape="\\"),
                Tender.normalized_region.ilike(r_pat, escape="\\"),
                Tender.normalized_city.ilike(r_pat, escape="\\"),
            )
        )

    category = "all" if "category" in skip else str(filters.get("category") or "all").strip()
    if category and category.lower() != "all":
        if category == "both":
            clauses.append(
                or_(
                    Tender.main_category.ilike("%Fourniture%"),
                    Tender.main_category.ilike("%Service%"),
                )
            )
        elif category == "Fournitures":
            clauses.append(
                or_(
                    Tender.main_category.ilike("%Fourniture%"),
                    Tender.main_category.ilike("%Matériel%"),
                    Tender.main_category.ilike("%Materiel%"),
                )
            )
        else:
            clauses.append(Tender.main_category.ilike(f"%{_esc_like(category)}%", escape="\\"))

    pw = "all" if "published_within" in skip else str(filters.get("published_within") or "all").lower()
    if pw in ("24h", "48h", "7d"):
        delta = timedelta(hours=24) if pw == "24h" else (timedelta(hours=48) if pw == "48h" else timedelta(days=7))
        clauses.append(Tender.published_at >= (now_utc - delta))

    urgency = "" if "urgency" in skip else str(filters.get("urgency") or "").strip()
    if urgency:
        urg_clauses = []
        for tok in urgency.split(","):
            bounds = _URGENCY_INTERVALS.get(tok.strip().lower())
            if not bounds:
                continue
            min_d, max_d = bounds
            min_dt = now_utc + timedelta(days=min_d) if min_d > 0 else now_utc
            if max_d is not None:
                urg_clauses.append(and_(Tender.deadline_at >= min_dt, Tender.deadline_at <= (now_utc + timedelta(days=max_d))))
            else:
                urg_clauses.append(Tender.deadline_at > min_dt)
        if urg_clauses:
            clauses.append(or_(*urg_clauses))

    if search_raw:
        if is_exact_id:
            clean_id = search_raw.lstrip("#").strip()
            clauses.append(
                or_(
                    Tender.portal_id == int(clean_id),
                    Tender.reference.ilike(f"%{clean_id}%"),
                )
            )
        else:
            words = [w for w in search_raw.split() if len(w.strip()) >= 2][:8]
            for word in words:
                variants = expand_search_word_variants(word)
                patterns = [f"%{_esc_like(v)}%" for v in variants]
                buyer_subq = select(Buyer.id).where(
                    or_(*[Buyer.official_name.ilike(p, escape="\\") for p in patterns])
                )
                line_subq = select(LineItem.tender_id).where(
                    or_(
                        *[
                            or_(
                                LineItem.designation.ilike(p, escape="\\"),
                                LineItem.technical_specs.ilike(p, escape="\\"),
                            )
                            for p in patterns
                        ]
                    )
                )
                word_ors = []
                for p in patterns:
                    word_ors.extend([
                        Tender.title.ilike(p, escape="\\"),
                        Tender.reference.ilike(p, escape="\\"),
                        Tender.execution_location.ilike(p, escape="\\"),
                    ])
                word_ors.append(Tender.buyer_id.in_(buyer_subq))
                word_ors.append(Tender.portal_id.in_(line_subq))
                clauses.append(or_(*word_ors))

    return clauses


def _detect_match_source(
    search_raw: str,
    title: str,
    reference: str,
    buyer_name: str,
) -> str:
    if not search_raw:
        return "filter"
    low = _strip_accents(search_raw).lower()
    tokens = [t for t in low.split() if len(t) >= 2]
    t_plain = _strip_accents(title or "").lower()
    r_plain = _strip_accents(reference or "").lower()
    b_plain = _strip_accents(buyer_name or "").lower()
    if any(tok in t_plain for tok in tokens):
        return "title"
    if any(tok in r_plain for tok in tokens):
        return "reference"
    if any(tok in b_plain for tok in tokens):
        return "buyer"
    return "line_item"


async def resolve_buyer_uuid(session: AsyncSession, buyer_name: str) -> Tuple[Optional[str], Optional[str]]:
    """Resolve an unambiguous buyer name to `(uuid_str, official_name)`."""
    name = (buyer_name or "").strip()
    if not name or len(name) < 2:
        return None, None
    pat = f"%{_esc_like(name)}%"
    rows = (
        await session.execute(
            select(Buyer.id, Buyer.official_name)
            .where(Buyer.official_name.ilike(pat, escape="\\"))
            .limit(3)
        )
    ).all()
    if len(rows) == 1:
        return str(rows[0][0]), str(rows[0][1])
    exact = [r for r in rows if str(r[1] or "").strip().lower() == name.lower()]
    if len(exact) == 1:
        return str(exact[0][0]), str(exact[0][1])
    return None, None


async def query_filtered_offers(
    session: AsyncSession,
    *,
    filters: Dict[str, Any],
    limit: int = 8,
) -> Dict[str, Any]:
    """Query live BDC/AO tenders with line-item search, AO subtypes, totals, and hints."""
    eff = merge_feed_filters(None, filters, mode="replace")
    lim = max(1, min(20, int(limit or 8)))
    now_utc = datetime.now(timezone.utc)

    # Resolve unambiguous buyer_name into buyer_id when no explicit buyer_id is set
    if not eff.get("buyer_id") and eff.get("buyer_name"):
        resolved_id, resolved_name = await resolve_buyer_uuid(session, str(eff["buyer_name"]))
        if resolved_id:
            eff["buyer_id"] = resolved_id
            eff["buyer_name"] = resolved_name or eff["buyer_name"]
        elif not eff.get("search"):
            eff["search"] = str(eff["buyer_name"])

    clauses = _build_base_clauses(eff, now_utc=now_utc)
    ao_type = str(eff.get("ao_type") or "all").lower()
    min_est = eff.get("min_estimation")
    max_est = eff.get("max_estimation")
    needs_ao_join = (ao_type != "all") or (min_est is not None) or (max_est is not None) or eff.get("sort_by") in ("estimation_desc", "estimation_asc")

    # Apply estimation filter in SQL when AoDetail is joined
    est_clauses: List[Any] = []
    if min_est is not None:
        est_clauses.append(AoDetail.estimation_mad >= float(min_est))
    if max_est is not None:
        est_clauses.append(AoDetail.estimation_mad <= float(max_est))

    base_stmt = (
        select(Tender, Buyer.official_name, AoDetail)
        .outerjoin(Buyer, Tender.buyer_id == Buyer.id)
        .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
    )
    if clauses:
        base_stmt = base_stmt.where(and_(*clauses))
    if est_clauses:
        base_stmt = base_stmt.where(and_(*est_clauses))

    sort_by = str(eff.get("sort_by") or "score_desc")
    if sort_by == "deadline_asc":
        order_expr = [asc(Tender.deadline_at).nulls_last(), desc(Tender.published_at)]
    elif sort_by == "deadline_desc":
        order_expr = [desc(Tender.deadline_at).nulls_last(), desc(Tender.published_at)]
    elif sort_by == "estimation_desc":
        order_expr = [desc(AoDetail.estimation_mad).nulls_last(), desc(Tender.published_at)]
    elif sort_by == "estimation_asc":
        order_expr = [asc(AoDetail.estimation_mad).nulls_last(), desc(Tender.published_at)]
    elif sort_by == "id_asc":
        order_expr = [asc(Tender.portal_id)]
    elif sort_by == "id_desc":
        order_expr = [desc(Tender.portal_id)]
    else:
        order_expr = [desc(Tender.published_at), desc(Tender.portal_id)]

    # When filtering by ao_type (Python tag matching) fetch a bounded candidate pool for accurate counts.
    if ao_type != "all":
        pool_rows = (await session.execute(base_stmt.order_by(*order_expr).limit(500))).all()
        norm_pool = [r if len(r) == 3 else (r[0], r[1], None) for r in pool_rows]
        matched_rows = [(t, b, a) for (t, b, a) in norm_pool if matches_ao_type_row(a, ao_type)]
        total_matching = len(matched_rows)
        by_src = {"bdc": 0, "ao": 0}
        for t, _, _ in matched_rows:
            st_k = str(getattr(t, "source_type", "") or "").lower()
            if st_k in by_src:
                by_src[st_k] += 1
        top_rows = matched_rows[:lim]
    else:
        raw_top = (await session.execute(base_stmt.order_by(*order_expr).limit(lim))).all()
        top_rows = [r if len(r) == 3 else (r[0], r[1], None) for r in raw_top]
        by_src = {"bdc": 0, "ao": 0}
        for t, _, _ in top_rows:
            st_k = str(getattr(t, "source_type", "") or "").lower()
            if st_k in by_src:
                by_src[st_k] += 1
        total_matching = len(top_rows)
        # Only run a separate GROUP BY count query when results fill the requested page.
        if len(top_rows) >= lim:
            count_stmt = select(Tender.source_type, func.count(Tender.portal_id)).select_from(Tender)
            if needs_ao_join:
                count_stmt = count_stmt.outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
            if clauses:
                count_stmt = count_stmt.where(and_(*clauses))
            if est_clauses:
                count_stmt = count_stmt.where(and_(*est_clauses))
            count_stmt = count_stmt.group_by(Tender.source_type)
            cnt_rows = (await session.execute(count_stmt)).all()
            calc_by_src = {"bdc": 0, "ao": 0}
            calc_total = 0
            valid_counts = True
            for st_val, cnt in cnt_rows:
                try:
                    c_int = int(cnt or 0)
                except (TypeError, ValueError):
                    valid_counts = False
                    break
                calc_total += c_int
                st_k = str(st_val or "").lower()
                if st_k in calc_by_src:
                    calc_by_src[st_k] += c_int
            if valid_counts:
                by_src = calc_by_src
                total_matching = calc_total

    offers: List[Dict[str, Any]] = []
    search_raw = str(eff.get("search") or "")
    for t, bname, aod in top_rows:
        st_k = str(getattr(t, "source_type", "bdc") or "bdc").lower()
        est_val = float(aod.estimation_mad) if (aod is not None and getattr(aod, "estimation_mad", None) is not None) else None
        offers.append(
            {
                "portal_id": int(t.portal_id),
                "source_type": st_k,
                "reference": t.reference,
                "title": (t.title or "")[:140],
                "buyer_name": bname,
                "location": t.execution_location,
                "status": t.status,
                "deadline_at": t.deadline_at.isoformat() if t.deadline_at else None,
                "estimation_mad": round(est_val, 2) if est_val is not None else None,
                "ao_type": getattr(aod, "contract_form", None) if aod is not None else None,
                "matched_in": _detect_match_source(search_raw, t.title or "", t.reference or "", bname or ""),
                "url": f"/{'ao' if st_k == 'ao' else 'avis'}/{int(t.portal_id)}",
            }
        )

    relaxation_hints: List[str] = []
    if total_matching == 0:
        # Check opposite source_type
        if eff.get("source_type") in ("bdc", "ao"):
            other_st = "ao" if eff["source_type"] == "bdc" else "bdc"
            alt_clauses = _build_base_clauses(eff, now_utc=now_utc, ignore_keys=("source_type",))
            alt_clauses.append(Tender.source_type == other_st)
            alt_cnt = int((await session.execute(select(func.count(Tender.portal_id)).where(and_(*alt_clauses)))).scalar_one() or 0)
            if alt_cnt > 0:
                relaxation_hints.append(f"{alt_cnt} résultat(s) existent en {other_st.upper()} (au lieu de {eff['source_type'].upper()}).")
        # Check including closed offers
        if eff.get("status_filter") == "open":
            closed_clauses = _build_base_clauses(eff, now_utc=now_utc, ignore_keys=("status_filter",))
            all_cnt = int((await session.execute(select(func.count(Tender.portal_id)).where(and_(*closed_clauses)))).scalar_one() or 0)
            if all_cnt > 0:
                relaxation_hints.append(f"{all_cnt} résultat(s) trouvés en incluant les offres clôturées.")
        # Check removing region filter
        if eff.get("region") and eff["region"] != "all":
            noreg_clauses = _build_base_clauses(eff, now_utc=now_utc, ignore_keys=("region",))
            noreg_cnt = int((await session.execute(select(func.count(Tender.portal_id)).where(and_(*noreg_clauses)))).scalar_one() or 0)
            if noreg_cnt > 0:
                relaxation_hints.append(f"{noreg_cnt} résultat(s) trouvés toutes régions confondues.")

    return {
        "found": bool(offers),
        "total_matching": total_matching,
        "by_source_type": by_src,
        "applied_filters": eff,
        "label": summarize_filter_label(eff),
        "url": build_offers_url(eff),
        "offers": offers,
        "relaxation_hints": relaxation_hints,
    }
