import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.redis_bus import release_ingestion_lock
from src.models.batch import IngestionBatch, IngestionRetryItem, IngestionWatermark
from src.models.tender import Tender, TenderChangeLog

logger = logging.getLogger(__name__)

BACKOFF_MINUTES = (2, 10, 30, 120, 360)


class IngestionCoordinator:
    """
    Zero-Loss PostgreSQL + Redis coordinator:
    - Persists every missed/failed portal_id into `ingestion_retry_queue` with exponential backoff & dead-lettering.
    - Tracks persistent daemon watermarks (`ingestion_watermarks`) across restarts/deployments.
    - Recovers orphaned `in_progress` batches automatically (`recover_stale_batches`).
    """

    @staticmethod
    async def enqueue_retry_items(
        session: AsyncSession,
        portal_ids: List[int],
        *,
        source_type: str = "bdc",
        reason: str = "audit_missing",
        last_error: Optional[str] = None,
    ) -> int:
        now = datetime.now(timezone.utc)
        added = 0
        clean_ids = sorted({int(pid) for pid in portal_ids if pid})
        if not clean_ids:
            return 0

        existing_res = await session.execute(
            select(IngestionRetryItem).where(
                IngestionRetryItem.source_type == source_type,
                IngestionRetryItem.unit_type == "item",
                IngestionRetryItem.unit_key.in_([str(pid) for pid in clean_ids]),
            )
        )
        existing_map = {str(row.unit_key): row for row in existing_res.scalars().all()}

        for pid in clean_ids:
            ukey = str(pid)
            row = existing_map.get(ukey)
            if row is None:
                session.add(
                    IngestionRetryItem(
                        source_type=source_type,
                        unit_type="item",
                        unit_key=ukey,
                        portal_id=pid,
                        reason=reason,
                        status="pending",
                        retry_count=0,
                        max_retries=5,
                        next_retry_at=now,
                        last_error=last_error,
                    )
                )
                added += 1
            elif row.status != "pending":
                row.status = "pending"
                row.reason = reason
                row.next_retry_at = now
                if last_error:
                    row.last_error = last_error
                added += 1

        await session.flush()
        return added

    @staticmethod
    async def enqueue_retry_unit(
        session: AsyncSession,
        *,
        source_type: str,
        unit_type: str,
        unit_key: str,
        params: Optional[Dict[str, Any]] = None,
        reason: str = "page_failed",
        last_error: Optional[str] = None,
    ) -> int:
        """Persists a failed listing page or search partition into ingestion_retry_queue (G1)."""
        now = datetime.now(timezone.utc)
        row = (
            await session.execute(
                select(IngestionRetryItem).where(
                    IngestionRetryItem.source_type == source_type,
                    IngestionRetryItem.unit_type == unit_type,
                    IngestionRetryItem.unit_key == str(unit_key),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            session.add(
                IngestionRetryItem(
                    source_type=source_type,
                    unit_type=unit_type,
                    unit_key=str(unit_key),
                    portal_id=None,
                    params=params,
                    reason=reason,
                    status="pending",
                    retry_count=0,
                    max_retries=5,
                    next_retry_at=now,
                    last_error=(last_error or "")[:500] or None,
                )
            )
            await session.flush()
            return 1
        row.params = params or row.params
        if row.status != "pending":
            row.status = "pending"
            row.reason = reason
            row.next_retry_at = now
            if last_error:
                row.last_error = last_error[:500]
            await session.flush()
            return 1
        return 0

    @staticmethod
    async def mark_retry_result(
        session: AsyncSession,
        *,
        source_type: str = "bdc",
        portal_id: Optional[int] = None,
        unit_type: str = "item",
        unit_key: Optional[str] = None,
        success: bool,
        error: Optional[str] = None,
    ) -> Optional[str]:
        now = datetime.now(timezone.utc)
        resolved_key = str(unit_key if unit_key is not None else portal_id)
        row = (
            await session.execute(
                select(IngestionRetryItem).where(
                    IngestionRetryItem.source_type == source_type,
                    IngestionRetryItem.unit_type == unit_type,
                    IngestionRetryItem.unit_key == resolved_key,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            if success:
                return None
            row = IngestionRetryItem(
                source_type=source_type,
                unit_type=unit_type,
                unit_key=resolved_key,
                portal_id=int(portal_id) if portal_id is not None else None,
                reason="crawl_error",
                status="pending",
                retry_count=0,
                max_retries=5,
            )
            session.add(row)

        if success:
            row.status = "resolved"
            row.last_error = None
            row.updated_at = now
            await session.flush()
            return "resolved"

        row.retry_count = int(row.retry_count or 0) + 1
        row.last_error = (error or "unknown error")[:500]
        row.updated_at = now
        if row.retry_count >= int(row.max_retries or 5):
            row.status = "dead_letter"
        else:
            delay_min = BACKOFF_MINUTES[min(row.retry_count - 1, len(BACKOFF_MINUTES) - 1)]
            row.status = "pending"
            row.next_retry_at = now + timedelta(minutes=delay_min)
        await session.flush()
        return row.status

    @staticmethod
    async def get_due_retry_ids(
        session: AsyncSession,
        *,
        source_type: str = "bdc",
        limit: int = 50,
    ) -> List[int]:
        now = datetime.now(timezone.utc)
        stmt = (
            select(IngestionRetryItem.portal_id)
            .where(
                IngestionRetryItem.source_type == source_type,
                IngestionRetryItem.unit_type == "item",
                IngestionRetryItem.portal_id.isnot(None),
                IngestionRetryItem.status == "pending",
                IngestionRetryItem.next_retry_at <= now,
            )
            .order_by(IngestionRetryItem.next_retry_at.asc(), IngestionRetryItem.portal_id.desc())
            .limit(limit)
        )
        return [int(pid) for pid in (await session.execute(stmt)).scalars().all() if pid is not None]

    @staticmethod
    async def get_due_retry_units(
        session: AsyncSession,
        *,
        source_type: str = "bdc",
        unit_types: tuple[str, ...] = ("page", "partition"),
        limit: int = 20,
    ) -> List[IngestionRetryItem]:
        now = datetime.now(timezone.utc)
        stmt = (
            select(IngestionRetryItem)
            .where(
                IngestionRetryItem.source_type == source_type,
                IngestionRetryItem.unit_type.in_(list(unit_types)),
                IngestionRetryItem.status == "pending",
                IngestionRetryItem.next_retry_at <= now,
            )
            .order_by(IngestionRetryItem.next_retry_at.asc(), IngestionRetryItem.id.asc())
            .limit(limit)
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def get_retry_queue_summary(session: AsyncSession, limit: int = 40) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        counts_stmt = select(IngestionRetryItem.status, func.count(IngestionRetryItem.id)).group_by(IngestionRetryItem.status)
        counts = {"pending": 0, "in_progress": 0, "resolved": 0, "dead_letter": 0}
        for st, cnt in (await session.execute(counts_stmt)).all():
            counts[str(st)] = int(cnt or 0)

        due_now = (
            await session.execute(
                select(func.count(IngestionRetryItem.id)).where(
                    IngestionRetryItem.status == "pending",
                    IngestionRetryItem.next_retry_at <= now,
                )
            )
        ).scalar() or 0

        items_stmt = (
            select(IngestionRetryItem)
            .where(IngestionRetryItem.status.in_(["pending", "in_progress", "dead_letter"]))
            .order_by(desc(IngestionRetryItem.updated_at))
            .limit(limit)
        )
        items = [
            {
                "id": it.id,
                "source_type": it.source_type,
                "unit_type": it.unit_type,
                "unit_key": it.unit_key,
                "portal_id": it.portal_id,
                "reason": it.reason,
                "status": it.status,
                "retry_count": it.retry_count,
                "max_retries": it.max_retries,
                "next_retry_at": it.next_retry_at.isoformat() if it.next_retry_at else None,
                "last_error": it.last_error,
                "updated_at": it.updated_at.isoformat() if it.updated_at else None,
            }
            for it in (await session.execute(items_stmt)).scalars().all()
        ]
        return {
            "pending_count": counts["pending"],
            "in_progress_count": counts["in_progress"],
            "dead_letter_count": counts["dead_letter"],
            "resolved_count": counts["resolved"],
            "due_now_count": int(due_now),
            "items": items,
        }

    @staticmethod
    async def recover_stale_batches(session: AsyncSession, stale_minutes: int = 30) -> Dict[str, int]:
        """Auto-heals batches left stuck in `in_progress` after a worker crash or deploy."""
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)
        stale_res = await session.execute(
            update(IngestionBatch)
            .where(
                IngestionBatch.status == "in_progress",
                IngestionBatch.started_at < cutoff,
            )
            .values(
                status="interrupted",
                completed_at=datetime.now(timezone.utc),
                current_phase="interrupted",
                current_step="Récupéré automatiquement par Watchdog (>30m sans heartbeat)",
            )
        )
        retry_res = await session.execute(
            update(IngestionRetryItem)
            .where(
                IngestionRetryItem.status == "in_progress",
                IngestionRetryItem.updated_at < cutoff,
            )
            .values(status="pending", next_retry_at=datetime.now(timezone.utc))
        )
        batches_recovered = int(stale_res.rowcount or 0)
        retries_reset = int(retry_res.rowcount or 0)
        if batches_recovered > 0:
            for dom in ("bdc", "bdc:active", "ao", "ao:active", "awards", "awards:bdc", "awards:ao", "dce:playwright"):
                await release_ingestion_lock(dom)
        return {"batches_recovered": batches_recovered, "retries_reset": retries_reset}

    @staticmethod
    def evaluate_completeness_gate(
        *,
        portal_total: int,
        unique_discovered: int,
        pages_requested: int,
        pages_succeeded: int,
        failed_items_queued: int = 0,
        failed_pages_queued: int = 0,
        is_full_scan: bool = True,
        min_coverage_ratio: float = 0.98,
    ) -> Dict[str, Any]:
        """Run-level completeness gate (G3): blocks watermark advancement on drift or page loss."""
        ratio = 1.0
        if is_full_scan and portal_total > 0:
            ratio = min(1.0, round(unique_discovered / max(1, portal_total), 4))
        elif pages_requested > 0:
            ratio = min(1.0, round(pages_succeeded / max(1, pages_requested), 4))

        pages_ok = (pages_requested <= 0) or (pages_succeeded >= pages_requested and failed_pages_queued == 0)
        coverage_ok = (not is_full_scan) or (portal_total <= 0) or (ratio >= min_coverage_ratio)
        passed = bool(pages_ok and coverage_ok)

        if not passed:
            status = "incomplete"
        elif failed_items_queued > 0 or failed_pages_queued > 0:
            status = "completed_with_retries"
        else:
            status = "completed"

        return {
            "status": status,
            "passed": passed,
            "completeness_ratio": ratio,
            "pages_requested": pages_requested,
            "pages_succeeded": pages_succeeded,
            "portal_total": portal_total,
            "unique_discovered": unique_discovered,
            "failed_items_queued": failed_items_queued,
            "failed_pages_queued": failed_pages_queued,
        }

    @staticmethod
    async def apply_e7_lifecycle_transitions(session: AsyncSession, grace_hours: float = 1.0) -> Dict[str, int]:
        """
        Strict E7 lifecycle hygiene:
        - Never touches terminal 'awarded', 'cancelled', or 'withdrawn' rows.
        - Transitions 'active' -> 'closed' only after deadline_at + grace_hours.
        - Reopens 'closed' -> 'active' if an amendment pushed deadline_at back into the future.
        """
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=grace_hours)
        res_close = await session.execute(
            update(Tender)
            .where(
                Tender.status == "active",
                Tender.deadline_at < cutoff,
            )
            .values(status="closed")
        )
        res_reopen = await session.execute(
            update(Tender)
            .where(
                Tender.status == "closed",
                Tender.deadline_at > now,
            )
            .values(status="active")
        )
        return {
            "closed_count": int(res_close.rowcount or 0),
            "reopened_count": int(res_reopen.rowcount or 0),
        }

    @staticmethod
    async def record_tender_changes(
        session: AsyncSession,
        *,
        portal_id: int,
        batch_id: Optional[str],
        changes: Dict[str, tuple[Any, Any]],
    ) -> int:
        """Writes immutable field diffs to tender_change_log (G7)."""
        written = 0
        for field_name, (old_val, new_val) in changes.items():
            old_s = None if old_val is None else str(old_val)[:2000]
            new_s = None if new_val is None else str(new_val)[:2000]
            if old_s == new_s:
                continue
            session.add(
                TenderChangeLog(
                    portal_id=int(portal_id),
                    batch_id=batch_id,
                    field_name=str(field_name)[:64],
                    old_value=old_s,
                    new_value=new_s,
                )
            )
            written += 1
        if written:
            await session.flush()
        return written

    @staticmethod
    async def get_watermark(session: AsyncSession, job_key: str) -> Optional[IngestionWatermark]:
        return (
            await session.execute(select(IngestionWatermark).where(IngestionWatermark.job_key == job_key))
        ).scalar_one_or_none()

    @staticmethod
    async def set_watermark(
        session: AsyncSession,
        job_key: str,
        *,
        last_run_date: Optional[str],
        last_status: str,
        last_batch_id: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        wm = await IngestionCoordinator.get_watermark(session, job_key)
        if wm is None:
            wm = IngestionWatermark(
                job_key=job_key,
                last_run_date=last_run_date,
                last_status=last_status,
                last_batch_id=last_batch_id,
                extra=extra,
                updated_at=now,
            )
            session.add(wm)
        else:
            wm.last_run_date = last_run_date
            wm.last_status = last_status
            wm.last_batch_id = last_batch_id
            wm.extra = extra
            wm.updated_at = now
        await session.flush()
