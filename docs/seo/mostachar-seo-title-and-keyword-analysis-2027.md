# Mostachar (`mostachar.ma`) — Full Bilingual SEO Title, Meta & Keyword Strategy Analysis

> **Status:** Decision & Challenge Brief (no live SEO title changes shipped yet)
> **Date:** 2027-01-02
> **Sources Verified:**
> 1. Semrush Morocco (`database: "ma"`) keyword volume & organic Top-10 SERP data pulled in Claude chat `653effa6-5c56-3a9a-9eca-5b6045e2518b` (*paused mid-turn on free-tier limit before producing recommendations*).
> 2. Raw live HTML verification via `curl` on `https://mostachar.ma/` and `https://mostachar.ma/ar/`.
> 3. Repo ground truth in [quick_access.html](file:///c:/Users/7mza/mp/src/api/templates/pages/quick_access.html), [seo_pages.py](file:///c:/Users/7mza/mp/src/api/routes/seo_pages.py), [base.html](file:///c:/Users/7mza/mp/src/api/templates/layouts/base.html), and [_seo_layout.html](file:///c:/Users/7mza/mp/src/api/templates/pages/seo/_seo_layout.html).
> 4. Live web verification of **Avant-projet de décret n° 2-26-435** (2026 reform draft amending Décret n° 2-22-431).

---

## 1. Executive Summary (What Changed the Strategy)

Three ground-truth facts overturned our initial assumption:

1. **Singular dominates plural in Morocco (2.7× more volume):**
   - `marché public maroc` = **22,200/mo** (KD 22)
   - `marchés publics maroc` = **8,100/mo** (KD 18)
   - `marché public` = **135,000/mo** (KD 24)
   - Our earlier draft used plural `Marchés Publics Maroc` — **singular `Marché Public Maroc` unlocks 2.7× higher exact-match demand**.

2. **Arabic is a massive Blue Ocean (zero SaaS competitors in Top 10):**
   - `الصفقات العمومية` = **1,600/mo** (KD 11)
   - `بوابة الصفقات العمومية` = **720/mo** (KD 12)
   - `الصفقات العمومية بالمغرب` = **590/mo** (KD 16) — **zero private SaaS tender aggregators rank in Top 10** (only `marchespublics.gov.ma`, university PDFs, Scribd, YouTube, government pages, and 1 Android app).
   - Meanwhile, our repo currently has **6 French guides** vs **only 2 Arabic guides** — missing the highest-volume Arabic informational queries (`بوابة الصفقات العمومية` 720/mo, `مرسوم الصفقات العمومية` 390/mo).

3. **Top French competitors NEVER lead with their brand name:**
   - `datao.ma`: *"Marchés Publics Maroc : 2 224 Appels d'Offres en Cours"*
   - `marchefacile.ma`: *"Appels d'offres Maroc : marchés publics et bons de commande"*
   - `aljady.ma`: *"Marchés publics au Maroc : 1.994 appels d'offres en cours"*
   - Only `mostachar.ma/` still leads with its brand name (`Mostachar — ...`).

---

## 2. Verified Live State vs. Claude's Fetch Discrepancy

Raw `curl` confirmed what `https://mostachar.ma/` and `https://mostachar.ma/ar/` actually serve today:

| Element | FR Live (`/`) | AR Live (`/ar/`) |
|---|---|---|
| **`<title>`** | `Mostachar — Appels d'Offres & Bons de Commande Maroc` (**52 chars**) | `مستشار الصفقات العمومية — طلبات العروض وسندات الطلب بالمغرب` (**59 chars**) |
| **`<meta name="description">`** | `Alertes appels d'offres et bons de commande au Maroc (marchespublics.gov.ma) : prix attribués, concurrents et préparation de vos dossiers.` (**137 chars**) | `منصة Mostachar لتتبع الصفقات العمومية وسندات الطلب بالمغرب مع تنبيهات يومية، نتائج الصفقات، الأسعار الممنوحة وتحليل المنافسين.` |
| **`og:title`** | `Mostachar — Alertes BDC & AO, Analyse IA & Coffre Documents Maroc` (**65 chars**) | Same as `<title>` (**59 chars**) |
| **`<h1>`** | `Les marchés publics au Maroc. Mieux ciblés.` | `مستشار الصفقات العمومية بالمغرب: طلبات العروض وسندات الطلب باستهداف أدق` *(AR route template)* |
| **JSON-LD `SoftwareApplication`** | `"price": "0"` (30-day free trial — paid plans not yet differentiated in schema) | Same |
| **`notranslate` meta** | **YES** (inherited from `base.html`) | **YES** (inherited from `base.html`) |

> **Discrepancy resolved:** Claude's web-fetch tool displayed `og:title` as the title of `https://mostachar.ma/`. Raw `curl` confirmed the actual HTML `<title>` is still the **52-char** brand-first title.

### Other Existing Live Page Titles (Already Keyword-First!)
- `/guides`: `Guides Marchés Publics Maroc (Décret 2-22-431) | Mostachar`
- `/secteurs`: `Appels d'offres par Secteur au Maroc | Mostachar`
- `/decouvrir`: `Alertes Appels d'Offres & Prix Attribués au Maroc | Mostachar`

### Hidden Technical Gaps Found in the Repo
1. **`_seo_layout.html` has outdated OG image tags** ([_seo_layout.html:L19-L23](file:///c:/Users/7mza/mp/src/api/templates/pages/seo/_seo_layout.html#L19-L23)): points to bare `https://mostachar.ma/og-image.png` without `?v=20270102a` or `og:image:width`/`height`.
2. **`notranslate` scope split**:
   - `_seo_layout.html` (`/secteurs/*`, `/guides/*`, `/ar/guides/*`) does **NOT** have `notranslate`.
   - `base.html` (`/`, `/ar/`, `/decouvrir`, `/contact`, etc.) **DOES** have `translate="no"` + `<meta name="google" content="notranslate">`.
   - Googlebot still indexes & ranks `notranslate` pages normally, **but** it disables Google's *"Translate this page"* link in search results and Chrome's auto-translate button.
3. **Arabic content gap**: Only 2 Arabic guides exist in [seo_pages.py](file:///c:/Users/7mza/mp/src/api/routes/seo_pages.py#L758-L800) (`bons-de-commande-article-91` and `resultats-marches-publics`) vs 6 in French.
4. **`SoftwareApplication` `"price": "0"` check**: Ensure paid plans or `priceSpecification` / trial offer description clearly reflect that the platform is a **30-day free trial followed by paid plans**, not permanently freeware.

---

## 3. Semrush Morocco (`database: "ma"`) Keyword Volume Dataset

| Keyword | Lang | Vol / mo | KD | Intent | CPC ($) | Notes |
|---|---|---:|---:|---:|---:|---|
| `marché public` | FR | **135,000** | 24 | — | 0.42 | Broad root; heavy gov/informational noise |
| `portail des marchés publics` | FR | **49,500** | 23 | — | 0.62 | Navigational (`marchespublics.gov.ma`) |
| `marché public maroc` | FR | **22,200** | 22 | 1 | 0.33 | **#1 targetable FR commercial/info head term** |
| `marchespublics` | FR | **12,100** | 37 | 1 | 0.42 | Navigational portal brand |
| `marchés publics maroc` | FR | **8,100** | 18 | 0 | 0.00 | #2 FR head term (plural, lower KD!) |
| `marchespublics.gov.ma` | FR | **3,600** | 16 | 1 | 0.00 | Companion guide opportunity |
| `appels d'offres maroc` | FR | **1,600** | 19 | 1 | 0.04 | High commercial intent |
| `appel d'offres maroc` | FR | **1,600** | 19 | 1 | 0.04 | Singular variant (same volume) |
| `appel d'offre maroc` | FR | **1,600** | 19 | 1 | 0.04 | Common misspelling without `s` |
| `appel d'offres` | FR | **1,600** | 32 | 2 | 0.18 | Too broad |
| `الصفقات العمومية` | AR | **1,600** | **11** | 1 | 0.00 | **#1 Arabic root term — very low KD** |
| `بوابة الصفقات العمومية` | AR | **720** | **12** | 1 | 0.00 | **Missing AR guide target!** |
| `الصفقات العمومية بالمغرب` | AR | **590** | **16** | 1 | 0.00 | **Zero SaaS competitors in Top 10!** |
| `مرسوم الصفقات العمومية` | AR | **390** | **13** | 1 | 0.00 | **Missing AR guide target!** |
| `مستشار` | AR | **260** | 0 | — | 0.00 | Brand + category synonym |
| `bon de commande marché public` | FR | **170** | 0 | — | 0.00 | Primary BDC phrase |
| `الصفقات العمومية المغرب` | AR | **140** | 0 | — | 0.00 | Variant without `بـ` |
| `bons de commande maroc` | FR | **110** | 0 | — | 0.11 | Plural BDC |
| `bon de commande maroc` | FR | **110** | 0 | — | 0.11 | Singular BDC |
| `décret marché public maroc` | FR | **30** | 0 | — | 0.00 | Guide support term |
| `سندات الطلب` / `سند الطلب` | AR | **30** | 0 | — | 0.00 | AR BDC |
| `mostachar` | Brand | **20** | 0 | — | 0.00 | Brand awareness still early |
| `طلب عروض` | AR | **20** | 0 | — | 0.00 | AR AO |
| `طلبات العروض بالمغرب` | AR | **10** | 0 | — | 0.00 | Low Semrush volume (likely under-sampled in MA) |
| `سندات الطلب بالمغرب` | AR | **0** | 0 | — | 0.00 | Under-sampled long-tail |
| `مناقصات المغرب` | AR | **0** | 0 | — | 0.00 | Gulf/Egypt term — avoid leading with this |

> **Important caveat on Semrush MA volumes:** Semrush routinely **under-reports Arabic and long-tail Moroccan queries** (e.g., `article 91`, `décret 2-22-431`, `dossier administratif`, `طلبات العروض بالمغرب`). Validate real impressions with **Google Search Console** after 30–60 days before discarding low-volume commercial phrases.

### Organic Top-10 SERP Landscape
- **`marché public maroc` (22.2k/mo):** `marchespublics.gov.ma`, `marchefacile.ma` (×2), `maroc-business.com`, `achats.marsamaroc.co.ma`, `aljady.ma`, `borjmarchepublic.ma`, `splitglass.com`, `datao.ma`, `casablanca-bourse.com`.
- **`marchés publics maroc` (8.1k/mo):** `marchespublics.gov.ma`, `maroc-business.com`, `aljady.ma`, `marchefacile.ma`, `cmconjoncture.com`, `achats.marsamaroc.co.ma`, `j360.info`, `sodipress.com`, `assistmarches.ma`, YouTube.
- **`الصفقات العمومية بالمغرب` (590/mo):** `marchespublics.gov.ma/?lang=ar`, `cnea.ma`, `fdc.ma` (PDF), `scribd.com`, YouTube, `sgg.gov.ma`, `equipement.gov.ma`, `cnoa.ma` (PDF), `tatwirtpme.finea.ma`, Google Play app (`safaqat`). **Not a single modern web SaaS!**
- **`mostachar.ma`:** Not yet in Top 10 for any of the three.

---

## 4. Regulatory Alert: Décret 2-22-431 vs. Avant-Projet 2-26-435 (2026)

| Rule | In Force Today (Décret n° 2-22-431, Art. 91) | Draft Reform (Avant-projet n° 2-26-435, SGG consultation) |
|---|---|---|
| Annual BDC ceiling | **500 000 DH TTC / year** | Proposed **800 000 DH TTC / year** |
| Minimum BDC publicity | **48 hours** | Proposed **5 days** |
| Excessive discount (OAB) | Existing Art. 44 rule | Proposed adjustment (~15%) |
| Local preference | Existing preference rule | Strengthened preference for local firms |
| Legal status | **Active law** | **Draft only** (not yet in Bulletin Officiel) |

**SEO Action:** Do **NOT** delete `500 000 DH` yet — it is still the law. Add a dedicated **"Projet de réforme 2-26-435 : passage possible à 800 000 DH ?"** section inside `/guides/bons-de-commande-article-91` and its Arabic equivalent. Almost nobody has authoritative, up-to-date coverage of both side-by-side — massive freshness & E-E-A-T advantage.

---

## 5. Scenario Scoring Matrix (FR & AR — Exact Char Counts Verified)

Each scenario is scored **1–10** on:
- **(a) SEO** — Exact-match keyword coverage & position weight
- **(b) SERP Fit** — Truncation safety (≤ 60 chars / ~580px)
- **(c) CTR** — Click appeal vs. `marchespublics.gov.ma`, `datao.ma`, `aljady.ma`
- **(d) Brand** — Recall & consistency for `Mostachar` / `مستشار`
- **(e) Rewrite Safety** — Low risk of Google silently rewriting `<title>`

### A. French Homepage (`/`)

| Scenario | Exact `<title>` Candidate | Chars | SEO | Fit | CTR | Brand | Rewrite | **Total /50** |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **Current** | `Mostachar — Appels d'Offres & Bons de Commande Maroc` | 52 | 5 | 10 | 6 | 9 | 9 | **39** |
| **A (Brand-first + head term)** | `Mostachar — Marché Public, Appels d'Offres & BDC Maroc` | 54 | 7 | 9 | 7 | 9 | 8 | **40** |
| **B1 (Singular-first + BDC + Brand)** | `Marché Public Maroc : Appels d'Offres & BDC \| Mostachar` | **55** | **10** | **10** | **9** | **8** | **8** | **45** |
| **B2 (Plural-first + BDC + Brand)** | `Marchés Publics Maroc : Appels d'Offres & BDC \| Mostachar` | 57 | 9 | 9 | 9 | 8 | 8 | **43** |
| **C (Pure SEO, no brand)** | `Marché Public Maroc : Appels d'Offres, Bons de Commande` | 55 | 10 | 10 | 7 | 4 | 5 | **36** |
| **D (Split-intent, AO-focused)** | `Marché Public Maroc : Alertes Appels d'Offres \| Mostachar` | 57 | 8 | 9 | 9 | 8 | 9 | **43** |

> **Why B1 beats B2 and C:**
> - `B1` leads with **`Marché Public Maroc`** (**22,200/mo** vs **8,100/mo** for plural), fits comfortably at **55 chars** (even on narrow mobile SERPs), keeps **`Appels d'Offres`** spelled out in full, keeps `Mostachar` visible in the blue link, and relies on `<meta name="description">` + `<h1>`/`<h2>` + `/guides/bons-de-commande-article-91` for the full phrase `"bons de commande"`.
> - `C` drops the brand, which increases Google's chance of **silently rewriting the title** (Google frequently appends or prepends `Mostachar : ...` when the brand is missing from `<title>` while present in `WebSite` schema).
> - **Why `D` is still great — combine `B1` + `D`!** Use `B1` on `/` **and** execute `D`'s dedicated pillar pages so `/`, `/guides/bons-de-commande-article-91`, `/guides/marchespublics-gov-ma-mode-emploi`, and `/secteurs/*` never cannibalize each other.

### B. Arabic Homepage (`/ar/`)

| Scenario | Exact `<title>` Candidate | Chars | SEO | Fit | CTR | Brand | Rewrite | **Total /50** |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **Current / A** | `مستشار الصفقات العمومية — طلبات العروض وسندات الطلب بالمغرب` | **59** | 9 | 9 | 8 | **10** | **9** | **45** |
| **B (Head-term-first + Brand)** | `الصفقات العمومية بالمغرب : طلبات العروض وسندات الطلب \| مستشار` | 61 | **10** | 8 | 9 | 8 | 8 | **43** |
| **C (Pure SEO, no brand)** | `الصفقات العمومية بالمغرب : طلبات العروض وسندات الطلب` | **52** | 10 | 10 | 8 | 5 | 6 | **39** |
| **D (Split-intent, tight)** | `الصفقات العمومية بالمغرب : تنبيهات طلبات العروض \| مستشار` | **56** | 9 | 10 | 9 | 8 | 9 | **45** |

> **Nuance for Arabic (challengeable!):**
> - In Arabic, **`مستشار الصفقات العمومية`** is uniquely smart because **`مستشار`** = **both** your brand *and* a real Moroccan keyword (**260/mo, KD 0**). Unlike French `"Mostachar"`, it communicates *"Public Procurement Advisor"* to strangers immediately!
> - **Decision choice:** Keep **Current AR (`59 chars`)** for strongest brand-category authority, **OR** switch to **AR `D` (`56 chars`)** if you want exact-match `الصفقات العمومية بالمغرب` at position 1 and let `/ar/guides/bons-de-commande-article-91` own `سندات الطلب بالمغرب`.

---

## 6. Recommended Winning Copy (Ready to Challenge or Ship)

### French (`/`)
- **`<title>` (55 chars):**
  `Marché Public Maroc : Appels d'Offres & BDC | Mostachar`
- **`<meta name="description">` (159 chars):**
  `Plateforme IA pour le marché public au Maroc (marchespublics.gov.ma) : alertes appels d'offres et bons de commande, analyse CPS, concurrents et prix attribués.`
- **`og:title` (kept benefit-first for WhatsApp/LinkedIn):**
  `Mostachar — Alertes BDC & AO, Analyse IA & Coffre Documents Maroc`
- **`og:description` (kept as-is — already refreshed in Meta Debugger):**
  `Recevez les BDC & AO de votre secteur, analysez-les avec Mostachar AI, étudiez vos concurrents & tableaux 360°, gérez vos documents et alertes d'expiration.`
- **`<h1>` (aligns singular/plural naturally with `<title>`):**
  Keep `Les marchés publics au Maroc. Mieux ciblés.` *(or test adding singular `"marché public"` in the lead paragraph below H1 so Google gets both forms without sounding robotic).*

### Arabic (`/ar/`)
- **`<title>` — Option 1 (keep current, 59 chars):**
  `مستشار الصفقات العمومية — طلبات العروض وسندات الطلب بالمغرب`
- **`<title>` — Option 2 (keyword-first challenger, 56 chars):**
  `الصفقات العمومية بالمغرب : تنبيهات طلبات العروض | مستشار`
- **`<meta name="description">` (150 chars):**
  `منصة مستشار لتتبع الصفقات العمومية بالمغرب: تنبيهات طلبات العروض وسندات الطلب، تحليل دفتر الشروط بالذكاء الاصطناعي، الأسعار الممنوحة ورادار المنافسين.`

---

## 7. Top 25 Keyword-to-URL Map (Using Real Repo Routes Only)

| # | Keyword | Lang | Vol / mo | Intent | Target URL (Verified in Repo) | Role |
|---:|---|---|---:|---|---|---|
| 1 | `marché public maroc` | FR | 22,200 | Commercial/Info | `/` | Primary |
| 2 | `marchés publics maroc` | FR | 8,100 | Commercial/Info | `/` | Secondary |
| 3 | `appels d'offres maroc` | FR | 1,600 | Commercial | `/` + `/decouvrir` | Primary |
| 4 | `appel d'offres maroc` | FR | 1,600 | Commercial | `/` | Secondary |
| 5 | `marchespublics.gov.ma` | FR | 3,600 | Info/Navigational | `/guides/marchespublics-gov-ma-mode-emploi` | Primary |
| 6 | `bon de commande marché public` | FR | 170 | Info/Commercial | `/guides/bons-de-commande-article-91` | Primary |
| 7 | `bons de commande maroc` | FR | 110 | Commercial | `/guides/bons-de-commande-article-91` | Secondary |
| 8 | `bon de commande maroc` | FR | 110 | Commercial | `/guides/bons-de-commande-article-91` | Secondary |
| 9 | `décret 2-22-431 marchés publics` | FR | 30+ | Info | `/guides/decret-2-22-431-marches-publics` | Primary |
| 10 | `comment répondre appel d'offres maroc` | FR | long-tail | Info | `/guides/comment-repondre-appel-offres-maroc` | Primary |
| 11 | `offre anormalement basse article 44` | FR | long-tail | Info | `/guides/offre-anormalement-basse-article-44` | Primary |
| 12 | `dossier administratif marché public cnss dgi` | FR | long-tail | Info | `/guides/dossier-administratif-technique-pieces` | Primary |
| 13 | `alertes appels d'offres & prix attribués maroc` | FR | commercial | Commercial | `/decouvrir` | Primary |
| 14 | `appel d'offres informatique / IA maroc` | FR | niche | Commercial | `/secteurs/informatique-digital` | Primary |
| 15 | `appel d'offres BTP travaux maroc` | FR | niche | Commercial | `/secteurs/btp-travaux` | Primary |
| 16 | `appel d'offres fournitures bureau maroc` | FR | niche | Commercial | `/secteurs/fournitures-bureau` | Primary |
| 17 | `appel d'offres médical santé maroc` | FR | niche | Commercial | `/secteurs/medical-sante` | Primary |
| 18 | `appel d'offres nettoyage gardiennage maroc` | FR | niche | Commercial | `/secteurs/nettoyage-gardiennage` | Primary |
| 19 | `الصفقات العمومية` | AR | 1,600 | Info/Commercial | `/ar/` | Primary |
| 20 | `الصفقات العمومية بالمغرب` | AR | 590 | Commercial/Info | `/ar/` | Primary |
| 21 | `الصفقات العمومية المغرب` | AR | 140 | Commercial | `/ar/` | Secondary |
| 22 | `بوابة الصفقات العمومية` | AR | 720 | Info/Navigational | **NEW:** `/ar/guides/marchespublics-gov-ma-mode-emploi` | Primary (GAP!) |
| 23 | `مرسوم الصفقات العمومية` | AR | 390 | Info | **NEW:** `/ar/guides/decret-2-22-431-marches-publics` | Primary (GAP!) |
| 24 | `سندات الطلب بالمغرب` / `سند الطلب` | AR | 30 | Info/Commercial | `/ar/guides/bons-de-commande-article-91` | Primary |
| 25 | `نتائج الصفقات العمومية / الأسعار الممنوحة` | AR | long-tail | Commercial/Info | `/ar/guides/resultats-marches-publics` | Primary |

---

## 8. Three Fatal Mistakes to Avoid in Moroccan Procurement SEO

1. **Competing head-on with `marchespublics.gov.ma` transactional intent.**
   You will never outrank the government portal for *"login"* or *"déposer offre"*. Position every page as the **intelligence, alerts, AI analysis, and readiness layer** *built on top of* `marchespublics.gov.ma`.
2. **Leading with acronyms (`BDC` / `AO`) or Gulf Arabic (`مناقصات`).**
   `مناقصات المغرب` has **0** search volume in Morocco — Moroccan companies search **`الصفقات العمومية`**, **`طلبات العروض`**, and **`سندات الطلب`**. In French, spell out `Appels d'Offres` (1,600/mo) and cover `bons de commande` in full in descriptions/H2/guides.
3. **Leaving the 2 fastest Arabic guides unbuilt.**
   You already built them in French. Publishing Arabic guides for **`بوابة الصفقات العمومية` (720/mo, KD 12)** and **`مرسوم الصفقات العمومية` (390/mo, KD 13)** targets **1,110/mo of low-difficulty traffic with zero SaaS rivals**.

---

## 9. Honest Counter-Arguments (Challenge This Recommendation!)

1. **Against `B1` (`Marché Public Maroc : ...`):**
   - `marché public maroc` (**22,200/mo**) has slightly **higher KD (22)** and likely contains more **informational / student / job-seeker / portal-navigation noise** than `marchés publics maroc` (**8,100/mo, KD 18**) or `appels d'offres maroc` (**1,600/mo, KD 19**, pure B2B buyer intent!).
   - *How to test:* Ship `B1` for 45–60 days, measure **Search Console impressions + CTR + signups** on `marché public maroc` vs `marchés publics maroc` vs `appel d'offres maroc`, then iterate.
2. **Against dropping live tender counts (unlike `datao.ma` / `aljady.ma`):**
   - Competitors put dynamic numbers in their titles (`"2 224 Appels d'Offres en Cours"`), which **boosts CTR massively** for active buyers.
   - *Possible v2 experiment:* `Marché Public Maroc : {open_count} AO & BDC | Mostachar` (only if the live count stays fresh and accurate, e.g., cached hourly from DB — avoid rewriting titles every crawl cycle).
3. **Against keeping current AR title vs. switching to AR `D`:**
   - Current AR (`مستشار الصفقات العمومية...`) wins on brand meaning (`مستشار` = advisor, 260/mo), while AR `D` (`الصفقات العمومية بالمغرب...`) puts the exact 590/mo head term first. Because **zero SaaS rivals rank in Top 10 for AR**, **either** will rank easily once you add internal links + the 2 missing AR guides.

---

## 10. Concrete Decision Checklist (Pick & Ship)

- [ ] **FR `<title>`:** `B1` (singular-first, 55 chars) vs `B2` (plural-first, 57 chars) vs **Dynamic count** (`{count} AO & BDC`)?
- [ ] **AR `<title>`:** Keep **Current** (`مستشار الصفقات العمومية...`, 59 chars) vs **AR `D`** (`الصفقات العمومية بالمغرب...`, 56 chars)?
- [ ] **`notranslate` scope:** Keep globally in `base.html`, or move it **only** to authenticated app pages (`/app`, `/pipeline`, `/radar`, `/documents`) so `/` and `/ar/` regain Google Search's *"Translate this page"* link?
- [ ] **`_seo_layout.html` OG fix:** Sync `og:image` to `?v=20270102a` + add `width`/`height` + `og-image-square.png`?
- [ ] **Content sprints (highest ROI after title change):**
  1. Add **2 missing Arabic guides:** `marchespublics-gov-ma-mode-emploi` (`بوابة الصفقات العمومية`, 720/mo) and `decret-2-22-431-marches-publics` (`مرسوم الصفقات العمومية`, 390/mo).
  2. Add a **"Projet de réforme 2-26-435 (800 000 DH ?)"** update box to both FR & AR `bons-de-commande-article-91` guides (clearly labeled as *draft / non encore publié au Bulletin Officiel*).
  3. Clarify `SoftwareApplication` JSON-LD `offers` description/tiers so Google doesn't flag `"price": "0"`.
