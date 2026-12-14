# Bergag Radar — KPI Contracts

> **Scope:** Exact formulas, denominators, source fields, and missing-data rules for every KPI across the 6 `/radar` workspaces, Data Quality, and PDF/Share exports.

---

## 1. Market Overview & Sector Matrix (`CompetitorRadar.get_sector_market_overview`)

| Display Label | API Field | Source Model & Field(s) | Filters / Date Basis | Formula & Denominator | Missing / Estimated Handling | Known Limitations |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Marchés attribués** | `total_awards` (`sectors[].awards_count`) | `Award.id` | `Award.status == 'Attribué'`, `source_type` (`bdc`/`ao`/`all`), `keyword`, `buyer`, `winner`, `year`/`months` (`Award.published_at`) | `COUNT(Award.id)` | Includes placeholder winners (`AO_PLACEHOLDER_WINNER`) in `ao`/`all` mode and unpriced awards (`amount_ttc <= 0`) | Excludes `Tender(status='awarded')` without an `Award` row |
| **Volume total** | `total_mad` (`sectors[].total_mad`) | `Award.amount_ttc` | Same as above | `SUM(Award.amount_ttc)` | `0.00` rows contribute `0` (tracked separately via `priced_awards` / `unpriced_awards`) | May include `estimation_mad` if copied at AO ingestion (`upsert_ao_award`) |
| **Ticket moyen** | `avg_ticket_mad` | `Award.amount_ttc` | Same as above | `SUM(amount_ttc WHERE > 0) / priced_awards` | Divides strictly by `priced_awards`; `0.0` if `priced_awards == 0` | — |
| **Part secteur (%)** | `sectors[].share_pct`, `share_count_pct`, `share_mad_pct` | `Award.amount_ttc`, `Award.id` | Same as above | `share_count_pct = count / total_awards * 100`; `share_mad_pct = s_mad / total_mad * 100` | `share_pct` uses `share_count_pct` when `default_metric == 'count'` (`total_mad <= 0` or `priced_awards * 2 < total_awards`) | — |
| **Attributaires actifs** | `distinct_winners` | `Award.winner_key`, `Award.winner_name` | `_named_winner_expr()` | `COUNT(DISTINCT COALESCE(NULLIF(winner_key,''), LOWER(winner_name)))` | Excludes `AO_PLACEHOLDER_WINNER` and evaluation phrases | Fuzzy typos not merged |

---

## 2. Seasonality Radar (`BuyerRadar.get_seasonality_radar`)

| Display Label | API Field | Source Model & Field(s) | Filters / Date Basis | Formula & Denominator | Missing / Estimated Handling | Known Limitations |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Volume mensuel** | `monthly_distribution[].total_mad` | `Award.amount_ttc` (award) or `COALESCE(Award.amount_ttc, AoDetail.estimation_mad, 0)` (publication) | `source_type`, `nature`, `keyword`, `buyer`, `winner`, `year`; `date_basis` (`award` = `Award.published_at`, `publication` = `Tender.published_at`) | `SUM(...)` grouped by month `1..12` | **`[decision required]`** `publication` basis mixes `estimation_mad` into `monthly_mad` when `Award` is missing; `award` basis sums `Award.amount_ttc` only | If `rows` is empty and `has_filters` is False, returns synthetic benchmark series |
| **Nb marchés / mois** | `monthly_distribution[].awards_count` | `Award.id` (`award`) or `DISTINCT Tender.portal_id` (`publication`) | Same as above | `COUNT(...)` per month | Counts both priced and unpriced records (`priced_count` tracked separately) | — |
| **Rythme / jour** | `monthly_distribution[].awards_per_day` | `Award.published_at` or `Tender.published_at` | Same as above | `awards_count / MAX(1, active_days)` | Normalizes for partial-month crawl coverage (`day_coverage_pct = active_days / days_in_month * 100`) | — |
| **Concentration T4 (%)** | `q4_concentration_pct`, `q4_awards_pct`, `q4_normalized_count_pct` | Monthly totals | Months `10, 11, 12` | `Q4_value / total_value * 100` | `q4_awards_pct` and `q4_normalized_count_pct` operate on counts regardless of missing prices | — |

---

## 3. Buyers Art. 91 & AO Velocity (`BuyerRadar.get_buyer_spending_velocity`)

| Display Label | API Field | Source Model & Field(s) | Filters / Date Basis | Formula & Denominator | Missing / Estimated Handling | Known Limitations |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Engagé / Plafond Art. 91** | `budget_exhaustion_pct`, `top_ligne.total_spent_mad` | `Award.amount_ttc`, `Award.sector_slug` | `source_type in ('bdc','all')`, `~is_ao_expr`, `Award.status == 'Attribué'`, `year` (`Award.published_at`, defaults to current year) | `MIN(100, ref_spent / 500_000 * 100)` where `ref_spent` = hottest `ligne_label` spend (or total spend if keyword-scoped) | Unpriced BDCs contribute `0` to spend | Groups by raw `Award.buyer_name_raw` |
| **Classement AO Acheteurs** | `ao_count`, `ao_priced_count`, `ao_total_mad`, `ao_estimated_mad`, `open_ao_count` | `Award`, `AoDetail`, `Tender` | `source_type == 'ao'`, `is_ao_expr`, optional `year` (defaults to all years) | Ordered by `ao_count DESC, ao_total_mad DESC`; `ao_avg_mad = ao_total_mad / ao_priced_count` | Shows `ao_estimated_mad` reference and `open_ao_count` when `ao_total_mad == 0` | — |

---

## 4. Company 360° & Buyer 360° (`get_competitor_profile` & `get_buyer_dossier`)

| Display Label | API Field | Source Model & Field(s) | Filters / Date Basis | Formula & Denominator | Missing / Estimated Handling | Known Limitations |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **CA / Budget Attribué** | `total_awarded_mad` / `summary_kpis.total_volume_mad` | `Award.amount_ttc` | `source_type`, `year` (`0` = all years), `nature`, `keyword`; `Award.published_at` | `SUM(amount_ttc)` across scoped wins | When `0` with contracts `> 0`, UI/PDF displays contract count + `priced_count / total` | Capped at `PROFILE_ROW_CAP = 5000` (`rows_truncated` flag) |
| **Prix Médian & IQR** | `price_corridor` (`p25_mad`, `median_mad`, `p75_mad`) | `Award.amount_ttc` | `amount_ttc > 0` | Linearly interpolated percentiles over ascending priced amounts (`sample_size`) | Excludes `<= 0`; returns `0.0` (`N/P` in UI/PDF) when `sample_size == 0` | — |
| **Décote AO vs Est. MO** | `ao_analytics.discount_stats.median_discount_pct` | `Award.amount_ttc`, `AoDetail.estimation_mad` | `amount_ttc > 0` AND `estimation_mad > 0` | `((amount_ttc - estimation_mad) / estimation_mad) * 100` | Computed strictly where both values exist (`sample_size`) | — |
| **Concurrence (Devis)** | `competition_profile.avg_devis_count`, `single_devis_pct`, `high_comp_pct` | `Award.devis_received_count` | `devis_received_count > 0` | Mean, `% == 1`, `% >= 5` over `devis_sample_size` | `None` (`N/C`) when `devis_sample_size == 0` | Typically populated on BDCs only |
| **Concentration Top 1 / Top 3** | `buyer_concentration` / `supplier_concentration` (`top1_share_pct`, `top3_share_pct`) | Grouped by `buyer_name_raw` or `winner_key` | Scoped awards | Uses `share_count_pct` when `default_metric == 'count'`, else `share_mad_pct` | Buyer 360° excludes `AO_PLACEHOLDER_WINNER` from `top_winners` and tracks `unnamed_ao_count` (`unnamed_ao_pct = unnamed_ao_count / scoped_count * 100`) | — |
| **Activité Mensuelle & T4** | `monthly_trend` (`months`, `q4_share_pct`, `q4_count_pct`, `q4_mad_pct`, `wins_90d`, `mad_90d`) | `Award.published_at`, `Award.amount_ttc` | Scoped awards | `Q4 / total * 100`; `90d` uses `now_utc - 90 days` | `q4_share_pct` switches to `q4_count_pct` when `default_metric == 'count'` | — |

---

## 5. Segmentation & Integrity Signals (`RadarSegmentationEngine.get_segmentation_dashboard`)

| Display Label | API Field | Source Model & Field(s) | Formula & Rules | Missing / Neutrality Notes |
| :--- | :--- | :--- | :--- | :--- |
| **Profils Concurrents** | `company_segments.profiles` | `Award`, `Tender`, `AoDetail` | Full-DB SQL `GROUP BY canon_winner`: `price_fighter` (`avg_devis >= 5` or `high_comp >= 40%` or `avg_disc <= -12%`), `captive_specialist` (`single_devis >= 45%` or `top1_buyer >= 65%`), `ao_specialist`, `balanced`, `unknown` | `avg_mad` divides by `priced_wins`; `unpriced` price zone tracks `priced_wins == 0` |
| **Profils Acheteurs** | `buyer_segments.profiles` | `Award`, `Tender`, `AoDetail` | Full-DB SQL `GROUP BY buyer_name_raw`: `locked_captive`, `ao_imminent` (`bdc_splitting` rows), `high_volume_ao`, `open_competitive`, `standard` | — |
| **Signaux d'Anomalie (`risk_score`)** | `integrity_anomalies.items` | `Award`, `AoDetail` | Objective heuristics: `bdc_splitting` (`>=3 BDC > 500k` on same buyer+sector), `near_ceiling_cluster` (`>=2 BDC 450k-500k` or `>500k`), `single_devis_lock` (`>=3` wins at `1 devis` on pair), `extreme_ao_discount` (`< -30%` or `> +20%`), `high_infructueux` (`>=3` Infructueux/Annulé) | Heuristic signals requiring human review — never legal conclusions of fraud |

---

## 6. Data Quality (`CompetitorRadar.get_data_quality`)

| Display Label | API Field | Formula |
| :--- | :--- | :--- |
| **Classées (%)** | `classified_pct` | `100 - unclassified_pct - not_enriched_pct` |
| **Chiffrées (%)** | `priced_pct` | `COUNT(amount_ttc > 0) / total_awards * 100` |
| **Titulaires nommés (%)** | `named_winner_pct` | `COUNT(_named_winner_expr()) / total_awards * 100` |
| **Score Fiabilité** | `trust_score` | `100 - min(40, not_enriched%*0.8) - min(25, unclassified%*0.8) - min(20, (100-priced%)*0.5) - min(15, (100-named%)*0.3)` |
| **BDC > 500k** | `bdc_over_cap` | `COUNT(~is_ao_expr AND amount_ttc > 500_000)` |
