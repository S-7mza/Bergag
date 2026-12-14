# Radar Data Trust Operational Runbook

> Operations, migration, backfill, cache invalidation, and quality check runbook for **Radar & Concurrence** (`/radar`, `/api/analytics/*`).

## 1. Schema Migration & Rollback (Task 3)

Additive provenance & amount status columns on `awards` (`raw_log_id`, `source_category`, `source_url`, `extraction_method`, `amount_status`, `verification_status`):

```bash
alembic upgrade head
```

Non-destructive rollback (drops only the nullable Task 3 columns & indexes):

```bash
alembic downgrade 020_enable_rls
```

> Historical rows created before migration `021_award_provenance` keep `NULL` provenance rather than fabricated metadata.

## 2. Sector & Winner Key Backfill

When updating YAML sector keywords or after bulk award imports, re-run:

```bash
python scripts/backfill_award_enrichment.py --dry-run
python scripts/backfill_award_enrichment.py
```

The backfill script automatically calls `invalidate_radar_caches()` upon completion so cached `/api/analytics/*` responses stay synchronized.

## 3. Scoped Cache Invalidation (Redis)

Radar analytics endpoints use versioned keys (`bergag:radar:*:v3:...`).
- **Automatic:** `AwardsIngestionService` pipeline (`total_ingested > 0`), `AoIngestionPipeline._invalidate_audit_cache()`, and `scripts/backfill_award_enrichment.py` invoke `src.core.redis_bus.invalidate_radar_caches()`.
- **Safety:** `invalidate_radar_caches()` scans and deletes **only** `bergag:radar:*` keys — it never flushes Redis globally (`FLUSHDB` / `FLUSHALL`) and leaves `bergag:job:*` / session keys untouched.

## 4. Data Quality & Trust Diagnostics

Inspect `/api/analytics/data-quality?source_type=bdc` (or `ao` / `all`) for:
- `trust_score`, `classified_pct`, `priced_pct`, `named_winner_pct`
- Structured `findings[]` (`DQ_MISSING_REQUIRED`, `DQ_NEGATIVE_AMOUNT`, `DQ_BDC_OVER_CAP`, `DQ_UNPUBLISHED_AMOUNTS`, `DQ_FUTURE_DATE`, `DQ_CLASSIFICATION_CONFLICT`, `DQ_POSSIBLE_DUPLICATE_REF`, `DQ_WINNER_VARIANTS`, `DQ_NOT_ENRICHED`, `DQ_STALE_CATALOG`)
- `top_unclassified_titles[]` to enrich sector YAML rules.

## 5. Verification Test Matrix

```bash
pytest tests/test_data_trust_helpers.py tests/test_data_trust_provenance.py tests/test_radar_e2e_reconciliation.py tests/test_radar_data_trust.py tests/test_radar_segmentation.py tests/test_radar_dossier.py tests/test_pages_architecture.py -v
```
