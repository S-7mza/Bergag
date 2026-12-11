# Bell Notifications Architecture & Root-Cause Diagnostic

> **Symptom Diagnosed:** Browser/in-app popups alert the user about new high-scoring `Avis` / `AO` (`>= 70%`), yet the **Bell Notification Center** remains empty (`0` items / `0` badge).  
> **Scope:** End-to-end trace across `pwa.js`, `notifications_center.js`, `notifications.py`, `notification_engine.py`, `notification_rules.py`, `notification_watcher.py`, `ai_matching_agent.py`, `workers/tasks.py`, and `scheduler/jobs.py`.

---

## 1. How the Two Notification Systems Work Today

Bergag currently runs **two separate notification pipelines** that do **not** share a trigger or write path:

```mermaid
flowchart TD
    subgraph P1["Pipeline 1: Live Popup & PWA Scanner (pwa.js)"]
        T1["Every 5 min: checkHighScoreOffers()"] --> Q1["GET /api/notifications?tab=unread&limit=15"]
        Q1 -->|empty| Q2["Fallback: GET /api/feed/high-score-alerts"]
        Q2 --> Q3["Scores live via ScoringCascade + AI + XYZ >= 70%"]
        Q3 --> D1["Checks browser localStorage ledger (72h)"]
        D1 -->|unseen| POP["Shows In-App Banner + OS Popup<br/>(NEVER writes to DB notifications table)"]
    end

    subgraph P2["Pipeline 2: Bell Notification Center (notifications_center.js + DB)"]
        POLL["Every 60s: GET /api/notifications/unread-count"] --> DB[(PostgreSQL notifications table)]
        OPEN["Click Bell: GET /api/notifications?tab=unread"] --> DB
        SYNC["Only manual '🔄 Nouveautés' or ARQ task_evaluate_notifications"] --> EVAL["evaluate_new_matches_for_users()"]
        EVAL --> PM["Queries ProfileMatch JOIN CompanyProfile<br/>where Tender.created_at >= cutoff"]
        PM --> RULES["Applies NotificationRules (core: 75% BDC / >=24h; adj: 90% BDC)"]
        RULES --> ENG["NotificationEngine.emit_notification()"]
        ENG --> DB
    end
```

### Summary of Differences Between Popup vs. Bell

| Dimension | Popup Banner / OS Alert ([`pwa.js`](../../src/api/static/js/core/pwa.js)) | Bell Center ([`notifications_center.js`](../../src/api/static/js/core/notifications_center.js) + [`notification_watcher.py`](../../src/engine/notification_watcher.py)) |
|---|---|---|
| **Trigger cadence** | Every **5 minutes** in browser (`POLL_INTERVAL_MS`), plus manual test | Only via ARQ `task_evaluate_notifications` or manual **`🔄 Nouveautés`** (`POST /api/notifications/sync-now`) |
| **Data source** | Live `/api/feed/high-score-alerts` (fallback `/api/feed`) | PostgreSQL `notifications` rows emitted from **`ProfileMatch` only** |
| **Score formula** | `max(cascade.overall_score, ai_matching.matching_rate, xyz.opportunity_score)` | **`ProfileMatch.overall_score = diag.matching_rate` ONLY** (AI-only sub-score, ignores cascade/bordereau!) |
| **Score threshold** | `>= 70%` (`MIN_SCORE_THRESHOLD = 70`) | Default core rule: `>= 75%` (BDC) / `>= 65%` (AO); adjacent sectors: `>= 90%` (BDC) / `>= 85%` (AO) |
| **Deadline cutoff** | Any open notice (`> 0h` remaining) | Default rules enforce **`min_hours_to_deadline >= 24`** (drops `< 24h` urgent notices!) |
| **State tracking** | Browser `localStorage` (`bergag_pwa_notified_70_v1`) | Server `notifications` `(user_email, dedupe_key)` + `NotificationPreference.last_seen_at` |

---

## 2. Why You See Popups While the Bell Stays Empty (7 Root Causes)

### Root Cause 1 — Disconnected Fallback Pipeline (`pwa.js` → `/api/feed/high-score-alerts`)
- In [`pwa.js`](../../src/api/static/js/core/pwa.js#L455-L549), `_fetchAlertsPayload(profile)` first checks `GET /api/notifications?tab=unread&limit=15`.
- Whenever the Bell inbox is empty (`0` rows), it immediately falls back to [`GET /api/feed/high-score-alerts`](../../src/api/routes/feed.py#L2689) (and `/api/feed`).
- Those feed endpoints score open tenders in memory and trigger `showInAppAlertBanner()` / OS popups, **without inserting any row into the `notifications` table**. That is why a popup can appear right in front of you while the Bell remains at `0`.

### Root Cause 2 — `ProfileMatch.overall_score` Only Stores `matching_rate` (Under-Scoring Compared to Feed)
- Look at [`ai_matching_agent.py`](../../src/engine/ai_matching_agent.py#L340-L364):
  ```python
  overall_val = Decimal(str(diag.matching_rate))
  match_row = ProfileMatch(..., overall_score=overall_val, ...)
  ```
- Meanwhile, the main feed and popup (`/api/feed/high-score-alerts`) evaluate tenders using `max(match_score, ai_matching.matching_rate, xyz_evaluation.opportunity_score)`, where hybrid/bordereau matching frequently pushes a tender to **75%–90%** even when `diag.matching_rate` alone is **55%–68%** (e.g., BDC `#425550`: Feed score `64%` / `IA: 55%` / `Bordereau: 100%`).
- [`evaluate_new_matches_for_users()`](../../src/engine/notification_watcher.py#L570-L588) reads **only** `ProfileMatch.overall_score` (`diag.matching_rate`)—so tenders that clear `70%` in the feed/popup silently fail the Bell's `75%` / `90%` thresholds.

### Root Cause 3 — Harsh Default Rule Cutoffs (`min_score_bdc = 75% / 90%` & `min_hours_to_deadline = 24h`)
- [`ensure_user_notification_defaults()`](../../src/engine/notification_rules.py#L249-L291) creates two default rules:
  1. `core`: `profile_ids = [primary_sector]`, `min_score_bdc = 75.0`, `min_score_ao = 65.0`, **`min_hours_to_deadline = 24`**
  2. `adjacent`: all other sectors, **`min_score_bdc = 90.0`**, **`min_score_ao = 85.0`**, **`min_hours_to_deadline = 24`**
- In [`evaluate_rule_against_tender()`](../../src/engine/notification_rules.py#L106-L116):
  - Any BDC scoring **70%–74.9%** triggers the `pwa.js` popup (`>= 70%`) but is rejected by the Bell (`< 75%`).
  - Any urgent BDC/AO closing within **24 hours** returns `RuleMatchResult(False, "deadline_too_close")` and is dropped completely, even though under Decree 2-22-431 Art. 91 many BDCs have short 48h windows.
  - Because `ensure_user_notification_defaults()` only runs `if not existing_rules:`, changing your active profile later (e.g. from `it_hardware` to `special_ai_hybrid`) leaves the old `core_rule` locked on the previous `profile_id` while restricting the new active profile to the **`90%` adjacent bar**.

### Root Cause 4 — `Tender.created_at >= cutoff` + `last_seen_at` Drops Re-Scored & Post-Clear Tenders
- When clicking **`🔄 Nouveautés`**, [`sync_notifications_now()`](../../src/api/routes/notifications.py#L786-L795) computes:
  ```python
  since_dt = max(last_dt, now - timedelta(hours=24))
  ```
- [`evaluate_new_matches_for_users()`](../../src/engine/notification_watcher.py#L583) then filters by:
  ```python
  Tender.created_at >= cutoff
  ```
- Consequences:
  1. Clicking **`🧹 Nettoyer`** (`POST /api/notifications/clear-all`) advances `pref.last_seen_at = now`. Any consultation ingested before `now` whose `ProfileMatch` score was computed or updated **after** `now` has `Tender.created_at < last_seen_at` and is **permanently skipped** by `sync-now` (even though its `ProfileMatch.evaluated_at >= last_seen_at`).
  2. Similarly, historical catch-up batches or tenders whose `attachments` / `line_items` arrive slightly later are skipped because `Tender.created_at` reflects first DB insert, not `evaluated_at` / `updated_at`.

### Root Cause 5 — `dedupe_key` Permanently Blocks Re-Notification After `🧹 Nettoyer` / Archive
- Look at [`NotificationEngine.emit_notification()`](../../src/engine/notification_engine.py#L122-L131):
  ```python
  existing = select(Notification).where(
      Notification.user_email == clean_email,
      Notification.dedupe_key == dedupe_key,
  )
  if existing is not None:
      return existing
  ```
- `dedupe_key` for match notifications is `f"new_match:{pid}:{sec_slug}"`.
- Because `clear-all` only sets `archived_at = now` while **retaining the row**, any re-evaluation or `sync-now` for that tender matches the archived row on `dedupe_key` and silently returns without creating or surfacing an unread notification.

### Root Cause 6 — `task_evaluate_notifications` Is Not Independently Scheduled
- In [`scheduler/jobs.py`](../../src/scheduler/jobs.py#L901-L983):
  - `task_check_deadline_countdowns` runs hourly (`:05`),
  - **`task_evaluate_notifications` is not scheduled on any recurring cron slot**.
- Instead, `task_evaluate_notifications` is only enqueued at the tail of `task_sync_all_profiles` ([`tasks.py:65`](../../src/workers/tasks.py#L65)), `task_run_awards_sync` ([`tasks.py:931,944`](../../src/workers/tasks.py#L931)), and `reconcile_orphan_awards` ([`tasks.py:1233`](../../src/workers/tasks.py#L1233)).
- Note also: [`AoIngestionPipeline.run()`](../../src/ingestion/ao/pipeline.py#L1327-L1331) inline-scores only `"software_data"`, relying on `task_sync_all_profiles` via ARQ later. If ARQ `QUEUE_FAST` stalls, isn't running, or `task_sync_all_profiles` errors before line 65, no match evaluation runs at all.

### Root Cause 7 — Top-15 Pre-Dedupe Cap (`user_candidates[:15]`) + Rollup Behavior
- In [`notification_watcher.py:644`](../../src/engine/notification_watcher.py#L644), `evaluate_new_matches_for_users()` loops only over `user_candidates[:15]` **before** checking `dedupe_key` or `muted`.
- If 15+ tenders in a 24h window were already emitted (and read/archived), newer matches below rank #15 never reach `emit_notification()` at all until the 24h `created_at` window rotates out.

---

## 3. Recommended Fixes to Unify Popup & Bell Reliability

1. **Align Scoring & Thresholds Between Popup and Bell**:
   - Persist hybrid `ScoringCascadeEngine` score (or `max(diag.matching_rate, cascade_score)`) into `ProfileMatch.overall_score` so Bell rule evaluation sees the exact score shown in the Feed and PWA popup.
   - Lower default `core_rule.min_score_bdc` from `75.0` -> `70.0` (matching `pwa.js`) and `min_hours_to_deadline` from `24` -> `2` so urgent 48h Art. 91 BDCs aren't silently dropped.
   - Sync `core_rule.profile_ids` with the user's active profile (or include `special_ai_hybrid` + primary sector).

2. **Emit Bell Rows Whenever `/api/feed/high-score-alerts` Surfaces Unseen High-Score Offers (Optional Auto-Bridge) OR Trigger `sync_notifications_now` Directly**:
   - Have `pwa.js` call `POST /api/notifications/sync-now` + `Alpine.store('notifications').refreshUnreadCount()` whenever it falls back to `/api/feed/high-score-alerts` and finds unseen `>= 70%` offers, OR have `evaluate_new_matches_for_users()` score against `ProfileMatch.evaluated_at >= cutoff` as well as `Tender.created_at >= cutoff`.

3. **Fix `user_candidates[:15]` Cap & Scheduling**:
   - Filter out already-emitted `dedupe_key`s **before** slicing `[:15]`, and schedule `task_evaluate_notifications` in `scheduler/jobs.py` right alongside hourly delta sync (`QUEUE_FAST`) instead of relying solely on `task_sync_all_profiles` completion.
