"""Isolated, durable, single-flight linked-document warming pipeline.

Architecture invariants:
- Single-flight at DB level (`tender_attachment_jobs.portal_id` PRIMARY KEY).
- Global WAF circuit breaker (Redis-backed with in-memory fallback for offline tests):
  a single 403 / 429 / CAPTCHA HTML pauses ALL queued portal downloads immediately.
- Permanent `DEAD_LINK` tombstones on 404/410 or expired/cancelled missing links (0 retries).
- Lease-based crash recovery (`SELECT ... FOR UPDATE SKIP LOCKED` reclaims expired leases).
- Content-hash dedupe (`pdf_sha256`) avoids re-running OCR/embedding for identical PDFs.
- Strictly non-blocking for `mp_web` request handlers (heavy work runs in `QUEUE_CRAWL`).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import logging
from pathlib import Path
import random
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

BASE_PORTAL_URL = "https://www.marchespublics.gov.ma"
ATTACHMENTS_DIR = Path("data/attachments")
WAF_CB_REDIS_KEY = "bergag:waf_cb:portal"
PORTAL_EGRESS_LOCK_KEY = "bergag:lock:portal_egress"

STATE_URL_ONLY = "URL_ONLY"
STATE_QUEUED = "QUEUED"
STATE_FETCHING = "FETCHING"
STATE_DOWNLOADED = "DOWNLOADED"
STATE_EXTRACTING = "EXTRACTING"
STATE_INDEXED = "INDEXED_EMBEDDED"
STATE_DEAD_LINK = "DEAD_LINK"
STATE_WAF_PAUSED = "WAF_PAUSED"
STATE_NEEDS_VISION = "NEEDS_VISION_OCR"
STATE_FAILED = "FAILED"

TERMINAL_OR_ACTIVE_SKIP = (STATE_INDEXED, STATE_DEAD_LINK, STATE_FETCHING, STATE_EXTRACTING)
_CAPTCHA_HINTS = (
    b"recaptcha",
    b"hcaptcha",
    b"captcha",
    b"cf-turnstile",
    b"verify you are human",
    b"request rejected",
    b"access denied",
)

# In-process fallback when Redis is absent (e.g. offline pytest)
_LOCAL_WAF_CB: Dict[str, Any] = {"open": False, "reason": "", "until": None}


def reset_local_waf_circuit() -> None:
    """Reset in-memory fallback circuit breaker (used in unit tests)."""
    _LOCAL_WAF_CB.update({"open": False, "reason": "", "until": None})


async def is_waf_circuit_open() -> Tuple[bool, str]:
    now = datetime.now(timezone.utc)
    if _LOCAL_WAF_CB.get("open"):
        until = _LOCAL_WAF_CB.get("until")
        if until is None or now < until:
            return True, str(_LOCAL_WAF_CB.get("reason") or "waf_circuit_open")
        reset_local_waf_circuit()
    try:
        from src.core.redis_bus import get_redis_client

        r = await get_redis_client()
        if r is not None:
            val = await r.get(WAF_CB_REDIS_KEY)
            if val:
                reason = val.decode("utf-8", "ignore") if isinstance(val, (bytes, bytearray)) else str(val)
                return True, reason or "waf_circuit_open"
    except Exception:
        pass
    return False, ""


async def trip_waf_circuit(reason: str, *, ttl_seconds: int = 900) -> None:
    msg = str(reason or "waf_or_captcha")[:200]
    _LOCAL_WAF_CB.update({
        "open": True,
        "reason": msg,
        "until": datetime.now(timezone.utc) + timedelta(seconds=max(10, int(ttl_seconds))),
    })
    try:
        from src.core.redis_bus import get_redis_client

        r = await get_redis_client()
        if r is not None:
            await r.set(WAF_CB_REDIS_KEY, msg, ex=max(10, int(ttl_seconds)))
    except Exception:
        pass
    logger.warning("[LinkedDocWarmer] WAF circuit breaker OPEN (%ss): %s", ttl_seconds, msg)


async def clear_waf_circuit() -> None:
    reset_local_waf_circuit()
    try:
        from src.core.redis_bus import get_redis_client

        r = await get_redis_client()
        if r is not None:
            await r.delete(WAF_CB_REDIS_KEY)
    except Exception:
        pass


def is_waf_or_captcha_payload(raw_bytes: bytes) -> bool:
    if not raw_bytes or len(raw_bytes) > 200_000:
        return False
    head = raw_bytes[:2048].lower()
    if b"<html" not in head and b"<!doctype" not in head:
        return False
    return any(h in head for h in _CAPTCHA_HINTS)


def normalize_portal_url(raw_url: str) -> str:
    u = str(raw_url or "").strip()
    if u.startswith("http://") or u.startswith("https://"):
        return u
    return f"{BASE_PORTAL_URL}{u if u.startswith('/') else '/' + u}"


async def discover_linked_tenders(
    session: AsyncSession,
    root_portal_id: int,
    *,
    max_linked: int = 6,
) -> List[Dict[str, Any]]:
    """Rank and cap raw linked tenders (target + same-buyer repeat/recent BDCs with URLs).

    Starts from raw `tenders` / `compound_natural_key` / `attachment_url` (NOT `attachment_available`).
    """
    root_row = (
        await session.execute(
            sa_text(
                """
                SELECT portal_id, source_type, buyer_id, title, reference, status,
                       attachment_url, split_part(compound_natural_key, ':', 1) AS buyer_slug,
                       EXISTS (SELECT 1 FROM dce_chunks dc WHERE dc.portal_id = tenders.portal_id) AS has_dce
                FROM tenders
                WHERE portal_id = :pid
                """
            ),
            {"pid": int(root_portal_id)},
        )
    ).mappings().first()
    if not root_row:
        return []

    ranked: List[Dict[str, Any]] = [
        {
            "portal_id": int(root_row["portal_id"]),
            "source_type": str(root_row["source_type"] or "bdc"),
            "attachment_url": str(root_row["attachment_url"] or ""),
            "status": str(root_row["status"] or ""),
            "priority": 10,
            "role": "target",
            "has_dce": bool(root_row["has_dce"]),
        }
    ]

    if max_linked <= 0:
        return ranked

    # Raw title prefix for repeat-predecessor boost (e.g. ARTISWAY 47/2026 -> 71/2026)
    title_prefix = str(root_row["title"] or "").strip()[:36]
    buyer_slug = str(root_row["buyer_slug"] or "").strip()
    if not buyer_slug:
        return ranked

    linked_rows = (
        await session.execute(
            sa_text(
                """
                SELECT t.portal_id, t.source_type, t.attachment_url, t.status, t.title,
                       EXISTS (SELECT 1 FROM dce_chunks dc WHERE dc.portal_id = t.portal_id) AS has_dce,
                       CASE
                           WHEN :tpref <> '' AND lower(left(t.title, 36)) = lower(:tpref) THEN 20
                           WHEN t.status = 'active' THEN 40
                           ELSE 60
                       END AS prio
                FROM tenders t
                WHERE split_part(t.compound_natural_key, ':', 1) = :bslug
                  AND t.portal_id <> :pid
                  AND t.source_type = 'bdc'
                  AND t.attachment_url IS NOT NULL
                  AND t.attachment_url <> ''
                ORDER BY prio ASC, t.published_at DESC NULLS LAST, t.portal_id DESC
                LIMIT :lim
                """
            ),
            {"bslug": buyer_slug, "pid": int(root_portal_id), "tpref": title_prefix, "lim": int(max_linked)},
        )
    ).mappings().all()

    for r in linked_rows:
        ranked.append({
            "portal_id": int(r["portal_id"]),
            "source_type": str(r["source_type"] or "bdc"),
            "attachment_url": str(r["attachment_url"] or ""),
            "status": str(r["status"] or ""),
            "priority": int(r["prio"]),
            "role": "predecessor" if int(r["prio"]) == 20 else "linked_bdc",
            "has_dce": bool(r["has_dce"]),
        })
    return ranked


async def enqueue_linked_doc_warming(
    session: AsyncSession,
    root_portal_id: int,
    *,
    linked_items: Optional[Sequence[Dict[str, Any]]] = None,
    max_linked: int = 6,
    auto_commit: bool = True,
) -> Dict[str, Any]:
    """Single-flight enqueue of target + ranked linked BDC PDFs into `tender_attachment_jobs`.

    Never overwrites `INDEXED_EMBEDDED`, `DEAD_LINK`, or active `FETCHING`/`EXTRACTING` jobs.
    """
    items = list(linked_items) if linked_items is not None else await discover_linked_tenders(
        session, root_portal_id, max_linked=max_linked
    )
    enqueued = 0
    already_indexed = 0
    dead_link = 0
    skipped_no_url = 0

    for it in items:
        pid = int(it["portal_id"])
        raw_url = str(it.get("attachment_url") or "").strip()
        if it.get("has_dce"):
            init_state = STATE_INDEXED
            already_indexed += 1
        elif not raw_url:
            init_state = STATE_DEAD_LINK
            dead_link += 1
            skipped_no_url += 1
        elif str(it.get("source_type") or "bdc").lower() == "ao":
            # AO DCEs require interactive portal form / Playwright flow — never auto-fetch via HTTP GET
            init_state = STATE_URL_ONLY
        else:
            init_state = STATE_QUEUED

        row = (
            await session.execute(
                sa_text(
                    """
                    INSERT INTO tender_attachment_jobs (
                        portal_id, state, source_type, attachment_url, priority,
                        requested_by_portal_id, updated_at
                    ) VALUES (
                        :pid, :state, :stype, :url, :prio, :req_by, now()
                    )
                    ON CONFLICT (portal_id) DO UPDATE SET
                        priority = LEAST(tender_attachment_jobs.priority, EXCLUDED.priority),
                        requested_by_portal_id = COALESCE(tender_attachment_jobs.requested_by_portal_id, EXCLUDED.requested_by_portal_id),
                        state = CASE
                            WHEN tender_attachment_jobs.state IN ('INDEXED_EMBEDDED', 'DEAD_LINK', 'FETCHING', 'EXTRACTING')
                                THEN tender_attachment_jobs.state
                            WHEN EXCLUDED.state = 'INDEXED_EMBEDDED'
                                THEN 'INDEXED_EMBEDDED'
                            ELSE tender_attachment_jobs.state
                        END,
                        updated_at = now()
                    RETURNING state
                    """
                ),
                {
                    "pid": pid,
                    "state": init_state,
                    "stype": str(it.get("source_type") or "bdc"),
                    "url": raw_url or None,
                    "prio": int(it.get("priority") or 100),
                    "req_by": int(root_portal_id),
                },
            )
        ).scalar_one_or_none()
        if row == STATE_QUEUED:
            enqueued += 1

    if auto_commit:
        await session.commit()

    cb_open, cb_reason = await is_waf_circuit_open()
    progress = await get_linked_docs_progress(session, root_portal_id)
    return {
        "enqueued": enqueued,
        "already_indexed": already_indexed,
        "dead_link": dead_link,
        "skipped_no_url": skipped_no_url,
        "waf_circuit_open": cb_open,
        "waf_reason": cb_reason or None,
        "progress": progress,
    }


async def claim_next_attachment_job(
    session: AsyncSession,
    *,
    worker_id: str,
    lease_seconds: int = 180,
) -> Optional[Dict[str, Any]]:
    """Atomically claim one `QUEUED`, retry-due `FAILED`, or expired-lease job via `SKIP LOCKED`."""
    row = (
        await session.execute(
            sa_text(
                """
                WITH candidate AS (
                    SELECT portal_id
                    FROM tender_attachment_jobs
                    WHERE (
                        (state = 'QUEUED' AND (next_retry_at IS NULL OR next_retry_at <= now()))
                        OR (state = 'FAILED' AND attempts < max_attempts AND (next_retry_at IS NULL OR next_retry_at <= now()))
                        OR (state IN ('FETCHING', 'EXTRACTING') AND lease_until IS NOT NULL AND lease_until < now())
                    )
                    ORDER BY priority ASC, updated_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE tender_attachment_jobs j
                SET state = 'FETCHING',
                    worker_id = :wid,
                    lease_until = now() + make_interval(secs => :lease_s),
                    attempts = j.attempts + 1,
                    updated_at = now()
                FROM candidate
                WHERE j.portal_id = candidate.portal_id
                RETURNING j.portal_id, j.source_type, j.attachment_url, j.priority,
                          j.requested_by_portal_id, j.attempts, j.max_attempts, j.pdf_sha256
                """
            ),
            {"wid": worker_id[:64], "lease_s": int(lease_seconds)},
        )
    ).mappings().first()
    await session.commit()
    return dict(row) if row else None


async def _set_job_state(
    session: AsyncSession,
    portal_id: int,
    state: str,
    *,
    error: Optional[str] = None,
    pdf_sha256: Optional[str] = None,
    chunks_indexed: Optional[int] = None,
    retry_delay_seconds: Optional[int] = None,
    lease_seconds: Optional[int] = None,
) -> None:
    sets = ["state = :state", "updated_at = now()"]
    params: Dict[str, Any] = {"pid": int(portal_id), "state": state}
    if error is not None:
        sets.append("last_error = :err")
        params["err"] = str(error)[:240]
    if pdf_sha256 is not None:
        sets.append("pdf_sha256 = :sha")
        params["sha"] = str(pdf_sha256)[:64]
    if chunks_indexed is not None:
        sets.append("chunks_indexed = :ci")
        params["ci"] = int(chunks_indexed)
    if retry_delay_seconds is not None:
        sets.append("next_retry_at = now() + make_interval(secs => :rdelay)")
        params["rdelay"] = int(retry_delay_seconds)
    if lease_seconds is not None:
        sets.append("lease_until = now() + make_interval(secs => :lsec)")
        params["lsec"] = int(lease_seconds)
    else:
        sets.append("lease_until = NULL")
    await session.execute(
        sa_text(f"UPDATE tender_attachment_jobs SET {', '.join(sets)} WHERE portal_id = :pid"),
        params,
    )
    await session.commit()


async def process_one_attachment_job(
    session: AsyncSession,
    job: Dict[str, Any],
    *,
    downloader: Callable[[str], Awaitable[bytes]],
    extractor: Optional[Callable[[bytes, str], Any]] = None,
    indexer: Optional[Callable[[AsyncSession, int], Awaitable[int]]] = None,
    cache_dir: Path = ATTACHMENTS_DIR,
) -> Dict[str, Any]:
    """Execute one claimed job through the durable state machine with WAF circuit breaker & SHA dedupe."""
    pid = int(job["portal_id"])
    raw_url = str(job.get("attachment_url") or "").strip()

    # 1. Respect global WAF circuit breaker (0 HTTP calls when OPEN)
    cb_open, cb_reason = await is_waf_circuit_open()
    if cb_open:
        await _set_job_state(session, pid, STATE_WAF_PAUSED, error=cb_reason, retry_delay_seconds=300)
        return {"portal_id": pid, "state": STATE_WAF_PAUSED, "reason": cb_reason}

    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"tender_{pid}.zip"
    zip_bytes: Optional[bytes] = None

    if cache_file.exists() and cache_file.stat().st_size > 0:
        zip_bytes = cache_file.read_bytes()
    else:
        if not raw_url:
            await _set_job_state(session, pid, STATE_DEAD_LINK, error="missing_attachment_url")
            return {"portal_id": pid, "state": STATE_DEAD_LINK}
        url = normalize_portal_url(raw_url)
        try:
            raw_bytes = await downloader(url)
        except Exception as exc:
            msg = str(exc)
            low = msg.lower()
            if "404" in low or "410" in low or "not found" in low:
                await _set_job_state(session, pid, STATE_DEAD_LINK, error=msg)
                return {"portal_id": pid, "state": STATE_DEAD_LINK, "reason": "http_404"}
            if "403" in low or "429" in low or "captcha" in low or "waf" in low:
                await trip_waf_circuit(f"HTTP block on #{pid}: {msg[:120]}")
                await _set_job_state(session, pid, STATE_WAF_PAUSED, error=msg, retry_delay_seconds=600)
                return {"portal_id": pid, "state": STATE_WAF_PAUSED, "reason": "http_block"}
            attempts = int(job.get("attempts") or 1)
            max_att = int(job.get("max_attempts") or 3)
            delay = min(600, 30 * (2 ** max(0, attempts - 1)))
            next_state = STATE_DEAD_LINK if attempts >= max_att else STATE_FAILED
            await _set_job_state(session, pid, next_state, error=msg, retry_delay_seconds=delay)
            return {"portal_id": pid, "state": next_state, "error": msg[:120]}

        if is_waf_or_captcha_payload(raw_bytes):
            await trip_waf_circuit(f"WAF/CAPTCHA HTML detected on #{pid}")
            await _set_job_state(session, pid, STATE_WAF_PAUSED, error="waf_or_captcha_html", retry_delay_seconds=900)
            return {"portal_id": pid, "state": STATE_WAF_PAUSED, "reason": "captcha_html"}

        from src.scraper.attachment_worker import wrap_as_tender_zip

        zip_bytes = wrap_as_tender_zip(raw_bytes, fallback_stem=f"tender_{pid}")
        if not zip_bytes:
            await _set_job_state(session, pid, STATE_DEAD_LINK, error="invalid_payload_not_pdf_or_zip")
            return {"portal_id": pid, "state": STATE_DEAD_LINK, "reason": "invalid_payload"}
        cache_file.write_bytes(zip_bytes)

    pdf_sha = hashlib.sha256(zip_bytes).hexdigest()
    await _set_job_state(session, pid, STATE_DOWNLOADED, pdf_sha256=pdf_sha, lease_seconds=180)

    # 2. Content-hash dedupe check (skip re-OCR if identical sha256 already indexed)
    dup_indexed = (
        await session.execute(
            sa_text(
                """
                SELECT chunks_indexed FROM tender_attachment_jobs
                WHERE pdf_sha256 = :sha AND state = 'INDEXED_EMBEDDED' AND portal_id <> :pid
                LIMIT 1
                """
            ),
            {"sha": pdf_sha, "pid": pid},
        )
    ).scalar_one_or_none()
    if dup_indexed is not None and int(dup_indexed) > 0:
        await _set_job_state(session, pid, STATE_INDEXED, pdf_sha256=pdf_sha, chunks_indexed=int(dup_indexed), error="deduped_by_sha256")
        return {"portal_id": pid, "state": STATE_INDEXED, "chunks_indexed": int(dup_indexed), "deduped": True}

    # 3. Extract text (CPU lane)
    await _set_job_state(session, pid, STATE_EXTRACTING, pdf_sha256=pdf_sha, lease_seconds=240)
    try:
        if extractor is not None:
            await asyncio.to_thread(extractor, zip_bytes, cache_file.name)
        else:
            from src.scraper.attachment_worker import AttachmentWorker

            worker = AttachmentWorker()
            await asyncio.to_thread(worker.extract_from_zip_bytes, zip_bytes, archive_name=cache_file.name)
    except Exception as exc:
        await _set_job_state(session, pid, STATE_FAILED, error=f"extract:{type(exc).__name__}", retry_delay_seconds=120)
        return {"portal_id": pid, "state": STATE_FAILED, "reason": "extract_error"}

    # 4. Index + auto-embed into `dce_chunks`
    try:
        if indexer is not None:
            n_chunks = int(await indexer(session, pid))
        else:
            from src.engine.agent.dce_store import index_cached_tender_into_dce_chunks

            n_chunks = int(await index_cached_tender_into_dce_chunks(session, portal_id=pid, auto_commit=True))
    except Exception as exc:
        await _set_job_state(session, pid, STATE_FAILED, error=f"index:{type(exc).__name__}", retry_delay_seconds=120)
        return {"portal_id": pid, "state": STATE_FAILED, "reason": "index_error"}

    if n_chunks > 0:
        await _set_job_state(session, pid, STATE_INDEXED, pdf_sha256=pdf_sha, chunks_indexed=n_chunks, error="")
        return {"portal_id": pid, "state": STATE_INDEXED, "chunks_indexed": n_chunks}

    await _set_job_state(session, pid, STATE_NEEDS_VISION, pdf_sha256=pdf_sha, chunks_indexed=0, error="no_text_extracted")
    return {"portal_id": pid, "state": STATE_NEEDS_VISION, "chunks_indexed": 0}


async def get_linked_docs_progress(session: AsyncSession, root_portal_id: int) -> Dict[str, Any]:
    """Return honest per-linked-tender warming status for UI progress and LLM evidence labels."""
    cb_open, cb_reason = await is_waf_circuit_open()
    try:
        rows = (
            await session.execute(
                sa_text(
                    """
                    SELECT portal_id, state, source_type, priority, chunks_indexed,
                           attempts, last_error, updated_at
                    FROM tender_attachment_jobs
                    WHERE portal_id = :pid OR requested_by_portal_id = :pid
                    ORDER BY priority ASC, portal_id ASC
                    """
                ),
                {"pid": int(root_portal_id)},
            )
        ).mappings().all()
    except Exception:
        return {
            "total": 0, "ready": 0, "pending": 0, "dead_link": 0,
            "waf_paused": 0, "waf_circuit_open": cb_open, "waf_reason": cb_reason or None,
            "items": [],
        }

    items: List[Dict[str, Any]] = []
    ready = pending = dead = waf = 0
    for r in rows:
        st = str(r["state"])
        if st == STATE_INDEXED:
            ready += 1
            label = "read"
        elif st == STATE_DEAD_LINK:
            dead += 1
            label = "dead_link"
        elif st == STATE_WAF_PAUSED:
            waf += 1
            label = "waf_paused"
        elif st == STATE_NEEDS_VISION:
            dead += 1
            label = "needs_vision"
        else:
            pending += 1
            label = "pending"
        items.append({
            "portal_id": int(r["portal_id"]),
            "state": st,
            "evidence_label": label,
            "chunks_indexed": int(r["chunks_indexed"] or 0),
            "attempts": int(r["attempts"] or 0),
            "last_error": r["last_error"],
        })
    return {
        "total": len(items),
        "ready": ready,
        "pending": pending,
        "dead_link": dead,
        "waf_paused": waf,
        "waf_circuit_open": cb_open,
        "waf_reason": cb_reason or None,
        "items": items,
    }


async def run_warm_queue_loop(
    session_factory: Any,
    *,
    worker_id: str = "crawl-worker",
    max_jobs: int = 8,
    min_delay_s: float = 3.5,
    max_delay_s: float = 5.5,
    on_progress: Optional[Callable[[int, int, Dict[str, Any]], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """Drain up to `max_jobs` queued linked-doc jobs using ONE persistent `PortalHttpClient` session."""
    from src.scraper.client import PortalHttpClient

    cb_open, cb_reason = await is_waf_circuit_open()
    if cb_open:
        return {"processed": 0, "waf_circuit_open": True, "waf_reason": cb_reason, "results": []}

    client = PortalHttpClient()
    results: List[Dict[str, Any]] = []
    try:
        for i in range(max(1, int(max_jobs))):
            async with session_factory() as s:
                job = await claim_next_attachment_job(s, worker_id=worker_id)
                if not job:
                    break
                res = await process_one_attachment_job(
                    s, job, downloader=client.download_binary
                )
            results.append(res)
            if on_progress is not None:
                await on_progress(i + 1, max_jobs, res)
            if res.get("state") == STATE_WAF_PAUSED:
                break
            if i + 1 < max_jobs:
                await asyncio.sleep(random.uniform(min_delay_s, max_delay_s))
    finally:
        await client.close()

    return {"processed": len(results), "waf_circuit_open": (await is_waf_circuit_open())[0], "results": results}
