# Unified X / Y / Z Scoring Architecture & Cascade

> **Scope:** Evaluation pipeline, calibrated DB priors (`378,188` awards, 2025–2026), unified `X / Y / Z` ranking, and verdict thresholds.  
> **Source Files:** [`src/engine/scoring_cascade.py`](file:///c:/Users/7mza/mp/src/engine/scoring_cascade.py), [`src/engine/opportunity_xyz.py`](file:///c:/Users/7mza/mp/src/engine/opportunity_xyz.py), [`src/engine/scoring_priors.py`](file:///c:/Users/7mza/mp/src/engine/scoring_priors.py), [`src/engine/hard_filters.py`](file:///c:/Users/7mza/mp/src/engine/hard_filters.py), [`src/engine/lexical_matcher.py`](file:///c:/Users/7mza/mp/src/engine/lexical_matcher.py), [`src/engine/line_item_matcher.py`](file:///c:/Users/7mza/mp/src/engine/line_item_matcher.py), [`src/engine/llm_judge.py`](file:///c:/Users/7mza/mp/src/engine/llm_judge.py)  
> **Audit Reference:** [`docs/audits/scoring_full_audit_2026-12-29.md`](file:///c:/Users/7mza/mp/docs/audits/scoring_full_audit_2026-12-29.md)

---

## 1. Unified Pipeline Design

Every open consultation (BDC or AO) flows through a single conceptual framework: hard eligibility elimination, a technical fit axis (`X`), a commercial value axis (`Y`), a calibrated win-probability axis (`Z`), and one unified verdict table.

```text
Tender (BDC or AO) + Company Profile
        │
        ▼
[ Gate 0 — Hard Binary Eligibility ]
  status == active | deadline >= min_hours | category in macro_filters | negative veto
        │  (Fail => X=0, verdict = NO-GO / CLÔTURÉ / ANNULÉ)
        ▼
[ Axis X — Technical & Scope Fit (0–100, weight 50%) ]
  • Lexical & IDF-weighted matching + BOM line-item coverage (Stage 2–3)
  • Single hardware/COTS damping pass ONLY (never double-damped in tier gating)
  • Missing `normalized_region` is strictly neutral (0 bonus, 0 penalty)
        │
        ▼
[ Axis Y — Commercial Value & Budget Potential (0–100, weight 25%) ]
  • AO: official `estimation_mad` scale (NULL => neutral baseline)
  • BDC: comparable award median TTC + Art. 91 buyer headroom
  • BDC Sweet-Spot Bonus (+10 pts): 200k–500k DH TTC (14.6 avg bidders vs 18.0 at 50k–100k)
  • Recurring TMA/maintenance deliverable boost (+10 pts)
        │
        ▼
[ Axis Z — Win Probability & Execution Risk (0–100, weight 25%) ]
  • Real competition prior `avg_devis` (sector prior 7.2–24.5 blended with amount band & buyer history)
  • Smooth Z adjustment anchored at global default `16.5` bidders (replaces legacy hardcoded `6.0`)
  • Infructueux risk penalty (-6 pts when sector `infruct_pct >= 20%`)
  • Deadline buffer, incumbent concentration, mandatory site visit, certifications, high caution
        │
        ▼
[ Unified Ranking & Verdict ]
  Priority Score (P) = 0.50 * X + 0.25 * Y + 0.25 * Z
```

### Key Architectural Invariants
- **Single hardware damping pass:** Hardware/COTS dilution is applied **once** inside `X` (profile opt-in). Priority tiering (`P1` / `P2` / `P3`) must **not** re-penalize `hardware_dependency`.
- **Neutral missing geography:** When `normalized_region` is `NULL`, it contributes **0 bonus and 0 penalty** (never a free `100.0` feasibility score).
- **Non-mutating expert studies:** Human / Studio Expert studies are recorded separately (`source = "expert_study"`) and override presentation/workflow without discarding raw engine context.

---

## 2. Unified Verdict & Priority Tier Thresholds

One canonical threshold table governs ranking across code and docs:

| Verdict | Priority Tier | Rule |
| :--- | :--- | :--- |
| **GO** | `P1` | `X >= 70` **AND** `P >= 68` (and deadline `>= 24h`) |
| **CONSIDER** | `P2` | `X >= 45` **AND** `P >= 45` (when not `P1`) |
| **CONSIDER** | `P3` | `X >= 45` **AND** `P < 45` |
| **NO-GO** | `ARCHIVE` | `X < 45` or Gate 0 hard veto / cancelled / expired |

`Priority Score` formula implemented in [`src/engine/opportunity_xyz.py`](file:///c:/Users/7mza/mp/src/engine/opportunity_xyz.py):

$$P = 0.50 \cdot X + 0.25 \cdot Y + 0.25 \cdot Z$$

---

## 3. DB-Calibrated Competition Priors (`378,188` Awards, 2025–2026)

Implemented in [`src/engine/scoring_priors.py`](file:///c:/Users/7mza/mp/src/engine/scoring_priors.py). The legacy hardcoded `avg_bidders = 6.0` underestimated Moroccan BDC competition by **2.2×–3.0×**.

### Global Default & Smooth Z Adjustment
- **Global default:** `GLOBAL_DEFAULT_AVG_DEVIS = 16.5` bidders.
- **Prior blending:** `get_expected_bidders(sector_slug, amount_ttc, buyer_avg_devis)` blends:
  1. `0.65 * sector_avg_devis + 0.35 * amount_band_avg_devis` when both sector and amount are known.
  2. `0.50 * buyer_avg_devis + 0.50 * base_prior` when buyer history is available.
- **Axis Z adjustment:** `get_competition_adjustment_z(avg_devis) = clamp((16.5 - avg_devis) * 1.5, -18.0, +15.0)`.
- **Infructueux penalty:** `-6 pts` on `Z` when sector `infruct_pct >= 20.0%`.

### BDC Amount-Band Competition Curve (`BDC_AMOUNT_BAND_PRIORS`)

| Amount Band (TTC) | Avg Bidders (`avg_devis`) | Strategic Note |
| :--- | ---: | :--- |
| `< 20k DH` | `16.4` | High volume, low margin |
| `20k – 50k DH` | `17.9` | Crowded commodity band |
| `50k – 100k DH` | `18.0` | Most crowded BDC band |
| `100k – 200k DH` | `17.7` | Crowded |
| **`200k – 500k DH`** | **`14.6`** | **Sweet spot (`+10 pts` on Y; −19% fewer bidders vs `50k–100k`)** |
| `>= 500k DH` | `13.2` | Legacy BDC / AO scale |

### Sector Priors (`SECTOR_PRIORS`, 20 Sectors)

| Sector Slug | Avg Bidders | Avg TTC (MAD) | Infructueux % | Risk Penalty |
| :--- | ---: | ---: | ---: | :--- |
| `chimie_labo_traitement_eau` | `7.2` | 134,598 | `22.5%` | `-6 pts` |
| `bascule_mondial` | `7.4` | 96,918 | `26.5%` | `-6 pts` |
| `medical_pharma` | `7.7` | 538,613 | `22.5%` | `-6 pts` |
| `transport_vehicules` | `12.3` | 229,878 | `17.0%` | — |
| `outillage_quincaillerie_atelier` | `12.5` | 50,669 | `17.8%` | — |
| `software_data` | `13.3` | 696,079 | `14.2%` | — |
| `incendie_securite_industrielle` | `13.4` | 139,469 | `9.3%` | — |
| `restauration_alimentaire` | `14.4` | 109,636 | `14.4%` | — |
| `bureau_mobilier` | `15.2` | 111,630 | `14.0%` | — |
| `etudes_conseil` | `15.4` | 145,091 | `12.3%` | — |
| `textile_habillement_epi` | `15.4` | 188,485 | `14.6%` | — |
| `communication_event` | `15.6` | 87,003 | `11.3%` | — |
| `equipement_agriculture_irrig` | `15.8` | 524,634 | `15.2%` | — |
| `froid_cuisines_equipement_hotelier` | `18.4` | 122,754 | `21.9%` | `-6 pts` |
| `it_hardware` | `18.9` | 84,312 | `17.1%` | — |
| `cctv_security` | `21.0` | 183,237 | `21.0%` | `-6 pts` |
| `nettoyage_gardiennage` | `23.1` | 225,766 | `22.3%` | `-6 pts` |
| `btp_construction` | `24.0` | 1,413,080 | `14.2%` | — |
| `electricite_fluides` | `24.5` | 320,498 | `17.3%` | — |
| `autre` | `15.4` | 467,309 | `16.1%` | — |

---

## 4. Cascade Stages & Evaluation Schema

### Stage Execution (inside `ScoringCascadeEngine`)
1. **Stage 1 — Hard Binary Elimination:** Status (`active`), deadline window, macro-category filter, geographic exclusion (only when region is populated).
2. **Stage 2 — Lexical Match & Negative Vetoes:** Instant disqualification on veto keywords; weighted positive keyword score.
3. **Stage 3 — Line-Item BOM Coverage %:** Matches tender `.accordion-item` designations against the profile catalog (`matched / total * 100`).
4. **Stage 4 — LLM Judge (optional, high-fit candidates):** Evaluates technical feasibility, hidden red flags, and pricing guidance.
5. **Stage 5 — X/Y/Z Opportunity Evaluation:** Runs `OpportunityXYZEngine.evaluate(...)` using `scoring_priors.py` and `CPSDeterministicExtractor` to produce `opportunity_score`, `technical_fit_x`, `commercial_value_y`, `win_probability_z`, `priority_tier`, and `attention_drivers`.

### Result Schema (`OpportunityXYZResult`)

```python
class OpportunityXYZResult(BaseModel):
    opportunity_score: float           # 0.0–100.0 (0.50*X + 0.25*Y + 0.25*Z)
    technical_fit_x: float             # 0.0–100.0
    commercial_value_y: float          # 0.0–100.0
    win_probability_z: float           # 0.0–100.0
    priority_tier: str                 # 'P1', 'P2', 'P3', 'ARCHIVE'
    attention_drivers: List[AttentionDriver]
    cps_findings: Optional[CPSFindings]
    source: str                        # 'engine' or 'expert_study'
```
