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
        self.current_run: Optional[Dict[str, Any]] = None
        self.history: List[Dict[str, Any]] = self._load_history()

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
        started_at = datetime.now(timezone.utc).isoformat()
        self.current_run = {
            "started_at": started_at,
            "max_pages": max_pages,
            "include_awards": include_awards,
            "triggered_by": triggered_by,
            "status": "in_progress",
            "ingested": 0,
            "awards_ingested": 0,
            "errors": 0,
        }

        client = PortalHttpClient()
        ingested = 0
        awards_ingested = 0
        errors = 0
        err_msg = None
        try:
            spider = AoIngestionSpider(client)
            ao_cards = await spider.fetch_active_ao(max_pages=max_pages)
            async with async_session_factory() as session:
                svc = AoIngestionService(session)
                for card in ao_cards:
                    try:
                        await svc.upsert_ao(card)
                        await session.commit()
                        ingested += 1
                    except Exception as e:
                        await session.rollback()
                        errors += 1
                        logger.warning(f"AO upsert failed for #{card.get('portal_id')}: {e}")

            if include_awards:
                aw_cards = await spider.fetch_ao_awards(max_pages=max_pages, year=year)
                async with async_session_factory() as aw_session:
                    aw_svc = AoIngestionService(aw_session)
                    for aw_card in aw_cards:
                        try:
                            await aw_svc.upsert_ao_award(aw_card)
                            await aw_session.commit()
                            awards_ingested += 1
                        except Exception as e_aw:
                            await aw_session.rollback()
                            errors += 1
                            logger.warning(f"AO award upsert failed for #{aw_card.get('portal_id')}: {e_aw}")

            if ingested > 0:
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


ao_ingestion_manager = AoIngestionPipeline()
