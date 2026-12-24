import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.database.session import async_session_factory
from src.ingestion.ao.service import AoIngestionService
from src.ingestion.ao.spider import AoIngestionSpider
from src.ingestion.coordinator import ao_active_cutoff_utc
from src.scraper.client import PortalHttpClient

logger = logging.getLogger(__name__)

AO_LEDGER_PATH = Path("data/ao_ingestion_ledger.json")


def _serialize_ao_card(card: Dict[str, Any]) -> Dict[str, Any]:
    dl = card.get("deadline_at")
    pub = card.get("published_at")
    return {
        "portal_id": int(card.get("portal_id") or 0),
        "ref_consultation": card.get("ref_consultation"),
        "org_acronyme": card.get("org_acronyme", ""),
        "source_type": "ao",
        "reference": str(card.get("reference") or "")[:64],
        "title": str(card.get("title") or "")[:300],
        "buyer_name": str(card.get("buyer_name") or "")[:200],
        "main_category": card.get("main_category"),
        "procedure_type": card.get("procedure_type"),
        "deadline_at": dl.isoformat() if isinstance(dl, datetime) else (str(dl) if dl else None),
        "published_at": pub.isoformat() if isinstance(pub, datetime) else (str(pub) if pub else None),
        "published_at_verified": bool(card.get("published_at_verified", False)),
        "portal_detail_url": card.get("portal_detail_url"),
        "status": card.get("status", "active"),
    }


def _deserialize_ao_card(raw: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(raw)
    for k in ("deadline_at", "published_at"):
        val = out.get(k)
        if isinstance(val, str) and val:
            try:
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                out[k] = dt
            except Exception:
                out[k] = None
    return out


class AoIngestionPipeline:
    """End-to-end Appels d'Offres (AO) ingestion & post-ingestion AI scoring, isolated from BDC BatchManager."""

    def __init__(self, ledger_path: Optional[Path] = None):
        self.ledger_path = ledger_path or AO_LEDGER_PATH
        self.is_running: bool = False
        self.abort_requested: bool = False
        self.pause_requested: bool = False
        self.current_run: Optional[Dict[str, Any]] = None
        self._ledger_mtime: float = 0.0
        self.history: List[Dict[str, Any]] = self._load_history()

    def request_abort(self) -> None:
        self.abort_requested = True

    def request_pause(self) -> None:
        self.pause_requested = True

    def _load_history(self) -> List[Dict[str, Any]]:
        if not self.ledger_path.exists():
            return []
        try:
            self._ledger_mtime = self.ledger_path.stat().st_mtime
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, list) else []
        except Exception:
            return []

    def _refresh_history_from_disk(self) -> None:
        if not self.ledger_path.exists():
            return
        try:
            mtime = self.ledger_path.stat().st_mtime
            if mtime != self._ledger_mtime:
                disk_items = self._load_history()
                if disk_items:
                    self.history = disk_items
        except Exception:
            pass

    def _persist_history(self, new_entry: Optional[Dict[str, Any]] = None) -> None:
        try:
            self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
            disk_items = self._load_history()
            merged: List[Dict[str, Any]] = []
            seen_keys: set[str] = set()
            candidates = ([new_entry] if new_entry else []) + self.history + disk_items
            for item in candidates:
                if not isinstance(item, dict):
                    continue
                dedupe_key = str(
                    item.get("batch_id")
                    or f"{item.get('started_at', '')}|{item.get('triggered_by', '')}|{item.get('max_pages', '')}"
                )
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)
                merged.append(item)
            merged.sort(key=lambda x: str(x.get("started_at") or x.get("finished_at") or ""), reverse=True)
            self.history = merged[:30]
            tmp = self.ledger_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.history, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.ledger_path)
            self._ledger_mtime = self.ledger_path.stat().st_mtime
        except Exception as e:
            logger.warning(f"Could not persist AO ingestion ledger: {e}")

    def get_state(self) -> Dict[str, Any]:
        self._refresh_history_from_disk()
        return {
            "is_running": self.is_running,
            "current_run": self.current_run,
            "last_run": self.history[0] if self.history else None,
            "history": self.history[:15],
        }

    async def _save_ao_batch_to_db(self, summary: Dict[str, Any]) -> None:
        try:
            from sqlalchemy import select as sql_select
            from src.models.batch import IngestionBatch

            bid = str(summary.get("batch_id") or "")
            if not bid:
                return
            st_at = datetime.fromisoformat(str(summary["started_at"]).replace("Z", "+00:00"))
            fn_at = (
                datetime.fromisoformat(str(summary["finished_at"]).replace("Z", "+00:00"))
                if summary.get("finished_at")
                else None
            )
            dur = (fn_at - st_at).total_seconds() if (st_at and fn_at) else float(summary.get("duration_seconds") or 0.0)
            b_status = str(summary.get("status") or "completed")[:32]
            async with async_session_factory() as sess:
                existing = (
                    await sess.execute(sql_select(IngestionBatch).where(IngestionBatch.batch_id == bid))
                ).scalar_one_or_none()
                if existing is None:
                    existing = IngestionBatch(
                        batch_id=bid,
                        domain="ao",
                        trigger_type="ao",
                        status=b_status,
                        started_at=st_at,
                        created_by=str(summary.get("triggered_by") or "Système")[:128],
                    )
                    sess.add(existing)
                existing.status = b_status
                existing.completed_at = fn_at
                existing.duration_seconds = max(0.0, float(dur))
                existing.pages_requested = int(summary.get("max_pages") or 0)
                existing.pages_completed = int(summary.get("pages_fetched") or 0)
                existing.cards_scraped = int(summary.get("cards_discovered") or 0)
                existing.tenders_ingested = int(summary.get("ingested") or 0) + int(summary.get("awards_ingested") or 0)
                existing.errors_count = int(summary.get("errors") or 0)
                existing.error_details = summary.get("error_message")
                existing.current_phase = str(summary.get("phase") or b_status)[:32]
                existing.current_step = summary.get("phase_label") or existing.current_step
                raw_pct = summary.get("progress_pct")
                existing.progress_pct = int(raw_pct) if raw_pct is not None else (100 if fn_at and b_status != "paused" else 5)
                if summary.get("first_ao_id") is not None:
                    existing.first_bdc_id = int(summary["first_ao_id"])
                if summary.get("last_ao_id") is not None:
                    existing.last_bdc_id = int(summary["last_ao_id"])
                if "events_log" in summary and isinstance(summary.get("events_log"), list):
                    existing.events_log = summary["events_log"][:50]
                if "crawl_stop_reason" in summary:
                    existing.crawl_stop_reason = summary.get("crawl_stop_reason")
                if "completeness_ratio" in summary:
                    existing.completeness_ratio = summary.get("completeness_ratio")
                if "reconciliation_summary" in summary:
                    existing.reconciliation_summary = summary.get("reconciliation_summary")
                if "resume_eligible" in summary:
                    existing.resume_eligible = bool(summary["resume_eligible"])
                if "auto_resume" in summary:
                    existing.auto_resume = bool(summary["auto_resume"])
                if b_status in ("completed", "completed_with_retries"):
                    existing.resume_eligible = False
                    existing.pause_requested = False
                await sess.commit()
        except Exception as e_db:
            logger.debug(f"[AoIngestionPipeline] DB batch persist skipped: {e_db}")

    async def _check_control(self, batch_id: str) -> Optional[str]:
        """Returns 'abort', 'pause', or None by checking local flags, Redis control, and DB pause_requested."""
        if self.abort_requested:
            return "abort"
        if self.pause_requested:
            return "pause"
        try:
            from src.core.redis_bus import get_batch_control
            ctrl = await get_batch_control("ao")
            if isinstance(ctrl, dict) and (not ctrl.get("batch_id") or ctrl.get("batch_id") == batch_id):
                mode = str(ctrl.get("mode") or "")
                if mode == "abort":
                    self.abort_requested = True
                    return "abort"
                if mode == "pause":
                    self.pause_requested = True
                    return "pause"
        except Exception:
            pass
        try:
            from sqlalchemy import select as sql_select
            from src.models.batch import IngestionBatch
            async with async_session_factory() as s_chk:
                paused = (
                    await s_chk.execute(
                        sql_select(IngestionBatch.pause_requested).where(IngestionBatch.batch_id == batch_id)
                    )
                ).scalar_one_or_none()
                if paused is True:
                    self.pause_requested = True
                    return "pause"
        except Exception:
            pass
        return None

    async def audit_ao_windows(
        self,
        max_days: int = 365,
        leaf_threshold: int = 150,
        strict_recheck: bool = False,
        mode: str = "deadline",
        root_split: bool = False,
        stop_on_first_leaf: bool = False,
        on_probe: Optional[Any] = None,
        abort_check: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Probes bounded deadline or publication horizons on Atexo vs PostgreSQL active AOs,
        comparing BOTH counts AND page-1 portal IDs (free signature check) and bisecting
        at the date midpoint (split left / split right) down to `leaf_threshold`.
        """
        from zoneinfo import ZoneInfo
        from sqlalchemy import func, select
        from src.ingestion.window_reconciler import (
            build_deadline_horizons,
            build_pub_backfill_horizons,
            probe_and_bisect_windows,
        )
        from src.models.tender import Tender

        tz = ZoneInfo("Africa/Casablanca")
        today_ma = datetime.now(tz).date()
        if root_split:
            horizons = (
                [(today_ma - timedelta(days=min(180, max_days)), today_ma)]
                if mode == "pub"
                else [(today_ma, today_ma + timedelta(days=max_days))]
            )
        elif mode == "pub":
            horizons = build_pub_backfill_horizons(today_ma, max_days=min(180, max_days))
        else:
            horizons = build_deadline_horizons(today_ma, max_days=max_days)

        ao_cutoff = ao_active_cutoff_utc()
        db_active_ids: set[int] = set()
        try:
            async with async_session_factory() as id_sess:
                rows_ids = (
                    await id_sess.execute(
                        select(Tender.portal_id).where(
                            Tender.source_type == "ao",
                            Tender.status == "active",
                            Tender.deadline_at >= ao_cutoff,
                        )
                    )
                ).scalars().all()
                db_active_ids = {int(r) for r in rows_ids}
        except Exception:
            pass

        async def _count_db_window(w_start, w_end) -> int:
            s_dt = datetime.combine(w_start, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
            e_dt = datetime.combine(w_end, datetime.max.time(), tzinfo=tz).astimezone(timezone.utc)
            col = Tender.published_at if mode == "pub" else Tender.deadline_at
            conds = [
                Tender.source_type == "ao",
                Tender.status == "active",
                Tender.deadline_at >= ao_cutoff,
                col >= s_dt,
                col <= e_dt,
            ]
            if mode == "pub":
                dl_min = datetime.combine(today_ma, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
                dl_max = datetime.combine(today_ma + timedelta(days=365), datetime.max.time(), tzinfo=tz).astimezone(timezone.utc)
                conds.extend([Tender.deadline_at >= dl_min, Tender.deadline_at <= dl_max])
            async with async_session_factory() as sess:
                res = await sess.execute(select(func.count(Tender.portal_id)).where(*conds))
                return int(res.scalar() or 0)

        client = PortalHttpClient()
        spider = AoIngestionSpider(client)
        try:
            report = await probe_and_bisect_windows(
                horizons,
                lambda s, e: spider.probe_ao_window_count(s, e, mode=mode),
                _count_db_window,
                leaf_threshold=leaf_threshold,
                max_depth=5 if root_split else 6,
                strict_recheck=strict_recheck,
                probe_portal_with_ids=lambda s, e: spider.probe_ao_window_with_ids(s, e, mode=mode),
                db_active_ids=db_active_ids if db_active_ids else None,
                stop_on_first_leaf=stop_on_first_leaf,
                on_probe=on_probe,
                abort_check=abort_check,
            )
            return {"success": True, "domain": "ao", "mode": f"{mode}_windows", **report}
        finally:
            try:
                await client.close()
            except Exception:
                pass

    async def locate_first_missing_ao(self, max_days: int = 365) -> Dict[str, Any]:
        """
        O(log N) binary locator for AO: splits root horizon `[today .. today+max_days]`
        at the midpoint (left/right) pairing count + page-1 ID signature to isolate the
        very first missing `[start_date..end_date]` window; falls back to publication root.
        """
        dl_rep = await self.audit_ao_windows(
            max_days=max_days,
            leaf_threshold=150,
            mode="deadline",
            root_split=True,
            stop_on_first_leaf=True,
        )
        first_win = (dl_rep.get("incomplete_windows") or [None])[0]
        if first_win:
            return {
                "success": True,
                "domain": "ao",
                "found": True,
                "method": "binary_deadline_split",
                "first_missing_window": first_win,
                "missing_ids_sample": first_win.get("missing_sample_ids", []),
                "probes": dl_rep.get("windows_probed", 0),
            }

        pub_rep = await self.audit_ao_windows(
            max_days=120,
            leaf_threshold=150,
            mode="pub",
            root_split=True,
            stop_on_first_leaf=True,
        )
        first_pub = (pub_rep.get("incomplete_windows") or [None])[0]
        return {
            "success": True,
            "domain": "ao",
            "found": bool(first_pub),
            "method": "binary_pub_split" if first_pub else "binary_clean",
            "first_missing_window": first_pub,
            "missing_ids_sample": (first_pub or {}).get("missing_sample_ids", []),
            "probes": int(dl_rep.get("windows_probed") or 0) + int(pub_rep.get("windows_probed") or 0),
        }

    async def run(
        self,
        max_pages: int = 5,
        include_awards: bool = True,
        year: int = 2026,
        triggered_by: str = "System",
        include_active: bool = True,
        full_backfill: bool = False,
        pub_window_days: Optional[int] = None,
        windowed: bool = False,
        catchup_missing: bool = False,
        resume_batch_id: Optional[str] = None,
        auto_resume: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if self.is_running:
            return {"status": "already_running", "ingested": 0, "awards_ingested": 0, "errors": 0}

        from src.core.redis_bus import clear_batch_control
        from src.ingestion.coordinator import IngestionCoordinator

        self.is_running = True
        self.abort_requested = False
        self.pause_requested = False
        await clear_batch_control("ao")

        cp_loaded: Dict[str, Any] = {}
        processed_ids_set: set[int] = set()
        batch_id = resume_batch_id or f"BATCH-AO-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
        started_at = datetime.now(timezone.utc).isoformat()
        ingested = 0
        awards_ingested = 0
        errors = 0
        effective_auto_resume = bool(auto_resume if auto_resume is not None else (include_active or include_awards))

        if resume_batch_id:
            try:
                from sqlalchemy import select as sql_select
                from src.models.batch import IngestionBatch
                async with async_session_factory() as rs:
                    b_row = (
                        await rs.execute(sql_select(IngestionBatch).where(IngestionBatch.batch_id == resume_batch_id))
                    ).scalar_one_or_none()
                    if b_row is not None:
                        started_at = b_row.started_at.isoformat() if b_row.started_at else started_at
                        cp_loaded = dict(getattr(b_row, "checkpoint_data", None) or {})
                        params = dict(cp_loaded.get("params") or {})
                        if "max_pages" in params:
                            max_pages = int(params["max_pages"])
                        if "include_awards" in params:
                            include_awards = bool(params["include_awards"])
                        if "year" in params:
                            year = int(params["year"])
                        if "include_active" in params:
                            include_active = bool(params["include_active"])
                        if "full_backfill" in params:
                            full_backfill = bool(params["full_backfill"])
                        if "pub_window_days" in params:
                            pub_window_days = params["pub_window_days"]
                        if "catchup_missing" in params:
                            catchup_missing = bool(params["catchup_missing"])
                        processed_ids_set = {int(pid) for pid in (cp_loaded.get("processed_ids") or [])}
                        ingested = int(cp_loaded.get("ingested") or b_row.tenders_ingested or 0)
                        errors = int(cp_loaded.get("errors") or b_row.errors_count or 0)
                        effective_auto_resume = bool(getattr(b_row, "auto_resume", effective_auto_resume))
                        b_row.pause_requested = False
                        b_row.status = "in_progress"
                        await rs.commit()
            except Exception as e_res:
                logger.warning(f"[AoIngestionPipeline] Could not load resume checkpoint {resume_batch_id}: {e_res}")

        run_mono_start = time.monotonic()

        def _push_ao_event(stage: str, message: str, level: str = "info", portal_id: Optional[int] = None) -> None:
            if not self.current_run or not message:
                return
            entry: Dict[str, Any] = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "level": level,
                "stage": stage or "info",
                "message": str(message)[:280],
            }
            if portal_id:
                entry["portal_id"] = int(portal_id)
                entry["url"] = f"/ao/{int(portal_id)}"
            ev_list = list(self.current_run.get("events_log") or [])
            ev_list.insert(0, entry)
            self.current_run["events_log"] = ev_list[:50]
        self.current_run = {
            "batch_id": batch_id,
            "domain": "ao",
            "started_at": started_at,
            "max_pages": max_pages,
            "include_awards": include_awards,
            "include_active": include_active,
            "catchup_missing": bool(catchup_missing),
            "missing_only": bool(catchup_missing),
            "missing_target": int(cp_loaded.get("missing_target") or 0),
            "missing_reached": int(cp_loaded.get("missing_reached") or 0),
            "missing_achievement_pct": float(cp_loaded.get("missing_achievement_pct") or 0.0),
            "triggered_by": triggered_by,
            "status": "in_progress",
            "stage_step": 1,
            "phase": "catchup_missing" if catchup_missing else ("listing_ao" if include_active else "listing_awards"),
            "phase_label": (
                f"Reprise depuis checkpoint ({len(processed_ids_set)} déjà traités)..."
                if resume_batch_id
                else (
                    "🎯 Initialisation du rattrapage garanti 100% AO manquants..."
                    if catchup_missing
                    else (
                        "Phase 1 : Scan des pages AO ouvertes (Atexo)"
                        if include_active
                        else f"Collecte Awards AO {year} ({max_pages}p)..."
                    )
                )
            ),
            "progress_pct": float(cp_loaded.get("missing_achievement_pct") or (5.0 if resume_batch_id else 1.0)),
            "current_page": 0,
            "total_pages": max_pages,
            "processed": len(processed_ids_set),
            "total": int(cp_loaded.get("total_items") or 0),
            "remaining_count": 0,
            "throughput_per_min": 0.0,
            "eta_seconds": None,
            "last_checkpoint_at": None,
            "skipped_existing": 0,
            "cards_discovered": 0,
            "events_log": list(cp_loaded.get("events_log") or []),
            "current_item": "Connexion au portail Atexo PRADO...",
            "last_loaded_summary": "En attente 1er AO...",
            "next_waiting_summary": "Découverte des pages en cours...",
            "ingested": ingested,
            "awards_ingested": awards_ingested,
            "errors": errors,
        }
        await self._save_ao_batch_to_db({
            "batch_id": batch_id,
            "started_at": started_at,
            "max_pages": max_pages,
            "include_awards": include_awards,
            "triggered_by": triggered_by,
            "status": "in_progress",
            "phase": self.current_run["phase"],
            "phase_label": self.current_run["phase_label"],
            "progress_pct": int(self.current_run["progress_pct"]),
            "ingested": ingested,
            "errors": errors,
            "auto_resume": effective_auto_resume,
            "resume_eligible": True,
        })

        _push_ao_event("plan", self.current_run["phase_label"], level="info")
        try:
            await self._save_ao_batch_to_db(dict(self.current_run))
        except Exception:
            pass
        _last_db_hb_mono = time.monotonic()

        async def _maybe_touch_db_heartbeat() -> None:
            nonlocal _last_db_hb_mono
            if (time.monotonic() - _last_db_hb_mono) < 120.0:
                return
            _last_db_hb_mono = time.monotonic()
            try:
                from sqlalchemy import update as sql_update
                from src.models.batch import IngestionBatch
                async with async_session_factory() as hb_sess:
                    await hb_sess.execute(
                        sql_update(IngestionBatch)
                        .where(IngestionBatch.batch_id == batch_id)
                        .values(
                            checkpoint_updated_at=datetime.now(timezone.utc),
                            current_step=str((self.current_run or {}).get("phase_label") or "")[:500] or None,
                        )
                    )
                    await hb_sess.commit()
            except Exception:
                pass

        def _on_spider_progress(info: Dict[str, Any]) -> None:
            if not self.current_run:
                return
            now_hb = datetime.now(timezone.utc).isoformat()
            self.current_run["heartbeat_at"] = now_hb
            self.current_run["updated_at"] = now_hb
            stage = info.get("stage")
            if stage == "listing_ao":
                pg = max(1, int(info.get("page") or 1))
                tot_pg = max(1, int(info.get("total_pages") or max_pages))
                self.current_run.update({
                    "stage_step": 1,
                    "phase": "listing_ao",
                    "phase_label": f"Phase 1 : Découverte pages AO ({pg}/{tot_pg})",
                    "current_page": pg,
                    "total_pages": tot_pg,
                    "pages_scanned": pg,
                    "processed": int(info.get("cards_found") or 0),
                    "total": tot_pg * 50,
                    "current_item": info.get("current_item") or "",
                    "progress_pct": round(min(25.0, (pg / tot_pg) * 25.0), 1),
                })
            elif stage == "listing_awards":
                pg = max(1, int(info.get("page") or 1))
                tot_pg = max(1, int(info.get("total_pages") or max_pages))
                pct_base = 80.0 if include_active else 2.0
                pct_span = 10.0 if include_active else 55.0
                self.current_run.update({
                    "stage_step": 3 if include_active else 1,
                    "phase": "listing_awards",
                    "phase_label": f"Collecte Awards {year} ({pg}/{tot_pg})",
                    "current_page": pg,
                    "total_pages": tot_pg,
                    "processed": int(info.get("cards_found") or 0),
                    "total": tot_pg * 50,
                    "current_item": info.get("current_item") or "",
                    "progress_pct": round(pct_base + (pg / tot_pg) * pct_span, 1),
                })
            elif stage == "enrich_ao_awards":
                proc = int(info.get("processed") or 0)
                tot = max(1, int(info.get("total") or 1))
                pct_base = 85.0 if include_active else 58.0
                pct_span = 5.0 if include_active else 27.0
                self.current_run.update({
                    "stage_step": 3 if include_active else 2,
                    "phase": "enrich_ao_awards",
                    "phase_label": f"OCR JAL & Détails Awards ({proc}/{tot})",
                    "processed": proc,
                    "total": tot,
                    "current_item": info.get("current_item") or "",
                    "progress_pct": round(pct_base + (proc / tot) * pct_span, 1),
                })

        client = PortalHttpClient()
        err_msg = None
        was_cancelled = False
        was_paused = False
        pause_reason = "paused_by_user"
        error_samples: List[str] = []
        checkpoint_state: Dict[str, Any] = dict(cp_loaded)
        checkpoint_state.setdefault(
            "params",
            {
                "max_pages": max_pages,
                "include_awards": include_awards,
                "year": year,
                "include_active": include_active,
                "full_backfill": full_backfill,
                "pub_window_days": pub_window_days,
                "catchup_missing": bool(catchup_missing),
            },
        )
        active_crawl_stats: Dict[str, Any] = dict(cp_loaded.get("active_crawl_stats") or {})
        awards_crawl_stats: Dict[str, Any] = {}
        ao_cards: List[Dict[str, Any]] = []
        total_aw_cards = 0
        failed_ao_pids: List[int] = list(cp_loaded.get("failed_ids") or [])
        qa_null_dl = 0
        qa_null_buyer = 0

        try:
            from sqlalchemy import select
            from src.models.tender import AoDetail, Award, Tender

            existing_ids: set[int] = set()
            all_existing_ids: set[int] = set()
            has_detail_ids: set[int] = set()
            existing_award_ids: set[int] = set()
            existing_deadlines: Dict[int, Any] = {}
            existing_statuses: Dict[int, str] = {}
            new_ao_count = 0
            updated_ao_count = 0
            ao_ingest_log: List[Dict[str, Any]] = list(cp_loaded.get("ao_ingest_log") or [])
            missing_ao_ids: List[int] = list(cp_loaded.get("missing_ao_ids") or [])
            excluded_existing_ao_ids: List[int] = list(cp_loaded.get("excluded_existing_ao_ids") or [])
            reason_breakdown: Dict[str, int] = dict(cp_loaded.get("reason_breakdown") or {})
            considered_ao_id_set: set[int] = {
                int(x)
                for x in (
                    list(cp_loaded.get("considered_ao_ids") or [])
                    + list(cp_loaded.get("discovered_ids") or [])
                    + missing_ao_ids
                    + excluded_existing_ao_ids
                    + list(processed_ids_set)
                )
                if x
            }
            batch_ingested_id_set: set[int] = {
                int(x) for x in (missing_ao_ids + excluded_existing_ao_ids) if x
            }
            ao_cutoff = ao_active_cutoff_utc()
            try:
                async with async_session_factory() as pre_session:
                    if include_active:
                        # Match db_active_ao definition cleanly (without forcing AoDetail join)
                        res_ids = await pre_session.execute(
                            select(Tender.portal_id).where(
                                Tender.source_type == "ao",
                                Tender.status == "active",
                                Tender.deadline_at >= ao_cutoff,
                            )
                        )
                        existing_ids = {int(r) for r in res_ids.scalars().all()}
                        try:
                            res_det = await pre_session.execute(select(AoDetail.tender_id))
                            has_detail_ids = {int(r) for r in res_det.scalars().all() if r is not None}
                        except Exception:
                            pass
                        try:
                            res_dl = await pre_session.execute(
                                select(Tender.portal_id, Tender.deadline_at, Tender.status).where(Tender.source_type == "ao")
                            )
                            for row in res_dl.all():
                                if isinstance(row, (tuple, list)) and len(row) >= 3:
                                    pid_r = int(row[0])
                                    all_existing_ids.add(pid_r)
                                    existing_deadlines[pid_r] = row[1]
                                    existing_statuses[pid_r] = str(row[2] or "active")
                        except Exception:
                            pass
                    if include_awards:
                        res_aw_ids = await pre_session.execute(
                            select(Award.tender_id).where(Award.compound_ref_key.ilike("AO:%")).where(Award.tender_id.isnot(None))
                        )
                        existing_award_ids = {int(r) for r in res_aw_ids.scalars().all()}
            except Exception as e:
                logger.debug(f"Could not preload existing AO ids: {e}")

            def _record_ao_ingest(
                card: Dict[str, Any],
                reason: str,
                counts_as_missing: bool,
                prev_status: Optional[str] = None,
            ) -> None:
                nonlocal new_ao_count, updated_ao_count
                pid_r = int(card.get("portal_id") or 0)
                if not pid_r:
                    return
                considered_ao_id_set.add(pid_r)
                reason_breakdown[reason] = int(reason_breakdown.get(reason) or 0) + 1
                if pid_r not in batch_ingested_id_set:
                    batch_ingested_id_set.add(pid_r)
                    if counts_as_missing:
                        new_ao_count += 1
                        missing_ao_ids.append(pid_r)
                    else:
                        updated_ao_count += 1
                        excluded_existing_ao_ids.append(pid_r)
                ao_ingest_log.append({
                    "portal_id": pid_r,
                    "reference": str(card.get("reference") or "")[:40],
                    "reason": reason,
                    "prev_status": prev_status,
                    "counted_in_missing": bool(counts_as_missing),
                    "ts": datetime.now(timezone.utc).isoformat(),
                })
                if len(ao_ingest_log) > 2000:
                    del ao_ingest_log[:-2000]
                sorted_considered = sorted(considered_ao_id_set)
                checkpoint_state["considered_ao_ids"] = sorted_considered[-1000:]
                checkpoint_state["first_ao_id"] = sorted_considered[0] if sorted_considered else None
                checkpoint_state["last_ao_id"] = sorted_considered[-1] if sorted_considered else None
                checkpoint_state["missing_ao_ids"] = missing_ao_ids[-500:]
                checkpoint_state["excluded_existing_ao_ids"] = excluded_existing_ao_ids[-500:]
                checkpoint_state["reason_breakdown"] = dict(reason_breakdown)
                checkpoint_state["ao_ingest_log"] = ao_ingest_log[-250:]
                if self.current_run is not None:
                    self.current_run["inserted_count"] = new_ao_count
                    self.current_run["updated_count"] = updated_ao_count
                    self.current_run["missing_ao_ids_count"] = len(missing_ao_ids)
                    self.current_run["excluded_existing_count"] = len(excluded_existing_ao_ids)
                    self.current_run["considered_ao_ids_count"] = len(considered_ao_id_set)
                    self.current_run["first_ao_id"] = sorted_considered[0] if sorted_considered else None
                    self.current_run["last_ao_id"] = sorted_considered[-1] if sorted_considered else None
                    self.current_run["reason_breakdown"] = dict(reason_breakdown)

            early_stop_pages = 0 if (full_backfill or pub_window_days is not None or windowed or catchup_missing) else 2
            spider = AoIngestionSpider(client)
            window_audit_report: Optional[Dict[str, Any]] = None
            catchup_handled = False

            if include_active and catchup_missing:
                cu_res = await self._run_catchup_missing_ao(
                    batch_id=batch_id,
                    spider=spider,
                    checkpoint_state=checkpoint_state,
                    processed_ids_set=processed_ids_set,
                    existing_ids=existing_ids,
                    existing_statuses=existing_statuses,
                    existing_deadlines=existing_deadlines,
                    has_detail_ids=has_detail_ids,
                    batch_ingested_id_set=batch_ingested_id_set,
                    considered_ao_id_set=considered_ao_id_set,
                    record_ao_ingest=_record_ao_ingest,
                    touch_heartbeat=_maybe_touch_db_heartbeat,
                    failed_ao_pids=failed_ao_pids,
                    error_samples=error_samples,
                    ingested_start=ingested,
                    errors_start=errors,
                    run_mono_start=run_mono_start,
                )
                ao_cards = cu_res["ao_cards"]
                active_crawl_stats = cu_res["active_crawl_stats"]
                window_audit_report = cu_res["window_audit_report"]
                ingested = cu_res["ingested"]
                errors = cu_res["errors"]
                was_paused = cu_res["was_paused"]
                pause_reason = cu_res.get("pause_reason", pause_reason)
                catchup_handled = True

            if include_active and not catchup_handled:
                # Phase 1: Discovery (skip if resuming from a completed discovery phase)
                saved_cards_raw = cp_loaded.get("discovered_cards")
                discovery_completed_cp = cp_loaded.get("discovery_completed", True)
                if resume_batch_id and isinstance(saved_cards_raw, list) and len(saved_cards_raw) > 0 and discovery_completed_cp:
                    ao_cards = [_deserialize_ao_card(c) for c in saved_cards_raw]
                    for c in ao_cards:
                        if c.get("portal_id"):
                            considered_ao_id_set.add(int(c["portal_id"]))
                    logger.info(
                        f"[AoIngestionPipeline] Resumed {batch_id}: skipped discovery, loaded "
                        f"{len(ao_cards)} discovered AO cards ({len(processed_ids_set)} already processed)."
                    )
                elif windowed and pub_window_days is None:
                    done_windows_w = set(checkpoint_state.get("done_windows") or [])
                    if self.current_run:
                        self.current_run.update({
                            "phase": "window_probe",
                            "phase_label": "Sondage & bisection des fenêtres de dates Atexo...",
                            "progress_pct": 4.0,
                        })
                    window_audit_report = await self.audit_ao_windows(
                        abort_check=lambda: self.abort_requested or self.pause_requested,
                    )
                    inc_wins = list(window_audit_report.get("incomplete_windows") or [])
                    seen_pids: set[int] = set()
                    ao_cards = [_deserialize_ao_card(c) for c in (saved_cards_raw or [])] if (resume_batch_id and isinstance(saved_cards_raw, list)) else []
                    for c in ao_cards:
                        if c.get("portal_id"):
                            seen_pids.add(int(c["portal_id"]))
                            considered_ao_id_set.add(int(c["portal_id"]))
                    total_w = max(1, len(inc_wins))
                    pages_sum = int((checkpoint_state.get("active_crawl_stats") or {}).get("pages_fetched") or 0)
                    failed_w_pages: List[str] = []
                    for w_idx, w in enumerate(inc_wins, start=1):
                        w_key = f"deadline:{w['start_date']}..{w['end_date']}"
                        if w_key in done_windows_w:
                            continue
                        ctrl_w = await self._check_control(batch_id)
                        if ctrl_w == "abort":
                            break
                        if ctrl_w == "pause" or self.pause_requested:
                            was_paused = True
                            pause_reason = "paused_by_user"
                            break
                        from datetime import date as dt_date
                        ws = dt_date.fromisoformat(w["start_date"])
                        we = dt_date.fromisoformat(w["end_date"])
                        w_pages = max(1, min(15, int(w.get("pages_needed") or 4)))
                        if self.current_run:
                            self.current_run.update({
                                "phase": "listing_ao",
                                "phase_label": f"Fenêtre {w_idx}/{total_w} : {w['start_date']} → {w['end_date']} (-{w.get('deficit', 0)} AO)",
                                "progress_pct": round(5.0 + (w_idx / total_w) * 20.0, 1),
                            })
                        w_cards = await spider.fetch_ao_window_cards(
                            ws,
                            we,
                            mode="deadline",
                            max_pages=w_pages,
                            progress_cb=_on_spider_progress,
                            known_ids=existing_ids,
                            abort_check=lambda: self.abort_requested or self.pause_requested,
                        )
                        w_stats = dict(getattr(spider, "last_prado_stats", None) or {})
                        pages_sum += int(w_stats.get("pages_fetched") or 0)
                        if w_stats.get("failed_pages"):
                            failed_w_pages.append(f"{w['start_date']}..{w['end_date']}")
                        elif not self.pause_requested and not self.abort_requested:
                            done_windows_w.add(w_key)
                        for c in w_cards:
                            pid = int(c.get("portal_id") or 0)
                            if pid:
                                considered_ao_id_set.add(pid)
                            if pid and pid not in seen_pids:
                                seen_pids.add(pid)
                                ao_cards.append(c)
                        ctrl_w_post = await self._check_control(batch_id)
                        if ctrl_w_post == "pause" or self.pause_requested:
                            was_paused = True
                            pause_reason = "paused_by_user"
                            break
                    active_crawl_stats = {
                        "pages_requested": int(window_audit_report.get("pages_to_crawl") or 0),
                        "pages_fetched": pages_sum,
                        "cards_found": len(ao_cards),
                        "portal_total": int(window_audit_report.get("total_portal_in_incomplete") or len(ao_cards)),
                        "failed_pages": failed_w_pages,
                        "stop_reason": "paused_by_user" if was_paused else "windowed_completed",
                    }
                    checkpoint_state.update({
                        "phase": "listing_ao" if was_paused else "enrich_details",
                        "discovery_completed": not was_paused and not self.abort_requested,
                        "done_windows": sorted(done_windows_w),
                        "active_crawl_stats": active_crawl_stats,
                        "window_audit": window_audit_report,
                        "discovered_cards": [_serialize_ao_card(c) for c in ao_cards],
                        "discovered_ids": [int(c["portal_id"]) for c in ao_cards if c.get("portal_id")],
                        "considered_ao_ids": sorted(considered_ao_id_set)[-1000:],
                        "processed_ids": sorted(processed_ids_set),
                        "failed_ids": failed_ao_pids,
                        "total_items": len(ao_cards),
                        "ingested": ingested,
                        "errors": errors,
                    })
                    try:
                        async with async_session_factory() as cp_sess:
                            await IngestionCoordinator.save_batch_checkpoint(
                                cp_sess,
                                batch_id,
                                checkpoint_state,
                                progress_pct=25,
                                current_phase="listing_ao" if was_paused else "enrich_details",
                                current_step=f"Phase 1 fenêtrée : {len(ao_cards)} AO découverts ({len(inc_wins)} plage(s))",
                                pages_completed=pages_sum,
                            )
                            await cp_sess.commit()
                    except Exception:
                        pass
                else:
                    prior_cards: List[Dict[str, Any]] = []
                    prior_seen: set[int] = set()
                    if resume_batch_id and isinstance(saved_cards_raw, list) and saved_cards_raw:
                        prior_cards = [_deserialize_ao_card(c) for c in saved_cards_raw]
                        prior_seen = {int(c["portal_id"]) for c in prior_cards if c.get("portal_id")}
                        considered_ao_id_set.update(prior_seen)
                    fresh_cards = await spider.discover_active_ao_cards(
                        max_pages=max_pages,
                        progress_cb=_on_spider_progress,
                        known_ids=existing_ids,
                        abort_check=lambda: self.abort_requested or self.pause_requested,
                        early_stop_pages=early_stop_pages,
                        pub_window_days=pub_window_days,
                    )
                    if prior_cards:
                        ao_cards = list(prior_cards)
                        for c in fresh_cards:
                            pid_f = int(c.get("portal_id") or 0)
                            if pid_f and pid_f not in prior_seen:
                                prior_seen.add(pid_f)
                                ao_cards.append(c)
                    else:
                        ao_cards = fresh_cards
                    for c in ao_cards:
                        if c.get("portal_id"):
                            considered_ao_id_set.add(int(c["portal_id"]))
                    active_crawl_stats = dict(getattr(spider, "last_active_stats", None) or {})
                    ctrl_disc = await self._check_control(batch_id)
                    if ctrl_disc == "pause" or self.pause_requested:
                        was_paused = True
                        pause_reason = "paused_by_user"
                    # Strip heavy raw HTML logs before JSONB checkpoint serialization
                    stats_compact = {k: v for k, v in active_crawl_stats.items() if k != "raw_logs"}
                    checkpoint_state.update({
                        "phase": "listing_ao" if was_paused else "enrich_details",
                        "discovery_completed": not was_paused and not self.abort_requested,
                        "resume_page": int(stats_compact.get("pages_fetched") or 0) + 1,
                        "active_crawl_stats": stats_compact,
                        "discovered_cards": [_serialize_ao_card(c) for c in ao_cards],
                        "discovered_ids": [int(c["portal_id"]) for c in ao_cards if c.get("portal_id")],
                        "considered_ao_ids": sorted(considered_ao_id_set)[-1000:],
                        "processed_ids": sorted(processed_ids_set),
                        "failed_ids": failed_ao_pids,
                        "total_items": len(ao_cards),
                        "ingested": ingested,
                        "errors": errors,
                    })
                    try:
                        async with async_session_factory() as cp_sess:
                            await IngestionCoordinator.save_batch_checkpoint(
                                cp_sess,
                                batch_id,
                                checkpoint_state,
                                progress_pct=25,
                                current_phase="listing_ao" if was_paused else "enrich_details",
                                current_step=f"Phase 1 terminée : {len(ao_cards)} AO découverts",
                                pages_completed=int(stats_compact.get("pages_fetched") or 0),
                                cards_scraped=len(ao_cards),
                                event_message=f"Découverte terminée : {len(ao_cards)} AO recensés ({stats_compact.get('pages_fetched', 0)} pages)",
                            )
                            await cp_sess.commit()
                    except Exception as e_cp:
                        logger.debug(f"[AoIngestionPipeline] Post-discovery checkpoint skipped: {e_cp}")

                if active_crawl_stats.get("stop_reason") in ("initial_get_failed", "initial_post_failed", "postback_failed", "duplicate_page"):
                    errors += 1
                    pf = active_crawl_stats.get("pages_fetched", 0)
                    reason = active_crawl_stats.get("stop_reason")
                    detail = active_crawl_stats.get("detail") or ""
                    if len(error_samples) < 3:
                        error_samples.append(f"Pagination AO arrêtée p.{pf}/{max_pages} ({reason}: {detail})"[:140])
                    try:
                        async with async_session_factory() as rq_sess:
                            await IngestionCoordinator.enqueue_retry_unit(
                                rq_sess,
                                source_type="ao",
                                unit_type="page",
                                unit_key=f"ao_active_p{pf + 1}",
                                params={"page": pf + 1, "max_pages": max_pages, "pub_window_days": pub_window_days},
                                reason=str(reason),
                                last_error=detail[:400],
                            )
                            await rq_sess.commit()
                    except Exception:
                        pass

                # Persist deduplicated listing RawIngestionLog snapshots (G4)
                if active_crawl_stats.get("raw_logs"):
                    try:
                        from src.models.raw import RawIngestionLog
                        async with async_session_factory() as rl_sess:
                            for r_meta in active_crawl_stats["raw_logs"]:
                                dup = (
                                    await rl_sess.execute(
                                        select(RawIngestionLog.id).where(RawIngestionLog.content_hash == r_meta["content_hash"]).limit(1)
                                    )
                                ).scalar_one_or_none()
                                if dup is None:
                                    rl_sess.add(
                                        RawIngestionLog(
                                            source_url=str(r_meta.get("source_url") or "")[:1000],
                                            portal_id=None,
                                            page_type=str(r_meta.get("page_type") or "ao_listing")[:32],
                                            http_status=200,
                                            html_content=str(r_meta.get("html_content") or ""),
                                            content_hash=str(r_meta["content_hash"]),
                                            scraper_version="2.0.0",
                                        )
                                    )
                            await rl_sess.commit()
                    except Exception as e_rl:
                        logger.debug(f"[AoIngestionPipeline] Listing raw log skipped: {e_rl}")

                def _needs_ao_upsert(card: Dict[str, Any]) -> bool:
                    pid = int(card.get("portal_id", 0))
                    if pid in processed_ids_set:
                        return False
                    if pid not in existing_ids:
                        return True
                    old_dl = existing_deadlines.get(pid)
                    new_dl = card.get("deadline_at")
                    return self._deadlines_materially_differ(old_dl, new_dl)

                pending_cards = [c for c in ao_cards if _needs_ao_upsert(c)]
                skipped_existing = len(ao_cards) - len(pending_cards)
                if self.current_run:
                    self.current_run["skipped_existing"] = skipped_existing
                    self.current_run["cards_discovered"] = len(ao_cards)
                _push_ao_event(
                    "discovery",
                    f"Découverte AO : {len(ao_cards)} cartes portail → {len(pending_cards)} nouveaux, {skipped_existing} déjà en base",
                    level="info",
                )
                if skipped_existing > 0:
                    logger.info(
                        f"[AoIngestionPipeline] Skipped {skipped_existing} existing/checkpointed AO(s); "
                        f"enriching & upserting {len(pending_cards)} AO(s) in committed chunks."
                    )

                total_pending = len(pending_cards)
                upsert_end_pct = 80.0 if include_awards else 95.0
                chunk_size = 10
                sem_detail = asyncio.Semaphore(2)
                chunk_start_mono = time.monotonic()
                session_done = 0

                if not was_paused and not self.abort_requested:
                    _offsets = range(0, total_pending, chunk_size)
                else:
                    _offsets = range(0)
                if False:
                    pass
                for offset in _offsets:
                    ctrl = await self._check_control(batch_id)
                    if ctrl == "abort":
                        break
                    if ctrl == "pause":
                        was_paused = True
                        pause_reason = "paused_by_user"
                        break

                    chunk = pending_cards[offset : offset + chunk_size]

                    async def _fetch_one(c: Dict[str, Any]) -> Dict[str, Any]:
                        async with sem_detail:
                            return await spider.fetch_ao_card_detail(c)

                    enriched_chunk = list(await asyncio.gather(*[_fetch_one(c) for c in chunk]))

                    async with async_session_factory() as session:
                        svc = AoIngestionService(session)
                        for idx_in_chunk, card in enumerate(enriched_chunk):
                            global_idx = offset + idx_in_chunk + 1
                            next_card = (
                                pending_cards[offset + idx_in_chunk + 1]
                                if (offset + idx_in_chunk + 1) < total_pending
                                else None
                            )
                            if self.current_run:
                                self.current_run["stage_step"] = 2
                                self.current_run["current_item"] = f"#{card.get('portal_id')} • {str(card.get('title', ''))[:70]}"
                                self.current_run["remaining_count"] = max(0, total_pending - global_idx)
                                self.current_run["next_waiting_summary"] = (
                                    f"#{next_card.get('portal_id')} (Prochain) • {next_card.get('buyer_name', '')}"
                                    if next_card
                                    else (f"Collecte Awards {year}..." if include_awards else "Réconciliation & Scoring...")
                                )
                            try:
                                if not card.get("deadline_at"):
                                    qa_null_dl += 1
                                if not card.get("buyer_name"):
                                    qa_null_buyer += 1
                                pid_ok = int(card.get("portal_id") or 0)
                                reason, counts_as_new = self._classify_ao_ingest_reason(
                                    pid=pid_ok,
                                    card=card,
                                    existing_statuses=existing_statuses,
                                    existing_deadlines=existing_deadlines,
                                    has_detail_ids=has_detail_ids,
                                    batch_ingested_ids=batch_ingested_id_set,
                                )
                                prev_st = existing_statuses.get(pid_ok)
                                await svc.upsert_ao(card, batch_id=batch_id)
                                await session.commit()
                                _record_ao_ingest(card, reason, counts_as_new, prev_status=prev_st)
                                if counts_as_new:
                                    ingested += 1
                                    if pid_ok:
                                        all_existing_ids.add(pid_ok)
                                if pid_ok:
                                    existing_statuses[pid_ok] = str(card.get("status") or "active")
                                    existing_deadlines[pid_ok] = card.get("deadline_at")
                                    has_detail_ids.add(pid_ok)
                                    processed_ids_set.add(pid_ok)
                                    existing_ids.add(pid_ok)
                                if self.current_run:
                                    lots_n = len(card.get("lots") or []) or 1
                                    self.current_run["inserted_count"] = new_ao_count
                                    self.current_run["updated_count"] = updated_ao_count
                                    self.current_run["missing_ao_ids_count"] = len(missing_ao_ids)
                                    self.current_run["excluded_existing_count"] = len(excluded_existing_ao_ids)
                                    self.current_run["reason_breakdown"] = dict(reason_breakdown)
                                    self.current_run["last_loaded_summary"] = (
                                        f"#{card.get('portal_id')} ({reason}) • {lots_n} lot(s) • {card.get('buyer_name', '')}"
                                    )
                                    reason_label_map = {
                                        "new_missing": "MANQUANT +1",
                                        "deadline_amended": "DÉJÀ EN BASE (Date modifiée · hors décompte)",
                                        "missing_detail": "DÉJÀ EN BASE (Détail manquant · hors décompte)",
                                        "existing_refresh": "DÉJÀ EN BASE (MàJ · hors décompte)",
                                        "already_ingested_in_batch": "DÉJÀ TRAITÉ DANS CE LOT (hors décompte)",
                                    }
                                    r_lbl = reason_label_map.get(
                                        reason,
                                        f"DÉJÀ EN BASE ({reason} · hors décompte)" if not counts_as_new else reason,
                                    )
                                    _push_ao_event(
                                        "missing_found" if counts_as_new else "existing_sync",
                                        f"✓ AO #{pid_ok} [{r_lbl}] {card.get('reference') or ''} — {str(card.get('title') or '')[:48]}",
                                        level="success" if counts_as_new else "info",
                                        portal_id=pid_ok,
                                    )
                            except Exception as e:
                                await session.rollback()
                                errors += 1
                                pid_fail = int(card.get("portal_id") or 0)
                                _push_ao_event(
                                    "error",
                                    f"✕ Échec AO #{pid_fail or '?'} : {str(e)[:120]} → File Zero-Perte",
                                    level="error",
                                    portal_id=pid_fail or None,
                                )
                                pid_fail = int(card.get("portal_id") or 0)
                                if pid_fail and pid_fail not in failed_ao_pids:
                                    failed_ao_pids.append(pid_fail)
                                if len(error_samples) < 3:
                                    error_samples.append(f"AO #{card.get('portal_id')}: {str(e)[:120]}")
                                logger.warning(f"AO upsert failed for #{card.get('portal_id')}: {e}")

                            session_done += 1
                            elapsed_min = max(0.05, (time.monotonic() - chunk_start_mono) / 60.0)
                            rate_per_min = round(session_done / elapsed_min, 1)
                            rem_items = max(0, total_pending - global_idx)
                            eta_sec = int((rem_items / rate_per_min) * 60) if rate_per_min > 0 and rem_items > 0 else 0
                            pct_now = round(25.0 + (global_idx / max(1, total_pending)) * (upsert_end_pct - 25.0), 1)
                            if self.current_run:
                                self.current_run.update({
                                    "stage_step": 2,
                                    "phase": "upsert_ao",
                                    "phase_label": f"Phase 2 : Détails & Enregistrement AO {global_idx}/{max(1, total_pending)} ({skipped_existing} déjà OK)",
                                    "processed": global_idx,
                                    "total": total_pending,
                                    "ingested": ingested,
                                    "errors": errors,
                                    "throughput_per_min": rate_per_min,
                                    "eta_seconds": eta_sec,
                                    "progress_pct": pct_now,
                                })

                        # Flush durable checkpoint after each committed 10-card chunk
                        checkpoint_state.update({
                            "phase": "upsert_ao",
                            "processed_ids": sorted(processed_ids_set),
                            "failed_ids": failed_ao_pids,
                            "total_items": total_pending + skipped_existing,
                            "ingested": ingested,
                            "errors": errors,
                            "missing_ao_ids": missing_ao_ids[-500:],
                            "excluded_existing_ao_ids": excluded_existing_ao_ids[-500:],
                            "reason_breakdown": dict(reason_breakdown),
                            "ao_ingest_log": ao_ingest_log[-250:],
                        })
                        try:
                            await IngestionCoordinator.save_batch_checkpoint(
                                session,
                                batch_id,
                                checkpoint_state,
                                progress_pct=int(self.current_run["progress_pct"]) if self.current_run else 50,
                                current_phase="upsert_ao",
                                current_step=self.current_run["phase_label"] if self.current_run else None,
                                tenders_ingested=ingested,
                                errors_count=errors,
                                event_message=f"Checkpoint chunk : {ingested} AO enregistrés ({max(0, total_pending - (offset + len(chunk)))} restants)",
                            )
                            await session.commit()
                            if self.current_run:
                                self.current_run["last_checkpoint_at"] = datetime.now(timezone.utc).isoformat()
                        except Exception:
                            await session.rollback()

                if total_pending == 0 and self.current_run:
                    self.current_run.update({
                        "stage_step": 2,
                        "phase": "upsert_ao",
                        "phase_label": f"Phase 2 : 0 nouvel AO ({skipped_existing} déjà en base)",
                        "processed": 0,
                        "total": 0,
                        "progress_pct": upsert_end_pct,
                    })

                # Automatic binary-search escalation: if normal full scan couldn't find new items
                # while portal reports more active AOs than DB holds, locate & catch up automatically.
                portal_tot_seen = int(active_crawl_stats.get("portal_total") or 0)
                if (
                    full_backfill
                    and pub_window_days is None
                    and total_pending == 0
                    and portal_tot_seen > len(existing_ids)
                    and not self.abort_requested
                    and not was_paused
                ):
                    logger.info(
                        f"[AoIngestionPipeline] Auto-escalating to binary catch-up: "
                        f"portal_total={portal_tot_seen} > db_active={len(existing_ids)}"
                    )
                    catchup_missing = True
                    if isinstance(checkpoint_state.get("params"), dict):
                        checkpoint_state["params"]["catchup_missing"] = True
                    checkpoint_state["missing_only"] = True
                    if self.current_run:
                        self.current_run["catchup_missing"] = True
                        self.current_run["missing_only"] = True
                    cu_res = await self._run_catchup_missing_ao(
                        batch_id=batch_id,
                        spider=spider,
                        checkpoint_state=checkpoint_state,
                        processed_ids_set=processed_ids_set,
                        existing_ids=existing_ids,
                        existing_statuses=existing_statuses,
                        existing_deadlines=existing_deadlines,
                        has_detail_ids=has_detail_ids,
                        batch_ingested_id_set=batch_ingested_id_set,
                        considered_ao_id_set=considered_ao_id_set,
                        record_ao_ingest=_record_ao_ingest,
                        touch_heartbeat=_maybe_touch_db_heartbeat,
                        failed_ao_pids=failed_ao_pids,
                        error_samples=error_samples,
                        ingested_start=ingested,
                        errors_start=errors,
                        run_mono_start=run_mono_start,
                    )
                    ao_cards = cu_res["ao_cards"] or ao_cards
                    ingested = cu_res["ingested"]
                    errors = cu_res["errors"]
                    was_paused = cu_res["was_paused"]
                    pause_reason = cu_res.get("pause_reason", pause_reason)

            if include_awards and not self.abort_requested and not was_paused:
                aw_cards = await spider.fetch_ao_awards(
                    max_pages=max_pages,
                    year=year,
                    progress_cb=_on_spider_progress,
                    skip_award_ids=existing_award_ids,
                    abort_check=lambda: self.abort_requested,
                    enrich_details=True,
                    early_stop_pages=early_stop_pages,
                )
                awards_crawl_stats = dict(getattr(spider, "last_awards_stats", None) or {})
                if awards_crawl_stats.get("stop_reason") in ("initial_get_failed", "postback_failed", "duplicate_page"):
                    errors += 1
                    pf_aw = awards_crawl_stats.get("pages_fetched", 0)
                    reason_aw = awards_crawl_stats.get("stop_reason")
                    detail_aw = awards_crawl_stats.get("detail") or ""
                    if len(error_samples) < 3:
                        error_samples.append(f"Pagination Awards AO arrêtée p.{pf_aw}/{max_pages} ({reason_aw}: {detail_aw})"[:140])
                total_aw_cards = len(aw_cards)
                async with async_session_factory() as aw_session:
                    aw_svc = AoIngestionService(aw_session)
                    for idx_aw, aw_card in enumerate(aw_cards, start=1):
                        if self.abort_requested:
                            break
                        try:
                            await aw_svc.upsert_ao_award(aw_card)
                            await aw_session.commit()
                            awards_ingested += 1
                        except Exception as e_aw:
                            await aw_session.rollback()
                            errors += 1
                            if len(error_samples) < 3:
                                error_samples.append(f"Award #{aw_card.get('portal_id')}: {str(e_aw)[:120]}")
                            logger.warning(f"AO award upsert failed for #{aw_card.get('portal_id')}: {e_aw}")
                        if self.current_run:
                            pct_base = 90.0 if include_active else 85.0
                            pct_span = 5.0 if include_active else 12.0
                            self.current_run.update({
                                "phase": "upsert_awards",
                                "phase_label": f"Enregistrement Awards {year} ({idx_aw}/{max(1, total_aw_cards)})",
                                "processed": idx_aw,
                                "total": total_aw_cards,
                                "current_item": f"{aw_card.get('reference', '')} — {str(aw_card.get('title', ''))[:70]}",
                                "awards_ingested": awards_ingested,
                                "errors": errors,
                                "progress_pct": round(pct_base + (idx_aw / max(1, total_aw_cards)) * pct_span, 1),
                            })

            if ingested > 0:
                if self.current_run:
                    self.current_run.update({
                        "phase": "ai_scoring",
                        "phase_label": "Scoring IA des AO ingérés",
                        "progress_pct": 97.0,
                    })
                try:
                    from src.engine.ai_matching_agent import ai_matching_agent
                    async with async_session_factory() as score_sess:
                        for prof_slug in ("special_ai_hybrid", "software_data"):
                            await ai_matching_agent.sync_avis_diagnoses_to_db(
                                session=score_sess,
                                profile_name=prof_slug,
                                limit=500,
                                force_refresh=False,
                            )
                except Exception as e_sc:
                    logger.debug(f"Post-AO AI scoring deferred: {e_sc}")
                try:
                    from src.core.redis_bus import QUEUE_FAST, enqueue_job
                    await enqueue_job("task_evaluate_notifications", queue_name=QUEUE_FAST, hours_lookback=24)
                except Exception:
                    pass
        except asyncio.CancelledError:
            was_cancelled = True
            was_paused = True
            pause_reason = "server_restart"
            err_msg = "Cycle AO mis en pause automatiquement (redémarrage ou arrêt worker) — prêt à continuer."
            logger.warning("[AoIngestionPipeline] Run cancelled mid-flight; checkpoint preserved.")
        except Exception as e_fatal:
            err_msg = str(e_fatal)
            logger.error(f"[AoIngestionPipeline] Fatal error: {e_fatal}", exc_info=True)
        finally:
            await client.close()
            self.is_running = False
            await clear_batch_control("ao")

            try:
                from src.api.routes.feed import invalidate_feed_cache
                invalidate_feed_cache()
            except Exception:
                pass

            for _c_seen in ao_cards:
                if _c_seen.get("portal_id"):
                    considered_ao_id_set.add(int(_c_seen["portal_id"]))
            all_considered_ao_ids = sorted(
                pid_c
                for pid_c in (
                    considered_ao_id_set
                    | processed_ids_set
                    | {int(x) for x in (missing_ao_ids + excluded_existing_ao_ids) if x}
                )
                if pid_c > 0
            )
            first_ao_id = all_considered_ao_ids[0] if all_considered_ao_ids else None
            last_ao_id = all_considered_ao_ids[-1] if all_considered_ao_ids else None
            checkpoint_state.update({
                "phase": str((self.current_run or {}).get("phase") or checkpoint_state.get("phase") or ("catchup_missing" if catchup_missing else "listing_ao")),
                "processed_ids": sorted(processed_ids_set),
                "failed_ids": failed_ao_pids,
                "considered_ao_ids": all_considered_ao_ids[-1000:],
                "first_ao_id": first_ao_id,
                "last_ao_id": last_ao_id,
                "ingested": ingested,
                "errors": errors,
                "missing_only": bool(catchup_missing),
                "missing_target": int((self.current_run or {}).get("missing_target") or checkpoint_state.get("missing_target") or 0),
                "missing_reached": int((self.current_run or {}).get("missing_reached") or checkpoint_state.get("missing_reached") or 0),
                "missing_achievement_pct": float((self.current_run or {}).get("missing_achievement_pct") or checkpoint_state.get("missing_achievement_pct") or 0.0),
                "progress_pct": float((self.current_run or {}).get("progress_pct") or checkpoint_state.get("progress_pct") or 0.0),
                "missing_ao_ids": missing_ao_ids[-500:],
                "excluded_existing_ao_ids": excluded_existing_ao_ids[-500:],
                "reason_breakdown": dict(reason_breakdown),
                "ao_ingest_log": ao_ingest_log[-250:],
                "events_log": list((self.current_run or {}).get("events_log") or [])[:50],
            })

            if was_paused or was_cancelled:
                run_status = "paused"
                try:
                    async with async_session_factory() as p_sess:
                        await IngestionCoordinator.mark_batch_paused(
                            p_sess,
                            batch_id,
                            checkpoint_data=checkpoint_state,
                            reason=pause_reason,
                            auto_resume=effective_auto_resume,
                            step_message=err_msg or f"Lot AO mis en pause ({ingested} AO enregistrés)",
                        )
                        await p_sess.commit()
                except Exception:
                    pass
            elif self.abort_requested:
                run_status = "aborted"
                if not err_msg:
                    err_msg = "Cycle AO arrêté manuellement avant la fin."
            elif err_msg or (errors > 0 and ingested == 0 and awards_ingested == 0):
                run_status = "failed"
            elif errors > 0:
                run_status = "partial"
            else:
                run_status = "completed"

            combined_err = err_msg or (" | ".join(error_samples) if error_samples else None)
            pages_fetched = int((active_crawl_stats.get("pages_fetched") if include_active else awards_crawl_stats.get("pages_fetched")) or 0)
            crawl_stop_reason = active_crawl_stats.get("stop_reason") if include_active else awards_crawl_stats.get("stop_reason")
            portal_tot_ao = int(active_crawl_stats.get("portal_total") or 0)
            cards_discovered = len({int(c.get("portal_id", 0)) for c in ao_cards if c.get("portal_id")}) if include_active else total_aw_cards if include_awards else 0

            from src.ingestion.coordinator import IngestionCoordinator
            if failed_ao_pids:
                try:
                    async with async_session_factory() as rq_sess:
                        await IngestionCoordinator.enqueue_retry_items(
                            rq_sess, failed_ao_pids, source_type="ao", reason="ao_upsert_error", last_error=combined_err
                        )
                        await rq_sess.commit()
                except Exception:
                    pass

            is_full_ao_scan = bool(include_active and full_backfill and pub_window_days is None and not windowed and not catchup_missing)
            eff_pages_fetched = pages_fetched if pages_fetched > 0 else (1 if ao_cards and active_crawl_stats.get("stop_reason") in (None, "completed") else 0)
            eff_pages_req = int(active_crawl_stats.get("pages_requested") or eff_pages_fetched or max_pages) if include_active else max_pages
            gate = IngestionCoordinator.evaluate_completeness_gate(
                portal_total=portal_tot_ao,
                unique_discovered=cards_discovered,
                pages_requested=eff_pages_req,
                pages_succeeded=eff_pages_fetched if include_active else pages_fetched,
                failed_items_queued=len(failed_ao_pids),
                failed_pages_queued=len(active_crawl_stats.get("failed_pages") or []),
                is_full_scan=is_full_ao_scan,
            )
            if (
                run_status not in ("paused", "aborted", "failed")
                and is_full_ao_scan
                and gate["passed"]
                and ao_cards
                and portal_tot_ao > 0
                and len({int(c["portal_id"]) for c in ao_cards if c.get("portal_id")}) >= int(portal_tot_ao * 0.98)
            ):
                try:
                    from sqlalchemy import update as sql_update
                    from src.models.tender import Tender
                    seen_ao_ids = list({int(c["portal_id"]) for c in ao_cards if c.get("portal_id")})
                    now_ao_utc = datetime.now(timezone.utc)
                    async with async_session_factory() as rec_sess:
                        db_ao_active = set(
                            (
                                await rec_sess.execute(
                                    select(Tender.portal_id).where(
                                        Tender.source_type == "ao",
                                        Tender.status == "active",
                                        Tender.deadline_at > now_ao_utc,
                                    )
                                )
                            ).scalars().all()
                        )
                        disappeared_ao = sorted(db_ao_active - set(seen_ao_ids))
                        if seen_ao_ids:
                            await rec_sess.execute(
                                sql_update(Tender)
                                .where(Tender.portal_id.in_(seen_ao_ids))
                                .values(last_seen_on_portal_at=now_ao_utc, missing_scan_strikes=0)
                            )
                        if disappeared_ao:
                            await rec_sess.execute(
                                sql_update(Tender)
                                .where(Tender.portal_id.in_(disappeared_ao))
                                .values(missing_scan_strikes=Tender.missing_scan_strikes + 1)
                            )
                            await rec_sess.execute(
                                sql_update(Tender)
                                .where(
                                    Tender.portal_id.in_(disappeared_ao),
                                    Tender.status == "active",
                                    Tender.missing_scan_strikes >= 2,
                                )
                                .values(status="withdrawn")
                            )
                        await rec_sess.commit()
                except Exception as e_ao_disp:
                    logger.debug(f"[AoIngestionPipeline] Disappearance reconciliation deferred: {e_ao_disp}")

            if run_status == "completed" and is_full_ao_scan and not gate["passed"]:
                run_status = "incomplete"
            if catchup_missing and run_status == "completed":
                still_rem = int((self.current_run or {}).get("still_missing_after") or 0)
                if still_rem > 0 and (self.current_run or {}).get("missing_reached", 0) == 0:
                    run_status = "incomplete"

            run_summary = {
                "batch_id": batch_id,
                "domain": "ao",
                "started_at": started_at,
                "finished_at": None if run_status == "paused" else datetime.now(timezone.utc).isoformat(),
                "paused_at": datetime.now(timezone.utc).isoformat() if run_status == "paused" else None,
                "max_pages": max_pages,
                "pages_fetched": pages_fetched,
                "cards_discovered": cards_discovered or len(all_considered_ao_ids),
                "first_ao_id": first_ao_id,
                "last_ao_id": last_ao_id,
                "first_bdc_id": first_ao_id,
                "last_bdc_id": last_ao_id,
                "phase": str((self.current_run or {}).get("phase") or run_status),
                "phase_label": (self.current_run or {}).get("phase_label") or (err_msg if run_status == "paused" else None),
                "progress_pct": (
                    float((self.current_run or {}).get("progress_pct") or checkpoint_state.get("progress_pct") or 0.0)
                    if run_status == "paused"
                    else 100.0
                ),
                "crawl_stop_reason": pause_reason if run_status == "paused" else crawl_stop_reason,
                "completeness_ratio": gate["completeness_ratio"],
                "reconciliation_summary": {
                    **gate,
                    "qa_null_deadlines": qa_null_dl,
                    "qa_null_buyers": qa_null_buyer,
                    "first_ao_id": first_ao_id,
                    "last_ao_id": last_ao_id,
                    "considered_ao_ids": all_considered_ao_ids[-500:],
                    "considered_ao_ids_count": len(all_considered_ao_ids),
                    "missing_ao_ids": missing_ao_ids[:500],
                    "excluded_existing_ao_ids": excluded_existing_ao_ids[:500],
                    "missing_ao_ids_count": len(missing_ao_ids),
                    "excluded_existing_count": len(excluded_existing_ao_ids),
                    "reason_breakdown": reason_breakdown,
                    "ao_ingest_log": ao_ingest_log[-250:],
                },
                "resume_eligible": bool(
                    run_status in ("paused", "incomplete")
                    and (
                        checkpoint_state.get("discovered_cards")
                        or checkpoint_state.get("done_windows")
                        or checkpoint_state.get("processed_ids")
                        or catchup_missing
                        or run_status == "paused"
                    )
                ),
                "auto_resume": effective_auto_resume,
                "include_awards": include_awards,
                "windowed": windowed or catchup_missing,
                "window_audit": window_audit_report,
                "triggered_by": triggered_by,
                "status": run_status,
                "ingested": ingested,
                "inserted_count": new_ao_count,
                "updated_count": updated_ao_count,
                "awards_ingested": awards_ingested,
                "missing_only": bool(catchup_missing),
                "missing_target": int((self.current_run or {}).get("missing_target") or 0),
                "missing_reached": int((self.current_run or {}).get("missing_reached") or 0),
                "missing_achievement_pct": float((self.current_run or {}).get("missing_achievement_pct") or 0.0),
                "errors": errors,
                "error_message": combined_err,
                "skipped_existing": int((self.current_run or {}).get("skipped_existing") or 0),
                "events_log": list((self.current_run or {}).get("events_log") or [])[:50],
            }
            self.current_run = None
            self._persist_history(new_entry=run_summary)
            await self._save_ao_batch_to_db(run_summary)
            await self._invalidate_audit_cache()
            try:
                from src.ingestion.coverage import record_source_coverage
                async with async_session_factory() as cov_sess:
                    await record_source_coverage(
                        cov_sess,
                        source_family="ao_notices",
                        fiscal_year=datetime.now(timezone.utc).year,
                        pages_fetched=1 if ingested > 0 else 0,
                        pages_failed=int(errors or 0),
                        records_collected=int(ingested or 0),
                        coverage_status="partial" if (windowed or catchup_missing or errors > 0) else "complete",
                    )
                    if include_awards:
                        await record_source_coverage(
                            cov_sess,
                            source_family="ao_results",
                            fiscal_year=datetime.now(timezone.utc).year,
                            pages_fetched=1 if awards_ingested > 0 else 0,
                            pages_failed=int(errors or 0),
                            records_collected=int(awards_ingested or 0),
                            coverage_status="partial" if (windowed or catchup_missing or errors > 0) else "complete",
                        )
                    await cov_sess.commit()
            except Exception:
                pass

        if was_cancelled:
            raise asyncio.CancelledError()

        logger.info(f"[AoIngestionPipeline] Finished ({run_status}): ingested={ingested}, awards={awards_ingested}, errors={errors}")
        return run_summary

    async def _run_catchup_missing_ao(
        self,
        *,
        batch_id: str,
        spider: AoIngestionSpider,
        checkpoint_state: Dict[str, Any],
        processed_ids_set: set[int],
        existing_ids: set[int],
        existing_statuses: Optional[Dict[int, str]] = None,
        existing_deadlines: Optional[Dict[int, Any]] = None,
        has_detail_ids: Optional[set[int]] = None,
        batch_ingested_id_set: Optional[set[int]] = None,
        considered_ao_id_set: Optional[set[int]] = None,
        record_ao_ingest: Optional[Any] = None,
        touch_heartbeat: Optional[Any] = None,
        failed_ao_pids: List[int],
        error_samples: List[str],
        ingested_start: int,
        errors_start: int,
        run_mono_start: float,
    ) -> Dict[str, Any]:
        """
        4-stage guaranteed convergence sweep for reaching 100% of missing active AOs.
        Progress (%) is strictly measured against `missing_target` (`missing_reached / missing_target * 100`).
        """
        from datetime import date as dt_date
        from sqlalchemy import func, select
        from src.ingestion.ao.service import AoIngestionService
        from src.ingestion.coordinator import IngestionCoordinator
        from src.models.tender import Tender

        ingested = ingested_start
        errors = errors_start
        was_paused = False
        pause_reason = "paused_by_user"
        ao_cards: List[Dict[str, Any]] = []
        seen_card_pids: set[int] = set()
        done_windows: set[str] = set(checkpoint_state.get("done_windows") or [])
        pages_sum = int((checkpoint_state.get("active_crawl_stats") or {}).get("pages_fetched") or 0)
        failed_windows: List[str] = []
        local_statuses = existing_statuses if existing_statuses is not None else {}
        local_deadlines = existing_deadlines if existing_deadlines is not None else {}
        local_details = has_detail_ids if has_detail_ids is not None else set()
        local_batch_seen = batch_ingested_id_set if batch_ingested_id_set is not None else set()
        local_considered = (
            considered_ao_id_set
            if considered_ao_id_set is not None
            else {int(x) for x in (checkpoint_state.get("considered_ao_ids") or []) if x}
        )

        async def _count_db_active_ao() -> int:
            try:
                ao_cutoff = ao_active_cutoff_utc()
                async with async_session_factory() as sess:
                    val = (
                        await sess.execute(
                            select(func.count(Tender.portal_id)).where(
                                Tender.source_type == "ao",
                                Tender.status == "active",
                                Tender.deadline_at >= ao_cutoff,
                            )
                        )
                    ).scalar()
                    return int(val or 0)
            except Exception:
                return len(existing_ids)

        try:
            heal_pre = await self.heal_and_diagnose_ao_status(apply_heal=True)
            if int(heal_pre.get("total_healed") or 0) > 0:
                async with async_session_factory() as h_sess:
                    now_h = datetime.now(timezone.utc)
                    res_h_ids = await h_sess.execute(
                        select(Tender.portal_id).where(
                            Tender.source_type == "ao",
                            Tender.status == "active",
                            Tender.deadline_at > now_h,
                        )
                    )
                    healed_active_pids = [int(r) for r in res_h_ids.scalars().all()]
                    existing_ids.update(healed_active_pids)
                    for hp in healed_active_pids:
                        local_statuses[hp] = "active"
                if self.current_run is not None:
                    ev = list(self.current_run.get("events_log") or [])
                    ev.insert(0, {
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "type": "heal",
                        "level": "success",
                        "message": f"⚡ Auto-réparation DB : +{heal_pre['total_healed']} AO actifs restaurés instantanément",
                    })
                    self.current_run["events_log"] = ev[:50]
        except Exception as e_heal:
            logger.debug(f"[AoIngestionPipeline] Pre-catchup DB heal skipped: {e_heal}")

        db_initial = max(len(existing_ids), await _count_db_active_ao())
        portal_total = await spider.probe_portal_total_active()
        missing_target = int(
            checkpoint_state.get("missing_target")
            or (max(1, portal_total - db_initial) if portal_total is not None else 1)
        )
        missing_reached = int(checkpoint_state.get("missing_reached") or 0)

        def _sync_progress_ui(
            phase_text: str,
            current_item: str = "",
            force_full: bool = False,
            *,
            stage_step: Optional[int] = None,
            current_page: Optional[int] = None,
            total_pages: Optional[int] = None,
            active_window: Optional[str] = None,
        ) -> float:
            pct = 100.0 if force_full else round(min(100.0, (missing_reached / max(1, missing_target)) * 100.0), 1)
            elapsed_min = max(0.05, (time.monotonic() - run_mono_start) / 60.0)
            rate_per_min = round(missing_reached / elapsed_min, 1)
            rem = max(0, missing_target - missing_reached)
            eta_sec = int((rem / rate_per_min) * 60) if rate_per_min > 0 and rem > 0 else 0
            now_hb = datetime.now(timezone.utc).isoformat()
            if self.current_run:
                upd: Dict[str, Any] = {
                    "phase": "catchup_missing",
                    "missing_only": True,
                    "missing_target": missing_target,
                    "missing_reached": missing_reached,
                    "missing_achievement_pct": pct,
                    "progress_pct": pct,
                    "processed": missing_reached,
                    "total": missing_target,
                    "remaining_count": rem,
                    "ingested": ingested,
                    "errors": errors,
                    "throughput_per_min": rate_per_min,
                    "eta_seconds": eta_sec,
                    "heartbeat_at": now_hb,
                    "updated_at": now_hb,
                    "pages_scanned": int(pages_sum) + (int(current_page) if current_page else 0),
                    "phase_label": f"🎯 {missing_reached}/{missing_target} AO manquants atteints ({pct}%) · {phase_text}",
                    "current_item": current_item or self.current_run.get("current_item") or "",
                }
                if stage_step is not None:
                    upd["stage_step"] = stage_step
                else:
                    upd.setdefault("stage_step", 2)
                if current_page is not None:
                    upd["current_page"] = int(current_page)
                if total_pages is not None:
                    upd["total_pages"] = int(total_pages)
                if active_window is not None:
                    upd["active_window"] = active_window
                self.current_run.update(upd)
            return pct

        _sync_progress_ui("Analyse des fenêtres manquantes", "Sondage Atexo en cours...", stage_step=1, active_window="Atexo 365j")

        async def _flush_catchup_checkpoint(
            label_text: str,
            *,
            sess: Optional[Any] = None,
            event_message: Optional[str] = None,
        ) -> None:
            sorted_cons = sorted(pid_c for pid_c in local_considered if pid_c > 0)
            checkpoint_state.update({
                "phase": "catchup_missing",
                "missing_only": True,
                "missing_target": missing_target,
                "missing_reached": missing_reached,
                "missing_achievement_pct": _sync_progress_ui(label_text),
                "done_windows": sorted(done_windows),
                "processed_ids": sorted(processed_ids_set),
                "considered_ao_ids": sorted_cons[-1000:],
                "first_ao_id": sorted_cons[0] if sorted_cons else None,
                "last_ao_id": sorted_cons[-1] if sorted_cons else None,
                "failed_ids": failed_ao_pids,
                "ingested": ingested,
                "errors": errors,
                "active_crawl_stats": {
                    "pages_fetched": pages_sum,
                    "portal_total": portal_total or len(ao_cards),
                },
                "missing_ao_ids": list(checkpoint_state.get("missing_ao_ids") or [])[-500:],
                "excluded_existing_ao_ids": list(checkpoint_state.get("excluded_existing_ao_ids") or [])[-500:],
                "reason_breakdown": dict((self.current_run or {}).get("reason_breakdown") or checkpoint_state.get("reason_breakdown") or {}),
            })
            if sess is not None:
                try:
                    await IngestionCoordinator.save_batch_checkpoint(
                        sess,
                        batch_id,
                        checkpoint_state,
                        progress_pct=int(self.current_run["progress_pct"]) if self.current_run else 0,
                        current_phase="catchup_missing",
                        current_step=self.current_run["phase_label"] if self.current_run else None,
                        pages_completed=pages_sum,
                        cards_scraped=len(ao_cards) or len(local_considered),
                        tenders_ingested=ingested,
                        errors_count=errors,
                        event_message=event_message,
                    )
                    await sess.commit()
                except Exception:
                    try:
                        await sess.rollback()
                    except Exception:
                        pass
            else:
                try:
                    async with async_session_factory() as cp_sess:
                        await IngestionCoordinator.save_batch_checkpoint(
                            cp_sess,
                            batch_id,
                            checkpoint_state,
                            progress_pct=int(self.current_run["progress_pct"]) if self.current_run else 0,
                            current_phase="catchup_missing",
                            current_step=self.current_run["phase_label"] if self.current_run else None,
                            pages_completed=pages_sum,
                            cards_scraped=len(ao_cards) or len(local_considered),
                            tenders_ingested=ingested,
                            errors_count=errors,
                            event_message=event_message,
                        )
                        await cp_sess.commit()
                except Exception:
                    pass

        await _flush_catchup_checkpoint(
            "Analyse des fenêtres manquantes",
            event_message=f"🎯 Rattrapage AO initialisé ({len(done_windows)} fenêtre(s) déjà effectuée(s))",
        )

        async def _stream_ingest_cards(raw_cards: List[Dict[str, Any]], label: str) -> None:
            nonlocal ingested, errors, missing_reached, was_paused, pause_reason
            for c in raw_cards:
                pid = int(c.get("portal_id") or 0)
                if pid:
                    local_considered.add(pid)
                if pid and pid not in seen_card_pids:
                    seen_card_pids.add(pid)
                    ao_cards.append(c)

            pending = [
                c for c in raw_cards
                if int(c.get("portal_id") or 0) not in existing_ids
                and int(c.get("portal_id") or 0) not in processed_ids_set
            ]
            if not pending:
                return

            sem_detail = asyncio.Semaphore(2)
            chunk_size = 10
            for offset in range(0, len(pending), chunk_size):
                ctrl = await self._check_control(batch_id)
                if ctrl == "abort":
                    return
                if ctrl == "pause":
                    was_paused = True
                    pause_reason = "paused_by_user"
                    return
                if callable(touch_heartbeat):
                    try:
                        await touch_heartbeat()
                    except Exception:
                        pass

                chunk = pending[offset : offset + chunk_size]

                async def _fetch_det(card: Dict[str, Any]) -> Dict[str, Any]:
                    async with sem_detail:
                        return await spider.fetch_ao_card_detail(card)

                enriched = list(await asyncio.gather(*[_fetch_det(c) for c in chunk]))
                async with async_session_factory() as sess:
                    svc = AoIngestionService(sess)
                    for card in enriched:
                        pid = int(card.get("portal_id") or 0)
                        try:
                            reason, counts_as_new = self._classify_ao_ingest_reason(
                                pid=pid,
                                card=card,
                                existing_statuses=local_statuses,
                                existing_deadlines=local_deadlines,
                                has_detail_ids=local_details,
                                batch_ingested_ids=local_batch_seen,
                            )
                            prev_st = local_statuses.get(pid)
                            await svc.upsert_ao(card, batch_id=batch_id)
                            await sess.commit()
                            if callable(record_ao_ingest):
                                record_ao_ingest(card, reason, counts_as_new, prev_status=prev_st)
                            if counts_as_new:
                                ingested += 1
                                missing_reached += 1
                            if pid:
                                local_statuses[pid] = str(card.get("status") or "active")
                                local_deadlines[pid] = card.get("deadline_at")
                                local_details.add(pid)
                                processed_ids_set.add(pid)
                                existing_ids.add(pid)
                            if self.current_run is not None:
                                ev_tag = "missing_found" if counts_as_new else "existing_sync"
                                r_lbl = "MANQUANT +1" if counts_as_new else f"DÉJÀ EN BASE ({reason} · hors décompte)"
                                ev_l = list(self.current_run.get("events_log") or [])
                                ev_l.insert(0, {
                                    "ts": datetime.now(timezone.utc).isoformat(),
                                    "level": "success" if counts_as_new else "info",
                                    "stage": ev_tag,
                                    "portal_id": pid,
                                    "url": f"/ao/{pid}" if pid else None,
                                    "message": f"✓ AO #{pid} [{r_lbl}] {card.get('reference') or ''} — {str(card.get('title') or '')[:48]}",
                                })
                                self.current_run["events_log"] = ev_l[:50]
                                self.current_run["last_loaded_summary"] = (
                                    f"#{pid} ({reason}) • {card.get('buyer_name', '')}"
                                )
                            _sync_progress_ui(
                                label,
                                f"#{pid} ({'manquant' if counts_as_new else 'déjà DB'}) • {str(card.get('title', ''))[:55]}",
                            )
                        except Exception as e_up:
                            await sess.rollback()
                            errors += 1
                            if pid and pid not in failed_ao_pids:
                                failed_ao_pids.append(pid)
                            if len(error_samples) < 3:
                                error_samples.append(f"AO #{pid}: {str(e_up)[:120]}")

                    await _flush_catchup_checkpoint(
                        label,
                        sess=sess,
                        event_message=f"🎯 {missing_reached}/{missing_target} AO manquants ({label})",
                    )

        def _on_probe_progress(tag: str) -> Any:
            def _cb(info: Dict[str, Any]) -> None:
                s_d = info.get("start_date") or ""
                e_d = info.get("end_date") or ""
                n_p = int(info.get("windows_probed") or 1)
                win_lbl = f"{s_d} → {e_d}" if (s_d and e_d) else ""
                if info.get("phase") == "probed":
                    p_cnt = int(info.get("portal_count") or 0)
                    d_cnt = int(info.get("db_count") or 0)
                    msg = f"Sonde #{n_p} · {win_lbl} : portail={p_cnt}, DB={d_cnt}"
                else:
                    msg = f"Sonde #{n_p} · {win_lbl}..."
                _sync_progress_ui(
                    f"{tag} (sonde #{n_p})",
                    msg,
                    stage_step=1,
                    active_window=win_lbl or tag,
                )
            return _cb

        async def _crawl_window_list(windows: List[Dict[str, Any]], mode: str, stage_tag: str, use_spider: AoIngestionSpider) -> None:
            nonlocal pages_sum, was_paused, pause_reason
            total_w = max(1, len(windows))
            for idx_w, w in enumerate(windows, start=1):
                w_key = f"{mode}:{w['start_date']}..{w['end_date']}"
                if w_key in done_windows:
                    continue
                ctrl = await self._check_control(batch_id)
                if ctrl in ("abort", "pause"):
                    if ctrl == "pause":
                        was_paused = True
                        pause_reason = "paused_by_user"
                    return
                ws = dt_date.fromisoformat(w["start_date"])
                we = dt_date.fromisoformat(w["end_date"])
                w_pages = max(1, min(40, int(w.get("pages_needed") or 3)))
                win_lbl = f"{w['start_date']} → {w['end_date']}"
                _sync_progress_ui(
                    f"{stage_tag} {idx_w}/{total_w}",
                    f"Fenêtre {win_lbl} (page 1/{w_pages})",
                    stage_step=1,
                    current_page=1,
                    total_pages=w_pages,
                    active_window=win_lbl,
                )

                def _on_win_page(p_info: Dict[str, Any], _idx=idx_w, _tot=total_w, _win=win_lbl, _wp=w_pages) -> None:
                    pg = max(1, int(p_info.get("page") or 1))
                    tot_pg = max(1, int(p_info.get("total_pages") or _wp))
                    found_n = int(p_info.get("cards_found") or 0)
                    _sync_progress_ui(
                        f"{stage_tag} {_idx}/{_tot} · p.{pg}/{tot_pg}",
                        p_info.get("current_item") or f"Fenêtre {_win} · Page {pg}/{tot_pg} ({found_n} cartes)",
                        stage_step=1,
                        current_page=pg,
                        total_pages=tot_pg,
                        active_window=_win,
                    )

                w_cards = await use_spider.fetch_ao_window_cards(
                    ws,
                    we,
                    mode=mode,
                    max_pages=w_pages,
                    progress_cb=_on_win_page,
                    known_ids=existing_ids,
                    abort_check=lambda: self.abort_requested or self.pause_requested,
                )
                w_stats = dict(getattr(use_spider, "last_prado_stats", None) or {})
                pages_sum += int(w_stats.get("pages_fetched") or 0)
                ctrl_win = await self._check_control(batch_id)
                aborted_mid_win = bool(
                    self.abort_requested
                    or self.pause_requested
                    or ctrl_win in ("abort", "pause")
                    or w_stats.get("stop_reason") == "aborted"
                )
                await _stream_ingest_cards(w_cards, f"{stage_tag} ({w['start_date']})")
                # Note: `was_paused` becomes True during `_stream_ingest_cards` only if a pause interrupted mid-window.
                # If `_stream_ingest_cards` finished the whole window cleanly, mark it done before pausing!
                trunc_reasons = ("reached_max_pages", "initial_get_failed", "initial_post_failed", "postback_failed", "missing_form", "aborted")
                if w_stats.get("failed_pages") or w_stats.get("stop_reason") in trunc_reasons:
                    failed_windows.append(w_key)
                elif not aborted_mid_win and not was_paused:
                    done_windows.add(w_key)
                ctrl_post_win = await self._check_control(batch_id)
                if self.pause_requested or ctrl_post_win == "pause":
                    was_paused = True
                    pause_reason = "paused_by_user"
                await _flush_catchup_checkpoint(f"{stage_tag} ({w['start_date']})")
                if self.abort_requested or was_paused:
                    return

        # Stage 1: Bisected incomplete deadline windows (up to 365 days, <=150 items per leaf)
        win_report = await self.audit_ao_windows(
            max_days=365,
            leaf_threshold=150,
            strict_recheck=False,
            mode="deadline",
            on_probe=_on_probe_progress("Analyse fenêtres échéance"),
            abort_check=lambda: self.abort_requested or self.pause_requested,
        )
        if await self._check_control(batch_id) == "pause" or self.pause_requested:
            was_paused = True
            pause_reason = "paused_by_user"
        inc_wins = sorted(list(win_report.get("incomplete_windows") or []), key=lambda x: int(x.get("deficit") or 0), reverse=True)
        if not self.abort_requested and not was_paused:
            await _crawl_window_list(inc_wins, "deadline", "Fenêtres incomplètes", spider)

        # Stage 2: Strict sweep of equal-count deadline buckets if any missing AOs remain (ID drift guard)
        db_after_s1 = await _count_db_active_ao()
        if (portal_total is None or db_after_s1 < portal_total) and not self.abort_requested and not was_paused:
            strict_report = await self.audit_ao_windows(
                max_days=365,
                leaf_threshold=150,
                strict_recheck=True,
                mode="deadline",
                on_probe=_on_probe_progress("Vérification stricte IDs"),
                abort_check=lambda: self.abort_requested or self.pause_requested,
            )
            if await self._check_control(batch_id) == "pause" or self.pause_requested:
                was_paused = True
                pause_reason = "paused_by_user"
            strict_wins = [w for w in (strict_report.get("incomplete_windows") or []) if f"deadline:{w['start_date']}..{w['end_date']}" not in done_windows]
            if strict_wins and not self.abort_requested and not was_paused:
                await _crawl_window_list(strict_wins, "deadline", "Vérification stricte", spider)

        # Stage 3: Publication-date bisected sweep (past 120d) with a fresh HTTP client if missing remains
        db_after_s2 = await _count_db_active_ao()
        if (portal_total is None or db_after_s2 < portal_total) and not self.abort_requested and not was_paused:
            fresh_client = PortalHttpClient()
            fresh_spider = AoIngestionSpider(fresh_client)
            try:
                pub_report = await self.audit_ao_windows(
                    max_days=180,
                    leaf_threshold=150,
                    strict_recheck=True,
                    mode="pub",
                    on_probe=_on_probe_progress("Balayage publication 120j"),
                    abort_check=lambda: self.abort_requested or self.pause_requested,
                )
                if await self._check_control(batch_id) == "pause" or self.pause_requested:
                    was_paused = True
                    pause_reason = "paused_by_user"
                pub_wins = list(pub_report.get("incomplete_windows") or [])
                if pub_wins and not self.abort_requested and not was_paused:
                    await _crawl_window_list(pub_wins, "pub", "Balayage publication", fresh_spider)
            finally:
                try:
                    await fresh_client.close()
                except Exception:
                    pass

        # Stage 4: Deep AllCons&EnCours forward sweep if missing STILL remains (final guarantee backstop)
        db_after_s3 = await _count_db_active_ao()
        if (portal_total is None or db_after_s3 < portal_total) and not self.abort_requested and not was_paused:
            backstop_client = PortalHttpClient()
            backstop_spider = AoIngestionSpider(backstop_client)
            try:
                deep_max_pages = max(120, ((int(portal_total) + 49) // 50) + 5) if portal_total else 120
                _sync_progress_ui("Balayage complet portail", "Collecte profonde AllCons&EnCours...", stage_step=1, current_page=1, total_pages=deep_max_pages, active_window="AllCons&EnCours")

                def _on_deep_page(p_info: Dict[str, Any]) -> None:
                    pg = max(1, int(p_info.get("page") or 1))
                    tot_pg = max(1, int(p_info.get("total_pages") or deep_max_pages))
                    found_n = int(p_info.get("cards_found") or 0)
                    _sync_progress_ui(
                        f"Balayage portail p.{pg}/{tot_pg}",
                        p_info.get("current_item") or f"AllCons&EnCours · Page {pg}/{tot_pg} ({found_n} cartes)",
                        stage_step=1,
                        current_page=pg,
                        total_pages=tot_pg,
                        active_window="AllCons&EnCours",
                    )

                deep_cards = await backstop_spider.discover_active_ao_cards(
                    max_pages=deep_max_pages,
                    progress_cb=_on_deep_page,
                    known_ids=existing_ids,
                    abort_check=lambda: self.abort_requested or self.pause_requested,
                    early_stop_pages=0,
                    pub_window_days=None,
                )
                if await self._check_control(batch_id) == "pause" or self.pause_requested:
                    was_paused = True
                    pause_reason = "paused_by_user"
                await _stream_ingest_cards(deep_cards, "Balayage complet")
                await _flush_catchup_checkpoint("Balayage complet")
            finally:
                try:
                    await backstop_client.close()
                except Exception:
                    pass

        db_final = await _count_db_active_ao()
        still_missing = max(0, (portal_total - db_final)) if portal_total is not None else max(0, missing_target - missing_reached)
        if portal_total is not None and db_final >= portal_total:
            _sync_progress_ui("100% couverture AO atteinte", "Tous les AO manquants sont en base", force_full=True, stage_step=4)
        else:
            _sync_progress_ui("Rattrapage terminé", f"{still_missing} écart(s) résiduel(s)", stage_step=3)
        if self.current_run:
            self.current_run["still_missing_after"] = still_missing

        return {
            "ao_cards": ao_cards,
            "ingested": ingested,
            "errors": errors,
            "was_paused": was_paused,
            "pause_reason": pause_reason,
            "window_audit_report": win_report,
            "active_crawl_stats": {
                "pages_requested": int(win_report.get("pages_to_crawl") or 0),
                "pages_fetched": pages_sum,
                "cards_found": len(ao_cards),
                "portal_total": portal_total or len(ao_cards),
                "failed_pages": failed_windows,
                "stop_reason": "paused_by_user" if was_paused else ("aborted" if self.abort_requested else "catchup_completed"),
            },
        }

    async def backfill_ao_awards(
        self,
        limit: int = 50,
        keyword: Optional[str] = None,
        triggered_by: str = "Admin",
        retry_checked: bool = False,
        use_llm_teacher: bool = False,
        dry_run: bool = False,
        llm_model: str = "gemini-3.5-flash-lite",
    ) -> Dict[str, Any]:
        """
        Enriches archived AO award rows ('Attribué (Voir Avis AO)' or amount_ttc <= 0)
        by downloading their official Résultat Définitif PDFs (EntrepriseDownloadAvisJAL)
        and extracting real winner names & awarded amounts.

        When `use_llm_teacher=True`, enables the Tier 1/2/3 self-learning loop:
          - Tier 1 (0 tokens): jal_v3 + promoted/candidate declarative rules
          - Tier 2 (LLM): gemini-3.5-flash-lite text-first + PDF-vision fallback on anchor miss
          - Tier 3 (flywheel): verify & register buyer-anchored declarative rules (auto-promote @ hits>=2)
        """
        import asyncio
        from decimal import Decimal
        import re
        from sqlalchemy import desc, or_, select
        from src.models.tender import AoDetail, Award

        if self.is_running:
            return {"success": False, "status": "already_running", "scanned": 0, "updated_winners": 0, "updated_amounts": 0, "errors": 0}

        self.is_running = True
        self.abort_requested = False
        started_at = datetime.now(timezone.utc).isoformat()
        self.current_run = {
            "batch_id": f"AO-JAL-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}",
            "started_at": started_at,
            "triggered_by": triggered_by,
            "status": "in_progress",
            "phase": "backfill_ao_awards",
            "phase_label": "OCR JAL PDFs : Sélection des AO à enrichir...",
            "progress_pct": 2.0,
            "processed": 0,
            "total": max(1, min(limit, 500)),
            "current_item": keyword or "Tous AO sans attributaire/montant",
            "awards_ingested": 0,
            "errors": 0,
        }

        client = PortalHttpClient()
        spider = AoIngestionSpider(client)
        scanned = 0
        updated_winners = 0
        updated_amounts = 0
        errors = 0
        sample_updates: List[Dict[str, Any]] = []

        try:
            from src.ingestion.ao.spider import JAL_PARSER_VERSION
            from src.models.tender import Tender

            async with async_session_factory() as s:
                stmt = (
                    select(Award, AoDetail, Tender)
                    .outerjoin(Tender, Tender.portal_id == Award.tender_id)
                    .outerjoin(AoDetail, AoDetail.tender_id == Award.tender_id)
                    # Defense-in-depth: strictly AO:% attributed rows only (never touch BDC awards with AO JAL OCR)
                    .where(Award.compound_ref_key.ilike("AO:%"))
                    .where(Award.status == "Attribué")
                    .where(or_(Award.winner_name == "Attribué (Voir Avis AO)", Award.amount_ttc <= 0))
                )
                if not retry_checked:
                    stmt = stmt.where(
                        or_(
                            Award.extraction_method.is_(None),
                            ~Award.extraction_method.in_(["jal_no_pdf", "jal_unparsed"]),
                            AoDetail.ao_type_meta.is_(None),
                        )
                    )
                if keyword and keyword.strip():
                    kw = keyword.strip()
                    stmt = stmt.where(or_(Award.title_raw.ilike(f"%{kw}%"), Award.buyer_name_raw.ilike(f"%{kw}%")))
                stmt = stmt.order_by(desc(Award.published_at)).limit(max(1, min(limit, 500)))
                rows = (await s.execute(stmt)).all()

            total_rows = len(rows)
            if self.current_run:
                self.current_run["total"] = max(1, total_rows)
                self.current_run["phase_label"] = f"OCR JAL PDFs (0/{total_rows})"

            sem = asyncio.Semaphore(2)
            done_cnt = 0

            # Optional Tier 1/2/3 self-learning registry & telemetry (strictly opt-in via use_llm_teacher=True)
            llm_reg = None
            llm_stats: Dict[str, Any] = {
                "enabled": bool(use_llm_teacher),
                "dry_run": bool(dry_run),
                "tier1_jal_v3_passes": 0,
                "tier1_rule_passes": 0,
                "tier2_llm_calls": 0,
                "tier2_vision_calls": 0,
                "tier3_rules_accepted": 0,
                "tier3_rules_rejected": 0,
                "cost_usd": 0.0,
            }
            if use_llm_teacher:
                from src.ingestion.ao.jal_rules import JalRuleRegistry
                llm_reg = JalRuleRegistry()

            async def _fetch_one(aw_id: Any, tid: int, ref_c: int, org_a: str, url: str, ref_label: str) -> Dict[str, Any]:
                nonlocal done_cnt
                if self.abort_requested:
                    return {"aborted": True}
                async with sem:
                    if self.abort_requested:
                        return {"aborted": True}
                    enriched = await spider.enrich_award_from_url(
                        portal_detail_url=url,
                        ref_consultation=ref_c,
                        org_acronyme=org_a,
                        return_raw_ocr=use_llm_teacher,
                    )
                    ext_source = "jal_ocr"
                    if use_llm_teacher and llm_reg is not None and int(enriched.get("jal_pdf_count") or 0) > 0:
                        from src.ingestion.ao.jal_rules import (
                            GoldenCase,
                            check_evidence_anchor,
                            extract_deterministic,
                            sha256_text,
                            verify_candidate_rule,
                        )
                        from src.ingestion.ao.jal_teacher import ask_jal_teacher

                        raw_ocr = enriched.get("_raw_ocr_text") or ""
                        raw_pdf = enriched.get("_raw_pdf_bytes")
                        det_res, det_ok, _ = extract_deterministic(raw_ocr, llm_reg.rules, include_candidates=True)
                        if det_ok:
                            src_k = det_res.get("extraction_source") or "jal_v3"
                            if src_k == "learned_rule":
                                llm_stats["tier1_rule_passes"] += 1
                                ext_source = "jal_rule"
                                if det_res.get("matched_rule_id"):
                                    llm_reg.record_hit(det_res["matched_rule_id"], promote_at=2)
                            else:
                                llm_stats["tier1_jal_v3_passes"] += 1
                                ext_source = "jal_ocr"
                            if det_res.get("winner_name"):
                                enriched["winner_name"] = det_res["winner_name"]
                            if det_res.get("awarded_amount_mad"):
                                enriched["awarded_amount_mad"] = det_res["awarded_amount_mad"]
                                enriched["tax_basis"] = det_res.get("tax_basis") or enriched.get("tax_basis") or "unknown"
                            if det_res.get("awarded_amount_ht_mad") and not det_res.get("awarded_amount_mad"):
                                enriched["awarded_amount_ht_mad"] = det_res["awarded_amount_ht_mad"]
                                enriched["tax_basis"] = "ht"
                            if det_res.get("infructueux_detected") and not det_res.get("winner_name"):
                                enriched["infructueux_detected"] = True
                                enriched["jal_status"] = "infructueux"
                        else:
                            # Tier 2: LLM Teacher (text-first, auto PDF-vision retry on anchor miss)
                            llm_stats["tier2_llm_calls"] += 1
                            try:
                                teach = await ask_jal_teacher(
                                    tender_id=tid,
                                    reference=ref_label,
                                    ocr_text=raw_ocr,
                                    pdf_bytes=raw_pdf,
                                    model=llm_model,
                                    allow_vision_fallback=True,
                                )
                                llm_stats["cost_usd"] = round(llm_stats["cost_usd"] + teach["cost_usd"], 6)
                                if teach["mode"] == "vision":
                                    llm_stats["tier2_vision_calls"] += 1
                                ext_obj = teach["extraction"]
                                rule_prop = teach["rule_proposal"]

                                anchor_ok = True
                                anchor_reasons: List[str] = []
                                if teach["mode"] == "text" and ext_obj.outcome in ("attribue", "infructueux", "annule"):
                                    anchor_ok, anchor_reasons = check_evidence_anchor(raw_ocr, ext_obj)

                                if not anchor_ok and raw_pdf and len(raw_pdf) <= 2_500_000:
                                    teach_v = await ask_jal_teacher(
                                        tender_id=tid,
                                        reference=ref_label,
                                        ocr_text=raw_ocr,
                                        pdf_bytes=raw_pdf,
                                        model=llm_model,
                                        allow_vision_fallback=True,
                                        force_vision=True,
                                        feedback_hint=f"Text OCR failed anchor check ({','.join(anchor_reasons)}); read directly from PDF image.",
                                    )
                                    llm_stats["cost_usd"] = round(llm_stats["cost_usd"] + teach_v["cost_usd"], 6)
                                    llm_stats["tier2_vision_calls"] += 1
                                    teach = teach_v
                                    ext_obj = teach_v["extraction"]
                                    rule_prop = teach_v["rule_proposal"]
                                    anchor_ok = ext_obj.outcome in ("attribue", "infructueux", "annule")

                                if anchor_ok and ext_obj.outcome == "attribue":
                                    ext_source = "jal_llm_vision" if teach["mode"] == "vision" else "jal_llm_text"
                                    if ext_obj.winner_names:
                                        enriched["winner_name"] = " / ".join(ext_obj.winner_names)[:255]
                                        enriched["winner_names"] = ext_obj.winner_names
                                    if ext_obj.amount_mad and ext_obj.amount_mad > 0:
                                        if ext_obj.tax_basis == "ht":
                                            enriched["awarded_amount_ht_mad"] = ext_obj.amount_mad
                                            enriched["tax_basis"] = "ht"
                                        else:
                                            enriched["awarded_amount_mad"] = ext_obj.amount_mad
                                            enriched["tax_basis"] = ext_obj.tax_basis
                                    if enriched.get("winner_name") or enriched.get("awarded_amount_mad") or enriched.get("awarded_amount_ht_mad"):
                                        enriched["jal_status"] = "extracted"
                                elif anchor_ok and ext_obj.outcome == "infructueux":
                                    ext_source = "jal_llm_vision" if teach["mode"] == "vision" else "jal_llm_text"
                                    enriched["winner_name"] = None
                                    enriched["infructueux_detected"] = True
                                    enriched["jal_status"] = "infructueux"

                                # Tier 3: Verify & register buyer-anchored declarative rule (with 1 self-test retry)
                                if anchor_ok and raw_ocr and ext_obj.outcome in ("attribue", "infructueux", "annule"):
                                    llm_reg.append_golden(GoldenCase(
                                        tender_id=tid,
                                        reference=ref_label,
                                        ocr_text_sha256=sha256_text(raw_ocr),
                                        ocr_text=raw_ocr,
                                        outcome=ext_obj.outcome,
                                        winner_names=ext_obj.winner_names,
                                        amount_mad=ext_obj.amount_mad,
                                        tax_basis=ext_obj.tax_basis,
                                        source=ext_obj.source,
                                    ))
                                    if rule_prop is not None:
                                        ver = verify_candidate_rule(rule_prop, raw_ocr, ext_obj, llm_reg.golden_cases)
                                        if not ver.accepted and ver.reason.split(":")[0] in (
                                            "missing_row_pattern", "missing_winner_pattern", "missing_amount_pattern",
                                            "self_test_no_match", "self_test_failed", "signature_too_generic",
                                        ):
                                            try:
                                                teach_r = await ask_jal_teacher(
                                                    tender_id=tid, reference=ref_label, ocr_text=raw_ocr,
                                                    model=llm_model, allow_vision_fallback=False,
                                                    feedback_hint=f"Rule '{rule_prop.rule_id}' rejected ({ver.reason}). Fix with a buyer-specific signature anchor.",
                                                )
                                                llm_stats["cost_usd"] = round(llm_stats["cost_usd"] + teach_r["cost_usd"], 6)
                                                if teach_r["rule_proposal"] is not None:
                                                    rule_prop = teach_r["rule_proposal"]
                                                    ver = verify_candidate_rule(rule_prop, raw_ocr, ext_obj, llm_reg.golden_cases)
                                            except Exception:
                                                pass
                                        if ver.accepted:
                                            llm_reg.register_verified_rule(rule_prop)
                                            llm_stats["tier3_rules_accepted"] += 1
                                        else:
                                            llm_stats["tier3_rules_rejected"] += 1
                            except Exception as llm_err:
                                logger.warning(f"AO JAL LLM teacher failed for #{tid}: {llm_err}")

                    done_cnt += 1
                    if self.current_run:
                        self.current_run.update({
                            "phase_label": f"OCR JAL PDFs ({done_cnt}/{max(1, total_rows)})",
                            "processed": done_cnt,
                            "total": max(1, total_rows),
                            "current_item": f"{ref_label} → {enriched.get('winner_name') or 'Sans PDF JAL'}",
                            "progress_pct": round(5.0 + (done_cnt / max(1, total_rows)) * 85.0, 1),
                        })
                    return {
                        "award_id": aw_id,
                        "tender_id": tid,
                        "winner_name": enriched.get("winner_name"),
                        "winner_names": enriched.get("winner_names"),
                        "awarded_amount_mad": enriched.get("awarded_amount_mad"),
                        "awarded_amount_ht_mad": enriched.get("awarded_amount_ht_mad"),
                        "tax_basis": enriched.get("tax_basis") or "unknown",
                        "lots": enriched.get("lots"),
                        "doc_type": enriched.get("doc_type"),
                        "infructueux_detected": bool(enriched.get("infructueux_detected")),
                        "jal_status": enriched.get("jal_status") or "no_jal_link",
                        "jal_ocr_applied": bool(enriched.get("jal_ocr_applied")),
                        "jal_pdf_count": int(enriched.get("jal_pdf_count") or 0),
                        "jal_urls_checked": int(enriched.get("jal_urls_checked") or 0),
                        "jal_text_chars": int(enriched.get("jal_text_chars") or 0),
                        "jal_pdf_hashes": enriched.get("jal_pdf_hashes") or [],
                        "parser_version": enriched.get("parser_version") or JAL_PARSER_VERSION,
                        "extraction_source": ext_source,
                    }

            tasks = []
            for row in rows:
                aw = row[0]
                det = row[1] if len(row) > 1 else None
                t_obj = row[2] if len(row) > 2 else None
                # Skip rows already checked with the current parser unless retry_checked is True
                if not retry_checked and det is not None and isinstance(getattr(det, "ao_type_meta", None), dict):
                    jmeta = det.ao_type_meta.get("jal_check") or {}
                    if (
                        (aw.extraction_method or "") in ("jal_no_pdf", "jal_unparsed")
                        and jmeta.get("parser_version") == JAL_PARSER_VERSION
                    ):
                        # Retry no_jal_link only after 7d cooldown if still unpublished
                        checked_at_raw = jmeta.get("checked_at")
                        skip_row = True
                        if (aw.extraction_method or "") == "jal_no_pdf" and checked_at_raw:
                            try:
                                checked_dt = datetime.fromisoformat(str(checked_at_raw).replace("Z", "+00:00"))
                                if (datetime.now(timezone.utc) - checked_dt).days >= 7:
                                    skip_row = False
                            except Exception:
                                pass
                        if skip_row:
                            continue

                scanned += 1
                pid = int(aw.tender_id or (det.tender_id if det else 0))
                ref_c = int(
                    (det.ref_consultation if det and det.ref_consultation else None)
                    or (pid - 10_000_000_000 if pid > 10_000_000_000 else pid)
                )
                org_a = (det.org_acronyme if det else None) or ""
                url = (
                    (det.portal_detail_url if det else None)
                    or (getattr(t_obj, "portal_url", None) if t_obj else None)
                    or getattr(aw, "source_url", None)
                    or (
                        f"https://www.marchespublics.gov.ma/?page=entreprise.EntrepriseDetailsConsultation"
                        f"&refConsultation={ref_c}&orgAcronyme={org_a}"
                    )
                )
                tasks.append(_fetch_one(aw.id, pid, ref_c, org_a, url, aw.reference or f"#{pid}"))

            results = await asyncio.gather(*tasks, return_exceptions=True)

            any_db_update = False
            async with async_session_factory() as s_upd:
                for item in results:
                    if isinstance(item, dict) and item.get("aborted"):
                        continue
                    if isinstance(item, Exception) or not isinstance(item, dict):
                        errors += 1
                        continue
                    aw_row = (await s_upd.execute(select(Award).where(Award.id == item["award_id"]))).scalar_one_or_none()
                    if not aw_row:
                        continue
                    cleaned_suffix = False
                    extracted_from_source = False
                    cur_w = (aw_row.winner_name or "").strip()
                    if cur_w.lower().endswith("acheteur public"):
                        stripped = re.sub(r"\s+acheteur\s+public$", "", cur_w, flags=re.IGNORECASE).strip()
                        if stripped and stripped != cur_w:
                            aw_row.winner_name = stripped
                            cleaned_suffix = True
                    new_w = (item.get("winner_name") or "").strip()
                    if new_w and (aw_row.winner_name or "").strip() in ("", "—", "Attribué (Voir Avis AO)"):
                        aw_row.winner_name = new_w
                        updated_winners += 1
                        extracted_from_source = True
                    new_amt = item.get("awarded_amount_mad")
                    new_tax = (item.get("tax_basis") or "unknown").strip().lower()
                    new_ht = item.get("awarded_amount_ht_mad")
                    if new_amt and float(new_amt) > 0 and float(aw_row.amount_ttc or 0) <= 0 and new_tax != "ht":
                        aw_row.amount_ttc = Decimal(str(round(float(new_amt), 2)))
                        aw_row.amount_status = "published"
                        aw_row.tax_basis = new_tax if new_tax in ("ttc", "unknown") else "unknown"
                        updated_amounts += 1
                        extracted_from_source = True
                    elif new_ht and float(new_ht) > 0 and float(aw_row.amount_ttc or 0) <= 0:
                        # Record HT tax basis explicitly without mixing HT into amount_ttc
                        aw_row.tax_basis = "ht"
                        extracted_from_source = True

                    j_stat = item.get("jal_status")
                    if extracted_from_source:
                        aw_row.extraction_method = item.get("extraction_source") or "jal_ocr"
                        aw_row.verification_status = "verified_source"
                        any_db_update = True
                    elif j_stat == "infructueux":
                        aw_row.extraction_method = "jal_infructueux"
                        any_db_update = True
                    elif j_stat == "no_jal_link":
                        aw_row.extraction_method = "jal_no_pdf"
                        any_db_update = True
                    elif j_stat == "pdf_unparsed":
                        aw_row.extraction_method = "jal_unparsed"
                        any_db_update = True
                    elif cleaned_suffix:
                        any_db_update = True

                    # Persist lightweight provenance & multi-lot metadata on AoDetail when present
                    det_row = (
                        await s_upd.execute(select(AoDetail).where(AoDetail.tender_id == item["tender_id"]))
                    ).scalar_one_or_none()
                    if det_row is not None:
                        meta = dict(det_row.ao_type_meta or {}) if isinstance(det_row.ao_type_meta, dict) else {}
                        prev_check = meta.get("jal_check") if isinstance(meta.get("jal_check"), dict) else {}
                        meta["jal_check"] = {
                            "status": j_stat,
                            "checked_at": datetime.now(timezone.utc).isoformat(),
                            "parser_version": item.get("parser_version") or JAL_PARSER_VERSION,
                            "attempts": int(prev_check.get("attempts") or 0) + 1,
                            "pdf_count": int(item.get("jal_pdf_count") or 0),
                            "urls_checked": int(item.get("jal_urls_checked") or 0),
                            "ocr_applied": bool(item.get("jal_ocr_applied")),
                            "text_chars": int(item.get("jal_text_chars") or 0),
                            "pdf_hashes": item.get("jal_pdf_hashes") or [],
                            "doc_type": item.get("doc_type"),
                        }
                        if item.get("lots"):
                            meta["jal_lots"] = item["lots"]
                        if new_ht and float(new_ht) > 0:
                            meta["jal_amount_ht_mad"] = round(float(new_ht), 2)
                        det_row.ao_type_meta = meta

                    if (extracted_from_source or cleaned_suffix) and len(sample_updates) < 10:
                        sample_updates.append({
                            "tender_id": item["tender_id"],
                            "winner_name": aw_row.winner_name,
                            "amount_ttc": float(aw_row.amount_ttc or 0),
                            "tax_basis": aw_row.tax_basis,
                        })
                if dry_run:
                    await s_upd.rollback()
                    any_db_update = False
                else:
                    await s_upd.commit()
        finally:
            await client.close()
            self.is_running = False
            self.current_run = None

        try:
            from src.api.routes.feed import _SIMILAR_AWARDS_CACHE
            _SIMILAR_AWARDS_CACHE.clear()
        except Exception:
            pass

        if any_db_update:
            try:
                from src.core.redis_bus import invalidate_radar_caches
                await invalidate_radar_caches()
            except Exception as cache_err:
                logger.debug(f"Radar cache invalidation skipped after AO backfill: {cache_err}")

        summary = {
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "triggered_by": triggered_by,
            "status": "completed",
            "ingested": updated_winners,
            "awards_ingested": updated_amounts,
            "errors": errors,
        }
        self.history.insert(0, summary)
        self._persist_history()

        return {
            "success": True,
            "scanned": scanned,
            "updated_winners": updated_winners,
            "updated_amounts": updated_amounts,
            "errors": errors,
            "samples": sample_updates,
            "self_learning": llm_stats,
        }

    @staticmethod
    def _classify_ao_ingest_reason(
        *,
        pid: int,
        card: Dict[str, Any],
        existing_statuses: Dict[int, str],
        existing_deadlines: Dict[int, Any],
        has_detail_ids: set[int],
        batch_ingested_ids: set[int],
    ) -> tuple[str, bool]:
        """
        Determines why an AO is being ingested in this batch and whether it counts
        as a genuinely missing new AO (`True`) or is already present in DB / batch (`False`).
        """
        if not pid or pid in batch_ingested_ids:
            return "already_ingested_in_batch", False
        if pid not in existing_statuses:
            return "new_missing", True
        prev_st = str(existing_statuses.get(pid) or "").lower()
        if prev_st in ("withdrawn", "missing", "closed"):
            return f"reactivated_from_{prev_st}", False
        if AoIngestionPipeline._deadlines_materially_differ(existing_deadlines.get(pid), card.get("deadline_at")):
            return "deadline_amended", False
        if pid not in has_detail_ids:
            return "missing_detail", False
        return "existing_refresh", False

    @staticmethod
    def _deadlines_materially_differ(old_dl: Any, new_dl: Any, tolerance_seconds: int = 3600) -> bool:
        """Compare two deadlines in UTC, ignoring <=1h timezone/default-hour noise."""
        if old_dl is None or new_dl is None:
            return False
        old_utc = AoIngestionService._coerce_utc_dt(old_dl, None)
        new_utc = AoIngestionService._coerce_utc_dt(new_dl, None)
        if old_utc is None or new_utc is None:
            return False
        return abs((old_utc - new_utc).total_seconds()) > tolerance_seconds

    @staticmethod
    async def _invalidate_audit_cache() -> None:
        """Clears both in-process and Redis-shared AO audit caches across API & worker containers."""
        try:
            from src.api.routes import batches as batches_mod
            if hasattr(batches_mod, "_AO_AUDIT_CACHE"):
                batches_mod._AO_AUDIT_CACHE["ts"] = 0.0
                batches_mod._AO_AUDIT_CACHE["portal_total_active"] = None
            if hasattr(batches_mod, "_AO_STATUS_CACHE"):
                batches_mod._AO_STATUS_CACHE = None
        except Exception:
            pass
        try:
            from src.core.redis_bus import get_redis_client, invalidate_all_scoring_caches
            from src.workers.tasks import trigger_background_cache_refresh

            r = await get_redis_client()
            if r is not None:
                try:
                    await r.delete("bergag:ao_audit_cache")
                finally:
                    await r.aclose()
            await invalidate_all_scoring_caches(None, clear_local_feed=False)
            await trigger_background_cache_refresh(
                reason="ao_ingestion",
                refresh_radar=True,
                refresh_feed=True,
                recompute_niche_stats=True,
            )
        except Exception:
            pass

    async def heal_and_diagnose_ao_status(self, apply_heal: bool = True) -> Dict[str, Any]:
        """
        Diagnoses why AO rows in PostgreSQL may be excluded from active coverage count
        and optionally repairs them in <1s without re-crawling Atexo:
          1. Rows wrongly marked withdrawn/missing (or closed without award) whose deadline is still future.
          2. Active rows whose deadline equals last_seen_on_portal_at (previous missing-deadline now_utc bug).
        """
        from sqlalchemy import select
        from src.models.tender import Award, Tender

        now_utc = datetime.now(timezone.utc)
        now_ts = now_utc.timestamp()
        cutoff_ts = ao_active_cutoff_utc().timestamp()

        def _empty_breakdown() -> Dict[str, int]:
            return {
                "active_unexpired": 0,
                "active_expired": 0,
                "withdrawn": 0,
                "closed": 0,
                "awarded": 0,
                "cancelled": 0,
                "other": 0,
            }

        def _classify(rows_list: list, awarded_pids: set[int]) -> tuple[Dict[str, int], list[int], list[tuple[int, datetime]]]:
            bd = _empty_breakdown()
            heal_status_pids: list[int] = []
            heal_dl_items: list[tuple[int, datetime]] = []
            for pid, status, dl_raw, last_seen_raw in rows_list:
                st = (status or "active").lower()
                dl_utc = AoIngestionService._coerce_utc_dt(dl_raw, None)
                ls_utc = AoIngestionService._coerce_utc_dt(last_seen_raw, None)
                is_future = dl_utc is not None and dl_utc.timestamp() >= cutoff_ts

                if st == "active":
                    if is_future:
                        bd["active_unexpired"] += 1
                    else:
                        bd["active_expired"] += 1
                        if (
                            dl_utc is not None
                            and ls_utc is not None
                            and (now_ts - ls_utc.timestamp()) <= 14 * 86400
                            and abs((ls_utc - dl_utc).total_seconds()) <= 120
                        ):
                            heal_dl_items.append((int(pid), ls_utc + timedelta(days=15)))
                elif st in ("withdrawn", "missing"):
                    bd["withdrawn"] += 1
                    if is_future and int(pid) not in awarded_pids:
                        heal_status_pids.append(int(pid))
                elif st == "closed":
                    bd["closed"] += 1
                    if is_future and int(pid) not in awarded_pids:
                        heal_status_pids.append(int(pid))
                elif st == "awarded":
                    bd["awarded"] += 1
                elif st in ("cancelled", "annule", "annulé"):
                    bd["cancelled"] += 1
                else:
                    bd["other"] += 1
            return bd, heal_status_pids, heal_dl_items

        healed_withdrawn = 0
        healed_fallback_deadlines = 0
        async with async_session_factory() as sess:
            aw_res = await sess.execute(select(Award.tender_id).where(Award.tender_id.isnot(None)))
            awarded_pids = {int(r) for r in aw_res.scalars().all()}

            row_q = select(
                Tender.portal_id,
                Tender.status,
                Tender.deadline_at,
                Tender.last_seen_on_portal_at,
            ).where(Tender.source_type == "ao")
            rows_before = list((await sess.execute(row_q)).all())
            bd_before, heal_status_pids, heal_dl_items = _classify(rows_before, awarded_pids)

            if apply_heal and (heal_status_pids or heal_dl_items):
                target_pids = list({*heal_status_pids, *[p for p, _ in heal_dl_items]})
                dl_map = dict(heal_dl_items)
                status_set = set(heal_status_pids)
                tenders_to_fix = (
                    await sess.execute(select(Tender).where(Tender.portal_id.in_(target_pids)))
                ).scalars().all()
                for t in tenders_to_fix:
                    pid = int(t.portal_id)
                    if pid in status_set:
                        t.status = "active"
                        t.missing_scan_strikes = 0
                        healed_withdrawn += 1
                    if pid in dl_map:
                        t.deadline_at = dl_map[pid]
                        t.status = "active"
                        t.missing_scan_strikes = 0
                        healed_fallback_deadlines += 1
                await sess.commit()

            rows_after = list((await sess.execute(row_q)).all()) if apply_heal and (healed_withdrawn or healed_fallback_deadlines) else rows_before
            bd_after, rem_status, rem_dl = _classify(rows_after, awarded_pids)

        if apply_heal and (healed_withdrawn or healed_fallback_deadlines):
            await self._invalidate_audit_cache()

        return {
            "success": True,
            "applied": bool(apply_heal),
            "healed_withdrawn": healed_withdrawn,
            "healed_fallback_deadlines": healed_fallback_deadlines,
            "total_healed": healed_withdrawn + healed_fallback_deadlines,
            "healable_now": len(rem_status) + len(rem_dl),
            "db_active_ao_before": bd_before["active_unexpired"],
            "db_active_ao_after": bd_after["active_unexpired"],
            "breakdown_before": bd_before,
            "breakdown_after": bd_after,
        }


ao_ingestion_manager = AoIngestionPipeline()
