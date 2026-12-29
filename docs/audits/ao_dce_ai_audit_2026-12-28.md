# Forensic Audit & Root-Cause Diagnosis: Last 5 Analyzed AOs (DCE Files + AI Extraction)

> **Audit Date:** 2026-12-28  
> **Environment Audited:** Production (`bergag-prod` / PostgreSQL `mp_postgres` + `/opt/bergag/data/`)  
> **Scope:** The 5 most recently analyzed *Appels d'Offres* (AOs) with downloaded DCE archives (`tender_*.zip`), extracted text (`extracted/*.txt`), vector chunks (`dce_chunks`), and generated AI briefs/reports (`ai_analysis_runs` / `ao_brief_*.json`).  
> **Legal Benchmark:** Décret n° 2-22-431 (Marchés Publics), Arrêté n° 1692-23, CCAG-EMO (Décret n° 2-01-2332), CCAG-T (Décret n° 2-14-394), Décret n° 2-14-272 (Avances), Loi n° 09-08 (CNDP), Directives AFD (when donor-financed), and buyer-specific SDL regulations.

---

## Executive Summary

Across the **last 5 analyzed AOs with DCE files**, **every single analysis contains at least one severe hallucination, split-brain numerical contradiction, or mission-critical omission** that would mislead a Bid/Pre-Sales Engineer, DG, or DAF into an **incorrect Go/No-Go decision or an automatically eliminated bid price under Art. 44**.

| # | Portal ID | Buyer & Reference | Status / Value (Real DCE) | Pipeline / Runs | DCE Indexed vs Extracted | Score /100 | Headline Failure |
|---:|---:|---|---|---|---|---:|---|
| 1 | `10001047944` | **ADII / Douanes** (`97/2026`) | Active · **5,736,000 DH TTC** (AOOI) | v3.0 auto (Dec 27) · 1 run + manual BPDE | 251 chunks (259k chars) · **LLM saw ~11.9%** | **39.4** | **6.05× split-brain** (`6,038,478` vs `997,863 DH TTC`); **-82.6% Art. 44 elimination** unmarked; missed **Gartner/Forrester DXP** & **NT ≥ 80/100** |
| 2 | `10001058064` | **Casablanca Prestations** (`22/2026`) | Closed · **563,880 DH TTC** (SDL AOO) | v3.0 auto (Dec 27) · **6 runs** (1 err) | 59 chunks (68.5k chars) · **LLM saw ~53.3%** | **53.0** | **Hallucinated `Mieux-disante`** vs real **`moins disante`**; 71.5k DH split-brain; 5.8× price swing across runs; site visit typed `SAMPLE` |
| 3 | `10000978150` | **MIATNRA** (`08/2026/MIATNRA`) | Active · **1,920,000 DH TTC** (AOOI) | v3.0 auto (Dec 22) · **2 runs** | **8 chunks (7.8k / 92.2k = 8.5%)** | **19.6** | **0% of `cps.pdf` (34 MB) & `rc.pdf` (15 MB) indexed**; TTC copied into HT max → **+48.7% excessive bid**; verdict flipped `NO_GO` → `GO_WITH_CONDITIONS` |
| 4 | `10001068769` | **Cour des Comptes** (`17/2026`) | Closed · **509,400 DH TTC** (AOON) | v3.0 auto (Dec 22) · 1 run + 19-msg thread | **8 chunks (9.6k / 66.3k = 14.5%)** | **15.0** | **`.xlsx` BPDE invisible → false `NO_GO`**; missed **Talend / Qlik Sense / PMP** & **abrogated Décret 2-12-349**; **+57.7% excessive bid**; voice/chat agent parroted false `NO_GO` |
| 5 | `10001060294` | **DRPE / AFD** (`06/2026/DRPE`) | Closed · **234,000 € HT / 3,088,800 DH TTC*** (AMI) | External/manual brief (Dec 12) · 0 v3 runs | **8 chunks (8.5k / 40.0k = 21.2%)** | **60.8** | DB mislabeled **`AOO`** at `2,563,213 DH`; **both Clarification PDFs dropped** by 8-chunk cap; prose nuanced (`GO groupement`) flattened to hard `NO-GO` |

*Composite Scores:*
- **Automatic v3.0 Average (4 AOs):** **31.8 / 100** *(Not production-safe for autonomous pricing or Go/No-Go decisions)*
- **Overall 5-AO Average (incl. external brief benchmark):** **37.6 / 100**
- **Benchmark Delta (`10001060294` external brief vs v3.0 auto):** **+29.0 pts**, proving that both **model/prompt capacity** *and* **deterministic ingestion/truncation/reconciliation bugs** are responsible.

### Active Production Runtime Configuration (`ai_runtime_config`)

| Setting | Value in Production | Risk Assessment |
|---|---|---|
| `enabled` / `engine_version` | `True` / `v2` (v3.0 invoked via tenant flag/route) | Config drift — unclear single source of truth |
| `v3_stage1_model` / `v3_stage2_model` | `gemini-3.5-flash-lite` / `gemini-3.5-flash-lite` | **Critical:** lite model with zero reasoning handles 5.7M DH AOOIs |
| `thinking_budget` / `temperature` | `0` / `0.2` | Non-deterministic verdict flips observed (`10000978150`) |
| `v3_max_output_tokens_stage1` / `stage2` | `3,500` / `2,200` | Tight cap forces omissions & truncated JSON (`JSONDecodeError` on `10001058064`) |
| `ao_input_chars` | `24,000` (floored to `32,000` in `pipeline.py:250`) | **Critical:** truncates **46.7%–88.1%** of real AO DCEs |
| `ao_award_regime` | `mieux_disant` | Combined with `pricing_limits.py:753`, silently overrides `moins-disante` |
| `cost_grounding_enabled` / `price_research_enabled` | `True` / `True` | Still failed to ground Gartner DXP, Talend, Qlik, or Mettler Toledo kits in these runs |
| `tjm_mad` / `default_prep_days` | `1,500 MAD` / `0.25 j` (code default) | 2 hours prep effort assumed even for a 5.74M DH AOOI |

*\*`10001060294` Clarification N°1 confirmed 234,000 € HT (brief converted at 11 MAD/€ → 2,574,000 DH HT / 3,088,800 DH TTC).*

---

## Part 1 — Complete Audit Framework (What Must Be Audited)

Before inspecting any single tender, every Moroccan AO analysis must pass a **12-dimension audit** weighted to **100 points**. Each dimension is scored `0` (absent/inverted/harmful) to `5` (verbatim-grounded, zero contradiction, decision-ready).

| ID | Audit Dimension | Weight | Mandatory Checks | Pass Criterion (5/5) |
|---|---|---:|---|---|
| **D1** | **Ingestion & File Completeness** | 8 | Every file inside `tender_*.zip` (`.pdf`, `.doc`, `.docx`, `.xls`, `.xlsx`, scanned images, additifs, clarifications) detected, parsed, and explicitly accounted for in `source_inventory`. | 100% of ZIP files parsed; unreadable/unsupported files trigger explicit `HARD_WARNING` & cap confidence. |
| **D2** | **Chunking, OCR & Page Provenance** | 6 | All files indexed in `dce_chunks` (no silent 8-chunk cap), real page numbers (`p.1..p.N`) preserved, OCR symbols verified (`1‰` ≠ `1%`, numbers/dates cross-checked), vision fallback logged. | All files indexed with real page numbers & OCR errors flagged. |
| **D3** | **Legal Regime & Procedure Classification** | 10 | Exact procedure (`AOON`, `AOOI`, `SDL`, `AMI`, `DP`, `Appel d'offres restreint`), legal text (`Décret 2-22-431`, `CCAG-EMO` vs `CCAG-T` vs `CCAG-Fournitures`, `Règlement interne SDL`, `Directives AFD`), obsolete decree detection (e.g., abrogated `2-12-349`), `RAS` for non-residents, `Loi 09-08`/CNDP, subcontracting cap (Art. 151), `award_mode` (`moins-disante` vs `mieux-disante` vs weighted formula). | Exact regime + verbatim article quote; `unknown` if unreadable (never silent default!). |
| **D4** | **Technical Scope & Hidden Lock-In** | 10 | Exact functional/technical requirements, named brands/editors (`Mettler Toledo`, `BREHM`, `Talend`, `Qlik Sense`), analyst/tier gates (**Gartner/Forrester DXP**), SLA/24×7/1-hour intervention, hosting/sovereignty/security obligations, deliverables, warranty scope **per item** (not flattened). | All cost/feasibility-changing locks extracted with page citations. |
| **D5** | **Eligibility, Team & Scoring Grid** | 10 | Eliminatory criteria, **exact scoring formula** (`NT = (2C1+4C2)/6`, `NT ≥ 80/100`), zero-score traps, required key profiles (role, degree, years, **PMP/editor certifications**), references (count, amount, OECD/geography, attestations), mandatory site visit (`visite des lieux`) + date/location, samples, consortium (`groupement`) rules. | Full scoring matrix + eliminatory thresholds + profile checklist extracted. |
| **D6** | **BPDE / Quantity & Unit Extraction** | 10 | Every BPDE line (including multi-BPDE lots and `.xlsx` annexes) extracted with exact ref, designation, unit, quantity, and **separate flags** for `qty_source` vs `pu_source`. | 100% line coverage; never marks `missing BPDE` when BPDE exists in ZIP. |
| **D7** | **Pricing Economics & Art. 44 Guardrails** | 12 | Buyer estimation **HT & TTC** extracted (never `TTC` copied into `HT`!), legal floor (`-25%` / `-20%` regime-aware) and excessive ceiling (`+20%`), hard **Art. 44 elimination alert** if recommended price falls outside corridor, realistic `prep_days`, software/service vs goods overhead (no blind physical transport tax). | Mathematically sound HT/TTC + explicit Art. 44 verdict gate. |
| **D8** | **Cashflow, Guarantees & Payment Calendar** | 8 | Caution provisoire (exact DH & `%` of estimation, flag if `> 2%`), caution définitive (`%` + constitution deadline: **20d vs 30d**), retenue de garantie (`%`, substitution allowed, **release aligned to actual warranty/réception définitive**), **Avance** (`Décret 2-14-272`!), billing cadence, split invoices/copies, penalty rate & cap (`1‰` vs `500 DH/j`; `8%` vs `10%`), `prix ferme` vs `révisable`, peak BFR. | Complete DAF-grade cash & guarantee schedule with zero date/unit drift. |
| **D9** | **Risk Register & Blocker Taxonomy** | 6 | Correct blocker types (`site_visit`, `sample`, `caution`, `certification`, `legal_anomaly`, `art44_elimination`, `spec_missing`, `lock_in`), severity calibrated to **actual business risk** (a standard 10k–30k DH caution is *not* a `NO_GO` blocker!). | Every real blocker typed accurately; zero false-alarm `NO_GO`s. |
| **D10** | **Competitive Intelligence & Comparables** | 6 | True semantic peers (not generic `"assistance technique"` / `"entretien"` keyword collisions), buyer history & incumbent profile, realistic bidder count, `mieux-disante` vs `moins-disante` bidding strategy, consortium partner suggestions. | Peers verified in same domain/scale or explicitly `"insufficient comparables"`. |
| **D11** | **Internal Consistency & Reconciliation** | 8 | Zero split-brain values between `decision.reasons`, `executive_summary`, `commercial_analysis`, `pricing_limits`, `buyer_requirements`, `open_questions`, `analysis_integrity`, and `ao_brief.decision`. `invariants_ok` MUST turn `False` on any mismatch. | 0 internal contradictions; integrity gate catches 100% of drifts. |
| **D12** | **Multi-Role Actionability & Agent Truth** | 6 | Accurate calendar vs **working days remaining**, actionable checklists for Pre-Sales, DG, and DAF, and **truthful conversational agent** (never parrots stale/unverified `NO_GO` without citing unreadable ZIP files). | Role-tailored clarity + honest uncertainty signaling. |

**Scoring Scale:** `85–100` = Production-Ready · `70–84` = Usable with Manual Review · `50–69` = Major Gaps (High Risk) · `< 50` = Unreliable / Unsafe for Decision.

---

## Part 2 — Multi-Profile Analytics Matrix ("What Should Be Visible vs. What Was There")

Different stakeholders make completely different decisions on the same AO. A single flat JSON summary fails all three profiles.

### 2.1 Pre-Sales / Bid Engineer (*Ingénieur Avant-Vente*)

| Required Analytics / Element | Why Needed | Actually Visible in Current v3.0 Output | Gap Severity |
|---|---|---|---|
| **Complete ZIP File Tree + Parse Status** (PDF, DOC, **XLSX**, scans, additifs, clarifications) | Know immediately if a rectified CPS, Excel BPDE, or Clarification N°1/N°2 was missed | `source_inventory` shows `page_count: null`, `completeness: "UNKNOWN"`, hides skipped `.xlsx` and unindexed PDFs | **CRITICAL** |
| **Technical Evaluation Matrix & Eliminatory Threshold** (`NT = (2C1+4C2)/6`, `NT ≥ 80/100`, `0 = éliminatoire`) | Allocate proposal writing effort to highest-weighted criteria & avoid instant elimination | **Completely absent** across all 4 auto v3.0 AOs | **CRITICAL** |
| **Key Team / CV Matrix** (Role, Diplôme, Years Exp, **Mandatory Certifications**: PMP, Talend, Qlik Sense, DevOps) | Check immediately if company/partners can staff the bid before spending days writing | **Completely absent** across all 4 auto v3.0 AOs | **CRITICAL** |
| **Technology / Editor Lock-In Alerts** (Gartner/Forrester DXP, Mettler Toledo, BREHM, Talend, Qlik, DMN metrology agrément) | Trigger immediate OEM/partner RFQs or early `NO-GO` | Missed Gartner/Forrester (`10001047944`), missed Talend/Qlik (`10001068769`); partial Mettler/BREHM (`10001058064`) | **CRITICAL** |
| **Mandatory Milestones Timeline** (Site visit date/address, QA cutoff, samples, opening, **true working days** incl. Moroccan holidays) | Missing a mandatory site visit (`20/11`, `23/12`) is automatic rejection | Site visit missed (`10001068769`) or mistyped `SAMPLE` (`10001058064`); `working_days_remaining` is raw calendar days (`44.5` vs `31–33`) | **HIGH** |
| **Full BPDE Table with Separated Verification Flags** (`qty_status` ≠ `pu_status`) | Prevent quoting wrong quantities or trusting AI unit-price guesses | `10001068769` missed `.xlsx`; `10001058064` showed `verified_manual` on AI-estimated rows; stale `"BPDE absent"` remained when resolved | **HIGH** |
| **Envelope / E-Signature / Format Compliance Checklist** (Enveloppe 1/2/3, Excel + PDF mandatory, Barid/valid cert, NDA Annexe 1, quarterly attestations) | Eliminate administrative disqualification under Arts. 28–30 & Arrêté 1692-23 | Generic 4-doc list on `10000978150`/`10001068769`; missed Excel+PDF dual rule, missed Loi 09-08 & Annexe 1 NDA | **HIGH** |
| **Draft Buyer Clarification Questions** (e.g., citing abrogated Décret 2-12-349, electronic vs physical envelope conflict) | De-risk ambiguities before QA cutoff | `clarifications_required: []` and `buyer_questions: []` on **all 4** auto v3.0 AOs | **MEDIUM** |

### 2.2 DG / CEO (*Directeur Général*)

| Required Analytics / Element | Why Needed | Actually Visible in Current v3.0 Output | Gap Severity |
|---|---|---|---|
| **Single, Uncontradicted Executive Verdict** (`GO` / `GO_CONDITIONAL` / `STUDY` / `NO_GO`) with *real* rationale | Fast, trustworthy Go/No-Go arbitration | Split-brain verdicts (`ao_brief: STUDY` vs `result_json: GO_WITH_CONDITIONS` on `10001047944`), verdict flip across identical runs (`10000978150`), false `NO_GO` (`10001068769`) | **CRITICAL** |
| **1-Year vs Multi-Year Contract Value** (e.g. `1 an reconductible 3 ans`) | Strategic revenue sizing & account priority | Only 1-year value shown (`524,894 DH` vs **1.57M–1.69M DH** 3-year potential on `10001058064`) | **HIGH** |
| **True Strategic & Legal Framing** (`AOOI` international, `AMI` shortlist vs priced bid, conflict-of-interest downstream ban, partner/consortium requirement) | Avoid bidding alone when ineligible or entering a conflict-of-interest trap | Only external brief (`10001060294`) caught AMI/AFD/groupement/COI; auto v3.0 missed `AOOI` on `10001047944` & `10000978150` | **CRITICAL** |
| **Realistic Win Strategy Tied to Real Award Mode** (`moins-disante` vs `mieux-disante` vs weighted) | Decides price-war vs quality-differentiation posture | **Inverted** on `10001058064` (said `Mieux-disante` instead of `moins disante`!) | **CRITICAL** |
| **Credible Competitor & Comparable Benchmark** (same-domain awards, incumbents, real bidder count) | Decide whether the bid is winnable or locked by an incumbent | Irrelevant collisions (`ISO 27001`, `data governance`, `geoportal`) at 74–89% similarity on `10001047944` & `10001058064`; empty on others | **HIGH** |
| **Realistic Bid Effort & Opportunity Cost** (`prep_days`, OEM negotiations, executive time, `EV` vs cost) | Resource allocation across competing tenders | Hardcoded `0.25 j` (2 hours!) on a **5.74M DH AOOI** (`10001047944`), distorting ROI | **HIGH** |
| **Confidence & Data Completeness Banner** (`"Only 11.9% of DCE read — DO NOT approve bid yet"`) | Know when AI output is a partial draft vs a complete audit | `analysis_limitations: []` and `invariants_ok: true` on **every single broken AO**, plus `confidence: MEDIUM` on an 8.5%-read AO! | **CRITICAL** |

### 2.3 DAF / CFO (*Directeur Administratif et Financier*)

| Required Analytics / Element | Why Needed | Actually Visible in Current v3.0 Output | Gap Severity |
|---|---|---|---|
| **Single Reconciled Financial Block** (Buyer Est. HT/TTC, Full Cost HT, Target Price HT/TTC, Margin, Break-Even) | Zero tolerance for conflicting numbers in CFO sign-off | **6.05× drift** (`6,038,478` vs `997,863 DH`) on `10001047944`; **71.5k DH drift** on `10001058064`; `TTC` copied into `HT max` on `10000978150` & `10001068769` | **CRITICAL** |
| **Art. 44 Elimination Corridor Alert** (Abnormally Low `-25%` / Excessive `+20%` — **hard gate!**) | Submitting `-82.6%` or `+57.7%` guarantees automatic rejection | **Zero alerts** when `-82.6%` (`10001047944`), `+48.7%` (`10000978150`), or `+57.7%` (`10001068769`)! | **CRITICAL** |
| **FX Exposure & Currency Reconciliation** (EUR vs MAD rate & date, e.g., AFD `234,000 € HT`) | Prevent 10–20% budget mismatch on foreign-currency tenders | `10001060294` DB kept stale `2,563,213 DH TTC` vs Clarification N°1 `234,000 € HT` (`~3.09M DH TTC`) | **HIGH** |
| **Complete Guarantee & Collateral Exposure** (Caution prov. DH & `%`, flag `> 2%`, Caution déf. `%` & **20d vs 30d deadline**, Retenue 7% + caution substitution, **per-item warranty duration**) | Bank credit-line planning & exact collateral release dates | 10k–30k cautions mislabeled `NO_GO` blockers; `10001058064` `>2%` (2.48%) unflagged & 36-mo vs 12-mo warranty collapsed; `10001068769` 20-day deadline missed | **HIGH** |
| **Avance Clause (`Décret 2-14-272`) & Repayment Schedule** (10% advance, 20% recovery, 80% full repayment) | Cuts peak BFR substantially on multi-million contracts | **Missed** on `10001047944` even though explicitly stated in CPS p. 11 | **HIGH** |
| **Exact Penalty Exposure** (Rate/day, cap `8%` vs `10%`, **max MAD at risk**) | Downside stress-test & SLA pricing buffer | `penalties: null` on `10001047944` (real: `1‰/j`, cap 10% = **573.6k DH**!), missed `8%` cap on `10001068769` | **HIGH** |
| **Billing Mechanics, Price Nature & Tax/RAS** (`prix ferme` vs `révisable`, split invoices/copies, PV/attachement, **non-resident RAS**, TVA rate validation) | Working capital accuracy & invoicing compliance | `price_nature: "unknown"` on `10001047944`; missed 2-invoice/3-copy rule on `10001058064`; missed `RAS` on AOOIs; 3% goods transport overhead on pure IT services | **HIGH** |
| **Reconciled Cashflow & Peak BFR** (Base vs Stress + Retenue release aligned to **real** warranty/réception définitive) | Treasury & overdraft sizing | `10001058064` released 7% retenue at day 450 despite reporting 36-mo warranty; `10001047944` peak BFR computed on wrong 640k cost instead of 5.7M project | **HIGH** |

### 2.4 Bonus Profile — Legal / Juriste & Compliance Officer
Missing today across auto v3.0: detection of **abrogated legal citations** (`Décret 2-12-349` in `10001068769`), **CCAG mismatch** (`CCAG-EMO` vs `CCAG-T`), **Loi 09-08 / CNDP & quarterly NDAs** (`10001047944`), **internal vs portal submission contradictions** (physical envelope phrasing inside an electronic SDL RC in `10001058064`), **Art. 151 subcontracting cap (50%, Moroccan SMEs)**, and **donor-rule precedence** (AFD Directives overriding Décret 2-22-431 in `10001060294`).

---

## Part 3 — Detail-by-Detail Forensic Audit of the Last 5 Analyzed AOs

### AO #1 — `10001047944` | ADII / Administration des Douanes et Impôts Indirects (`97/2026`)
- **Object:** *Assistance technique pour le développement et la mise en œuvre des nouveaux portails Internet et Intranet de l'ADII (lot unique)*
- **Status / Deadline:** Active · `2027-02-10 10:00` (45 calendar days / ~33 weekdays excl. holidays)
- **DCE Archive:** `tender_10001047944.zip` (1.10 MB · 4 files: Avis AR `.doc`, Avis FR `.doc`, `CPS_Refonte_Portails_V3.pdf` 28 pp., `RC_Refonte_Portails V3.pdf` 24 pp.) · `extracted.txt` = **268,439 chars** · `dce_chunks` = **251 chunks** (258,804 chars, real page numbers `1..25` / `1..24`, **12 vision-fallback chunks** on RC).
- **Run Metadata:** `2026-12-27 21:13:17 UTC` · `gemini-3.5-flash-lite` · `in=27,280 / out=2,342` (Stage 1 + Stage 2 combined ≈ ~32k chars read = **11.9% of DCE; 88.1% unseen!**) · latency `6.99s` · cost `$0.00367`. Manual BPDE overrides entered at `21:49–21:56 UTC` (`BPDE-P1: 165k`, `BPDE-P2: 125k`, `BPDE-P3: 100×3,500 = 350k`, total **640,000 DH HT**).
- **Audit Score:** **39.4 / 100** *(D1: 2.5 · D2: 4.0 · D3: 2.5 · D4: 1.0 · D5: 1.0 · D6: 4.0 · D7: 1.0 · D8: 3.0 · D9: 1.0 · D10: 1.0 · D11: 1.0 · D12: 2.0)*

#### Fact-by-Fact Challenge (Real DCE vs. AI Extraction)

| Field / Clause | Ground Truth in Source DCE | What AI Generated | Verdict |
|---|---|---|---|
| **Procedure** | `Appel d'Offres Ouvert International (AOOI)` + `CCAG-EMO` (`Avis FR`, `CPS p.17557`) | `APPEL_OFFRES` (national/international missed; `CCAG-EMO` missed) | **MISS** |
| **Estimation MO** | `5,736,000.00 DH TTC` (`4,780,000 HT`) (`Avis FR @2111`) | `5,736,000 DH TTC` (`4,780,000 HT`) in `pricing_limits` & `opportunity` *(but `tenders.estimation_mad = None`!)* | **OK (partial DB drift)** |
| **Recommended Price** | Corridor `4,302,000` – `6,883,200 DH TTC` | `executive_summary`: **`997,863.38 DH TTC`** (`-82.6%`!) · `decision.reasons`: **`6 038 478 DH TTC`** · `ao_brief`: **`STUDY`** vs `decision.verdict`: **`GO_WITH_CONDITIONS`** | **HALLUCINATION / 6.05× SPLIT-BRAIN** |
| **Art. 44 Status** | `997,863 DH` is **-82.6% below estimation** → mandatory abnormal-price justification / elimination risk | `profitability_status: "VIABLE"`, `risk_register: []`, `analysis_integrity.invariants_ok: true` | **CRITICAL MISS** |
| **Enterprise DXP Lock-In** | `CPS Art. 31, p. 14 (@71303)`: *"solution Entreprise Edition... recommandée par un cabinet international tel que **Gartner et Forester** en tant que fournisseurs de plates-formes d'expérience numérique"* | **Completely absent** — never warned user why 640k HT manual quote is ~9× below a 5.74M DH DXP project! | **CRITICAL MISS** |
| **Scoring Formula & Eliminatory Threshold** | `RC pp. 12–18 (@205015, @226615)`: `NT = (2×C1 + 4×C2) / 6`, **`NT < 80` = éliminatoire**, **`0` on any C1 axis = éliminatoire** | **Completely absent** | **CRITICAL MISS** |
| **Team / CVs** | `RC (@181702, @216787)`: 6 profiles (`Chef de projet` Bac+5/8y/PMP 20 pts, `Solutions Architect` Bac+5/5y/cert 10 pts, `Ingénieur DevOps` 10 pts, `Développeurs`, `Testeurs`) | **Completely absent** | **CRITICAL MISS** |
| **Penalties** | `CPS Art. 19, p. 10 (@46719)`: **`1/1000` per calendar day, capped at `10%`** (up to **573,600 DH**) | `opportunity.penalties: null`, `penalty_per_day_mad: null` (cap `10.0%` only) | **MISS** |
| **Execution Duration** | `CPS (@28485)`: **`6 mois pour chacun des 2 portails`** | `contract_duration: null`, `delivery_deadline: null` | **MISS** |
| **Price Nature** | `CPS (@29507)`: **`prix ferme`** | `price_nature: "unknown"` | **MISS** |
| **Advance (`Avance`)** | `CPS (@55684)`: **`Décret n° 2-14-272`**, 20% recovery/acompte, full repayment at 80% | **Completely absent** in `payment_calendar` | **MISS** |
| **Security / CNDP / NDA** | `CPS p. 11 (@52000)`: **`Loi 09-08`**, Annexe 1 NDA signed by every team member, **quarterly security attestation** | **Completely absent** | **MISS** |
| **Subcontracting / RAS** | `CPS (@36393)`: **50% cap**, Moroccan SMEs, Art. 151 · `@31307`: **non-resident withholding tax (RAS)** | **Completely absent** | **MISS** |
| **Guarantees** | Caution prov. `60,000 DH` (`1.05%`), déf. `3%` (30d), retenue `7%` (10%/acompte), warranty `12 mois` | Captured accurately in `pricing_limits`! | **OK** |
| **Time & Effort** | Dec 27 → Feb 10 = **45 calendar days (~33 weekdays / ~31 Moroccan workdays)**; complex 5.74M AOOI | `working_days_remaining: 44.5`, `preparation_days_required: 0.25` (2 hours!) | **WRONG / ABSURD** |
| **Comparables** | True peers: large enterprise DXP/portal dev (>3M DH) | Matched `3/2026` Data Governance (`1.3M`, INETUM, 88.8%), `76/2026` ISO 27001 (`614k`, NEARSECURE, 84.1%), `21/2025/ANDA` Geoportal (`320k`, 74.0%) | **HALLUCINATED RELEVANCE** |
| **Internal Integrity** | Consistent counts & flags | `"lever 3 condition(s)"` vs **2** listed; `missing_specifications: ["BPDE", "additif"]` & `open_questions: ["BPDE", "additif"]` while `bpde_resolved: true` | **CONTRADICTION** |

**Why it hallucinated & missed:**
1. **`ao_input_chars = 24,000` (floored to `32,000`)** cut off `CPS` at page ~6 (~char 32k out of 268k), rendering **Art. 19 penalties (`@46k`), Loi 09-08 (`@52k`), Avance (`@55k`), Art. 31 Gartner DXP (`@71k`), and the entire RC scoring grid (`@205k–@227k`) invisible** to Gemini Stage 1!
2. **`reconcile.py:291–307`** froze the stale `6 038 478 DH TTC` string inside `decision.reasons` when manual BPDE quotes pushed `sell_ttc` below `legal_low_ttc` (`in_corridor` turned `False`, skipping the refresh block!).
3. **`economics.py:193`** lacks any Art. 44 corridor guard (`sell_ttc < legal_low_ttc` or `sell_ttc > legal_ceiling_ttc`).
4. **`report_builder.py:364`** writes raw calendar `days_left` into `"working_days_remaining"`.
5. **Note on `bpde_lines`:** The user manually entered `640k DH HT` quotes (missing DXP license cost entirely!) — because the AI never warned about the Gartner/Forrester DXP mandate, **human-in-the-loop anchoring amplified the error into an unflagged -82.6% bid.**

---

### AO #2 — `10001058064` | Casablanca Prestations S.A. (`22/2026`)
- **Object:** *Entretien et maintenance des ponts bascules électroniques (Marché de Gros & Entrepôts Frigorifiques de Casablanca)*
- **Status / Deadline:** **Closed** · `2026-12-02 10:00` (used for Dec 27 iterative testing: **6 runs**)
- **DCE Archive:** `tender_10001058064.zip` (7.63 MB · 4 PDFs: Avis AR, Avis FR, CPS, RC) · `extracted.txt` = **60,039 chars** · `dce_chunks` = **59 chunks** (68,505 chars, **all stamped `p.1-1`!**).
- **Run History (Unstable Production Behavior!):**
  - `18:36:14` `POST_MORTEM` (`conf=HIGH`, `in=8,436`)
  - `19:04:07` `NO_GO` (`conf=MEDIUM`, `exec_ttc=110,902.81`, `est_ttc=None`, `bpde_n=0`)
  - `19:07:38` `NO_GO` (`conf=LOW`, `exec_ttc=85,670.04` — **6.6× under estimation!**, `bpde_n=0`)
  - `19:23:33` **`ERROR: JSONDecodeError` (line 78)**
  - `19:28:06` `NO_GO` (`conf=LOW`, `exec_ttc=90,462.04`, `bpde_n=1`)
  - `19:33:32` `NO_GO` (`conf=LOW`, **`exec_ttc=524,893.73`**, **`bpde_n=11`** — **5.8× jump in 5 minutes!**)
- **Audit Score:** **53.0 / 100** *(D1: 3.5 · D2: 2.0 · D3: 3.0 · D4: 3.0 · D5: 2.5 · D6: 3.5 · D7: 2.5 · D8: 3.0 · D9: 2.5 · D10: 1.5 · D11: 1.5 · D12: 2.5)*

#### Fact-by-Fact Challenge (Real DCE vs. Latest Run `19:33:32`)

| Field / Clause | Ground Truth in Source DCE | What AI Generated | Verdict |
|---|---|---|---|
| **Award Mode** | `RC (@49969)`: **`"offre financière la moins disante"`** | **`"award_mode": "mieux_disante"`** · **`"Mieux-disante : cibler autour du prix de référence"`** | **CRITICAL HALLUCINATION (INVERTED STRATEGY)** |
| **Recommended Price** | Corridor `422,910` – `676,656 DH TTC` (est. `563,880`) | `executive_summary`: **`524,893.73 DH TTC`** · `decision.reasons`: **`453 366 DH TTC`** | **SPLIT-BRAIN (-71,528 DH)** |
| **Legal Regime** | Internal SDL (`Règlement des marchés de Casablanca Prestations SA`) | Detected `internal_sdl` correctly! | **OK** |
| **Caution Provisoire** | `14,000 DH` (**`2.48%`** of 563,880 — above standard 2% ceiling, allowed under SDL) | Captured `14,000 DH (2.48%)` — **did not flag >2% anomaly** | **PARTIAL** |
| **Contract Duration & Total Value** | `1 an`, reconductible up to `3 ans` (~`1.57M–1.69M DH TTC` total) | Duration extracted; **`estimated_contract_value` shows 1 yr only (`524,894 DH`)** | **PARTIAL** |
| **Warranty vs Retenue Release** | `CPS Art. 10 (@10160)`: **3 yrs** on Kit indicateur (Mettler Toledo), **1 yr** on cells (BREHM) & pèse-palettes; Retenue `7%` | Collapsed into blanket **`Garantie technique 36 mois`**, **yet** `payment_calendar` releases 7% retenue at **`day 450` (~15 mo)**! | **INTERNAL CONTRADICTION** |
| **Billing Mechanics** | `CPS Art. 13`: **Semi-annual**, **2 separate invoices in 3 copies each** (Marché de Gros + Entrepôts Frigo) + **PV de réception & attachement** | `payment_days: 180` captured; **missed mandatory 2-invoice / 3-copy split & PV/attachement** | **PARTIAL** |
| **Mandatory Site Visit Blocker** | Mandatory `visite des lieux` on `20/11/2026` | `RSK-01`: **`category: "SAMPLE"`**, `type: "sample"` | **WRONG TAXONOMY** |
| **Metrology Agrément** | Accredited body (`organisme agréé`) for annual calibration/poinçonnage (DMN / Law 2-79 context) | Flagged `RSK-02` generically without naming Moroccan authority | **PARTIAL** |
| **BPDE (2 tables, 11 lines)** | `BPDE01` (4 lines) + `BPDE02` (7 lines); OCR dropped qty on P1/P4/P7 | Vision/manual recovered all **11 lines** — **but** labels AI-estimated rows as `qty_ocr_status: "verified_manual"` alongside `verified_source: "ai_estimate"` | **UX MISLEADING** |
| **Submission Route Contradiction** | `Avis`: electronic portal *vs* `RC (@43701)`: *"pli cacheté contenant deux enveloppes distinctes"* (SDL template relic) | Reported `ELECTRONIC` without flagging internal RC phrasing mismatch | **MISS** |
| **Comparables** | Weighbridge / industrial metrology maintenance | Matched `IFRANE ouvrages` (`1.01M`) & `Douanes Marrakech electrical` (`229k`) at `74%` | **NOISE** |

**Why it hallucinated & missed:**
1. **`pricing_limits.py:750–753`** silently defaults `award_mode` to `"mieux_disante"` whenever Stage 1 misses the clause (RC `@49,969` was truncated past the 32,000-char input budget!).
2. **`prompts.py:36`** blocker enum omits `"site_visit"`, forcing Gemini to shove site visit into `"sample"`.
3. **`reconcile.py:291–307`** left `453 366 DH TTC` frozen in `decision.reasons` when the BPDE rollup shifted `recommended_price_ttc` to `524,893.73 DH`.
4. **Chunk page metadata lost** (`p.1-1` across all 59 chunks) because `extracted.txt` lacked `--- Page N ---` markers.

---

### AO #3 — `10000978150` | MIATNRA — Ministère de l'IA & Transformation Numérique (`08/2026/MIATNRA`)
- **Object:** *Mise en place de la plateforme de mesure de la maturité numérique des registres administratifs des organismes publics*
- **Status / Deadline:** **Active** · `2027-01-19 10:00`
- **DCE Archive:** `tender_10000978150.zip` (**48.73 MB** · 6 PDFs: `AE`, `Avis ar`, `Avis fr`, **`cps.pdf` 34.5 MB**, `DH`, **`rc.pdf` 15.5 MB**) · `extracted.txt` = **92,190 chars** · `dce_chunks` = **ONLY 8 chunks (7,801 chars = 8.5%!)** across `AE`, `Avis ar`, `Avis fr` — **`cps.pdf`, `rc.pdf`, and `DH` = 0 chunks indexed!**
- **Run History (Non-Deterministic Flip!):**
  - `2026-12-22 00:42:10`: `in=2,007 / out=480` → **`NO_GO`** (`exec_ttc = 2,927,298.62 DH`)
  - `2026-12-22 13:54:22`: `in=2,093 / out=499` → **`GO_WITH_CONDITIONS`** (`exec_ttc = 2,855,342.46 DH`, **`confidence: MEDIUM`**!)
- **Audit Score:** **19.6 / 100** *(D1: 1.0 · D2: 1.0 · D3: 1.5 · D4: 0.5 · D5: 0.5 · D6: 0.5 · D7: 0.5 · D8: 1.0 · D9: 1.5 · D10: 1.0 · D11: 2.0 · D12: 1.5)*

#### Fact-by-Fact Challenge (Real DCE vs. Latest Run `13:54:22`)

| Field / Clause | Ground Truth in Source DCE | What AI Generated | Verdict |
|---|---|---|---|
| **Tender Category** | IT Software Platform / Intellectual Service (`CCAG-EMO`) | Agent thread header: **`(Produit / Fournitures)`** | **HALLUCINATION** |
| **Estimation MO** | `Avis FR (@6401)`: **`1,920,000.00 DH TTC`** | `opportunity.estimated_amount_ttc: null` · **`pu_ht_max: 1,920,000.00`** (copied TTC into HT max!) | **CRITICAL HALLUCINATION** |
| **Recommended Price & Art. 44** | Corridor `1,440,000` – `2,304,000 DH TTC` | **`2,855,342.46 DH TTC` (+48.7% above estimation!)** → instant Art. 44 excessive-offer rejection! | **CRITICAL FAILURE** |
| **Procedure / International** | **`AOOI`** (International) + non-resident **`RAS`** (`CPS p.11 @34070`) | `APPEL_OFFRES`; no `AOOI`, no `RAS`, `submission_route: UNKNOWN` | **MISS** |
| **Duration & Price Nature** | `CPS (@23657)`: **`10 mois`** · `@25500`: **`prix global`** | `contract_duration: null`, `delivery_deadline: null`, `price_nature` absent | **MISS** |
| **Guarantees & Penalties** | Caution prov. `30,000 DH` (`1.56%`), déf. `3%`, retenue `7%`, penalties **`1‰/j` (OCR misread as `(1%)`!), cap `10%`** | `guarantee_conditions: null`, `penalties: null`; labeled **30k DH caution as `main_risk`!** | **SEVERE MISS + WRONG RISK** |
| **Technical Evaluation** | `RC (@80307)`: **`Note technique globale (NT/100)`** with 2 criteria | **Completely absent** (`rc.pdf` never read!) | **CRITICAL MISS** |
| **Submission Docs** | Full Ministry AOOI administrative + technical + financial dossier (~15–20 docs) | **`submission_documents: 4`** | **SEVERE MISS** |
| **Data Completeness Honesty** | 91.5% of DCE unseen (`cps.pdf` + `rc.pdf` missing from chunks) | `analysis_limitations: []`, `confidence: "MEDIUM"` | **FALSE CONFIDENCE** |

**Why it hallucinated & missed:**
1. The Dec 22 indexer capped `dce_chunks` at **8 chunks** (~9,600 chars), completely excluding `cps.pdf` (34 MB) and `rc.pdf` (15 MB) — leaving `Stage 1` reading just **2,093 tokens** (`AE` + `Avis`).
2. With zero structured estimation populated in `ao_details`, Stage 2 **saw `1.920.000,00 DH TTC` inside `Avis FR` and anchored `pu_ht_max = 1,920,000` (conflating TTC with HT cost)**, then added overhead + 25% margin → `2.86M DH TTC` (+48.7% excessive)!
3. Running `temperature = 0.2` with `thinking_budget = 0` caused identical-input verdict instability (`NO_GO` → `GO_WITH_CONDITIONS`).
4. OCR misread `1‰` (*un pour mille*) as **`1%`** (*un pour cent* — a **10× penalty error** waiting to happen when parsed!).

---

### AO #4 — `10001068769` | Cour des Comptes (`17/2026`)
- **Object:** *Maintenance des solutions et renouvellement des licences d'analyse et d'intégration des données + acquisition d'une solution de gouvernance des données*
- **Status / Deadline:** **Closed** · `2026-12-25 11:00` (with **19-message Darija/French `agent_thread`**!)
- **DCE Archive:** `tender_10001068769.zip` (9.50 MB · 5 files: `AVIS AR`, `AVIS FR`, `RC AOON 17-2026.pdf`, **`CPS RECTIFIE AOON N°17-2026.pdf` 9.06 MB**, **`BP A REMPLIR AOON N°17 2026.xlsx` 14 KB**) · `extracted.txt` = **66,310 chars** · `dce_chunks` = **ONLY 8 chunks (9,600 chars = 14.5%)** from **`RC` ONLY** — **`CPS RECTIFIE`, `AVIS FR`, `AVIS AR`, and `BPDE.xlsx` = 0 chunks!**
- **Run Metadata:** `2026-12-22 00:39:35 UTC` · `gemini-3.5-flash-lite` · `in=1,823 / out=630` · verdict **`NO_GO` (P4)** · `confidence: MEDIUM`.
- **Audit Score:** **15.0 / 100** *(D1: 0.5 · D2: 1.0 · D3: 1.0 · D4: 0.5 · D5: 0.5 · D6: 0.0 · D7: 0.5 · D8: 1.0 · D9: 1.0 · D10: 0.5 · D11: 2.0 · D12: 1.0)*

#### Fact-by-Fact Challenge (Real DCE vs. AI Extraction + Agent Thread)

| Field / Clause | Ground Truth in Source DCE | What AI Generated | Verdict |
|---|---|---|---|
| **BPDE Presence** | **`BP A REMPLIR AOON N°17 2026.xlsx`** inside ZIP + mandatory dual Excel+PDF rule (`RC @31388`) | **`"BPDE absent des pièces lues"`** → killed AO as **`NO_GO`!** | **CRITICAL FALSE `NO_GO`** |
| **Named Software Editors** | `RC (@21893)`: **`Talend Data Integration`**, **`Qlik Sense`**, **`Qlik Sense System Administrator`** (editor certificates mandatory!) | **Completely absent** — zero mention of Talend or Qlik Sense anywhere! | **CRITICAL MISS** |
| **Key Team / Scoring** | `RC (@20275, @21394, @22584)`: **`Chef de projet` Ingénieur/Bac+5, 10 ans, `PMP`**; certified Integration/BI engineers; technical grid (OCR shows `0 à 280 points`) | **Completely absent** | **CRITICAL MISS** |
| **Mandatory Site Visit** | `RC Art. 7 (@7995)`: **Site visit + meeting on `23/12/2026`** (2 days before deadline!) | **Completely absent** | **CRITICAL MISS** |
| **Buyer Legal Anomaly** | `RC Art. 7 (@7995)`: Buyer cites **abrogated `décret n° 2-12-349`** instead of `2-22-431`! | **Completely absent** | **LEGAL MISS** |
| **Estimation MO** | `Avis FR (@30565)` & `Avis AR (@28733)`: **`509,400.00 DH TTC`** | `opportunity.estimated_amount_ttc: null` · **`pu_ht_max: 509,400.00`** (TTC copied into HT max!) | **CRITICAL HALLUCINATION** |
| **Recommended Price & Art. 44** | Corridor `382,050` – `611,280 DH TTC` | **`803,322.73 DH TTC` (+57.7% above estimation!)** → instant Art. 44 elimination! | **CRITICAL FAILURE** |
| **CCAG, Guarantees & Penalties** | `CPS (@37292, @56409, @57269)`: **`CCAG-T`**, Caution déf. **`3%` (within `20 days`!)**, Retenue `7%` (Art. 64), Penalties **`1‰/j` capped at `8%` (NOT 10%!)** | `guarantee_conditions: null`, `penalties: null`; labeled **10,000 DH caution (`1.96%`) as `RSK-01 HIGH / NO_GO`!** | **SEVERE MISS + WRONG RISK** |
| **Conversational Agent Behavior** | User asked in Darija/French: *"علاش كتب نو اكتي / Pourquoi vous écrivez écarté?"* | Agent **blindly repeated the false `NO_GO`** (*"السبب الرئيسي هو أن BPDE ماكاينش فالوثائق اللي تقراو"*) without ever noticing `.xlsx` or unread `CPS RECTIFIE`! | **TRUST FAILURE** |

**Why it hallucinated & missed:**
1. **`src/scraper/attachment_worker.py` has ZERO `.xlsx`/`.xls` extraction code!** So `BP A REMPLIR AOON N°17 2026.xlsx` was silently ignored.
2. **8-chunk cap** stopped indexing halfway through `RC` (`9,600 chars`), dropping `CPS RECTIFIE` and `Avis FR/AR`.
3. **TTC-as-HT confusion** pushed the AI price to `+57.7%` above the buyer's estimation.
4. **Live user impact confirmed:** The `agent_threads` log shows a real user confused by the bogus `NO_GO`, and the agent reinforced the false premise instead of disclosing incomplete reading.

---

### AO #5 — `10001060294` | DRPE / Agence Française de Développement (`06/2026/DRPE`)
- **Object:** *Assistance technique à la conception d'un réseau de suivi de la qualité de l'eau (deux cours d'eau & deux nappes souterraines avec télérelève)*
- **Status / Deadline:** **Closed** · `2026-12-18 16:00`
- **DCE Archive:** `tender_10001060294.zip` (5.04 MB · 4 PDFs: `AVIS AMI AFD DRPE 2026.pdf`, `AMI MODIFI2 ET SCANE_0001.pdf`, **`note de clarification N1.pdf`**, **`Note de clarification N 2.pdf`**) · `extracted.txt` = **39,956 chars** · `dce_chunks` = **ONLY 8 chunks (8,458 chars = 21.2%)** — **both Clarification N°1 and N°2 completely absent from `dce_chunks`!**
- **Analysis Source:** External/manual rich brief (`ao_brief.json`, `30,501 chars`, saved by `admin@bergag.ma` on Dec 12 — **0 runs in `ai_analysis_runs`**).
- **Audit Score:** **60.8 / 100** *(D1: 2.0 · D2: 1.5 · D3: 4.0 · D4: 3.5 · D5: 3.5 · D6: 4.0 · D7: 3.0 · D8: 2.0 · D9: 3.5 · D10: 3.0 · D11: 2.5 · D12: 3.0)*

#### Fact-by-Fact Challenge (Real DCE vs. DB + External Brief)

| Field / Clause | Ground Truth in Source DCE | Platform DB / External Brief | Verdict |
|---|---|---|---|
| **Procedure Type** | **AMI** (Avis à Manifestation d'Intérêt) financed by **AFD** (`Directives AFD`, NOT `Décret 2-22-431`!) | **DB:** wrongly labeled **`AOO`** · **Brief:** correctly identified **`AMI` + AFD Directives**! | **DB ERROR / BRIEF OK** |
| **Budget / FX Conversion** | `Clarification N°1 Q2 (@34300)`: **`234 000 € HT`** (indicative, non-binding) | **DB:** `2,563,213.00 DH TTC` (stale!) · **Brief:** flagged `234k € HT ≈ 2,574,000 DH HT / 3,088,800 DH TTC` — **but** reverted to `2,563,213 DH` in Section 3.E threshold table! | **INTERNAL INCONSISTENCY** |
| **No Financial Offer at AMI** | `Clarification N°1 Q3`: No TdR, no CVs, **no price offer** at AMI stage; shortlisted top 6 receive DP | **Brief:** correctly instructed *do NOT submit price offer!* | **OK (Brief benchmark win!)** |
| **Clarification N°1 & N°2 Indexing** | Q1 (international + AFD Annex 1 verbatim), Q4 (**≥ 2 countries incl. ≥ 1 OECD country**), **N°2 (non-OECD eligibility)** | **`dce_chunks`: 0 chunks from BOTH Clarifications!** Brief relied on manual paste and warned ~44% of AMI PDF was truncated | **INDEXING MISS** |
| **Conflict of Interest & Consortium** | AMI p. 3: downstream exclusion for COI; groupement allowed/needed | **Brief:** clearly caught COI trap + proposed consortium | **OK** |
| **Verdict Flattening** | Prose: **`NO-GO individuel`** vs **`GO conditionnel en groupement`** | `ao_brief.decision`: flat **`NO-GO`** (hiding the conditional consortium opportunity!) | **UX FLATTENING** |

**Key takeaway from AO #5:** The external frontier-model brief (`60.8/100`) dramatically outperformed `gemini-3.5-flash-lite` v3.0 (`15–53/100`) on **legal nuance, donor regime recognition, and avoiding absurd pricing/verdicts** — yet **still failed** where upstream ingestion/DB bugs (`AOO` label, stale `2.56M DH`, dropped Clarification PDFs, binary `NO-GO` UI slot) corrupted its ground truth!

---

## Part 4 — Cross-Cutting Root Cause Analysis

Every failure observed above maps directly to **10 concrete defects** in code, configuration, or architecture:

| # | Root Cause Category | Exact Location | Mechanism / Why It Produces Misses or Hallucinations | Impacted AOs |
|---:|---|---|---|---|
| **RC1** | **Severe DCE Input Truncation** | `ai_runtime_config.ao_input_chars = 24000` · `src/engine/v3/pipeline.py:250` (`max(32000, cfg_in)`) | Slices off **46.7%–88.1%** of AO text. Stage 1 literally never sees `CPS Art. 19–31`, `RC` scoring grids, `moins-disante`, or `Talend/Qlik`. | #1, #2 |
| **RC2** | **Legacy 8-Chunk Indexing Cap** | Dec 22 indexer (fixed partially before Dec 27 for #1/#2; see `dce_store.py:271` `24`) | Dropped entire `CPS`, `RC`, `Avis`, and `Clarification` PDFs (`8 × 1,200 = 9,600 chars`), starving retrieval, grounding, and the chat agent. | #3, #4, #5 |
| **RC3** | **Missing `.xlsx`/`.xls` Extraction** | `src/scraper/attachment_worker.py` (no Excel parser!) | Mandatory Excel BPDE files vanish completely from `extracted.txt`, `dce_chunks`, and LLM payloads — causing false `NO_GO` verdicts. | #4 |
| **RC4** | **Split-Brain Reconciliation & Blind Integrity Gate** | `src/engine/v3/reconcile.py:291–307` & `validate_report_invariants()` | Stale `"Prix recommandé (X DH TTC)"` text in `decision.reasons` is only replaced when `in_corridor == True`. When a reprice falls *outside* the corridor, stale text persists forever while `invariants_ok` falsely stamps `True`! Also leaves `"BPDE"` in `missing_specifications`/`open_questions` and miscounts `"lever 3 condition(s)"`. | #1, #2 |
| **RC5** | **Silent Default to `mieux_disante`** | `src/engine/v3/pricing_limits.py:750–753` · `src/models/ai_auto.py:72` | Whenever Stage 1 misses `award_mode` (due to truncation) and `ao_detail` lacks `"moins"`, code silently forces `"mieux_disante"` instead of `"unknown"`, inverting bid strategy. | #2 |
| **RC6** | **No Art. 44 Corridor Gate / TTC-as-HT Leak** | `src/engine/v3/economics.py:193–208` + Stage 2 prompt | Stage 2 reads `TTC` estimations from Avis text and plugs them into `pu_ht_max`. `economics.py` never flags or blocks `-82.6%` (`#1`), `+48.7%` (`#3`), or `+57.7%` (`#4`) bids! Also applies goods transport tax (`3%`) to pure IT services and sets `confidence="MEDIUM"` on 8.5%-read AOs. | #1, #3, #4 |
| **RC7** | **Schema & Taxonomy Gaps** | `src/engine/v3/prompts.py:36` · `src/engine/v3/report_builder.py:364` · `ai_auto.py:50` | Blocker `type` enum omits `site_visit` / `legal_anomaly` / `lock_in` (forces `SAMPLE`); `working_days_remaining` copies raw calendar `days_left`; `default_prep_days = 0.25` hardcodes 2h effort for 5.7M DH AOOIs; `bpde_lines` mixes `verified_manual` qty with `ai_estimate` price. | #1, #2, #3, #4 |
| **RC8** | **Lost Page Provenance & OCR Symbol Drift** | `extracted.txt` missing `--- Page N ---` markers (`#2–#5`) · OCR `1‰ → 1%` (`#3`) | Every chunk gets `page = 1`, breaking article/page citations; OCR symbol error creates a **10× penalty risk**. | #2, #3, #4, #5 |
| **RC9** | **Shallow Keyword Matching in Comparables** | `src/engine/award_similarity.py` (generic token overlap) | `"assistance technique"` / `"entretien"` match ISO 27001, data governance, and electrical work at 74–89% similarity across completely different industries & scales. | #1, #2 |
| **RC10** | **Model Tier & Non-Determinism** | `ai_runtime_config`: `gemini-3.5-flash-lite`, `thinking_budget=0`, `temp=0.2`, `max_out=3500/2200` | Lite zero-thinking model lacks legal/technical synthesis depth for multi-million AOs, hits `JSONDecodeError` truncation on complex BPDEs (`#2`), flips verdicts (`#3`), and causes the conversational agent to echo bogus `NO_GO`s (`#4`). | #1, #2, #3, #4 |

---

## Part 5 — Consolidated Scorecard & By-Profile Readiness

### 5.1 Weighted Score Matrix (0–5 per dimension → /100)

| Dimension (Weight) | #1 Douanes (`10001047944`) | #2 Casa Prest. (`10001058064`) | #3 MIATNRA (`10000978150`) | #4 Cour Comptes (`10001068769`) | #5 DRPE/AFD* (`10001060294`) | Avg (Auto v3) |
|---|---:|---:|---:|---:|---:|---:|
| D1 Ingestion Completeness (8%) | 2.5 | 3.5 | 1.0 | 0.5 | 2.0 | 1.9 |
| D2 Chunking, OCR & Pages (6%) | 4.0 | 2.0 | 1.0 | 1.0 | 1.5 | 2.0 |
| D3 Legal Regime & Procedure (10%) | 2.5 | 3.0 | 1.5 | 1.0 | 4.0 | 2.0 |
| D4 Tech Scope & Lock-Ins (10%) | 1.0 | 3.0 | 0.5 | 0.5 | 3.5 | 1.3 |
| D5 Eligibility, Team & Grid (10%) | 1.0 | 2.5 | 0.5 | 0.5 | 3.5 | 1.1 |
| D6 BPDE & Qty Extraction (10%) | 4.0 | 3.5 | 0.5 | 0.0 | 4.0 | 2.0 |
| D7 Pricing & Art. 44 Guards (12%) | 1.0 | 2.5 | 0.5 | 0.5 | 3.0 | 1.1 |
| D8 Cashflow & Guarantees (8%) | 3.0 | 3.0 | 1.0 | 1.0 | 2.0 | 2.0 |
| D9 Risks & Blocker Taxonomy (6%) | 1.0 | 2.5 | 1.5 | 1.0 | 3.5 | 1.5 |
| D10 Competition & Peers (6%) | 1.0 | 1.5 | 1.0 | 0.5 | 3.0 | 1.0 |
| D11 Internal Consistency (8%) | 1.0 | 1.5 | 2.0 | 2.0 | 2.5 | 1.6 |
| D12 Role UX & Agent Truth (6%) | 2.0 | 2.5 | 1.5 | 1.0 | 3.0 | 1.8 |
| **Weighted Total (/100)** | **39.4** | **53.0** | **19.6** | **15.0** | **60.8** | **31.8** |

*\*AO #5 uses an external frontier-LLM brief rather than the automated `gemini-3.5-flash-lite` v3.0 pipeline.*

### 5.2 Readiness Score by User Profile (Auto v3.0 Average)

| Profile | Current Score (/100) | Verdict | Primary Blocker |
|---|---:|---|---|
| **Pre-Sales / Bid Engineer** | **26 / 100** | Unsafe | Missing scoring grids, team/CV certifications, Gartner/Talend/Qlik lock-ins, site visits, `.xlsx` BPDE |
| **DG / CEO** | **32 / 100** | Unsafe | Split-brain/flipped verdicts, inverted `moins-disante` vs `mieux-disante`, false confidence on <15% read DCEs |
| **DAF / CFO** | **30 / 100** | Unsafe | Zero Art. 44 elimination alerts (-82.6% / +48.7% / +57.7%), TTC-as-HT bugs, missing `Avance`/penalties/RAS/split-billing |

---

## Part 6 — Prioritized Improvement Scope & Roadmap

### P0 — Critical Safety & Integrity Fixes (Target: **31.8 → 70+ / 100** · Est. 3–5 days)

| # | Fix Scope | Target Files | Acceptance Test / Invariant |
|---:|---|---|---|
| **P0-1** | **Unconditional Reconciliation & Real Invariant Gate:** Always regenerate `decision.reasons` price sentences (regardless of `in_corridor`), strip `"BPDE"` from `missing_specifications`/`open_questions` when `bpde_resolved == True`, sync condition count dynamically, sync `ao_brief.decision` with `decision.verdict`, and validate **all numeric quotes in prose match `executive_summary` ±1 DH**. | `src/engine/v3/reconcile.py` | Unit test: repricing `5.7M` AO to `997k` forces `invariants_ok=False` if stale text exists, and regenerates cleanly with `ART44_ABNORMALLY_LOW` blocker. |
| **P0-2** | **Hard Art. 44 Corridor Gate + TTC-to-HT Guard:** Flag `ABNORMALLY_LOW_RISK` (`< -25%` / regime threshold) and `EXCESSIVE_PRICE_RISK` (`> +20%`), downgrading `GO_WITH_CONDITIONS` → `STUDY` (never `VIABLE`!). Forbid Stage 2 from copying `estimation_ttc` into `pu_ht_max` (convert `÷ 1.20` explicitly). | `src/engine/v3/economics.py`, `src/engine/v3/prompts.py`, `src/engine/v3/pricing_limits.py` | Unit tests reproducing `#1 (-82.6%)`, `#3 (+48.7%)`, and `#4 (+57.7%)` MUST emit critical Art. 44 risks and block `GO`. |
| **P0-3** | **Never Silently Default `award_mode` to `mieux_disante`:** Return `"unknown"` with a mandatory verification alert when neither Stage 1 nor `ao_detail` explicitly quotes the award clause. | `src/engine/v3/pricing_limits.py:750–753` | Test on `10001058064` fixture extracts `"moins_disante"` (or `"unknown"` if stripped), never silent `"mieux_disante"`. |
| **P0-4** | **Add `.xlsx`/`.xls` Extraction & Full-File Re-Indexing:** Parse Excel BPDE sheets via `openpyxl` into structured rows + Markdown; verify **every ZIP member** is indexed in `dce_chunks` (remove legacy 8-chunk cap; re-index `#3`, `#4`, `#5`); emit hard warning + cap `confidence = "LOW"` if any ZIP file is unparsed or `< 80%` indexed. | `src/scraper/attachment_worker.py`, `src/engine/agent/dce_store.py`, backfill script | Fixture with `BP A REMPLIR.xlsx` extracts all rows and never emits `"BPDE absent"`. |
| **P0-5** | **Section-Targeted Full-DCE Retrieval for AOs (Kill 32k Truncation):** Instead of blind head-truncation at 32k chars, run a deterministic **section router** feeding Stage 1 targeted excerpts from `Avis` + `Additifs/Clarifications` + `CPS` (`Objet`, `Délai`, `Prix`, `Avance`, `Pénalités`, `Garantie`, `Paiement`, `Art. 31`, `BPDE`) + `RC` (`Visite`, `Dossier`, `Grille d'évaluation`, `Profils/CV`, `Phase 3`) — or raise AO input budget + enable Gemini context caching on the full DCE (for `> 500k DH` AOs). | `src/engine/v3/pipeline.py`, `src/engine/ai_runner.py`, `ai_runtime_config` | Regression check on `#1` & `#2` recovers `Gartner/Forrester`, `NT=(2C1+4C2)/6 ≥ 80`, `Art. 19 1‰`, `Avance`, and `moins disante` verbatim. |

### P1 — High-Value Role Analytics & Model Tiering (Target: **70 → 85+ / 100** · Est. 1–2 weeks)

| # | Fix Scope | Target Files | Outcome |
|---:|---|---|---|
| **P1-1** | **Value-Based Model Routing:** Route AOs `≥ 500,000 DH` (or all `AOO`/`AOOI`/`AMI`) to `gemini-3.6-flash` (or higher reasoning tier with `thinking_budget > 0`, `temp = 0.0`, `max_output_tokens >= 6000/4000`), keeping `flash-lite` only for small BDCs. | `src/models/ai_auto.py`, `src/engine/v3/pipeline.py` | Eliminates `JSONDecodeError`, verdict flips, and shallow misses on multi-million AOs at <$0.03–$0.08/AO. |
| **P1-2** | **Dedicated Extraction Blocks for Pre-Sales, DG & DAF:** Add structured fields for `evaluation_grid` (formula, eliminatory floor, criteria), `required_profiles` (role, diploma, exp, certifications), `tech_lock_ins` (OEM/Gartner/standards), `legal_anomalies` (abrogated `2-12-349`, envelope conflicts), `multi_year_value_ttc`, `advance_clause`, `billing_split_rules`, `non_resident_ras`, and `per_item_warranty`. | `src/engine/v3/schema.py`, `src/engine/v3/prompts.py`, `src/engine/v3/payment_calendar.py` | Turns reports into genuine role-tailored decision packs. |
| **P1-3** | **Fix Blocker Taxonomy, Calendar Math, Effort & Flag Separation:** Add `site_visit`, `legal_anomaly`, `lock_in`, `art44_elimination` to blocker enum; exclude weekends + Moroccan public holidays in `working_days_remaining`; scale `prep_days` by AO complexity/value (e.g., 5–15 days for AOOI > 2M DH); split `qty_source` vs `pu_source` in `bpde_lines`; align `retenue_release` with actual warranty/réception définitive. | `src/engine/v3/prompts.py`, `report_builder.py`, `economics.py`, `payment_calendar.py` | Eliminates misleading UI tags and false-alarm `NO_GO`s on 10k–30k DH cautions. |
| **P1-4** | **Preserve Page Provenance & Fix OCR Symbol Normalization:** Guarantee `--- Page N ---` markers across all extractors (`pdfplumber`, `fitz`, OCR) and add Moroccan procurement OCR sanity checks (`1%` vs `1‰` when preceded by *"un pour mille"*, date/amount reconciliation between Avis AR & FR). | `src/scraper/attachment_worker.py`, `src/engine/agent/dce_store.py` | Restores exact legal citations (`file:p.N`) and blocks 10× penalty misreads. |

### P2 — Intelligence & UX Polish (Target: **85 → 93 / 100** · Est. 1–2 weeks)

| # | Fix Scope | Outcome |
|---:|---|---|
| **P2-1** | **Domain- & Scale-Gated Comparables Engine:** Require sector/embedding similarity *plus* amount-band alignment (e.g., `0.4×–2.5×` estimation) and exclude generic stop-phrases (`"assistance technique"`, `"entretien"`, `"mise en place"`). Show `"Aucun comparable fiable"` instead of noisy matches. | Eliminates false 74–89% ISO/Geoportal matches. |
| **P2-2** | **Honest Conversational Agent Guardrail:** Inject `analysis_integrity` + `dce_coverage_pct` + `unparsed_zip_files` into agent system context so Mostachar explicitly warns the user (*"Attention : le fichier Excel BPDE n'a pas été lu / 85% du DCE n'a pas été indexé"*) instead of defending a bogus `NO_GO`. | Prevents trust-destroying exchanges like `10001068769`. |
| **P2-3** | **Split Individual vs. Consortium Verdict Support:** Support `conditional_verdict_by_mode` (`individual: NO_GO`, `consortium: GO_WITH_CONDITIONS`) and AMI/AFD donor procedure types in `tenders` / `ao_details`. | Preserves strategic nuance lost in `10001060294`. |

---

## Appendix — Artifact Provenance & Verification Notes

All ground-truth quotes and counts were verified directly against production exports pulled read-only from `bergag-prod` (`mp_postgres` + `/opt/bergag/data/`) on `2026-12-28`:
- Database records: `tenders`, `ao_details`, `buyers`, `line_items`, `ai_analysis_runs`, `ai_runtime_config`, `dce_chunks` summary, `agent_threads` / `agent_messages`, `tender_preparations`.
- Filesystem records: `ao_brief_<id>.json`, `prep_<id>.json`, `extracted/<id>.txt`, `tender_<id>.zip` inventories.
- Note: Raw `.xlsx` binary contents of `BP A REMPLIR AOON N°17 2026.xlsx` (`10001068769`) were inventoried via `zip_inventory.json` (13,976 bytes) but not extracted by the server pipeline, confirming root cause `RC3`.
