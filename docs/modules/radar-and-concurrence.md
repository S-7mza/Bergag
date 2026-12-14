# Radar & Concurrence (`/radar`) — Architecture, Dashboards & Diagnostic Guide

> **Audience:** AI coding agents & engineers diagnosing, testing, or extending [`https://bergag.nexenflow.com/radar`](https://bergag.nexenflow.com/radar).  
> **Scope:** All 6 Radar workspaces (Acheteurs, Concurrents, Société 360°, Acheteur 360°, Marché & Saisonnalité, Segments & Signaux d'Intégrité), shared read-only links, A4 PDF export, and Count-vs-Value AO handling.

---

## 1. File Map (Single Source of Truth)

| Layer | File | Responsibility |
| :--- | :--- | :--- |
| **Competitor & Market Engine** | `src/engine/competitor_radar.py` | `CompetitorRadar`: Top competitors, Company 360°, Market sector overview, AO awards list, Data quality, YAML sector catalog |
| **Buyer & Seasonality Engine** | `src/engine/buyer_radar.py` | `BuyerRadar`: Art. 91 spend velocity, AO buyer ranking (`_get_ao_buyers_ranking`), Buyer 360°, Seasonality (`award` vs `publication`) |
| **Segmentation & Integrity Engine** | `src/engine/radar_segmentation.py` | `RadarSegmentationEngine`: Full-DB SQL segmentation of Companies & Buyers + 5 Anomaly/Anti-fraud signals |
| **PDF Export Engine** | `src/engine/pdf_radar.py` | `build_radar_entity_pdf_bytes`: ReportLab A4 PDF for Company 360° & Buyer 360° (Count + MAD + `Est. MO` + `N/P`) |
| **Analytics API** | `src/api/routes/analytics.py` | `/api/analytics/*` endpoints + Redis caching (`bergag:radar:*`, 300s TTL) |
| **External Share API** | `src/api/routes/radar_shares.py` | `/api/analytics/shares` & `/share/radar/{token}` read-only expiring links with optional PIN |
| **UI Template & Share View** | `src/api/templates/pages/radar.html`, `radar_share_view.html` | Alpine.js + Tailwind views for all 6 workspaces and external read-only view |
| **Page Controller** | `src/api/static/js/pages/radar.js` | State, `fetchMarketRadar()`, `openCompetitorDossier()`, `openBuyerDashboard()`, `openSegmentationTab()`, chart filters |
| **Tests** | `tests/test_radar_data_trust.py`, `tests/test_radar_dossier.py`, `tests/test_radar_segmentation.py`, `tests/test_pages_architecture.py` | Offline unit, API, PDF, and UI marker regression tests |

---

## 2. Core Data Invariants

1. **Contract Scopes (`source_type`: `'bdc' | 'ao' | 'all'`):**
   - AO detection expression `_is_ao_award_expr()` (`competitor_radar.py`) matches any `Award` where:
     - `Tender.source_type == "ao"`, **OR**
     - `Award.compound_ref_key LIKE "AO:%"`, **OR**
     - `Award.tender_id >= 10_000_000_000`.
2. **Placeholder & Non-Company Winners:**
   - AO notices whose attributaire is only inside the PV PDF are stored with `winner_name = "Attribué (Voir Avis AO)"` (`AO_PLACEHOLDER_WINNER`).
   - `_named_winner_expr()` and `is_non_company_winner()` exclude placeholders and evaluation criteria (`"offre la plus avantageuse"`, `"moins-disant"`, etc.) from Company leaderboards and `distinct_winners`, while retaining them in market volume/counts and surfacing `unnamed_ao_count` in Buyer 360°.
3. **Count vs Value (`Nombre` vs `Montant DH`) for Unpriced AOs:**
   - Many AO awards publish `amount_ttc = 0.00` (`Montant N/P`).
   - **Priced-only averages:** `avg_mad`, `avg_contract_mad`, `avg_ticket_mad`, `avg_amount_mad` always divide strictly by `priced_count` (`amount_ttc > 0`), never by total contracts.
   - **Dual shares & auto-mode:** Breakdowns expose both `share_count_pct` and `share_mad_pct` (and `q4_count_pct` / `q4_mad_pct`). When `total_mad <= 0` or `(source_type == 'ao' and priced_ratio_pct < 50%)`, `default_metric` resolves to `"count"`.
   - **Unpriced Ticket Bucket:** `_compute_ticket_distribution()` appends `"Montant non publié"` (`is_unpriced=True`, clickable in UI via `_matchesAmountBand`) and accumulates `AoDetail.estimation_mad` as reference (`estimated_mad`).
4. **Canonical Grouping:**
   - Company name variants (e.g. `OMNI DATA SARL`, `OMNIDATA SA`) merge via `Award.winner_key` / `company_group_key()`.
   - Sectors come dynamically from `src/profiles/configs/*.yaml` via `get_radar_sector_catalog()` and persisted `Award.sector_slug`.

---

## 3. The 6 Dashboards / Workspaces in `/radar`

### Workspace 1 — `🏛️ Acheteurs` (`mobileTab === 'buyers'`)
- **BDC / Consolidated (`source_type = 'bdc' | 'all'`):** Tracks annual BDC spend against **500,000 MAD/year** (Decree 2-22-431 **Art. 91**) per `ligne budgétaire` (`sector_slug`), flagging `>= 80%` (`ao_imminent` / `critical`), `available`, and `monopoly` buyers.
- **AO (`source_type = 'ao'`):** Calls `BuyerRadar._get_ao_buyers_ranking()` via `/api/analytics/buyers?source_type=ao`, ranking buyers by **AO count + volume**, showing `ao_priced_count / ao_count`, `ao_estimated_mad` fallback, `open_ao_count` (active `Tender`s), and `unnamed_ao_count` (PV PDFs). Filter chips: `Tous`, `💰 AO Chiffrés`, `📢 AO En Cours`, `🔒 Captifs`.

### Workspace 2 — `🏆 Concurrents` (`mobileTab === 'competitors'`)
- Powered by `CompetitorRadar.get_top_competitors()`.
- Sort chips: `CA Total` (`amount`), `Nb marchés / Nb AO gagnés` (`wins` — auto-selected when switching to `AO`), `Ticket moyen` (`avg_amount`).
- Displays `Montant N/P` / `N/P` honestly instead of `0 DH`, and `(X ch.)` when unpriced AOs exist.

### Workspace 3 — `🏢 Société 360°` (`mobileTab === 'company'`)
- Triggered by clicking any competitor or searching in `#radar-company-search` (or `?tab=company&competitor=...`).
- **5 KPIs:** CA Attribué (or `N marché(s)` when unpriced) + `priced/total`, Prix Médian & IQR (`P25–P75`), Concurrence Devis (BDC/All) or Décote AO vs Est. MO (AO), Procédures & Caution / Concentration Top 1, Portefeuille Acheteurs & 90j velocity.
- **Interactive Charts (with `📊 Nb | 💰 DH` toggle):**
  - `📅 Activité Mensuelle` (clickable bars -> filters `recent_wins` by month; `companyMonthlyBarHeight()` scales by `count` or `total_mad`).
  - `💰 Tranches de Montants` (clickable bands including `"Montant non publié"`).
  - `🧭 Spécialisation Secteurs` (clickable sector filter).
  - `📉 Distribution Décotes AO` (AO) or `⚖️ Élasticité Prix / Devis` (BDC) + `📈 Trajectoire Pluriannuelle`.
- **Sub-tabs:** `🏛️ Top Acheteurs`, `📜 Historique Contrats`, `⚔️ Rivaux & Comparatif Direct` (`/api/analytics/competitors-compare`).
- **Export & Share:** A4 PDF (`/api/analytics/export-pdf?entity_type=company`) & expiring share link (`/api/analytics/shares`).

### Workspace 4 — `🏛️ Acheteur 360°` (`mobileTab === 'buyer'`)
- Triggered by clicking any buyer or searching in `#radar-company-search` (or `?tab=buyer&buyer_entity=...`).
- Mirrors Company 360° with buyer-specific intelligence:
  - `Top Attributaires` (`top_winners`) + PV PDF notice when `unnamed_ao_count > 0`.
  - `Art. 91` tab (`lignes_budgetaires` BDC ceiling breakdown, hidden in pure `AO` mode).
  - `Contrats` tab (`recent_awards` with clickable month/band/sector/devis/discount filters) + Active Consultations & AO Awards cards.

### Workspace 5 — `📊 Marché` (`mobileTab === 'market'`)
- **4 KPIs:** Volume & Marchés (`priced_awards / total_awards`), Ticket moyen, Attributaires actifs, Acheteurs actifs.
- **🧭 Matrice Saisonnière par Secteur:** `📊 Nb | 💰 DH` switcher (`marketSectorMetric`), 12-month sparklines (`monthly_shares` vs `monthly_count_shares`), `Pic` & `Fenêtre` (sweet spot = high volume / low devis).
- **📅 Saisonnalité Budgétaire (12 mois):** Dual `date_basis` (`award` = `Award.published_at` vs `publication` = `Tender.published_at` with `AoDetail.estimation_mad` fallback), 4 metrics (`DH`, `Marchés`, `Moy/marché`, `Rythme/j` normalized by `active_days`), Q4 concentration, and `day_coverage_pct`.
- **🏛️ Appels d'Offres (AO) Attribués:** Lists recent AO awards (`/api/analytics/ao-awards`) with `Est. MO` fallback and direct `/ao/{tender_id}` links.

### Workspace 6 — `🧩 Segments & Alertes` (`mobileTab === 'segments'`)
- Powered by `RadarSegmentationEngine.get_segmentation_dashboard()` (`/api/analytics/segmentation`). Analyzes **100% of matching entities in DB** (no pre-aggregation limit on SQL `GROUP BY`).
- **3 Sub-views:**
  1. **`🏆 Concurrents`:** Segments by competitive posture (`price_fighter`, `captive_specialist`, `ao_specialist`, `balanced`, `unknown`) & Core Price Zones (`<50k`, `50k–200k`, `200k–500k`, `>500k AO`, `Montant N/P`).
  2. **`🏛️ Acheteurs`:** Segments by buying posture (`locked_captive`, `ao_imminent`, `open_competitive`, `high_volume_ao`, `standard`) & Core Price Zones.
  3. **`🚨 Anomalies`:** Entities ranked by `risk_score` (`0–100`) across 5 objective integrity flags:
     - `bdc_splitting`: `>= 3` BDCs > `500k MAD` on same buyer + sector.
     - `near_ceiling_cluster`: `>= 2` BDCs in `450k–500k` or any BDC `> 500k`.
     - `single_devis_lock`: `>= 3` wins at `1 devis` on same `Buyer × Winner` pair.
     - `extreme_ao_discount`: AO award `< -30%` or `> +20%` vs `AoDetail.estimation_mad`.
     - `high_infructueux`: `>= 3` `Infructueux` or `Annulé` procedures at buyer.

---

## 4. API Reference & Caching

| Endpoint | Engine Call | Redis Key Prefix (TTL 300s) |
| :--- | :--- | :--- |
| `GET /api/analytics/buyers` | `BuyerRadar.get_buyer_spending_velocity` | `bergag:radar:buyers:...` |
| `GET /api/analytics/buyers/search` | `BuyerRadar.search_buyers` | *(uncached)* |
| `GET /api/analytics/buyers/{name}` | `BuyerRadar.get_buyer_dossier` | *(uncached)* |
| `GET /api/analytics/competitors` | `CompetitorRadar.get_top_competitors` | `bergag:radar:comp:...` |
| `GET /api/analytics/competitors/{name}` | `CompetitorRadar.get_competitor_profile` | *(uncached)* |
| `GET /api/analytics/competitors-compare` | `get_competitor_profile` × 2 | *(uncached)* |
| `GET /api/analytics/sector-overview` | `CompetitorRadar.get_sector_market_overview` | `bergag:radar:sectors:...` |
| `GET /api/analytics/seasonality` | `BuyerRadar.get_seasonality_radar` | `bergag:radar:seasonality:...` |
| `GET /api/analytics/seasonality-by-sector` | `CompetitorRadar.get_sector_market_overview` | `bergag:radar:seasonality-matrix:...` |
| `GET /api/analytics/ao-awards` | `CompetitorRadar.get_ao_awards` | *(uncached)* |
| `GET /api/analytics/data-quality` | `CompetitorRadar.get_data_quality` | `bergag:radar:data-quality:...` |
| `GET /api/analytics/segmentation` | `RadarSegmentationEngine.get_segmentation_dashboard` | `bergag:radar:segmentation:v2:...` |
| `GET /api/analytics/export-pdf` | `build_radar_entity_pdf_bytes` | *(uncached)* |

---

## 5. Diagnostic Checklist for AI Agents

1. **UI changes not visible in browser / PWA:** Always check the `?v=` query string on `<script src="/static/js/pages/radar.js?v=...">` in `src/api/templates/pages/radar.html` and bump it after JS edits.
2. **Stale numbers after ingestion/backfill or engine changes:** Flush Redis `bergag:radar:*` keys (or bump cache key prefix like `:v2:`).
3. **`MagicMock` pitfalls in unit tests:** `int(MagicMock())` returns `1`. Always use `_safe_int_col()` / `isinstance(..., (int, float, Decimal))` when reading optional SQL columns.
4. **Run Radar test suite:**
   ```powershell
   pytest tests/test_radar_segmentation.py tests/test_radar_data_trust.py tests/test_radar_dossier.py tests/test_pages_architecture.py -v
   ```
