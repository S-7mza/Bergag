# Bergag AO Analysis — Consolidated Blueprint v3 (Repository-Aligned)

> **Date:** 2026-12-28  
> **Status:** Single engineering implementation reference (supersedes the generic roadmap in [ao_dce_ai_audit_2026-12-28.md](./ao_dce_ai_audit_2026-12-28.md) and trims the non-repo-aware v2 blueprint to match `c:\Users\7mza\mp`).  
> **Goal:** Upgrade the **existing** Bergag AO pipeline (`v3` + `Moustachar` + `compliance/` + `pricing_math.py`) into a **source-grounded, deterministically guarded decision system** — **zero blind rewrite**.  
> **Action Tags:** `REUSE` (verified wiring) · `EXTEND` (add capability to existing file) · `FIX` (repair proven bug) · `CREATE` (new minimal module/table/test) · `REMOVE` (delete unsafe fallback/drift).

---

## 0. Non-Negotiable Architecture Rules

1. **Reuse means verified integration:** Never assume a module is safe just because it exists; verify every caller across `v2`, `v3`, and `Moustachar`.
2. **Three distinct pricing concepts (never conflate):**
   - `buyer_pricing_schedule`: Contracting authority's BPDE/BPU/DQE (may be absent on global fixed-price services).
   - `internal_cost_lines`: Actual bidder delivery costs (labour, OEM licences, subcontracting, hosting, logistics, guarantees, etc.).
   - `pricing_applicability`: Whether a financial offer is requested at this procurement stage (`APPLICABLE` | `NOT_APPLICABLE` — e.g., AMI stage | `UNKNOWN`).
   - **Rule:** *No substantiated internal cost basis ⇒ no recommended price (`price_status = "NOT_READY"`).* An absent BPDE is a separate source-completeness finding.
3. **Buyer estimate is a control, never a cost:** Never populate `pu_ht_max`, `internal_cost_ht`, or any selling price from `estimation_mad` (no `÷1.20` workaround).
4. **Two independent status axes (do NOT mix legacy provenance with lifecycle):**
   - `publication_status`: `DRAFT` | `REVIEW_REQUIRED` | `READY_FOR_HUMAN_APPROVAL` | `APPROVED` | `SUPERSEDED`
   - `verification_status`: `LEGACY_UNVERIFIED` | `CURRENT` | `REVALIDATED`
   - Passing technical gates makes an analysis **eligible for human approval**, never auto-approved.
5. **Three independent decision tracks:**
   - **Opportunity decision:** `GO` | `GO_WITH_CONDITIONS` | `NO_GO` | `INSUFFICIENT_INFORMATION` | `NOT_APPLICABLE`
   - **Company fit / eligibility:** `ELIGIBLE_ON_KNOWN_EVIDENCE` | `ELIGIBLE_WITH_GAPS` | `NOT_ELIGIBLE_ON_EVIDENCE` | `UNKNOWN_COMPANY_PROFILE` *(missing company profile NEVER auto-produces `NO_GO`!)*
   - **Price readiness:** `NOT_APPLICABLE` | `NOT_READY` | `READY_FOR_REVIEW` | `APPROVED_FOR_SUBMISSION` | `BLOCKED_BY_RULE`
6. **Evidence truth states:** `FOUND_EXPLICIT` | `DERIVED_FROM_RULE` | `MANUALLY_VERIFIED` | `NOT_FOUND_AFTER_COMPLETE_READ` | `NOT_READ` | `CONFLICT` | `NOT_APPLICABLE` | `INFERRED_UNVERIFIED`. Model-authored `files_read` and `invariants_ok` have **zero authority**.
7. **One canonical snapshot + rule applicability resolver:** Zero numbers authored in prose (`decision.reasons`). Legal rules resolve via `resolve_procurement_rule(...)` returning *which rules apply, which do not, and why* — no ad-hoc `if category == "STUDIES": skip_art44()` hacks.
8. **Rollout UX invariant:** Failed gates block **validated recommendations & prices**, **never** a blank screen — users keep seeing extracted facts, unread files, and exact next actions.
9. **No composite `/100` release scores:** Use `G1–G10` gates + `S0/S1/S2` severity. Any unflagged `S0` error blocks validated release.
10. **DCE is untrusted data:** Wrap every DCE span via `wrap_untrusted_dce` in **all** extraction passes, challenge calls, and agent turns.

---

## 1. Repository Audit Matrix — Verified Existing Engineering

Every row below was inspected directly in `c:\Users\7mza\mp` on `2026-12-28`.

| Module / Asset | Verified Role & Key Symbols | Current Callers (Verified) | Verified Gaps / Bugs | Action |
|---|---|---|---|---|
| `src/engine/pricing_math.py` | Exact `Decimal` math: `to_dec`, `q2`, `normalize_margin_basis`, `compute_sell_from_cost`, `ht_to_ttc`, `ttc_to_ht`, `cost_service`, `cost_product`, `adjust_amount`, `reverse_from_budget_ttc` | `cost_estimator.py:592`, `pricing_voice.py:128`, `agent/tools.py:4425-4438` | **Not used directly** by `v3/pricing_limits.py`, `v3/reconcile.py`, or `v3/payment_calendar.py` (which still use `float` / `round()`) | `REUSE` across all v3 financial paths |
| `src/engine/v3/pricing_limits.py` | `compute_pricing_limits` (L608), `compute_bpde_cost_rollup` (L541), `sync_commercial_analysis_from_bpde` (L48), `sync_grounded_cost_from_bpde` (L204) | `v3/pipeline.py`, `ai_auto.py` | **L636-669:** handles `Travaux (-20%)` vs `Fournitures/Services (-25%)`, **missing `STUDIES`/donor/AMI**; **L691:** reads `estimation_mad` from `ao_detail` only; **L730-732:** turns `"tous les six mois"` → `payment_days = 180.0` (cadence ≠ delay bug!); **L734:** collapses 3-yr warranty globally; **L738:** penalty regex ignores `1‰`; **L750-753:** silent `else "mieux_disante"`; **L757:** regex misses `"à prix ferme."` | `FIX` + `EXTEND` (wire `resolve_procurement_rule` + `Decimal`) |
| `src/engine/v3/economics.py` | `compute_v3_economics_and_decision` (L8) | `v3/pipeline.py:131` | Builds price from Stage 2 guesses / buyer estimate; no `pricing_applicability` or `internal_cost_lines` precondition; no Art. 44 corridor block; false `MEDIUM` confidence when DCE unread; `3%` physical transport applied to IT services | `FIX` + `EXTEND` |
| `src/engine/v3/reconcile.py` | `reconcile_v3_report` (L102), `validate_report_invariants` (L322), `detect_db_sync_suggestions` (L423), `compute_stale_sections` (L482) | `v3/pipeline.py:463`, `ai_auto.py:1863,2452,2683,2884,3019` | **L291-307:** leaves stale numeric prose in `decision.reasons` when `in_corridor == False`; `validate_report_invariants` checks dict numbers only (misses prose, Art. 44, `files_read`, condition count, `ao_brief.decision` sync) | `FIX` + `EXTEND` into G5 gate |
| `src/engine/v3/payment_calendar.py` | `build_project_timeline` (L61); tags `PDF_VERBATIM` / `REGLE_LEGALE` / `HYPOTHESE`; parses offer validity (L89-98) | `v3/pricing_limits.py:997` | Align retention release to **per-item warranty / réception définitive**; separate billing cadence vs payment delay; add `Avance` (`Décret 2-14-272`) & Moroccan holiday calendar; clean OCR regex artifact (`01118155` at L90) | `EXTEND` |
| `src/engine/v3/pipeline.py` | `run_v3_analysis_pipeline` (L224), `build_v3_from_stage_outputs` (L88), `_call_gemini_stage` (L29) | `ai_auto.py:918,2053` | **L51-56:** passes `temperature`, no `response_schema`, no `thinking_config`, no request-span log; **L250:** `max(32000, cfg_in)` blind truncation; no `wrap_untrusted_dce`; trusts model `coverage.files_read`; drops extracted `execution_days` when mapping to `opportunity.contract_duration` | `EXTEND` to 3-pass + spans + `FIX` mapping |
| `src/engine/v3/schema.py` & `prompts.py` | `BergagReportV3`, `DocumentItemV3`, `RiskItemV3`; `build_stage1_audit_system_prompt`, `build_stage2_pricing_system_prompt` | `v3/pipeline.py` | Missing `site_visit`/`legal_anomaly`/`lock_in`/`art44_elimination` blocker types; missing `evaluation_grid`, `required_profiles`, `tech_lock_ins`, `verification_status`, `publication_status`, `decision_tracks`, `evidence` quote anchors | `EXTEND` |
| `src/engine/agent/sanitizer.py` | `normalize_for_screening` (L32), `sanitize_untrusted_text` (L39), `wrap_untrusted_dce` (L52) | `dce_indexer.py:236`, `dce_store.py:447`, `agent/tools.py:1115,1398` | **Never called** in `v3/pipeline.py` or `ai_runner.py` | `REUSE` in all 3 LLM passes + challenge call |
| `src/engine/agent/dce_store.py` | `index_cached_tender_into_dce_chunks` (L196, `max_chunks=250`), `get_indexed_dce_chunks` (L250, disk fallback `24` at L271) | `ai_auto.py:1030,3302`, scripts | Legacy prod rows (`10000978150`, `10001068769`, `10001060294`) still hold old **8-chunk** snapshot; L271 disk fallback truncates at `24` chunks; `page=1` collapse when `--- Page N ---` missing | `EXTEND` + re-index backfill |
| `src/scraper/attachment_worker.py` | `extract_from_zip_bytes` (L412), `_process_member` (L347), `extract_single_bytes` (L250), `_extract_pdf` (L557), `_extract_docx` (L693), `_extract_doc` (L737) | Attachment worker, API, scripts | **L400-403:** silently drops unsupported files (`logger.debug(...)`); **zero `.xlsx`/`.xls` parser** even though `openpyxl>=3.1.2` is **already in `requirements.txt`** (`xlrd` is not); needs manifest record for every ZIP member incl. `UNSUPPORTED`/`CORRUPT`/`ENCRYPTED`/`OCR_REQUIRED` | `EXTEND` + `FIX` |
| `src/engine/agent/analysis_bridge.py` | `classify_offer_scope` (L56), `build_analysis_opening_brief` (L108) | Moustachar preload / thread init | Injects stored verdict without checking `verification_status`, `publication_status`, `gate_results`, or unread ZIP files → parrots false `NO_GO` (`10001068769`); `classify_offer_scope` mislabeled `10000978150` as `Produit / Fournitures` | `FIX` + `EXTEND` |
| `src/engine/compliance/` (13 files) | `registry_matcher.py`, `tender_matcher.py`, `validity_engine.py`, `timeline_builder.py`, `readiness_service.py`, `taxonomy.py`, `doc_extractor.py`, etc. | Compliance hub routes | Already models lifecycle moments & document readiness; **not yet wired** as the company-fit track inside v3 AO decision | `REUSE` & wire into Track B (Company Fit) |
| `src/models/ai_auto.py` | `DEFAULT_AI_RUNTIME_CONFIG` (L29-126), `AiRuntimeConfig`, `AiAnalysisRun`, `OfferEvidenceDocument` | Runtime config & run ledger | **L72:** `"ao_award_regime": "mieux_disant"` global override; **L108-125:** stale `gemini-3.5-flash-lite` pricing (`$0.10/$0.40` vs verified **`$0.30/$2.50`** as of 2026-12-28); `v2`/`v3` flag drift; missing `publication_status` & `verification_status` columns/fields | `FIX` + `REMOVE` global override |
| `src/api/routes/ao_brief.py` | `load_ao_brief`, `save_ao_brief`, `tenant_scoped_dir`, `use_tenant_context` | Brief UI & manual save | Stores flat `decision` (`GO`/`STUDY`/`NO-GO`) separate from `AiAnalysisRun.result_json` → causes split-brain (`10001047944`) | `EXTEND` to derive from canonical run |
| `mostachar_eval_cases.yaml` | Existing eval harness (417 lines, synthetic fixtures incl. `ao_video_ocr_pending` and `ao_injection`) | Eval scripts | No real-structure AO golden cases for the 5 audited tenders, no cross-tenant leak suite, no G1–G10 gate assertions | `EXTEND` with 5 AO golden cases |
| `src/engine/v3/legal_morocco.py` | Date-stamped rulebook (`evaluate_moroccan_legal_compliance`) | `v3/pipeline.py:114` | Covers Art. 91 BDC + 8 sector checks; **no `resolve_procurement_rule(...)`**, no `STUDIES` / `SDL` / `DONOR_AFD` / `Art. 23/24/26/43/44/147/148/151` rule records | `EXTEND` into rule resolver |
| `alembic/versions/` (latest: `051`) | PostgreSQL 16 + `pgvector` + forced RLS on `dce_chunks` & `ai_analysis_runs` | DB migrations | Add minimal JSONB fields / manifest table (`052_*`) — **do NOT create 15 new tables** | `EXTEND` minimally |

---

## 2. Target Extraction & Decision Pipeline (3 Passes + Deterministic Layer)

Instead of 6 full-DCE LLM passes, build **one normalized source corpus** once, feed each pass **targeted evidence spans with full-corpus access when needed**, and run **deterministic Python validation** last.

```mermaid
flowchart TD
    A["ZIP / Portal / User Files"] --> B["Step 0 (Python): Full Archive Inventory + Hash + Multi-Format Parse (PDF/OCR, DOCX, DOC, XLSX, XLS)"]
    B --> C["Normalized Source Corpus (page / sheet / cell / offset) + Coverage Manifest"]
    C --> P1["Pass 1 (LLM + wrap_untrusted_dce): Legal, Regime, Procedure, Eligibility, Dates, Submission"]
    C --> P2["Pass 2 (LLM + wrap_untrusted_dce): Tech Scope, Lock-Ins, Scoring Grid, Team/CVs, Deliverables, Warranties"]
    C --> P3["Pass 3 (LLM + wrap_untrusted_dce): Commercial, BPDE/BPU/DQE, Estimate, Payment, Avance, Guarantees, Penalties"]
    P1 --> P4["Optional Challenge Call (LLM): ONLY for unresolved S0 conflicts / AR-FR mismatches"]
    P2 --> P4
    P3 --> P4
    P4 --> D["Step 5 (Deterministic Python): Quote Verification, resolve_procurement_rule(), Decimal Pricing (pricing_math.py), reconcile.py, G1-G10 Gates"]
    D --> S["Canonical Analysis Snapshot (publication_status + verification_status + 3 Decision Tracks)"]
    S --> U1["Pre-Sales / Bid View"]
    S --> U2["DG View"]
    S --> U3["DAF / CFO View"]
    S --> U4["Legal / Compliance View"]
    S --> M["Moustachar AI (analysis_bridge.py — Evidence-Bound)"]
```

- **Corpus reuse rule:** Do not send 70k tokens × 3 blindly by default; send the complete relevant documents/spans per pass and record exact `request_spans` on every call. Only expand to full corpus for ambiguous/cross-referenced clauses.
- **Model configuration rule (verified 2026-12-28):**
  - Google's published model codes include **`gemini-3.5-flash-lite`** (**`$0.30` in / `$2.50` out incl. thinking per 1M tokens**, default `thinking_level=minimal`) and **`gemini-3.8-flash`** (default `thinking_level=medium`).
  - Use **`thinking_level`** (not legacy `thinking_budget`) and **provider structured JSON schema** (`response_schema`); remove deprecated `temperature` overrides for Gemini 3.x paths.
  - **Do NOT switch models by contract value first:** fix ingestion + deterministic controls first, then benchmark `gemini-3.5-flash-lite` vs `gemini-3.6-flash` vs `gemini-3.8-flash` on the **exact same 5 golden DCEs** (byte-identical spans, schema, labels) measuring S0 recall, unsupported assertions, JSON validity, latency, and cost.

---

## 3. Minimal Database & Schema Changes (Avoid 15-Table Rewrite)

Extend existing tables with structured JSONB first; add at most **2 small tables** for what genuinely requires relational indexing/immutability (`052_ao_blueprint_v3_safety.py`).

| Target Table / File | Change Type | Fields Added | Purpose |
|---|---|---|---|
| `ai_analysis_runs` (`src/models/ai_auto.py`) | `EXTEND` | `publication_status` (str, default `'DRAFT'`), `verification_status` (str, default `'LEGACY_UNVERIFIED'` for backfill / `'CURRENT'` for new), `gate_results_json` (JSONB), `source_manifest_json` (JSONB), `request_spans_json` (JSONB), `effective_config_json` (JSONB), `snapshot_sha256` (str), `supersedes_run_id` (UUID nullable) | Immutable auditability, exact request-span reproduction, separated lifecycle vs legacy state |
| `tender_documents` (new minimal table) | `CREATE` | `id`, `tenant_id` (RLS), `portal_id`, `archive_path`, `sha256`, `mime_detected`, `doc_type`, `language`, `version_label`, `supersedes_id`, `parse_status`, `pages_or_sheets_json`, `warnings_json`, `indexed_span_count`, `created_at` | 100% ZIP member accounting, `.xlsx`/`.xls`/`.doc`/clarification versioning |
| `analysis_override_events` (new minimal table) | `CREATE` | `id`, `tenant_id` (RLS), `portal_id`, `run_id`, `field_key`, `old_value_json`, `new_value_json`, `reason`, `evidence_ref`, `actor_email`, `created_at` | Auditable manual quote/fact edits & human approval events |
| All other v3 concepts (`evidence_ledger`, `decision_tracks`, `price_object`, `evaluation_grid`, `required_profiles`, `tech_lock_ins`, `conflicts`) | `EXTEND` inside `result_json` JSONB | Typed via Pydantic in `src/engine/v3/schema.py` | Zero unnecessary JOIN complexity during Sprint 1; normalize later only if query load demands it |

**RLS invariant:** Both new tables carry `tenant_id` with PostgreSQL `FORCE ROW LEVEL SECURITY` matching `dce_chunks` and `ai_analysis_runs`.

---

## 4. Legal Rule Applicability Resolver (Replace Hardcoded `if` Checks)

`EXTEND` `src/engine/v3/legal_morocco.py` with:

```python
resolve_procurement_rule(
    buyer_type=...,          # STATE | SDL | PUBLIC_ESTABLISHMENT | COLLECTIVITE | UNKNOWN
    legal_regime=...,        # DECREE_2_22_431 | INTERNAL_SDL | DONOR_AFD | SPECIAL_OTHER | UNKNOWN
    procedure_type=...,      # AOO | AOON | AOOI | AOR | BDC | AMI | DP | UNKNOWN
    contract_category=...,   # WORKS | SUPPLIES | SERVICES_NON_STUDY | STUDIES | MIXED | UNKNOWN
    consultation_stage=...,  # SCREENING_AMI | BID_SUBMISSION | PROVISIONAL_AWARD | EXECUTION
    publication_date=...,    # Effective-date gating (never activate draft BO reforms!)
    funding_source=...,      # NATIONAL_BUDGET | AFD | WORLD_BANK | OTHER | UNKNOWN
) -> RuleResolution          # {applied_rules[], skipped_rules[], reasons[], thresholds, award_mode_rule,
                             #  pricing_applicability, site_visit_rule, blocking_unknowns[]}
```

**Mandatory seed rules (effective-date stamped; draft `±15%` / `moins-disante` reform stays INACTIVE until promulgated in the BO):**
- **Art. 24 (State):** Provisional guarantee cap `2%` of estimate (flag above cap; do NOT apply blindly to SDL).
- **Art. 26 (State open tenders):** Site-visit absence alone is **not** a disqualifier. Check **Art. 98** separately for architectural consultations and SDL RC for SDLs.
- **Art. 23(I)(1)(i) (State open tenders):** Site visit scheduled in final third and **≥ 5 days before opening** (flags `Cour des Comptes` `23/12` vs `25/12` as scheduling anomaly if confirmed!).
- **Art. 43–44 (State):**
  - `WORKS`: total offer `< -20%` (abnormally low) or `> +20%` (excessive) → excluded before `P = (E + avg)/2`.
  - `SUPPLIES` / `SERVICES_NON_STUDY`: total offer `< -25%` or `> +20%` → excluded before `P`.
  - `STUDIES`: techno-financial evaluation path (`Art. 144`) — Art. 44 B thresholds **not applied**.
  - **Principal unit prices:** separate justification workflow (only when CPS stipulates it).
  - **Award mode:** never silently default `unknown` → `mieux_disante`. Derive from rulebook **only** when regime + category + RC absence rule are explicit, labeled `DERIVED_FROM_RULE`; otherwise `UNKNOWN`.
- **Art. 36** (offer validity), **Art. 147** (national preference), **Art. 148** (annual 30% TPME context — not per-tender gate), **Art. 151** (50% subcontracting cap TTC, excludes principal lot/body), **Décret 2-14-272** (advance only when clause present), **CCAG selection** (`CCAG-EMO` / `CCAG-T` / `CCAG-Fournitures`), **Loi 09-08 / CNDP**, **cybersecurity/hosting**, **AFD/donor precedence**, and **abrogated decree citation watch** (e.g., `2-12-349`).

---

## 5. Master Action Plan (`REUSE` / `EXTEND` / `FIX` / `CREATE` / `REMOVE`)

### Sprint 1 — Phase A: Containment (Immediate Safety)

| ID | Tag | Target File(s) | Exact Action | Acceptance Test |
|---|---|---|---|---|
| **A-1** | `FIX` | Prod DB backfill script + `src/models/ai_auto.py` | Backfill existing `ai_analysis_runs` with `verification_status='LEGACY_UNVERIFIED'` and `publication_status='REVIEW_REQUIRED'` (specifically `10000978150` MIATNRA & `10001047944` Douanes). Never delete historical runs. | Query confirms both runs flagged `LEGACY_UNVERIFIED`; UI hides unverified recommended price behind draft banner. |
| **A-2** | `FIX` | `src/engine/agent/analysis_bridge.py` (`build_analysis_opening_brief` + preload) | Inject `publication_status`, `verification_status`, `gate_results`, exact `unread_zip_files`, and `coverage_manifest` into Moustachar's context. Stop parroting `NO-GO` when `verification_status='LEGACY_UNVERIFIED'` or files are unread. Fix `classify_offer_scope` so IT platforms (`10000978150`) aren't labeled `Produit / Fournitures`. | `10001068769` replay: agent states *"le fichier Excel BPDE n'a pas été lu / CPS non indexé"* instead of *"BPDE absent"*. |
| **A-3** | `REMOVE` | `src/models/ai_auto.py:72` + prod `ai_runtime_config` | Remove global `"ao_award_regime": "mieux_disant"` override from runtime defaults and update `price_in_per_1m` / `price_out_per_1m` for `gemini-3.5-flash-lite` to verified `$0.30 / $2.50` (with `pricing_table_version` date stamp). | Config check confirms no global award override; cost calculation on `27,280 / 2,342` tokens yields `~$0.0140` (within 2%). |

### Sprint 1 — Phase B: Pricing, Legal & Reconciliation Integrity

| ID | Tag | Target File(s) | Exact Action | Acceptance Test |
|---|---|---|---|---|
| **B-1** | `FIX` | `src/engine/v3/pricing_limits.py:750-762` | Remove `else "mieux_disante"` fallback (return `"unknown"` when unresolved). Fix `price_nature` regex to match `"prix ferme"` / `"à prix ferme"` (not only `"fermes et non révisables"`). | `10001058064` yields `moins_disante` (from RC); missing clause yields `unknown`; `10001047944` yields `ferme`. |
| **B-2** | `FIX` | `src/engine/v3/pricing_limits.py:730-738` + `src/engine/v3/payment_calendar.py` | Stop setting `payment_days = 180.0` from `"tous les six mois"`. Separate `billing_cadence`, `invoice_trigger`, `payment_delay_after_invoice_days`, and derived `effective_first_cash_days`. Parse `1‰` / `un pour mille` separately from `%`. Keep `warranty_months` **per item/lot** and tie retention release to actual clause. Add `Avance` clause fields. Clean regex artifact at `payment_calendar.py:90`. | `10001058064`: `billing_cadence=semi_annual`, `payment_delay_after_invoice_days=60` (not `180`), warranties `36m` vs `12m` separate. `10000978150`: `1‰` = `0.001` (never `0.01`). |
| **B-3** | `REUSE` | `src/engine/pricing_math.py` → `pricing_limits.py`, `economics.py`, `reconcile.py` | Replace binary `float` arithmetic in all pricing/rollup/threshold checks with `to_dec`, `q2`, `ht_to_ttc`, `ttc_to_ht`, `compute_sell_from_cost`. | Zero float rounding drift; gross margin vs markup tested identically across all modules. |
| **B-4** | `EXTEND` | `src/engine/v3/legal_morocco.py` + `pricing_limits.py:635-695` | Add `resolve_procurement_rule(...)` (§4). Wire regime/category/date-aware Art. 44 thresholds, Art. 23/24/26 checks, `AMI/AFD` `pricing_applicability=NOT_APPLICABLE`, and abrogated-decree flags (`2-12-349`). Stop reading `estimation_mad` solely from `ao_detail` — cross-check `Avis`/portal with conflict tracking. | `DRPE/AFD` ⇒ `AMI`, `pricing_applicability=NOT_APPLICABLE`; `Cour des Comptes` ⇒ Art. 26 non-disqualifying + Art. 23 timing warning + `2-12-349` legal anomaly. |
| **B-5** | `FIX` | `src/engine/v3/economics.py` | Enforce separate `buyer_pricing_schedule` / `internal_cost_lines` / `pricing_applicability`. Block buyer estimate from populating `pu_ht_max` or any cost field. Emit `price_status="NOT_READY", recommended_price=null` whenever `internal_cost_lines` are incomplete (or `bpde_n=0` where a schedule is required). Add manual-entry corridor & missing-scope-line guards. Keep `company_fit` missing ⇒ `UNKNOWN_COMPANY_PROFILE`, **never** `NO_GO`. Stop charging `3%` physical transport on pure IT services. | `MIATNRA`, `Cour des Comptes`, `Douanes (640k incomplete)`, and `Casablanca (bpde_n=0)` emit `recommended_price=null` + reasoned `NOT_READY`. |
| **B-6** | `FIX` | `src/engine/v3/reconcile.py` + `report_builder.py` + `ao_brief.py` | **Remove** generated numeric prose in `decision.reasons` (render dynamically from canonical `price_object`). Fix `validate_report_invariants()` to catch Art. 44 breaches, stale `"BPDE"` gaps, condition-count drift, and `ao_brief.decision` mismatch — `invariants_ok` MUST be `False` on any breach. Replace raw `days_left` in `working_days_remaining` with Moroccan business-day calculator (excl. Sat/Sun + public holidays). | Repricing `Douanes` to `997k` leaves zero `"6 038 478"` string anywhere and flags `TOTAL_OFFER_ABNORMALLY_LOW`. |

### Sprint 1 — Phase C: Complete Ingestion, Provenance & 3-Pass Pipeline

| ID | Tag | Target File(s) | Exact Action | Acceptance Test |
|---|---|---|---|---|
| **C-1** | `EXTEND` | `src/scraper/attachment_worker.py:347-415` + `requirements.txt` | Build `ArchiveManifest` with a row for **every ZIP/RAR member** (never silently skip at L401!). Add `.xlsx` extractor using already-installed **`openpyxl`** (sheets, rows, cell ranges, formulas/cached values, hidden sheets). Add **`xlrd`** (or isolated converter) for legacy `.xls` — never pass `.xls` to `openpyxl`. Surface explicit `UNSUPPORTED` / `PARSE_FAILED` / `CORRUPT` / `ENCRYPTED` / `OCR_REQUIRED` statuses for `.doc` or failed files. | `Cour des Comptes` ZIP extracts `BP A REMPLIR AOON N°17 2026.xlsx` with sheet/cell provenance (or explicit hard unread warning if fixture corrupted). |
| **C-2** | `EXTEND` | `src/engine/agent/dce_store.py:196-290` + backfill script | Remove/raise silent `24`-chunk disk fallback cap (L271). Guarantee `--- Page N ---` markers propagate so chunks never collapse to `page=1`. Store clarification/rectified CPS `supersedes_id` links. Re-index `10000978150`, `10001068769`, `10001060294` (clearing legacy 8-chunk rows). | All 5 AOs show 100% archive accounting and real page numbers in `dce_chunks`. |
| **C-3** | `CREATE` | `alembic/versions/052_ao_blueprint_v3_safety.py` + `src/models/ai_auto.py` | Add JSONB/status columns on `ai_analysis_runs` + minimal RLS-protected `tender_documents` and `analysis_override_events` tables (§3). | `alembic upgrade head` & downgrade cleanly; cross-tenant RLS test fails closed. |
| **C-4** | `EXTEND` | `src/engine/v3/pipeline.py` + `src/engine/v3/schema.py` + `src/engine/v3/prompts.py` | Replace blind 32k head truncation with **3 focused passes** (P1 Legal/Eligibility, P2 Tech/Scoring/Profiles, P3 Commercial/BPDE/Cashflow) + optional challenge call for unresolved S0 conflicts. Wrap **every** DCE span with **`wrap_untrusted_dce`** (`sanitizer.py`). Use provider `response_schema` + `thinking_level` (remove Gemini 3.x `temperature` override). Persist exact `request_spans` (file hash, page/sheet/offsets) and `effective_config`. Fix `execution_days → contract_duration` mapping drop. | `Douanes` retains `execution_days=180`, extracts `Gartner/Forrester`, `NT=(2C1+4C2)/6 ≥ 80`, `Art. 19 1‰`, `Avance`, and `Loi 09-08` with verified quotes. Model `files_read` is ignored in favor of `request_spans`. |
| **C-5** | `EXTEND` | `src/engine/compliance/` → `v3/pipeline.py` | Wire existing `compliance/` readiness/matching services to produce Track B (`company_fit`) against tenant profile without duplicating compliance tables. | Tender requiring 3 Qlik consultants with empty tenant profile outputs `UNKNOWN_COMPANY_PROFILE`, not `NO_GO`. |

### Sprint 1 — Phase D: Release Gates, Security & Golden CI

| ID | Tag | Target File(s) | Exact Action | Acceptance Test |
|---|---|---|---|---|
| **D-1** | `CREATE` | `src/engine/v3/gates.py` | Implement deterministic **`G1–G10` gate evaluator** (G1 Regime, G2 Price readiness, G3 Coverage/accounting, G4 Verified evidence quotes, G5 One truth/invariants, G6 Critical dates, G7 Tenant isolation, G8 Prompt injection/archive safety, G9 Privacy metadata, G10 Human approval) returning `publication_status` + failed assertions. | Any S0 failure forces `DRAFT`/`REVIEW_REQUIRED` and hides unverified price, while keeping extracted facts visible. |
| **D-2** | `EXTEND` | `mostachar_eval_cases.yaml` + `tests/test_ao_golden_v3.py` | Add the **5 audited AO golden cases** (labeled against original PDF/XLSX pages, not just `extracted.txt`), plus **full end-to-end two-tenant isolation tests** (temp files, RAG, cached agent context, exports, overrides) and **prompt-injection tests** across all 3 extraction passes + challenge call. | Zero unflagged S0 errors on golden set; cross-tenant & injection suites green in CI. |
| **D-3** | `EXTEND` | `src/engine/v3/pipeline.py` (shadow mode) | Run v3-remediated pipeline in shadow mode alongside current runs; compare S0 recall, unsupported assertions, JSON validity, latency, and cost across `gemini-3.5-flash-lite` vs `3.6-flash` vs `3.8-flash` before switching model. | Controlled benchmark report picks cheapest model meeting zero unflagged S0 errors. |

---

## 6. Deferred Items (Do NOT Build in Sprint 1)

- 6-pass LLM pipeline (`P0–P5`) and 15 normalized DB tables (premature complexity).
- Full semantic comparables engine rewrite (`award_similarity.py` — show `"Aucun comparable fiable"` below strict filter for now).
- Individual vs. consortium dual-verdict UI polish (keep data slot ready for `DRPE/AFD`, polish UX later).
- Outcome feedback loop / reference-price backtesting (Phase 2 after `G1–G6` hold in prod).
- Composite `/100` scorecards and arbitrary day/percentage targets.

---

## 7. Definition of Done for Sprint 1

Sprint 1 ships when **all five** hold on the 5 audited AOs (`10001047944`, `10001058064`, `10000978150`, `10001068769`, `10001060294`):
1. **Zero** unflagged `S0` errors across all 5 cases.
2. **Zero** prices emitted without substantiated `internal_cost_lines` (and `NOT_APPLICABLE` on `DRPE/AFD` AMI).
3. **100%** archive member accounting (`tender_documents`) and **zero** false `files_read` claims.
4. **Zero** cross-section numeric drift (prose rendered exclusively from canonical `price_object`).
5. **End-to-end green** tenant-isolation, prompt-injection (`wrap_untrusted_dce` on all passes), and `G1–G10` CI tests — with shadow-mode diff reviewed before flipping the tenant flag.
