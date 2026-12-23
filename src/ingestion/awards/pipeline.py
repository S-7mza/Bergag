import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, Any, List
from sqlalchemy import select
from src.database.session import async_session_factory
from src.models.tender import Award
from src.scraper.client import PortalHttpClient
from src.scraper.results_spider import ResultsSpider
from src.ingestion.awards.matcher import compute_compound_ref_key
from src.ingestion.awards.service import AwardsIngestionService
from src.ingestion.base import ProgressCallback, AbortCheckCallback

logger = logging.getLogger(__name__)

AWARDS_LEDGER_FILE = Path("data/awards_batches_ledger.json")

class AwardsIngestionPipeline:
    """
    Dedicated high-throughput pipeline orchestrating Moroccan Public Procurement
    awards synchronization (/bdc/entreprise/consultation/resultat).
    """
    def __init__(self, client: Optional[PortalHttpClient] = None):
        self.client = client

    def _persist_to_ledger(self, record: Dict[str, Any]):
        try:
            AWARDS_LEDGER_FILE.parent.mkdir(parents=True, exist_ok=True)
            existing: List[Dict[str, Any]] = []
            if AWARDS_LEDGER_FILE.exists():
                try:
                    with open(AWARDS_LEDGER_FILE, "r", encoding="utf-8") as f:
                        existing = json.load(f)
                except Exception:
                    existing = []
            
            existing.insert(0, record)
            # Keep last 100 runs
            existing = existing[:100]
            with open(AWARDS_LEDGER_FILE, "w", encoding="utf-8") as f:
                json.dump(existing, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"Could not persist to awards ledger: {e}")

    async def run(
        self,
        max_pages: int = 5,
        page_size: int = 50,
        date_start: Optional[str] = None,
        date_end: Optional[str] = None,
        keyword: Optional[str] = None,
        category: Optional[str] = None,
        progress_callback: Optional[ProgressCallback] = None,
        is_aborted_callback: Optional[AbortCheckCallback] = None,
        batch_id: Optional[str] = None,
        triggered_by: str = "Opérateur (Manuel)",
        full_backfill: bool = False,
        resume_batch_id: Optional[str] = None,
        start_page: Optional[int] = 1,
        include_page1_delta: bool = False,
        year: Optional[int] = None,
        auto_seek: bool = False,
    ) -> Dict[str, Any]:
        """
        Executes an autonomous awards synchronization cycle with page-level checkpoints:
        1. Emits execution plan event and seeds DB row.
        2. Optionally uses Avis Seeker (O(log P)) to jump directly to the target year or 1st missing page.
        3. Optionally scans Page 1+ delta prefix before continuing archive backfill.
        4. Parses awards, winners, amounts TTC, and devis counts with page checkpoints.
        5. Supports clean pause / SIGTERM resume, cursor safety, Seeker persistence, and tender matching.
        """
        from src.core.redis_bus import clear_batch_control, get_batch_control
        from src.ingestion.coordinator import IngestionCoordinator
        from src.ingestion.seeker import parse_flexible_date, save_seeker_position, seek_awards_start_page
        from src.models.batch import IngestionBatch

        start_time = datetime.now(timezone.utc)
        batch_id = resume_batch_id or batch_id or f"AW-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"
        explicit_start = start_page is not None
        initial_start_page = max(1, int(start_page or 1))
        total_pages_to_scan = max(1, int(max_pages or 5))
        end_page = initial_start_page + total_pages_to_scan - 1
        current_start_page = initial_start_page
        total_ingested = 0
        total_errors = 0
        pages_completed = 0
        delta_done = False

        if year and not date_start and not date_end:
            date_start = f"01/01/{int(year)}"
            date_end = f"31/12/{int(year)}"

        await clear_batch_control("awards")
        if resume_batch_id:
            try:
                async with async_session_factory() as rs:
                    b_row = (
                        await rs.execute(select(IngestionBatch).where(IngestionBatch.batch_id == resume_batch_id))
                    ).scalar_one_or_none()
                    if b_row is not None:
                        cp = dict(getattr(b_row, "checkpoint_data", None) or {})
                        params = dict(cp.get("params") or {})
                        total_pages_to_scan = int(params.get("max_pages") or b_row.pages_requested or max_pages)
                        initial_start_page = max(1, int(params.get("start_page") or 1))
                        end_page = int(params.get("end_page") or (initial_start_page + total_pages_to_scan - 1))
                        page_size = int(params.get("page_size") or page_size)
                        date_start = params.get("date_start", date_start)
                        date_end = params.get("date_end", date_end)
                        keyword = params.get("keyword", keyword)
                        category = params.get("category", category)
                        full_backfill = bool(params.get("full_backfill", full_backfill))
                        include_page1_delta = bool(params.get("include_page1_delta", include_page1_delta))
                        delta_done = bool(cp.get("delta_done", False))
                        last_done_pg = int(cp.get("last_completed_page") or 0)
                        prior_done = max(0, (last_done_pg - initial_start_page + 1) if last_done_pg >= initial_start_page else 0)
                        pages_completed = min(total_pages_to_scan, max(int(b_row.pages_completed or 0), prior_done))
                        current_start_page = max(initial_start_page, last_done_pg + 1)
                        total_ingested = int(b_row.tenders_ingested or 0)
                        total_errors = int(b_row.errors_count or 0)
            except Exception as e_res:
                logger.warning(f"[{batch_id}] Could not load awards resume checkpoint: {e_res}")

        logger.info(
            f"[{batch_id}] Starting Awards Ingestion Pipeline "
            f"(pages={current_start_page}..{end_page}, count={total_pages_to_scan}, size={page_size})..."
        )

        if progress_callback:
            try:
                await progress_callback("plan_initialized", {
                    "domain": "awards",
                    "batch_id": batch_id,
                    "phase": "plan",
                    "start_page": current_start_page,
                    "end_page": end_page,
                    "max_pages": total_pages_to_scan,
                    "page_size": page_size,
                    "estimated_awards": total_pages_to_scan * page_size,
                    "target_url": "https://www.marchespublics.gov.ma/bdc/entreprise/consultation/resultat",
                    "step_description": f"Phase 1 : Plan validé. Scan pages {current_start_page}..{end_page} (~{total_pages_to_scan * page_size} attributions TGR)"
                })
            except Exception as e:
                logger.warning(f"Progress callback error: {e}")

        should_close_client = False
        client = self.client
        if client is None:
            client = PortalHttpClient()
            should_close_client = True

        spider = ResultsSpider(client)
        total_skipped = 0
        consecutive_known_pages = 0
        portal_total_archive = 0
        recent_awards: List[Dict[str, Any]] = []
        error_samples: List[str] = []
        events_log: List[Dict[str, Any]] = []
        last_date_reached: Optional[str] = None
        seeker_report: Optional[Dict[str, Any]] = None
        effective_year = int(year) if year else (
            (parse_flexible_date(date_start) or datetime.now(timezone.utc).date()).year
        )

        # Auto-seek when start_page was omitted (None) or auto_seek=True (and not resuming)
        if not resume_batch_id and (auto_seek or not explicit_start):
            try:
                seeker_report = await seek_awards_start_page(
                    year=year,
                    date_start=date_start,
                    date_end=date_end,
                    spider=spider,
                    page_size=page_size,
                    abort_check=is_aborted_callback,
                )
                portal_total_archive = int(seeker_report.get("portal_total_archive") or 0)
                if seeker_report.get("status") == "complete" and not include_page1_delta:
                    if should_close_client:
                        await client.close()
                    duration = (datetime.now(timezone.utc) - start_time).total_seconds()
                    return {
                        "batch_id": batch_id,
                        "status": "completed",
                        "domain": "awards",
                        "triggered_by": triggered_by,
                        "started_at": start_time.isoformat(),
                        "completed_at": datetime.now(timezone.utc).isoformat(),
                        "duration_seconds": round(duration, 1),
                        "start_page": int(seeker_report.get("start_page") or 1),
                        "end_page": int(seeker_report.get("start_page") or 1),
                        "next_start_page": int(seeker_report.get("start_page") or 1),
                        "pages_requested": total_pages_to_scan,
                        "pages_completed": 0,
                        "awards_ingested": 0,
                        "errors_count": 0,
                        "error_details": None,
                        "portal_total_archive": portal_total_archive,
                        "skipped_count": 0,
                        "last_date_reached": seeker_report.get("last_date_reached"),
                        "seeker": seeker_report,
                        "recent_awards": [],
                        "events_log": [],
                    }
                initial_start_page = max(1, int(seeker_report.get("start_page") or 1))
                current_start_page = initial_start_page
                end_page = initial_start_page + total_pages_to_scan - 1
                if seeker_report.get("end_page_for_year") and (year or date_start):
                    end_page = min(end_page, int(seeker_report["end_page_for_year"]))
                if seeker_report.get("last_date_reached"):
                    last_date_reached = seeker_report["last_date_reached"]
                if progress_callback:
                    try:
                        await progress_callback("seeker_positioned", {
                            "domain": "awards",
                            "batch_id": batch_id,
                            "phase": "discovery",
                            "page": current_start_page,
                            "pages_done": 0,
                            "max_pages": total_pages_to_scan,
                            "portal_total": portal_total_archive,
                            "step_description": (
                                f"🎯 Seeker Attributions ({effective_year}) : "
                                f"{seeker_report.get('db_count', 0)} en base · saut direct p.{current_start_page} "
                                f"({seeker_report.get('probes', 0)} sondes)"
                            ),
                        })
                    except Exception:
                        pass
            except Exception as e_aw_seek:
                logger.warning(f"[{batch_id}] Awards Seeker failed, starting at p.{current_start_page}: {e_aw_seek}")

        def _push_aw_event(stage: str, msg: str, level: str = "info") -> None:
            if not msg:
                return
            events_log.insert(0, {
                "ts": datetime.now(timezone.utc).isoformat(),
                "level": level,
                "stage": stage,
                "message": str(msg)[:280],
            })
            if len(events_log) > 50:
                del events_log[50:]
        was_paused = False
        was_cancelled = False
        pause_reason = "paused_by_user"
        checkpoint_state: Dict[str, Any] = {
            "mode": "awards",
            "phase": "discovery",
            "last_completed_page": current_start_page - 1,
            "delta_done": delta_done,
            "total_items": total_pages_to_scan,
            "params": {
                "start_page": initial_start_page,
                "end_page": end_page,
                "max_pages": total_pages_to_scan,
                "page_size": page_size,
                "date_start": date_start,
                "date_end": date_end,
                "keyword": keyword,
                "category": category,
                "full_backfill": full_backfill,
                "include_page1_delta": include_page1_delta,
            },
        }

        try:
            async with async_session_factory() as db_init:
                ex = (await db_init.execute(select(IngestionBatch).where(IngestionBatch.batch_id == batch_id))).scalar_one_or_none()
                if ex is None:
                    db_init.add(
                        IngestionBatch(
                            batch_id=batch_id,
                            domain="awards",
                            trigger_type="awards",
                            status="in_progress",
                            started_at=start_time,
                            pages_requested=total_pages_to_scan,
                            pages_completed=pages_completed,
                            created_by=triggered_by[:128],
                            current_phase="discovery",
                            progress_pct=5,
                            resume_eligible=True,
                            auto_resume=True,
                            checkpoint_data=checkpoint_state,
                        )
                    )
                else:
                    ex.status = "in_progress"
                    ex.pause_requested = False
                await db_init.commit()
        except Exception:
            pass

        reached_archive_end = False
        last_scanned_page = current_start_page - 1
        main_pages_succeeded = 0

        try:
            async with async_session_factory() as session:
                service = AwardsIngestionService(session, client)
                if hasattr(service, "matcher") and hasattr(service.matcher, "enable_buyer_cache"):
                    service.matcher.enable_buyer_cache()

                def _card_identity(card: Dict[str, Any]) -> tuple[str, str]:
                    b_name = (card.get("buyer_name") or "Acheteur Inconnu").strip()
                    ref = (card.get("reference") or "").strip()[:64]
                    w_name = (card.get("winner_name") or "—").strip()
                    return compute_compound_ref_key(b_name, ref)[:255], w_name

                async def _process_page(page: int, *, is_delta: bool = False) -> bool:
                    """Processes one TGR results page; returns True if the caller should stop looping."""
                    nonlocal portal_total_archive, reached_archive_end, pages_completed
                    nonlocal main_pages_succeeded, last_scanned_page, total_skipped
                    nonlocal total_ingested, total_errors, consecutive_known_pages
                    nonlocal was_paused, pause_reason, last_date_reached

                    if is_aborted_callback and is_aborted_callback():
                        logger.info(f"[{batch_id}] Awards crawl cycle aborted by operator at page loop.")
                        return True
                    ctrl = await get_batch_control("awards")
                    if isinstance(ctrl, dict) and (not ctrl.get("batch_id") or ctrl.get("batch_id") == batch_id):
                        if ctrl.get("mode") == "pause":
                            was_paused = True
                            pause_reason = "paused_by_user"
                            return True
                        if ctrl.get("mode") == "abort":
                            return True

                    if progress_callback:
                        try:
                            step_msg = (
                                f"Phase 2 (delta p.{page}) : Vérification des dernières attributions..."
                                if is_delta
                                else f"Phase 2 : Scan de la page TGR {page}/{end_page} ({pages_completed + 1}/{total_pages_to_scan})..."
                            )
                            await progress_callback("page_discovery", {
                                "domain": "awards",
                                "batch_id": batch_id,
                                "phase": "discovery",
                                "page": page,
                                "pages_done": pages_completed,
                                "max_pages": total_pages_to_scan,
                                "step_description": step_msg,
                            })
                        except Exception:
                            pass

                    try:
                        raw_log, awards, portal_total = await spider.fetch_results(
                            page=page,
                            page_size=page_size,
                            date_start=date_start,
                            date_end=date_end,
                            keyword=keyword,
                            category=category,
                        )
                        portal_total_archive = portal_total

                        if not awards:
                            if not is_delta:
                                reached_archive_end = True
                            logger.info(f"[{batch_id}] Results page {page} returned 0 awards. Stopping phase.")
                            return True

                        if not is_delta:
                            pages_completed += 1
                            main_pages_succeeded += 1
                            last_scanned_page = page
                            checkpoint_state["last_completed_page"] = page
                            for a_dt in awards:
                                raw_ad = a_dt.get("published_at") or a_dt.get("award_date")
                                if raw_ad:
                                    d_p = parse_flexible_date(str(raw_ad))
                                    if d_p:
                                        iso_ad = d_p.isoformat()
                                        if last_date_reached is None or iso_ad < last_date_reached:
                                            last_date_reached = iso_ad

                        if progress_callback:
                            try:
                                await progress_callback("awards_found", {
                                    "domain": "awards",
                                    "batch_id": batch_id,
                                    "phase": "discovery",
                                    "page": page,
                                    "pages_done": pages_completed,
                                    "max_pages": total_pages_to_scan,
                                    "awards_count": len(awards),
                                    "portal_total": portal_total,
                                    "step_description": f"Phase 2 : {len(awards)} attributions extraites sur la page {page}.",
                                })
                            except Exception:
                                pass

                        # Bulk pre-check per page: skip awards already present in DB without running AwardMatcher
                        page_keys = list({_card_identity(a)[0] for a in awards})
                        known_pairs: set[tuple[str, str]] = set()
                        if page_keys:
                            try:
                                res_known = await session.execute(
                                    select(Award.compound_ref_key, Award.winner_name).where(
                                        Award.compound_ref_key.in_(page_keys)
                                    )
                                )
                                for row in res_known.all():
                                    if len(row) >= 2:
                                        known_pairs.add((str(row[0]), str(row[1])))
                            except Exception as e_pre:
                                logger.debug(f"[{batch_id}] Bulk awards pre-check skipped: {e_pre}")

                        new_awards = [a for a in awards if _card_identity(a) not in known_pairs]
                        page_skipped = len(awards) - len(new_awards)
                        total_skipped += page_skipped

                        pg_label = f"Delta p.{page}" if is_delta else f"Page {page}/{end_page}"
                        pg_ev = f"{pg_label} : {len(awards)} cartes → {len(new_awards)} nouvelles, {page_skipped} déjà en base"
                        _push_aw_event("discovery", pg_ev, level="info")
                        if progress_callback:
                            try:
                                await progress_callback("page_stats", {
                                    "domain": "awards",
                                    "batch_id": batch_id,
                                    "phase": "discovery",
                                    "page": page,
                                    "pages_done": pages_completed,
                                    "max_pages": total_pages_to_scan,
                                    "skipped_count": total_skipped,
                                    "event_message": pg_ev,
                                    "event_level": "info",
                                })
                            except Exception:
                                pass

                        if not new_awards:
                            consecutive_known_pages += 1
                            should_early_stop = (
                                consecutive_known_pages >= 2
                                and (
                                    is_delta
                                    or (not full_backfill and not any([date_start, date_end, keyword, category]))
                                )
                            )
                            if should_early_stop:
                                _push_aw_event("discovery", f"⏹ Arrêt anticipé p.{page} : 2 pages déjà à jour ({total_skipped} ignorées)", level="info")
                                logger.info(
                                    f"[{batch_id}] Awards early-stop at page {page}/{max_pages} (delta={is_delta}): "
                                    f"2 consecutive pages already in DB ({total_skipped} skipped)."
                                )
                                return True
                        else:
                            consecutive_known_pages = 0
                            session.add(raw_log)
                            await session.commit()

                            for a in new_awards:
                                if is_aborted_callback and is_aborted_callback():
                                    return True

                                try:
                                    # Isolated commit per award
                                    award_obj = await service.ingest_award(a)
                                    await session.commit()
                                    total_ingested += 1

                                    award_summary = {
                                        "reference": award_obj.reference,
                                        "winner_name": award_obj.winner_name,
                                        "amount_ttc": float(award_obj.amount_ttc),
                                        "status": award_obj.status,
                                        "buyer": award_obj.buyer_name_raw[:45],
                                        "tender_linked": bool(award_obj.tender_id),
                                    }
                                    recent_awards.append(award_summary)

                                    if progress_callback:
                                        try:
                                            ev_msg = (
                                                f"✓ {award_obj.reference} → {award_obj.winner_name} ({float(award_obj.amount_ttc):,.0f} MAD)"
                                                if (total_ingested <= 3 or total_ingested % 5 == 0)
                                                else None
                                            )
                                            if ev_msg:
                                                _push_aw_event("ingested", ev_msg, level="success")
                                            await progress_callback("award_ingested", {
                                                "domain": "awards",
                                                "batch_id": batch_id,
                                                "phase": "award_item",
                                                "processed_count": total_ingested,
                                                "estimated_total": total_pages_to_scan * page_size,
                                                "award": award_summary,
                                                "event_message": ev_msg,
                                                "event_level": "success",
                                                "step_description": f"Phase 3 : Ingestion attribution « {award_obj.reference} » → {award_obj.winner_name} ({float(award_obj.amount_ttc):,.0f} MAD)",
                                            })
                                        except Exception:
                                            pass

                                except Exception as item_err:
                                    total_errors += 1
                                    ref_label = a.get("reference") or a.get("title") or "?"
                                    err_txt = f"{str(ref_label)[:30]}: {type(item_err).__name__}: {str(item_err)[:120]}"
                                    if len(error_samples) < 5:
                                        error_samples.append(err_txt)
                                    _push_aw_event("error", f"✕ {err_txt}", level="error")
                                    if progress_callback:
                                        try:
                                            await progress_callback("award_error", {
                                                "domain": "awards",
                                                "batch_id": batch_id,
                                                "phase": "error",
                                                "event_message": f"✕ {err_txt}",
                                                "event_level": "error",
                                            })
                                        except Exception:
                                            pass
                                    logger.error(f"Failed to ingest award card {a.get('reference')}: {item_err}")
                                    await session.rollback()
                                    service._buyer_cache.clear()
                                    if hasattr(service, "matcher") and hasattr(service.matcher, "clear_cache"):
                                        service.matcher.clear_cache()

                        ckpt_every = 5 if total_pages_to_scan > 50 else 2
                        if not is_delta and (page % ckpt_every == 0 or page == end_page):
                            try:
                                _done_win = max(0, page - initial_start_page + 1)
                                await IngestionCoordinator.save_batch_checkpoint(
                                    session,
                                    batch_id,
                                    checkpoint_state,
                                    progress_pct=min(95, int((_done_win / max(1, total_pages_to_scan)) * 95)),
                                    current_phase="discovery",
                                    pages_completed=pages_completed,
                                    tenders_ingested=total_ingested,
                                    errors_count=total_errors,
                                    event_message=f"Page Awards {page}/{end_page} enregistrée (+{total_ingested} attr.)",
                                )
                                await session.commit()
                            except Exception:
                                await session.rollback()
                        return False

                    except Exception as page_err:
                        logger.error(f"Failed to crawl results page {page}: {page_err}")
                        total_errors += 1
                        if len(error_samples) < 5:
                            error_samples.append(f"Page {page}: {type(page_err).__name__}: {str(page_err)[:120]}")
                        try:
                            from src.ingestion.coordinator import IngestionCoordinator
                            await IngestionCoordinator.enqueue_retry_unit(
                                session,
                                source_type="awards",
                                unit_type="page",
                                unit_key=f"awards_p{page}",
                                params={"page": page, "page_size": page_size, "date_start": date_start, "date_end": date_end},
                                reason="awards_page_failed",
                                last_error=str(page_err)[:400],
                            )
                            await session.commit()
                        except Exception:
                            await session.rollback()
                        return False

                if include_page1_delta and current_start_page > 1 and not delta_done:
                    delta_end = min(25, current_start_page - 1)
                    _push_aw_event("discovery", f"🔎 Scan delta p.1..{delta_end} avant reprise p.{current_start_page}", level="info")
                    for dpage in range(1, delta_end + 1):
                        if await _process_page(dpage, is_delta=True):
                            break
                    if not was_paused and not (is_aborted_callback and is_aborted_callback()):
                        delta_done = True
                        checkpoint_state["delta_done"] = True
                    consecutive_known_pages = 0

                if not was_paused and not (is_aborted_callback and is_aborted_callback()):
                    consecutive_known_pages = 0
                    for page in range(current_start_page, end_page + 1):
                        if await _process_page(page, is_delta=False):
                            break

        except asyncio.CancelledError:
            was_cancelled = True
            was_paused = True
            pause_reason = "server_restart"
            logger.warning(f"[{batch_id}] Awards pipeline cancelled mid-flight; checkpoint preserved at page {pages_completed}.")
        finally:
            checkpoint_state["last_completed_page"] = last_scanned_page
            await clear_batch_control("awards")
            if should_close_client:
                await client.close()

        duration = (datetime.now(timezone.utc) - start_time).total_seconds()
        if was_paused or was_cancelled:
            status = "paused"
        elif is_aborted_callback and is_aborted_callback():
            status = "aborted"
        else:
            status = "completed" if total_errors == 0 else "completed_with_errors"

        next_backfill_page = 1 if reached_archive_end else max(1, last_scanned_page + 1)
        summary = {
            "batch_id": batch_id,
            "status": status,
            "domain": "awards",
            "triggered_by": triggered_by,
            "started_at": start_time.isoformat(),
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "duration_seconds": round(duration, 1),
            "start_page": initial_start_page,
            "end_page": end_page,
            "next_start_page": next_backfill_page,
            "pages_requested": total_pages_to_scan,
            "pages_completed": pages_completed,
            "awards_ingested": total_ingested,
            "errors_count": total_errors,
            "error_details": " | ".join(error_samples) if error_samples else None,
            "portal_total_archive": portal_total_archive,
            "skipped_count": total_skipped,
            "last_date_reached": last_date_reached,
            "seeker": seeker_report,
            "recent_awards": recent_awards[:15],
            "events_log": events_log[:50],
        }

        should_update_cursor = (
            full_backfill
            and (reached_archive_end or main_pages_succeeded > 0)
            and status in ("completed", "completed_with_errors", "paused", "aborted")
        )
        if should_update_cursor:
            try:
                from src.core.redis_bus import set_cached_json
                await set_cached_json(
                    "bergag:awards_backfill_cursor",
                    {
                        "next_page": next_backfill_page,
                        "last_date_reached": last_date_reached,
                        "year": effective_year,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    },
                    ttl_seconds=30 * 86400,
                )
            except Exception:
                pass
        if (reached_archive_end or main_pages_succeeded > 0) and status in ("completed", "completed_with_errors", "paused", "aborted"):
            try:
                cov_st_seeker = "complete" if (reached_archive_end and total_errors == 0 and status == "completed") else "partial"
                await save_seeker_position({
                    "domain": "awards",
                    "year": effective_year,
                    "db_count": int((seeker_report or {}).get("db_count") or 0) + int(total_ingested or 0),
                    "portal_total": portal_total_archive or (seeker_report or {}).get("portal_total"),
                    "status": cov_st_seeker,
                    "total_pages": ((portal_total_archive + page_size - 1) // page_size) if portal_total_archive else None,
                    "last_page_scanned": max(0, last_scanned_page),
                    "next_start_page": next_backfill_page,
                    "last_date_reached": last_date_reached,
                    "last_batch_id": batch_id,
                    "method": "awards_pipeline",
                })
            except Exception:
                pass
        if total_ingested > 0:
            try:
                from src.core.redis_bus import invalidate_all_scoring_caches, set_cached_json
                from src.workers.tasks import trigger_background_cache_refresh

                await set_cached_json("bergag:awards_tgr_audit_cache", {}, ttl_seconds=1)
                await invalidate_all_scoring_caches(None, clear_local_feed=False)
                await trigger_background_cache_refresh(
                    reason="awards_ingestion",
                    refresh_radar=True,
                    refresh_feed=False,
                    recompute_niche_stats=True,
                )
            except Exception:
                pass
        try:
            from src.ingestion.coverage import record_source_coverage
            cov_status = "complete" if (reached_archive_end and total_errors == 0 and status == "completed") else "partial"
            async with async_session_factory() as cov_sess:
                await record_source_coverage(
                    cov_sess,
                    source_family="bdc_results",
                    fiscal_year=datetime.now(timezone.utc).year,
                    pages_fetched=int(pages_completed or 0),
                    pages_failed=int(total_errors or 0),
                    records_collected=int(total_ingested or 0),
                    coverage_status=cov_status,
                )
                await cov_sess.commit()
        except Exception:
            pass

        self._persist_to_ledger(summary)
        try:
            async with async_session_factory() as db_sess:
                if status == "paused" and (full_backfill or pause_reason == "paused_by_user"):
                    existing_aw = (
                        await db_sess.execute(select(IngestionBatch).where(IngestionBatch.batch_id == batch_id))
                    ).scalar_one_or_none()
                    if existing_aw is not None:
                        _done_pause = max(0, last_scanned_page - initial_start_page + 1)
                        existing_aw.duration_seconds = round(duration, 1)
                        existing_aw.pages_requested = total_pages_to_scan
                        existing_aw.pages_completed = pages_completed
                        existing_aw.cards_scraped = total_ingested + total_skipped
                        existing_aw.tenders_ingested = total_ingested
                        existing_aw.errors_count = total_errors
                        existing_aw.error_details = summary["error_details"]
                        existing_aw.progress_pct = min(95, int((_done_pause / max(1, total_pages_to_scan)) * 95))
                    await IngestionCoordinator.mark_batch_paused(
                        db_sess,
                        batch_id,
                        checkpoint_data=checkpoint_state,
                        reason=pause_reason,
                        auto_resume=bool(full_backfill),
                        step_message=f"Attributions en pause p.{last_scanned_page}/{end_page} — prêt à continuer",
                    )
                else:
                    final_db_status = "interrupted" if status == "paused" else status
                    existing_aw = (
                        await db_sess.execute(select(IngestionBatch).where(IngestionBatch.batch_id == batch_id))
                    ).scalar_one_or_none()
                    if existing_aw is None:
                        existing_aw = IngestionBatch(
                            batch_id=batch_id,
                            domain="awards",
                            trigger_type="awards",
                            status=final_db_status,
                            started_at=start_time,
                            created_by=triggered_by[:128],
                        )
                        db_sess.add(existing_aw)
                    existing_aw.status = final_db_status
                    existing_aw.completed_at = datetime.now(timezone.utc)
                    existing_aw.duration_seconds = round(duration, 1)
                    existing_aw.pages_requested = total_pages_to_scan
                    existing_aw.pages_completed = pages_completed
                    existing_aw.cards_scraped = total_ingested + total_skipped
                    existing_aw.tenders_ingested = total_ingested
                    existing_aw.errors_count = total_errors
                    existing_aw.error_details = summary["error_details"]
                    existing_aw.current_phase = "completed"
                    existing_aw.progress_pct = 100 if final_db_status != "interrupted" else existing_aw.progress_pct
                    existing_aw.resume_eligible = False
                    existing_aw.auto_resume = False
                    existing_aw.crawl_stop_reason = status
                await db_sess.commit()
        except Exception as e_db:
            logger.debug(f"[{batch_id}] Awards DB batch persist skipped: {e_db}")
        if was_cancelled:
            raise asyncio.CancelledError()

        if total_ingested > 0 and status != "paused":
            try:
                await reconcile_orphan_awards(limit=150)
            except Exception as e_orp:
                logger.debug(f"[{batch_id}] Orphan award linker skipped: {e_orp}")

        if progress_callback:
            try:
                await progress_callback("cycle_completed", {
                    "domain": "awards",
                    "batch_id": batch_id,
                    "phase": "completed",
                    "processed_count": total_ingested,
                    "duration": duration,
                    "errors_count": total_errors,
                    "step_description": f"Phase 4 : Synchronisation terminée. {total_ingested} attributions enregistrées en {duration:.1f}s."
                })
            except Exception:
                pass

        logger.info(f"[{batch_id}] Finished awards sync: {total_ingested} awards ingested in {duration:.1f}s.")
        return summary


async def reconcile_orphan_awards(limit: int = 150) -> int:
    """Links orphaned Award rows (tender_id IS NULL) to matching Tender rows."""
    from src.ingestion.awards.matcher import AwardMatcher
    linked = 0
    async with async_session_factory() as session:
        orphans = (
            await session.execute(
                select(Award).where(Award.tender_id.is_(None)).order_by(Award.scraped_at.desc()).limit(limit)
            )
        ).scalars().all()
        if not orphans:
            return 0
        matcher = AwardMatcher(session)
        for aw in orphans:
            try:
                tid = await matcher.find_matching_tender(
                    buyer_name=aw.buyer_name_raw,
                    reference=aw.reference,
                    title=aw.title_raw,
                    published_at=aw.published_at,
                    compound_ref_key=aw.compound_ref_key,
                    devis_received_count=aw.devis_received_count,
                    source_category=getattr(aw, "source_category", None),
                )
                if tid:
                    aw.tender_id = tid
                    linked += 1
            except Exception:
                continue
        if linked:
            await session.commit()
    return linked
