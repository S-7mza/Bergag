# Agent Guide (`AGENTS.md`)

> Moroccan Public Procurement Intelligence (`marchespublics.gov.ma` / TGR): BDC (Decree 2-22-431 Art. 91, ≤ 500k MAD TTC/yr) & AO. Python 3.12, FastAPI, Async SQLAlchemy 2.0, PostgreSQL 16 (`pgvector`), Alembic, Pytest.

## AI Cost & Token Guardrails

1. **Search-then-slice:** Locate symbols with `rg -n` / `Select-String` first; read only the target `StartLine`–`EndLine` (< 150 lines). Never dump whole large files.
2. **Off-limits for reading:** Never ingest `docs/archive/`, `data/` JSON/HTML dumps, or raw `tests/fixtures/` unless debugging a specific fixture.
3. **Targeted tests:** Run `pytest tests/test_<module>.py -v` while iterating (67+ test files); run full `pytest` only for cross-cutting changes.
4. **Subagent model tiering:** Use `Model: "flash"` (or `"flash_lite"`) for `research` and simple subagents; reserve default/`"pro"` for complex edits or synthesis.

## Commands (run from `c:\Users\7mza\mp`)

- **Targeted test:** `pytest tests/test_parsers.py -v`
- **Dev server:** `uvicorn src.api.main:app --reload --port 8000`
- **DB migrate:** `alembic upgrade head` | **New migration:** `alembic revision --autogenerate -m "desc"`
- **Lint/syntax:** `ruff check .` or `python -m py_compile <file>`

## Architectural Invariants

1. **Async SQLAlchemy 2.0:** Always use `select()`, `scalar_one_or_none()`, `scalars().all()` with `async_session_factory()`. Never use legacy `session.query()`.
2. **Compound Natural Key:** `"{buyer_slug}:{clean_reference}:{publication_year}"` joins consultations and awards.
3. **WAF & Portal Politeness:** Reuse `PortalHttpClient` persistent cookies (`TS01c367b8`, `DCOOKIE`). Never bypass WAF/CAPTCHAs or hammer endpoints.
4. **Offline-First Tests:** Use `tests/fixtures/` HTML/ZIP snapshots; never hit live portals in unit tests.
5. **Dual Persistence:** Batch & pipeline state use PostgreSQL with JSON fallback in `data/` (`batches_ledger.json`, `pipeline_ledger.json`).

## Topic Docs (read only what your task needs; full map in [`docs/README.md`](./docs/README.md))

- System flow: [`docs/architecture/system-overview.md`](./docs/architecture/system-overview.md)
- 4-stage scoring: [`docs/architecture/scoring-cascade.md`](./docs/architecture/scoring-cascade.md)
- DB & ORM models: [`docs/architecture/data-models.md`](./docs/architecture/data-models.md)
- Scraper & WAF: [`docs/modules/scraper-and-waf.md`](./docs/modules/scraper-and-waf.md)
- BDC/AO DCE download: [`docs/modules/dce-download-flow.md`](./docs/modules/dce-download-flow.md)
- Attachment & OCR: [`docs/modules/attachment-worker.md`](./docs/modules/attachment-worker.md)
- FastAPI, RBAC & Radars: [`docs/modules/api-and-analytics.md`](./docs/modules/api-and-analytics.md)
- Procurement law: [`docs/domain/moroccan-procurement.md`](./docs/domain/moroccan-procurement.md)
- AO doc compliance: [`docs/domain/ao-document-compliance.md`](./docs/domain/ao-document-compliance.md)
- Testing & dev: [`docs/runbooks/testing-and-dev.md`](./docs/runbooks/testing-and-dev.md)
- Subdomain deploy: [`docs/runbooks/subdomain-deployment.md`](./docs/runbooks/subdomain-deployment.md)
