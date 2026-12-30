"""Server-owned, resumable AO/BDC analysis run engine (Phase 2).

Stores run state, monotonic `run_seq`, 5s heartbeat, 60s lease, real progress stages,
early cited findings, and per-stage checkpoints inside existing `ai_analysis_runs` (RLS-protected).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import socket
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import select, text
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_S = 5.0
LEASE_DURATION_S = 60
STALE_HEARTBEAT_S = 60

ACTIVE_STATUSES = ("queued", "running")
TERMINAL_STATUSES = ("ok", "incomplete", "error", "cancelled", "stopped")
RESUMABLE_STATUSES = ("stopped", "error")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _parse_iso(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def compute_file_hashes_for_zip(zip_path: Path) -> Dict[str, str]:
    """Return canonical sorted `{member_name: sha256_hex}` for a tender archive."""
    if not zip_path.exists() or zip_path.stat().st_size == 0:
        return {}
    hashes: Dict[str, str] = {}
    if zipfile.is_zipfile(zip_path):
        try:
            with zipfile.ZipFile(zip_path) as z:
                for info in sorted(z.infolist(), key=lambda x: x.filename.lower()):
                    if info.is_dir() or info.filename.startswith("__MACOSX/") or "/." in info.filename:
                        continue
                    data = z.read(info.filename)
                    hashes[info.filename] = hashlib.sha256(data).hexdigest()
            return hashes
        except Exception:
            pass
    try:
        hashes[zip_path.name] = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    except Exception:
        pass
    return hashes


def compute_run_dedup_hash(
    *,
    tenant_id: Any,
    portal_id: int,
    file_hashes: Dict[str, str],
    engine_version: str = "v3",
    profile_name: Optional[str] = None,
) -> str:
    """Stable SHA-256 key for `(tenant_id, portal_id, file_hashes, engine_version, profile_name)`."""
    canonical = "|".join([
        str(tenant_id),
        str(int(portal_id)),
        engine_version,
        str(profile_name or ""),
        ",".join(f"{k}:{v}" for k, v in sorted((file_hashes or {}).items())),
    ])
    return hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()


def build_initial_stages(*, total_pages: int = 0) -> List[Dict[str, Any]]:
    """Build the 3 canonical user-facing stages matching Phase 3 cards."""
    pg = max(0, int(total_pages or 0))
    # Measured Phase 0 priors (~0.6s/page Gemini parallel + median LLM stage times)
    elig_s = max(12, int(round(pg * 0.35 + 8))) if pg else 20
    prix_s = max(15, int(round(pg * 0.45 + 12))) if pg else 30
    dossier_s = max(10, int(round(pg * 0.15 + 10))) if pg else 15
    return [
        {"id": "eligibilite", "state": "pending", "expected_s": elig_s},
        {"id": "prix", "state": "pending", "expected_s": prix_s},
        {"id": "dossier", "state": "pending", "expected_s": dossier_s},
    ]


def is_run_stale(run_row: Any, *, now_utc: Optional[datetime] = None) -> bool:
    """Return True if a `running` run missed heartbeats for > 60s or its lease expired."""
    status = str(getattr(run_row, "status", "") or "").lower()
    if status != "running":
        return False
    now = now_utc or _utcnow()
    hb = getattr(run_row, "heartbeat_at", None)
    lease = getattr(run_row, "lease_expires_at", None)
    if hb is not None:
        if hb.tzinfo is None:
            hb = hb.replace(tzinfo=timezone.utc)
        if (now - hb).total_seconds() > STALE_HEARTBEAT_S:
            return True
    if lease is not None:
        if lease.tzinfo is None:
            lease = lease.replace(tzinfo=timezone.utc)
        if now > lease:
            return True
    if hb is None and lease is None:
        upd = getattr(run_row, "updated_at", None) or getattr(run_row, "created_at", None)
        if upd is not None:
            if upd.tzinfo is None:
                upd = upd.replace(tzinfo=timezone.utc)
            if (now - upd).total_seconds() > STALE_HEARTBEAT_S:
                return True
    return False


def compute_eta_s(stages: List[Dict[str, Any]], *, now_utc: Optional[datetime] = None) -> Optional[int]:
    """Compute coarse remaining seconds strictly from stored stage state & server time."""
    if not stages:
        return None
    now = now_utc or _utcnow()
    rem = 0.0
    any_pending_or_running = False
    for st in stages:
        state = str(st.get("state") or "pending").lower()
        exp = float(st.get("expected_s") or 0.0)
        if state == "done":
            continue
        any_pending_or_running = True
        if state == "running":
            units = st.get("units")
            if isinstance(units, dict) and int(units.get("total") or 0) > 0:
                frac = min(1.0, max(0.0, int(units.get("done") or 0) / int(units["total"])))
                rem += max(2.0, exp * (1.0 - frac))
            else:
                started = _parse_iso(st.get("started_at"))
                elapsed = (now - started).total_seconds() if started else 0.0
                rem += max(3.0, exp - elapsed)
        else:
            rem += exp
    return int(round(rem)) if any_pending_or_running else 0


def build_run_snapshot(run_row: Any, *, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    """Build the exact Phase 2/3 snapshot payload from an `AiAnalysisRun` row."""
    now = now_utc or _utcnow()
    raw_status = str(getattr(run_row, "status", "queued") or "queued").lower()
    eff_status = "stopped" if is_run_stale(run_row, now_utc=now) else raw_status
    prog = dict(getattr(run_row, "progress_json", None) or {})
    stages = list(prog.get("stages") or build_initial_stages())
    findings = list(prog.get("findings") or [])
    eta_s = None if eff_status in ("ok", "incomplete", "error", "cancelled", "stopped") else compute_eta_s(stages, now_utc=now)
    return {
        "run_id": str(getattr(run_row, "id", "")),
        "portal_id": int(getattr(run_row, "portal_id", 0) or 0),
        "seq": int(getattr(run_row, "run_seq", 0) or 0),
        "status": eff_status,
        "publication_status": str(getattr(run_row, "publication_status", "DRAFT") or "DRAFT"),
        "verification_status": str(getattr(run_row, "verification_status", "CURRENT") or "CURRENT"),
        "counted": bool(getattr(run_row, "counted", False)),
        "server_now": _iso(now),
        "heartbeat_at": _iso(getattr(run_row, "heartbeat_at", None)),
        "eta_s": eta_s,
        "stages": stages,
        "findings": findings[-12:],
        "error_message": getattr(run_row, "error_message", None),
        "latency_ms": int(getattr(run_row, "latency_ms", 0) or 0),
        "completed_at": _iso(getattr(run_row, "completed_at", None)),
    }


def _short_doc_label(filename: str, doc_type: Optional[str] = None) -> str:
    dt = (doc_type or "").strip().lower()
    if dt in ("rc", "cps", "avis", "bpde"):
        return dt.upper()
    nm = (filename or "").lower()
    if "rc" in nm or "reglement" in nm or "règlement" in nm:
        return "RC"
    if "cps" in nm or "prescription" in nm:
        return "CPS"
    if "avis" in nm:
        return "Avis"
    if "bpde" in nm or "bordereau" in nm:
        return "BPDE"
    return Path(filename or "DCE").stem[:18]


def extract_early_findings(
    dce_bundle: Optional[Dict[str, Any]],
    *,
    tender: Any = None,
) -> List[Dict[str, Any]]:
    """Extract verifiable early facts with `(file, page)` from `--- Page N ---` markers, plus BDC notice facts."""
    findings: List[Dict[str, Any]] = []
    seen: set[str] = set()
    files = list((dce_bundle or {}).get("files_included") or [])
    patterns = [
        ("Caution provisoire", re.compile(r"caution(?:nement)?\s+provisoire[^0-9]{0,40}([\d\s.,]{3,18}\s*(?:dh|dhs|mad))", re.I)),
        ("Estimation", re.compile(r"estimation[^0-9]{0,40}([\d\s.,]{4,20}\s*(?:dh|dhs|mad)(?:\s*ttc)?)", re.I)),
        ("Note technique éliminatoire", re.compile(r"(note\s+technique[^.\n]{0,50}\d{2}\s*/\s*100)", re.I)),
    ]
    for f in files:
        fn = str(f.get("filename") or "")
        lbl_file = _short_doc_label(fn, f.get("doc_type"))
        text_all = str(f.get("text") or "")
        pages = text_all.split("--- Page ")
        if len(pages) <= 1:
            chunks = [(None, text_all)]
        else:
            chunks = []
            for p in pages[1:]:
                if " ---" in p:
                    p_str, body = p.split(" ---", 1)
                    try:
                        p_num: Optional[int] = int(p_str.strip())
                    except ValueError:
                        p_num = None
                    chunks.append((p_num, body))
                else:
                    chunks.append((None, p))
        for p_num, body in chunks:
            for fact_label, rx in patterns:
                if fact_label in seen:
                    continue
                m = rx.search(body)
                if m:
                    val = re.sub(r"\s+", " ", m.group(1)).strip()
                    findings.append({
                        "label": fact_label,
                        "value": val[:80],
                        "file": lbl_file,
                        "page": p_num,
                    })
                    seen.add(fact_label)
    if tender is not None and len(findings) < 2:
        ref = str(getattr(tender, "reference", None) or "").strip()
        loc = str(getattr(tender, "normalized_city", None) or getattr(tender, "execution_location", None) or "").strip()
        line_cnt = len(getattr(tender, "line_items", None) or [])
        if ref and "Référence" not in seen:
            findings.append({"label": "Référence", "value": ref[:80], "file": "Avis", "page": None})
        if line_cnt > 0 and "Lignes BPDE" not in seen:
            findings.append({"label": "Lignes BPDE", "value": f"{line_cnt} ligne(s)", "file": "Avis", "page": None})
        if loc and "Lieu d'exécution" not in seen:
            findings.append({"label": "Lieu d'exécution", "value": loc[:80], "file": "Avis", "page": None})
    return findings


def _set_stage(
    prog: Dict[str, Any],
    stage_id: str,
    *,
    state: Optional[str] = None,
    units: Optional[Dict[str, Any]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = now_utc or _utcnow()
    stages = list(prog.get("stages") or build_initial_stages())
    for st in stages:
        if st.get("id") == stage_id:
            if state is not None:
                st["state"] = state
                if state == "running" and not st.get("started_at"):
                    st["started_at"] = _iso(now)
                if state in ("done", "failed", "incomplete"):
                    st["completed_at"] = _iso(now)
                    if state == "done":
                        st.pop("units", None)
            if units is not None:
                st["units"] = units
            break
    prog["stages"] = stages
    return prog


async def _update_run_state(
    session_factory: Any,
    run_id: uuid.UUID,
    tenant_id: Optional[uuid.UUID],
    *,
    mutate: Callable[[Any], None],
) -> Optional[str]:
    """Commit a small state update and return the current run `status`."""
    from src.models.ai_auto import AiAnalysisRun

    async with session_factory() as s:
        if tenant_id is not None:
            await s.execute(text(f"SET LOCAL app.tenant_id = '{tenant_id}'"))
        await s.execute(text("SET LOCAL app.is_platform_admin = 'true'"))
        row = (await s.execute(select(AiAnalysisRun).where(AiAnalysisRun.id == run_id))).scalar_one_or_none()
        if row is None:
            return None
        mutate(row)
        row.run_seq = int(getattr(row, "run_seq", 0) or 0) + 1
        if getattr(row, "progress_json", None) is not None:
            flag_modified(row, "progress_json")
        if getattr(row, "checkpoint_json", None) is not None:
            flag_modified(row, "checkpoint_json")
        await s.commit()
        return str(row.status or "")


async def _is_cancelled(session_factory: Any, run_id: uuid.UUID) -> bool:
    from src.models.ai_auto import AiAnalysisRun

    async with session_factory() as s:
        await s.execute(text("SET LOCAL app.is_platform_admin = 'true'"))
        st = (await s.execute(select(AiAnalysisRun.status).where(AiAnalysisRun.id == run_id))).scalar_one_or_none()
        return str(st or "").lower() == "cancelled"


async def _heartbeat_loop(
    session_factory: Any,
    run_id: uuid.UUID,
    worker_id: str,
    stop_event: asyncio.Event,
) -> None:
    """Refresh `heartbeat_at` & `lease_expires_at` every 5s until stopped or cancelled."""
    from src.models.ai_auto import AiAnalysisRun

    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=HEARTBEAT_INTERVAL_S)
            break
        except asyncio.TimeoutError:
            pass
        try:
            async with session_factory() as s:
                await s.execute(text("SET LOCAL app.is_platform_admin = 'true'"))
                row = (await s.execute(select(AiAnalysisRun).where(AiAnalysisRun.id == run_id))).scalar_one_or_none()
                if row is None or str(row.status or "").lower() != "running":
                    break
                now = _utcnow()
                row.heartbeat_at = now
                row.lease_expires_at = now + timedelta(seconds=LEASE_DURATION_S)
                row.worker_id = worker_id
                await s.commit()
        except Exception as exc:
            logger.debug("Heartbeat skipped for run %s: %s", run_id, exc)


async def execute_server_ai_run(
    run_id_str: str,
    *,
    tenant_id_str: Optional[str] = None,
    session_factory: Optional[Any] = None,
) -> Dict[str, Any]:
    """Execute or resume a server-owned `AiAnalysisRun` from its last completed checkpoint."""
    from src.api.routes.ai_auto import _load_evidence_overrides
    from src.api.routes.ao_brief import (
        ATTACHMENTS_CACHE_DIR,
        extract_archive_once_async,
        save_ao_brief,
        slice_extracted_result_for_prompt,
    )
    from src.core.tenant_context import use_tenant_context
    from src.database.session import async_session_factory
    from src.engine.ai_quota import get_quota_status, resolve_tenant_ai_auto_policy, sync_redis_quota_counter
    from src.engine.ai_runner import load_ai_runtime_config
    from src.profiles.loader import load_profile
    from src.engine.award_similarity import AwardSimilarityEngine
    from src.engine.v3.gates import evaluate_release_gates
    from src.engine.v3.pipeline import run_v3_analysis_pipeline
    from src.models.ai_auto import AiAnalysisRun
    from src.models.tenant import Tenant
    from src.models.tender import AoDetail, Buyer, Tender

    sf = session_factory or async_session_factory
    run_id = uuid.UUID(str(run_id_str))
    tenant_id = uuid.UUID(str(tenant_id_str)) if tenant_id_str else None
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    t_wall_start = time.monotonic()

    # Claim lease & load run
    async with sf() as s:
        await s.execute(text("SET LOCAL app.is_platform_admin = 'true'"))
        run = (await s.execute(select(AiAnalysisRun).where(AiAnalysisRun.id == run_id))).scalar_one_or_none()
        if run is None:
            return {"status": "missing", "run_id": str(run_id)}
        if str(run.status or "").lower() in ("ok", "cancelled"):
            return build_run_snapshot(run)
        tenant_id = run.tenant_id
        portal_id = int(run.portal_id)
        source_type = str(run.source_type or "ao").lower()
        user_email = str(run.user_email or "system")
        checkpoint: Dict[str, Any] = dict(run.checkpoint_json or {})
        prog: Dict[str, Any] = dict(run.progress_json or {"stages": build_initial_stages(), "findings": []})
        now = _utcnow()
        run.status = "running"
        run.worker_id = worker_id
        run.heartbeat_at = now
        run.lease_expires_at = now + timedelta(seconds=LEASE_DURATION_S)
        run.error_code = None
        run.error_message = None
        run.run_seq = int(run.run_seq or 0) + 1
        flag_modified(run, "progress_json")
        await s.commit()

    stop_hb = asyncio.Event()
    hb_task = asyncio.create_task(_heartbeat_loop(sf, run_id, worker_id, stop_hb))
    try:
        async with sf() as session:
            await session.execute(text("SET LOCAL app.is_platform_admin = 'true'"))
            cfg = await load_ai_runtime_config(session)
            tenant = (await session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
            t = (
                await session.execute(
                    select(Tender).options(selectinload(Tender.buyer), selectinload(Tender.line_items)).where(Tender.portal_id == portal_id)
                )
            ).scalar_one_or_none()
            if t is None:
                raise RuntimeError(f"Consultation #{portal_id} introuvable.")

            ao_detail = (
                (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
                if source_type == "ao"
                else None
            )
            buyer_name = "Administration publique"
            if getattr(t, "buyer", None):
                buyer_name = getattr(t.buyer, "official_name", None) or buyer_name
            elif getattr(t, "buyer_id", None):
                buyer = (await session.execute(select(Buyer).where(Buyer.id == t.buyer_id))).scalar_one_or_none()
                if buyer:
                    buyer_name = getattr(buyer, "official_name", None) or buyer_name

            profile_name = checkpoint.get("profile_name")
            target_margin_pct = float(checkpoint.get("target_margin_pct") or 20.0)
            active_profile = None
            if profile_name and profile_name not in ("all", "*"):
                try:
                    active_profile = load_profile(str(profile_name))
                except FileNotFoundError:
                    active_profile = None

            # --- STAGE 1: eligibilite (Extract ONCE + early cited findings) ---
            zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"
            cfg_in = int(cfg.get("ao_input_chars" if source_type == "ao" else "bdc_input_chars") or (32000 if source_type == "ao" else 12000))
            input_budget = max(32000, cfg_in) if source_type == "ao" else max(4000, cfg_in)

            if await _is_cancelled(sf, run_id):
                return {"status": "cancelled", "run_id": str(run_id)}

            raw_archive_result = None
            extract_meta: Dict[str, Any] = dict(checkpoint.get("extract_meta") or {})
            if not checkpoint.get("eligibilite_done"):
                prog = _set_stage(prog, "eligibilite", state="running")
                await _update_run_state(sf, run_id, tenant_id, mutate=lambda r: setattr(r, "progress_json", dict(prog)))

                if zip_path.exists() and zip_path.stat().st_size > 0:
                    _pdf_model = str(cfg.get("v3_stage1_model") or cfg.get("default_model") or "gemini-3.5-flash-lite")
                    raw_archive_result, extract_meta = await extract_archive_once_async(
                        zip_path,
                        source_type=source_type,
                        use_gemini_pdf=bool(cfg.get("use_gemini_pdf_reader", True)),
                        model=_pdf_model,
                        config=cfg,
                    )
                    dce_bundle = slice_extracted_result_for_prompt(
                        raw_archive_result, zip_name=zip_path.name, max_chars=input_budget, source_type=source_type
                    )
                else:
                    dce_bundle = {"has_zip": False, "files_included": [], "files_skipped": [], "files_manifest": [], "sections": []}

                early = extract_early_findings(dce_bundle, tender=t)
                # Phase 4: Verify public DCE matches the notice before treating text as reusable cross-user
                try:
                    from src.engine.v3.public_dce_cache import verify_public_dce_matches_notice
                    _all_txt = "\n".join(str(f.get("text") or "") for f in (dce_bundle.get("files_included") or []))
                    extract_meta["public_dce_match"] = verify_public_dce_matches_notice(
                        _all_txt,
                        expected_reference=getattr(t, "reference", None) or getattr(t, "clean_reference", None),
                        expected_buyer=buyer_name,
                    )
                except Exception:
                    pass
                prog["findings"] = early
                prog = _set_stage(prog, "eligibilite", state="done")
                checkpoint["eligibilite_done"] = True
                checkpoint["extract_meta"] = extract_meta
                checkpoint["dce_bundle"] = dce_bundle
                await _update_run_state(
                    sf,
                    run_id,
                    tenant_id,
                    mutate=lambda r: (
                        setattr(r, "progress_json", dict(prog)),
                        setattr(r, "checkpoint_json", dict(checkpoint)),
                    ),
                )
            else:
                dce_bundle = checkpoint.get("dce_bundle") or {"has_zip": False, "files_included": [], "files_skipped": [], "files_manifest": [], "sections": []}

            if await _is_cancelled(sf, run_id):
                return {"status": "cancelled", "run_id": str(run_id)}

            # --- STAGE 2: prix (Pipeline + cost_grounding + BPDE lines) ---
            similarity_data: Dict[str, Any] = {}
            try:
                similarity_data = await AwardSimilarityEngine.find_similar_awards(
                    session=session, tender=t, min_similarity=30.0, limit=3
                )
            except Exception:
                similarity_data = {}

            evidence_overrides = await _load_evidence_overrides(session, tenant_id, portal_id)
            if not checkpoint.get("prix_done"):
                prog = _set_stage(prog, "prix", state="running")
                await _update_run_state(sf, run_id, tenant_id, mutate=lambda r: setattr(r, "progress_json", dict(prog)))

                # Load saved manual quotes / Vision BPDE overrides & line plans so resumable runs never wipe them
                from src.models.preparation import TenderPreparation as _TPSrv
                from src.engine.v3.cost_orchestrator import (
                    extract_structured_tables_from_archive,
                    run_unified_cost_orchestration,
                )
                _bpde_overrides_srv: List[Dict[str, Any]] = []
                _existing_lp_srv: Dict[str, Any] = {}
                _pr_srv = None
                try:
                    _pr_srv = (
                        await session.execute(
                            select(_TPSrv).where(_TPSrv.tenant_id == tenant_id, _TPSrv.portal_id == int(portal_id))
                        )
                    ).scalar_one_or_none()
                    if _pr_srv and isinstance(_pr_srv.analysis_meta, dict):
                        _bpde_overrides_srv = [
                            x for x in (_pr_srv.analysis_meta.get("bpde_overrides") or []) if isinstance(x, dict)
                        ]
                        _existing_lp_srv = dict(_pr_srv.analysis_meta.get("bpde_line_plans") or {})
                except Exception:
                    _bpde_overrides_srv = []
                    _existing_lp_srv = {}

                _srv_tables = extract_structured_tables_from_archive(raw_archive_result, dce_bundle)
                hub_matrix_srv = None
                try:
                    from src.engine.compliance.tender_matcher import match_tender_against_hub
                    _caution_srv = (
                        float(ao_detail.caution_provisoire_mad)
                        if (ao_detail and getattr(ao_detail, "caution_provisoire_mad", None))
                        else None
                    )
                    _dce_txt_srv = str((dce_bundle or {}).get("combined_text") or "")[:24000]
                    hub_matrix_srv = await match_tender_against_hub(
                        session,
                        tenant_id=tenant_id,
                        portal_id=int(portal_id),
                        source_type=source_type,
                        title=str(getattr(t, "title", None) or ""),
                        deadline_at=getattr(t, "deadline_at", None),
                        dce_text=_dce_txt_srv,
                        caution_required_mad=_caution_srv,
                        persist=True,
                    )
                    for k, v in (hub_matrix_srv.get("v3_evidence_overrides") or {}).items():
                        evidence_overrides.setdefault(k, v)
                except Exception as _hm_exc:
                    logger.debug("Hub compliance match skipped in server_run for #%s: %s", portal_id, _hm_exc)

                # Emit live sub-step details inside `prix` so the user sees Vision / Web / WBS progress in real time
                def _set_prix_detail(p_obj: Dict[str, Any], detail_txt: str) -> Dict[str, Any]:
                    stages = []
                    for st in (p_obj.get("stages") or []):
                        if isinstance(st, dict) and st.get("id") == "prix":
                            stages.append({**st, "detail": detail_txt})
                        else:
                            stages.append(st)
                    return {**p_obj, "stages": stages}

                def _add_finding(p_obj: Dict[str, Any], *, label: str, value: str, file: Optional[str] = None, page: Optional[int] = None) -> Dict[str, Any]:
                    fs = list(p_obj.get("findings") or [])
                    fs.append({"label": label, "value": value, "file": file, "page": page})
                    return {**p_obj, "findings": fs[-12:]}

                prog = _set_prix_detail(prog, "Analyse IA & détection Vision BPDE (pages scannées)…")
                await _update_run_state(sf, run_id, tenant_id, mutate=lambda r: setattr(r, "progress_json", dict(prog)))

                v3_res = await run_v3_analysis_pipeline(
                    tender=t,
                    source_type=source_type,
                    ao_detail=ao_detail,
                    buyer_name=buyer_name,
                    dce_bundle=dce_bundle,
                    similarity_data=similarity_data,
                    profile=active_profile,
                    target_margin_pct=target_margin_pct,
                    config=cfg,
                    evidence_overrides=evidence_overrides,
                    hub_compliance_matrix=hub_matrix_srv,
                    bpde_overrides=_bpde_overrides_srv or None,
                    structured_tables=_srv_tables or None,
                    defer_bpde_reprice=True,
                    zip_path=zip_path,
                )
                # Run Unified Cost Orchestrator (identical to sync route: Tier 1..5 + canonical rollup + reconcile)
                _srv_report = v3_res["report"]
                _srv_stage_metrics = dict(v3_res.get("stage_metrics") or {})
                _bpde_found_n = len((((_srv_report.get("pricing_limits") or {}).get("bpde_lines")) or []))
                _bpde_auto = v3_res.get("bpde_auto_meta") or {}
                if _bpde_found_n > 0:
                    _pg_txt = f" (pages {_bpde_auto.get('pages_scanned')})" if _bpde_auto.get("pages_scanned") else ""
                    prog = _add_finding(prog, label="BPDE vérifié", value=f"{_bpde_found_n} ligne(s){_pg_txt}")
                prog = _set_prix_detail(
                    prog,
                    f"Recherche prix fournisseurs web & WBS PDF 3D ({_bpde_found_n} ligne(s) BPDE)…"
                    if _bpde_found_n > 0
                    else "Estimation coûts & vérification corridor Art. 44…",
                )
                await _update_run_state(sf, run_id, tenant_id, mutate=lambda r: setattr(r, "progress_json", dict(prog)))
                try:
                    _orch_srv = await run_unified_cost_orchestration(
                        session,
                        tenant_id=tenant_id,
                        portal_id=int(portal_id),
                        tender=t,
                        source_type=source_type,
                        ao_detail=ao_detail,
                        dce_bundle=dce_bundle,
                        report_v3=_srv_report,
                        similarity_data=similarity_data,
                        active_profile=active_profile,
                        base_cfg=cfg,
                        existing_overrides=v3_res.get("bpde_overrides_merged") or _bpde_overrides_srv,
                        existing_line_plans=_existing_lp_srv,
                        raw_archive_result=raw_archive_result,
                        target_margin_pct=target_margin_pct,
                        created_by_email=user_email,
                    )
                    _srv_report = _orch_srv["report"]
                    _srv_stage_metrics["cost_orchestrator"] = _orch_srv.get("metrics") or {}
                    _roll_srv = ((_srv_report.get("pricing_limits") or {}).get("bpde_cost_rollup")) or {}
                    if _roll_srv.get("purchase_total_ht"):
                        prog = _add_finding(
                            prog,
                            label="Coût achat HT",
                            value=f"{int(round(float(_roll_srv['purchase_total_ht']))):,} DH · couverture {int(round(float(_roll_srv.get('grounded_spend_pct') or 0)))}%".replace(",", " "),
                        )
                    # Persist updated BPDE overrides & PDF line plans
                    if _orch_srv.get("bpde_overrides_merged") or _orch_srv.get("bpde_line_plans"):
                        try:
                            from sqlalchemy.orm.attributes import flag_modified as _fm_srv
                            _meta_srv = dict(_pr_srv.analysis_meta or {}) if _pr_srv is not None else {}
                            if _orch_srv.get("bpde_overrides_merged"):
                                _meta_srv["bpde_overrides"] = _orch_srv["bpde_overrides_merged"]
                            if _orch_srv.get("bpde_line_plans"):
                                _meta_srv["bpde_line_plans"] = _orch_srv["bpde_line_plans"]
                            if _pr_srv is None:
                                session.add(_TPSrv(
                                    tenant_id=tenant_id,
                                    portal_id=int(portal_id),
                                    source_type=source_type,
                                    analysis_meta=_meta_srv,
                                    updated_by="server_run_cost_orchestrator",
                                ))
                            else:
                                _pr_srv.analysis_meta = _meta_srv
                                _fm_srv(_pr_srv, "analysis_meta")
                            await session.commit()
                        except Exception as _persist_srv_exc:
                            logger.warning("[server_run] Failed persisting BPDE overrides for #%s: %s", portal_id, _persist_srv_exc)
                except Exception as _orch_srv_exc:
                    logger.warning("[server_run] Unified cost orchestration skipped for #%s: %s", portal_id, _orch_srv_exc)

                checkpoint["prix_done"] = True
                checkpoint["v3_report"] = _srv_report
                checkpoint["brief_markdown"] = v3_res["brief_markdown"]
                checkpoint["model"] = v3_res["model"]
                checkpoint["input_tokens"] = int(v3_res.get("input_tokens") or 0)
                checkpoint["output_tokens"] = int(v3_res.get("output_tokens") or 0)
                checkpoint["thinking_tokens"] = int(v3_res.get("thinking_tokens") or 0)
                checkpoint["cost_usd"] = float(v3_res.get("cost_usd") or 0.0)
                checkpoint["stage_metrics"] = _srv_stage_metrics
                checkpoint["request_spans"] = dict(v3_res.get("request_spans") or {})
                prog = _set_stage(prog, "prix", state="done")
                await _update_run_state(
                    sf,
                    run_id,
                    tenant_id,
                    mutate=lambda r: (
                        setattr(r, "progress_json", dict(prog)),
                        setattr(r, "checkpoint_json", dict(checkpoint)),
                    ),
                )

            if await _is_cancelled(sf, run_id):
                return {"status": "cancelled", "run_id": str(run_id)}

            # --- STAGE 3: dossier (document_grounder + release gates) ---
            report_v3 = dict(checkpoint.get("v3_report") or {})
            brief_md = str(checkpoint.get("brief_markdown") or "")
            used_model = str(checkpoint.get("model") or "gemini-3.5-flash-lite")
            stage_metrics_store = dict(checkpoint.get("stage_metrics") or {})
            _doc_verify_status = "SKIPPED"
            _doc_verify_error: Optional[str] = None
            _doc_verify_cost = 0.0
            _doc_verify_ms = 0

            prog = _set_stage(prog, "dossier", state="running")
            await _update_run_state(sf, run_id, tenant_id, mutate=lambda r: setattr(r, "progress_json", dict(prog)))

            if (dce_bundle or {}).get("files_included"):
                if raw_archive_result is None and zip_path.exists():
                    raw_archive_result, _ = await extract_archive_once_async(
                        zip_path, source_type=source_type, use_gemini_pdf=False, config=cfg
                    )
                _full_dce_docs = (
                    slice_extracted_result_for_prompt(raw_archive_result, zip_name=zip_path.name, max_chars=200000, source_type=source_type)
                    if raw_archive_result is not None
                    else dce_bundle
                )
                try:
                    from src.engine.agent.dce_store import get_indexed_dce_chunks
                    from src.engine.v3.document_grounder import (
                        apply_grounded_documents_to_register,
                        ground_required_documents_from_pdfs,
                    )

                    _idx_chunks = await get_indexed_dce_chunks(session, tenant_id=tenant_id, portal_id=portal_id)
                    _gdoc_res = await ground_required_documents_from_pdfs(
                        source_type=source_type,
                        title=str(getattr(t, "title", None) or ""),
                        dce_bundle=_full_dce_docs,
                        indexed_chunks=_idx_chunks,
                        config=cfg,
                    )
                    _doc_verify_ms = int(_gdoc_res.get("latency_ms") or 0)
                    _doc_verify_cost = float(_gdoc_res.get("cost_usd") or 0.0)
                    if _gdoc_res.get("status") == "ok" and _gdoc_res.get("documents"):
                        _doc_verify_status = "OK"
                        report_v3["documentation"] = apply_grounded_documents_to_register(
                            report_v3.get("documentation"),
                            _gdoc_res,
                            evidence_overrides=evidence_overrides,
                        )
                    elif _gdoc_res.get("status") == "skipped_no_evidence":
                        _doc_verify_status = "SKIPPED"
                    else:
                        _doc_verify_status = "FAILED"
                        _doc_verify_error = str(_gdoc_res.get("error") or "verification_incomplete")[:200]
                except Exception as exc:
                    _doc_verify_status = "FAILED"
                    _doc_verify_error = str(exc)[:200]

            _req_spans = checkpoint.get("request_spans") or {}
            _doc_spans = list(_req_spans.get("documents") or [])
            _cov_final = {
                "unread_zip_files": [d["filename"] for d in _doc_spans if not d.get("included_in_payload")],
                "unsupported_files": [],
            }
            _gates = evaluate_release_gates(
                report_v3,
                archive_coverage=_cov_final,
                request_spans=_req_spans,
                tenant_scoped=True,
                dce_wrapped_untrusted=True,
                human_approved=False,
                doc_verification_status=_doc_verify_status if _doc_verify_status in ("OK", "FAILED") else None,
                doc_verification_error=_doc_verify_error,
            )
            report_v3["release_gates"] = _gates
            final_pub = str(_gates.get("publication_status") or "REVIEW_REQUIRED")
            final_status = "incomplete" if _doc_verify_status == "FAILED" else "ok"
            wall_ms = int((time.monotonic() - t_wall_start) * 1000)

            stage_metrics_store["documentation_pdf_verify"] = {
                "status": _doc_verify_status,
                "error": _doc_verify_error,
                "cost_usd": _doc_verify_cost,
                "latency_ms": _doc_verify_ms,
            }
            stage_metrics_store["timing"] = {
                "wall_ms": wall_ms,
                "extract_ms": int(extract_meta.get("extract_ms") or 0),
                "pages_total": int(extract_meta.get("pages_total") or 0),
                "pages_read": int(extract_meta.get("pages_read") or 0),
                "readers_used": list(extract_meta.get("readers_used") or []),
                "doc_verify_ms": _doc_verify_ms,
            }

            prog = _set_stage(prog, "dossier", state="incomplete" if final_status == "incomplete" else "done")
            verdict_val = str(((report_v3.get("decision") or {}).get("verdict")) or "STUDY").upper()
            if verdict_val not in ("GO", "STUDY", "NO-GO"):
                verdict_val = "STUDY"

            with use_tenant_context(tenant_id):
                save_ao_brief(
                    portal_id=portal_id,
                    decision=verdict_val,
                    summary=brief_md,
                    updated_by=f"server-run:{used_model}",
                )

            # Final commit — charge quota ONCE and ONLY on success (`status == "ok"`)!
            charged_now = False
            async with sf() as fin_s:
                await fin_s.execute(text("SET LOCAL app.is_platform_admin = 'true'"))
                row = (await fin_s.execute(select(AiAnalysisRun).where(AiAnalysisRun.id == run_id))).scalar_one_or_none()
                if row is not None and str(row.status or "").lower() != "cancelled":
                    row.status = final_status
                    row.publication_status = final_pub
                    row.verification_status = "CURRENT"
                    row.gate_results_json = _gates
                    row.snapshot_sha256 = _gates.get("snapshot_sha256")
                    row.result_summary = brief_md
                    row.result_json = report_v3
                    row.stage_metrics = stage_metrics_store
                    row.model = used_model
                    row.input_tokens = int(checkpoint.get("input_tokens") or 0)
                    row.output_tokens = int(checkpoint.get("output_tokens") or 0)
                    row.thinking_tokens = int(checkpoint.get("thinking_tokens") or 0)
                    row.cost_usd = round(
                        float(checkpoint.get("cost_usd") or 0.0)
                        + _doc_verify_cost
                        + float(extract_meta.get("gemini_pdf_cost_usd") or 0.0),
                        6,
                    )
                    row.latency_ms = wall_ms
                    row.completed_at = _utcnow()
                    row.lease_expires_at = None
                    row.progress_json = dict(prog)
                    row.run_seq = int(row.run_seq or 0) + 1
                    flag_modified(row, "progress_json")
                    if final_status == "ok" and not row.counted:
                        row.counted = True
                        charged_now = True
                    await fin_s.commit()

            if charged_now:
                try:
                    policy = resolve_tenant_ai_auto_policy(
                        getattr(tenant, "settings", None) if tenant else None,
                        global_enabled=bool(cfg.get("enabled", False)),
                        global_daily_limit=int(cfg.get("daily_limit_default", 2)),
                        is_platform_admin=False,
                    )
                    q = await get_quota_status(session, tenant_id, policy["daily_limit"])
                    await sync_redis_quota_counter(tenant_id, q["day_key"], q["used"], q["ttl_seconds"])
                except Exception:
                    pass

            # Deferred embedding/indexing AFTER run completes (never blocks user)
            if zip_path.exists():
                asyncio.create_task(_deferred_embed(sf, portal_id, tenant_id))

            # Phase 4: Notify user (await directly so commit completes before worker returns)
            await _notify_run_finished(
                sf,
                tenant_id=tenant_id,
                user_email=user_email,
                portal_id=portal_id,
                run_id=run_id,
                status=final_status,
                source_type=source_type,
                title=str(getattr(t, "title", None) or f"Dossier #{portal_id}"),
            )

            return {"run_id": str(run_id), "status": final_status, "publication_status": final_pub, "counted": charged_now}
    except Exception as exc:
        logger.exception("Server AI run %s failed: %s", run_id, exc)
        await _update_run_state(
            sf,
            run_id,
            tenant_id,
            mutate=lambda r: (
                setattr(r, "status", "error"),
                setattr(r, "error_code", type(exc).__name__[:64]),
                setattr(r, "error_message", str(exc)[:400]),
                setattr(r, "lease_expires_at", None),
                setattr(r, "latency_ms", int((time.monotonic() - t_wall_start) * 1000)),
                setattr(r, "completed_at", _utcnow()),
            ),
        )
        await _notify_run_finished(
            sf,
            tenant_id=tenant_id,
            user_email=user_email,
            portal_id=portal_id,
            run_id=run_id,
            status="error",
            source_type=source_type,
            title=f"Dossier #{portal_id}",
        )
        return {"run_id": str(run_id), "status": "error", "error": str(exc)[:240]}
    finally:
        stop_hb.set()
        try:
            await hb_task
        except Exception:
            pass


async def _deferred_embed(sf: Any, portal_id: int, tenant_id: uuid.UUID) -> None:
    try:
        from src.engine.agent.dce_store import index_cached_tender_into_dce_chunks

        async with sf() as s:
            await index_cached_tender_into_dce_chunks(s, portal_id=int(portal_id), tenant_id=tenant_id, max_chunks=250, auto_commit=True)
    except Exception as exc:
        logger.debug("Deferred server-run embedding skipped for #%s: %s", portal_id, exc)


async def _notify_run_finished(
    sf: Any,
    *,
    tenant_id: uuid.UUID,
    user_email: str,
    portal_id: int,
    run_id: uuid.UUID,
    status: str,
    source_type: str,
    title: str,
) -> None:
    """Create persistent in-app notification & send plain email fallback (never fails run)."""
    prefix = "AO" if (source_type or "").lower() == "ao" else "BDC"
    action_url = f"/dossier/{portal_id}/analyse?run_id={run_id}"
    if status == "ok":
        n_title = f"Analyse prête — {prefix} #{portal_id}"
        n_body = f"Votre analyse est terminée pour « {title[:120]} »."
        prio = "P1"
    elif status == "incomplete":
        n_title = f"Analyse incomplète — {prefix} #{portal_id}"
        n_body = "Certaines pièces obligatoires n’ont pas pu être vérifiées."
        prio = "P1"
    else:
        n_title = f"Analyse interrompue — {prefix} #{portal_id}"
        n_body = "Vous pouvez reprendre là où la lecture s’est arrêtée."
        prio = "P0"

    try:
        from src.models.notification import Notification

        async with sf() as s:
            await s.execute(text("SET LOCAL app.is_platform_admin = 'true'"))
            s.add(Notification(
                tenant_id=tenant_id,
                user_email=user_email,
                priority=prio,
                category="dossier_outcome",
                event_type=f"ai_run_{status}",
                dedupe_key=f"ai_run:{run_id}:{status}",
                portal_id=int(portal_id),
                source_type=source_type,
                title=n_title,
                body=n_body,
                action_url=action_url,
                payload={"run_id": str(run_id), "status": status},
            ))
            await s.commit()
    except Exception as exc:
        logger.debug("In-app run notification skipped for %s: %s", run_id, exc)

    if user_email and "@" in user_email:
        try:
            from src.alerts.email_dispatcher import send_plain_email
            from src.config.settings import settings

            base_url = (settings.app_url or "https://mostachar.ma").rstrip("/")
            await asyncio.to_thread(
                send_plain_email,
                user_email,
                n_title,
                f"{n_body}\n\nOuvrir : {base_url}{action_url}",
            )
        except Exception as exc:
            logger.debug("Email fallback skipped for %s: %s", run_id, exc)
