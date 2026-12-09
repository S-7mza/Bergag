# BDC & AO DCE Download Flow (`marchespublics.gov.ma`)

> **Scope:** Attachment retrieval for BDC and AO (Atexo DCE Download & Forward userscript, inbox watcher, Playwright fallback).  
> **Source Files:** [`src/api/routes/dce_ingest.py`](file:///c:/Users/7mza/mp/src/api/routes/dce_ingest.py), [`src/ingestion/ao/dce_inbox.py`](file:///c:/Users/7mza/mp/src/ingestion/ao/dce_inbox.py), [`src/ingestion/ao/dce_downloader.py`](file:///c:/Users/7mza/mp/src/ingestion/ao/dce_downloader.py)

---

## 1. Strategy by Consultation Type

- **BDC (Bons de Commande):** Direct HTTP download via `PortalHttpClient` (`GET /api/tenders/{portal_id}/attachment/files`), cached to `data/attachments/tender_{portal_id}.zip`.
- **AO (Appels d'Offres / DCE):** Bare `httpx` and headless Playwright requests to `EntrepriseDownloadDce$completeDownload` are blocked by Atexo / F5 BIG-IP ASM (`HTTP 433` / `888`). Primary flow uses a **human-in-the-loop Tampermonkey "Download & Forward" userscript**, with `data/dce_inbox/` watcher, manual upload, and interactive Playwright (`download_ao_dce_with_playwright`) as fallbacks.

---

## 2. Tampermonkey "Download & Forward" Flow

1. User clicks **📥 Télécharger DCE (Atexo) ↗** in the Bergag AO modal.
2. Bergag generates a single-use, AO-bound token (`POST /api/dce/ingest-token`, stored as `SHA-256(token)`, 15 min TTL) and opens Atexo with `#ao=<portal_id>&t=<token>&s=<server_origin>` in the URL fragment (never sent to Atexo's server).
3. The userscript (`/api/admin/company-profile/userscript.user.js`) moves the fragment to `sessionStorage`, strips the hash via `history.replaceState`, pre-fills company fields from `/admin/profil-entreprise`, and highlights **Valider**.
4. User clicks **Valider** (`#ctl0_CONTENU_PAGE_validateButton`). Atexo renders Step 2 (`#ctl0_CONTENU_PAGE_EntrepriseDownloadDce_completeDownload`).
5. The userscript replays the Step-2 PRADO `POST` (`PRADO_POSTBACK_TARGET="ctl0$CONTENU_PAGE$EntrepriseDownloadDce$completeDownload"`, `credentials: 'include'`), checks ZIP magic bytes (`PK`), and uploads to `POST /api/dce/ingest` via `GM_xmlhttpRequest` with `X-Ingest-Token`.
6. Bergag validates ZIP integrity + zip-slip safety, writes `data/attachments/tender_{ao_id}.zip` (idempotent on `sha256`), marks `used_at`, and unlocks the file tree via `GET /api/ao/{portal_id}/dce-status`.

---

## 3. Atexo PRADO Selectors (Step 1 Form)

- **URL:** `https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce&refConsultation=<ref>&orgAcronyme=<org>`
- **Controls:** `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_choixTelechargement` (radio), `..._accepterConditions` (checkbox), `..._france` (country radio), `#ctl0_CONTENU_PAGE_validateButton` (submit).
- **Company fields (`..._EntrepriseFormulaireDemande_<field>`):** `nom`, `prenom`, `email`, `raisonSocial`, `ICE`, `address`, `cp`, `ville`, `tel`, `fax`.
