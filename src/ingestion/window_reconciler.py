from __future__ import annotations

import asyncio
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
    probe_portal_count: Optional[Callable[[date, date], Awaitable[int]]],
    count_db_in_window: Callable[[date, date], Awaitable[int]],
    *,
    leaf_threshold: int = 200,
    max_depth: int = 7,
    strict_recheck: bool = False,
    probe_portal_with_ids: Optional[Callable[[date, date], Awaitable[Tuple[int, List[int]]]]] = None,
    db_active_ids: Optional[set[int]] = None,
    stop_on_first_leaf: bool = False,
    on_probe: Optional[Callable[[Dict[str, Any]], None]] = None,
    abort_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """
    Recursively probes bounded date buckets `[start_date, end_date]` against PostgreSQL:
    - Clean buckets (`portal_count <= db_count` AND no page-1 ID mismatch unless `strict_recheck`)
      are pruned in 1 probe (skipping entire subtrees in O(log N)).
    - Incomplete buckets larger than `leaf_threshold` are bisected at midpoint (split left/right)
      until each leaf window is small enough to crawl reliably.
    """
    incomplete_windows: List[Dict[str, Any]] = []
    clean_windows: List[Dict[str, Any]] = []
    failed_probes: List[Dict[str, Any]] = []
    windows_probed = 0

    async def _inspect(w_start: date, w_end: date, depth: int) -> None:
        nonlocal windows_probed
        if callable(abort_check) and abort_check():
            return
        if stop_on_first_leaf and incomplete_windows:
            return
        windows_probed += 1
        if callable(on_probe):
            try:
                on_probe({
                    "phase": "probing",
                    "start_date": w_start.isoformat(),
                    "end_date": w_end.isoformat(),
                    "depth": depth,
                    "windows_probed": windows_probed,
                })
            except Exception:
                pass
        sample_ids: List[int] = []
        probe_err: Optional[Exception] = None
        for _attempt in range(2):
            try:
                if probe_portal_with_ids is not None:
                    raw_cnt, raw_ids = await probe_portal_with_ids(w_start, w_end)
                    portal_cnt = int(raw_cnt or 0)
                    sample_ids = [int(x) for x in (raw_ids or []) if x]
                elif probe_portal_count is not None:
                    portal_cnt = int(await probe_portal_count(w_start, w_end) or 0)
                else:
                    portal_cnt = 0
                probe_err = None
                break
            except Exception as e:
                probe_err = e
                if _attempt == 0:
                    await asyncio.sleep(0.4)
        if probe_err is not None:
            logger.warning(f"[WindowReconciler] Portal probe failed for {w_start}..{w_end}: {probe_err}")
            failed_probes.append({
                "start_date": w_start.isoformat(),
                "end_date": w_end.isoformat(),
                "error": str(probe_err)[:150],
            })
            span_days_fail = (w_end - w_start).days
            if span_days_fail >= 1 and depth < max_depth:
                mid_f = w_start + timedelta(days=span_days_fail // 2)
                await _inspect(w_start, mid_f, depth + 1)
                if stop_on_first_leaf and incomplete_windows:
                    return
                await _inspect(mid_f + timedelta(days=1), w_end, depth + 1)
            else:
                incomplete_windows.append({
                    "start_date": w_start.isoformat(),
                    "end_date": w_end.isoformat(),
                    "portal_count": 50,
                    "db_count": 0,
                    "deficit": 1,
                    "missing_sample_ids": [],
                    "has_id_swap": False,
                    "pages_needed": 3,
                    "probe_failed": True,
                })
            return

        db_cnt = int(await count_db_in_window(w_start, w_end) or 0)
        deficit = max(0, portal_cnt - db_cnt)
        if callable(on_probe):
            try:
                on_probe({
                    "phase": "probed",
                    "start_date": w_start.isoformat(),
                    "end_date": w_end.isoformat(),
                    "depth": depth,
                    "windows_probed": windows_probed,
                    "portal_count": portal_cnt,
                    "db_count": db_cnt,
                    "deficit": deficit,
                })
            except Exception:
                pass
        missing_sample = (
            [pid for pid in sample_ids if pid not in db_active_ids]
            if (db_active_ids is not None and sample_ids)
            else []
        )
        has_id_swap = len(missing_sample) > 0

        if portal_cnt == 0 or (deficit == 0 and not has_id_swap and not strict_recheck):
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
            if stop_on_first_leaf and incomplete_windows:
                return
            await _inspect(mid + timedelta(days=1), w_end, depth + 1)
            return

        incomplete_windows.append({
            "start_date": w_start.isoformat(),
            "end_date": w_end.isoformat(),
            "portal_count": portal_cnt,
            "db_count": db_cnt,
            "deficit": max(deficit, len(missing_sample)),
            "missing_sample_ids": missing_sample[:25],
            "has_id_swap": has_id_swap,
            "pages_needed": max(1, (portal_cnt + 49) // 50),
        })

    for s_date, e_date in buckets:
        if stop_on_first_leaf and incomplete_windows:
            break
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


async def binary_locate_first_missing_page(
    total_pages: int,
    fetch_page_ids: Callable[[int], Awaitable[List[int]]],
    db_active_ids: set[int],
    *,
    page_size: int = 50,
    abort_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """
    O(log P) binary search over stateless paginated listings sorted descending by portal_id:
    Probes the midpoint page (`mid = (low + high) // 2`), detects direct missing IDs on `mid`,
    or compares DB count strictly above `max(page_ids)` against `(mid - 1) * page_size` to decide
    whether to split left (`[low .. mid-1]`) or right (`[mid+1 .. high]`).
    """
    if total_pages <= 0:
        return {"found": False, "first_missing_page": None, "missing_ids_sample": [], "probes": 0, "trace": []}

    low = 1
    high = total_pages
    best_page: Optional[int] = None
    best_missing_ids: List[int] = []
    visited: Dict[int, List[int]] = {}
    trace: List[Dict[str, Any]] = []

    while low <= high:
        if abort_check and abort_check():
            break
        mid = (low + high) // 2
        if mid in visited:
            break
        page_ids = [int(x) for x in (await fetch_page_ids(mid) or []) if x]
        visited[mid] = page_ids
        missing_here = [pid for pid in page_ids if pid not in db_active_ids]

        if missing_here:
            best_page = mid
            best_missing_ids = missing_here
            trace.append({
                "page": mid,
                "decision": "hit_split_left",
                "missing_on_page": len(missing_here),
            })
            # Keep splitting left to locate the very first missing page
            high = mid - 1
            continue

        if not page_ids:
            trace.append({"page": mid, "decision": "empty_split_left", "missing_on_page": 0})
            high = mid - 1
            continue

        max_id_on_page = max(page_ids)
        db_above_count = sum(1 for pid in db_active_ids if pid > max_id_on_page)
        expected_above = (mid - 1) * page_size

        if db_above_count < expected_above:
            trace.append({
                "page": mid,
                "decision": "split_left_rank_deficit",
                "db_above": db_above_count,
                "expected_above": expected_above,
            })
            high = mid - 1
        else:
            trace.append({
                "page": mid,
                "decision": "split_right",
                "db_above": db_above_count,
                "expected_above": expected_above,
            })
            low = mid + 1

    # Fallback probe if monotonic rank assumption shifted due to non-sequential holes
    if best_page is None and total_pages >= 1 and not (abort_check and abort_check()):
        for fallback_p in (1, total_pages // 2 or 1, total_pages):
            if fallback_p in visited:
                continue
            p_ids = [int(x) for x in (await fetch_page_ids(fallback_p) or []) if x]
            visited[fallback_p] = p_ids
            m_here = [pid for pid in p_ids if pid not in db_active_ids]
            trace.append({"page": fallback_p, "decision": "fallback_probe", "missing_on_page": len(m_here)})
            if m_here:
                best_page = fallback_p
                best_missing_ids = m_here
                break

    return {
        "found": best_page is not None,
        "first_missing_page": best_page,
        "missing_ids_sample": best_missing_ids[:25],
        "probes": len(visited),
        "total_pages": total_pages,
        "trace": trace,
    }
