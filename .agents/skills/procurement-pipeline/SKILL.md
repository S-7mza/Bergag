---
name: procurement-pipeline
description: >-
  Run, test, or debug procurement spiders, batch ingestion, and the 4-stage scoring cascade.
---

# Procurement Ingestion & Scoring Runbook

> Architecture details: [`docs/modules/scraper-and-waf.md`](../../../docs/modules/scraper-and-waf.md) and [`docs/architecture/scoring-cascade.md`](../../../docs/architecture/scoring-cascade.md).

## 1. Verify Parsers (Offline Fixtures)

```powershell
pytest tests/test_parsers.py -v
```

Check: `line_items` (designation, quantity, unit) and `compound_natural_key` (`{slug}:{clean_ref}:{year}`).

## 2. Verify 4-Stage Scoring Cascade

```powershell
pytest tests/test_scoring_cascade.py -v
```

Check: CCTV tender scores $\ge 80\%$ (`GO`) on `cctv_security.yaml` and $0\%$ (`NO-GO`) on `software_data.yaml`; cancelled tenders and negative vetoes abort at Stage 1–2 with zero LLM tokens.

## 3. Trigger Manual Ingestion Batch (Local Server)

```powershell
Invoke-RestMethod -Uri "http://localhost:8000/api/batches/trigger" -Method POST -Body '{"pages": 1}' -ContentType "application/json"
```

Verify output in `data/batches_ledger.json` or `GET /api/batches`.
