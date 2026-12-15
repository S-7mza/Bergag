# Radar Tab 1 (« Où jouer ? ») — Formulas, Hygiene & Data Mapping

> Reference specification derived from Phase 0 audit and Section 4–6 definitions for Bergag / Nexenflow Market Radar.

## 1. Global Filters & Data Hygiene Rules

- **Strict separation (`type`):** `bdc` and `ao` are never mixed in any aggregate or score. Identified via `Tender.source_type == 'ao'`, `Award.compound_ref_key LIKE 'AO:%'`, or `Award.tender_id >= 10_000_000_000`.
- **Timezone:** All date windowing (`W` = `6 | 12 | 24` months, `W_prev` immediately preceding) and monthly bucketing use `Africa/Casablanca`.
- **Deduplication:** One award = one row per `(compound_ref_key, winner_name)` (notice-lot-winner).
- **Amounts:** Only `Award.status = 'Attribué'` and `amount_ttc > 0` (excluding `tax_basis = 'ht'`) enter amount KPIs. Excluded rows are counted in quality counters.
- **Outlier cap (`P99.5`):** Raw sums (`V_s`, `V_addr`) keep true totals; means and score inputs cap individual award amounts at the `P99.5` of the contract `type` in window `W`.
- **Unclassified / `"Autre / Divers"`:** Never ranked as an actionable niche. Reported as quality metrics (`classified_share`, `unclassified_share`) and decomposed via n-gram clustering.
- **Minimum sample:** Niches with `N_s < 30` in `W` receive verdict `«Données insuffisantes»` and are excluded from score ranking.
- **Coverage guard:** Growth (`g_V`, `g_N`) and Timing (`K16`) are computed only when `W_prev` (`N_prev >= 30`) or `>= 2` full history years exist; otherwise they return `null` (`«n/d»` / hidden) and log a entry in `data_gaps`.

---

## 2. KPI Catalog (K1–K17)

Let $A_s$ be the deduplicated positive-amount awarded contracts in niche $s$ during window $W$, with $N_s = |A_s|$ and amounts $a_i > 0$.

| ID | Metric | Formula / Edge Cases |
| --- | --- | --- |
| **K1** | Volume attribué ($V_s$) | $\sum_{i \in A_s} a_i$ (raw sum, formatted as `490 M DH`) |
| **K2** | Attributions ($N_s$) | $|A_s|$ |
| **K3** | Poids du secteur | $V_s / \sum_{k \in \text{classified}} V_k$ |
| **K4** | Ticket typique | $P_{50}(a_i)$ with interquartile band $[P_{25}, P_{75}]$ |
| **K5** | Volume adressable ($V_{\text{addr}}$) | $\sum a_i$ where `LexicalMatcher.evaluate(text, profile)` passes & scores $> 0$, $a_i \in [\text{ticket\_min}, \text{ticket\_max}]$ (when set), and buyer region matches `preferred_regions` (when both buyer region & profile regions are known). $N_{\text{addr}}, P_{50,\text{addr}}$ on subset. |
| **K6** | Compatibilité (fit) | $F_s = \text{keyword\_matched\_count} / N_s \in [0, 1]$; addressable share $A_{\text{share}} = V_{\text{addr}} / V_s$ |
| **K7** | Croissance & Momentum | $g_V = (V_W - V_{\text{prev}}) / V_{\text{prev}}$ (`"nouveau"` if $V_{\text{prev}} = 0$ with sufficient history; `"n/d"` / `null` if $N_{\text{prev}} < 30$ or coverage missing). Momentum $m = N_{3\text{m}} / N_{3\text{m}, y-1} - 1$. |
| **K8** | Devis reçus ($Q_{50}$) | $\text{median}(\text{quotes\_count})$ where `devis_received_count > 0` (`null` if sample $< 5$) + mean kept |
| **K9** | Probabilité de base ($p_0$) | $1 / \max(Q_{50}, 1)$ (illustrative baseline only, not a win forecast) |
| **K10** | Concentration gagnants | $w_j = V_j / V_s$, $\text{HHI} = \sum_j (100 w_j)^2 \in [0, 10000]$; $CR_3, CR_{10}$. `< 1500` Fragmenté, `1500..2500` Modéré, `> 2500` Concentré. |
| **K11** | Part captive | Over $W \cup W_{\text{prev}}$, pairs $(b, s)$ with $N_{b,s} \ge 5$ and top-winner share $\ge 60\%$ are captive; $\text{captive\_share} = \sum_{\text{captive}} V / V_s$. `< 15%` faible, `15–35%` moyenne, `> 35%` élevée. |
| **K12** | Demande récurrente | $B_s$ distinct buyers in $W$; $\text{repeat\_buyer\_rate} = |\{b: N_{b,s} \ge 3\}| / B_s$; $\text{top10\_buyer\_share}$ (risk $> 60\%$). |
| **K13** | Régularité ($R$) | $\text{clip}(1 - \text{std}(N_m) / \text{mean}(N_m), 0, 1)$ across months in $W$. |
| **K14** | Rentabilité / offre | $p_{\text{win}} = \text{clamp}(p_0 \cdot \text{fit\_uplift}, 0, 0.5)$ ($\text{fit\_uplift}=1.0$ by default); $\text{profit\_per\_win} = P_{50,\text{addr}} \cdot \text{margin}$; $\text{cost\_per\_bid} = \text{hours\_per\_bid} \cdot \text{hourly\_cost}$; $\text{EV}_{\text{bid}} = p_{\text{win}} \cdot \text{profit\_per\_win} - \text{cost\_per\_bid}$; $\text{ratio} = (p_{\text{win}} \cdot \text{profit\_per\_win}) / \text{cost\_per\_bid}$; $\text{bids\_per\_win} = 1 / p_{\text{win}}$; $\text{break\_even\_ticket} = \text{cost\_per\_bid} / (p_{\text{win}} \cdot \text{margin})$. Defaults: `15%`, `2 h`, `250 DH/h`. Labels: `>= 1.5` Rentable, `1.0..1.5` Limite, `< 1.0` Non rentable à ce rythme. |
| **K15** | Confiance | $\text{conf} = \min(1, N_s / 100)$. `Haute` if $\text{conf} = 1 \land N_{\text{addr}} \ge 50$, `Moyenne` if $\text{conf} \ge 0.5$, else `Faible`. |
| **K16** | Timing (light) | Requires $\ge 2$ full years of history. $SI_{\text{next}} = \bar{N}_{\text{next 60d}} / \bar{N}_{\text{any 60d}}$. `>= 1.2` Fenêtre ouverte, `< 0.8` Creux, `curr >= 1.2 & next < 0.9` Fenêtre en fermeture, else Normal. |
| **K17** | Géographie | Top 3 regions & $\text{my\_regions\_share}$. Derived from `Buyer.region`, falling back to city→region normalization (`Buyer.city`); missing coverage logged in `data_gaps`. |

---

## 3. Opportunity Score, Matrix & Verdict

Sub-scores across ranked niches ($N_s \ge 30$, classified):
- $S_{\text{size}} = \text{pct\_rank}(V_{\text{addr}})$ (weight `0.30`)
- $S_{\text{access}} = 0.40(1 - \text{pct\_rank}(Q_{50})) + 0.30(1 - \text{pct\_rank}(\text{HHI})) + 0.30(1 - \text{pct\_rank}(\text{captive\_share}))$ (weight `0.25`)
- $S_{\text{fit}} = \min(1, F_s / 0.5)$ (weight `0.20`)
- $S_{\text{growth}} = \text{pct\_rank}(g_{\text{adj}})$ where $g_{\text{adj}} = g_V \cdot \min(1, N_{\text{prev}} / 100)$ (`0.5` neutral when history absent) (weight `0.15`)
- $S_{\text{recur}} = 0.5 \cdot \text{repeat\_buyer\_rate} + 0.5 \cdot R$ (weight `0.10`)

- $\text{OS}_{\text{raw}} = 100 \sum w_k S_k$
- $\text{OS} = \text{conf} \cdot \text{OS}_{\text{raw}} + (1 - \text{conf}) \cdot \text{median}(\text{OS}_{\text{raw}})$
- Matrix coordinates: $\text{Attractiveness} = 0.5 S_{\text{size}} + 0.3 S_{\text{growth}} + 0.2 S_{\text{recur}}$, $\text{Accessibility} = S_{\text{access}}$.

Verdicts (strict evaluation order):
1. `N < 30` → `Données insuffisantes`
2. `S_fit < 0.15` or (`viability_ratio is not None and viability_ratio < 0.5`) or `OS < 35` → `À éviter`
3. `OS >= 65` and (`viability_ratio is None or viability_ratio >= 1.0`) and `F_s >= 0.3` and `confidence in ('Moyenne', 'Haute')` → `Prioriser`
4. `OS >= 50` or (`g_V is not None and g_V >= 0.25 and confidence in ('Moyenne', 'Haute')`) → `Explorer`
5. Otherwise → `Surveiller`

---

## 4. Schema Mapping & Observed Prod Data Gaps (Dec 2026)

| Conceptual Field | Real Column / Source | Observed Coverage (Prod) |
| --- | --- | --- |
| `procedure_type` | `Tender.source_type`, `Award.compound_ref_key`, `Award.tender_id` | 58,505 BDC / 16,208 AO |
| `amount_dh` | `Award.amount_ttc`, `Award.tax_basis` | BDC: 100% (48,875); AO: 2.8% (458) |
| `quotes_count` | `Award.devis_received_count` | BDC: 100%; AO: 1.7% |
| `buyer_region` | `Buyer.region` (`0%`) → fallback `Buyer.city` (`58.9%`) map | Partial (~59% buyers mapped) |
| `winner_id` | `Award.winner_key` (`winner_identifier` unused) | 100% named BDC winners |
| `sector_slug` | `Award.sector_slug` | 100% non-null; `autre` = 12.7% BDC |
| `award_date` | `Award.published_at` (`Africa/Casablanca`) | 2026-01-01 .. 2026-12-15 (no 2025 `W_prev` yet) |
