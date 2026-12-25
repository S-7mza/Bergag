# Documentation Hub & Progressive Disclosure Index

> **Agent Instruction:** Read only the single document that directly matches your current task. Never read `docs/archive/` unless explicitly asked for historical context.

---

## 1. Quick Task Locator ("Where to Look")

| If your task is... | Read this document |
| :--- | :--- |
| **Understand overall system flow & components** | [`docs/architecture/system-overview.md`](./architecture/system-overview.md) |
| **Modify or debug the 4-stage scoring cascade** | [`docs/architecture/scoring-cascade.md`](./architecture/scoring-cascade.md) |
| **Inspect DB tables, models, or foreign keys** | [`docs/architecture/data-models.md`](./architecture/data-models.md) |
| **Update spiders or debug WAF cookie handling** | [`docs/modules/scraper-and-waf.md`](./modules/scraper-and-waf.md) |
| **Work on BDC/AO DCE download & Tampermonkey ingest** | [`docs/modules/dce-download-flow.md`](./modules/dce-download-flow.md) |
| **Work on PDF, DOCX, or Tesseract OCR extraction** | [`docs/modules/attachment-worker.md`](./modules/attachment-worker.md) |
| **Modify FastAPI endpoints, RBAC, or Radar logic** | [`docs/modules/api-and-analytics.md`](./modules/api-and-analytics.md) |
| **Diagnose or extend Radar & Concurrence (`/radar` dashboards, AO/BDC, segmentation)** | [`docs/modules/radar-and-concurrence.md`](./modules/radar-and-concurrence.md) |
| **Verify Radar Data Trust definitions & unresolved rules** | [`docs/radar/data-trust-dictionary.md`](./radar/data-trust-dictionary.md) |
| **Verify exact Radar KPI formulas & denominators** | [`docs/radar/kpi-contracts.md`](./radar/kpi-contracts.md) |
| **Operate Radar migrations, backfill & cache invalidation** | [`docs/radar/operational-runbook.md`](./radar/operational-runbook.md) |
| **Clarify Moroccan procurement laws (Decree 2-22-431)** | [`docs/domain/moroccan-procurement.md`](./domain/moroccan-procurement.md) |
| **Build or review AO document compliance, certificates & validity rules** | [`docs/domain/ao-document-compliance.md`](./domain/ao-document-compliance.md) |
| **Work on Company Documents Hub, Vault storage & readiness engine** | [`docs/modules/documents-hub.md`](./modules/documents-hub.md) |
| **Diagnose or fix Annexe A pricing simulation, margins & BDC heuristics** | [`docs/modules/pricing-simulation.md`](./modules/pricing-simulation.md) |
| **Run tests, create migrations, or debug locally** | [`docs/runbooks/testing-and-dev.md`](./runbooks/testing-and-dev.md) |
| **Deploy or configure subdomain / reverse proxy** | [`docs/runbooks/subdomain-deployment.md`](./runbooks/subdomain-deployment.md) |

---

## 2. Repository Directory Layout

```
mp/
├── AGENTS.md                  # Always-loaded root agent rules & cost guardrails
├── pytest.ini                 # Pytest config (pythonpath = .)
├── docs/                      # Modular documentation
│   ├── architecture/          # system-overview, scoring-cascade, data-models
│   ├── modules/               # scraper-and-waf, dce-download-flow, attachment-worker, api-and-analytics
│   ├── domain/                # moroccan-procurement
│   ├── runbooks/              # testing-and-dev, subdomain-deployment
│   └── archive/               # Historical monolithic docs (DO NOT ingest)
├── .agents/skills/            # Operational skills (bergag-batch-analyst, procurement-pipeline, radar-analytics)
├── src/
│   ├── alerts/                # Email (Gmail SMTP) & Webhook dispatchers
│   ├── api/                   # FastAPI app, auth/RBAC, routes/
│   ├── config/                # Pydantic BaseSettings (settings.py)
│   ├── core/                  # Redis bus
│   ├── database/ & db/        # Async SQLAlchemy engine, session factory, repositories
│   ├── engine/                # Cascade scoring, Buyer/Competitor Radar, AI agents, pipeline
│   ├── ingestion/             # Modular ingestion: ao/, awards/, batches/, bdc/, offline/
│   ├── models/                # SQLAlchemy ORM models
│   ├── profiles/              # Loader, schema, 13 industry YAML configs in configs/
│   ├── scheduler/             # APScheduler periodic jobs
│   ├── scraper/               # PortalHttpClient, spiders, parser, attachment_worker
│   ├── services/              # Alert & domain services
│   └── workers/               # ARQ background workers
└── tests/                     # 67+ Pytest files + offline HTML/ZIP fixtures in tests/fixtures/
```

---

## 3. Legacy Archive

Historical design notes (`ARCHITECTURE.md`, `IMPLEMENTATION_PLAN.md`, `prompt.md`, `Phase 0 Site Recon Report (BDC section).md`) are archived in [`docs/archive/`](./archive/README.md). **Do not** ingest them during normal development.
