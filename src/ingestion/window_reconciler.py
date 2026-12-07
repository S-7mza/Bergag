from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


def build_deadline_horizons(today: date, max_days: int = 185) -> List[Tuple[date, date]]:
    """
    Partitions future active consultation deadlines into bounded date buckets
    so portal queries never depend on a fragile 100+ page sequential crawl.
    """
    raw_spans = [
        (0, 7),
        (8, 15),
        (16, 30),
        (31, 60),
        (61, 120),
        (121, min(185, max_days)),
    ]
    if max_days > 185:
        raw_spans.append((186, max_days))
    return [
        (today + timedelta(days=s), today + timedelta(days=e))
        for s, e in raw_spans
        if s <= e and s <= max_days
    ]


def build_pub_backfill_horizons(today: date, max_days: int = 120) -> List[Tuple[date, date]]:
    """
    Partitions recent publication history up to `max_days` (default 120) into bounded buckets
    so publication-date bisecting can recover any AO missed by deadline-bucket filtering.
    """
    raw_spans = [(0, 2), (3, 7), (8, 15), (16, 30), (31, 60), (61, 90), (91, max(91, max_days))]
    out: List[Tuple[date, date]] = []
    for d_end, d_start in raw_spans:
        if d_end > max_days:
            continue
        s = today - timedelta(days=min(max_days, d_start))
        e = today - timedelta(days=d_end)
        if s <= e:
            out.append((s, e))
    return out


def build_pub_day_horizons(today: date, days_back: int = 30) -> List[Tuple[date, date]]:
    """
    Partitions recent publication history into progressively finer date buckets
    (wider further back, narrower near today) ready for probe + bisection.
    """
    days_back = max(1, days_back)
    spans: List[Tuple[int, int]] = []
    if days_back > 14:
        spans.append((days_back, 15))
    if days_back > 7:
        spans.append((min(days_back, 14), 8))
    if days_back > 3:
        spans.append((min(days_back, 7), 4))
    spans.append((min(days_back, 3), 2))
    spans.append((1, 0))

    seen: set[Tuple[date, date]] = set()
    out: List[Tuple[date, date]] = []
    for back_start, back_end in spans:
        if back_start < back_end:
            continue
        s = today - timedelta(days=back_start)
        e = today - timedelta(days=back_end)
        if (s, e) not in seen:
            seen.add((s, e))
            out.append((s, e))
    return out


async def probe_and_bisect_windows(
    buckets: List[Tuple[date, date]],
    probe_portal_count: Callable[[date, date], Awaitable[int]],
    count_db_in_window: Callable[[date, date], Awaitable[int]],
    *,
    leaf_threshold: int = 200,
    max_depth: int = 5,
    strict_recheck: bool = False,
) -> Dict[str, Any]:
    """
    Recursively probes bounded date buckets `[start_date, end_date]` against PostgreSQL:
    - Clean buckets (`portal_count <= db_count` unless `strict_recheck`) are skipped in 1 probe.
    - Incomplete buckets (`portal_count > db_count`) larger than `leaf_threshold` (default 200 = 4 pages)
      are bisected in half by date until each leaf window is small enough to crawl reliably.
    """
    incomplete_windows: List[Dict[str, Any]] = []
    clean_windows: List[Dict[str, Any]] = []
    failed_probes: List[Dict[str, Any]] = []
    windows_probed = 0

    async def _inspect(w_start: date, w_end: date, depth: int) -> None:
        nonlocal windows_probed
        windows_probed += 1
        try:
            portal_cnt = int(await probe_portal_count(w_start, w_end) or 0)
        except Exception as e:
            logger.warning(f"[WindowReconciler] Portal probe failed for {w_start}..{w_end}: {e}")
            failed_probes.append({
                "start_date": w_start.isoformat(),
                "end_date": w_end.isoformat(),
                "error": str(e)[:150],
            })
            return

        db_cnt = int(await count_db_in_window(w_start, w_end) or 0)
        deficit = max(0, portal_cnt - db_cnt)

        if portal_cnt == 0 or (deficit == 0 and not strict_recheck):
            clean_windows.append({
                "start_date": w_start.isoformat(),
                "end_date": w_end.isoformat(),
                "portal_count": portal_cnt,
                "db_count": db_cnt,
            })
            return

        span_days = (w_end - w_start).days
        if portal_cnt > leaf_threshold and span_days >= 1 and depth < max_depth:
            mid = w_start + timedelta(days=span_days // 2)
            await _inspect(w_start, mid, depth + 1)
            await _inspect(mid + timedelta(days=1), w_end, depth + 1)
            return

        incomplete_windows.append({
            "start_date": w_start.isoformat(),
            "end_date": w_end.isoformat(),
            "portal_count": portal_cnt,
            "db_count": db_cnt,
            "deficit": deficit,
            "pages_needed": max(1, (portal_cnt + 49) // 50),
        })

    for s_date, e_date in buckets:
        if s_date > e_date:
            s_date, e_date = e_date, s_date
        await _inspect(s_date, e_date, 0)

    incomplete_windows.sort(key=lambda w: (w["start_date"], w["end_date"]))
    total_deficit = sum(w["deficit"] for w in incomplete_windows)
    total_portal_in_incomplete = sum(w["portal_count"] for w in incomplete_windows)
    pages_to_crawl = sum(w["pages_needed"] for w in incomplete_windows)

    return {
        "windows_probed": windows_probed,
        "windows_skipped": len(clean_windows),
        "incomplete_count": len(incomplete_windows),
        "incomplete_windows": incomplete_windows,
        "clean_windows": clean_windows,
        "failed_probes": failed_probes,
        "earliest_start": incomplete_windows[0]["start_date"] if incomplete_windows else None,
        "latest_end": incomplete_windows[-1]["end_date"] if incomplete_windows else None,
        "total_deficit": total_deficit,
        "total_portal_in_incomplete": total_portal_in_incomplete,
        "pages_to_crawl": pages_to_crawl,
    }
