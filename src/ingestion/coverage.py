import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.tender import SourceCoverageLedger

logger = logging.getLogger(__name__)


async def record_source_coverage(
    session: AsyncSession,
    *,
    source_family: str,
    fiscal_year: Optional[int] = None,
    pages_fetched: int = 0,
    pages_failed: int = 0,
    records_collected: int = 0,
    coverage_status: Optional[str] = None,
    date_min: Optional[datetime] = None,
    date_max: Optional[datetime] = None,
    notes: Optional[str] = None,
) -> SourceCoverageLedger:
    """Upserts portal collection coverage for `(source_family, fiscal_year)` without failing ingestion."""
    yr = int(fiscal_year) if fiscal_year else datetime.now(timezone.utc).year
    now_utc = datetime.now(timezone.utc)
    eff_status = coverage_status or (
        "complete" if (pages_fetched > 0 and pages_failed == 0) else ("partial" if pages_fetched > 0 else "unknown")
    )

    stmt = select(SourceCoverageLedger).where(
        SourceCoverageLedger.source_family == source_family,
        SourceCoverageLedger.fiscal_year == yr,
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        row = SourceCoverageLedger(
            source_family=source_family,
            fiscal_year=yr,
            pages_fetched=max(0, int(pages_fetched)),
            pages_failed=max(0, int(pages_failed)),
            records_collected=max(0, int(records_collected)),
            date_min=date_min,
            date_max=date_max,
            last_success_at=now_utc if pages_fetched > 0 and pages_failed == 0 else None,
            coverage_status=eff_status,
            notes=notes,
        )
        session.add(row)
    else:
        row.pages_fetched = max(int(row.pages_fetched or 0), int(pages_fetched))
        row.pages_failed = int(pages_failed)
        row.records_collected = max(int(row.records_collected or 0), int(records_collected))
        if date_min and (row.date_min is None or date_min < row.date_min):
            row.date_min = date_min
        if date_max and (row.date_max is None or date_max > row.date_max):
            row.date_max = date_max
        if pages_fetched > 0 and pages_failed == 0:
            row.last_success_at = now_utc
        row.coverage_status = eff_status
        if notes:
            row.notes = notes
    await session.flush()
    return row
