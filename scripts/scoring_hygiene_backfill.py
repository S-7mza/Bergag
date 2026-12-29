#!/usr/bin/env python3
"""Safe, idempotent scoring data-hygiene backfill script.

Default mode is ``--dry-run`` (read-only audit + summary). Pass ``--apply`` to mutate.

Tasks:
  A. Deduplicate ``company_profiles``:
     - Legacy ``[slug]`` duplicate rows where ``profile_name`` contains ``[...]``
       and a canonical active row exists on the same tenant.
     - Empty duplicate rows (``pm_cnt == 0``) on tenant ``10fabdc7-...`` when a
       canonical active row exists on the same tenant.
     - With ``--apply``, sets ``is_active = FALSE`` (NEVER deletes rows).
  B. Fix AO ``awarded`` future ``deadline_at`` (2027-2029 anomalies):
     - Queries ``tenders WHERE source_type='ao' AND status='awarded' AND deadline_at > NOW()``.
     - Reports distribution by year and updatable vs skipped counts.
     - With ``--apply``, sets ``deadline_at = published_at`` ONLY when
       ``published_at IS NOT NULL AND published_at <= NOW()``.
  C. Backfill ``tenders.normalized_region`` & ``tenders.normalized_city``:
     - For rows where ``normalized_region IS NULL OR normalized_region = ''``,
       resolves Moroccan region/city from ``execution_location`` (fallback
       ``buyers.official_name``) reusing the repo's 12-region dictionary.
     - Batched keyset commits (default ``5000`` rows per commit) for low lock contention.

Usage:
  python scripts/scoring_hygiene_backfill.py --dry-run
  python scripts/scoring_hygiene_backfill.py --apply --task all
  python scripts/scoring_hygiene_backfill.py --apply --task regions --batch-size 5000
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Ensure repository root is importable when invoked directly
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger("scoring_hygiene_backfill")

EMPTY_DUP_TENANT_PREFIX = "10fabdc7-"
DEFAULT_BATCH_SIZE = 5000
_BRACKET_SLUG_RE = re.compile(r"\[([^\[\]]+)\]")


def _strip_accents_local(text: str) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFD", str(text))
    without_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", without_marks.lower()).strip()


# Fallback copy of the 12 Moroccan administrative regions -> city/province tokens.
# When available, we reuse ``src.engine.radar_opportunities.MOROCCO_CITY_TO_REGION`` directly.
_FALLBACK_CITY_TO_REGION: Dict[str, str] = {
    "casablanca": "Casablanca-Settat",
    "mohammedia": "Casablanca-Settat",
    "el jadida": "Casablanca-Settat",
    "settat": "Casablanca-Settat",
    "berrechid": "Casablanca-Settat",
    "benslimane": "Casablanca-Settat",
    "nouaceur": "Casablanca-Settat",
    "mediouna": "Casablanca-Settat",
    "sidi bennour": "Casablanca-Settat",
    "rabat": "Rabat-Salé-Kénitra",
    "sale": "Rabat-Salé-Kénitra",
    "kenitra": "Rabat-Salé-Kénitra",
    "temara": "Rabat-Salé-Kénitra",
    "skhirat": "Rabat-Salé-Kénitra",
    "khemisset": "Rabat-Salé-Kénitra",
    "sidi kacem": "Rabat-Salé-Kénitra",
    "sidi slimane": "Rabat-Salé-Kénitra",
    "tanger": "Tanger-Tétouan-Al Hoceïma",
    "tetouan": "Tanger-Tétouan-Al Hoceïma",
    "al hoceima": "Tanger-Tétouan-Al Hoceïma",
    "larache": "Tanger-Tétouan-Al Hoceïma",
    "chefchaouen": "Tanger-Tétouan-Al Hoceïma",
    "fnideq": "Tanger-Tétouan-Al Hoceïma",
    "mdiq": "Tanger-Tétouan-Al Hoceïma",
    "ouazzane": "Tanger-Tétouan-Al Hoceïma",
    "fahs": "Tanger-Tétouan-Al Hoceïma",
    "fes": "Fès-Meknès",
    "meknes": "Fès-Meknès",
    "taza": "Fès-Meknès",
    "ifrane": "Fès-Meknès",
    "sefrou": "Fès-Meknès",
    "el hajeb": "Fès-Meknès",
    "boulemane": "Fès-Meknès",
    "taounate": "Fès-Meknès",
    "moulay yacoub": "Fès-Meknès",
    "marrakech": "Marrakech-Safi",
    "safi": "Marrakech-Safi",
    "essaouira": "Marrakech-Safi",
    "el kelaa": "Marrakech-Safi",
    "chichaoua": "Marrakech-Safi",
    "al haouz": "Marrakech-Safi",
    "rehamna": "Marrakech-Safi",
    "youssoufia": "Marrakech-Safi",
    "agadir": "Souss-Massa",
    "inezgane": "Souss-Massa",
    "ait melloul": "Souss-Massa",
    "taroudant": "Souss-Massa",
    "tiznit": "Souss-Massa",
    "chtouka": "Souss-Massa",
    "tata": "Souss-Massa",
    "oujda": "Oriental",
    "nador": "Oriental",
    "berkane": "Oriental",
    "taourirt": "Oriental",
    "jerada": "Oriental",
    "driouch": "Oriental",
    "figuig": "Oriental",
    "guercif": "Oriental",
    "beni mellal": "Béni Mellal-Khénifra",
    "khouribga": "Béni Mellal-Khénifra",
    "azilal": "Béni Mellal-Khénifra",
    "khenifra": "Béni Mellal-Khénifra",
    "fqih ben salah": "Béni Mellal-Khénifra",
    "errachidia": "Drâa-Tafilalet",
    "ouarzazate": "Drâa-Tafilalet",
    "zagora": "Drâa-Tafilalet",
    "midelt": "Drâa-Tafilalet",
    "tinghir": "Drâa-Tafilalet",
    "guelmim": "Guelmim-Oued Noun",
    "tan-tan": "Guelmim-Oued Noun",
    "tan tan": "Guelmim-Oued Noun",
    "sidi ifni": "Guelmim-Oued Noun",
    "assa-zag": "Guelmim-Oued Noun",
    "laayoune": "Laâyoune-Sakia El Hamra",
    "boujdour": "Laâyoune-Sakia El Hamra",
    "tarfaya": "Laâyoune-Sakia El Hamra",
    "es-semara": "Laâyoune-Sakia El Hamra",
    "smara": "Laâyoune-Sakia El Hamra",
    "dakhla": "Dakhla-Oued Ed-Dahab",
    "aousserd": "Dakhla-Oued Ed-Dahab",
}

_CITY_DISPLAY_NAMES: Dict[str, str] = {
    "casablanca": "Casablanca",
    "mohammedia": "Mohammedia",
    "el jadida": "El Jadida",
    "settat": "Settat",
    "berrechid": "Berrechid",
    "benslimane": "Benslimane",
    "nouaceur": "Nouaceur",
    "mediouna": "Médiouna",
    "sidi bennour": "Sidi Bennour",
    "rabat": "Rabat",
    "sale": "Salé",
    "kenitra": "Kénitra",
    "temara": "Témara",
    "skhirat": "Skhirat",
    "khemisset": "Khémisset",
    "sidi kacem": "Sidi Kacem",
    "sidi slimane": "Sidi Slimane",
    "tanger": "Tanger",
    "tetouan": "Tétouan",
    "al hoceima": "Al Hoceïma",
    "larache": "Larache",
    "chefchaouen": "Chefchaouen",
    "fnideq": "Fnideq",
    "mdiq": "M'diq",
    "ouazzane": "Ouazzane",
    "fahs": "Fahs-Anjra",
    "fes": "Fès",
    "meknes": "Meknès",
    "taza": "Taza",
    "ifrane": "Ifrane",
    "sefrou": "Séfrou",
    "el hajeb": "El Hajeb",
    "boulemane": "Boulemane",
    "taounate": "Taounate",
    "moulay yacoub": "Moulay Yacoub",
    "marrakech": "Marrakech",
    "safi": "Safi",
    "essaouira": "Essaouira",
    "el kelaa": "El Kelâa des Sraghna",
    "chichaoua": "Chichaoua",
    "al haouz": "Al Haouz",
    "rehamna": "Rehamna",
    "youssoufia": "Youssoufia",
    "agadir": "Agadir",
    "inezgane": "Inezgane",
    "ait melloul": "Aït Melloul",
    "taroudant": "Taroudant",
    "tiznit": "Tiznit",
    "chtouka": "Chtouka-Aït Baha",
    "tata": "Tata",
    "oujda": "Oujda",
    "nador": "Nador",
    "berkane": "Berkane",
    "taourirt": "Taourirt",
    "jerada": "Jerada",
    "driouch": "Driouch",
    "figuig": "Figuig",
    "guercif": "Guercif",
    "beni mellal": "Béni Mellal",
    "khouribga": "Khouribga",
    "azilal": "Azilal",
    "khenifra": "Khénifra",
    "fqih ben salah": "Fqih Ben Salah",
    "errachidia": "Errachidia",
    "ouarzazate": "Ouarzazate",
    "zagora": "Zagora",
    "midelt": "Midelt",
    "tinghir": "Tinghir",
    "guelmim": "Guelmim",
    "tan-tan": "Tan-Tan",
    "tan tan": "Tan-Tan",
    "sidi ifni": "Sidi Ifni",
    "assa-zag": "Assa-Zag",
    "laayoune": "Laâyoune",
    "boujdour": "Boujdour",
    "tarfaya": "Tarfaya",
    "es-semara": "Es-Semara",
    "smara": "Es-Semara",
    "dakhla": "Dakhla",
    "aousserd": "Aousserd",
    # Common extra Moroccan cities/municipalities
    "ben guerir": "Benguérir",
    "benguerir": "Benguérir",
    "asilah": "Asilah",
    "martil": "Martil",
    "ksar el kebir": "Ksar El Kébir",
    "azrou": "Azrou",
    "oued zem": "Oued Zem",
    "bouznika": "Bouznika",
    "bouskoura": "Bouskoura",
    "dar bouazza": "Dar Bouazza",
    "biougra": "Biougra",
    "ahfir": "Ahfir",
    "zaio": "Zaïo",
    "ain taoujdate": "Aïn Taoujdate",
}

_EXTRA_CITY_TO_REGION: Dict[str, str] = {
    "ben guerir": "Marrakech-Safi",
    "benguerir": "Marrakech-Safi",
    "asilah": "Tanger-Tétouan-Al Hoceïma",
    "martil": "Tanger-Tétouan-Al Hoceïma",
    "ksar el kebir": "Tanger-Tétouan-Al Hoceïma",
    "azrou": "Fès-Meknès",
    "oued zem": "Béni Mellal-Khénifra",
    "bouznika": "Casablanca-Settat",
    "bouskoura": "Casablanca-Settat",
    "dar bouazza": "Casablanca-Settat",
    "biougra": "Souss-Massa",
    "ahfir": "Oriental",
    "zaio": "Oriental",
    "ain taoujdate": "Fès-Meknès",
}


def _load_city_to_region() -> Dict[str, str]:
    """Reuses ``src.engine.radar_opportunities.MOROCCO_CITY_TO_REGION`` when importable."""
    try:
        from src.engine.radar_opportunities import MOROCCO_CITY_TO_REGION

        merged = dict(MOROCCO_CITY_TO_REGION)
        merged.update({k: v for k, v in _EXTRA_CITY_TO_REGION.items() if k not in merged})
        return merged
    except Exception:
        merged = dict(_FALLBACK_CITY_TO_REGION)
        merged.update(_EXTRA_CITY_TO_REGION)
        return merged


def _load_strip_accents():
    try:
        from src.engine.lexical_matcher import strip_accents

        return strip_accents
    except Exception:
        return _strip_accents_local


CITY_TO_REGION: Dict[str, str] = _load_city_to_region()
_strip_accents = _load_strip_accents()

CANONICAL_REGIONS: Tuple[str, ...] = (
    "Casablanca-Settat",
    "Rabat-Salé-Kénitra",
    "Tanger-Tétouan-Al Hoceïma",
    "Marrakech-Safi",
    "Fès-Meknès",
    "Souss-Massa",
    "Oriental",
    "Béni Mellal-Khénifra",
    "Drâa-Tafilalet",
    "Guelmim-Oued Noun",
    "Laâyoune-Sakia El Hamra",
    "Dakhla-Oued Ed-Dahab",
)

_REGION_NORM_MAP: Dict[str, str] = {
    _strip_accents_local(reg): reg for reg in CANONICAL_REGIONS
}
_REGION_TOKENS_SORTED = sorted(_REGION_NORM_MAP.keys(), key=len, reverse=True)
_REGION_RE = re.compile(
    r"\b(" + "|".join(re.escape(tok) for tok in _REGION_TOKENS_SORTED) + r")\b"
)

_CITY_TOKENS_SORTED = sorted(CITY_TO_REGION.keys(), key=len, reverse=True)
_CITY_RE = re.compile(
    r"\b(" + "|".join(re.escape(tok) for tok in _CITY_TOKENS_SORTED) + r")\b"
)


def resolve_moroccan_city_and_region(
    execution_location: Optional[str],
    buyer_name: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve canonical Moroccan ``(city, region)`` from tender location or buyer name.

    Priority:
    1. Exact city/province token match in ``execution_location``
    2. Direct canonical region name match in ``execution_location``
    3. Exact city/province token match in ``buyer_name``
    4. Direct canonical region name match in ``buyer_name``
    """
    candidates = [execution_location or "", buyer_name or ""]
    for raw in candidates:
        norm = _strip_accents(raw)
        if not norm:
            continue
        m_city = _CITY_RE.search(norm)
        if m_city:
            token = m_city.group(1)
            region = CITY_TO_REGION.get(token)
            city_display = _CITY_DISPLAY_NAMES.get(token, token.title())
            return city_display, region
        m_reg = _REGION_RE.search(norm)
        if m_reg:
            reg_token = m_reg.group(1)
            return None, _REGION_NORM_MAP.get(reg_token)
    return None, None


@dataclass
class ProfileDupCandidate:
    id: str
    tenant_id: str
    profile_name: str
    profile_slug: Optional[str]
    is_active: bool
    pm_cnt: int
    action_cnt: int
    reason: str
    canonical_profile_id: str
    canonical_profile_name: str


@dataclass
class HygieneSummary:
    mode: str
    task: str
    profiles_checked: int = 0
    profiles_to_deactivate: int = 0
    profiles_deactivated: int = 0
    profile_candidates: List[Dict[str, Any]] = field(default_factory=list)
    ao_future_total: int = 0
    ao_future_by_year: Dict[str, int] = field(default_factory=dict)
    ao_future_updatable: int = 0
    ao_future_skipped_no_valid_published_at: int = 0
    ao_future_updated: int = 0
    ao_sample_portal_ids: List[int] = field(default_factory=list)
    regions_missing_scanned: int = 0
    regions_resolved: int = 0
    regions_unresolved: int = 0
    regions_updated: int = 0
    regions_distribution: Dict[str, int] = field(default_factory=dict)


def _normalize_profile_key(slug: Optional[str], name: str) -> str:
    """Extracts a canonical comparison key from a profile slug or display name."""
    if slug:
        return slug.strip().lower()
    m = _BRACKET_SLUG_RE.search(name)
    if m:
        return m.group(1).strip().lower()
    return _strip_accents_local(name)


def identify_duplicate_profiles(rows: Sequence[Dict[str, Any]]) -> List[ProfileDupCandidate]:
    """Pure classification logic for Task A (unit-testable without Postgres)."""
    by_tenant: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        tid = str(row["tenant_id"])
        by_tenant.setdefault(tid, []).append(row)

    candidates: List[ProfileDupCandidate] = []
    for tid, tenant_rows in by_tenant.items():
        # Canonical active rows: active, no bracket `[slug]` suffix in profile_name
        canonical_active = [
            r
            for r in tenant_rows
            if r.get("is_active") and not _BRACKET_SLUG_RE.search(str(r.get("profile_name") or ""))
        ]
        if not canonical_active:
            continue

        canonical_by_slug: Dict[str, Dict[str, Any]] = {}
        for r in canonical_active:
            slug_key = str(r.get("profile_slug") or "").strip().lower()
            if slug_key and (
                slug_key not in canonical_by_slug
                or int(r.get("pm_cnt") or 0) > int(canonical_by_slug[slug_key].get("pm_cnt") or 0)
            ):
                canonical_by_slug[slug_key] = r

        best_canonical_on_tenant = max(canonical_active, key=lambda r: int(r.get("pm_cnt") or 0))

        for r in tenant_rows:
            if not r.get("is_active"):
                continue
            name = str(r.get("profile_name") or "")
            slug_val = str(r.get("profile_slug") or "").strip().lower() or None
            pm_cnt = int(r.get("pm_cnt") or 0)
            action_cnt = int(r.get("action_cnt") or 0)
            bracket_match = _BRACKET_SLUG_RE.search(name)

            reason: Optional[str] = None
            canonical_ref: Optional[Dict[str, Any]] = None

            if bracket_match:
                bracket_slug = bracket_match.group(1).strip().lower()
                canonical_ref = canonical_by_slug.get(bracket_slug) or canonical_by_slug.get(slug_val or "")
                if canonical_ref and str(canonical_ref["id"]) != str(r["id"]):
                    reason = f"legacy_bracket_slug_duplicate[{bracket_slug}]"
            elif tid.startswith(EMPTY_DUP_TENANT_PREFIX) and pm_cnt == 0:
                if slug_val and slug_val in canonical_by_slug and str(canonical_by_slug[slug_val]["id"]) != str(r["id"]):
                    canonical_ref = canonical_by_slug[slug_val]
                    reason = "empty_duplicate_on_10fabdc7_same_slug"
                elif str(best_canonical_on_tenant["id"]) != str(r["id"]) and int(best_canonical_on_tenant.get("pm_cnt") or 0) > 0:
                    canonical_ref = best_canonical_on_tenant
                    reason = "empty_duplicate_on_10fabdc7_zero_matches"

            if reason and canonical_ref is not None:
                candidates.append(
                    ProfileDupCandidate(
                        id=str(r["id"]),
                        tenant_id=tid,
                        profile_name=name,
                        profile_slug=slug_val,
                        is_active=bool(r.get("is_active")),
                        pm_cnt=pm_cnt,
                        action_cnt=action_cnt,
                        reason=reason,
                        canonical_profile_id=str(canonical_ref["id"]),
                        canonical_profile_name=str(canonical_ref["profile_name"]),
                    )
                )

    return candidates


async def _set_platform_admin(session: Any) -> None:
    """Always enforce ``SET LOCAL app.is_platform_admin = 'true'`` on Postgres."""
    from sqlalchemy import text

    bind = session.get_bind() if hasattr(session, "get_bind") else session.bind
    if bind is not None and bind.dialect.name == "postgresql":
        await session.execute(text("SET LOCAL app.is_platform_admin = 'true'"))


async def run_task_profiles(session_factory: Any, apply: bool, summary: HygieneSummary) -> None:
    from sqlalchemy import text

    async with session_factory() as session:
        await _set_platform_admin(session)
        rows_res = await session.execute(
            text(
                """
                SELECT
                    cp.id,
                    cp.tenant_id,
                    cp.profile_name,
                    cp.profile_slug,
                    cp.is_active,
                    COALESCE(pm.pm_cnt, 0) AS pm_cnt,
                    COALESCE(uta.action_cnt, 0) AS action_cnt
                FROM company_profiles cp
                LEFT JOIN (
                    SELECT profile_id, COUNT(*) AS pm_cnt
                    FROM profile_matches
                    GROUP BY profile_id
                ) pm ON pm.profile_id = cp.id
                LEFT JOIN (
                    SELECT profile_id, COUNT(*) AS action_cnt
                    FROM user_tender_actions
                    GROUP BY profile_id
                ) uta ON uta.profile_id = cp.id
                ORDER BY cp.tenant_id, cp.is_active DESC, cp.profile_name
                """
            )
        )
        rows = [dict(r._mapping) for r in rows_res.fetchall()]
        summary.profiles_checked = len(rows)

        candidates = identify_duplicate_profiles(rows)
        summary.profiles_to_deactivate = len(candidates)
        summary.profile_candidates = [asdict(c) for c in candidates]

        logger.info(
            "[Task A - company_profiles] Checked %d profiles, found %d active duplicate(s) to deactivate.",
            len(rows),
            len(candidates),
        )
        for cand in candidates:
            logger.info(
                "  - [%s] tenant=%s name=%r slug=%r pm_cnt=%d action_cnt=%d canonical=%r (%s)",
                cand.reason,
                cand.tenant_id,
                cand.profile_name,
                cand.profile_slug,
                cand.pm_cnt,
                cand.action_cnt,
                cand.canonical_profile_name,
                cand.id,
            )

        if apply and candidates:
            ids = [c.id for c in candidates]
            upd = await session.execute(
                text(
                    """
                    UPDATE company_profiles
                    SET is_active = FALSE, updated_at = NOW()
                    WHERE id = ANY(CAST(:ids AS uuid[]))
                      AND is_active = TRUE
                    """
                ),
                {"ids": ids},
            )
            await session.commit()
            summary.profiles_deactivated = int(upd.rowcount or 0)
            logger.info(
                "[Task A - company_profiles] Deactivated %d row(s) (is_active = FALSE, zero deletions).",
                summary.profiles_deactivated,
            )
        else:
            await session.rollback()


async def run_task_ao_deadlines(session_factory: Any, apply: bool, summary: HygieneSummary) -> None:
    from sqlalchemy import text

    async with session_factory() as session:
        await _set_platform_admin(session)
        dist_res = await session.execute(
            text(
                """
                SELECT
                    EXTRACT(YEAR FROM deadline_at)::int AS yr,
                    COUNT(*) AS cnt,
                    COUNT(*) FILTER (WHERE published_at IS NOT NULL AND published_at <= NOW()) AS updatable_cnt
                FROM tenders
                WHERE source_type = 'ao'
                  AND status = 'awarded'
                  AND deadline_at > NOW()
                GROUP BY 1
                ORDER BY 1
                """
            )
        )
        by_year: Dict[str, int] = {}
        total = 0
        updatable = 0
        for row in dist_res.fetchall():
            yr = str(row[0])
            cnt = int(row[1])
            upd_cnt = int(row[2])
            by_year[yr] = cnt
            total += cnt
            updatable += upd_cnt

        sample_res = await session.execute(
            text(
                """
                SELECT portal_id
                FROM tenders
                WHERE source_type = 'ao'
                  AND status = 'awarded'
                  AND deadline_at > NOW()
                ORDER BY deadline_at DESC
                LIMIT 10
                """
            )
        )
        sample_ids = [int(r[0]) for r in sample_res.fetchall()]

        summary.ao_future_total = total
        summary.ao_future_by_year = by_year
        summary.ao_future_updatable = updatable
        summary.ao_future_skipped_no_valid_published_at = total - updatable
        summary.ao_sample_portal_ids = sample_ids

        logger.info(
            "[Task B - AO awarded future deadlines] Found %d row(s) with deadline_at > NOW(); "
            "updatable (published_at <= NOW()): %d; skipped: %d; by_year=%s; sample_portal_ids=%s",
            total,
            updatable,
            total - updatable,
            by_year,
            sample_ids,
        )
        logger.warning(
            "[Task B safety note] --apply replaces tenders.deadline_at with published_at ONLY for "
            "already-awarded AOs where published_at IS NOT NULL AND published_at <= NOW(). "
            "There is no separate original_deadline_at column; archive/log output above before applying."
        )

        if apply and updatable > 0:
            upd = await session.execute(
                text(
                    """
                    UPDATE tenders
                    SET deadline_at = published_at, updated_at = NOW()
                    WHERE source_type = 'ao'
                      AND status = 'awarded'
                      AND deadline_at > NOW()
                      AND published_at IS NOT NULL
                      AND published_at <= NOW()
                    """
                )
            )
            await session.commit()
            summary.ao_future_updated = int(upd.rowcount or 0)
            logger.info(
                "[Task B - AO awarded future deadlines] Updated %d row(s).",
                summary.ao_future_updated,
            )
        else:
            await session.rollback()


async def run_task_regions(
    session_factory: Any,
    apply: bool,
    batch_size: int,
    summary: HygieneSummary,
) -> None:
    from sqlalchemy import text

    region_counts: Counter[str] = Counter()
    last_portal_id = -1
    batch_num = 0

    while True:
        async with session_factory() as session:
            await _set_platform_admin(session)
            res = await session.execute(
                text(
                    """
                    SELECT
                        t.portal_id,
                        t.execution_location,
                        t.normalized_city,
                        b.official_name AS buyer_name
                    FROM tenders t
                    LEFT JOIN buyers b ON b.id = t.buyer_id
                    WHERE (t.normalized_region IS NULL OR t.normalized_region = '')
                      AND t.portal_id > :last_id
                    ORDER BY t.portal_id ASC
                    LIMIT :batch_size
                    """
                ),
                {"last_id": last_portal_id, "batch_size": batch_size},
            )
            rows = res.fetchall()
            if not rows:
                await session.rollback()
                break

            batch_num += 1
            last_portal_id = int(rows[-1][0])
            summary.regions_missing_scanned += len(rows)

            updates: List[Tuple[int, str, Optional[str]]] = []
            for portal_id, exec_loc, existing_city, buyer_name in rows:
                city, region = resolve_moroccan_city_and_region(exec_loc, buyer_name)
                if region:
                    summary.regions_resolved += 1
                    region_counts[region] += 1
                    final_city = existing_city if (existing_city and str(existing_city).strip()) else city
                    updates.append((int(portal_id), region, final_city))
                else:
                    summary.regions_unresolved += 1

            if apply and updates:
                # Re-assert SET LOCAL inside the same transaction before UPDATE.
                await _set_platform_admin(session)
                payload = json.dumps(
                    [
                        {"portal_id": pid, "region": reg, "city": cty}
                        for pid, reg, cty in updates
                    ]
                )
                upd = await session.execute(
                    text(
                        """
                        UPDATE tenders AS t
                        SET
                            normalized_region = v.region,
                            normalized_city = COALESCE(NULLIF(t.normalized_city, ''), v.city),
                            updated_at = NOW()
                        FROM jsonb_to_recordset(CAST(:payload AS jsonb))
                            AS v(portal_id bigint, region text, city text)
                        WHERE t.portal_id = v.portal_id
                        """
                    ),
                    {"payload": payload},
                )
                await session.commit()
                updated_cnt = int(upd.rowcount or 0)
                summary.regions_updated += updated_cnt
                logger.info(
                    "[Task C - regions] Batch %d committed: scanned=%d resolved=%d updated=%d (last_portal_id=%d)",
                    batch_num,
                    len(rows),
                    len(updates),
                    updated_cnt,
                    last_portal_id,
                )
            else:
                await session.rollback()
                logger.info(
                    "[Task C - regions] Batch %d (dry-run): scanned=%d resolved=%d unresolved=%d (last_portal_id=%d)",
                    batch_num,
                    len(rows),
                    len(updates),
                    len(rows) - len(updates),
                    last_portal_id,
                )

    summary.regions_distribution = dict(region_counts.most_common())
    pct = (
        (summary.regions_resolved / summary.regions_missing_scanned * 100.0)
        if summary.regions_missing_scanned
        else 0.0
    )
    logger.info(
        "[Task C - regions] Done. Scanned=%d Resolved=%d (%.1f%%) Unresolved=%d Updated=%d",
        summary.regions_missing_scanned,
        summary.regions_resolved,
        pct,
        summary.regions_unresolved,
        summary.regions_updated,
    )


async def run_hygiene(task: str, apply: bool, batch_size: int) -> HygieneSummary:
    from src.core.tenant_context import use_tenant_context
    from src.database.session import async_session_factory, engine
    from src.models.tenant import DEFAULT_TENANT_ID

    summary = HygieneSummary(mode="apply" if apply else "dry-run", task=task)
    try:
        with use_tenant_context(DEFAULT_TENANT_ID, is_platform_admin=True):
            if task in ("all", "profiles"):
                await run_task_profiles(async_session_factory, apply=apply, summary=summary)
            if task in ("all", "ao-deadlines"):
                await run_task_ao_deadlines(async_session_factory, apply=apply, summary=summary)
            if task in ("all", "regions"):
                await run_task_regions(
                    async_session_factory,
                    apply=apply,
                    batch_size=max(100, batch_size),
                    summary=summary,
                )
    finally:
        await engine.dispose()

    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Idempotent scoring hygiene backfill (dry-run by default).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Read-only audit and report (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Execute safe database updates (never deletes company_profiles).",
    )
    parser.add_argument(
        "--task",
        choices=("all", "profiles", "ao-deadlines", "regions"),
        default="all",
        help="Which hygiene task to execute (default: all).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Batch commit size for Task C region backfill (default: {DEFAULT_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print final summary as JSON to stdout.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = build_arg_parser().parse_args(argv)
    apply = bool(args.apply)

    logger.info(
        "Starting scoring_hygiene_backfill (mode=%s, task=%s, batch_size=%d)",
        "APPLY" if apply else "DRY-RUN",
        args.task,
        args.batch_size,
    )
    summary = asyncio.run(run_hygiene(task=args.task, apply=apply, batch_size=args.batch_size))

    if args.json:
        print(json.dumps(asdict(summary), ensure_ascii=False, indent=2))
    else:
        logger.info("Summary: %s", json.dumps(asdict(summary), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
