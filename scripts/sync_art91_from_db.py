"""Fast DB + YAML Art. 91 sync (no portal re-ingestion required).

Populates from existing PostgreSQL `awards`/`tenders` and existing YAML configs:
1. `source_coverage_ledger` per fiscal year from existing `awards` rows.
2. `Award.tax_basis`, `Award.record_lifecycle_status`, `Award.amount_status`,
   and Art. 91 mapping fields using `src/profiles/art91_mappings.yaml` + `src/profiles/configs/*.yaml`.

Usage:
    python scripts/sync_art91_from_db.py --dry-run
    python scripts/sync_art91_from_db.py
"""
import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import extract, func, or_, select, update  # noqa: E402

from src.database.session import async_session_factory  # noqa: E402
from src.engine.art91_mapping import load_art91_mappings, resolve_art91_dimensions  # noqa: E402
from src.ingestion.coverage import record_source_coverage  # noqa: E402
from src.models.tender import Award, Tender  # noqa: E402

BATCH = 1000


async def main(dry_run: bool = False) -> None:
    mappings = load_art91_mappings()
    async with async_session_factory() as session:
        # 1) Seed source_coverage_ledger directly from existing BDC & AO awards in DB
        is_ao_expr = or_(
            Tender.source_type == "ao",
            func.coalesce(Award.compound_ref_key, "").like("AO:%"),
            func.coalesce(Award.tender_id, 0) >= 10_000_000_000,
        )
        cov_stmt = (
            select(
                extract("year", Award.published_at).label("yr"),
                func.count(Award.id).label("cnt"),
                func.count(func.distinct(extract("month", Award.published_at))).label("months_cnt"),
                func.min(Award.published_at).label("dmin"),
                func.max(Award.published_at).label("dmax"),
            )
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(Award.published_at.isnot(None))
            .where(~is_ao_expr)
            .group_by(extract("year", Award.published_at))
        )
        cov_rows = (await session.execute(cov_stmt)).all()
        print(f"Found {len(cov_rows)} BDC fiscal year(s) in DB.")
        if not dry_run:
            for cr in cov_rows:
                yr = int(cr.yr)
                cnt = int(cr.cnt or 0)
                months_cnt = int(cr.months_cnt or 0)
                status = "complete" if (cnt > 0 and months_cnt >= 1) else "partial"
                await record_source_coverage(
                    session,
                    source_family="bdc_results",
                    fiscal_year=yr,
                    pages_fetched=max(1, cnt // 20),
                    pages_failed=0,
                    records_collected=cnt,
                    coverage_status=status,
                    date_min=cr.dmin,
                    date_max=cr.dmax,
                    notes="Synced directly from existing PostgreSQL awards table.",
                )
            await session.commit()

        # 2) Backfill tax_basis, record_lifecycle_status, amount_status, and Art. 91 mappings
        total_stmt = select(func.count(Award.id)).where(
            or_(
                Award.tax_basis.is_(None),
                Award.record_lifecycle_status.is_(None),
                Award.art91_mapping_version.is_(None),
            )
        )
        total = int((await session.execute(total_stmt)).scalar() or 0)
        print(f"Awards needing DB+YAML Art. 91 sync: {total}")
        if dry_run or total == 0:
            return

        processed = 0
        last_id = None
        while True:
            stmt = (
                select(
                    Award.id,
                    Award.tender_id,
                    Award.compound_ref_key,
                    Award.buyer_name_raw,
                    Award.title_raw,
                    Award.amount_ttc,
                    Award.status,
                    Award.published_at,
                    Award.amount_status,
                    Award.tax_basis,
                    Award.record_lifecycle_status,
                    Tender.source_type,
                    Tender.main_category,
                )
                .outerjoin(Tender, Award.tender_id == Tender.portal_id)
                .where(
                    or_(
                        Award.tax_basis.is_(None),
                        Award.record_lifecycle_status.is_(None),
                        Award.art91_mapping_version.is_(None),
                    )
                )
                .order_by(Award.id)
                .limit(BATCH)
            )
            if last_id is not None:
                stmt = stmt.where(Award.id > last_id)
            rows = (await session.execute(stmt)).all()
            if not rows:
                break

            for row in rows:
                is_ao = (
                    (row.source_type or "").lower() == "ao"
                    or str(row.compound_ref_key or "").startswith("AO:")
                    or (isinstance(row.tender_id, int) and row.tender_id >= 10_000_000_000)
                )
                amt = float(row.amount_ttc or 0.0)
                tax_b = row.tax_basis or ("ttc" if (not is_ao and amt > 0) else "unknown")
                lc = row.record_lifecycle_status or (
                    "cancelled" if "annul" in str(row.status or "").lower() else "active"
                )
                amt_st = row.amount_status or ("published" if amt > 0 else "unpublished")
                dims = resolve_art91_dimensions(
                    published_at=row.published_at,
                    buyer_name_raw=row.buyer_name_raw,
                    # Macro-category (Fournitures/Services/Travaux) alone is NOT an Annexe 4 legal nature
                    nature_raw=None,
                    category_raw=None,
                    explicit_authority_map=mappings["authority_scopes"],
                    explicit_nature_map=mappings["legal_natures"],
                    mapping_version=mappings["version"],
                )
                conf = max(
                    float(dims["authority"]["confidence"]),
                    float(dims["legal_nature"]["confidence"]),
                ) if (dims["authority_scope_key"] != "unresolved" or dims["legal_nature_code"] != "unresolved") else 0.0

                await session.execute(
                    update(Award)
                    .where(Award.id == row.id)
                    .values(
                        tax_basis=tax_b,
                        record_lifecycle_status=lc,
                        amount_status=amt_st,
                        authority_scope_key=dims["authority_scope_key"],
                        legal_nature_code=dims["legal_nature_code"],
                        art91_mapping_version=dims["mapping_version"],
                        art91_mapping_confidence=conf,
                    )
                )
            await session.commit()
            processed += len(rows)
            last_id = rows[-1].id
            print(f"  {processed}/{total}")

    try:
        from src.core.redis_bus import invalidate_radar_caches
        cleared = await invalidate_radar_caches()
        print(f"Invalidated {cleared} Radar cache key(s).")
    except Exception:
        pass
    print("Art. 91 DB+YAML sync complete.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="only inspect counts without writing")
    args = ap.parse_args()
    asyncio.run(main(args.dry_run))
