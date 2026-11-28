import logging
from typing import Any, Dict

from src.database.session import async_session_factory
from src.ingestion.ao.service import AoIngestionService
from src.ingestion.ao.spider import AoIngestionSpider
from src.scraper.client import PortalHttpClient

logger = logging.getLogger(__name__)


class AoIngestionPipeline:
    """End-to-end Appels d'Offres (AO) ingestion & post-ingestion AI scoring."""

    async def run(self, max_pages: int = 2) -> Dict[str, Any]:
        client = PortalHttpClient()
        ingested = 0
        errors = 0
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

            # Score newly ingested AO tenders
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
        finally:
            await client.close()

        logger.info(f"[AoIngestionPipeline] Completed: ingested={ingested}, errors={errors}")
        return {"ingested": ingested, "errors": errors}
