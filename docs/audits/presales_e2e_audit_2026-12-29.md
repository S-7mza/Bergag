# Live End-to-End Presales Engineer Audit — `#438182` (`205FCT-FSAC/2026`)

> **Date:** 2026-12-29 · **Environment:** Production (`bergag-prod`, commit `6188ac5` + hotfix `48fb82a`)
> **Persona:** Real Moroccan Presales Engineer (IT Networks, Fiber & Security Integrator)
> **Simulation Company:** **`SEDBEIT SARL`** (`sedbeit.ma`, Casablanca, ICE `003859171000074`, `5 Rue Ennoussour, RDC, Casablanca`, `info@sedbeit.ma`) — *no external bid submitted; missing RC/IF/CNSS/RIB/CIN left `[À COMPLÉTER]`*.
> **Authenticated User:** `admin@bergag.ma` (`it_hardware`, tenant `00000000-0000-0000-0000-000000000001`).

---

## Executive Summary & Scorecard

| Phase | Verdict | Score | Highlights |
| --- | --- | --- | --- |
| **Phase 1 — Company & Profile Fit** | Good with feed noise | **7.5 / 10** | `it_hardware` top 10 were sharp (`97.4–100%`), but `cctv_security` surfaced generic PCs and lab equipment. |
| **Phase 2 — Opportunity Discovery** | Critical search/filter bugs | **5.5 / 10** | Found ideal BDC **`#438182`** (Casablanca, 16 lines), but `/api/feed?search=` ignored `status=active` and timed out (`>25s`) on `reseau`. |
| **Phase 3 — Live Async AI Analysis** | Fast & honest; 2 S0 infra catches | **7.5 / 10** | `HTTP 202` in **`243 ms`**, completed in **`13.2 s`** wall-clock (**`$0.015`**), `G3–G9 PASS`, honest `G1/G2 FAIL`, double-tap dedup worked — **caught `mp_worker_fast` queue starvation + 2 deferred import typos (fixed live in `48fb82a`)**. |
| **Phase 4 — Pricing & Offer Document Prep** | Strong core; **PDF crash blocks portal ZIP** | **6.0 / 10** | Exact hardware market pricing + `Acte d'Engagement` PDF + `Devis DOCX/XLSX` (`157,303.93 DH TTC`), **but `devis_pdf`, `technique_pdf`, and `pack_submission_zip` crash with ReportLab `LayoutError` on long technical rows!** |
| **Overall End-to-End Platform Readiness** | **Production-capable after 4 targeted fixes** | **6.6 / 10** | Core pipeline, safety gates, pricing math, and `.docx`/`.xlsx`/`acte_pdf`/`declaration_pdf` are solid. Fix the 4 S0/S1 defects below to unlock 9/10 presales workflow. |

---

## 1. Selected Opportunity — Why `#438182` Fits `SEDBEIT SARL`

- **Consultation:** `BDC #438182` (`205FCT-FSAC/2026`)
- **Buyer:** **Faculté des Sciences Aïn Chock de Casablanca** (`134` BDCs in 2026, `2,295,744.75 DH` confirmed Art. 91)
- **Deadline:** `30/12/2026 22:55` (active, `attachment_available: true`, `399.6 Ko`)
- **Scope:** *Travaux d’installation et de mise à niveau des infrastructures informatiques et réseaux, y compris le câblage et l’interconnexion par fibre optique* (**16 lines** — Aruba Instant On 1830 48G/24G PoE switches, 16× Ubiquiti U6 Pro Wi-Fi 6 APs, 800 ML Cat6, 70 ML armored OM3 fiber + fusion + OTDR report, 12U rack, trenching PEHD Ø75mm / PVC Ø110mm).
- **Why chosen over generic PC BDCs:** Same city (**Casablanca** — low logistics), mixed hardware + skilled cabling/fiber labor (higher margin floor than pure box-moving PCs).
- **Runner-up noted:** `#437984` (`32/ANEF/2026`, Rabat, `avg_devis=11.0`, lowest competition).

---

## 2. Phase-by-Phase Live Audit Results

### Phase 1 & 2 — Discovery & Feed Audit
- **Checked:** `GET /api/feed` (`it_hardware`, `cctv_security`), `GET /api/tenders/{id}`, `GET /api/tenders/{id}/similar-awards`, `GET /api/analytics/buyers/{name}`, `GET /api/tenders/{id}/attachment/files`.
- **Real data wins:** Buyer Art. 91 summary returned instant `2026` totals (`134` BDCs, `100%` priced on El Jadida); `#438182` had all **16 lines** parsed cleanly from portal HTML.
- **Defects caught:**
  - **#1 [S1] `/api/feed` missing triage columns:** `priority_tier`, `verdict`, `attachment_available`, and `estimated_amount` all return `None` in feed list responses.
  - **#2 [S2] `cctv_security` profile noise:** Top match (`86.9`) was generic PC hardware; #5 (`82.3`) was lab electrical equipment.
  - **#3 [S0] `/api/feed?status=active&search=...` bug & timeout:** `search=videosurveillance` returned **expired** Nov/Dec 2026 BDCs; `search=reseau` **timed out (`> 25 s`)**.
  - **#4 [S1] Benchmarking distortion:** `#438182` (`16` lines, `~157k TTC`) showed `median=31,252 DH`, **`spread=x334.7`** because 1-line cabling BDCs pollute the sample.
  - **#5 [S2] Broken attachment error string:** Uncached `#437777` returned `"Dossier non téléchargeable: "` (empty reason after colon).

### Phase 3 — Live Async Run (`d5017fb0-ea68-4ec2-996b-171be3bfcce1`)
- **What succeeded live:**
  - `POST /api/tenders/438182/ai-auto/run` → **`HTTP 202` in `243 ms`** (vs `649.8 s` before Phases 1–4!).
  - `GET /api/ai-auto/runs/active` (Phase 4 comeback pill) → **`active: true`**, returned exact snapshot immediately.
  - `GET /api/tenders/438182/calendar.ics` → **`HTTP 200`**, valid RFC 5545 `VEVENT` (`830 B`).
  - Execution timing: **`13,198 ms` wall-clock** (`15.31 s` outer), `extract_ms: 26 ms` (native PDF, `2/2 pages`), `doc_verify_ms: 1,459 ms` (**`status: "OK"` first try!**), `run_seq: 8`, `cost_usd: $0.014952` (~`0.15 DH` at verified `$0.30/$2.50` pricing), `counted: true`.
  - Release gates: **`G3–G9 PASS`**, **`G1 FAIL` (`award_mode_unconfirmed`)**, **`G2 FAIL` (`cost_basis_unverified`)**, **`G10 MANUAL_REVIEW`** → **`publication_status: REVIEW_REQUIRED`**, **`confidence: LOW`**. Zero silent fallback to `mieux_disant`!
  - Double-tap deduplication: second `POST` returned **`HTTP 200`, `deduplicated: true`, `cache_hit: true`, same `run_id`** — zero double charge!
- **Defects caught:**
  - **#6 [S0] `mp_worker_fast` (`arq:queue:fast`) queue starvation:** `21` heavy `task_sync_all_profiles` jobs were backed up (with `asyncpg.InterfaceError: connection is closed`), stalling interactive user `queued` runs behind bulk crons! **Fix:** give `task_run_ai_auto_server` a dedicated Redis queue (`arq:queue:ai`, e.g. 2 slots) or run it as an immediate detached task in `mp_web`.
  - **#7 [S0 — FIXED LIVE in `48fb82a`] Deferred import bugs in `server_run.py`:** `src.engine.similarity` → `src.engine.award_similarity`, and `src.models.ao_detail` → `src.models.tender.AoDetail`. Audited all remaining `src.*` imports via AST (`0` issues).
  - **#8 [S1] `_notify_run_finished()` never persisted:** `notifications` table had `0` rows for `438182` because `asyncio.create_task()` exited before commit. **Fix:** `await _notify_run_finished(...)` directly inside the worker task.
  - **#9 [S2] Minor report contradictions & missing accents:** `line_costs[0]` said `needs_quote: false` while `conditions_to_go` said *"Obtenir 16 devis fournisseur(s)"*; unaccented strings (`"basees sur les prix du marche"`).
  - **#10 [S2] Empty `findings: []` for BDCs:** `extract_early_findings()` only matched AO phrases (`caution`, `estimation`, `note technique`). Add BDC findings (line count, reference, delivery city).
  - **#11 [S2] Default `external_charges_ht` = `18,829.79 DH` (`20.5%`):** Included `2,760 DH` (`3%`) transport even inside Casablanca and `14,255 DH` uncertainty reserve (`0.5 × (max - probable)`).

### Phase 4 — Market Cost Verification & Offer Documents
**Real Moroccan Distributor Price Check vs AI Stage 2 Estimate:**

| Line | Item | Qty | AI Estimate HT | Real Market / Labor HT | Presales Verdict |
| --- | --- | --- | --- | --- | --- |
| L01 | Aruba Instant On 1830 48G (`JL814A`) | 4 U | `4,200 DH` | `3,800–4,100 DH` (`ngt.ma`/`iris.ma`) | **Spot-on** (used `3,900 DH`) |
| L02 | Aruba Instant On 1830 24G PoE (`JL813A`) | 4 U | `3,400 DH` | `3,500–3,700 DH` (`ngt.ma`/`duga.ma`) | **Spot-on** (used `3,550 DH`) |
| L06 | Ubiquiti UniFi 6 Pro (`U6-Pro`) | 16 U | `2,200 DH` | `2,200–2,400 DH` (`maroctechnologie.ma`) | **Spot-on** (used `2,200 DH`) |
| **L04** | **Cat6 UTP (supplied + pulled + terminated)** | **800 ML** | **`6.50 DH`** | **`~14.00 DH`** | **Under-priced ~54% (missed pulling labor!)** |
| **L07** | **Armored OM3 fiber + fusion + OTDR report** | **70 ML** | **`22.00 DH`** | **`~145.00 DH`** | **Under-priced ~85% (missed splicing/OTDR!)** |
| **L14** | **Rack migration & cable recovery** | **1 ENS** | **`2,000 DH`** | **`~4,500 DH`** | **Under-priced ~55%** |
| L16 | PVC Ø110mm trenching & sealing | 30 ML | `80 DH` | `~110 DH` | Under-priced ~27% |

**Final Grounded Offer (`SEDBEIT SARL` Simulation, saved on `#438182`):**
- **Purchase cost HT (16/16 lines):** `109,890.00 DH`
- **Local Casablanca logistics:** `1,200.00 DH`
- **Total cost HT:** `111,090.00 DH`
- **Selling price HT:** `131,086.61 DH`
- **TVA (20%):** `26,217.32 DH`
- **Total TTC:** **`157,303.93 DH TTC`** *(31.5% of the `500,000 DH` Art. 91 cap)*
- **Margin:** **`19,996.61 DH`** (`18.0%` markup on cost / `15.25%` gross margin on sell)
- **Readiness:** `20%` → **`78%`** (`16/16` lines quoted, `exceeds_art91: false`).

**Document Generation Audit:**

| Document | Status | Size | Audit Notes |
| --- | --- | --- | --- |
| `Devis_Bordereau_438182.xlsx` | **OK** | `8.8 KB` | Live line formulas (`=ROUND(E7*F7,2)`, `=SUM(H7:H22)`). **Bug #17:** TVA/TTC cells are hardcoded; duplicates full spec in 2 columns. |
| `Calcul_Interne_438182.xlsx` | **OK** | `8.9 KB` | Clean internal pricing workbook. |
| `Devis_Officiel_438182.docx` | **OK** | `40.6 KB` | Clean 16-line priced table (`131,086.61 HT / 157,303.93 TTC`). |
| `Demande_Prix_Fournisseur_438182.docx` | **OK** | `40.5 KB` | Ready-to-send distributor RFQ (`BROUILLON` banner). |
| `Declaration_Honneur_438182.pdf` | **OK** | `47.1 KB` | 1 page; includes `SEDBEIT`, `ICE 003859171000074`, `Décret 2-22-431`. |
| `Acte_Engagement_438182.pdf` | **OK** | `46.5 KB` | 1 page; exact totals + exact amount in words (*CENT CINQUANTE-SEPT MILLE…*). |
| **`Devis_Officiel_438182.pdf`** | **FAIL (S0)** | — | **`ReportLab LayoutError`:** row height `1,504 pt > 744.85 pt` A4 frame (duplicated long specs!). |
| **`Technique_CVs_438182.pdf`** | **FAIL (S0)** | — | **`ReportLab LayoutError`:** row height `789 pt > 744.85 pt` A4 frame. |
| **`Dossier_Soumission_Portail_438182.zip`** | **FAIL (S0)** | — | Blocked by `devis_pdf` crash inside `generate_complete_bid_pack_zip()`. |

**Additional Defects Caught in Phase 4:**
- **#14 [S0] ReportLab `LayoutError` on long technical rows** in `src/engine/doc_generator.py:1091` (`_docx_bytes_to_pdf`). Fix: enable `splitInRow=1` (or truncate/deduplicate spec column + clamp cell paragraph length + match table width to `492 pt` frame width).
- **#15 [S1] Silent `0.00 DH` mismatch on `PUT /preparer`:** Unknown key `unit_cost_ht` returned `HTTP 200` silently while leaving `financials.total_sell_ht = 0.0` (canonical key is `buy_price_ht`). Add strict Pydantic warning/validation!
- **#16 [S1] Inconsistent `margin_pct` definition:** `economics.py` / `ai_auto` uses **gross margin on sell price** (`cost / (1 - m)`), while `bid_prep.py` uses **markup on cost** (`cost * (1 + m)`). Both label the result `margin_pct`!
- **#17 [S2] XLSX TVA/TTC hardcoded** in `R25`/`R26` instead of `=ROUND(H24*0.2,2)` and `=H24+H25`; full technical spec duplicated in both `Désignation` and `Spécifications Techniques` columns.
- **#18 [S2] Default tenant `company_profile` incomplete:** `atlas-ingenierie.ma` missing `ICE`, `RC`, `CNSS`, `Patente`, `IF`, `RIB`, `CIN`.

---

## 3. Top 5 Priority Fixes (In Order)

1. **[S0] Fix `_docx_bytes_to_pdf()` in `doc_generator.py`** (`splitInRow=1`, fit table width to `492 pt`, deduplicate `Désignation`/`Spécifications` columns) → unblocks `devis_pdf`, `technique_pdf`, and `Dossier_Soumission_Portail.zip`!
2. **[S0] Isolate `task_run_ai_auto_server` on a dedicated queue (`arq:queue:ai`)** so interactive user runs never wait behind 21 bulk `task_sync_all_profiles` jobs (and fix `asyncpg` connection-closed error in `task_sync_all_profiles`).
3. **[S0] Fix `/api/feed?status=active&search=...`** so expired tenders are excluded and `search=reseau` completes in `< 500 ms` instead of timing out (`> 25 s`).
4. **[S1] `await _notify_run_finished()`** in `server_run.py` (instead of detached `asyncio.create_task()`) so in-app & email completion notifications reliably persist.
5. **[S1] Unify `margin_pct` formula** between `ai_auto`/`economics.py` and `bid_prep.py` (using `pricing_math.py`) + make XLSX `TVA`/`TTC` live formulas.
