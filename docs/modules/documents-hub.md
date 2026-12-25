# Company Documents Hub & Procurement Readiness Engine

> **Domain Rules:** [`docs/domain/ao-document-compliance.md`](../domain/ao-document-compliance.md)  
> **UI Route:** `/documents` (`src/api/templates/pages/documents_hub.html` + `src/api/static/js/documents_hub.js`)  
> **API Prefix:** `/api/documents` (`src/api/routes/documents_hub.py`)

---

## Components

| Layer | File | Responsibility |
| :--- | :--- | :--- |
| **ORM Models** | `src/models/documents_hub.py` | 13 tenant-isolated tables + shared `compliance_rules`; extends `DossierRequirement` |
| **Migration** | `alembic/versions/044_company_documents_hub.py` | DDL + PostgreSQL `FORCE ROW LEVEL SECURITY` policies |
| **Taxonomy & Rulebook** | `src/engine/compliance/taxonomy.py`, `src/engine/compliance/data/rules_morocco_v1.yaml` | 12 categories, 8 dynamic sector packs, separate AO/BDC/bidder-type rules |
| **Bootstrap & Sync** | `src/engine/compliance/bootstrap.py` | Seeds `compliance_rules`, syncs primary `CompanyEntity` from `company_profile.py`, creates dynamic folders |
| **Vault Storage** | `src/services/vault_storage.py` | Content-addressed per-tenant storage, MIME/size guards, private-key rejection (`.p12`, `.pfx`, `.key`, PEM private keys) |
| **Metadata Extractor** | `src/engine/compliance/doc_extractor.py` | Offline-first PDF/DOCX heuristic + optional Gemini Vision; never infers missing expiry dates |
| **Validity Engine** | `src/engine/compliance/validity_engine.py` | All 10 lifecycle rules, strict `< 365` day delivery-date checks, lead-time escalation, entity-change flags |
| **Readiness Service** | `src/engine/compliance/readiness_service.py` | Company-wide KPIs, 5 priority queues (`critical`/`urgent`/`upcoming`/`review_needed`/`pending`), expiry calendar |
| **AO/BDC Matcher** | `src/engine/compliance/tender_matcher.py` | 14-column compliance matrix, 13 statuses, legal-vs-RC conflict detection, V3 `evidence_overrides` bridge |
| **Acquisition Assistant** | `src/engine/compliance/acquisition_service.py` | Paths A–E, 8-status tracking, DOCX drafts (never fabricates official certificates) |
| **Audit Trail** | `src/engine/compliance/audit.py` | Append-only `DocAuditLog` |
| **Scheduled Reminders** | `src/workers/tasks.py` (`task_evaluate_document_readiness`) | Daily tenant readiness sweep + deduplicated in-app notifications |

## Integration Points

- **V3 Pipeline:** `src/engine/v3/pipeline.py` accepts `hub_compliance_matrix` and merges `v3_evidence_overrides` into `build_default_documentation_register()`.
- **Expanded Sector Triggers:** `src/engine/v3/legal_morocco.py` covers medical devices, BTP, PASSI/DGSSI, ONSSA/983-13, gardiennage, waste Law 28-00, transport Order 664-03, BET, and lab/SEMAC.
- **Preparation Studio:** `src/api/routes/preparation.py` attaches `compliance_matrix` to `GET /api/dossier/{portal_id}/preparer`.
- **Pre-Submission Audit:** `src/engine/agent/submission_audit.py` provides `compliance_matrix_to_audit_inputs()`.
- **Tender Detail Views:** `src/api/templates/partials/offer_doc_compliance_matrix.html` is embedded in `ao_detail.html`, `avis_detail.html`, and `dossier_prep.html`.
