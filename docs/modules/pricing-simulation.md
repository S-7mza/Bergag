# Pricing Simulation & Margin Engine (`Annexe A`) — Architecture & Diagnostic Guide

> **Purpose:** Technical reference explaining how Bergag computes `Annexe A · Simulation Chiffrage & Marge`, its exact math and heuristic catalog, a **reproducible live audit** of 400 active BDCs (`2026-12-25T19:12:19Z`), and the **revised remediation plan** incorporating our December 2026 architectural review.
>
> **Important framing:** `169 / 400` (`42.2%`) are **simulated commercial amounts** exceeding `500,000 DH TTC` — **not** 169 actual BDC amounts or 169 legal Art. 91 violations.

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
| **Canonical Math** | [`src/engine/pricing_math.py`](../../src/engine/pricing_math.py) | Exact `Decimal` (`ROUND_HALF_UP`) math for `markup` vs `margin`, `HT ↔ TTC`, `cost_service()`, `cost_product()`, `reverse_from_budget_ttc()`. |
| **Cost Heuristic Engine** | [`src/engine/cost_estimator.py`](../../src/engine/cost_estimator.py) | Unit classification, 10-tier keyword cost catalog, AO official estimation scaling, Art. 43–44 zones, standalone `500k` BDC check. |
| **API Orchestrator** | [`src/api/routes/feed.py`](../../src/api/routes/feed.py#L2719-L2780) | Loads `Tender`, `LineItem`, `AoDetail.estimation_mad`, profile defaults (`25%`, `1,500 DH`, `20%` TVA), and saved user overrides. |
| **UI Component** | [`src/api/templates/partials/offer_pricing_simulator.html`](../../src/api/templates/partials/offer_pricing_simulator.html) | Interactive line table, slider (`targetMarginPct`), TVA, live KPIs (JS float preview), standalone `> 500k` warning, post-mortem comparison. |
| **Comparable Benchmark** | [`src/engine/award_similarity.py`](../../src/engine/award_similarity.py) | **Separate** engine (`Annexe B`). Historical awarded **selling prices** — does **not** feed into `Annexe A` automatically today. |

---

## 2. Exact Mathematical Formulas & Known Design Flaws

### 2.1 Cost Aggregation
- **Line subtotal HT:** `line_total_ht = unit_cost_ht × quantity` (if `quantity` is missing or `≤ 0`, silently coerced to `1.0` at [`cost_estimator.py:353-355`](../../src/engine/cost_estimator.py#L353-L355)).
- **Base cost HT:** `base_cost_ht = Σ line_total_ht`.
- **Logistics / Guarantee HT:**
  - User override if saved (`custom_logistics`).
  - Else `0.00 DH` if anchored to an AO official estimation (`estimation_mad > 0`) or unquantified AO lot placeholders.
  - Else `default_logistics_mad` (**`1,500 DH HT`** by default).
  - *Gap:* Does not model delivery/transport, customs, installation, labour, subcontracting, warranty provisions, bank/guarantee fees, or working-capital financing separately.
- **Total cost HT:** `subtotal_ht = base_cost_ht + logistics_cost_mad`.

### 2.2 Margin vs Markup (`pricing_math.py::compute_sell_from_cost`)
`pricing_math.py` computes **both** bases accurately with `Decimal` and returns both equivalent percentages:
- **Markup on cost (`basis = "markup"`, default in Annexe A):**
  - `sell_ht = subtotal_ht × (1 + m / 100)`
  - Equivalent gross margin on selling price: `m / (100 + m) × 100`
  - *Example:* **`+25%` on cost = `20.0%` of selling price HT.**
- **Gross margin on selling price (`basis = "margin"`):**
  - `sell_ht = subtotal_ht / (1 - m / 100)` (clamped `m ∈ [-90%, +85%]`)
  - Equivalent markup on cost: `m / (100 - m) × 100`
- **UI label gap:** [`offer_pricing_simulator.html:280`](../../src/api/templates/partials/offer_pricing_simulator.html#L280) labels the input `✏️ Marge cible (%)` while defaulting to `markup` (line 296 clarifies `+25% sur coût = 20% du prix de vente HT`, so the math is right but the label is ambiguous).
- **Authoritative precision:** Backend uses `Decimal`; frontend recalculates interactively with JS floats. Saved quotes and generated exports must always rely on backend `Decimal` snapshots.

### 2.3 TTC & Legal Thresholds (Needs Decoupling)
- **Floor TTC (`Plancher TTC 0%`):** `subtotal_ht × (1 + tva_rate / 100)` (`tva_rate = 20%` default).
- **Quoted Offer TTC (`Devis TTC`):** `sell_ht × (1 + tva_rate / 100)`.
- **Current BDC cap check (`cost_estimator.py:471,482-483,504`, `offer_pricing_simulator.html:355-357`):**
  - Compares a **single simulated quote** against `500,000 DH TTC` and warns: *"votre devis dépasse le plafond légal Art. 91 de 500 000 DH TTC pour un Bon de Commande."*
  - **Legal correction:** Under Decree n° 2-22-431 **Art. 91**, the `500,000 DH TTC` limit is **cumulative within a budget year, per authorising/sub-authorising officer, per purchases of the same nature**, and subject to **Annex 4 eligibility**. A standalone simulated total `> 500k` must raise `PRICING_SANITY_WARNING`, **never** an automatic `ARTICLE_91_COMPLIANCE_RISK`.
- **AO Price Rejection Zones (`cost_estimator.py:185-188`):**
  - Currently models only `travaux` (`-20%` / `+20%`) and `default` (`-25%` / `+20%`, lumping fournitures, services, and études together).
  - **Legal gap:** Needs distinct treatment for **études** and CPS-dependent principal unit-price checks under Art. 43–44.

### 2.4 Estimation Source Precedence (Conflates Four Different Monetary Concepts)
1. **`user_override`** (`is_sourced = True`, `confidence = "high"`): Saved manual line costs — **flaw:** a manual number without a supplier quote/invoice is `MANUAL_UNVERIFIED`, not verified high-confidence evidence.
2. **`ao_estimation`** (`is_sourced = True`, `confidence = "high"`): Reverse-calculates `ao_implied_ht = (EMO / (1 + TVA)) / (1 + margin)` and scales heuristic lines proportionally (`cost_estimator.py:321-327, 384-407`) — **flaw:** confuses the **buyer's estimated budget** (`buyer_estimated_amount`) with Bergag's **supplier acquisition cost**. Should be relabeled `BUDGET_ALLOCATION_SCENARIO`.
3. **`auto_specs_heuristic`** (`is_sourced = False`): All BDCs without overrides fall through verbatim with no unit/pricing-basis guard and no defensible provenance.

---

## 3. Unit Classification & Heuristic Catalog (`cost_estimator.py`)

### 3.1 Unit Classifier (`_classify_unit`)
| `unit_kind` | Recognized tokens (lowercased, stripped) |
| :--- | :--- |
| `metric` | `m`, `ml`, `metre`, `metres`, `m2`, `m3`, `km`, `cm`, `mm`, `kg`, `g`, `t`, `tonne`, `l`, `litre`, `litres` |
| `pack` | `boite`, `paquet`, `ramette`, `rouleau`, `sac`, `tube`, `cartouche`, `bidon`, `flacon` |
| `day` | `j`, `jr`, `j/h`, `jh`, `jour`, `jours`, `jour-homme`, `homme/jour`, `h/j` |
| `month` | `mois`, `mensualite`, `m/h` |
| `year` | `an`, `ans`, `annee`, `annees` |
| **`unit` (default fallback)** | **Everything else** — including `HA`, `COPIE`, `PAGE`, `REPAS`, `LIVRET`, `PERSONNE`, `AMP DE 5 ML`, `UN`, `FORFAIT`, `ENS`, `LOT`, `KM2`. |

### 3.2 First-Match Priority Rules (`_estimate_line_unit_cost`)
Concatenates `designation + specs + tender_title` (`combined`) and returns the **first matching** rule:

| Priority | Match Condition (exact from `cost_estimator.py`) | Unit Cost HT `[min, base, max]` | Category Label | Conf. |
| :---: | :--- | :--- | :--- | :---: |
| 1 | `unit_kind == "metric"` | `18–380` (fibre `45`, cable `35`, travaux `180`, fallback `60`) | Câblage / Travaux / Fourniture métrique | med/low |
| 2 | `unit_kind == "pack"` | `45–2,600` (toner `650`, cable `1,400`, fallback `110`) | Consommables / Fournitures | med/low |
| 3 | `day` / `month` / `year` | day `1,550` · month `5,500–7,500` · year `36,000` | Ingénierie / Prestation / Contrat Annuel | med/low |
| 4 | GPU/AI workstation keywords | `40,000` or `65,000` | Station Calcul GPU / IA | med |
| 5 | `serveur`, `xeon`, `nas`, `san` | `11,000` or `42,000` | Stockage NAS / Serveur | med |
| 6 | Firewall, switch, Wi-Fi, pointeuse | `3,400` / `5,800` / `12,500` / `24,000` | Sécurité / Réseau / Wi-Fi | med |
| 7 | NVR, camera, PTZ | `2,400` / `8,500` / `10,500` | CCTV / NVR | med |
| 8 | TBI, copieur, imprimante, UPS, PC, tablette, écran, accessoire | `480` – `24,000` | Bureautique / IT | med |
| 9a | `licence`, `abonnement`, `saas`, `antivirus`, `office 365`, `microsoft 365`, `autocad`, `adobe` | `950` (if `qty > 5`) or `18,000` | Licence par Poste / Suite Logicielle | med/low |
| 9b | `developpement`, `plateforme`, `application`, `site web`, `refonte`, `portail`, `intelligence artificielle`, `chatbot`, `agent ia`, `erp`, `crm`, `logiciel`, `systeme d'information` | **`[22,000, 45,000, 95,000]`** | **Développement / Intégration IA-IT** | low |
| 9c | `formation`, `assistance`, `audit`, `etude`, `conseil`, `accompagnement` | **`[10,000, 22,000, 48,000]`** | **Prestation Conseil / Formation** | low |
| 9d | `maintenance`, `entretien`, `reparation`, `nettoyage`, `gardiennage`, `jardinage` | **`[12,000, 28,000, 65,000]`** | **Maintenance / Service** | low |
| **10** | **Unclassified fallback (`cost_estimator.py:181`)** | **`[2,500, 5,000, 15,000]`** | **Poste non classifié (À sourcer)** | **low** |

> *(Correction to earlier doc draft: Rule 9b checks `"intelligence artificielle", "chatbot", "agent ia"` — **not** standalone `"ia"`.)*

---

## 4. Reproducible Live Audit (400 Active BDCs)

### Audit Parameters
- **Executed:** `2026-12-25T19:12:19Z` (prod `mp_postgres` via `mp_web`)
- **Query filter:** `Tender.source_type == 'bdc' AND Tender.status == 'active' ORDER BY published_at DESC LIMIT 400`
- **Window:** `published_at` from `2026-12-25 12:18:00+00:00` to `2026-12-25 18:14:00+00:00`
- **Default parameters:** `default_logistics_mad = 1500.0`, `target_margin_pct = 25.0`, `margin_basis = "markup"`, `default_tva_rate = 20.0`

### Headline Metrics (Simulated Amounts, Not Actual BDC Amounts)
- **Simulated total `> 500,000 DH TTC`:** **`169 / 400` (`42.2%`)**
- **Total lines audited:** **`3,339`**
- **Unclassified fallback lines (`5,000 DH × qty`):** **`1,779 / 3,339` (`53.3%`)**
- **Quantities silently coerced `<= 0 / None → 1.0`:** **`1`**

### Full 19-Category Breakdown of the `169` Over-500k Simulations (by first line)
| First-Line Category | Count |
| :--- | ---: |
| `Poste non classifié (À sourcer)` | **87** |
| `Prestation Conseil / Formation` | **17** |
| `Maintenance / Service` | **16** |
| `Fournitures / Boîtes` | **8** |
| `Fourniture métrique` | **5** |
| `Impression / Projection` | **5** |
| `Développement / Intégration IA-IT` | **5** |
| `Travaux / Surface` | **5** |
| `Câblage & Pose (ml)` | **3** |
| `Copieur / Traceur Pro` | **3** |
| `Caméra IP` | **3** |
| `PC / Portable Pro` | **3** |
| `Serveur / Baie Entreprise` | **2** |
| `Accessoire IT` | **2** |
| `Équipement Réseau` | **1** |
| `Écran / Moniteur` | **1** |
| `Écran Interactif / TBI` | **1** |
| `Licence par Poste` | **1** |
| `Tablette / Mobile Pro` | **1** |
| **Total (reconciled)** | **169** |

*(Earlier draft omitted the last 11 categories summing to `21`; `148 + 21 = 169`.)*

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

### Exact Verified Root-Cause Trace for BDC `#436267`
Direct live DB inspection (`2026-12-25T19:12:19Z`) confirmed **why** `#436267` produced `23,289,750 DH TTC`:
1. `qty = 345.00`, `unit = 'HA'` → `_classify_unit('HA')` returned **`'unit'`** (hectare is missing from `_METRIC_UNITS`).
2. `designation` matched **0** keywords.
3. `tender_title` matched **0** keywords.
4. **`technical_specs` matched `['portail']` (Rule `9b_dev`)** — strictly inside the **boilerplate submission instruction**:
   > *"En complément du dépôt de leurs offres sur le **Portail** Marocain des Marchés Publics, les concurrents sont invités à transmettre…"*
5. Rule `9b_dev` returned `[22,000, 45,000, 95,000]` (*forfait ~30 J/H*) → multiplied by `345 HA` = **`15,525,000 DH HT`**.
6. Added default `1,500 DH` logistics → `15,526,500 DH HT` × `1.25` markup × `1.20` TVA = **`23,289,750 DH TTC`**.

*(Note: `#436267` falls outside the latest `12:18–18:14 UTC` 400-BDC slice, where `PORTAIL_PMMP_IN_SPECS_ONLY_LINES = 0`.)*

---

## 5. Exact Root Causes (Revised)

1. **No `pricing_basis` model:** The engine maps `keyword → unit_price × qty` instead of separating product/service category from `pricing_basis` (`PER_UNIT`, `PER_AREA`, `PER_DAY`, `FIXED_PRICE`, `UNKNOWN`, etc.).
2. **Unknown prices fabricated as `5,000 DH` (`cost_estimator.py:181`):** `53.3%` of all lines (`1,779 / 3,339`) hit the unclassified fallback. Replacing it with `0.00 DH` would **also** be wrong — `0` is a real price, not unknown. Unknown lines must be `null` / `NEEDS_SOURCE` (and bad/missing quantities `INVALID_INPUT`).
3. **`technical_specs` & `tender_title` boilerplate bleed (`cost_estimator.py:59-60`):** Legal/portal boilerplate inside `specs` (e.g., *"Portail Marocain des Marchés Publics"* on `#436267`) or `tender_title` overrides actual line designations.
4. **Incomplete unit normalization (`cost_estimator.py:22-30`):** Missing `ha`, `hectare`, `km2`, `copie`, `page`, `feuille`, `exemplaire`, `livret`, `repas`, `nuit`, `nuitee`, `personne`, `participant`, `heure`, `h`, `amp`, `comprime`, `lot`, `forfait`, `ens`.
5. **Conflated monetary concepts & weak provenance:** `buyer_estimated_amount` (`ao_estimation`), `supplier_acquisition_cost`, `recommended_bid_price`, and `historical_award_price` (`Annexe B`) are mixed together; `user_override` and `ao_estimation` are both stamped `confidence = "high"`, `is_sourced = True`.
6. **Embedded, oversimplified legal checks:** Standalone `> 500k` check mislabels simulated prices as Art. 91 violations (missing budget year × authorising officer × same nature × Annex 4), and Art. 44 omits distinct `études` rules.
7. **Ambiguous UI margin label & flat logistics:** `Marge cible (%)` defaults to `markup`; a single `1,500 DH` field replaces real landed-cost components.

---

## 6. Revised Remediation Roadmap

*(We do **not** claim an unproven `42.2% → <3%` target. Success is measured by two orthogonal metrics: (a) `INVALID_INPUT` / implausible simulation rate, and (b) % of lines priced with defensible evidence — `VERIFIED` or `BENCHMARKED`.)*

| Phase | Scope | Key Changes |
| :--- | :--- | :--- |
| **P0 — Honest Statuses, `pricing_basis` & `match_trace`** | Stop fabricated numbers & make classification auditable | Replace `5,000 DH` fallback (and `0.0` AO lot placeholders) with **`null` / `NEEDS_SOURCE`**; stop coercing `qty <= 0` → `1.0` (**`INVALID_INPUT`**); keep partial priced subtotals separate from unresolved lines; introduce `pricing_basis` (`PER_UNIT`, `PER_AREA`, `PER_DAY`, `FIXED_PRICE`, `UNKNOWN`, …); classify from `designation` first (strip boilerplate like *"Portail Marocain des Marchés Publics"*); emit `match_trace` (field, rule, matched token). |
| **P1 — Legal & Precision Decoupling** | Separate commercial sanity from statutory compliance | Split **`PRICING_SANITY_WARNING`** vs **`ARTICLE_91_COMPLIANCE_RISK`** (consuming Buyer Radar cumulative context + Annex 4 eligibility, outside arithmetic code); add distinct Art. 44 **études** rules & CPS principal unit-price flag; split/clarify **`target_markup_pct`** vs **`target_gross_margin_pct`** in UI; keep backend `Decimal` authoritative for saved/exported quotes. |
| **P2 — Cost Model & Evidence Provenance** | Separate buyer budget, internal cost, and quote | Rename AO reverse-scaling to **`BUDGET_ALLOCATION_SCENARIO`** (never `is_sourced` verified cost); replace flat `1,500 DH` logistics with structured cost components (transport, customs, installation, labour, subcontracting, warranty, bank/guarantee fees, financing); add provenance schema (`source_type`, `source_ref`, `observed_at`, `valid_until`, `verification_status`) and 4D confidence (classification, qty/unit, price evidence, comparable market). |
| **P3 — `Annexe B` Market-Price Scenarios (Zero-LLM)** | Use historical awards as market sell-price reference | Normalize comparables by unit, area/quantity, deliverables, VAT, and date. Feed into **`Annexe A`** strictly as inspectable **market selling-price scenarios** (Break-even / Competitive / Target) — never directly as Bergag's supplier cost. |
