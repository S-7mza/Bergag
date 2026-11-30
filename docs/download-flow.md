# Marchés Publics (`marchespublics.gov.ma`) Download Flow & Strategy

## Strategy Decision
- **BDC (Bons de Commande):** Direct HTTP download via `PortalHttpClient` (`GET /api/tenders/{portal_id}/attachment/files`) works reliably and caches `data/attachments/tender_{portal_id}.zip`.
- **AO (Appels d'Offres / DCE):** Bare `httpx` requests to `EntrepriseDownloadDce$completeDownload` fail with **HTTP 433 ("Accès refusé")** because Atexo binds downloads to a JS/PRADO session and anti-bot checks. We use a **persistent Playwright Chromium context** (`data/playwright_profile/`) filled from the user's saved real company profile (`/admin/profil-entreprise`), with a **human-in-the-loop visible browser fallback** (`interactive=true`) if `HTTP 433` or a CAPTCHA appears.

---

## 1. Observed Atexo AO DCE Flow
1. Consultation detail page: `EntrepriseDetailConsultation&refConsultation={id}&orgAcronyme={org}` (`HTTP 200`, public metadata + `#ctl0_CONTENU_PAGE_linkDownloadDce`).
2. Withdrawal form page: `EntrepriseDemandeTelechargementDce&refConsultation={id}&orgAcronyme={org}` (`HTTP 200`):
   - Radio: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_choixTelechargement`
   - Checkbox: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_accepterConditions`
   - Mandatory fields: `nom`, `prenom`, `email`, `raisonSocial` (plus optional `ICE`, `address`, `cp`, `ville`, `tel`, `fax`).
   - Submit: `#ctl0_CONTENU_PAGE_validateButton`
3. Post-validation download trigger: `#ctl0_CONTENU_PAGE_EntrepriseDownloadDce_completeDownload` (PRADO postback). Bare HTTP POST receives `HTTP 433 Accès refusé`.

## 2. One-Click Implementation & Fallback
- **Module:** `src/ingestion/ao/dce_downloader.py` (`download_ao_dce_with_playwright`)
- **Endpoint:** `POST /api/tenders/{portal_id}/attachment/auto-download?interactive=false|true`
- **Cache target:** `data/attachments/tender_{portal_id}.zip` (skipped automatically if already cached and valid).
- **Politeness & Safety:** Sequential lock (`asyncio.Lock`), no retry loops on `433`/CAPTCHA, no hardcoded PII or credentials, no evasion/stealth plugins.
