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
        self.history: List[Dict[str, Any]] = self._load_history()

    def request_abort(self) -> None:
        self.abort_requested = True

    def _load_history(self) -> List[Dict[str, Any]]:
        if not self.ledger_path.exists():
            return []
        try:
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, list) else []
        except Exception:
            return []

    def _persist_history(self) -> None:
        try:
            self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.ledger_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.history[:30], ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.ledger_path)
        except Exception as e:
            logger.warning(f"Could not persist AO ingestion ledger: {e}")

    def get_state(self) -> Dict[str, Any]:
        return {
            "is_running": self.is_running,
            "current_run": self.current_run,
            "last_run": self.history[0] if self.history else None,
            "history": self.history[:15],
        }

    async def run(
        self,
        max_pages: int = 5,
        include_awards: bool = True,
        year: int = 2026,
        triggered_by: str = "System",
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
            "triggered_by": triggered_by,
            "status": "in_progress",
            "phase": "listing_ao",
            "phase_label": "Phase 1 : Scan des pages AO ouvertes (Atexo)",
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
                self.current_run.update({
                    "phase": "listing_awards",
                    "phase_label": f"Collecte Awards 2026 ({pg}/{tot_pg})",
                    "current_page": pg,
                    "total_pages": tot_pg,
                    "processed": int(info.get("cards_found") or 0),
                    "total": tot_pg * 50,
                    "current_item": info.get("current_item") or "",
                    "progress_pct": round(80.0 + (pg / tot_pg) * 10.0, 1),
                })

        client = PortalHttpClient()
        ingested = 0
        awards_ingested = 0
        errors = 0
        err_msg = None
        try:
            from sqlalchemy import select
            from src.models.tender import AoDetail

            existing_ids: set[int] = set()
            try:
                async with async_session_factory() as pre_session:
                    res_ids = await pre_session.execute(select(AoDetail.tender_id))
                    existing_ids = {int(r) for r in res_ids.scalars().all()}
            except Exception as e:
                logger.debug(f"Could not preload existing AO ids: {e}")

            spider = AoIngestionSpider(client)
            ao_cards = await spider.fetch_active_ao(
                max_pages=max_pages,
                progress_cb=_on_spider_progress,
                skip_detail_ids=existing_ids,
            )
            total_ao_cards = len(ao_cards)
            upsert_end_pct = 80.0 if include_awards else 95.0
            async with async_session_factory() as session:
                svc = AoIngestionService(session)
                for idx, card in enumerate(ao_cards, start=1):
                    if self.abort_requested:
                        break
                    next_card = ao_cards[idx] if idx < total_ao_cards else None
                    if self.current_run:
                        self.current_run["current_item"] = f"#{card.get('portal_id')} • {str(card.get('title', ''))[:70]}"
                        self.current_run["remaining_count"] = max(0, total_ao_cards - idx)
                        self.current_run["next_waiting_summary"] = (
                            f"#{next_card.get('portal_id')} (Prochain) • {next_card.get('buyer_name', '')}"
                            if next_card
                            else ("Collecte Awards 2026..." if include_awards else "Finalisation...")
                        )
                    try:
                        await svc.upsert_ao(card)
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
                        logger.warning(f"AO upsert failed for #{card.get('portal_id')}: {e}")
                    if self.current_run:
                        self.current_run.update({
                            "phase": "upsert_ao",
                            "phase_label": f"Phase 3 : Enregistrement AO {idx}/{max(1, total_ao_cards)}",
                            "processed": idx,
                            "total": total_ao_cards,
                            "ingested": ingested,
                            "errors": errors,
                            "progress_pct": round(60.0 + (idx / max(1, total_ao_cards)) * (upsert_end_pct - 60.0), 1),
                        })

            if include_awards:
                aw_cards = await spider.fetch_ao_awards(max_pages=max_pages, year=year, progress_cb=_on_spider_progress)
                total_aw_cards = len(aw_cards)
                async with async_session_factory() as aw_session:
                    aw_svc = AoIngestionService(aw_session)
                    for idx_aw, aw_card in enumerate(aw_cards, start=1):
                        try:
                            await aw_svc.upsert_ao_award(aw_card)
                            await aw_session.commit()
                            awards_ingested += 1
                        except Exception as e_aw:
                            await aw_session.rollback()
                            errors += 1
                            logger.warning(f"AO award upsert failed for #{aw_card.get('portal_id')}: {e_aw}")
                        if self.current_run:
                            self.current_run.update({
                                "phase": "upsert_awards",
                                "phase_label": f"Enregistrement Awards 2026 ({idx_aw}/{max(1, total_aw_cards)})",
                                "processed": idx_aw,
                                "total": total_aw_cards,
                                "current_item": f"{aw_card.get('reference', '')} — {str(aw_card.get('title', ''))[:70]}",
                                "awards_ingested": awards_ingested,
                                "errors": errors,
                                "progress_pct": round(90.0 + (idx_aw / max(1, total_aw_cards)) * 5.0, 1),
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

        run_summary = {
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "max_pages": max_pages,
            "include_awards": include_awards,
            "triggered_by": triggered_by,
            "status": "failed" if err_msg else "completed",
            "ingested": ingested,
            "awards_ingested": awards_ingested,
            "errors": errors,
            "error_message": err_msg,
        }
        self.current_run = None
        self.history.insert(0, run_summary)
        self._persist_history()

        logger.info(f"[AoIngestionPipeline] Completed: ingested={ingested}, awards={awards_ingested}, errors={errors}")
        return run_summary

    async def backfill_ao_awards(
        self,
        limit: int = 50,
        keyword: Optional[str] = None,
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

            sem = asyncio.Semaphore(2)

            async def _fetch_one(aw_id: Any, tid: int, ref_c: int, org_a: str, url: str) -> Dict[str, Any]:
                async with sem:
                    enriched = await spider.enrich_award_from_url(
                        portal_detail_url=url,
                        ref_consultation=ref_c,
                        org_acronyme=org_a,
                    )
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
                tasks.append(_fetch_one(aw.id, pid, ref_c, org_a, url))

            results = await asyncio.gather(*tasks, return_exceptions=True)

            async with async_session_factory() as s_upd:
                for item in results:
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

        try:
            from src.api.routes.feed import _SIMILAR_AWARDS_CACHE
            _SIMILAR_AWARDS_CACHE.clear()
        except Exception:
            pass

        return {
            "success": True,
            "scanned": scanned,
            "updated_winners": updated_winners,
            "updated_amounts": updated_amounts,
            "errors": errors,
            "samples": sample_updates,
        }


ao_ingestion_manager = AoIngestionPipeline()
