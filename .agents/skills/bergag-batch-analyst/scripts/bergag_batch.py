"""CLI helper for the Bergag Batch Analyst Antigravity skill.

Connects to Bergag (default: https://bergag.nexenflow.com), resolves a sector
by 1-based index (1..N matching Bergag's sector dropdown, where 1 is
`special_ai_hybrid`) or slug, fetches open Avis (BDC) and Appels d'Offres (AO)
with score > 50%, prepares attachments + OCR + AI prompts mirroring the UI
"Analyser" CTA, and submits + auto-applies Section 6 JSON proposals.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

DEFAULT_BASE_URL = "https://bergag.nexenflow.com"
DEFAULT_SECTOR = "1"
DEFAULT_PROFILE = "special_ai_hybrid"
DEFAULT_MIN_SCORE = 50.0
DEFAULT_WORK_DIR = Path("data/batch_analyst")


def load_dotenv_file(dotenv_path: Path = Path(".env")) -> Dict[str, str]:
    """Parses simple KEY=VALUE pairs from a local .env file without external dependencies."""
    values: Dict[str, str] = {}
    if not dotenv_path.exists():
        return values
    for raw_line in dotenv_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def resolve_config(
    *,
    base_url: Optional[str] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
    token: Optional[str] = None,
    dotenv_path: Path = Path(".env"),
) -> Dict[str, str]:
    """Resolves Bergag URL and auth credentials from CLI args -> env vars -> .env."""
    dotenv = load_dotenv_file(dotenv_path)

    def _pick(*names: str, explicit: Optional[str] = None) -> str:
        if explicit:
            return explicit.strip()
        for n in names:
            v = os.environ.get(n)
            if v and v.strip():
                return v.strip()
        for n in names:
            v = dotenv.get(n)
            if v and v.strip():
                return v.strip()
        return ""

    resolved_url = (_pick("BERGAG_BASE_URL", explicit=base_url) or DEFAULT_BASE_URL).rstrip("/")
    resolved_user = _pick("BERGAG_USERNAME", "BERGAG_EMAIL", explicit=username)
    resolved_pass = _pick("BERGAG_PASSWORD", explicit=password)
    resolved_token = _pick("BERGAG_TOKEN", explicit=token)
    return {
        "base_url": resolved_url,
        "username": resolved_user,
        "password": resolved_pass,
        "token": resolved_token,
    }


class BergagBatchClient:
    """Thin authenticated httpx wrapper around Bergag's REST endpoints."""

    def __init__(
        self,
        base_url: str,
        *,
        username: str = "",
        password: str = "",
        token: str = "",
        work_dir: Path = DEFAULT_WORK_DIR,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = 45.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.work_dir = Path(work_dir)
        self.session_file = self.work_dir / ".session_token.json"
        self.token = token or self._load_cached_token()
        self.client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )

    def close(self) -> None:
        self.client.close()

    def _load_cached_token(self) -> str:
        if not self.session_file.exists():
            return ""
        try:
            data = json.loads(self.session_file.read_text(encoding="utf-8"))
            if data.get("base_url") == self.base_url and data.get("token"):
                return str(data["token"])
        except Exception:
            pass
        return ""

    def _save_cached_token(self, token: str) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.session_file.write_text(
            json.dumps(
                {
                    "base_url": self.base_url,
                    "token": token,
                    "saved_at": datetime.now(timezone.utc).isoformat(),
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def login(self) -> str:
        if not self.username or not self.password:
            raise RuntimeError(
                "Missing Bergag credentials. Set BERGAG_USERNAME and BERGAG_PASSWORD "
                "(or BERGAG_TOKEN) in .env / environment, or pass --username/--password."
            )
        resp = self.client.post(
            "/api/auth/login",
            json={"username_or_email": self.username, "password": self.password},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Bergag login failed ({resp.status_code}): {resp.text[:300]}")
        payload = resp.json()
        token = str(payload.get("token") or "")
        if not token:
            raise RuntimeError("Bergag login response missing token.")
        self.token = token
        self._save_cached_token(token)
        return token

    def ensure_authenticated(self) -> None:
        if not self.token:
            self.login()

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        self.ensure_authenticated()
        headers = dict(kwargs.pop("headers", None) or {})
        headers["Authorization"] = f"Bearer {self.token}"
        resp = self.client.request(method, path, headers=headers, **kwargs)
        if resp.status_code == 401 and self.username and self.password:
            self.login()
            headers["Authorization"] = f"Bearer {self.token}"
            resp = self.client.request(method, path, headers=headers, **kwargs)
        return resp


def list_sectors(client: BergagBatchClient) -> List[Dict[str, Any]]:
    """Fetches sector profiles from GET /api/profiles (excluding 'all') numbered 1..N."""
    resp = client.request("GET", "/api/profiles")
    if resp.status_code >= 400:
        raise RuntimeError(f"GET /api/profiles failed ({resp.status_code}): {resp.text[:300]}")
    raw = resp.json()
    if not isinstance(raw, list):
        raise RuntimeError("Unexpected response from GET /api/profiles.")

    sectors: List[Dict[str, Any]] = []
    idx = 1
    for p in raw:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").strip()
        if not pid or pid == "all":
            continue
        sectors.append(
            {
                "number": idx,
                "id": pid,
                "profile_name": str(p.get("profile_name") or pid),
                "icon": str(p.get("icon") or "🏷️"),
                "scoring_mode": str(p.get("scoring_mode") or "cascade"),
                "catalog_count": int(p.get("catalog_count") or 0),
                "keywords_count": int(p.get("keywords_count") or 0),
            }
        )
        idx += 1
    return sectors


def resolve_sector(
    client: BergagBatchClient,
    sector: str | int = DEFAULT_SECTOR,
) -> Dict[str, Any]:
    """Resolves a 1-based sector number (1..N), profile ID slug, or partial name."""
    sectors = list_sectors(client)
    if not sectors:
        raise RuntimeError("No sector profiles returned by Bergag /api/profiles.")

    raw = str(sector or DEFAULT_SECTOR).strip()
    if raw.isdigit():
        num = int(raw)
        if 1 <= num <= len(sectors):
            return sectors[num - 1]
        available = ", ".join(f"{s['number']}={s['id']}" for s in sectors)
        raise ValueError(f"Sector number {num} out of range (valid: 1..{len(sectors)} -> {available}).")

    low = raw.lower()
    for s in sectors:
        if s["id"].lower() == low:
            return s
    for s in sectors:
        if low in s["profile_name"].lower():
            return s

    available = ", ".join(f"{s['number']}: {s['id']} ({s['profile_name']})" for s in sectors)
    raise ValueError(f"Unknown sector '{sector}'. Available sectors: {available}")


def sector_work_dir(base_work_dir: Path, profile_id: str, *, explicit_work_dir: bool = False) -> Path:
    """Uses <base_work_dir>/<profile_id> by default so each sector's queue & results stay isolated."""
    if explicit_work_dir:
        return base_work_dir
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", profile_id or DEFAULT_PROFILE)
    return base_work_dir / safe_id


def _is_closed_or_cancelled(item: Dict[str, Any]) -> bool:
    verdict = str(item.get("decision_verdict") or "").upper()
    status = str(item.get("status") or "").lower()
    if verdict in {"CLÔTURÉ", "ANNULÉ", "CLOSED", "CANCELLED"}:
        return True
    if status in {"annule", "cancelled", "closed", "cloture"}:
        return True
    return False


def _score_passes(score: float, min_score: float, inclusive: bool) -> bool:
    return score >= min_score if inclusive else score > min_score


def _check_already_analyzed(
    client: BergagBatchClient,
    portal_id: int,
    *,
    feed_item: Optional[Dict[str, Any]] = None,
    work_dir: Optional[Path] = None,
) -> str:
    """Returns a non-empty skip reason if the offer was already studied/briefed/applied."""
    if feed_item and feed_item.get("antigravity_study"):
        return "already_studied"
    if work_dir and (work_dir / "results" / f"{portal_id}.applied.json").exists():
        return "already_applied_local"

    try:
        brief_resp = client.request("GET", f"/api/tenders/{portal_id}/ai-brief")
    except Exception:
        return "api_error_skipped"

    if brief_resp.status_code == 200:
        brief = brief_resp.json()
        has_summary = bool((brief.get("summary") or "").strip())
        has_decision = bool((brief.get("decision") or "").strip())
        val_hist = brief.get("validation_history") or {}
        has_applied = bool(val_hist.get("applied_sections"))
        if has_applied:
            return "already_applied"
        if has_summary:
            return "already_briefed"
        if has_decision:
            return "already_decided"
    elif brief_resp.status_code >= 500:
        return "api_error_skipped"
    return ""


def fetch_queue(
    client: BergagBatchClient,
    *,
    sector: str | int = DEFAULT_SECTOR,
    min_score: float = DEFAULT_MIN_SCORE,
    inclusive: bool = False,
    source_type: str = "all",
    limit: int = 50,
    force: bool = False,
    work_dir: Path = DEFAULT_WORK_DIR / DEFAULT_PROFILE,
    resolved_sector: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Queries Bergag feed for open BDC & AO matching score filter and skips already-analyzed items."""
    sec = resolved_sector or resolve_sector(client, sector)
    profile = sec["id"]

    sources = ["bdc", "ao"] if source_type == "all" else [source_type]
    seen_keys: set[Tuple[str, int]] = set()
    raw_candidates: List[Dict[str, Any]] = []

    for src in sources:
        resp = client.request(
            "GET",
            "/api/feed",
            params={
                "profile_name": profile,
                "min_score": str(min_score),
                "status_filter": "open",
                "source_type": src,
                "sort_by": "score_desc",
                "slim": "true",
                "limit": "5000",
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"GET /api/feed ({src}) failed ({resp.status_code}): {resp.text[:300]}")
        items = resp.json()
        if not isinstance(items, list):
            continue
        for it in items:
            pid = it.get("portal_id")
            it_src = str(it.get("source_type") or src).lower()
            if pid is None:
                continue
            key = (it_src, int(pid))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if _is_closed_or_cancelled(it):
                continue
            score = float(it.get("match_score") or 0.0)
            if not _score_passes(score, min_score, inclusive):
                continue
            raw_candidates.append(it)

    raw_candidates.sort(key=lambda x: (float(x.get("match_score") or 0.0), int(x.get("portal_id") or 0)), reverse=True)

    pending: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for it in raw_candidates:
        if len(pending) >= limit:
            break
        pid = int(it["portal_id"])
        already_reason = ""
        if not force:
            already_reason = _check_already_analyzed(
                client,
                pid,
                feed_item=it,
                work_dir=work_dir,
            )
        if already_reason:
            skipped.append({"portal_id": pid, "reason": already_reason, "match_score": it.get("match_score")})
            continue

        pending.append(
            {
                "portal_id": pid,
                "source_type": str(it.get("source_type") or "bdc").lower(),
                "reference": it.get("reference") or "",
                "title": it.get("title") or "",
                "buyer_name": it.get("buyer_name") or "",
                "execution_location": it.get("execution_location") or "",
                "main_category": it.get("main_category") or "",
                "deadline_at": it.get("deadline_at") or "",
                "match_score": round(float(it.get("match_score") or 0.0), 1),
                "decision_verdict": it.get("decision_verdict") or "",
                "line_item_count": int(it.get("line_item_count") or 0),
                "portal_url": it.get("portal_url") or "",
            }
        )

    work_dir.mkdir(parents=True, exist_ok=True)
    queue_payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "base_url": client.base_url,
        "sector_number": sec["number"],
        "profile_id": profile,
        "profile_name": sec["profile_name"],
        "sector_icon": sec["icon"],
        "min_score": min_score,
        "inclusive": inclusive,
        "source_type": source_type,
        "total_matching_candidates": len(raw_candidates),
        "skipped_count": len(skipped),
        "pending_count": len(pending),
        "pending": pending,
        "skipped": skipped,
    }
    (work_dir / "queue.json").write_text(json.dumps(queue_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return queue_payload


def prepare_one(
    client: BergagBatchClient,
    portal_id: int,
    *,
    sector: str | int = DEFAULT_SECTOR,
    source_type_hint: str = "",
    max_chars: Optional[int] = None,
    include_radar: bool = True,
    target_margin_pct: float = 25.0,
    tjm_mad: float = 1500.0,
    ocr_poll_attempts: int = 20,
    ocr_poll_interval: float = 1.5,
    force: bool = False,
    work_dir: Path = DEFAULT_WORK_DIR / DEFAULT_PROFILE,
    resolved_sector: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Mirrors the UI Analyse CTA: attachment check/fetch, OCR wait, and AI prompt generation."""
    sec = resolved_sector or resolve_sector(client, sector)
    profile = sec["id"]

    if not force:
        already_reason = _check_already_analyzed(client, portal_id, work_dir=work_dir)
        if already_reason:
            return {
                "portal_id": portal_id,
                "profile_id": profile,
                "skipped": True,
                "skip_reason": already_reason,
            }

    files_info: Dict[str, Any] = {}
    files_resp = client.request("GET", f"/api/tenders/{portal_id}/attachment/files")
    if files_resp.status_code == 200:
        files_info = files_resp.json()

    if not files_info.get("available"):
        fetch_resp = client.request("POST", f"/api/tenders/{portal_id}/attachment/fetch-server", json={})
        if fetch_resp.status_code == 200:
            files_info = fetch_resp.json()

    ocr_status: Dict[str, Any] = {}
    for attempt in range(max(1, ocr_poll_attempts)):
        ocr_resp = client.request("GET", f"/api/tenders/{portal_id}/attachment/ocr-status")
        if ocr_resp.status_code != 200:
            break
        ocr_status = ocr_resp.json()
        if ocr_status.get("status") != "running" or attempt == ocr_poll_attempts - 1:
            break
        time.sleep(ocr_poll_interval)

    # Warm market corridor endpoints just like runFullOfferAnalysis()
    client.request("GET", f"/api/tenders/{portal_id}/similar-awards")

    eff_max_chars = max_chars or (60000 if source_type_hint.lower() == "ao" else 32000)
    prompt_resp = client.request(
        "GET",
        f"/api/tenders/{portal_id}/ai-prompt",
        params={
            "profile_name": profile,
            "include_radar": "true" if include_radar else "false",
            "max_chars": str(eff_max_chars),
            "target_margin_pct": str(target_margin_pct),
            "tjm_mad": str(tjm_mad),
        },
    )
    if prompt_resp.status_code >= 400:
        raise RuntimeError(
            f"GET /api/tenders/{portal_id}/ai-prompt failed ({prompt_resp.status_code}): {prompt_resp.text[:300]}"
        )

    prompt_data = prompt_resp.json()
    prompt_text = str(prompt_data.get("prompt") or "")
    actual_source_type = str(prompt_data.get("source_type") or source_type_hint or "bdc").lower()

    # If caller didn't know source_type was 'ao' and default 32k was used, re-fetch with 60k like UI
    if max_chars is None and not source_type_hint and actual_source_type == "ao" and eff_max_chars < 60000:
        retry_resp = client.request(
            "GET",
            f"/api/tenders/{portal_id}/ai-prompt",
            params={
                "profile_name": profile,
                "include_radar": "true" if include_radar else "false",
                "max_chars": "60000",
                "target_margin_pct": str(target_margin_pct),
                "tjm_mad": str(tjm_mad),
            },
        )
        if retry_resp.status_code == 200:
            prompt_data = retry_resp.json()
            prompt_text = str(prompt_data.get("prompt") or "")

    prompts_dir = work_dir / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = prompts_dir / f"{portal_id}.md"
    meta_path = prompts_dir / f"{portal_id}.meta.json"
    prompt_path.write_text(prompt_text, encoding="utf-8")

    meta = {
        "portal_id": portal_id,
        "source_type": actual_source_type,
        "reference": prompt_data.get("reference") or "",
        "sector_number": sec["number"],
        "profile_id": prompt_data.get("profile_id") or profile,
        "profile_name": sec["profile_name"],
        "char_count": prompt_data.get("char_count") or len(prompt_text),
        "approx_tokens": prompt_data.get("approx_tokens") or max(1, len(prompt_text) // 4),
        "has_zip": bool(prompt_data.get("has_zip")),
        "cps_included": bool(prompt_data.get("cps_included")),
        "files_included": prompt_data.get("files_included") or [],
        "files_skipped": prompt_data.get("files_skipped") or [],
        "fetch_warning": prompt_data.get("fetch_warning"),
        "ocr_status": ocr_status,
        "prompt_file": str(prompt_path),
        "prepared_at": datetime.now(timezone.utc).isoformat(),
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def infer_brief_decision(summary_text: str) -> str:
    """Extracts GO / STUDY / NO-GO decision from Section 6 JSON or Markdown verdict."""
    for m in reversed(list(re.finditer(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", summary_text, re.IGNORECASE))):
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                v = str(obj.get("verdict") or "").upper().strip()
                if v == "GO":
                    return "GO"
                if v == "NO-GO":
                    return "NO-GO"
                if v in {"CONSIDER", "STUDY", "GO SOUS RÉSERVE", "GO SOUS RESERVE"}:
                    return "STUDY"
        except Exception:
            continue
    upper = summary_text.upper()
    if re.search(r"\bNO[\s\-]?GO\b", upper):
        return "NO-GO"
    if re.search(r"GO\s+SOUS\s+R[ÉE]SERVE|\bCONSIDER\b", upper):
        return "STUDY"
    if re.search(r"\*\*D[ÉE]CISION\s+RECOMMAND[ÉE]E\*\*\s*:\s*`?GO`?", upper):
        return "GO"
    return "STUDY"


def build_apply_payload_from_proposals(
    proposals: Dict[str, Any],
    *,
    tva_rate: float = 20.0,
) -> Dict[str, Any]:
    """Converts `POST /ai-brief`'s `proposals` object into `ApplyAiProposalsRequest`."""
    lc = proposals.get("line_costs") or {}
    lg = proposals.get("logistics") or {}
    mg = proposals.get("margin") or {}
    study = proposals.get("study")
    checklist_items = [str(c).strip() for c in (proposals.get("checklist_items") or []) if str(c).strip()]
    sourcing_items = [dict(s) for s in (proposals.get("sourcing_items") or []) if isinstance(s, dict)]

    line_costs_ht: Dict[str, float] = {}
    for row in lc.get("rows") or []:
        key = str(row.get("key") or "")
        val = row.get("proposed_unit_ht")
        if key and val is not None:
            try:
                num = float(val)
                if num >= 0:
                    line_costs_ht[key] = num
            except (TypeError, ValueError):
                continue

    apply_line_costs = bool(lc.get("available") and line_costs_ht)
    apply_logistics = bool(lg.get("available") and lg.get("proposed_mad") is not None)
    apply_margin = bool(mg.get("available") and mg.get("proposed_pct") is not None)
    apply_study = isinstance(study, dict) and bool(study.get("verdict"))
    apply_checklist = len(checklist_items) > 0
    apply_sourcing = len(sourcing_items) > 0

    return {
        "apply_line_costs": apply_line_costs,
        "line_costs_ht": line_costs_ht,
        "apply_logistics": apply_logistics,
        "logistics_cost_mad": float(lg["proposed_mad"]) if apply_logistics else None,
        "apply_margin": apply_margin,
        "target_margin_pct": float(mg["proposed_pct"]) if apply_margin else None,
        "tva_rate": float(tva_rate),
        "apply_study": apply_study,
        "study": study if apply_study else None,
        "apply_checklist": apply_checklist,
        "checklist_items": checklist_items if apply_checklist else [],
        "apply_sourcing": apply_sourcing,
        "sourcing_items": sourcing_items if apply_sourcing else [],
    }


def submit_one(
    client: BergagBatchClient,
    portal_id: int,
    *,
    response_file: Path,
    decision: Optional[str] = None,
    stage_only: bool = False,
    tva_rate: float = 20.0,
    work_dir: Path = DEFAULT_WORK_DIR / DEFAULT_PROFILE,
) -> Dict[str, Any]:
    """Saves the AI response via POST /ai-brief and auto-applies JSON proposals."""
    if not response_file.exists():
        raise FileNotFoundError(f"Response file not found: {response_file}")
    summary_text = response_file.read_text(encoding="utf-8").strip()
    if not summary_text:
        raise ValueError(f"Response file is empty: {response_file}")

    eff_decision = (decision or infer_brief_decision(summary_text)).upper().strip()
    if eff_decision not in {"", "GO", "STUDY", "NO-GO"}:
        eff_decision = "STUDY"

    brief_resp = client.request(
        "POST",
        f"/api/tenders/{portal_id}/ai-brief",
        json={"decision": eff_decision, "summary": summary_text},
    )
    if brief_resp.status_code >= 400:
        raise RuntimeError(f"POST /api/tenders/{portal_id}/ai-brief failed ({brief_resp.status_code}): {brief_resp.text[:300]}")

    brief_data = brief_resp.json()
    proposals = brief_data.get("proposals") or {}
    if proposals.get("is_prompt_echo"):
        raise ValueError(f"Tender #{portal_id}: submitted text looks like the input prompt template rather than an AI response.")

    apply_payload = build_apply_payload_from_proposals(proposals, tva_rate=tva_rate)
    applied_resp_data: Optional[Dict[str, Any]] = None

    has_any_apply = any(
        [
            apply_payload["apply_line_costs"],
            apply_payload["apply_logistics"],
            apply_payload["apply_margin"],
            apply_payload["apply_study"],
            apply_payload["apply_checklist"],
            apply_payload["apply_sourcing"],
        ]
    )

    if not stage_only and has_any_apply:
        apply_resp = client.request(
            "POST",
            f"/api/tenders/{portal_id}/ai-brief/apply-proposals",
            json=apply_payload,
        )
        if apply_resp.status_code >= 400:
            raise RuntimeError(
                f"POST /api/tenders/{portal_id}/ai-brief/apply-proposals failed ({apply_resp.status_code}): {apply_resp.text[:300]}"
            )
        applied_resp_data = apply_resp.json()

    meta_file = work_dir / "prompts" / f"{portal_id}.meta.json"
    meta_info: Dict[str, Any] = {}
    if meta_file.exists():
        try:
            meta_info = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            meta_info = {}

    results_dir = work_dir / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "portal_id": portal_id,
        "source_type": meta_info.get("source_type") or "",
        "reference": meta_info.get("reference") or "",
        "sector_number": meta_info.get("sector_number"),
        "profile_id": meta_info.get("profile_id") or "",
        "profile_name": meta_info.get("profile_name") or "",
        "decision_saved": eff_decision,
        "stage_only": stage_only,
        "has_proposals": bool(proposals.get("has_proposals")),
        "proposals": proposals,
        "apply_payload": apply_payload,
        "applied_result": applied_resp_data,
        "files_skipped": meta_info.get("files_skipped") or [],
        "ocr_status": (meta_info.get("ocr_status") or {}).get("status"),
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    }
    (results_dir / f"{portal_id}.applied.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return record


def generate_report(work_dir: Path = DEFAULT_WORK_DIR / DEFAULT_PROFILE) -> Dict[str, Any]:
    """Aggregates all *.applied.json records into a Markdown batch review report."""
    results_dir = work_dir / "results"
    records: List[Dict[str, Any]] = []
    if results_dir.exists():
        for path in sorted(results_dir.glob("*.applied.json")):
            try:
                records.append(json.loads(path.read_text(encoding="utf-8")))
            except Exception:
                continue

    queue_meta: Dict[str, Any] = {}
    queue_map: Dict[int, Dict[str, Any]] = {}
    queue_file = work_dir / "queue.json"
    if queue_file.exists():
        try:
            queue_meta = json.loads(queue_file.read_text(encoding="utf-8"))
            for item in (queue_meta.get("skipped") or []) + (queue_meta.get("pending") or []):
                queue_map[int(item["portal_id"])] = item
        except Exception:
            pass

    sector_num = queue_meta.get("sector_number") or (records[0].get("sector_number") if records else None)
    profile_id = queue_meta.get("profile_id") or (records[0].get("profile_id") if records else "")
    profile_name = queue_meta.get("profile_name") or (records[0].get("profile_name") if records else "")
    sector_label = f"#{sector_num} {profile_name} (`{profile_id}`)" if profile_id else "N/A"

    lines = [
        "# Bergag Batch Analyst — Rapport de Révision",
        f"- Secteur : {sector_label}",
        f"- Généré le : {datetime.now(timezone.utc).isoformat()}",
        f"- Dossiers traités : {len(records)}",
        "",
        "| ID | Type | Référence | Score | Verdict | Score IA | Devis Cible TTC | Sections Appliquées | Alertes |",
        "|---:|---|---|---:|---|---:|---:|---|---|",
    ]

    for rec in records:
        pid = int(rec["portal_id"])
        qitem = queue_map.get(pid, {})
        src = (rec.get("source_type") or qitem.get("source_type") or "").upper()
        ref = rec.get("reference") or qitem.get("reference") or "—"
        feed_score = qitem.get("match_score", "—")
        study = (rec.get("proposals") or {}).get("study") or {}
        verdict = study.get("verdict") or rec.get("decision_saved") or "—"
        opp_score = study.get("opportunity_score", "—")
        applied_res = rec.get("applied_result") or {}
        pricing = applied_res.get("updated_pricing") or {}
        bid_ttc = pricing.get("recommended_bid_ttc")
        bid_ttc_str = f"{float(bid_ttc):,.0f} DH" if bid_ttc is not None else "—"
        applied_sections = ", ".join(applied_res.get("applied_sections") or []) or (
            "staged_only" if rec.get("stage_only") else "aucune"
        )
        alerts: List[str] = []
        if rec.get("files_skipped"):
            alerts.append(f"PDF non lu ({len(rec['files_skipped'])})")
        if rec.get("ocr_status") == "needs_ocr_unavailable":
            alerts.append("OCR requis")
        lines.append(
            f"| #{pid} | {src} | {ref} | {feed_score}% | {verdict} | {opp_score}% | {bid_ttc_str} | {applied_sections} | {', '.join(alerts) or 'OK'} |"
        )

    report_md = "\n".join(lines) + "\n"
    work_dir.mkdir(parents=True, exist_ok=True)
    report_path = work_dir / "batch_summary.md"
    report_path.write_text(report_md, encoding="utf-8")
    return {
        "processed_count": len(records),
        "sector_number": sector_num,
        "profile_id": profile_id,
        "profile_name": profile_name,
        "report_path": str(report_path),
        "markdown": report_md,
    }


def find_agy_cli() -> str:
    """Finds the Antigravity CLI (`agy`) binary if installed on Windows/Unix."""
    found = shutil.which("agy")
    if found:
        return found
    for candidate in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe",
        Path.home() / ".local" / "bin" / "agy.exe",
        Path.home() / ".local" / "bin" / "agy.cmd",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "agy" / "agy.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "antigravity-cli" / "agy.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return ""


def resolve_llm_config(
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    dotenv_path: Path = Path(".env"),
) -> Dict[str, str]:
    """Resolves LLM provider credentials (agy CLI / Gemini / OpenAI / OpenAI-compatible) from env or .env."""
    dotenv = load_dotenv_file(dotenv_path)

    def _pick(*names: str, explicit: Optional[str] = None) -> str:
        if explicit:
            return explicit.strip()
        for n in names:
            v = os.environ.get(n)
            if v and v.strip():
                return v.strip()
        for n in names:
            v = dotenv.get(n)
            if v and v.strip():
                return v.strip()
        return ""

    agy_bin = find_agy_cli()
    gemini_key = _pick("GEMINI_API_KEY")
    openai_key = _pick("OPENAI_API_KEY")
    openai_base = (_pick("OPENAI_BASE_URL", "BERGAG_LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    chosen_provider = (_pick("BERGAG_LLM_PROVIDER", explicit=provider) or "").lower()

    if not chosen_provider:
        if agy_bin:
            chosen_provider = "agy"
        elif gemini_key and "your_" not in gemini_key:
            chosen_provider = "gemini"
        elif openai_key and "your_" not in openai_key:
            chosen_provider = "openai"

    default_model = "agy" if chosen_provider == "agy" else ("gemini-2.5-flash" if chosen_provider == "gemini" else "gpt-4o-mini")
    chosen_model = _pick("BERGAG_LLM_MODEL", "BERGAG_GEMINI_MODEL", "BERGAG_OPENAI_MODEL", explicit=model) or default_model

    return {
        "provider": chosen_provider,
        "model": chosen_model,
        "agy_bin": agy_bin,
        "gemini_api_key": gemini_key,
        "openai_api_key": openai_key,
        "openai_base_url": openai_base,
    }


def generate_analysis_text(
    prompt_text: str,
    *,
    llm_config: Dict[str, str],
    meta: Optional[Dict[str, Any]] = None,
    transport: Optional[httpx.BaseTransport] = None,
    timeout: float = 120.0,
) -> str:
    """Executes the Analyse CTA prompt via Antigravity CLI (`agy -p`), Gemini, or OpenAI-compatible REST API."""
    provider = (llm_config.get("provider") or "").lower()
    model = llm_config.get("model") or "gemini-2.5-flash"

    extra_notes: List[str] = []
    if meta:
        if meta.get("files_skipped"):
            extra_notes.append(
                f"ATTENTION: Pièces non extraites (scannées): {', '.join(meta['files_skipped'])}. "
                "Signale-le explicitement dans les Sections 1 et 5 et ajuste l'indice de confiance."
            )
        if (meta.get("ocr_status") or {}).get("status") == "needs_ocr_unavailable":
            extra_notes.append(
                "ATTENTION: OCR indisponible sur au moins un PDF scanné. Mentionne cette réserve explicitement."
            )
    full_prompt = prompt_text if not extra_notes else (prompt_text + "\n\n" + "\n".join(extra_notes))

    if provider == "agy":
        agy_bin = llm_config.get("agy_bin") or find_agy_cli()
        if not agy_bin:
            raise RuntimeError(
                "Antigravity CLI (`agy`) not found. Install via PowerShell: "
                "irm https://antigravity.google/cli/install.ps1 | iex"
            )
        prompt_file = (meta or {}).get("prompt_file")
        if prompt_file and len(full_prompt) > 12000:
            cli_prompt = (
                f"Read the complete procurement prompt file at `{prompt_file}` and output ONLY the "
                "requested 6-section Markdown analysis ending with the valid Section 6 ```json ... ``` block."
            )
            if extra_notes:
                cli_prompt += "\n" + "\n".join(extra_notes)
        else:
            cli_prompt = full_prompt
        proc = subprocess.run(
            [agy_bin, "--dangerously-skip-permissions", "-p", cli_prompt, "--output-format", "text"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=int(timeout),
        )
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "").strip()[:300]
            raise RuntimeError(f"agy CLI failed ({proc.returncode}): {err_msg}")
        text = (proc.stdout or "").strip()
        if not text:
            raise RuntimeError("agy CLI returned an empty response.")
        return text

    with httpx.Client(timeout=timeout, transport=transport) as llm_http:
        if provider == "gemini":
            api_key = llm_config.get("gemini_api_key") or ""
            if not api_key or "your_" in api_key:
                raise RuntimeError("Missing valid GEMINI_API_KEY in .env or environment.")
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            resp = llm_http.post(
                url,
                params={"key": api_key},
                json={
                    "contents": [{"role": "user", "parts": [{"text": full_prompt}]}],
                    "generationConfig": {"temperature": 0.2},
                },
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Gemini API error ({resp.status_code}): {resp.text[:300]}")
            data = resp.json()
            candidates = data.get("candidates") or []
            parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
            text = "".join(str(p.get("text") or "") for p in parts).strip()
            if not text:
                raise RuntimeError("Gemini API returned an empty response.")
            return text

        if provider == "openai":
            api_key = llm_config.get("openai_api_key") or ""
            base_url = (llm_config.get("openai_base_url") or "https://api.openai.com/v1").rstrip("/")
            if not api_key or "your_" in api_key:
                raise RuntimeError("Missing valid OPENAI_API_KEY in .env or environment.")
            resp = llm_http.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": full_prompt}],
                    "temperature": 0.2,
                },
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"OpenAI API error ({resp.status_code}): {resp.text[:300]}")
            data = resp.json()
            choices = data.get("choices") or []
            text = str(((choices[0].get("message") or {}).get("content") or "") if choices else "").strip()
            if not text:
                raise RuntimeError("OpenAI API returned an empty response.")
            return text

    raise RuntimeError(
        "No valid LLM provider configured for unattended `run`. Set a valid GEMINI_API_KEY or "
        "OPENAI_API_KEY in .env (or use Antigravity in the editor via `fetch-queue`/`prepare-one`/`submit-one`)."
    )


def run_batch(
    client: BergagBatchClient,
    *,
    sector: str | int = DEFAULT_SECTOR,
    min_score: float = DEFAULT_MIN_SCORE,
    inclusive: bool = False,
    source_type: str = "all",
    limit: int = 50,
    force: bool = False,
    stage_only: bool = False,
    target_margin_pct: float = 25.0,
    tjm_mad: float = 1500.0,
    tva_rate: float = 20.0,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    work_dir: Optional[Path] = None,
    llm_transport: Optional[httpx.BaseTransport] = None,
    ocr_poll_attempts: int = 20,
    ocr_poll_interval: float = 1.5,
) -> Dict[str, Any]:
    """Full end-to-end automated batch: fetch queue -> prepare prompts -> LLM -> submit & apply -> report."""
    sec = resolve_sector(client, sector)
    eff_work_dir = work_dir or sector_work_dir(client.work_dir, sec["id"], explicit_work_dir=False)
    llm_cfg = resolve_llm_config(provider=provider, model=model)

    print(
        f"[Bergag Batch] Secteur #{sec['number']}: {sec['icon']} {sec['profile_name']} ({sec['id']})",
        flush=True,
    )
    queue = fetch_queue(
        client,
        sector=sector,
        min_score=min_score,
        inclusive=inclusive,
        source_type=source_type,
        limit=limit,
        force=force,
        work_dir=eff_work_dir,
        resolved_sector=sec,
    )
    pending = queue.get("pending") or []
    print(
        f"[Bergag Batch] Offres > {min_score:g}% : {queue['total_matching_candidates']} trouvees, "
        f"{queue['skipped_count']} deja traitees, {len(pending)} a analyser.",
        flush=True,
    )

    processed: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    responses_dir = eff_work_dir / "responses"
    responses_dir.mkdir(parents=True, exist_ok=True)

    for idx, item in enumerate(pending, start=1):
        pid = int(item["portal_id"])
        src = str(item.get("source_type") or "bdc")
        ref = item.get("reference") or ""
        print(f"  [{idx}/{len(pending)}] Preparation #{pid} ({src.upper()} {ref})...", flush=True)
        try:
            meta = prepare_one(
                client,
                pid,
                sector=sector,
                source_type_hint=src,
                target_margin_pct=target_margin_pct,
                tjm_mad=tjm_mad,
                ocr_poll_attempts=ocr_poll_attempts,
                ocr_poll_interval=ocr_poll_interval,
                work_dir=eff_work_dir,
                resolved_sector=sec,
            )
            prompt_text = Path(meta["prompt_file"]).read_text(encoding="utf-8")
            print(
                f"  [{idx}/{len(pending)}] Analyse IA ({llm_cfg.get('provider') or 'none'}/{llm_cfg.get('model')})...",
                flush=True,
            )
            ai_text = generate_analysis_text(
                prompt_text,
                llm_config=llm_cfg,
                meta=meta,
                transport=llm_transport,
            )
            resp_path = responses_dir / f"{pid}.md"
            resp_path.write_text(ai_text, encoding="utf-8")

            rec = submit_one(
                client,
                pid,
                response_file=resp_path,
                stage_only=stage_only,
                tva_rate=tva_rate,
                work_dir=eff_work_dir,
            )
            applied = (rec.get("applied_result") or {}).get("applied_sections") or []
            print(
                f"  [{idx}/{len(pending)}] OK #{pid} -> {rec['decision_saved']} (sections: {', '.join(applied) or 'staged'})",
                flush=True,
            )
            processed.append(rec)
        except Exception as exc:
            print(f"  [{idx}/{len(pending)}] ERREUR #{pid}: {exc}", flush=True)
            errors.append({"portal_id": pid, "reference": ref, "error": str(exc)})

    report = generate_report(work_dir=eff_work_dir)
    return {
        "sector": sec,
        "work_dir": str(eff_work_dir),
        "pending_count": len(pending),
        "processed_count": len(processed),
        "error_count": len(errors),
        "errors": errors,
        "report": report,
    }


def _count_sector_progress(sec_dir: Path) -> Dict[str, Any]:
    queue_file = sec_dir / "queue.json"
    qdata: Dict[str, Any] = {}
    if queue_file.exists():
        try:
            qdata = json.loads(queue_file.read_text(encoding="utf-8"))
        except Exception:
            qdata = {}
    prompts_dir = sec_dir / "prompts"
    responses_dir = sec_dir / "responses"
    results_dir = sec_dir / "results"
    prompts_cnt = len(list(prompts_dir.glob("*.md"))) if prompts_dir.exists() else 0
    responses_cnt = len(list(responses_dir.glob("*.md"))) if responses_dir.exists() else 0
    applied_cnt = len(list(results_dir.glob("*.applied.json"))) if results_dir.exists() else 0
    return {
        "profile_id": qdata.get("profile_id") or sec_dir.name,
        "sector_number": qdata.get("sector_number"),
        "profile_name": qdata.get("profile_name") or sec_dir.name,
        "pending_count": int(qdata.get("pending_count") or 0),
        "total_matching": int(qdata.get("total_matching_candidates") or 0),
        "prompts": prompts_cnt,
        "responses": responses_cnt,
        "applied": applied_cnt,
        "generated_at": qdata.get("generated_at"),
        "has_summary": (sec_dir / "batch_summary.md").exists(),
    }


def _fetch_agy_conversations(agy_bin: str) -> List[Dict[str, str]]:
    if not agy_bin:
        return []
    try:
        proc = subprocess.run(
            [agy_bin, "conversations", "list"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if proc.returncode != 0:
            return []
        rows: List[Dict[str, str]] = []
        for ln in (proc.stdout or "").splitlines():
            m = re.match(
                r"^([0-9a-f-]{36})\s+(\S+\s+[KMG]?B)\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(\S+)\s+(.*)$",
                ln.strip(),
            )
            if m:
                rows.append(
                    {
                        "id": m.group(1),
                        "size": m.group(2),
                        "modified": m.group(3),
                        "status": m.group(4),
                        "title": m.group(5),
                    }
                )
        return rows
    except Exception:
        return []


def collect_batch_status(base_work_dir: Path = DEFAULT_WORK_DIR) -> Dict[str, Any]:
    """Collects live progress across all sectors in data/batch_analyst and active agy runs."""
    sectors_progress: List[Dict[str, Any]] = []
    if base_work_dir.exists():
        for child in sorted(base_work_dir.iterdir()):
            if child.is_dir() and not child.name.startswith("."):
                if (child / "queue.json").exists() or (child / "results").exists():
                    sectors_progress.append(_count_sector_progress(child))

    live_status: Dict[str, Any] = {}
    live_file = base_work_dir / "live_status.json"
    if live_file.exists():
        try:
            live_status = json.loads(live_file.read_text(encoding="utf-8"))
        except Exception:
            live_status = {}

    agy_bin = find_agy_cli()
    convs = _fetch_agy_conversations(agy_bin)
    batch_convs = [
        c for c in convs
        if "bergag" in c["title"].lower() or c["status"].lower() == "active"
    ]
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "sectors": sectors_progress,
        "live_status": live_status,
        "agy_conversations": batch_convs[:20],
    }


def run_agy_streaming(
    *,
    sector: str | int = DEFAULT_SECTOR,
    base_work_dir: Path = DEFAULT_WORK_DIR,
    extra_prompt: str = "",
) -> int:
    """Runs `agy -p ... --output-format stream-json` with real-time console & file progress."""
    agy_bin = find_agy_cli()
    if not agy_bin:
        raise RuntimeError(
            "Antigravity CLI (`agy`) not found. Install via PowerShell: "
            "irm https://antigravity.google/cli/install.ps1 | iex"
        )

    prompt = f"run the Bergag batch analyst for sector {sector}"
    force_flag = "--force" in (extra_prompt or "").lower()
    if extra_prompt.strip():
        prompt = f"{prompt} ({extra_prompt.strip()})"

    # Pre-check pending queue before spinning up an agy CLI agent session
    if not force_flag:
        try:
            cfg = resolve_config()
            if cfg.get("token") or (cfg.get("username") and cfg.get("password")):
                pre_client = BergagBatchClient(
                    cfg["base_url"],
                    username=cfg["username"],
                    password=cfg["password"],
                    token=cfg["token"],
                    work_dir=base_work_dir,
                )
                try:
                    sec = resolve_sector(pre_client, sector)
                    wdir = sector_work_dir(base_work_dir, sec["id"], explicit_work_dir=False)
                    q = fetch_queue(
                        pre_client,
                        sector=sector,
                        min_score=DEFAULT_MIN_SCORE,
                        source_type="all",
                        limit=50,
                        force=False,
                        work_dir=wdir,
                        resolved_sector=sec,
                    )
                    if q.get("pending_count", 0) == 0:
                        print(
                            f"[Bergag Batch] Aucune offre en attente (> 50%) pour le secteur #{sec['number']} "
                            f"({sec['profile_name']}) : {q.get('skipped_count', 0)} deja traitee(s). Arret sans lancer agy.",
                            flush=True,
                        )
                        return 0
                    print(
                        f"[Bergag Batch] File prete pour secteur #{sec['number']} ({sec['profile_name']}) : "
                        f"{q['pending_count']} a analyser, {q.get('skipped_count', 0)} deja traitee(s).",
                        flush=True,
                    )
                finally:
                    pre_client.close()
        except Exception as exc:
            print(f"[Bergag Batch] Pre-check file ignore ({exc}), lancement agy...", flush=True)

    base_work_dir.mkdir(parents=True, exist_ok=True)
    log_path = base_work_dir / "last_run.log"
    live_path = base_work_dir / "live_status.json"

    def _write_live(payload: Dict[str, Any]) -> None:
        live_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    cmd = [agy_bin, "--dangerously-skip-permissions", "-p", prompt, "--output-format", "stream-json"]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    conv_id = ""
    last_step_printed = -1
    in_text_stream = False
    final_code = 0

    with log_path.open("w", encoding="utf-8") as log_f:
        def _emit(msg: str, *, end: str = "\n") -> None:
            print(msg, end=end, flush=True)
            log_f.write(msg + end)
            log_f.flush()

        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except Exception:
                _emit(line)
                continue

            etype = evt.get("event")
            if etype == "init":
                conv_id = str(evt.get("conversation_id") or "")
                _emit(f"[agy] Conversation ID : {conv_id}")
                _emit(f"[agy] Reprise CLI     : agy -r {conv_id}")
                _emit(f"[agy] Log en direct   : {log_path}")
                _write_live(
                    {
                        "status": "running",
                        "sector": str(sector),
                        "conversation_id": conv_id,
                        "started_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
            elif etype == "step_update":
                su = evt.get("step_update") or {}
                s_idx = su.get("step_index")
                s_type = str(su.get("step_type") or "")
                state = str(su.get("state") or "")
                delta = str(su.get("text_delta") or "")
                if s_type == "agent_response" and delta:
                    if not in_text_stream:
                        _emit("", end="")
                        in_text_stream = True
                    _emit(delta, end="")
                elif state == "ACTIVE" and s_idx != last_step_printed and s_type != "user_input":
                    if in_text_stream:
                        _emit("")
                        in_text_stream = False
                    last_step_printed = s_idx
                    _emit(f"[step {s_idx}] {s_type} ...")
                elif state == "DONE" and s_type not in {"user_input", "agent_response"}:
                    if in_text_stream:
                        _emit("")
                        in_text_stream = False
                    # Print live sector disk progress when tool steps finish
                    prog_parts = []
                    for child in sorted(base_work_dir.iterdir()):
                        if child.is_dir() and (child / "queue.json").exists():
                            sp = _count_sector_progress(child)
                            if str(sp.get("sector_number")) == str(sector) or sp.get("profile_id") == str(sector):
                                prog_parts.append(
                                    f"prompts={sp['prompts']} responses={sp['responses']} applied={sp['applied']}/{sp['pending_count']}"
                                )
                    prog_suffix = f" | {' '.join(prog_parts)}" if prog_parts else ""
                    _emit(f"[step {s_idx}] {s_type} termine{prog_suffix}")
            elif etype == "result":
                if in_text_stream:
                    _emit("")
                    in_text_stream = False
                res_obj = evt.get("result") or {}
                status = str(res_obj.get("status") or "UNKNOWN")
                dur = res_obj.get("duration_seconds")
                dur_str = f" en {dur:.1f}s" if isinstance(dur, (int, float)) else ""
                _emit(f"[agy] Termine ({status}{dur_str}) — conversation://{conv_id}")
                _write_live(
                    {
                        "status": status.lower(),
                        "sector": str(sector),
                        "conversation_id": conv_id,
                        "duration_seconds": dur,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                )

        final_code = proc.wait()
    return int(final_code)


def _add_sector_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--sector",
        "--profile",
        dest="sector",
        default=DEFAULT_SECTOR,
        help="Sector number (1..N from list-sectors) or profile slug (default: 1 = special_ai_hybrid)",
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bergag Batch Analyst CLI")
    parser.add_argument("--base-url", default=None, help=f"Bergag URL (default: {DEFAULT_BASE_URL})")
    parser.add_argument("--username", default=None, help="Bergag login email or username")
    parser.add_argument("--password", default=None, help="Bergag password")
    parser.add_argument("--token", default=None, help="Existing Bergag Bearer token")
    parser.add_argument(
        "--work-dir",
        default=None,
        help=f"Override working directory (default: {DEFAULT_WORK_DIR}/<profile_id>)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_sec = sub.add_parser("list-sectors", help="List Bergag sectors numbered 1..N")
    p_sec.add_argument("--json", action="store_true", dest="as_json", help="Output raw JSON")

    p_run = sub.add_parser("run", help="Run full unattended batch (fetch -> prepare -> LLM -> submit & apply -> report)")
    _add_sector_arg(p_run)
    p_run.add_argument("--min-score", type=float, default=DEFAULT_MIN_SCORE)
    p_run.add_argument("--inclusive", action="store_true", help="Include score == min_score (>= instead of >)")
    p_run.add_argument("--source-type", default="all", choices=["all", "bdc", "ao"])
    p_run.add_argument("--limit", type=int, default=50)
    p_run.add_argument("--force", action="store_true", help="Re-analyze tenders that already have a brief or applied study")
    p_run.add_argument("--stage-only", action="store_true", help="Only save /ai-brief without calling /apply-proposals")
    p_run.add_argument("--provider", default=None, choices=["agy", "gemini", "openai"], help="LLM provider override")
    p_run.add_argument("--model", default=None, help="LLM model override (e.g. gemini-2.5-flash, gpt-4o-mini)")
    p_run.add_argument("--target-margin-pct", type=float, default=25.0)
    p_run.add_argument("--tjm-mad", type=float, default=1500.0)
    p_run.add_argument("--tva-rate", type=float, default=20.0)

    p_fetch = sub.add_parser("fetch-queue", help="Fetch open Avis & AO > 50%% for selected sector")
    _add_sector_arg(p_fetch)
    p_fetch.add_argument("--min-score", type=float, default=DEFAULT_MIN_SCORE)
    p_fetch.add_argument("--inclusive", action="store_true", help="Include score == min_score (>= instead of >)")
    p_fetch.add_argument("--source-type", default="all", choices=["all", "bdc", "ao"])
    p_fetch.add_argument("--limit", type=int, default=50)
    p_fetch.add_argument("--force", action="store_true", help="Include tenders that already have a brief or applied study")

    p_prep = sub.add_parser("prepare-one", help="Run attachment/OCR prep & generate AI prompt for one tender")
    p_prep.add_argument("portal_id", type=int)
    _add_sector_arg(p_prep)
    p_prep.add_argument("--source-type", default="")
    p_prep.add_argument("--max-chars", type=int, default=None)
    p_prep.add_argument("--no-radar", action="store_true")
    p_prep.add_argument("--target-margin-pct", type=float, default=25.0)
    p_prep.add_argument("--tjm-mad", type=float, default=1500.0)
    p_prep.add_argument("--force", action="store_true", help="Regenerate prompt even if already analyzed")
    p_prep.add_argument("--print-prompt", action="store_true")

    p_sub = sub.add_parser("submit-one", help="Save AI response via POST /ai-brief and apply JSON proposals")
    p_sub.add_argument("portal_id", type=int)
    _add_sector_arg(p_sub)
    p_sub.add_argument("--response-file", required=True, type=Path)
    p_sub.add_argument("--decision", default=None, choices=["GO", "STUDY", "NO-GO"])
    p_sub.add_argument("--stage-only", action="store_true", help="Only save /ai-brief without calling /apply-proposals")
    p_sub.add_argument("--tva-rate", type=float, default=20.0)

    p_rep = sub.add_parser("report", help="Generate Markdown summary of processed tenders")
    _add_sector_arg(p_rep)

    p_agy = sub.add_parser("agy-run", help="Run via agy CLI with live streaming progress in console & log")
    _add_sector_arg(p_agy)
    p_agy.add_argument("--extra", default="", help="Extra prompt instructions (e.g. --force)")

    p_stat = sub.add_parser("status", help="Show live progress of local/external batch runs")
    p_stat.add_argument("--json", action="store_true", dest="as_json")
    return parser


def _ensure_utf8_stdio() -> None:
    """Forces UTF-8 output on Windows cmd.exe (even when stdout/stderr is redirected to a file)."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: Optional[List[str]] = None) -> int:
    _ensure_utf8_stdio()
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    explicit_work_dir = args.work_dir is not None
    base_work_dir = Path(args.work_dir) if explicit_work_dir else DEFAULT_WORK_DIR

    if args.command == "status":
        st = collect_batch_status(base_work_dir=base_work_dir)
        if args.as_json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            print("# Bergag Batch Analyst — Suivi en Direct")
            for sp in st["sectors"]:
                sec_lbl = f"#{sp['sector_number']} " if sp.get("sector_number") else ""
                print(
                    f"- {sec_lbl}{sp['profile_name']} (`{sp['profile_id']}`): "
                    f"{sp['applied']}/{sp['pending_count']} appliques "
                    f"(prompts={sp['prompts']}, responses={sp['responses']}, total>50%={sp['total_matching']})"
                )
            if st["agy_conversations"]:
                print("\nConversations agy CLI recentes / actives :")
                for c in st["agy_conversations"]:
                    print(f"- [{c['status']}] {c['id']} | {c['modified']} | {c['title']}")
        return 0

    if args.command == "agy-run":
        return run_agy_streaming(
            sector=args.sector,
            base_work_dir=base_work_dir,
            extra_prompt=args.extra,
        )

    # Report can work purely from local disk if sector is already a slug, or resolve numbers via API
    if args.command == "report":
        raw_sec = str(args.sector or DEFAULT_SECTOR).strip()
        if explicit_work_dir:
            wdir = base_work_dir
        elif not raw_sec.isdigit():
            wdir = sector_work_dir(base_work_dir, raw_sec, explicit_work_dir=False)
        else:
            cfg = resolve_config(
                base_url=args.base_url,
                username=args.username,
                password=args.password,
                token=args.token,
            )
            client = BergagBatchClient(
                cfg["base_url"],
                username=cfg["username"],
                password=cfg["password"],
                token=cfg["token"],
                work_dir=base_work_dir,
            )
            try:
                sec = resolve_sector(client, raw_sec)
            finally:
                client.close()
            wdir = sector_work_dir(base_work_dir, sec["id"], explicit_work_dir=False)
        res = generate_report(work_dir=wdir)
        print(res["markdown"])
        return 0

    cfg = resolve_config(
        base_url=args.base_url,
        username=args.username,
        password=args.password,
        token=args.token,
    )
    client = BergagBatchClient(
        cfg["base_url"],
        username=cfg["username"],
        password=cfg["password"],
        token=cfg["token"],
        work_dir=base_work_dir,
    )
    try:
        if args.command == "list-sectors":
            sectors = list_sectors(client)
            if args.as_json:
                print(json.dumps(sectors, ensure_ascii=False, indent=2))
            else:
                for s in sectors:
                    print(f"{s['number']:>2}. {s['icon']} {s['profile_name']}  [{s['id']}]")
            return 0

        sec = resolve_sector(client, args.sector)
        wdir = sector_work_dir(base_work_dir, sec["id"], explicit_work_dir=explicit_work_dir)

        if args.command == "run":
            res = run_batch(
                client,
                sector=args.sector,
                min_score=args.min_score,
                inclusive=args.inclusive,
                source_type=args.source_type,
                limit=args.limit,
                force=args.force,
                stage_only=args.stage_only,
                target_margin_pct=args.target_margin_pct,
                tjm_mad=args.tjm_mad,
                tva_rate=args.tva_rate,
                provider=args.provider,
                model=args.model,
                work_dir=wdir,
            )
            print("")
            print(res["report"]["markdown"])
            if res["error_count"] > 0:
                print(f"[Bergag Batch] {res['error_count']} erreur(s) sur la file:")
                for err in res["errors"]:
                    print(f"  - #{err['portal_id']}: {err['error']}")
                return 1
            return 0

        if args.command == "fetch-queue":
            res = fetch_queue(
                client,
                sector=args.sector,
                min_score=args.min_score,
                inclusive=args.inclusive,
                source_type=args.source_type,
                limit=args.limit,
                force=args.force,
                work_dir=wdir,
                resolved_sector=sec,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "prepare-one":
            meta = prepare_one(
                client,
                args.portal_id,
                sector=args.sector,
                source_type_hint=args.source_type,
                max_chars=args.max_chars,
                include_radar=not args.no_radar,
                target_margin_pct=args.target_margin_pct,
                tjm_mad=args.tjm_mad,
                force=args.force,
                work_dir=wdir,
                resolved_sector=sec,
            )
            if meta.get("skipped"):
                print(json.dumps(meta, ensure_ascii=False, indent=2))
            elif args.print_prompt:
                print(Path(meta["prompt_file"]).read_text(encoding="utf-8"))
            else:
                print(json.dumps(meta, ensure_ascii=False, indent=2))
            return 0

        if args.command == "submit-one":
            rec = submit_one(
                client,
                args.portal_id,
                response_file=args.response_file,
                decision=args.decision,
                stage_only=args.stage_only,
                tva_rate=args.tva_rate,
                work_dir=wdir,
            )
            compact = {
                "portal_id": rec["portal_id"],
                "sector_number": sec["number"],
                "profile_id": sec["id"],
                "decision_saved": rec["decision_saved"],
                "has_proposals": rec["has_proposals"],
                "applied_sections": (rec.get("applied_result") or {}).get("applied_sections") or [],
                "updated_pricing": (rec.get("applied_result") or {}).get("updated_pricing"),
                "updated_study": (rec.get("applied_result") or {}).get("updated_study"),
                "files_skipped": rec.get("files_skipped") or [],
                "ocr_status": rec.get("ocr_status"),
            }
            print(json.dumps(compact, ensure_ascii=False, indent=2))
            return 0
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
