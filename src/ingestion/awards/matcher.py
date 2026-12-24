import re
import logging
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Tuple
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from src.ingestion.utils import slugify
from src.models.tender import Buyer, Tender

logger = logging.getLogger(__name__)

# Generic Moroccan procurement boilerplate excluded from title-overlap checks
_TITLE_STOPWORDS = {
    "achat", "acquisition", "fourniture", "fournitures", "prestation", "prestations",
    "realisation", "execution", "travaux", "marche", "marches", "appel", "offre",
    "offres", "ouvert", "simplifie", "profit", "compte", "commune", "urbaine",
    "rurale", "province", "prefecture", "region", "direction", "regionale",
    "provinciale", "ministere", "delegation", "service", "services", "centre",
    "hopital", "universite", "ecole", "institut", "agence", "office", "societe",
    "relevant", "relatif", "relative", "concernant", "destine", "destines",
    "destinee", "destinees", "pour", "dans", "avec", "sans", "sous", "entre",
    "sur", "par", "des", "les", "une", "aux", "est", "sont", "leur", "leurs",
    "plus", "tout", "tous", "toute", "toutes", "divers", "diverses", "lots",
    "lot", "unique", "cadre", "reconductible", "exercice", "annee", "mois",
    "etablissement", "etablissements", "administration", "siege", "local",
    "locaux", "materiel", "materiels", "equipement", "equipements", "produits",
    "produit", "articles", "article", "mise", "place",
}


def _distinctive_title_tokens(title: Optional[str]) -> set[str]:
    if not title:
        return set()
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", str(title).lower())
        if not unicodedata.combining(c)
    )
    tokens = re.findall(r"[a-z0-9]{4,}", plain)
    return {t for t in tokens if t not in _TITLE_STOPWORDS and not t.isdigit()}


def _coerce_utc_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def infer_award_source_type(
    *,
    compound_ref_key: Optional[str] = None,
    devis_received_count: Optional[int] = None,
    source_category: Optional[str] = None,
    source_type: Optional[str] = None,
) -> str:
    """Determines whether an award belongs strictly to 'ao' or 'bdc'."""
    explicit = str(source_type or "").strip().lower()
    if explicit in ("ao", "bdc"):
        return explicit
    if str(compound_ref_key or "").startswith("AO:"):
        return "ao"
    cat = str(source_category or "").strip().lower()
    if cat in ("ao_result", "ao_pv", "ao"):
        return "ao"
    if devis_received_count is not None:
        try:
            if int(devis_received_count) > 0:
                return "bdc"
        except (ValueError, TypeError):
            pass
    return "bdc"


def is_award_compatible_with_tender(
    *,
    tender_source_type: Optional[str],
    tender_published_at: Any,
    tender_title: Optional[str],
    award_source_type: str,
    award_published_at: Any,
    award_title: Optional[str],
    award_devis_count: Optional[int] = None,
    award_compound_ref_key: Optional[str] = None,
    require_title_overlap: bool = True,
    tender_published_at_verified: bool = True,
) -> bool:
    """Strict invariant preventing BDC<->AO, pre-publication, and unrelated-object award links."""
    t_src = str(tender_source_type or "bdc").strip().lower()
    a_src = infer_award_source_type(
        compound_ref_key=award_compound_ref_key,
        devis_received_count=award_devis_count,
        source_type=award_source_type,
    )

    # 1. Strict source-type separation: an AO can never link to a BDC award (or an award with devis_received_count > 0).
    if t_src != a_src:
        return False
    if t_src == "ao" and award_devis_count is not None:
        try:
            if int(award_devis_count) > 0:
                return False
        except (ValueError, TypeError):
            pass

    # 2. Chronological guard: award cannot be published before the tender itself (1-day clock-skew grace).
    # Exception: bulk-ingested AO tenders often carry synthetic ingestion dates (`published_at_verified=False`),
    # so once an AO's real `AO:` award date is healed from the official JAL PDF, allow it if Step 1 (AO<->AO)
    # and Step 3 (title overlap) both pass.
    skip_chrono = (
        t_src == "ao"
        and a_src == "ao"
        and str(award_compound_ref_key or "").startswith("AO:")
        and tender_published_at_verified is False
    )
    t_dt = _coerce_utc_dt(tender_published_at)
    a_dt = _coerce_utc_dt(award_published_at)
    if not skip_chrono and t_dt is not None and a_dt is not None:
        if a_dt < (t_dt - timedelta(days=1)):
            return False

    # 3. Domain title compatibility: prevent same-reference collisions across unrelated objects.
    if require_title_overlap:
        t_toks = _distinctive_title_tokens(tender_title)
        a_toks = _distinctive_title_tokens(award_title)
        if len(t_toks) >= 2 and len(a_toks) >= 2:
            if not (t_toks & a_toks):
                # Allow light stem/prefix match (first 5 chars) for French inflection (vehicule/vehicules, logiciel/logiciels).
                t_pref = {tok[:5] for tok in t_toks if len(tok) >= 5}
                a_pref = {tok[:5] for tok in a_toks if len(tok) >= 5}
                if not (t_pref and a_pref and (t_pref & a_pref)):
                    return False

    return True


def clean_procurement_reference(ref: str) -> Tuple[str, int]:
    """
    Sanitizes messy procurement references (e.g. 'N° 06/2026', '35 / 2026', '178/FONC/2026/UIT')
    and extracts the underlying serial code and 4-digit budget year.
    """
    if not ref:
        return "ref-inconnue", datetime.now().year

    raw = ref.strip()
    raw = re.sub(r'^(?:n°|no|n\s*:|ref\s*:)\s*', '', raw, flags=re.IGNORECASE).strip()

    # Find 4-digit year (e.g. 2023, 2024, 2025, 2026, 2027)
    year_match = re.search(r'\b(202[3-9])\b', raw)
    if year_match:
        year = int(year_match.group(1))
    else:
        year = datetime.now().year

    clean_ref = re.sub(r'[^a-zA-Z0-9]+', '-', raw).strip('-').lower()
    return clean_ref or "ref", year


def compute_compound_ref_key(buyer_name: str, reference: str, year: Optional[int] = None) -> str:
    """
    Computes canonical compound key for linking:
    e.g. 'commune-rurale-de-siroua:35-2026:2026'
    """
    buyer_slug = slugify(buyer_name)
    clean_ref, detected_year = clean_procurement_reference(reference)
    final_year = year or detected_year
    return f"{buyer_slug}:{clean_ref}:{final_year}"


class AwardMatcher:
    """
    Resolves unlinked award cards from the Results archive to active/closed
    consultation records in the tenders table using strict source_type,
    chronological, and title-compatibility guards.
    """
    def __init__(self, session: AsyncSession, cache_buyers: bool = False):
        self.session = session
        self._cache_buyers = cache_buyers
        self._buyer_tenders_cache: dict[str, list[tuple[int, str, str, str, Optional[datetime], str]]] = {}

    def enable_buyer_cache(self) -> None:
        self._cache_buyers = True

    def clear_cache(self) -> None:
        self._buyer_tenders_cache.clear()

    async def find_matching_tender(
        self,
        buyer_name: str,
        reference: str,
        title: str,
        published_at: Optional[Any] = None,
        *,
        source_type: Optional[str] = None,
        compound_ref_key: Optional[str] = None,
        devis_received_count: Optional[int] = None,
        source_category: Optional[str] = None,
    ) -> Optional[int]:
        clean_ref, year = clean_procurement_reference(reference)
        compound_key = compute_compound_ref_key(buyer_name, reference, year)
        buyer_slug = slugify(buyer_name)
        expected_src = infer_award_source_type(
            compound_ref_key=compound_ref_key,
            devis_received_count=devis_received_count,
            source_category=source_category,
            source_type=source_type,
        )

        def _ok(cand_src: Optional[str], cand_pub: Optional[datetime], cand_title: Optional[str]) -> bool:
            return is_award_compatible_with_tender(
                tender_source_type=cand_src,
                tender_published_at=cand_pub,
                tender_title=cand_title,
                award_source_type=expected_src,
                award_published_at=published_at,
                award_title=title,
                award_devis_count=devis_received_count,
                award_compound_ref_key=compound_ref_key,
            )

        if self._cache_buyers:
            rows_cached = self._buyer_tenders_cache.get(buyer_slug)
            if rows_cached is None:
                stmt_cached = (
                    select(
                        Tender.portal_id,
                        Tender.compound_natural_key,
                        Tender.reference,
                        Tender.source_type,
                        Tender.published_at,
                        Tender.title,
                    )
                    .join(Buyer, Tender.buyer_id == Buyer.id)
                    .where(Buyer.slug == buyer_slug)
                )
                res_cached = await self.session.execute(stmt_cached)
                rows_cached = list(res_cached.all())
                if len(self._buyer_tenders_cache) >= 2000:
                    self._buyer_tenders_cache.clear()
                self._buyer_tenders_cache[buyer_slug] = rows_cached

            # Pass 1: exact compound key + strict guard
            ck_low = compound_key.lower()
            for cand_pid, cand_ckey, cand_ref, cand_src, cand_pub, cand_title in rows_cached:
                if cand_ckey and str(cand_ckey).lower() == ck_low:
                    if _ok(cand_src, cand_pub, cand_title):
                        return cand_pid
            # Pass 2: normalized reference + same year + strict guard
            for cand_pid, cand_ckey, cand_ref, cand_src, cand_pub, cand_title in rows_cached:
                cand_clean, cand_year = clean_procurement_reference(cand_ref or "")
                if cand_clean == clean_ref and cand_year == year:
                    if _ok(cand_src, cand_pub, cand_title):
                        return cand_pid
            if not rows_cached:
                return None
        else:
            # Pass 1: Exact Compound Key Match filtered by source_type + date + title
            stmt = (
                select(Tender.portal_id, Tender.source_type, Tender.published_at, Tender.title)
                .where(
                    (Tender.compound_natural_key == compound_key) |
                    (Tender.compound_natural_key.ilike(compound_key))
                )
                .where(Tender.source_type == expected_src)
                .limit(5)
            )
            res = await self.session.execute(stmt)
            for cand_pid, cand_src, cand_pub, cand_title in res.all():
                if _ok(cand_src, cand_pub, cand_title):
                    logger.debug(f"Award matched (Pass 1 Exact): {compound_key} -> #{cand_pid}")
                    return cand_pid

            # Pass 2: Normalized Reference + Same Budget Year + Buyer Slug + strict guard
            stmt_buyer = (
                select(Tender.portal_id, Tender.reference, Tender.source_type, Tender.published_at, Tender.title)
                .join(Buyer, Tender.buyer_id == Buyer.id)
                .where(Buyer.slug == buyer_slug)
                .where(Tender.source_type == expected_src)
            )
            res_buyer = await self.session.execute(stmt_buyer)
            for cand_pid, cand_ref, cand_src, cand_pub, cand_title in res_buyer.all():
                cand_clean, cand_year = clean_procurement_reference(cand_ref or "")
                if cand_clean == clean_ref and cand_year == year:
                    if _ok(cand_src, cand_pub, cand_title):
                        logger.debug(f"Award matched (Pass 2 Buyer+NormalizedRef): #{cand_pid}")
                        return cand_pid

        # Pass 3: Fuzzy Trigram Title Match (strict source_type + chronological guard)
        if title and title.strip():
            try:
                async with self.session.begin_nested():
                    stmt_trgm = (
                        select(Tender.portal_id, Tender.source_type, Tender.published_at, Tender.title)
                        .join(Buyer, Tender.buyer_id == Buyer.id)
                        .where(Buyer.slug == buyer_slug)
                        .where(Tender.source_type == expected_src)
                        .where(text("similarity(tenders.title, :title) > 0.70"))
                        .params(title=title)
                        .limit(5)
                    )
                    res_trgm = await self.session.execute(stmt_trgm)
                    for cand_pid, cand_src, cand_pub, cand_title in res_trgm.all():
                        if _ok(cand_src, cand_pub, cand_title):
                            logger.info(f"Award matched (Pass 3 Trigram Title): #{cand_pid}")
                            return cand_pid
            except Exception:
                # Fallback if executing on an environment without pg_trgm
                pass

        return None
