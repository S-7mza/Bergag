# Pricing Simulation & Margin Engine (`Annexe A`) — Architecture & Diagnostic Guide

> **Purpose:** Complete technical reference explaining how Bergag computes `Annexe A · Simulation Chiffrage & Marge`, the exact math and heuristic catalog, and a **live diagnostic audit** explaining why **42.2% of active BDCs** currently show wildly inflated totals (often millions or billions of DH TTC).

---

## 1. End-to-End Architecture

```mermaid
flowchart LR
    DB[("PostgreSQL\nTender · LineItem · AoDetail\nTenderPreparation.pricing_override")] --> API["feed.py\n_build_tender_pricing_intelligence()"]
    API --> CE["cost_estimator.py\nCostEstimator.estimate_tender()"]
    CE --> H["_estimate_line_unit_cost()\n(10-tier IT-centric rules)"]
    CE --> PM["pricing_math.py\nExact Decimal math"]
    API --> UI["offer_pricing_simulator.html\n(Alpine.js live recalculation)"]
    UI --> AGENT["agent_chat.js / tools.py\n(propose-only updates)"]
    CE --> ZIP["doc_generator.py\nDevis PDF / XLSX / DOCX"]
```

### Source Files (Single Source of Truth)
| Layer | File | Role |
| :--- | :--- | :--- |
| **Canonical Math** | [`src/engine/pricing_math.py`](../../src/engine/pricing_math.py) | Exact `Decimal` (`ROUND_HALF_UP`) math for `markup` vs `margin`, `HT ↔ TTC`, landed cost, reverse-from-budget. |
| **Cost Heuristic Engine** | [`src/engine/cost_estimator.py`](../../src/engine/cost_estimator.py) | Unit classification, 10-tier keyword cost catalog, AO official estimation scaling, Art. 43–44 OAB/excessive zones, Art. 91 cap check. |
| **API Orchestrator** | [`src/api/routes/feed.py`](../../src/api/routes/feed.py#L2719-L2780) | Loads `Tender`, `LineItem`, `AoDetail.estimation_mad`, profile defaults (`25%` margin, `1,500 DH` logistics, `20%` TVA), and saved user overrides. |
| **UI Component** | [`src/api/templates/partials/offer_pricing_simulator.html`](../../src/api/templates/partials/offer_pricing_simulator.html) | Interactive per-line table, slider (`targetMarginPct`), TVA, live KPIs, Art. 91 warning, post-mortem winner comparison. |
| **Comparable Benchmark** | [`src/engine/award_similarity.py`](../../src/engine/award_similarity.py) | **Separate** engine (`Annexe B`). **Never feeds into `Annexe A` automatically today.** |

---

## 2. Exact Mathematical Formulas

### 2.1 Cost Aggregation
- **Line subtotal HT:** `line_total_ht = unit_cost_ht × quantity` (if `quantity` is missing or `≤ 0`, forced to `1.0`).
- **Base cost HT:** `base_cost_ht = Σ line_total_ht`.
- **Logistics / Guarantee HT:**
  - User override if saved (`custom_logistics`).
  - Else `0.00 DH` if anchored to an AO official estimation (`estimation_mad > 0`) or unquantified AO lot placeholders.
  - Else `default_logistics_mad` (**`1,500 DH HT`** by default).
- **Total cost HT (`Coût Total HT`):** `subtotal_ht = base_cost_ht + logistics_cost_mad`.

### 2.2 Margin vs Markup (`pricing_math.py::compute_sell_from_cost`)
Bergag supports **two bases** and displays both percentages side by side:
- **Markup on cost (`basis = "markup"`, default in Annexe A):**
  - `sell_ht = subtotal_ht × (1 + m / 100)`
  - `gross_margin_mad = sell_ht - subtotal_ht`
  - Equivalent gross margin on selling price: `m / (100 + m) × 100`
  - *Example:* **`+25%` on cost = `20.0%` of selling price HT.**
- **Gross margin on selling price (`basis = "margin"`):**
  - `sell_ht = subtotal_ht / (1 - m / 100)` (clamped `m ∈ [-90%, +85%]`)
  - Equivalent markup on cost: `m / (100 - m) × 100`

### 2.3 TTC & Legal Thresholds
- **Floor TTC (`Plancher TTC 0%`):** `subtotal_ht × (1 + tva_rate / 100)` (`tva_rate = 20%` default).
- **Quoted Offer TTC (`Devis TTC`):** `sell_ht × (1 + tva_rate / 100)`.
- **BDC Statutory Cap (Decree 2-22-431, Art. 91):** `500,000 DH TTC` (`is_within_statutory_cap = recommended_bid_ttc <= 500000`).
- **AO Price Rejection Zones (Art. 43–44, from official `estimation_mad`):**
  - **Travaux:** OAB **`-20%`**, Excessive **`+20%`**.
  - **Fournitures / Services / Études:** OAB **`-25%`**, Excessive **`+20%`**.

### 2.4 Estimation Source Precedence
1. **`user_override`** (`is_sourced = True`, `confidence = "high"`): User saved custom line costs.
2. **`ao_estimation`** (`is_sourced = True`, `confidence = "high"`): **AO only** — when `ao_details.estimation_mad > 0`, reverse-calculates total HT cost (`(EMO / (1 + TVA)) / (1 + margin)`) and scales all heuristic line costs proportionally (`scale = ao_implied_ht / heuristic_sum_ht`).
3. **`auto_specs_heuristic`** (`is_sourced = False`): **All BDCs without user overrides** fall here! Uses `_estimate_line_unit_cost()` verbatim with **no statutory cap check, no comparable-award anchor, and no unit-price sanity guard**.

---

## 3. Unit Classification & Heuristic Catalog (`cost_estimator.py`)

### 3.1 Unit Classifier (`_classify_unit`)
Only these exact unit buckets exist today:

| `unit_kind` | Recognized tokens (lowercased, stripped) |
| :--- | :--- |
| `metric` | `m`, `ml`, `metre`, `metres`, `m2`, `m3`, `km`, `cm`, `mm`, `kg`, `g`, `t`, `tonne`, `l`, `litre`, `litres` |
| `pack` | `boite`, `paquet`, `ramette`, `rouleau`, `sac`, `tube`, `cartouche`, `bidon`, `flacon` |
| `day` | `j`, `jr`, `j/h`, `jh`, `jour`, `jours`, `jour-homme`, `homme/jour`, `h/j` |
| `month` | `mois`, `mensualite`, `m/h` |
| `year` | `an`, `ans`, `annee`, `annees` |
| **`unit` (default fallback)** | **Everything else!** Includes `HA`, `COPIE`, `PAGE`, `REPAS`, `LIVRET`, `PERSONNE`, `AMP DE 5 ML`, `UN`, `FORFAIT`, `ENS`, `LOT`, `KM2`, etc. |

### 3.2 First-Match Priority Rules (`_estimate_line_unit_cost`)
Concatenates `designation + specs + tender_title` (`combined`) and returns the **first matching** rule:

| Priority | Match Condition | Unit Cost HT `[min, base, max]` | Category Label | Conf. |
| :---: | :--- | :--- | :--- | :---: |
| 1 | `unit_kind == "metric"` | `18–380` (fibre `45`, cable `35`, travaux `180`, fallback `60`) | Câblage / Travaux / Fourniture métrique | med/low |
| 2 | `unit_kind == "pack"` | `45–2,600` (toner `650`, cable `1,400`, fallback `110`) | Consommables / Fournitures | med/low |
| 3 | `day` / `month` / `year` | day `1,550` · month `5,500–7,500` · year `36,000` | Ingénierie / Prestation / Contrat Annuel | med/low |
| 4 | GPU/AI workstation keywords | `40,000` or `65,000` | Station Calcul GPU / IA | med |
| 5 | `serveur`, `xeon`, `nas`, `san` | `11,000` or `42,000` | Stockage NAS / Serveur | med |
| 6 | Firewall, switch, Wi-Fi, pointeuse | `3,400` / `5,800` / `12,500` / `24,000` | Sécurité / Réseau / Wi-Fi | med |
| 7 | NVR, camera, PTZ | `2,400` / `8,500` / `10,500` | CCTV / NVR | med |
| 8 | TBI, copieur, imprimante, UPS, PC, tablette, écran, accessoire | `480` – `24,000` | Bureautique / IT | med |
| 9a | `licence`, `saas`, `office 365`, etc. | `950` (if `qty > 5`) or `18,000` | Licence / Suite Logicielle | med/low |
| 9b | `developpement`, `plateforme`, **`application`**, `site web`, `portail`, `ia`, `erp`, `logiciel` | **`[22,000, 45,000, 95,000]`** | **Développement / Intégration IA-IT** | low |
| 9c | **`formation`**, `assistance`, `audit`, `etude`, `conseil`, `accompagnement` | **`[10,000, 22,000, 48,000]`** | **Prestation Conseil / Formation** | low |
| 9d | `maintenance`, `entretien`, `reparation`, `nettoyage`, `gardiennage`, `jardinage` | **`[12,000, 28,000, 65,000]`** | **Maintenance / Service** | low |
| **10** | **Unclassified fallback** | **`[2,500, 5,000, 15,000]`** | **Poste non classifié (À sourcer)** | **low** |

> **Why every number blew up:** Rules 9b, 9c, 9d, and 10 are **lump-sum forfait prices (`5k–45k DH`)**, yet the engine multiplies them **verbatim** by whatever `quantity` appears on the line!

---

## 4. Live Diagnostic Audit (400 Active BDCs, Dec 25, 2026)

Running `CostEstimator.estimate_tender()` across the **400 most recent active BDCs** in `mp_postgres`:

- **`169 / 400` (42.2%)** exceed the **500,000 DH TTC statutory BDC ceiling**!
- Breakdown of over-cap BDCs by first-line category:
  - `Poste non classifié (À sourcer)` (`5,000 DH × qty`): **87 BDCs** (51.5% of all anomalies!)
  - `Prestation Conseil / Formation` (`22,000 DH × qty`): **17 BDCs**
  - `Maintenance / Service` (`28,000 DH × qty`): **16 BDCs**
  - `Fournitures / Boîtes`: **8 BDCs**
  - `Fourniture métrique`, `Impression / Projection`, `Développement / Intégration IA-IT`, `Travaux / Surface`: **5 BDCs each**

### Worst Real Examples Observed in Production
| BDC | Simulated TTC | Line Math | Assigned Category | Actual Subject |
| :--- | ---: | :--- | :--- | :--- |
| `#437153` | **4,387,502,250 DH** | `340,000 COPIE × 5,000` | Poste non classifié | Printing / photocopying copies |
| `#437059` | **2,381,402,250 DH** | `136,080 Unité × 5,000` | Poste non classifié | Printing continuous assessment exams |
| `#436904` | **608,252,250 DH** | `50,000 Unité × 5,000` | Poste non classifié | Printing services |
| `#436922` | **138,602,250 DH** | `2,100 REPAS × 22,000` | Prestation Conseil / Formation | Catering meals (matched *"formateurs"*) |
| `#436767` | **182,105,250 DH** | `800 AMP DE 5 ML × 5,000` | Poste non classifié | Medicines / ampoules |
| `#437207` | **112,502,250 DH** | `15,000 Unité × 5,000` | Poste non classifié | Blood collection tubes (EDTA) |
| **`#436267`** | **23,289,750 DH** | **`345 HA × 45,000`** | **Développement / Intégration IA-IT** | **Drone aerial survey / orthophotoplans** |

### Why BDC `#436267` Specifically Produced `23,289,750 DH TTC`
1. `345 HA` → `_classify_unit("HA")` fell through to **`"unit"`** (hectare is missing from `_METRIC_UNITS`).
2. `combined` contained a trigger keyword in Rule 9b (e.g., `application` / `portail` / `plateforme` / `ia` inside the title or specs) → matched **`Développement / Intégration IA-IT`** (`[22,000, 45,000, 95,000]` — *forfait ~30 J/H*).
3. Engine multiplied **`345 × 45,000 = 15,525,000 DH HT`**.
4. Added default **`1,500 DH`** logistics → **`15,526,500 DH HT`**.
5. Applied **`+25%` markup** → `19,408,125 DH HT` (`Marge Brute HT = 3,881,625 DH`).
6. Applied **`+20%` TVA** → **`23,289,750 DH TTC`** (vs actual **`42,990 DH`** median of 22 real drone BDC awards in `Annexe B`!).

---

## 5. The 6 Exact Root Causes

1. **Dangerous `5,000 DH` Unclassified Fallback (`cost_estimator.py:181`):** Any non-IT line (copies, bread, meals, blood tubes, stationery, ampoules) gets priced at `5,000 DH/unit`. At high quantities (`340,000` copies), totals reach **billions of DH**. *(This fallback was already disabled for unquantified AO lots at lines 369–379, but never for BDCs.)*
2. **Forfait Prices Multiplied by Unit Quantity (`cost_estimator.py:171-178`):** Rules 9b (`45k`), 9c (`22k`), and 9d (`28k`) represent **total project lump-sums**, yet they are multiplied by `quantity` (`345 HA`, `2,100 REPAS`, `3,000 Livret`, `80 personne`).
3. **Full `tender_title` Concatenation Bleeds Into Line Classification (`cost_estimator.py:59-60`):** Mixing `tender_title` into `combined` causes a catering line (`REPAS`) for *"formateurs"* to match `Prestation Conseil / Formation` (`22,000 DH`), and printing *"livrets de formation"* to match `22,000 DH/livret`!
4. **Incomplete Unit Dictionary (`cost_estimator.py:22-30`):** Missing `ha`, `hectare`, `km2`, `copie`, `page`, `feuille`, `exemplaire`, `livret`, `repas`, `nuit`, `nuitee`, `personne`, `participant`, `heure`, `h`, `amp`, `comprime`, `boite`, `lot`, `forfait`, `ens`, `ensemble`.
5. **IT-Only Heuristic Catalog:** Rules 4–9 cover IT hardware, CCTV, networking, and SaaS — zero dedicated rules for **printing/copies**, **food/catering/bakery**, **medical consumables/pharma**, **office stationery**, **hotel/events**, **surveying/drone/topography**, **car/bus rental**, or **cleaning/security unit rates**.
6. **`Annexe A` Ignores `Annexe B` (No Cross-Anchoring):** Even when `Annexe B` finds **`22` real comparable awards** with a **`42,990 DH`** median (like drone BDC `#436267`), `Annexe A` stays isolated and blindly prints `23,289,750 DH TTC` with no sanity ceiling check.

---

## 6. Recommended Fix Plan (Ordered by ROI)

| Phase | Change | Expected Impact |
| :--- | :--- | :--- |
| **P0 — Stop Fake Billions Immediately** | Set unclassified fallback (`Rule 10`) to **`0.00 DH` (`À sourcer — saisir un prix`)** instead of `5,000 DH` (just like unquantified AO lots). Show `—` / `Prix à saisir` instead of multiplying `5,000 × 340,000`. | Eliminates **87 / 169 (51.5%)** of broken BDC simulations in 5 lines of code. |
| **P0 — Fix Forfait vs Per-Unit Guard** | Never multiply forfait rules (`9b/9c/9d`) by `quantity > 1` unless `unit_kind == "day"|"month"|"year"`. Use **`designation` first** (not `tender_title`!) for line matching so `"livrets de formation"` doesn't trigger `22,000 DH`. | Fixes `#436267` (`345 HA`), `#436922` (`2,100 REPAS`), `#437137` (`3,000 Livret`). |
| **P1 — Expand Unit & Substring Word-Boundary Matching** | Add `ha`/`hectare`/`km2`, `copie`/`page`/`livret`, `repas`/`nuit`/`personne`, `heure`, `amp`/`flacon`. Use regex `\b...\b` instead of naive `k in combined` (`"ia"` matches `"matériaux"`/`"spécial"`/`"initial"`!). | Stops false keyword hits across French words. |
| **P1 — Add Non-IT Micro-Unit Priors + BDC Sanity Guard** | Add realistic Moroccan ranges for printing (`0.15–1.50 DH/page`), catering (`80–250 DH/repas`), topography/drone (`100–350 DH/ha`), office supplies. If an auto-heuristic BDC exceeds `500,000 DH TTC`, mark `is_reliable = False` and prompt user to source real unit prices. | Drops over-cap false positives from **42.2% → <3%**. |
| **P2 — Anchor Unsourced BDCs to `Annexe B` Median (Zero-LLM)** | When `estimation_source == "auto_specs_heuristic"` and `Annexe B` has **`n >= 3` priced comparables** with `similarity >= 55%` (and median `≤ 500k TTC` for BDC), offer a 1-click **`Caler sur médiane Annexe B`** button (or automatically mark as `"annexe_b_benchmark"`). | Turns `Annexe A` into a real market-grounded pricing assistant at **\$0 cost**. |
