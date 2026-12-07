import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.database.session import async_session_factory
from src.ingestion.ao.service import AoIngestionService
from src.ingestion.ao.spider import AoIngestionSpider
from src.scraper.client import PortalHttpClient

logger = logging.getLogger(__name__)

AO_LEDGER_PATH = Path("data/ao_ingestion_ledger.json")


class AoIngestionPipeline:
    """End-to-end Appels d'Offres (AO) ingestion & post-ingestion AI scoring, isolated from BDC BatchManager."""

    def __init__(self, ledger_path: Optional[Path] = None):
        self.ledger_path = ledger_path or AO_LEDGER_PATH
        self.is_running: bool = False
        self.abort_requested: bool = False
        self.current_run: Optional[Dict[str, Any]] = None
        self._ledger_mtime: float = 0.0
        self.history: List[Dict[str, Any]] = self._load_history()

    def request_abort(self) -> None:
        self.abort_requested = True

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
            from src.models.batch import IngestionBatch
            bid = str(summary.get("batch_id") or "")
            if not bid:
                return
            st_at = datetime.fromisoformat(str(summary["started_at"]).replace("Z", "+00:00"))
            fn_at = datetime.fromisoformat(str(summary["finished_at"]).replace("Z", "+00:00")) if summary.get("finished_at") else None
            dur = (fn_at - st_at).total_seconds() if (st_at and fn_at) else 0.0
            async with async_session_factory() as sess:
                from sqlalchemy import select as sql_select
                existing = (
                    await sess.execute(sql_select(IngestionBatch).where(IngestionBatch.batch_id == bid))
                ).scalar_one_or_none()
                if existing is None:
                    sess.add(
                        IngestionBatch(
                            batch_id=bid,
                            domain="ao",
                            trigger_type="ao",
                            status=str(summary.get("status") or "completed")[:32],
                            started_at=st_at,
                            completed_at=fn_at,
                            duration_seconds=max(0.0, float(dur)),
                            pages_requested=int(summary.get("max_pages") or 0),
                            pages_completed=int(summary.get("pages_fetched") or 0),
                            cards_scraped=int(summary.get("cards_discovered") or 0),
                            tenders_ingested=int(summary.get("ingested") or 0) + int(summary.get("awards_ingested") or 0),
                            errors_count=int(summary.get("errors") or 0),
                            error_details=summary.get("error_message"),
                            created_by=str(summary.get("triggered_by") or "Système")[:128],
                            current_phase=str(summary.get("status") or "completed")[:32],
                            progress_pct=100,
                            crawl_stop_reason=summary.get("crawl_stop_reason"),
                            completeness_ratio=summary.get("completeness_ratio"),
                            reconciliation_summary=summary.get("reconciliation_summary"),
                        )
                    )
                    await sess.commit()
        except Exception as e_db:
            logger.debug(f"[AoIngestionPipeline] DB batch persist skipped: {e_db}")

    async def run(
        self,
        max_pages: int = 5,
        include_awards: bool = True,
        year: int = 2026,
        triggered_by: str = "System",
        include_active: bool = True,
        full_backfill: bool = False,
        pub_window_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        if self.is_running:
            return {"status": "already_running", "ingested": 0, "awards_ingested": 0, "errors": 0}

        self.is_running = True
        self.abort_requested = False
        started_at = datetime.now(timezone.utc).isoformat()
        batch_id = f"BATCH-AO-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
        self.current_run = {
            "batch_id": batch_id,
            "started_at": started_at,
            "max_pages": max_pages,
            "include_awards": include_awards,
            "include_active": include_active,
            "triggered_by": triggered_by,
            "status": "in_progress",
            "phase": "listing_ao" if include_active else "listing_awards",
            "phase_label": (
                "Phase 1 : Scan des pages AO ouvertes (Atexo)"
                if include_active
                else f"Collecte Awards AO {year} ({max_pages}p)..."
            ),
            "progress_pct": 1.0,
            "current_page": 0,
            "total_pages": max_pages,
            "processed": 0,
            "total": 0,
            "remaining_count": 0,
            "current_item": "Connexion au portail Atexo PRADO...",
            "last_loaded_summary": "En attente 1er AO...",
            "next_waiting_summary": "Découverte des pages en cours...",
            "ingested": 0,
            "awards_ingested": 0,
            "errors": 0,
        }

        def _on_spider_progress(info: Dict[str, Any]) -> None:
            if not self.current_run:
                return
            stage = info.get("stage")
            if stage == "listing_ao":
                pg = max(1, int(info.get("page") or 1))
                tot_pg = max(1, int(info.get("total_pages") or max_pages))
                self.current_run.update({
                    "phase": "listing_ao",
                    "phase_label": f"Collecte pages AO ({pg}/{tot_pg})",
                    "current_page": pg,
                    "total_pages": tot_pg,
                    "processed": int(info.get("cards_found") or 0),
                    "total": tot_pg * 50,
                    "current_item": info.get("current_item") or "",
                    "progress_pct": round(min(25.0, (pg / tot_pg) * 25.0), 1),
                })
            elif stage == "enrich_details":
                proc = int(info.get("processed") or 0)
                tot = max(1, int(info.get("total") or 1))
                self.current_run.update({
                    "phase": "enrich_details",
                    "phase_label": f"Extraction détails & lots ({proc}/{tot})",
                    "processed": proc,
                    "total": tot,
                    "current_item": info.get("current_item") or "",
                    "progress_pct": round(25.0 + (proc / tot) * 35.0, 1),
                })
            elif stage == "listing_awards":
                pg = max(1, int(info.get("page") or 1))
                tot_pg = max(1, int(info.get("total_pages") or max_pages))
                pct_base = 80.0 if include_active else 2.0
                pct_span = 10.0 if include_active else 55.0
                self.current_run.update({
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
                    "phase": "enrich_ao_awards",
                    "phase_label": f"OCR JAL & Détails Awards ({proc}/{tot})",
                    "processed": proc,
                    "total": tot,
                    "current_item": info.get("current_item") or "",
                    "progress_pct": round(pct_base + (proc / tot) * pct_span, 1),
                })

        client = PortalHttpClient()
        ingested = 0
        awards_ingested = 0
        errors = 0
        err_msg = None
        was_cancelled = False
        error_samples: List[str] = []
        try:
            from sqlalchemy import select
            from src.models.tender import AoDetail, Award, Tender

            existing_ids: set[int] = set()
            existing_award_ids: set[int] = set()
            existing_deadlines: Dict[int, Any] = {}
            try:
                async with async_session_factory() as pre_session:
                    if include_active:
                        res_ids = await pre_session.execute(select(AoDetail.tender_id))
                        existing_ids = {int(r) for r in res_ids.scalars().all()}
                        try:
                            res_dl = await pre_session.execute(
                                select(Tender.portal_id, Tender.deadline_at).where(Tender.source_type == "ao")
                            )
                            for row in res_dl.all():
                                if isinstance(row, (tuple, list)) and len(row) >= 2:
                                    existing_deadlines[int(row[0])] = row[1]
                        except Exception:
                            pass
                    if include_awards:
                        res_aw_ids = await pre_session.execute(
                            select(Award.tender_id).where(Award.compound_ref_key.ilike("AO:%")).where(Award.tender_id.isnot(None))
                        )
                        existing_award_ids = {int(r) for r in res_aw_ids.scalars().all()}
            except Exception as e:
                logger.debug(f"Could not preload existing AO ids: {e}")

            early_stop_pages = 0 if (full_backfill or pub_window_days is not None) else 2
            spider = AoIngestionSpider(client)
            active_crawl_stats: Dict[str, Any] = {}
            awards_crawl_stats: Dict[str, Any] = {}
            ao_cards: List[Dict[str, Any]] = []
            total_aw_cards = 0
            failed_ao_pids: List[int] = []
            qa_null_dl = 0
            qa_null_buyer = 0
            if include_active:
                if pub_window_days is not None:
                    ao_cards = await spider.fetch_ao_by_pub_window(
                        days_back=pub_window_days,
                        max_pages=max_pages,
                        progress_cb=_on_spider_progress,
                        skip_detail_ids=existing_ids,
                        abort_check=lambda: self.abort_requested,
                    )
                else:
                    ao_cards = await spider.fetch_active_ao(
                        max_pages=max_pages,
                        progress_cb=_on_spider_progress,
                        skip_detail_ids=existing_ids,
                        abort_check=lambda: self.abort_requested,
                        early_stop_pages=early_stop_pages,
                    )
                active_crawl_stats = dict(getattr(spider, "last_active_stats", None) or {})
                if active_crawl_stats.get("stop_reason") in ("initial_get_failed", "initial_post_failed", "postback_failed", "duplicate_page"):
                    errors += 1
                    pf = active_crawl_stats.get("pages_fetched", 0)
                    reason = active_crawl_stats.get("stop_reason")
                    detail = active_crawl_stats.get("detail") or ""
                    if len(error_samples) < 3:
                        error_samples.append(f"Pagination AO arrêtée p.{pf}/{max_pages} ({reason}: {detail})"[:140])
                    try:
                        from src.ingestion.coordinator import IngestionCoordinator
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
                    if pid not in existing_ids:
                        return True
                    old_dl = existing_deadlines.get(pid)
                    new_dl = card.get("deadline_at")
                    if old_dl is not None and new_dl is not None and old_dl != new_dl:
                        return True
                    return False

                new_ao_cards = [c for c in ao_cards if _needs_ao_upsert(c)]
                skipped_existing = len(ao_cards) - len(new_ao_cards)
                if skipped_existing > 0:
                    logger.info(
                        f"[AoIngestionPipeline] Fast-skipped {skipped_existing} existing AO(s); "
                        f"upserting {len(new_ao_cards)} new AO(s)."
                    )
                total_ao_cards = len(new_ao_cards)
                upsert_end_pct = 80.0 if include_awards else 95.0
                if new_ao_cards:
                    async with async_session_factory() as session:
                        svc = AoIngestionService(session)
                        for idx, card in enumerate(new_ao_cards, start=1):
                            if self.abort_requested:
                                break
                            next_card = new_ao_cards[idx] if idx < total_ao_cards else None
                            if self.current_run:
                                self.current_run["current_item"] = f"#{card.get('portal_id')} • {str(card.get('title', ''))[:70]}"
                                self.current_run["remaining_count"] = max(0, total_ao_cards - idx)
                                self.current_run["next_waiting_summary"] = (
                                    f"#{next_card.get('portal_id')} (Prochain) • {next_card.get('buyer_name', '')}"
                                    if next_card
                                    else (f"Collecte Awards {year}..." if include_awards else "Finalisation...")
                                )
                            try:
                                if not card.get("deadline_at"):
                                    qa_null_dl += 1
                                if not card.get("buyer_name"):
                                    qa_null_buyer += 1
                                await svc.upsert_ao(card, batch_id=batch_id)
                                await session.commit()
                                ingested += 1
                                if self.current_run:
                                    lots_n = len(card.get("lots") or []) or 1
                                    self.current_run["last_loaded_summary"] = (
                                        f"#{card.get('portal_id')} • {lots_n} lot(s) • {card.get('buyer_name', '')}"
                                    )
                            except Exception as e:
                                await session.rollback()
                                errors += 1
                                pid_fail = int(card.get("portal_id") or 0)
                                if pid_fail:
                                    failed_ao_pids.append(pid_fail)
                                if len(error_samples) < 3:
                                    error_samples.append(f"AO #{card.get('portal_id')}: {str(e)[:120]}")
                                logger.warning(f"AO upsert failed for #{card.get('portal_id')}: {e}")
                            if self.current_run:
                                self.current_run.update({
                                    "phase": "upsert_ao",
                                    "phase_label": f"Phase 3 : Enregistrement AO {idx}/{max(1, total_ao_cards)} ({skipped_existing} ignorés)",
                                    "processed": idx,
                                    "total": total_ao_cards,
                                    "ingested": ingested,
                                    "errors": errors,
                                    "progress_pct": round(60.0 + (idx / max(1, total_ao_cards)) * (upsert_end_pct - 60.0), 1),
                                })
                elif self.current_run:
                    self.current_run.update({
                        "phase": "upsert_ao",
                        "phase_label": f"Phase 3 : 0 nouvel AO ({skipped_existing} déjà en base)",
                        "processed": 0,
                        "total": 0,
                        "progress_pct": upsert_end_pct,
                    })

            if include_awards and not self.abort_requested:
                aw_cards = await spider.fetch_ao_awards(
                    max_pages=max_pages,
                    year=year,
                    progress_cb=_on_spider_progress,
                    skip_award_ids=existing_award_ids,
                    abort_check=lambda: self.abort_requested,
                    enrich_details=include_active,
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
                        await ai_matching_agent.sync_avis_diagnoses_to_db(
                            session=score_sess,
                            profile_name="software_data",
                            limit=500,
                            force_refresh=False,
                        )
                except Exception as e_sc:
                    logger.debug(f"Post-AO AI scoring deferred: {e_sc}")
        except asyncio.CancelledError:
            was_cancelled = True
            err_msg = "Cycle AO interrompu avant la fin (redémarrage ou timeout worker)."
            logger.warning("[AoIngestionPipeline] Run cancelled mid-flight.")
        except Exception as e_fatal:
            err_msg = str(e_fatal)
            logger.error(f"[AoIngestionPipeline] Fatal error: {e_fatal}", exc_info=True)
        finally:
            await client.close()
            self.is_running = False

            try:
                from src.api.routes.feed import invalidate_feed_cache
                invalidate_feed_cache()
            except Exception:
                pass

            if was_cancelled or self.abort_requested:
                run_status = "interrupted"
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

            is_full_ao_scan = bool(include_active and full_backfill and pub_window_days is None)
            gate = IngestionCoordinator.evaluate_completeness_gate(
                portal_total=portal_tot_ao,
                unique_discovered=cards_discovered,
                pages_requested=int(active_crawl_stats.get("pages_requested") or max_pages) if include_active else max_pages,
                pages_succeeded=pages_fetched,
                failed_items_queued=len(failed_ao_pids),
                failed_pages_queued=len(active_crawl_stats.get("failed_pages") or []),
                is_full_scan=is_full_ao_scan,
            )
            if is_full_ao_scan and gate["passed"] and ao_cards:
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

            run_summary = {
                "batch_id": batch_id,
                "domain": "ao",
                "started_at": started_at,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "max_pages": max_pages,
                "pages_fetched": pages_fetched,
                "cards_discovered": cards_discovered,
                "crawl_stop_reason": crawl_stop_reason,
                "completeness_ratio": gate["completeness_ratio"],
                "reconciliation_summary": {
                    **gate,
                    "qa_null_deadlines": qa_null_dl,
                    "qa_null_buyers": qa_null_buyer,
                },
                "include_awards": include_awards,
                "triggered_by": triggered_by,
                "status": run_status,
                "ingested": ingested,
                "awards_ingested": awards_ingested,
                "errors": errors,
                "error_message": combined_err,
            }
            self.current_run = None
            self._persist_history(new_entry=run_summary)
            await self._save_ao_batch_to_db(run_summary)

        if was_cancelled:
            raise asyncio.CancelledError()

        logger.info(f"[AoIngestionPipeline] Finished ({run_status}): ingested={ingested}, awards={awards_ingested}, errors={errors}")
        return run_summary

    async def backfill_ao_awards(
        self,
        limit: int = 50,
        keyword: Optional[str] = None,
        triggered_by: str = "Admin",
    ) -> Dict[str, Any]:
        """
        Enriches archived AO award rows ('Attribué (Voir Avis AO)' or amount_ttc <= 0)
        by downloading their official Résultat Définitif PDFs (EntrepriseDownloadAvisJAL)
        and extracting real winner names & awarded amounts.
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
            async with async_session_factory() as s:
                stmt = (
                    select(Award, AoDetail)
                    .join(AoDetail, AoDetail.tender_id == Award.tender_id)
                    .where(Award.compound_ref_key.ilike("AO:%"))
                    .where(or_(Award.winner_name == "Attribué (Voir Avis AO)", Award.amount_ttc <= 0))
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
                    )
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
                        "awarded_amount_mad": enriched.get("awarded_amount_mad"),
                    }

            tasks = []
            for aw, det in rows:
                scanned += 1
                pid = int(aw.tender_id or det.tender_id)
                ref_c = int(det.ref_consultation or (pid - 10_000_000_000 if pid > 10_000_000_000 else pid))
                org_a = det.org_acronyme or ""
                url = det.portal_detail_url or (
                    f"https://www.marchespublics.gov.ma/?page=entreprise.EntrepriseDetailsConsultation"
                    f"&refConsultation={ref_c}&orgAcronyme={org_a}"
                )
                tasks.append(_fetch_one(aw.id, pid, ref_c, org_a, url, aw.reference or f"#{pid}"))

            results = await asyncio.gather(*tasks, return_exceptions=True)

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
                    changed = False
                    cur_w = (aw_row.winner_name or "").strip()
                    if cur_w.lower().endswith("acheteur public"):
                        aw_row.winner_name = re.sub(r"\s+acheteur\s+public$", "", cur_w, flags=re.IGNORECASE).strip() or cur_w
                        changed = True
                    new_w = (item.get("winner_name") or "").strip()
                    if new_w and (aw_row.winner_name or "").strip() in ("", "—", "Attribué (Voir Avis AO)"):
                        aw_row.winner_name = new_w
                        updated_winners += 1
                        changed = True
                    new_amt = item.get("awarded_amount_mad")
                    if new_amt and float(new_amt) > 0 and float(aw_row.amount_ttc or 0) <= 0:
                        aw_row.amount_ttc = Decimal(str(round(float(new_amt), 2)))
                        updated_amounts += 1
                        changed = True
                    if changed and len(sample_updates) < 10:
                        sample_updates.append({
                            "tender_id": item["tender_id"],
                            "winner_name": aw_row.winner_name,
                            "amount_ttc": float(aw_row.amount_ttc or 0),
                        })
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
        }


ao_ingestion_manager = AoIngestionPipeline()
