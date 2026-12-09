---
name: bergag-batch-analyst
description: >-
  Run Bergag batch analysis on bergag.nexenflow.com for any sector (1..N, default 1) on open BDC/AO > 50% and auto-apply Section 6 JSON.
---

# Bergag Batch Analyst (Variable Sector `1..N`, > 50%)

Automates your end-to-end Bergag pre-sales workflow against `https://bergag.nexenflow.com` using the helper CLI [bergag_batch.py](./scripts/bergag_batch.py).

## Defaults & Variable Sector Numbering

- **Target URL:** `https://bergag.nexenflow.com` (override with `BERGAG_BASE_URL` or `--base-url`)
- **Sector Selection (`--sector`):** Accepts any **1-based sector number (`1..N`)** matching Bergag's `Secteur :` dropdown (`GET /api/profiles` excluding `all`), a profile slug (e.g. `it_hardware`), or a partial name.
  - **Default (`1`):** `special_ai_hybrid` (*⚡ Solutions Numériques & IA — Profil Hybride Maître*).
  - If the user passes a sector number (e.g. `"sector 3"` or `"5"`), pass `--sector <NUMBER>` to every CLI command below.
  - Each sector stores its queue, prompts, responses, and results in an isolated folder: `data/batch_analyst/<profile_id>/`.
- **Scope:** Open `bdc` (Avis) and `ao` (Appels d'Offres) with `match_score > 50%`, skipping offers that already have a saved `ai-brief` or applied proposals (unless `--force`).
- **Apply Mode:** Automatic (`POST /api/tenders/{id}/ai-brief` followed immediately by `POST /api/tenders/{id}/ai-brief/apply-proposals` using the parsed JSON proposals).

## Prerequisites

The helper reads credentials in this order: CLI flags (`--username`/`--password`/`--token`), environment variables, or `.env` in the repo root:

- `BERGAG_USERNAME` (or `BERGAG_EMAIL`) + `BERGAG_PASSWORD` *(an `admin` or `analyst` account)*
- OR `BERGAG_TOKEN`
- Optional: `BERGAG_BASE_URL` (defaults to `https://bergag.nexenflow.com`)
- For unattended 1-click `.bat` runs (`run` command): a valid `GEMINI_API_KEY` (or `OPENAI_API_KEY`) in `.env` or environment.

If none of these are configured when running `list-sectors` or `fetch-queue`, **stop and ask the user** to add `BERGAG_USERNAME` and `BERGAG_PASSWORD` (or `BERGAG_TOKEN`) to `.env` or provide them in their next message. Never hardcode credentials in files.

## 1-Click Local Batch (`.bat`)

From the repository root, [Run_Bergag_Batch.bat](../../../Run_Bergag_Batch.bat) runs the full automated `run` command (`fetch-queue` → `prepare-one` → Gemini/OpenAI analysis → `submit-one` auto-apply → `report`):

- Double-click `Run_Bergag_Batch.bat` → runs **Sector 1** (`special_ai_hybrid`) immediately.
- `Run_Bergag_Batch.bat 3` → runs **Sector 3** (or any sector `1..N`).
- `Run_Bergag_Batch.bat --choose` → displays numbered sectors `1..N` and prompts for a number.
- `Run_Bergag_Batch.bat 1 --no-pause` → unattended mode for Windows Task Scheduler.

## Step-by-Step Procedure

### 0. (Optional) List Available Sectors (`1..N`)

If the user asks which sectors exist or wants to pick a sector by number:

```powershell
python .agents/skills/bergag-batch-analyst/scripts/bergag_batch.py list-sectors
```

### 1. Fetch the Pending Queue (> 50%, Avis + AO)

Set `<SECTOR>` to the user's chosen number (`1`..`N`, default `1`):

```powershell
python .agents/skills/bergag-batch-analyst/scripts/bergag_batch.py fetch-queue --sector <SECTOR> --min-score 50 --source-type all --limit 50
```

- Resolves `<SECTOR>` to `<PROFILE_ID>`, writes `data/batch_analyst/<PROFILE_ID>/queue.json`, and prints the pending `portal_id`s sorted by `match_score` descending.
- Add `--force` only if the user explicitly asks to re-analyze offers that already have a brief or applied study.
- If `pending_count == 0`, tell the user all `> 50%` open offers for that sector are already analyzed and stop.

### 2. Process Each Offer One by One

Iterate over each item in `pending` sequentially (if there are more than 5 items, you may delegate individual items to `self` subagents or process them one at a time while keeping only one prompt in context at a time):

#### 2a. Prepare Attachments, OCR & Prompt (mirrors the UI "Analyser" CTA)

```powershell
python .agents/skills/bergag-batch-analyst/scripts/bergag_batch.py prepare-one <PORTAL_ID> --sector <SECTOR> --source-type <bdc|ao>
```

- Checks/fetches `.zip` attachments, waits for OCR completion, warms market intelligence, and calls `GET /api/tenders/<PORTAL_ID>/ai-prompt?profile_name=<PROFILE_ID>`.
- Saves the generated prompt to `data/batch_analyst/<PROFILE_ID>/prompts/<PORTAL_ID>.md` and metadata to `data/batch_analyst/<PROFILE_ID>/prompts/<PORTAL_ID>.meta.json`.

#### 2b. Generate the Structured Analysis + Section 6 JSON

1. Read `data/batch_analyst/<PROFILE_ID>/prompts/<PORTAL_ID>.md` and check `files_skipped` / `ocr_status` in `data/batch_analyst/<PROFILE_ID>/prompts/<PORTAL_ID>.meta.json`.
2. Act as the senior Moroccan public procurement engineer requested in the prompt and write a complete response following **all 6 sections** of the prompt's Markdown contract, ending with the valid ` ```json ... ``` ` block in **Section 6**.
3. **Critical JSON & Quality Rules:**
   - Replace every placeholder in Section 6 JSON with real computed numbers (never leave `0` for `opportunity_score`, `line_costs_ht`, `logistics_ht`, `target_margin_pct`, or `<...>` placeholder strings).
   - Keep BDC total proposed TTC `<= 500 000 MAD` and within any buyer Art. 91 remaining headroom reported in the prompt.
   - If `files_skipped` is non-empty or `ocr_status == "needs_ocr_unavailable"`, state clearly in Section 1 and Section 5 which PDFs are scanned/unreadable and lower confidence accordingly (`GO SOUS RÉSERVE` / `STUDY`) rather than inventing missing technical specs.
4. Save your response to `data/batch_analyst/<PROFILE_ID>/responses/<PORTAL_ID>.md`.

#### 2c. Submit Brief & Auto-Apply JSON Proposals

```powershell
python .agents/skills/bergag-batch-analyst/scripts/bergag_batch.py submit-one <PORTAL_ID> --sector <SECTOR> --response-file data/batch_analyst/<PROFILE_ID>/responses/<PORTAL_ID>.md
```

- Posts to `POST /api/tenders/<PORTAL_ID>/ai-brief`.
- Rejects accidental prompt-echoes automatically.
- Maps the extracted `proposals` (`line_costs`, `logistics`, `margin`, `study`, `checklist_items`, `sourcing_items`) into `POST /api/tenders/<PORTAL_ID>/ai-brief/apply-proposals` and applies them immediately without asking for manual confirmation.
- Saves the full audit record to `data/batch_analyst/<PROFILE_ID>/results/<PORTAL_ID>.applied.json`.

*(Use `--stage-only` only if the user explicitly asks to stage proposals without applying them.)*

### 3. Generate Final Batch Summary

After all queued tenders are processed:

```powershell
python .agents/skills/bergag-batch-analyst/scripts/bergag_batch.py report --sector <SECTOR>
```

- Generates `data/batch_analyst/<PROFILE_ID>/batch_summary.md` and prints the Markdown table summarizing the sector, every processed `portal_id`, score, verdict, target quote TTC, applied sections, and any scanned-PDF alerts.
- Present that summary table to the user, highlighting any `GO` opportunities and any scanned-PDF warnings that need visual review.
