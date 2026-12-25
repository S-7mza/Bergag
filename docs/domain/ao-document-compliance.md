# Moroccan AO Document Compliance & Validity Specification

> **Purpose:** Authoritative domain specification for building Bergag's **Document Compliance & Validity Engine** for Moroccan public procurement (*Appels d'Offres* under Décret n° 2-22-431).  
> **Primary Legal Basis:** Décret n° 2-22-431 relatif aux marchés publics (especially Articles **27, 28, 29, and 43**), plus sector-specific texts and authority guidance cited below.  
> **Legal Hierarchy:** Always read the RC, CPS, technical specifications, annexes, addenda, and official clarifications together. **Tender documents cannot override mandatory legislation.**

---

## 1. Core Architectural Principle

**Never model document compliance as a flat static checklist or a binary `valid / expired` status.** Every requirement belongs to one of four distinct lifecycle moments and one of several validity semantics:

1. **Bid submission (`bid_submission`):** Documents that must be inside the submitted offer (e.g., *déclaration sur l'honneur*, *cautionnement provisoire*, *convention de groupement*, proof of signatory power, special-status registration certificates).
2. **Provisional award (`provisional_award`):** Documents requested from the provisionally ranked-first bidder under **Article 43** (minimum **7 days** from receipt of invitation to produce documents, fix specified discrepancies, provide samples, or justify prices). Failure can trigger elimination and invitation of the next bidder.
3. **Pre-mobilisation & execution (`pre_mobilisation`, `execution`):** Documents required before starting work or periodically during contract performance (e.g., monthly CNSS declarations, salary transfers, site insurance, agent lists, food-handler medical screenings).
4. **Periodic review / event-driven renewal (`renewal`):** Underlying compliance obligations triggered by a calendar cycle, a company/management change, or a change in deployed staff, vehicles, sites, or products.

### Five Design Rules (Mandatory for Any Implementation)

1. **Separate legal obligations from tender-specific rules.** Do not mix a statutory rule (e.g., `< 1 year` tax certificate age at delivery) with a buyer-specific RC clause (e.g., certificate `< 3 months`).
2. **Separate the company from its people, products, sites, and fleet.** A valid company license does not cover an unqualified agent, unregistered device, unapproved vehicle, or out-of-scope activity.
3. **Distinguish printed expiry from ongoing compliance.** A multi-year certificate (e.g., 5-year BTP classification) can still fail mid-cycle if biennial staffing/payroll conditions lapse.
4. **Distinguish bid-stage requirements from execution-stage requirements.** In cleaning, guarding, and catering, many critical documents are enforced periodically after contract start, not at bid submission.
5. **Attach a `source_category` and `source_reference` to every rule:**
   - `legal_rule`: Decree, law, ministerial order, or official bulletin.
   - `authority_requirement`: ONSSA, DGSSI, ANRT, AMMPS, professional order, or official administrative guidance.
   - `tender_specific`: RC, CPS, technical specification, or official addendum.
   - `observed_practice`: Patterns seen in other public contracts — informative examples, **never** automatically binding on another tender.

---

## 2. Common Misconceptions & Guardrails (Do Not Hardcode)

| Common Assumption | Correct Rule | Bergag Engine Behavior |
| :--- | :--- | :--- |
| Tax & CNSS are only checked at award | **Art. 27** requires regular tax/social status continuously; **Art. 28** sets when certificates are produced | Keep certificates in `provisional_award` for standard companies, while monitoring ongoing fiscal/social compliance from bid prep |
| Tax/CNSS `< 1 year` counted from bid submission | Age is calculated **on the date delivered to the contracting authority** | Evaluate `max_age_days` against delivery date (or projected Art. 43 award delivery date) |
| Modèle 9 has a 3- or 6-month limit | **No universal age limit** stated in Art. 28 | Do **not** invent a 3/6-month cap; verify RC details and whether company data are current |
| All CNSS payments/declarations due on the 10th | Timetable depends on applicable CNSS regime/account | Monitor actual deadlines from the company's CNSS account; do **not** hardcode the 10th |
| Barid eSign lasts 2 or 3 years | Procurement law sets no single 2/3-year rule; Barid is **not** the sole provider | Store actual certificate expiry, holder, provider, and revocation status (CNCP Opinion No. 56/2025) |
| BTP classification only checked every 5 years | 5-year validity, **subject to verification every 2 years** | Check activity, category, class, **and** biennial staffing/payroll review date |
| BET agrément requires mandatory annual renewal | 3-year validity; annual re-examination is **optional at the firm's request**, while change notification is mandatory | Track 3-year expiry + event-driven change alerts; do **not** mark non-compliant for missing an annual renewal |
| ONSSA approval has no conditions / never lapses | No universal annual expiry, but tied to specific facility/activity and can be suspended or withdrawn | Track active status, exact facility/activity/product scope, and suspension/withdrawal status |
| Food vehicle sanitary cert always lasts 2 years | The 2-year rule (Decree 2-97-177 Art. 22) applies only to a specific non-insulated category | Check vehicle type and applicable rule (including Order 3283-17); do **not** apply 2 years universally |
| ISO certificates are legally required for 3 years | Not a universal Moroccan procurement rule | Record actual expiry, surveillance status, scope, and certification body per tender/certificate |
| PASSI provider cert (3 yrs) is sufficient | Provider qualification alone is insufficient | Also track **individual auditor qualification**, audit domain/class, and whether the tender actually involves sensitive IS audits |
| Architect order deadline is always 31 Jan | Cited only in a 2023 *projet* (draft) professional code | Do **not** hardcode 31 Jan as a binding rule without confirming an enacted text |

---

## 3. Cross-Sector Documents (Universal Baseline)

### A. Administrative & Legal Documents

| Document | Normal Stage | Validity / Update Rule | Main Rejection Risk |
| :--- | :--- | :--- | :--- |
| **Déclaration sur l'honneur** (Art. 29) | `bid_submission` | Tender-specific (new for each AO); no 1-year shelf life | Missing signature, wrong company/rep details, missing mandatory statements (RC, TP, CNSS/regime, RIB, insurance & authorisations confirmation) |
| **Statuts de la société** | `bid_submission` (proof of authority) / supporting | Event-driven; update after legal amendments | Outdated legal representative, company form, or powers |
| **PV / décision de nomination** | `bid_submission` (when proving authority) | Event-driven; update on management/delegation change | Signatory lacks authority to commit the company |
| **Procuration / délégation de pouvoir** | `bid_submission` (when delegated) | Must remain valid at time of signing | Revoked, expired, or insufficient scope |
| **Registre de commerce — Modèle 9** | `provisional_award` (Art. 28) | No general age limit in Art. 28; verify currency | Wrong name, address, manager, or registered activity |
| **Convention de groupement** | `bid_submission` (consortium only) | Tender-specific; must match actual members & roles | Missing agreement, mismatched signatories, wrong consortium structure |
| **Cautionnement provisoire** | `bid_submission` (when required by RC) | Tender-specific; amount/beneficiary/format/validity per RC | Wrong amount, wording, guarantee type, or expiry |
| **RIB** | `bid_submission` / financial docs | Event-driven; update on bank account change | Belongs to another entity or conflicts with bidder details |
| **Attestation d'inscription à la taxe professionnelle** | Depends on RC / bidder profile | No universal 1-year rule for every AO; event-driven | Wrong activity or registration data |
| **Proof of legal activity / authorisation** | Declared at submission (Art. 29); copy at Art. 28 / RC stage | Must remain valid for activity and execution period | Missing authorisation or scope mismatch |

### B. Tax & Social-Security Documents

| Document | Normal Stage | Validity / Monitoring Rule | Main Rejection Risk |
| :--- | :--- | :--- | :--- |
| **Attestation de régularité fiscale** | `provisional_award` | Issued `< 1 year` before **delivery to buyer** | Expired at delivery, irregular status, or **wrong taxable activity** |
| **Attestation CNSS** | `provisional_award` (standard companies) | Issued `< 1 year` before **delivery to buyer** | Unpaid contributions, missing wage declarations, irregular status |
| **Alternative social-security regime attestation** | `provisional_award` (if affiliated elsewhere) | Same `< 1 year` rule (Art. 28) | Missing or non-compliant social-regime proof |
| **Bordereau de déclaration des salaires (BDS)** | `execution` (per CPS) | Periodic per declaration cycle | Deployed staff not properly declared |
| **Bordereau de paiement des cotisations CNSS** | `execution` (labour-intensive CPS) | Keep current, reconciled to deployed staff | Unpaid contributions or mismatch with assigned team |
| **Liste nominative des salariés déclarés** | `execution` (per CPS) | Event-driven on hire, replacement, or removal | Staff missing or irreconcilable with payroll evidence |

> **Important distinction:** `< 1 year` governs the **age of the certificate upon delivery** to the buyer — it does **not** mean compliance is only required once per year.

### C. Electronic Signature & Portal Submission

Per [CNCP Opinion No. 56/2025](https://www.sgg.gov.ma/Portals/0/commissions-marches/Avis_56.25_Fr.pdf#page=5):
- Must be **valid at the time of signing** and applied **through `marchespublics.gov.ma`**.
- Must be signed by the bidder or an **authorised representative** (check `procuration` / `statuts`).
- **Any legally compliant certificate must be accepted** — it does **not** have to be issued exclusively by Barid Al-Maghrib.
- A scanned handwritten signature does **not** replace an electronic signature.
- Each separate reference certificate is treated as a **separate document** for signature purposes; a single multi-page document counts as one document.
- Track: actual expiry date, certificate holder, provider, revocation/status, and authorised signatory identity.

---

## 4. Special Bidder Categories (`bidder_type`)

Never apply the standard Moroccan company checklist uniformly across all bidder types. Reference: [Décret n° 2-22-431 — Article 28](https://www.tgr.gov.ma/wps/wcm/connect/1f3081fc-2d01-41de-8339-9a2c7de0480f/DECRET%2B2-22-431%2BFR.pdf?MOD=AJPERES#page=52).

| `bidder_type` | Specific Document / Treatment | Required Stage | Age / Rule |
| :--- | :--- | :--- | :--- |
| `auto_entrepreneur` | Attestation d'immatriculation au registre national de l'auto-entrepreneur | `bid_submission` | `< 1 year` at **bid submission** |
| `auto_entrepreneur` | Attestation de régularité fiscale | `provisional_award` | `< 1 year` at delivery *(no ordinary-company CNSS requirement in Art. 28 list)* |
| `cooperative` | Attestation d'immatriculation au registre local des coopératives | `bid_submission` | Check active registration |
| `cooperative` | Tax & CNSS attestations | `provisional_award` | `< 1 year` at delivery |
| `public_establishment` | Legal text authorising execution of contract-related activities | `bid_submission` | Current / in force |
| `public_establishment` | Tax (if taxable) & CNSS / social-regime attestations | `provisional_award` | `< 1 year` at delivery |
| `foreign` | Equivalent tax, social-security & registration docs from country of origin | Applicable award stage | Equivalent proof, or official non-issuance certificate if document does not exist locally |
| `consortium` (`groupement`) | Convention constitutive du groupement + proof of powers per member | `bid_submission` | Tender-specific |
| `consortium` (`groupement`) | Technical qualifications & authorisations for **each member's actual share** | Per RC & qualification system | Lead member's cert does **not** cover other members |

---

## 5. Sector-Specific Documents & Update Cycles

### A. Construction & Public Works (`btp`) — High Priority
- **Certificat de qualification et de classification BTP:** **5-year** validity with **biennial (every 2 years)** staffing/payroll verification. Verify exact **activity, category, and class** against the tendered lot (a valid 5-year cert for the wrong class is still inadequate). [BTP qualification rules](https://www.men.gov.ma/sites/default/files/2025-12/FR%20-%20loi%20cadre.pdf#page=24).
- **Provisional BTP qualification** (newly established firms): **1 year**, renewable under applicable conditions.
- **CNSS / payroll evidence supporting BTP classification:** Separate from the AO 1-year certificate rule; confirm staff criteria remain met.
- **Insurances:** *Accidents du travail*, *Tous risques chantier (TRC)* (project-specific), *RC professionnelle / décennale* (where applicable).
- **Equipment conformity / inspection reports:** Lifting gear, cranes, electrical installations, machinery — per equipment schedule.

### B. BTP & Testing Laboratories (`lab`)
- Keep **BTP laboratory qualification** separate from **SEMAC accreditation**:
  - **BTP lab qualification certificate:** Observed Ministry certificate example states **3-year** validity subject to **annual** staffing and payroll conditions (printed expiry alone is not enough).
  - **SEMAC — ISO/IEC 17025** (testing/calibration), **ISO 15189** (medical analysis), **ISO/IEC 17020** (inspection): Check active status and **exact accredited test/inspection scope**.

### C. Engineering & Design Offices (`bet`)
- **Agrément BET:** **3-year** validity; **1-year** provisional agrément for newly created firms (potentially renewable).
- Annual re-examination is **voluntary** (may be requested by the approved firm); **change notifications** to the approval authority are **mandatory** (`event_driven`).
- **Scope exclusion:** Does not automatically cover all design contracts — excludes relevant activities of architects and *ingénieurs géomètres-topographes*. [BET approval decree](https://www.fmci.ma/images/pdf/D%C3%A9cret%201999.pdf#page=1).
- Track technical staff, diplomas, experience, and references against both approval domains and RC.

### D. Architects & Surveyors (`architecture`)
- Check active registration with the relevant professional order, individual architect status, firm registration (where required), activity authorization, and updates after partner/statute changes.
- National Order of Architects provides online attestations for registration, competitions, and consultations.
- **Guardrail:** Do **not** hardcode 31 January as a binding registration deadline (seen only in a 2023 draft code).

### E. Security Guarding (`gardiennage`)
- **Company authorisation (competent Wali):** No general annual expiry established in reviewed sources; check validity and non-withdrawal. Note that the 3-month freshness rule applies to the **initial permit application**, not automatically to every AO.
- **Change notifications:** Event-driven — report changes within **7 days** under applicable implementing rules.
- **Per-agent records (separate from company permit):** *Carte professionnelle de l'agent* (check actual card & employment status; no universal annual expiry), continuously updated employee register, CNSS declarations, and insurance matching deployed staff.

### F. Cleaning, Gardening & Facility Management (`cleaning`, `facility`)
- Primarily **`execution`-stage** obligations whose frequency is set by the actual CPS (e.g., monthly):
  - *Liste nominative des agents* (start, changes, sometimes monthly)
  - *BDS CNSS* & *bordereau de paiement des cotisations*
  - Signed payslips / bank salary-transfer proof
  - *Assurance accidents du travail* & *responsabilité civile*
  - CNSS membership / employee cards & medical fitness records (where CPS/rules require)

### G. Food, Catering & Food Transport (`food`, `catering`)
- **Agrément / autorisation sanitaire ONSSA:** Tied to exact **facility, location, activity, and products**. Do not assume a universal annual expiry; monitor active/suspended/withdrawn status.
- **Food-handler medical screening (critical omission in naive checklists):** Recruitment exam + **periodic exam every 6 months** for staff handling or potentially contaminating food, plus return-to-work exam after specified absences. [Joint Order n° 983-13](https://www.mpm.gov.ma/wps/wcm/connect/86e24b50-38f3-4585-91d1-9db357bcf510/32_n%C2%B0983-13.pdf#page=1).
- **Vehicle sanitary approval:** Narrow the 2-year renewable rule (Decree 2-97-177 Art. 22) strictly to its specific non-insulated category; check broader hygiene rules under Order 3283-17.
- **Execution records:** Hygiene logs, temperature control, and **temperature data-logger calibration/verification** schedules.

### H. Medical Products & Medical Devices (`medical`, `pharma`)
Separate **establishment** and **product** levels:
- **Medical-device establishment declaration:** Event-driven; **1-month** deadline to notify changes to constitutive elements under Decree 2-14-607. Monitor regulatory updates such as the [AMMPS May 2026 notice](https://ammps.gov.ma/note-information/declaration-des-etablissements-des-produits-de-sante) (requiring certain pre-2019 establishments to update declarations).
- **Certificat d'enregistrement du dispositif médical:** **5 years**, renewable — verify exact product/model.
- **Pharmaceutical AMM & establishment authorisation:** Track individual product AMM status and regulated establishment role (manufacturer, wholesaler, distributor).
- **Medical/pharmaceutical waste collection:** Max **5 years**, renewable (see §5.I).

### I. Hazardous, Medical & Pharmaceutical Waste (`waste`)
Per consolidated Law 28-00:
- **Hazardous waste collection/transport:** Max **5 years**, renewable (verify waste categories, fleet, personnel).
- **Medical/pharmaceutical waste collection/transport:** Max **5 years**, renewable (separate authorisation from hazardous waste).
- **Do not** auto-apply 5 years to treatment/disposal facilities (distinct regulatory regime).
- **Ongoing obligations:** Professional liability insurance covering waste activity, staff training/qualifications, *bordereau de suivi des déchets* per movement, continuous waste register, and **annual reporting**.

### J. IT, Telecom & Cybersecurity (`it`, `telecom`, `cyber`)
- **PASSI qualification (DGSSI):** Applies only to audits of sensitive information systems within regulated scope — **not** general IT supply. Provider qualification max **3 years**; **individual auditor qualification** has its own validity/scope. [DGSSI qualified providers](https://www.dgssi.gov.ma/fr/prestations-et-produits-reglementes/).
- **ANRT equipment approval:** Required for specified terminal/radio equipment connected to public networks (some exemptions after ANRT review); not for standard software development or generic IT hardware.
- **Vendor/tender credentials:** OEM / manufacturer authorisation letters, official reseller/partner certificates, and product conformity/test certificates (check exact brand, model, lot, tender, and validity period).

### K. Transport & Logistics (`transport`)
Track at **fleet & driver** level:
- **Carte d'autorisation du véhicule:** Valid for the **same period as the vehicle's technical inspection certificate** — verify each vehicle separately. [Order 664-03 Art. 11](https://maroctl.com/routier/transport-de-marchandises/lois-et-reglements-transport-de-marchandises/arrete-n-664-03-transport-routier-compte-dautrui-et-compte-propre/).
- **Certificat de visite technique** & **attestation d'assurance véhicule** (per vehicle).
- **Operator registration**, **driver's licences/categories**, and **dangerous-goods training/authorisation** (where applicable).

---

## 6. Non-Periodic Evidence to Track

No fixed universal expiry, yet frequent causes of rejection or execution failure:
- *Attestations de références techniques* (Art. 28 safeguard: for non-current services, demands must not be disproportionate to nature/scale/amount of the contract)
- *Note des moyens humains et techniques* & *plan de charge*
- Financial statements / financial capacity evidence (per RC years)
- CVs, diplomas, and person-specific certifications (electrical, welding, lifting, HSE, maintenance)
- Lab/measurement/weighing **calibration certificates**
- Product conformity certificates & **OEM letters** (bound to exact lot/tender/dates)
- **Subcontractor documents** (matching participation rules & authorisations for their own scope)
- Insurance policies & insured-person lists

---

## 7. Prioritised High-Risk Rejection Scenarios

| Priority | Scenario | Why Bids Fail |
| :--- | :--- | :--- |
| **P0** | Tax & CNSS certificates | Outdated at Art. 43 delivery, irregular position, or fiscal certificate missing the tendered taxable activity |
| **P0** | Signatory & e-signature | Signed by someone with insufficient, revoked, or mismatched delegation/statutes, or wrong document granularity |
| **P0** | Sector authorisation scope | Valid license exists, but covers the wrong activity, facility, product, class, or geography |
| **P0** | Consortium qualification | Lead holds valid qualification while a member fails requirements for its share |
| **P1** | BTP classification mid-cycle | Within 5-year window, but biennial staffing/payroll conditions lapsed |
| **P1** | Food-handler medical screening | Valid ONSSA facility approval, missing 6-month employee medical exams |
| **P1** | Execution-stage payroll/CNSS | Wins AO, then cannot supply named-agent CNSS declarations, salary proofs, or insurance |
| **P1** | Product / vehicle approval | Company license is valid, but specific model, device, telecom item, or deployed vehicle lacks approval |

---

## 8. Agent Implementation Blueprint (Target Schema)

### Recommended Enums

- **`bidder_type`:** `standard` | `auto_entrepreneur` | `cooperative` | `public_establishment` | `foreign` | `consortium`
- **`required_stage`:** `bid_submission` | `provisional_award` | `pre_mobilisation` | `execution` | `renewal`
- **`validity_rule_type`:** `max_age_at_submission` | `max_age_at_award` | `fixed_expiry` | `periodic_review` | `event_driven` | `per_person` | `per_product` | `per_vehicle` | `contract_period`
- **`scope`:** `company` | `person` | `vehicle` | `product` | `site` | `activity` | `lot`
- **`source_category`:** `legal_rule` | `authority_requirement` | `tender_specific` | `observed_practice`
- **`verification_status`:** `confirmed` | `unconfirmed` | `expired` | `not_applicable` | `pending`

### Document-Control Record Fields

| Field | Purpose |
| :--- | :--- |
| `document_type` | Canonical identifier (e.g., `cnss_attestation`, `fiscal_attestation`, `onssa_approval`, `passi_provider`, `btp_qualification`) |
| `sector` | `general`, `btp`, `lab`, `bet`, `architecture`, `gardiennage`, `cleaning`, `food`, `medical`, `waste`, `it`, `transport` |
| `bidder_type` | Bidder legal category applying this rule |
| `required_stage` | Lifecycle stage when document must be produced |
| `validity_rule_type` | Validity semantic (never collapse into boolean valid/expired) |
| `max_age_days` | Populated **only** when a real legal/RC maximum age exists (e.g., `365` for Art. 28 certificates) |
| `issue_date` | Document issue date |
| `expiry_date` | Printed expiry date, if applicable |
| `next_review_date` | Next periodic review / surveillance date (e.g., biennial BTP, 6-month food-handler check) |
| `scope` | `company`, `person`, `vehicle`, `product`, `site`, `activity`, or `lot` |
| `issuer` | CNSS, DGI, ONSSA, DGSSI, ANRT, AMMPS, Ministry, professional order, insurer, OEM |
| `activity_covered` | Exact authorised business/technical activity, class, or product model |
| `source_category` | `legal_rule` / `authority_requirement` / `tender_specific` / `observed_practice` |
| `source_reference` | Legal text article, official note, or RC/CPS clause |
| `evidence_file` | Path/reference to uploaded certificate or proof |
| `verification_status` | `confirmed`, `unconfirmed`, `expired`, `not_applicable`, or `pending` |

### Reminder Cadence
- **Fixed expiry (`expiry_date`):** Alerts at **90, 60, 30, and 7 days** before expiry.
- **Periodic reviews (`next_review_date`):** Separate cycle reminders (e.g., biennial BTP staffing check, 6-month food-handler medical exams, annual lab conditions).
- **Event-driven updates:** Prompt on company profile changes (`raison_social`, `rc`, `representant_*`, `rib`, `statuts`, establishment details — respecting short statutory clocks like 7 days for *gardiennage* or 1 month for medical-device declarations).

### Current Bergag Integration Touchpoints
- [`src/api/routes/company_profile.py`](../../src/api/routes/company_profile.py) — Already stores `statut_concurrent` (maps to `bidder_type`), `participation_mode` (`solo` vs consortium), `forme_juridique`, `rc`, `rc_ville`, `cnss`, `patente`, `identifiant_fiscal`, `rib`, `representant_qualite`, `representant_cin`.
- [`src/models/tender.py`](../../src/models/tender.py) — `AoDetail.caution_provisoire_mad` and tender-level metadata.
- [`src/api/routes/ao_brief.py`](../../src/api/routes/ao_brief.py) — AO brief prompts that extract RC/CPS eliminatory criteria (qualifications, caution, délais, attestations).
- [`src/api/routes/preparation.py`](../../src/api/routes/preparation.py) — Dossier preparation workflow where stage-aware compliance checks (`bid_submission` vs `provisional_award` vs `execution`) belong.

---

## 9. Official References

- [Décret n° 2-22-431 (Full text, TGR)](https://www.tgr.gov.ma/wps/wcm/connect/1f3081fc-2d01-41de-8339-9a2c7de0480f/DECRET%2B2-22-431%2BFR.pdf?MOD=AJPERES#page=52)
- [CNCP Opinion No. 56/2025 — Electronic Signatures](https://www.sgg.gov.ma/Portals/0/commissions-marches/Avis_56.25_Fr.pdf#page=5)
- [BTP Qualification & Classification Rules](https://www.men.gov.ma/sites/default/files/2025-12/FR%20-%20loi%20cadre.pdf#page=24)
- [BET Approval Decree (Scope & Exclusions)](https://www.fmci.ma/images/pdf/D%C3%A9cret%201999.pdf#page=1)
- [Joint Order n° 983-13 — Food-Sector Medical Screening](https://www.mpm.gov.ma/wps/wcm/connect/86e24b50-38f3-4585-91d1-9db357bcf510/32_n%C2%B0983-13.pdf#page=1)
- [AMMPS — Health-Product Establishment Declarations (May 2026)](https://ammps.gov.ma/note-information/declaration-des-etablissements-des-produits-de-sante)
- [DGSSI — Qualified PASSI Providers & Products](https://www.dgssi.gov.ma/fr/prestations-et-produits-reglementes/)
- [Order n° 664-03 Art. 11 — Road Transport Vehicle Authorisation](https://maroctl.com/routier/transport-de-marchandises/lois-et-reglements-transport-de-marchandises/arrete-n-664-03-transport-routier-compte-dautrui-et-compte-propre/)
