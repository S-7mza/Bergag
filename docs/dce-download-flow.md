# Atexo DCE Download & Forward Flow (`marchespublics.gov.ma`)

## Summary & Strategy Decision

Server-side automated downloads (HTTP clients and headless Playwright) are blocked by Atexo / F5 BIG-IP ASM on `marchespublics.gov.ma` (`HTTP 433` / `HTTP 888`). Rather than attempting to evade WAF protections, the application uses a **human-in-the-loop "Download & Forward" Tampermonkey userscript**:

1. The user clicks **📥 Télécharger DCE (Atexo) ↗** in the Bergag AO modal.
2. Bergag generates a short-lived, single-use, AO-bound ingest token (`POST /api/dce/ingest-token`) and opens the Atexo consultation URL with `#ao=<portal_id>&t=<token>&s=<server_origin>` in the URL fragment (never transmitted to Atexo's HTTP server).
3. The Tampermonkey userscript reads the fragment into `sessionStorage`, strips the hash via `history.replaceState`, pre-fills the company identification form, and highlights **Valider**.
4. After the user clicks **Valider**, Atexo renders Step 2 (`EntrepriseDownloadDce$completeDownload`), which triggers a PRADO `POST` postback that returns the `.zip` archive directly in the user's authenticated browser session.
5. The userscript replays that Step-2 PRADO `POST` via `fetch(..., { credentials: 'include' })`, validates the ZIP magic bytes (`PK`), and forwards the archive directly to `POST /api/dce/ingest` using `GM_xmlhttpRequest` with `X-Ingest-Token`.
6. The Bergag UI polls `GET /api/ao/{portal_id}/dce-status` and unlocks the extracted files automatically.

The existing `data/dce_inbox/` watcher and manual drag-and-drop upload remain active as a fallback.

---

## Observed Portal Flow

### 1. Consultation URL Pattern

- **URL:** `https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce&refConsultation=<ref>&orgAcronyme=<org>`
- **Identifiers:**
  - `refConsultation`: numeric consultation ID on the portal (mapped to `portal_id` in Bergag, e.g. `10001066463` or `1066463`).
  - `orgAcronyme`: 3-character organism acronym (e.g. `o8p`).

### 2. Step 1 — Identification Form (PRADO PHP)

- **Radio (DCE choice):** `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_choixTelechargement`
- **Terms checkbox:** `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_accepterConditions`
- **Country radio (Maroc):** `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_france`
- **Company fields (pre-filled from `/api/admin/company-profile`):**
  - `nom`: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_nom`
  - `prenom`: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_prenom`
  - `email`: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_email`
  - `raison_social`: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_raisonSocial`
  - `ice`: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_ICE`
  - `adresse`: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_address`
  - `cp`: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_cp`
  - `ville`: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_ville`
  - `tel`: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_tel`
  - `fax`: `#ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_fax`
- **Submit button:** `#ctl0_CONTENU_PAGE_validateButton`
- **CAPTCHA:** None observed on the DCE withdrawal form.

### 3. Step 2 — File Delivery Mechanism

Submitting Step 1 performs a full-page `POST` reload back to the same URL and renders:
- `#ctl0_CONTENU_PAGE_EntrepriseDownloadDce_completeDownload` (a PRADO `LinkButton` with `href="javascript://"`).
- **Delivery method:** **Form `POST` returning the binary `.zip` directly** (PRADO postback on `#main_form` / enclosing `<form>`):
  - `PRADO_POSTBACK_TARGET = "ctl0$CONTENU_PAGE$EntrepriseDownloadDce$completeDownload"`
  - `PRADO_POSTBACK_PARAMETER = ""`
  - All existing form inputs (`PRADO_PAGESTATE`, CSRF/session hidden inputs) must be included in `FormData(form)` along with browser session cookies (`credentials: 'include'`).

### 4. Expected File Response Headers

- `Content-Type`: `application/zip` or `application/octet-stream` (payload starts with ZIP local file header `50 4B 03 04` / `PK`).
- `Content-Disposition`: `attachment; filename="<archive>.zip"` (used by the userscript to preserve the original filename before sanitization on the server).
- `Content-Length`: archive byte size (enforced server-side up to `DCE_MAX_UPLOAD_MB`, default `200` MB).

---

## Security & Idempotency Model

- **Fragment isolation:** `#ao=...&t=...&s=...` is never sent in HTTP requests to `marchespublics.gov.ma`, and is immediately saved to tab-scoped `sessionStorage` and removed from the address bar via `history.replaceState`.
- **Single-use hashed tokens:** `POST /api/dce/ingest-token` stores only `SHA-256(token)`, bound to `ao_id`, expiring after 15 minutes.
- **Consumed on success only:** `X-Ingest-Token` is marked `used_at` only after the ZIP passes magic-byte, `zipfile.ZipFile` integrity, and zip-slip path traversal checks and is written to `data/attachments/tender_{ao_id}.zip`.
- **Idempotency:** If the incoming ZIP's `sha256` matches the already stored archive for `ao_id`, `POST /api/dce/ingest` returns HTTP 200 without duplicating storage.
- **No CORS exposure:** `GM_xmlhttpRequest` bypasses browser CORS restrictions cleanly, so `marchespublics.gov.ma` is never added to `Access-Control-Allow-Origin`.

---

## Manual End-to-End Test Checklist

1. Open `/admin/profil-entreprise` and verify your company details are saved.
2. Click **Installer / Mettre à jour le script Tampermonkey** (`/api/admin/company-profile/userscript.user.js`) and confirm Tampermonkey shows version `1.1.0` with `@grant GM_xmlhttpRequest` and `@connect <your-bergag-host>`.
3. Open any AO card in Bergag and click **📥 Télécharger DCE (Atexo) ↗**.
4. Confirm the button switches to **En attente du DCE...** and the Atexo tab opens with the hash stripped from the URL bar.
5. Verify the Bergag banner appears (`Bergag prêt : cliquez sur Valider...`), company fields are pre-filled, and **Valider** is outlined in green.
6. Click **Valider** on Atexo.
7. Confirm Step 2 automatically fetches the ZIP, uploads it to `/api/dce/ingest`, and displays **✅ DCE reçu par Bergag ! Vous pouvez fermer cet onglet.**
8. Return to Bergag and confirm the toast **✅ DCE reçu automatiquement** appears and the Folder Discovery file tree unlocks immediately without any drag-and-drop.
