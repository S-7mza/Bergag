# Full Database Audit of Scoring, BDC/AO Fit, and Multi-Engine Architecture

> **Date:** 2026-12-29 · **Environment:** Production read-only audit (`bergag-prod`, commit `1c80c38`)  
> **Scope:** All **20 YAML profiles** (`28` `company_profiles` DB rows), **53,770 tenders** (BDC & AO), **253,862 line items**, **335,071 `profile_matches`**, **378,188 `awards`**, **19,083 `ao_award_lots`**, **26,346 `ao_details`**, **77 `tender_studies`**, **162 `tender_outcomes`**, **9 `user_tender_actions`**, and all scoring engines in `src/engine/`.  
> **Mode:** Read-only diagnosis & evidence-backed calibration blueprint (no prod mutations performed).

---

## Executive Summary & Scorecard

| Audit Dimension | Score | Verdict | Primary Evidence |
| --- | --- | --- | --- |
| **Architecture Cohesion** | **3.5 / 10** | **Fragmented (6+ paths)** | Same tender gets different scores from `scoring_cascade.py`, `ai_diagnostician.py`, `ao_scorer.py`, `opportunity_xyz.py`, `sector_matcher.py`, and `tender_studies` (up to **85.5 pt** swing!). |
| **Mathematical Integrity** | **4.0 / 10** | **Broken weights & free points** | `commercial_attractiveness` (`10–15%`) is **dead code** in all 20 YAMLs; `feasibility_score = 100` awards free **+15 BDC / +33.3 AO pts**; `hybrid` mode **double-damps** hardware. |
| **BDC Precision (Top-K Fit)** | **6.0 / 10** | **Good IT, noisy cross-sector** | `it_hardware` top 6 are clean (`99.9–100`), but `nettoyage_gardiennage` ranks *"écran mural"* & *"hotte inox"* at **`88.2 GO`**, and `cctv_security` ranks *"matériel audiovisuel"* at **`92.4 GO`**. |
| **AO Precision (Top-K Fit)** | **4.5 / 10** | **Severe false positives** | **98.5%** of AOs have only 1 summary line, `ao_scorer.py` omits `profile`, and legal/civil-engineering/risk-audit AOs score **`86.2 GO`** inside `it_hardware`! |
| **Data Hygiene for Scoring** | **4.5 / 10** | **Two critical gaps** | `tenders.normalized_region` is **0.0% populated** (`0 / 53,770`); `ao` `status='awarded'` has **`16,557 / 16,558`** rows with future `deadline_at` (2027–2029)! |
| **Historical Calibration** | **7.5 / 10** (data exists, unused) | **Huge untapped moat** | `378,188` awards prove real BDC competition averages **`13.2–24.5` bidders** (vs hardcoded **`6.0`** in `opportunity_xyz.py` — **3× too optimistic!**). |
| **Overall Scoring Integrity** | **5.0 / 10** | **Consolidate to 1 engine** | **Keep separate business *axes* (`X`, `Y`, `Z`), NOT separate competing engines for `X`.** |

---

## 1. Production Database Inventory & Data Hygiene Bombshells

### 1.1 Exact Row Counts (`bergag-prod`, 2026-12-29)

| Table | Rows | Scoring Role |
| --- | ---: | --- |
| `tenders` | **53,770** | `26,346` AO + `27,424` BDC |
| `line_items` | **253,862** | BDC BOM items + AO summary rows |
| `ao_details` | **26,346** | AO metadata (estimation, caution, lots, attribution) |
| `profile_matches` | **334,900+** (`335,071` joined) | Precomputed scores across `28` `company_profiles` rows |
| `awards` | **378,188** | Historical BDC outcomes (`amount_ttc`, `devis_received_count`, `sector_slug`) |
| `ao_award_lots` | **19,083** | Historical AO lot awards (`14,645` priced; avg `2,745,582 MAD`, max `349M MAD`) |
| `radar_opp_award_facts` | **298,950** | Pre-indexed award facts for Radar Tab 1 |
| `radar_niche_stats` | **459** | Precomputed niche KPIs |
| `tender_studies` | **77** | Expert/LLM studies overriding `overall_score` |
| `tender_outcomes` | **162** | Tracked outcomes (`142 annule`, `9 replaced`, `6 awaiting`, **`3 attribue`**, `1 infructueux`, `1 open`) |
| `user_tender_actions` | **9** | `4 in_preparation`, `4 shortlisted`, **`1 rejected`** |

### 1.2 BDC vs AO Structural Asymmetry (Why One Naive Formula Breaks Both)

| `line_item_count` bucket | AO (`26,346`) | AO % | BDC (`27,424`) | BDC % |
| --- | ---: | ---: | ---: | ---: |
| `0` lines | 0 | 0.0% | 34 | 0.1% |
| **`1` line (summary row)** | **25,943** | **98.5%** | 7,786 | 28.4% |
| `2–5` lines | 372 | 1.4% | 9,586 | 35.0% |
| `6–15` lines | 28 | 0.1% | 6,395 | 23.3% |
| `16+` lines | 3 | 0.0% | 3,623 | 13.2% |

**AO Metadata Completeness (`ao_details`, `26,346` rows):**
- `procedure_type`: **100.0%** (`26,346`) · `attribution_mode`: **100.0%** (`26,346`)
- `dce_url`: **65.7%** (`17,319`) · `estimation_mad > 0`: **33.8%** (`8,914`) · `caution_provisoire_mad > 0`: **32.8%** (`8,642`)
- `lots` (structured JSON array): **3.5%** (`911`) — *`ao_scorer.py`'s multi-lot boost only fires on 3.5% of AOs!*
- `visite_obligatoire = true`: **1.4%** (`369`)

### 1.3 Three Critical Data Hygiene Findings

1. **`tenders.normalized_region` is `0 / 53,770` (0.0% populated!)** across *every* status and source type (BDC and AO). Any geo-scoring or regional weighting relying on `normalized_region` is silently dead or defaulting to `feasibility_score = 100.0`.
2. **AO `status='awarded'` future-deadline anomaly (`16,557 / 16,558` rows have `deadline_at > NOW()`):**
   - Year `2029`: **`2,882`** rows (`2029-11-10` to `2029-12-25`)
   - Year `2028`: **`9,953`** rows (`2028-01-02` to `2028-10-20`)
   - Year `2027`: **`3,722`** rows (`2027-10-16` to `2027-12-31`)
   - Year `2026`: **`1`** row (`2026-12-07`)
   - *Root cause to investigate in AO ingestion:* year-offset/contract-end date leaked into `deadline_at`. Any open-deadline filter that forgets `status = 'active'` risks exposing 16.5k already-awarded AOs!
3. **`company_profiles` duplication crisis (`28` active rows for `20` YAMLs):**
   - **10+ sectors have TWO active rows** on the default tenant (`00000000-...-0001`): the clean display name (`16,456`–`16,521` matches) **AND** a legacy `[slug]` duplicate (`9,201`–`12,552` matches), **plus** `3` empty rows (`pm_cnt = 0`) on tenant `10fabdc7-...-c4e8`.
   - Worse: the two duplicate rows for the *same sector* are populated by **different scoring writers** and disagree massively (e.g., `BTP AO` `avg_score=18.5 / MAE=11.8` vs `avg_score=7.1 / MAE=0.0`!).

---

## 2. Challenging the Multi-Engine Architecture: Why 6+ Scoring Paths? Why Not Only One?

### 2.1 Inventory of Every Scoring Path Currently in Production

| # | Engine / File | What It Computes | Inputs / Formula | Known Flaw |
| --- | --- | --- | --- | --- |
| 1 | **`ScoringCascadeEngine`** (`scoring_cascade.py`) | `overall_score` (0–100) & verdict | `line_item_coverage` + `lexical` + `feasibility=100` (BDC); drops coverage for ALL AOs | Ignores `commercial_attractiveness` (`0.10–0.15`); flat `+15/+33.3` free points; 4 verdict thresholds. |
| 2 | **`AIAvisDiagnostician`** (`ai_diagnostician.py`) | `ai_matching_rate` (0–100) | Hardcoded regex `PILLARS` (**Software/Web/Data/AI ONLY!**) | Called by `hybrid` mode AND `ao_scorer.py` even for **non-software** profiles; double-damps hardware! |
| 3 | **`evaluate_ao_lots`** (`ao_scorer.py`) | AO lot X/Y/Z | Calls `AIAvisDiagnostician.diagnose_tender(lot_td)` **without passing `profile`!** | Fires on only `3.5%` of AOs (`lots` array); ignores the user's sector! |
| 4 | **`OpportunityXYZEngine`** (`opportunity_xyz.py`) | `X` (45%) + `Y` (30%) + `Z` (25%) | Uses `X = overall_score`, neutral `Y = 55`, **hardcoded `avg_bidders = 6.0`!** | Real Moroccan BDC avg is **`13–24.5` bidders** (3× worse than assumed!); `Y`/`Z` often run with missing DB context. |
| 5 | **`sector_matcher.py` + `radar_opportunities.py`** | Sector slug + Opportunity Score | Unicode norm, IDF weighting, title-head vs purpose clause, span masking, `_WEAK_CATALOG_SINGLE_WORDS` | **By far the cleanest NLP matcher in the repo** — yet **NOT used by `ScoringCascadeEngine`!** Uses separate `radar:` YAML block. |
| 6 | **`tender_studies` + RLHF/tuner overrides** | Full score replacement / ±15–20 pt | `ag_study.opportunity_score` replaces `overall_score` (`scoring_cascade.py:351`); feedback forces `>=88` or `<=20` | Causes **85.5-point silent swings** vs `profile_matches` (`#410121`: `5.0 NO-GO` vs `90.5 GO`)! |

### 2.2 The Direct Answer: **Why Not Only One?**

**You should NOT have 2+ engines computing the same concept (`Technical Fit X`).** That guarantees drift, contradictions, duplicate maintenance, and user distrust.

However, you **DO** need **one unified pipeline producing 3 orthogonal axes** (never collapsed into one opaque number before ranking):

1. **Keep 1 canonical `Technical Fit (X)` engine** — for *both* BDC and AO, *both* Offres feed and Radar!
   - **Adopt `sector_matcher.py`'s NLP core** (title-head vs purpose clause, IDF, span masking, `_WEAK_CATALOG_SINGLE_WORDS`, negative vetoes).
   - **Thin input adapter ONLY for data-shape difference:**
     - **BDC adapter** (`71.5%` multi-line): boosts `X` precision with **weighted line-item BOM coverage** (only when `line_items >= 2` and item weight is symmetric).
     - **AO adapter** (`98.5%` 1-line summary): scores **title + lot titles** (taking `max(base, best_lot)` when `lots` exists) and uses DCE/CPS text *when available* — **never** pretending 1 summary line is a full BOM and **never** adding `+33.3` free feasibility points!
2. **Keep `Commercial Value (Y)` strictly separate from `X`** — driven by real `estimation_mad` (AO) or historical sector/comparable median `amount_ttc` (BDC), Art. 91 headroom, and margin band.
3. **Keep `Win Probability / Accessibility (Z)` strictly separate from `X`** — driven by real **sector `avg_devis_count`** from the `378,188` awards DB, buyer incumbent concentration (HHI), infructueux rate, caution/visit hurdles, and remaining deadline hours.
4. **Combine into `Opportunity Priority`** *only at display/ranking time* with transparent weights (`0.50*X + 0.25*Y + 0.25*Z`) **AND hard eligibility gate (`X >= min_fit`)** so a high-budget construction AO can **never** float to the top of a software feed!

> **Verdict on "why both?":** Legacy evolution gave you *historical duplication* (`LexicalMatcher` vs `sector_matcher`, `ScoringCascade` vs `AIAvisDiagnostician`, `catalog:` vs `radar:` in every YAML) — **NOT** two complementary truths. **Unify `X` into ONE engine**, **unify YAML signals into ONE schema**, and keep `X / Y / Z` as the only split.

---

## 3. Quantified Drift & All-20-Profiles Distribution (`335,071` Rows)

### 3.1 Global `overall_score` vs `ai_matching_rate` Divergence

| Relation | Rows | % of Total | Avg `overall - ai` | Root Cause |
| --- | ---: | ---: | ---: | --- |
| **`overall_score > ai_matching_rate`** | **158,785** | **47.4%** | **`+11.6 pts`** | Clean tenant profiles: `feasibility=100` (`+15` BDC / `+33.3` AO) + lexical inflation |
| **`exact_equal`** | **139,649** | **41.7%** | `0.0 pts` | Legacy `[slug]` duplicate profiles where `ai_matching_rate` overwrote `overall_score` |
| **`ai_matching_rate > overall_score`** | **35,332** | **10.5%** | **`-14.0 pts`** | Hardware/lexical mismatch or post-hoc verdict damping |
| `ai_null` | 1,305 | 0.4% | — | Unscored legacy rows (`hamza-solutions` BDC) |

### 3.2 Full Profile Distribution Table (Primary Clean Tenant Rows, BDC vs AO)

| Profile | Type | `N` | `Zero` | `>=80` | `GO` | `CONS` | `NOGO` | `Avg Sc` | `Avg AI` | `MAE` | `Drift >=25` |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `btp_construction` | AO | 4,957 | 85 | 24 | 388 | 149 | 4,420 | 18.5 | 7.8 | 11.8 | 85 |
| `btp_construction` | BDC | 11,499 | 3,017 | 403 | 952 | 1,710 | 8,837 | 22.1 | 20.3 | 11.5 | **684** |
| `bureau_mobilier` | AO | 4,957 | 20 | 22 | 116 | 4 | 4,837 | 12.5 | 1.9 | 10.8 | 24 |
| `bureau_mobilier` | BDC | 11,243 | 2,097 | 433 | 1,188 | 882 | 9,173 | 24.7 | 17.2 | 12.4 | **1,230** |
| `cctv_security` | AO | 4,957 | 62 | 2 | 38 | 2 | 4,917 | 10.6 | 3.6 | 10.2 | 24 |
| `cctv_security` | BDC | 11,499 | 1,817 | 406 | 739 | 1,603 | 9,157 | 19.7 | 18.4 | 10.9 | **635** |
| `communication_event` | AO | 4,957 | 21 | 1 | 62 | 1 | 4,894 | **11.8** | **1.0** | 10.9 | 31 |
| `communication_event` | BDC | 11,498 | 1,881 | 198 | 630 | 1,319 | 9,549 | 20.8 | 14.4 | 9.9 | 350 |
| `electricite_fluides` | AO | 4,994 | 30 | 3 | 150 | 2 | 4,842 | 13.3 | 2.4 | 11.4 | 17 |
| `electricite_fluides` | BDC | 11,498 | 1,468 | 141 | 430 | 972 | 10,096 | 17.6 | 10.6 | 10.8 | 302 |
| `etudes_conseil` | AO | 4,957 | 11 | 20 | 163 | 2 | 4,792 | 16.9 | 4.8 | **12.9** | **458** |
| `etudes_conseil` | BDC | 11,556 | 1,734 | 329 | 489 | 413 | 10,654 | 15.8 | 9.6 | 10.5 | **739** |
| `incendie_securite_ind.` (Himaya) | AO | 1,972 | 20 | 0 | 0 | 2 | 1,970 | **12.1** | **0.1** | 12.1 | 4 |
| `incendie_securite_ind.` (Himaya) | BDC | 1,427 | 250 | 0 | 7 | 9 | 1,411 | 11.3 | 1.6 | 10.9 | 19 |
| `it_hardware` | AO | 4,994 | 1,246 | 65 | 215 | 10 | 4,769 | 13.5 | 9.4 | 9.7 | 95 |
| `it_hardware` | BDC | 11,525 | 4,706 | **1,497** | **1,828** | 1,606 | 8,091 | 26.3 | 29.7 | 12.4 | **924** |
| `medical_pharma` | AO | 4,959 | 15 | 1 | 25 | 10 | 4,924 | **11.9** | **1.0** | 11.4 | 72 |
| `medical_pharma` | BDC | 11,556 | 1,752 | 48 | 145 | 458 | 10,953 | 14.0 | 6.5 | 10.4 | **527** |
| `nettoyage_gardiennage` | AO | 4,959 | 81 | 8 | 180 | 5 | 4,774 | 13.1 | 2.8 | 10.7 | 41 |
| `nettoyage_gardiennage` | BDC | 11,499 | 3,367 | 214 | 358 | 733 | 10,408 | 14.9 | 10.9 | 10.6 | **661** |
| `bascule_mondial` (Pesage) | AO | 6,977 | 2,153 | 1 | 31 | 241 | 6,705 | 11.1 | 2.7 | 8.6 | 59 |
| `bascule_mondial` (Pesage) | BDC | 15,826 | 5,454 | 54 | 108 | 1,511 | 14,207 | 17.3 | 13.3 | 9.3 | **930** |
| `software_data` | AO | 4,999 | 1,479 | 1 | 6 | 17 | 4,976 | 7.0 | 1.3 | 5.9 | 15 |
| `software_data` | BDC | 11,522 | 6,287 | 30 | 30 | 110 | 11,382 | **7.7** | **2.6** | 7.2 | **754** |
| `special_ai_hybrid` (`hybrid`!) | AO | 4,997 | 2,311 | 0 | 2 | 20 | 4,975 | **3.1** | 0.6 | 2.5 | 10 |
| `special_ai_hybrid` (`hybrid`!) | BDC | 11,500 | 5,650 | 4 | 21 | 75 | 11,404 | **3.6** | 1.5 | 2.7 | 114 |
| `transport_vehicules` | AO | 4,957 | 9 | 27 | 263 | 5 | 4,689 | 14.6 | 4.1 | 11.0 | 64 |
| `transport_vehicules` | BDC | 11,556 | 1,560 | 117 | 308 | 601 | 10,647 | 15.0 | 9.5 | 11.1 | **548** |

> *Note:* Notice the **AO floor artifact**: `Himaya` (`avg_ai = 0.1` → `avg_score = 12.1`), `Communication` (`1.0` → `11.8`), and `Médical` (`1.0` → `11.9`) all float around **11–12** even on zero-match AOs purely because `feasibility_score = 100` injects free baseline points!  
> *Note 2:* Duplicate `[slug]` rows (`[btp-construction-mor]`, `[cctv-security-morocc]`, `[bureau-mobilier-moro]`, `[hamza-solutions]`, etc.) hold **139,649 redundant rows** with `MAE = 0.0` (different writer!) — silently distorting analytics.

### 3.3 `tender_studies` vs `profile_matches` Extreme Drift Examples

| Portal ID | Tender Summary | Study Verdict & Score | `profile_matches` Score & Verdict | Swing |
| --- | --- | --- | --- | ---: |
| `#410121` | Audit financier des dépenses des Fédérations (matched *"reporting"*) | **`NO-GO` · `5.0`** (`ARCHIVE`) | **`GO` · `90.5`** (`[hamza-solutions]`, `ai=null`) | **−85.5 pts** |
| `#424922` | Travaux terrains sportifs (gazon synthétique, béton armé) | **`NO-GO` · `12.0`** (`P3`) | **`GO` · `80.8`** (`[btp-construction-mor]`) | **−68.8 pts** |
| `#428627` | Prestations topographiques cadastrales (IGT/ONIGT) | **`NO-GO` · `20.0`** (`P3`) | **`NO-GO` · `78.8`** (`Fournitures Bureau`, `ai=0.0`!) | **−58.8 pts** |
| `#425763` | Expert study NO-GO | **`NO-GO` · `12.0`** (`P3`) | **`69.4`** max PM score | **−57.4 pts** |

---

## 4. Ten Verified Code-Level Mathematical Bugs

1. **Dead `commercial_attractiveness` weight across ALL 20 YAMLs** (`scoring_cascade.py:160–175`):
   - Every YAML sums to `1.00`, yet `18/20` profiles only use **`0.90`** and `software_data` / `special_ai_hybrid` only use **`0.85`**! Pure cascade scores are silently capped before LLM judge.
2. **Constant free `feasibility_score = 100.0`** (`scoring_cascade.py:156`):
   - Since `tenders.normalized_region` is **0.0% populated**, almost every tender receives a free **`+15 pts` (BDC)** or **`+33.3 pts` (AO)** — explaining the `11.8–12.5` floor on zero-match AOs (`avg_ai = 0.1–1.9`).
3. **Blind AO drop of `line_item_coverage`** (`scoring_cascade.py:159–175`):
   - Even for the `403` AOs with `2+` lines, `not is_ao` forces fallback to renormalized `lexical + feasibility`.
4. **Double hardware damping in `hybrid` mode** (`ai_diagnostician.py:427–433` × `scoring_cascade.py:201–210`):
   - `MEDIUM` gets damped `0.80×` inside AI, blended, then damped `0.80×` **again** (`0.64×`). `HIGH` gets `0.20×` then `0.25×`! That's why `special_ai_hybrid` has `avg_score = 3.6` (only `4` BDCs `>= 80` out of `11,500`!).
5. **Single-keyword match & asymmetric denominator in `line_item_matcher.py:48–59`**:
   - One hit (`"IR"`, `"4K"`, `"écran"`) gives `0.60 * weight >= 0.50` → instant match! Meanwhile SKUs with `weight < 0.50` can **never** match even with 10 hits. Unmatched rows get `weight = 1.0`, matched rows get `cat.weight`.
6. **Broad-profile penalty in `lexical_matcher.py:127–147`**:
   - `matched_weight / total_weight` punishes rich profiles (`it_hardware` hitting 100% switches only hits 1/10 SKUs), while treating `technical_keywords` (`"SATA"`, `"5MP"`, `"HDMI"`) as equivalent to full domain phrases.
7. **`ao_scorer.py:26, 38` omits `profile` argument**:
   - Hardcoded to `AIAvisDiagnostician` (Software/Web/Data/AI regexes) regardless of the active profile.
8. **4 divergent verdict thresholds vs stale documentation**:
   - `scoring-cascade.md`: `GO >= 80 / CONSIDER 60–79`
   - Hybrid branch: `GO >= 75 / CONSIDER >= 45`
   - Non-hybrid low branch: `CONSIDER >= 45`
   - RLHF / tuner override branch: `GO >= 80 / CONSIDER >= 50`
9. **Quantized score ties** across profiles:
   - Discrete SKU weights + constant feasibility collapse unrelated tenders to identical floats: **`86.2`** (`it_hardware` AO & `bureau_mobilier` AO), **`86.8`** (`etudes_conseil` BDC), **`88.2`** (`nettoyage_gardiennage` BDC), **`92.4`** (`cctv_security` BDC).
10. **Contradictory `(score, verdict)` pairs** on live BDCs:
    - `#438363` (*"Achat de Logiciels informatiques"*): **`score = 83.6`, `ai = 11.7`, `verdict = NO-GO`!**
    - `#438211` (*"Achat d'ordinateurs portables"*): **`score = 81.4`, `ai = 5.0`, `verdict = NO-GO`!**
    - `#428627` (*"Prestations topographiques"*): **`score = 78.8`, `ai = 0.0`, `verdict = NO-GO`!** (`Fournitures Bureau`!)
    - `#438247` (*"Ecran mural"*): **`score = 84.9`, `ai = 62.5`, `verdict = CONSIDER`** (`Logiciels/Web/Données`!)

---

## 5. False-Positive Forensics & YAML Config Audit

### 5.1 Live Cross-Profile Collisions (`>= 80` in 3+ Profiles Simultaneously)

**12 open BDCs** score `>= 80` in **3 to 4 unrelated profiles** right now:

| Portal ID | Title | Profiles Scoring `>= 80` |
| --- | --- | --- |
| `#438247` | *matériel audiovisuel (Ecran mural)* | **Nettoyage/Gardiennage (`88`)**, Bureau (`85`), **Logiciels/Web/Données (`85`)**, Vidéosurveillance (`82`) |
| `#437374` | *réfrigérateur vitré pour pharmacie et laboratoire* | Médical (`89`), **Nettoyage/Gardiennage (`84`)**, Électricité (`82`), **Pesage/Balances (`82`)** |
| `#438188` | *climatiseurs pour buvette des enseignants* | **Vidéosurveillance (`82`)**, Électricité (`81`), **Véhicules/Engins (`80`)** |
| `#438211` | *ordinateurs portables pour le département LC* | Matériel IT (`89`), **Vidéosurveillance (`82`)**, **Logiciels/Web/Données (`81`)** |
| `#438316` | *Achat de matériel informatique* | Matériel IT (`87`), **Vidéosurveillance (`87`)**, **Logiciels/Web/Données (`81`)** |
| `#438243` | *matériels audiovisuel pour FSJES* | Communication (`88`), **Vidéosurveillance (`87`)**, **Nettoyage/Gardiennage (`82`)** |

### 5.2 Active Top-List False Positives (Live DB Samples)

- **`nettoyage_gardiennage` (all 6 top active BDCs quantized at `88.2 GO`!):** `#438247` *"Ecran mural"*, `#438148` *"matériel audiovisuel"*, `#437775` *"hotte professionnelle d'extraction en inox"*.
- **`cctv_security` (pre-resync `ProfileMatch` rows):** top 3 (`92.4 GO`) are *"matériel audiovisuel"*, *"équipements audiovisuels"*, *"écran interactif"* — zero CCTV cameras; #5–6 (`86.9 GO`) are *"Achat de matériel informatique"*.
- **`it_hardware` AO (`86.2 GO` quantized tie!):** `#10001062755` (*textes d'application*), `#10001072958` (*contrôle et suivi des travaux*), `#10001074507` (*cartographie des risques SNRT*)!
- **`etudes_conseil`:** `#437786` (*architecte agréé — plan modificatif*, regulated profession!) & `#438412` (*BET agréé sécurité incendie*) both score `86.8–92.4 GO` with zero accreditation check.

### 5.3 All-20 YAML Configuration Audit

| Profile YAML | `scoring_mode` | `ai_w` / `cas_w` | `hw_damp` | `wsum` → `used` | `radar` | `neg_kw` | Risk |
| --- | --- | :---: | :---: | :---: | :---: | ---: | --- |
| `software_data.yaml` | `cascade_only` | `0.00 / 0.00` | — | `1.00 → 0.85` | Yes | **61** | Cleanest neg list; dead `0.15` |
| `it_hardware.yaml` | `cascade_only` | `0.00 / 0.00` | — | `1.00 → 0.90` | Yes | **36** | Broad AO bleed (`86.2` ties) |
| `special_ai_hybrid.yaml` | **`hybrid`** | **`0.50 / 0.50`** | **`True`** | `1.00 → 0.85` | **No** | 28 | **Double hardware damping!** |
| `bascule_mondial.yaml` | `cascade_only` | `0.00 / 1.00` | False | `1.00 → 0.90` | Yes | 20 | `930` drift>=25 rows |
| `cctv_security.yaml` | `cascade_only` | `0.00 / 0.00` | — | `1.00 → 0.90` | Yes | 11 | Resync needed after `1c80c38` |
| `medical_pharma.yaml` | `cascade_only` | `0.00 / 0.00` | — | `1.00 → 0.90` | Yes | 10 | Missing lab-fridge/HVAC split |
| `btp_construction.yaml` | `cascade_only` | `0.00 / 0.00` | — | `1.00 → 0.90` | Yes | 8 | Weak neg list |
| `electricite_fluides.yaml` | `cascade_only` | `0.00 / 0.00` | — | `1.00 → 0.90` | Yes | 6 | **Severely under-protected** |
| **11 other profiles** (`bureau`, `chimie`, `comm`, `agri`, `etudes`, `froid`, `incendie`, `nettoyage`, `outillage`, `restauration`, `textile`, `transport`) | `cascade_only` | `0.00 / 0.00–1.00` | `—/False` | `1.00 → 0.90` | Yes | **4–5** | **Chronic cross-sector leaks!** |

*Also:* `macro_filters.category_weights` is **0 / 20 used** across all profiles.

---

## 6. Historical Calibration Data (`378,188` Awards, 2025–2026)

### 6.1 Real Competition (`avg_devis`), Ticket Size & Infructueux Rate by Sector

| Sector Slug | Awards (2025–26) | Priced | **Avg Bidders (`avg_devis`)** | **Avg TTC (MAD)** | **Infructueux %** | Competition Tier |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `chimie_labo_traitement_eau` | 2,402 | 1,837 | **7.2** | 134,598 | 22.5% | **Niche (Low)** |
| `bascule_mondial` | 249 | 176 | **7.4** | 96,918 | **26.5%** | **Niche (Low)** |
| `medical_pharma` | 11,811 | 8,978 | **7.7** | 538,613 | 22.5% | **Niche (Low)** |
| `transport_vehicules` | 12,407 | 10,119 | 12.3 | 229,878 | 17.0% | Moderate |
| `outillage_quincaillerie_atelier` | 4,588 | 3,746 | 12.5 | 50,669 | 17.8% | Moderate |
| `software_data` | 1,660 | 1,327 | **13.3** | **696,079** | 14.2% | Moderate (High ticket!) |
| `incendie_securite_industrielle` | 2,562 | 2,310 | 13.4 | 139,469 | **9.3%** | Moderate (Safest win!) |
| `restauration_alimentaire` | 14,936 | 12,742 | 14.4 | 109,636 | 14.4% | Moderate |
| `bureau_mobilier` | 26,105 | 22,370 | 15.2 | 111,630 | 14.0% | Moderate–High |
| `etudes_conseil` | 17,334 | 14,851 | 15.4 | 145,091 | 12.3% | Moderate–High |
| `textile_habillement_epi` | 4,260 | 3,607 | 15.4 | 188,485 | 14.6% | Moderate–High |
| `communication_event` | 15,650 | 13,832 | 15.6 | 87,003 | 11.3% | Moderate–High |
| `equipement_agriculture_irrig` | 2,224 | 1,820 | 15.8 | 524,634 | 15.2% | Moderate–High |
| `froid_cuisines_equipement_hotelier` | 1,901 | 1,473 | **18.4** | 122,754 | 21.9% | **High** |
| `it_hardware` | 29,259 | 24,092 | **18.9** | 84,312 | 17.1% | **High** |
| `cctv_security` | 1,478 | 1,150 | **21.0** | 183,237 | 21.0% | **Very High** |
| `nettoyage_gardiennage` | 11,869 | 9,161 | **23.1** | 225,766 | 22.3% | **Hyper-competitive** |
| `btp_construction` | 25,746 | 21,318 | **24.0** | **1,413,080** | 14.2% | **Hyper-competitive** |
| `electricite_fluides` | 15,276 | 12,380 | **24.5** | 320,498 | 17.3% | **Hyper-competitive** |
| **`autre` (UNCLASSIFIED!)** | **40,708** | 33,186 | 15.4 | 467,309 | 16.1% | **16.9% classification gap!** |

### 6.2 Real Competition Curve by BDC Amount Band (2025–2026)

| Amount Band (TTC) | Awards | **Avg Bidders (`avg_devis`)** | vs Hardcoded `6.0` in `opportunity_xyz.py` |
| --- | ---: | ---: | --- |
| `< 20,000 DH` | 93,205 | **16.4** | **2.7× higher** |
| `20,000 – 50,000 DH` | 44,608 | **17.9** | **3.0× higher** |
| `50,000 – 100,000 DH` | 26,639 | **18.0** | **3.0× higher** |
| `100,000 – 200,000 DH` | 16,195 | **17.7** | **3.0× higher** |
| `200,000 – 500,000 DH` | 11,343 | **14.6** | **2.4× higher** |
| `>= 500,000 DH` (legacy/AO) | 8,485 | **13.2** | **2.2× higher** |

**Key strategic insight:** The **sweet spot** for BDC competition is **`200k–500k DH TTC`** (`14.6` bidders — **−19% fewer competitors** than `50k–100k DH` at `18.0` bidders, while delivering **4× higher gross margin DH** per tender!). And **`software_data`** (`13.3` bidders, `696k MAD` avg), **`incendie`** (`13.4` bidders, `9.3%` infructueux), **`medical_pharma`** (`7.7` bidders), and **`chimie_labo`** (`7.2` bidders) dramatically outperform commodity **`it_hardware`** (`18.9` bidders, `84k` avg).

**Why RLHF cannot calibrate weights yet:** `tender_outcomes` only has **`3` attributed** rows and `user_tender_actions` only has **`9` actions**. Historical **`awards` (`378,188`) + `ao_award_lots` (`19,083`) + golden labeled eval sets** must drive parameter calibration until labeled user outcomes reach `>= 200` per profile.

---

## 7. Target Architecture: One Unified Scoring Engine + Calibrated Parameters

### 7.1 Single Canonical Pipeline (Replace 6 Divergent Paths)

```text
Tender (BDC or AO) + One Unified Profile Signal Schema
        │
        ▼
[ Gate 0 — Hard Eligibility ]
  status == active | deadline > now + min_hours | category in macro_filters | negative veto (word-boundary + context exemptions)
        │  (Fail => X=0, verdict=NO-GO / CLÔTURÉ / ANNULÉ)
        ▼
[ Axis X — ONE Technical Fit Engine (0–100) ]  ← Reuses sector_matcher.py core!
  • Title-head vs purpose-clause split + span masking + IDF weighting + _WEAK_CATALOG_SINGLE_WORDS
  • BDC adapter (line_items >= 2): 0.55 * text_fit_idf + 0.45 * symmetric_bom_coverage (min 2 signal hits OR 1 high-IDF phrase)
  • AO  adapter (1 summary line or lots): max(text_fit_idf(title), max(text_fit_idf(lot_i))) (+ DCE/CPS text boost when indexed)
  • Single hardware/COTS damping pass ONLY (never double-damped!)
        │
        ▼
[ Axis Y — Commercial Value (0–100) ]  ← Separate DB-grounded signal
  • AO: estimation_mad percentile within sector (NULL => 50 neutral + flag 'ESTIMATION_MISSING')
  • BDC: comparable award median TTC (or 200k–500k sweet-spot bonus) + Art. 91 buyer headroom
        │
        ▼
[ Axis Z — Win Probability / Accessibility (0–100) ]  ← Calibrated from 378,188 awards!
  • Real prior `avg_devis` = sector_prior (7.2–24.5) blended with buyer-specific avg_devis (NOT hardcoded 6.0!)
  • Penalize infructueux_rate > 20%, captive HHI > 0.60, urgent deadline < 24h, visite_obligatoire, caution > 50k
        │
        ▼
[ Unified Ranking & Verdict ]  (ONE threshold table across code & docs!)
  • Eligibility gate: X >= 45 required for CONSIDER; X >= 70 required for GO
  • Priority Score = 0.50 * X + 0.25 * Y + 0.25 * Z
  • GO: X >= 70 AND Priority >= 68 AND deadline >= 24h
  • CONSIDER: X >= 45 AND (Priority >= 45 OR X >= 70 urgent)
  • NO-GO: X < 45 OR hard veto (NEVER emit score >= 75 with verdict NO-GO!)
  • Human/Expert Study: stored in separate `expert_override` column — NEVER mutates raw engine `X`!
```

### 7.2 Concrete Recommended Calibration Defaults

| Parameter | Current (Broken) | Recommended (DB-Calibrated) | Evidence |
| --- | --- | --- | --- |
| `feasibility_score` (no geo) | `100.0` (free +15/+33.3 pts) | **Removed from `X`** (move to `Z`, `0` penalty when `normalized_region` is NULL) | `0 / 53,770` populated |
| `commercial_attractiveness` | Dead `0.10–0.15` in YAML | Moved cleanly into **`Y`** (`0.25` of Priority) | `WSUM=1.00` vs `used=0.85–0.90` |
| `avg_bidders` default | **`6.0`** hardcoded | **Sector prior (`7.2`–`24.5`)** or global **`16.5`** (`14.6` for `200k–500k`) | `378,188` awards |
| `hardware_damping` | **Applied twice** (`0.20×0.25` / `0.80×0.80`) | **Applied once** in unified `X` (`HIGH: ×0.35`, `MEDIUM: ×0.80`), profile-opt-in | Fixes `special_ai_hybrid` `avg=3.6` |
| `line_item_matcher` min hits | `1` generic hit (`0.60*w >= 0.50`) | **`1` high-IDF phrase OR `>= 2` distinct triggers**, symmetric weights | Stops `"IR"` / `"écran"` leaks |
| `negative_constraints` min | `4–5` keywords in 11 profiles | **`>= 20` curated vetoes** per profile + cross-sector collision guards | Fixes `#438247`, `#437374`, `#438188` |
| Verdict thresholds | 4 conflicting tables | **1 canonical table** (`GO: X>=70 & P>=68`, `CONSIDER: X>=45`, `NO-GO: X<45`) | Stops `83.6 NO-GO` contradictions |
| `company_profiles` rows | `28` active (`10+` duplicates!) | **1 canonical row per `(tenant_id, profile_slug)`** | Removes `139,649` stale dup rows |
| `deadline_at` on `awarded` AO | `16,557` future dates (2027–2029) | Fix AO award date parser + enforce `status = 'active'` in all open queries | Eliminates false open AOs |

---

## 8. Prioritized 3-Phase Remediation Roadmap

### Phase 1 — Containment & Data Hygiene (1–2 days, Zero Risk)
1. **Deduplicate `company_profiles`** (`[slug]` legacy rows archived/deactivated after checking FK links) → eliminates `139,649` divergent duplicate `profile_matches` rows.
2. **Fix AO `awarded` future `deadline_at` bug** (inspect AO award ingestion & backfill past deadlines) and backfill **`tenders.normalized_region`** from `execution_location` + `buyer` city dictionary (currently `0 / 53,770`!).
3. **Stop score/verdict contradictions immediately:** enforce invariant `if verdict == 'NO-GO' and score >= 50: cap or separate raw_fit_x vs final_verdict`.
4. **Fix `ao_scorer.py`** to accept & pass `profile` (stop calling Software-only `AIAvisDiagnostician` for unrelated sectors) and **remove double hardware damping** in `scoring_cascade.py`.
5. **Run `task_sync_all_profiles`** for `cctv_security` so the `1c80c38` YAML cleanup takes effect in `profile_matches`.

### Phase 2 — Unify `X` & Calibrate `Y / Z` (1 week)
1. **Replace `LexicalMatcher` + `LineItemMatcher` scoring inside `ScoringCascadeEngine`** with `sector_matcher.py`'s IDF / title-head / span-masking engine + symmetric BDC line-item adapter + AO lot adapter.
2. **Merge YAML `catalog:` and `radar:`** into one signal schema (remove dead `commercial_attractiveness` from `X`, remove flat `feasibility=100`).
3. **Wire real sector `avg_devis` priors (`7.2`–`24.5`) and `200k–500k` sweet-spot curve** into `OpportunityXYZEngine` (replacing hardcoded `6.0`).
4. **Expand `negative_constraints`** to `>= 20` keywords for the 12 under-protected profiles (especially `nettoyage_gardiennage`, `electricite_fluides`, `transport_vehicules`, `bureau_mobilier`, `etudes_conseil`, `cctv_security`).
5. **Separate `expert_override` from raw engine score** in `tender_studies` / `profile_matches` so both remain auditable.

### Phase 3 — Golden Eval & Continuous Calibration (Ongoing)
1. Build a **200-tender stratified golden dataset** (`10` BDC + `10` AO per top-10 profile, including the `12` cross-profile collision traps from Section 5.1!).
2. **Release-blocking gates:**
   - Cross-profile collision rate (`>= 80` in 3+ unrelated profiles): **`< 1%`** (down from 12 open BDCs).
   - Quantized tie ratio (top-20 identical scores): **`< 10%`**.
   - Precision@20 per profile (manual presales audit): **`>= 85%`** for BDC, **`>= 75%`** for AO.
   - Zero `(score >= 70, verdict == 'NO-GO')` contradictions.
   - Unclassified `awards.sector_slug == 'autre'`: drive from **`16.9%` → `< 8%`**.
3. Log every user `shortlisted` / `in_preparation` / `rejected` / `won` / `lost` event with a snapshot of `(X, Y, Z, model_version)` so real empirical regression/tuning becomes possible once `N >= 200` outcomes per profile.
