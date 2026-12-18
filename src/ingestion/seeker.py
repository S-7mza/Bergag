from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.database.session import async_session_factory
from src.ingestion.awards.matcher import compute_compound_ref_key
from src.ingestion.coverage import record_source_coverage
from src.ingestion.window_reconciler import binary_locate_first_missing_page
from src.models.tender import Award, SourceCoverageLedger, Tender

logger = logging.getLogger(__name__)

SEEKER_LEDGER_FILE = Path("data/seeker_ledger.json")

try:
    CASABLANCA_TZ = ZoneInfo("Africa/Casablanca")
except ZoneInfoNotFoundError:
    CASABLANCA_TZ = timezone(timedelta(hours=1))

DOMAIN_SOURCE_FAMILY = {
    "bdc": "bdc_notices",
    "awards": "bdc_results",
}


def parse_flexible_date(raw: Optional[str]) -> Optional[date]:
    """Parses DD/MM/YYYY, DD-MM-YYYY, or YYYY-MM-DD into a `date`."""
    s = (raw or "").strip()
    if not s:
        return None
    s = s.split("T")[0].split(" ")[0]
    parts = s.replace("-", "/").split("/")
    if len(parts) != 3:
        return None
    try:
        if len(parts[0]) == 4:
            return date(int(parts[0]), int(parts[1]), int(parts[2]))
        return date(int(parts[2]), int(parts[1]), int(parts[0]))
    except (ValueError, TypeError):
        return None


def _to_utc_dt(d: date, end_of_day: bool = False) -> datetime:
    t = datetime.max.time() if end_of_day else datetime.min.time()
    return datetime.combine(d, t, tzinfo=CASABLANCA_TZ).astimezone(timezone.utc)


def _parse_card_dt_utc(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        d = parse_flexible_date(s)
        if d is not None:
            return datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc)
    return None


def _read_ledger_file() -> Dict[str, Dict[str, Any]]:
    if not SEEKER_LEDGER_FILE.exists():
        return {}
    try:
        with open(SEEKER_LEDGER_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}
    except Exception as e:
        logger.warning(f"[AvisSeeker] Failed to read {SEEKER_LEDGER_FILE}: {e}")
    return {}


def _write_ledger_file(data: Dict[str, Dict[str, Any]]) -> None:
    try:
        SEEKER_LEDGER_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = SEEKER_LEDGER_FILE.with_suffix(".json.tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp_path.replace(SEEKER_LEDGER_FILE)
    except Exception as e:
        logger.warning(f"[AvisSeeker] Failed to persist {SEEKER_LEDGER_FILE}: {e}")


def _extract_seeker_from_notes(notes: Optional[str]) -> Optional[Dict[str, Any]]:
    if not notes or not isinstance(notes, str):
        return None
    txt = notes.strip()
    if not txt.startswith("{"):
        return None
    try:
        parsed = json.loads(txt)
        if isinstance(parsed, dict) and isinstance(parsed.get("seeker"), dict):
            return dict(parsed["seeker"])
    except Exception:
        return None
    return None


async def save_seeker_position(
    entry: Dict[str, Any],
    session: Optional[AsyncSession] = None,
) -> Dict[str, Any]:
    """
    Persists an Avis Seeker bookmark for `(domain, year)` in both:
    - PostgreSQL `source_coverage_ledger` (via `record_source_coverage` JSON notes)
    - `data/seeker_ledger.json` fallback
    """
    domain = str(entry.get("domain") or "bdc").lower().strip()
    if domain not in DOMAIN_SOURCE_FAMILY:
        domain = "bdc"
    year = int(entry.get("year") or datetime.now(CASABLANCA_TZ).year)
    now_iso = datetime.now(timezone.utc).isoformat()

    clean: Dict[str, Any] = {
        "domain": domain,
        "year": year,
        "source_family": DOMAIN_SOURCE_FAMILY[domain],
        "db_count": int(entry.get("db_count") or 0),
        "portal_total": int(entry["portal_total"]) if entry.get("portal_total") is not None else None,
        "missing_estimate": int(entry.get("missing_estimate") or 0),
        "coverage_pct": float(entry.get("coverage_pct") or 0.0),
        "status": str(entry.get("status") or "partial"),
        "total_pages": int(entry["total_pages"]) if entry.get("total_pages") is not None else None,
        "start_page_for_year": int(entry["start_page_for_year"]) if entry.get("start_page_for_year") is not None else None,
        "end_page_for_year": int(entry["end_page_for_year"]) if entry.get("end_page_for_year") is not None else None,
        "last_page_scanned": int(entry.get("last_page_scanned") or 0),
        "next_start_page": max(1, int(entry.get("next_start_page") or 1)),
        "last_date_reached": entry.get("last_date_reached"),
        "last_portal_id": int(entry["last_portal_id"]) if entry.get("last_portal_id") else None,
        "last_batch_id": entry.get("last_batch_id"),
        "probes_used": int(entry.get("probes_used") or 0),
        "method": entry.get("method"),
        "updated_at": now_iso,
    }

    ledger = _read_ledger_file()
    key = f"{domain}:{year}"
    prev = ledger.get(key) or {}
    merged = {**prev, **{k: v for k, v in clean.items() if v is not None}}
    # Always allow resetting missing_estimate / last_page_scanned when explicitly provided
    for req_k in ("missing_estimate", "coverage_pct", "status", "next_start_page", "last_page_scanned", "db_count"):
        merged[req_k] = clean[req_k]
    merged["updated_at"] = now_iso
    ledger[key] = merged
    _write_ledger_file(ledger)

    notes_payload = json.dumps({"seeker": merged}, ensure_ascii=False)
    cov_status = merged["status"] if merged["status"] in ("complete", "partial", "unknown") else "partial"
    date_min = _parse_card_dt_utc(merged.get("last_date_reached"))

    async def _write_db(sess: AsyncSession) -> None:
        await record_source_coverage(
            sess,
            source_family=DOMAIN_SOURCE_FAMILY[domain],
            fiscal_year=year,
            pages_fetched=int(merged.get("last_page_scanned") or 0),
            pages_failed=0,
            records_collected=int(merged.get("db_count") or 0),
            coverage_status=cov_status,
            date_min=date_min,
            notes=notes_payload,
        )

    try:
        if session is not None:
            await _write_db(session)
        else:
            async with async_session_factory() as db_sess:
                await _write_db(db_sess)
                await db_sess.commit()
    except Exception as e:
        logger.debug(f"[AvisSeeker] DB save skipped for {key}: {e}")

    return merged


async def get_seeker_position(
    domain: str,
    year: int,
    session: Optional[AsyncSession] = None,
) -> Optional[Dict[str, Any]]:
    """Loads the newest seeker bookmark for `(domain, year)` from DB + JSON ledger."""
    dom = str(domain or "bdc").lower().strip()
    yr = int(year)
    file_entry = _read_ledger_file().get(f"{dom}:{yr}")
    db_entry: Optional[Dict[str, Any]] = None

    async def _read_db(sess: AsyncSession) -> Optional[Dict[str, Any]]:
        stmt = select(SourceCoverageLedger).where(
            SourceCoverageLedger.source_family == DOMAIN_SOURCE_FAMILY.get(dom, "bdc_notices"),
            SourceCoverageLedger.fiscal_year == yr,
        )
        row = (await sess.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        parsed = _extract_seeker_from_notes(getattr(row, "notes", None))
        if parsed:
            return parsed
        return {
            "domain": dom,
            "year": yr,
            "source_family": row.source_family,
            "db_count": int(row.records_collected or 0),
            "last_page_scanned": int(row.pages_fetched or 0),
            "next_start_page": max(1, int(row.pages_fetched or 0) + 1),
            "status": row.coverage_status or "unknown",
            "last_date_reached": row.date_min.date().isoformat() if row.date_min else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }

    try:
        if session is not None:
            db_entry = await _read_db(session)
        else:
            async with async_session_factory() as db_sess:
                db_entry = await _read_db(db_sess)
    except Exception:
        db_entry = None

    if file_entry and db_entry:
        return file_entry if str(file_entry.get("updated_at") or "") >= str(db_entry.get("updated_at") or "") else db_entry
    return db_entry or file_entry


async def _fetch_db_year_counts(session: AsyncSession, domain: str) -> Dict[int, Dict[str, Any]]:
    """Returns `{year: {"db_count": int, "min_date": str|None, "max_date": str|None}}` from PostgreSQL."""
    out: Dict[int, Dict[str, Any]] = {}
    if domain == "bdc":
        yr_expr = extract("year", Tender.published_at)
        stmt = (
            select(
                yr_expr.label("yr"),
                func.count(Tender.portal_id).label("cnt"),
                func.min(Tender.published_at).label("min_dt"),
                func.max(Tender.published_at).label("max_dt"),
            )
            .where(Tender.source_type == "bdc", Tender.published_at.is_not(None))
            .group_by(yr_expr)
        )
    else:
        yr_expr = extract("year", Award.published_at)
        stmt = (
            select(
                yr_expr.label("yr"),
                func.count(Award.id).label("cnt"),
                func.min(Award.published_at).label("min_dt"),
                func.max(Award.published_at).label("max_dt"),
            )
            .where(
                Award.published_at.is_not(None),
                or_(Award.compound_ref_key.is_(None), ~Award.compound_ref_key.like("AO:%")),
                or_(Award.tender_id.is_(None), Award.tender_id < 10_000_000_000),
            )
            .group_by(yr_expr)
        )
    rows = (await session.execute(stmt)).all()
    for r in rows:
        if r.yr is None:
            continue
        yr = int(r.yr)
        out[yr] = {
            "db_count": int(r.cnt or 0),
            "min_date": r.min_dt.date().isoformat() if r.min_dt else None,
            "max_date": r.max_dt.date().isoformat() if r.max_dt else None,
        }
    return out


async def list_seeker_overview(
    domain: Optional[str] = None,
    years_back: int = 5,
    session: Optional[AsyncSession] = None,
) -> Dict[str, Any]:
    """
    Returns per-year DB counts merged with saved Avis Seeker bookmarks for `bdc` and/or `awards`
    so the Admin UI immediately shows where previous batches ended and what remains per year.
    """
    domains = [domain] if domain in ("bdc", "awards") else ["bdc", "awards"]
    cur_year = datetime.now(CASABLANCA_TZ).year
    default_years = {cur_year - i for i in range(max(1, years_back))}
    file_ledger = _read_ledger_file()

    async def _collect(sess: AsyncSession) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for dom in domains:
            db_years = await _fetch_db_year_counts(sess, dom)
            fam = DOMAIN_SOURCE_FAMILY[dom]
            db_ledger_rows: Dict[int, Dict[str, Any]] = {}
            try:
                cov_rows = (
                    await sess.execute(
                        select(SourceCoverageLedger).where(SourceCoverageLedger.source_family == fam)
                    )
                ).scalars().all()
                for cr in cov_rows:
                    yr = int(cr.fiscal_year)
                    parsed = _extract_seeker_from_notes(getattr(cr, "notes", None))
                    db_ledger_rows[yr] = parsed or {
                        "domain": dom,
                        "year": yr,
                        "last_page_scanned": int(cr.pages_fetched or 0),
                        "next_start_page": max(1, int(cr.pages_fetched or 0) + 1),
                        "status": cr.coverage_status or "unknown",
                        "last_date_reached": cr.date_min.date().isoformat() if cr.date_min else None,
                        "updated_at": cr.updated_at.isoformat() if cr.updated_at else None,
                    }
            except Exception:
                pass

            all_years = set(default_years) | set(db_years.keys()) | set(db_ledger_rows.keys())
            for k in file_ledger:
                if k.startswith(f"{dom}:"):
                    try:
                        all_years.add(int(k.split(":", 1)[1]))
                    except ValueError:
                        pass

            entries: List[Dict[str, Any]] = []
            for yr in sorted(all_years, reverse=True):
                if yr < 2018 or yr > cur_year + 1:
                    continue
                db_info = db_years.get(yr) or {}
                live_db_cnt = int(db_info.get("db_count") or 0)
                f_pos = file_ledger.get(f"{dom}:{yr}")
                d_pos = db_ledger_rows.get(yr)
                saved = None
                if f_pos and d_pos:
                    saved = f_pos if str(f_pos.get("updated_at") or "") >= str(d_pos.get("updated_at") or "") else d_pos
                else:
                    saved = f_pos or d_pos or {}

                portal_total = saved.get("portal_total")
                if portal_total is not None:
                    portal_total = int(portal_total)
                    missing_est = max(0, portal_total - live_db_cnt)
                    cov_pct = round(min(100.0, (live_db_cnt / portal_total) * 100.0), 1) if portal_total > 0 else 100.0
                else:
                    missing_est = int(saved.get("missing_estimate") or 0)
                    cov_pct = float(saved.get("coverage_pct") or 0.0)

                status = saved.get("status") or ("unknown" if live_db_cnt == 0 else "partial")
                if portal_total is not None and portal_total > 0 and live_db_cnt >= portal_total:
                    status = "complete"
                    missing_est = 0
                    cov_pct = 100.0

                entries.append({
                    "domain": dom,
                    "year": yr,
                    "db_count": live_db_cnt,
                    "db_min_date": db_info.get("min_date"),
                    "db_max_date": db_info.get("max_date"),
                    "portal_total": portal_total,
                    "missing_estimate": missing_est,
                    "coverage_pct": cov_pct,
                    "status": status,
                    "total_pages": saved.get("total_pages"),
                    "start_page_for_year": saved.get("start_page_for_year"),
                    "end_page_for_year": saved.get("end_page_for_year"),
                    "last_page_scanned": int(saved.get("last_page_scanned") or 0),
                    "next_start_page": max(1, int(saved.get("next_start_page") or 1)),
                    "last_date_reached": saved.get("last_date_reached") or db_info.get("min_date"),
                    "last_portal_id": saved.get("last_portal_id"),
                    "last_batch_id": saved.get("last_batch_id"),
                    "probes_used": int(saved.get("probes_used") or 0),
                    "method": saved.get("method"),
                    "updated_at": saved.get("updated_at"),
                })
            result[dom] = entries
        return result

    if session is not None:
        return await _collect(session)
    async with async_session_factory() as db_sess:
        return await _collect(db_sess)


async def seek_bdc_first_missing(
    start_date: str,
    end_date: Optional[str] = None,
    *,
    spider: Any = None,
    page_size: int = 50,
    session: Optional[AsyncSession] = None,
    abort_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """
    Counts DB vs Portal BDC Avis for `[start_date .. end_date]` first, then uses
    O(log P) binary search to jump straight to the first page containing missing Avis
    so historical batches never re-scan tens of thousands of already-ingested pages.
    """
    from src.scraper.client import PortalHttpClient
    from src.scraper.listing_spider import ListingSpider

    s_date = parse_flexible_date(start_date)
    e_date = parse_flexible_date(end_date or start_date) or s_date
    if s_date is None or e_date is None:
        today_ma = datetime.now(CASABLANCA_TZ).date()
        s_date = s_date or today_ma
        e_date = e_date or s_date
    if s_date > e_date:
        s_date, e_date = e_date, s_date

    s_str = s_date.strftime("%d/%m/%Y")
    e_str = e_date.strftime("%d/%m/%Y")
    s_dt = _to_utc_dt(s_date, end_of_day=False)
    e_dt = _to_utc_dt(e_date, end_of_day=True)

    async def _load_db_ids(sess: AsyncSession) -> set[int]:
        res = await sess.execute(
            select(Tender.portal_id).where(
                Tender.source_type == "bdc",
                Tender.published_at >= s_dt,
                Tender.published_at <= e_dt,
            )
        )
        return {int(p) for p in res.scalars().all() if p is not None}

    if session is not None:
        db_ids = await _load_db_ids(session)
    else:
        async with async_session_factory() as db_sess:
            db_ids = await _load_db_ids(db_sess)
    db_count = len(db_ids)

    owns_client = False
    client = None
    if spider is None:
        client = PortalHttpClient(rate_limit_seconds=0.35, read_timeout_seconds=20.0)
        spider = ListingSpider(client)
        owns_client = True

    probes = 0
    try:
        _, p1_cards, portal_total = await spider.fetch_by_date(
            s_str, end_date_str=e_str, page=1, page_size=page_size
        )
        probes += 1
        portal_total = int(portal_total or 0)
        total_pages = max(1, math.ceil(portal_total / page_size)) if portal_total > 0 else 0
        p1_ids = [int(c["portal_id"]) for c in p1_cards if c.get("portal_id")]
        p1_missing = [pid for pid in p1_ids if pid not in db_ids]

        if portal_total == 0 or (db_count >= portal_total and not p1_missing):
            cov_pct = 100.0
            saved = await save_seeker_position(
                {
                    "domain": "bdc",
                    "year": s_date.year,
                    "db_count": db_count,
                    "portal_total": portal_total,
                    "missing_estimate": 0,
                    "coverage_pct": cov_pct,
                    "status": "complete",
                    "total_pages": total_pages,
                    "last_page_scanned": total_pages,
                    "next_start_page": 1,
                    "last_date_reached": s_date.isoformat(),
                    "probes_used": probes,
                    "method": "count_complete",
                },
                session=session,
            )
            return {
                "success": True,
                "domain": "bdc",
                "found": False,
                "status": "complete",
                "start_page": 1,
                "total_pages": total_pages,
                "db_count": db_count,
                "portal_total": portal_total,
                "missing_estimate": 0,
                "probes": probes,
                "method": "count_complete",
                "seeker": saved,
            }

        if p1_missing:
            first_page = 1
            missing_sample = p1_missing[:25]
            method = "page_1_hit"
        else:
            page_cache: Dict[int, List[int]] = {1: p1_ids}

            async def _fetch_ids(p_num: int) -> List[int]:
                nonlocal probes
                if p_num in page_cache:
                    return page_cache[p_num]
                _, cards, _ = await spider.fetch_by_date(
                    s_str, end_date_str=e_str, page=p_num, page_size=page_size
                )
                probes += 1
                ids = [int(c["portal_id"]) for c in cards if c.get("portal_id")]
                page_cache[p_num] = ids
                return ids

            loc = await binary_locate_first_missing_page(
                total_pages,
                _fetch_ids,
                db_ids,
                page_size=page_size,
                abort_check=abort_check,
            )
            if loc.get("found") and loc.get("first_missing_page"):
                first_page = int(loc["first_missing_page"])
                missing_sample = list(loc.get("missing_ids_sample") or [])
                method = "binary_page_search"
            else:
                # Count-guided fallback when portal ordering has mild non-monotonicity
                est_page = max(1, min(total_pages, (db_count // page_size) + 1))
                est_ids = await _fetch_ids(est_page)
                est_missing = [pid for pid in est_ids if pid not in db_ids]
                if est_missing:
                    first_page = est_page
                    missing_sample = est_missing[:25]
                    method = "count_offset_hit"
                else:
                    first_page = est_page
                    missing_sample = []
                    method = "count_offset_estimate"

        missing_est = max(0, portal_total - db_count)
        cov_pct = round(min(100.0, (db_count / portal_total) * 100.0), 1) if portal_total > 0 else 0.0
        saved = await save_seeker_position(
            {
                "domain": "bdc",
                "year": s_date.year,
                "db_count": db_count,
                "portal_total": portal_total,
                "missing_estimate": missing_est,
                "coverage_pct": cov_pct,
                "status": "partial",
                "total_pages": total_pages,
                "next_start_page": first_page,
                "last_date_reached": s_date.isoformat(),
                "probes_used": probes,
                "method": method,
            },
            session=session,
        )
        return {
            "success": True,
            "domain": "bdc",
            "found": True,
            "status": "partial",
            "start_page": first_page,
            "total_pages": total_pages,
            "db_count": db_count,
            "portal_total": portal_total,
            "missing_estimate": missing_est,
            "missing_ids_sample": missing_sample,
            "probes": probes,
            "method": method,
            "seeker": saved,
        }
    finally:
        if owns_client and client is not None:
            try:
                await client.close()
            except Exception:
                pass


async def _award_known_pairs(
    session: AsyncSession,
    cards: List[Dict[str, Any]],
) -> set[Tuple[str, str]]:
    keys = list(
        {
            compute_compound_ref_key(str(c.get("buyer_name") or ""), str(c.get("reference") or ""))[:255]
            for c in cards
            if c.get("reference")
        }
    )
    if not keys:
        return set()
    res = await session.execute(
        select(Award.compound_ref_key, Award.winner_name).where(Award.compound_ref_key.in_(keys))
    )
    return {(str(row[0]), str(row[1])) for row in res.all() if len(row) >= 2}


def _card_identity_tuple(card: Dict[str, Any]) -> Tuple[str, str]:
    ck = compute_compound_ref_key(str(card.get("buyer_name") or ""), str(card.get("reference") or ""))[:255]
    winner = str(card.get("winner_name") or "—").strip()
    return ck, winner


async def seek_awards_start_page(
    *,
    year: Optional[int] = None,
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
    spider: Any = None,
    page_size: int = 50,
    session: Optional[AsyncSession] = None,
    abort_check: Optional[Callable[[], bool]] = None,
    max_duration_seconds: Optional[float] = 55.0,
) -> Dict[str, Any]:
    """
    O(log P) Awards Seeker for `/bdc/entreprise/consultation/resultat`:
    1. Probes page 1 to learn total archive size (`total_pages`).
    2. If `year` or `date_start..date_end` is given, binary-searches `[start_page_for_year .. end_page_for_year]`
       without crawling newer years page-by-page, reusing cached page date bounds.
    3. Counts DB awards in that scope and binary-searches the first page containing missing awards,
       enforcing `max_duration_seconds` so synchronous HTTP requests never exceed Cloudflare's 100s timeout.
    """
    from src.scraper.client import PortalHttpClient
    from src.scraper.results_spider import ResultsSpider

    started_mono = time.monotonic()

    def _time_exhausted() -> bool:
        return bool(max_duration_seconds and (time.monotonic() - started_mono) >= float(max_duration_seconds))

    target_year = int(year) if year else None
    d_start = parse_flexible_date(date_start)
    d_end = parse_flexible_date(date_end)
    if target_year and d_start is None and d_end is None:
        d_start = date(target_year, 1, 1)
        d_end = date(target_year, 12, 31)
    elif d_start is not None and d_end is None:
        d_end = d_start
    elif d_end is not None and d_start is None:
        d_start = d_end
    if d_start and d_end and d_start > d_end:
        d_start, d_end = d_end, d_start

    effective_year = target_year or (d_start.year if d_start else datetime.now(CASABLANCA_TZ).year)
    scope_start_dt = _to_utc_dt(d_start, end_of_day=False) if d_start else None
    scope_end_dt = _to_utc_dt(d_end, end_of_day=True) if d_end else None

    owns_client = False
    client = None
    if spider is None:
        client = PortalHttpClient(rate_limit_seconds=0.30, read_timeout_seconds=18.0)
        spider = ResultsSpider(client)
        owns_client = True

    page_cache: Dict[int, List[Dict[str, Any]]] = {}
    probes = 0
    timed_out = False

    def _remaining_budget() -> Optional[float]:
        if not max_duration_seconds:
            return None
        return max(0.0, float(max_duration_seconds) - (time.monotonic() - started_mono))

    async def _fetch_cards(p: int) -> Tuple[List[Dict[str, Any]], int]:
        nonlocal probes, timed_out
        if p in page_cache:
            return page_cache[p], 0
        rem = _remaining_budget()
        if rem is not None and rem <= 1.0:
            timed_out = True
            return [], 0
        per_call_timeout = min(20.0, rem) if rem is not None else 25.0
        try:
            _, cards, tot = await asyncio.wait_for(
                spider.fetch_results(page=p, page_size=page_size),
                timeout=per_call_timeout,
            )
        except asyncio.TimeoutError:
            timed_out = True
            return [], 0
        probes += 1
        page_cache[p] = list(cards or [])
        return page_cache[p], int(tot or 0)

    def _page_date_bounds(cards: List[Dict[str, Any]]) -> Tuple[Optional[datetime], Optional[datetime]]:
        dts = [_parse_card_dt_utc(c.get("published_at") or c.get("award_date")) for c in cards]
        valid = [d for d in dts if d is not None]
        if not valid:
            return None, None
        return min(valid), max(valid)

    async def _run_with_session(sess: AsyncSession) -> Dict[str, Any]:
        nonlocal timed_out
        p1_cards, portal_total_archive = await _fetch_cards(1)
        if timed_out and not p1_cards:
            return {
                "success": True,
                "domain": "awards",
                "found": False,
                "status": "partial",
                "year": effective_year,
                "start_page": 1,
                "total_pages": 1,
                "db_count": 0,
                "portal_total": 0,
                "probes": probes,
                "timed_out": True,
                "method": "time_budget_exceeded",
            }
        total_archive_pages = max(1, math.ceil(portal_total_archive / page_size)) if portal_total_archive > 0 else 1

        # Count DB awards in target scope (excluding AO awards)
        base_filter = [
            or_(Award.compound_ref_key.is_(None), ~Award.compound_ref_key.like("AO:%")),
            or_(Award.tender_id.is_(None), Award.tender_id < 10_000_000_000),
        ]
        if scope_start_dt and scope_end_dt:
            cnt_stmt = select(func.count(Award.id)).where(
                *base_filter,
                Award.published_at >= scope_start_dt,
                Award.published_at <= scope_end_dt,
            )
        else:
            cnt_stmt = select(func.count(Award.id)).where(*base_filter)
        db_count = int((await sess.execute(cnt_stmt)).scalar() or 0)

        low_bound = 1
        high_bound = total_archive_pages

        # Narrow bounds to [start_page_for_year .. end_page_for_year] when date/year scoped
        if scope_start_dt and scope_end_dt and total_archive_pages > 1:
            # 1) First page where oldest_dt <= scope_end_dt (reverse chronological: newest first)
            lo, hi = 1, total_archive_pages
            found_low = 1
            while lo <= hi:
                if (abort_check and abort_check()) or _time_exhausted():
                    timed_out = timed_out or _time_exhausted()
                    break
                mid = (lo + hi) // 2
                c_mid, _ = await _fetch_cards(mid)
                if not c_mid:
                    hi = mid - 1
                    continue
                oldest_dt, newest_dt = _page_date_bounds(c_mid)
                if oldest_dt is None or newest_dt is None:
                    hi = mid - 1
                    continue
                if oldest_dt > scope_end_dt:
                    lo = mid + 1
                    found_low = lo
                elif newest_dt < scope_start_dt:
                    hi = mid - 1
                else:
                    found_low = mid
                    hi = mid - 1
            low_bound = max(1, min(total_archive_pages, found_low))

            # 2) Last page where newest_dt >= scope_start_dt (seed lo2/hi2 from already-probed pages!)
            lo2, hi2 = low_bound, total_archive_pages
            for cached_p, cached_cards in page_cache.items():
                if cached_p < low_bound or not cached_cards:
                    continue
                _, c_newest = _page_date_bounds(cached_cards)
                if c_newest is None:
                    continue
                if c_newest < scope_start_dt:
                    hi2 = min(hi2, cached_p - 1)
                else:
                    lo2 = max(lo2, cached_p)
            found_high = lo2
            while lo2 <= hi2:
                if (abort_check and abort_check()) or _time_exhausted():
                    timed_out = timed_out or _time_exhausted()
                    break
                mid = (lo2 + hi2) // 2
                c_mid, _ = await _fetch_cards(mid)
                if not c_mid:
                    hi2 = mid - 1
                    continue
                oldest_dt, newest_dt = _page_date_bounds(c_mid)
                if oldest_dt is None or newest_dt is None:
                    hi2 = mid - 1
                    continue
                if newest_dt < scope_start_dt:
                    hi2 = mid - 1
                else:
                    found_high = mid
                    lo2 = mid + 1
            high_bound = max(low_bound, min(total_archive_pages, found_high))

        scope_pages = max(1, high_bound - low_bound + 1)
        portal_scope_total = portal_total_archive if not (scope_start_dt and scope_end_dt) else (scope_pages * page_size)

        # Binary search within [low_bound .. high_bound] for the first page with missing awards
        b_low, b_high = low_bound, high_bound
        best_page: Optional[int] = None
        best_missing_samples: List[Dict[str, Any]] = []
        last_date_reached: Optional[str] = None
        visited_bin: set[int] = set()

        # Fast-path: if DB has 0 awards in this scope, the first missing page is low_bound immediately
        if db_count == 0:
            best_page = low_bound
            c_low, _ = await _fetch_cards(low_bound)
            oldest_low, _ = _page_date_bounds(c_low)
            if oldest_low:
                last_date_reached = oldest_low.astimezone(CASABLANCA_TZ).date().isoformat()
            best_missing_samples = [
                {
                    "reference": str(c.get("reference") or ""),
                    "winner_name": str(c.get("winner_name") or "—")[:80],
                    "published_at": str(c.get("published_at") or "")[:10],
                }
                for c in c_low[:10]
            ]
        else:
            while b_low <= b_high:
                if (abort_check and abort_check()) or _time_exhausted():
                    timed_out = timed_out or _time_exhausted()
                    break
                mid = (b_low + b_high) // 2
                if mid in visited_bin:
                    break
                visited_bin.add(mid)
                cards_mid, _ = await _fetch_cards(mid)
                if not cards_mid:
                    b_high = mid - 1
                    continue

                oldest_dt, newest_dt = _page_date_bounds(cards_mid)
                if oldest_dt:
                    last_date_reached = oldest_dt.astimezone(CASABLANCA_TZ).date().isoformat()

                # Filter to target scope if date-bounded
                scoped_cards = cards_mid
                if scope_start_dt and scope_end_dt:
                    scoped_cards = [
                        c for c in cards_mid
                        if (_parse_card_dt_utc(c.get("published_at") or c.get("award_date")) or scope_start_dt) >= scope_start_dt
                        and (_parse_card_dt_utc(c.get("published_at") or c.get("award_date")) or scope_end_dt) <= scope_end_dt
                    ] or cards_mid

                known_pairs = await _award_known_pairs(sess, scoped_cards)
                missing_here = [c for c in scoped_cards if _card_identity_tuple(c) not in known_pairs]

                if missing_here:
                    best_page = mid
                    best_missing_samples = [
                        {
                            "reference": str(c.get("reference") or ""),
                            "winner_name": str(c.get("winner_name") or "—")[:80],
                            "published_at": str(c.get("published_at") or "")[:10],
                        }
                        for c in missing_here[:10]
                    ]
                    b_high = mid - 1
                    continue

                # All cards on `mid` are known: count DB awards newer than newest_dt on `mid`
                if newest_dt is not None:
                    above_filters = list(base_filter) + [Award.published_at >= newest_dt]
                    if scope_end_dt:
                        above_filters.append(Award.published_at <= scope_end_dt)
                    db_above = int((await sess.execute(select(func.count(Award.id)).where(*above_filters))).scalar() or 0)
                    expected_above = max(0, (mid - low_bound) * page_size)
                    if db_above < expected_above:
                        b_high = mid - 1
                    else:
                        b_low = mid + 1
                else:
                    b_low = mid + 1

        if best_page is None and not timed_out:
            # Check low_bound directly before declaring complete
            c_start, _ = await _fetch_cards(low_bound)
            known_start = await _award_known_pairs(sess, c_start)
            missing_start = [c for c in c_start if _card_identity_tuple(c) not in known_start]
            if missing_start:
                best_page = low_bound
                best_missing_samples = [
                    {
                        "reference": str(c.get("reference") or ""),
                        "winner_name": str(c.get("winner_name") or "—")[:80],
                        "published_at": str(c.get("published_at") or "")[:10],
                    }
                    for c in missing_start[:10]
                ]

        if best_page is None and db_count < portal_scope_total:
            est_page = max(low_bound, min(high_bound, low_bound + (db_count // page_size)))
            best_page = est_page
            method = "time_budget_estimate" if timed_out else "count_offset_estimate"
            status = "partial"
        elif best_page is None:
            best_page = low_bound
            method = "count_complete"
            status = "complete"
        else:
            method = "binary_seek_time_bounded" if timed_out else "binary_seek"
            status = "partial"

        missing_est = 0 if status == "complete" else max(0, portal_scope_total - db_count)
        cov_pct = round(min(100.0, (db_count / portal_scope_total) * 100.0), 1) if portal_scope_total > 0 else 0.0

        saved = await save_seeker_position(
            {
                "domain": "awards",
                "year": effective_year,
                "db_count": db_count,
                "portal_total": portal_scope_total,
                "missing_estimate": missing_est,
                "coverage_pct": cov_pct,
                "status": status,
                "total_pages": total_archive_pages,
                "start_page_for_year": low_bound,
                "end_page_for_year": high_bound,
                "next_start_page": best_page,
                "last_date_reached": last_date_reached,
                "probes_used": probes,
                "method": method,
            },
            session=sess,
        )

        return {
            "success": True,
            "domain": "awards",
            "found": status != "complete",
            "status": status,
            "year": effective_year,
            "start_page": best_page,
            "start_page_for_year": low_bound,
            "end_page_for_year": high_bound,
            "total_pages": total_archive_pages,
            "pages_in_scope": scope_pages,
            "db_count": db_count,
            "portal_total": portal_scope_total,
            "portal_total_archive": portal_total_archive,
            "missing_estimate": missing_est,
            "missing_samples": best_missing_samples,
            "last_date_reached": last_date_reached,
            "probes": probes,
            "timed_out": timed_out,
            "method": method,
            "seeker": saved,
        }

    try:
        if session is not None:
            return await _run_with_session(session)
        async with async_session_factory() as db_sess:
            res = await _run_with_session(db_sess)
            await db_sess.commit()
            return res
    finally:
        if owns_client and client is not None:
            try:
                await client.close()
            except Exception:
                pass
