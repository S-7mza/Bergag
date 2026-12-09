---
name: radar-analytics
description: >-
  Query, test, or update Buyer Radar (Art. 91 cap), seasonality, and Competitor Radar.
---

# Market Radar Analytics Runbook

> Domain & metric definitions: [`docs/modules/api-and-analytics.md`](../../../docs/modules/api-and-analytics.md) and [`docs/domain/moroccan-procurement.md`](../../../docs/domain/moroccan-procurement.md).

## 1. Run Radar Tests

```powershell
pytest tests/test_analytics.py -v
```

Validates: 500k MAD TTC cap & $> 400\text{k}$ MAD warning (`src/engine/buyer_radar.py`), monthly seasonality, and competitor aggregation (`src/engine/competitor_radar.py`).

## 2. Query Local Endpoints

```powershell
Invoke-RestMethod -Uri "http://localhost:8000/api/analytics/buyer-radar?year=2026"
Invoke-RestMethod -Uri "http://localhost:8000/api/analytics/competitors?limit=10"
```
