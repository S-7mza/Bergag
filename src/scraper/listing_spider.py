import asyncio
import hashlib
import logging
from typing import Tuple, Optional
from src.scraper.client import PortalHttpClient
from src.scraper.parser import parse_listing_page, parse_total_results
from src.models.raw import RawIngestionLog

logger = logging.getLogger(__name__)

class ListingSpider:
    """
    Crawls active BDC listings from /bdc/entreprise/consultation/
    using pageSize=50 for high efficiency and captures immutable raw snapshots.
    """
    def __init__(self, client: PortalHttpClient):
        self.client = client
        self.last_active_stats: dict = {}

    async def fetch_page(self, page: int = 1, page_size: int = 50) -> Tuple[RawIngestionLog, list[dict]]:
        url = f"/bdc/entreprise/consultation/?search_consultation_entreprise[pageSize]={page_size}&page={page}"
        logger.info(f"ListingSpider: Fetching page {page} with pageSize={page_size}")
        
        html = await self.client.get(url)
        content_hash = hashlib.sha256(html.encode('utf-8')).hexdigest()

        raw_log = RawIngestionLog(
            source_url=url,
            portal_id=None,
            page_type="listing",
            http_status=200,
            html_content=html,
            content_hash=content_hash,
            scraper_version="1.0.0"
        )

        cards = parse_listing_page(html)
        logger.info(f"ListingSpider: Parsed {len(cards)} tender cards from page {page}")
        
        return raw_log, cards

    async def fetch_active(self, page: int = 1, page_size: int = 50) -> Tuple[RawIngestionLog, list[dict], int]:
        """
        Fetches active consultations (submission deadline not arrived yet).
        Returns (raw_log, cards, total_active_count).
        """
        url = f"/bdc/entreprise/consultation/?search_consultation_entreprise[pageSize]={page_size}&page={page}"
        logger.info(f"ListingSpider: Fetching active listings page {page} with pageSize={page_size}")
        
        html = await self.client.get(url)
        content_hash = hashlib.sha256(html.encode('utf-8')).hexdigest()

        raw_log = RawIngestionLog(
            source_url=url,
            portal_id=None,
            page_type="listing_active",
            http_status=200,
            html_content=html,
            content_hash=content_hash,
            scraper_version="1.0.0"
        )

        cards = parse_listing_page(html)
        total_results = parse_total_results(html)
        if total_results == 0 and cards:
            total_results = len(cards)

        logger.info(f"ListingSpider: Found {total_results} active consultations on portal ({len(cards)} on page {page})")
        return raw_log, cards, total_results

    async def fetch_all_active_cards(
        self,
        max_pages: int = 50,
        concurrency: int = 4
    ) -> Tuple[int, list[dict]]:
        """
        Exhaustively fetches all active consultation cards across all available active pages.
        Returns (portal_total_count, all_active_cards).
        """
        raw_log, first_page_cards, total_count = await self.fetch_active(page=1, page_size=50)
        all_cards = list(first_page_cards)
        self.last_active_stats = {
            "pages_requested": 1,
            "pages_succeeded": 1,
            "failed_pages": [],
            "portal_total": total_count,
            "cards_discovered": len(all_cards),
            "raw_logs": [raw_log] if raw_log else [],
        }
        if total_count <= 50:
            return total_count, all_cards

        pages_needed = min(max_pages, (total_count + 49) // 50)
        remaining_pages = list(range(2, pages_needed + 1))
        failed_pages: list[int] = []
        raw_logs: list[RawIngestionLog] = [raw_log] if raw_log else []
        pages_succeeded = 1

        # Fetch in concurrent chunks to be polite to the WAF while fast
        for i in range(0, len(remaining_pages), concurrency):
            chunk = remaining_pages[i:i + concurrency]
            async def _fetch_one(p: int):
                try:
                    p_log, cards, _ = await self.fetch_active(page=p, page_size=50)
                    return p, p_log, cards, None
                except Exception as e:
                    logger.warning(f"ListingSpider: Failed to fetch active page {p}: {e}")
                    return p, None, [], str(e)
            chunk_results = await asyncio.gather(*[_fetch_one(p) for p in chunk])
            for p_num, p_log, res_cards, p_err in chunk_results:
                if p_err:
                    failed_pages.append(p_num)
                else:
                    pages_succeeded += 1
                    if p_log is not None:
                        raw_logs.append(p_log)
                    all_cards.extend(res_cards)
            if i + concurrency < len(remaining_pages):
                await asyncio.sleep(0.3)

        self.last_active_stats = {
            "pages_requested": pages_needed,
            "pages_succeeded": pages_succeeded,
            "failed_pages": failed_pages,
            "portal_total": total_count,
            "cards_discovered": len(all_cards),
            "raw_logs": raw_logs,
        }
        logger.info(f"ListingSpider: Exhaustive active crawl completed: {len(all_cards)}/{total_count} cards gathered across {pages_succeeded}/{pages_needed} pages (failed={failed_pages}).")
        return total_count, all_cards

    @staticmethod
    def _to_portal_iso_date(raw_date: str) -> str:
        """Converts DD/MM/YYYY (or DD-MM-YYYY) to YYYY-MM-DD required by marchespublics.gov.ma fp-date inputs."""
        s = (raw_date or "").strip()
        if not s:
            return s
        parts = s.replace("-", "/").split("/")
        if len(parts) == 3:
            if len(parts[0]) == 4:
                return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
            return f"{int(parts[2]):04d}-{int(parts[1]):02d}-{int(parts[0]):02d}"
        return s

    async def fetch_by_date(
        self, 
        date_str: str, 
        end_date_str: Optional[str] = None,
        page: int = 1, 
        page_size: int = 50
    ) -> Tuple[RawIngestionLog, list[dict], int]:
        """
        Fetches consultations filtered by official publication date or date range ('Date de mise en ligne').
        Returns (raw_log, cards, total_matching_results).
        """
        start_iso = self._to_portal_iso_date(date_str)
        end_iso = self._to_portal_iso_date(end_date_str or date_str)
        url = (
            f"/bdc/entreprise/consultation/?"
            f"search_consultation_entreprise[dateMiseEnLigneStart]={start_iso}&"
            f"search_consultation_entreprise[dateMiseEnLigneEnd]={end_iso}&"
            f"search_consultation_entreprise[pageSize]={page_size}&page={page}"
        )
        logger.info(f"ListingSpider: Fetching for publication range {start_iso} -> {end_iso} (page {page}, size {page_size})")
        
        html = await self.client.get(url)
        content_hash = hashlib.sha256(html.encode('utf-8')).hexdigest()

        raw_log = RawIngestionLog(
            source_url=url,
            portal_id=None,
            page_type="listing_by_date",
            http_status=200,
            html_content=html,
            content_hash=content_hash,
            scraper_version="1.0.0"
        )

        cards = parse_listing_page(html)
        total_results = parse_total_results(html)
        if total_results == 0 and cards:
            total_results = len(cards)

        logger.info(f"ListingSpider: For date {date_str}, found {total_results} total results on portal ({len(cards)} cards on page {page})")
        return raw_log, cards, total_results

    async def probe_pub_window_with_ids(self, start_date, end_date) -> Tuple[int, list[int]]:
        """Single-request BDC date probe returning `(portal_total_count, page1_portal_ids)`."""
        s_str = start_date.strftime("%Y-%m-%d")
        e_str = end_date.strftime("%Y-%m-%d")
        _, cards, total_count = await self.fetch_by_date(s_str, end_date_str=e_str, page=1, page_size=50)
        pids = [int(c["portal_id"]) for c in cards if c.get("portal_id")]
        return int(total_count or len(pids)), pids

    async def binary_locate_first_missing_bdc(
        self,
        db_active_ids: set[int],
        *,
        page_size: int = 50,
        max_pages: int = 80,
    ) -> dict:
        """
        O(log P) binary search across stateless TGR BDC listing pages to pinpoint
        the first page containing a consultation not present in `db_active_ids`.
        """
        from src.ingestion.window_reconciler import binary_locate_first_missing_page

        _, p1_cards, portal_total = await self.fetch_active(page=1, page_size=page_size)
        p1_ids = [int(c["portal_id"]) for c in p1_cards if c.get("portal_id")]
        total_pages = min(max_pages, max(1, (int(portal_total or 0) + page_size - 1) // page_size))

        p1_missing = [pid for pid in p1_ids if pid not in db_active_ids]
        if p1_missing:
            return {
                "found": True,
                "method": "page_1_hit",
                "first_missing_page": 1,
                "missing_ids_sample": p1_missing[:25],
                "portal_total": portal_total,
                "total_pages": total_pages,
                "probes": 1,
                "trace": [{"page": 1, "decision": "hit_page_1", "missing_on_page": len(p1_missing)}],
            }

        async def _fetch_page_ids(p_num: int) -> list[int]:
            _, p_cards, _ = await self.fetch_active(page=p_num, page_size=page_size)
            return [int(c["portal_id"]) for c in p_cards if c.get("portal_id")]

        loc = await binary_locate_first_missing_page(
            total_pages,
            _fetch_page_ids,
            db_active_ids,
            page_size=page_size,
        )
        loc["method"] = "binary_page_search"
        loc["portal_total"] = portal_total
        loc["probes"] = int(loc.get("probes") or 0) + 1
        return loc

