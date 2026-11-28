import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from src.scraper.client import PortalHttpClient
from src.scraper.parser import clean_text, parse_date

logger = logging.getLogger(__name__)

AO_PORTAL_ID_OFFSET = 10_000_000_000


def _parse_mad_amount(text: str) -> Optional[float]:
    if not text:
        return None
    cleaned = text.replace("\xa0", " ").replace(" ", "")
    m = re.search(r"(\d+(?:[.,]\d{1,2})?)", cleaned)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "."))
    except ValueError:
        return None


class AoIngestionSpider:
    """
    Parses and fetches formal Appels d'Offres (AOO / AOR) from the Atexo portal
    (/index.php?page=entreprise.EntrepriseAdvancedSearch&AllCons).
    """

    def __init__(self, client: PortalHttpClient):
        self.client = client
        self.search_url = "/index.php?page=entreprise.EntrepriseAdvancedSearch&AllCons"

    def parse_ao_listing(self, html: str) -> List[Dict[str, Any]]:
        soup = BeautifulSoup(html, "html.parser")
        rows = soup.select(".table-results tbody tr, .search-results-item, tr[id*='ligne']")
        results: List[Dict[str, Any]] = []

        for idx, row in enumerate(rows, start=1):
            ref_el = row.select_one(".reference, td:nth-child(2)")
            title_el = row.select_one(".objet, td:nth-child(3)")
            buyer_el = row.select_one(".organisme, td:nth-child(4)")
            deadline_el = row.select_one(".date-limite, td:nth-child(5)")
            link_el = row.select_one("a[href*='EntrepriseDetailConsultation']")

            if not title_el:
                continue

            ref = clean_text(ref_el.get_text()) if ref_el else f"AO-{idx}"
            title = clean_text(title_el.get_text())
            buyer_name = clean_text(buyer_el.get_text()) if buyer_el else "Organisme Public"
            deadline_raw = clean_text(deadline_el.get_text()) if deadline_el else None

            href = link_el.get("href", "") if link_el else ""
            ref_consultation = None
            org_acronyme = ""
            if href:
                parsed = urlparse(href)
                qs = parse_qs(parsed.query)
                raw_id = (qs.get("refConsultation") or qs.get("idLigne") or qs.get("consultationId") or [None])[0]
                if raw_id and str(raw_id).isdigit():
                    ref_consultation = int(raw_id)
                org_acronyme = (qs.get("orgAcronyme") or [""])[0]

            if ref_consultation is None:
                m_id = re.search(r"(?:refConsultation|idLigne|consultationId)=(\d+)", href or "")
                ref_consultation = int(m_id.group(1)) if m_id else (900000 + idx)

            portal_id = AO_PORTAL_ID_OFFSET + ref_consultation
            detail_url = (
                f"https://www.marchespublics.gov.ma{href}"
                if href.startswith("/")
                else (
                    href
                    if href.startswith("http")
                    else f"https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailConsultation&refConsultation={ref_consultation}&orgAcronyme={org_acronyme}"
                )
            )

            low_title = title.lower()
            if "travaux" in low_title or "construction" in low_title or "aménagement" in low_title:
                cat = "Travaux"
            elif "étude" in low_title or "etude" in low_title or "développement" in low_title or "maintenance" in low_title or "prestation" in low_title:
                cat = "Services"
            else:
                cat = "Fournitures"

            proc_type = "AOR" if "restreint" in (row.get_text(" ", strip=True).lower()) else "AOO"

            results.append({
                "portal_id": portal_id,
                "ref_consultation": ref_consultation,
                "org_acronyme": org_acronyme,
                "source_type": "ao",
                "reference": ref[:64],
                "title": title,
                "buyer_name": buyer_name,
                "main_category": cat,
                "procedure_type": proc_type,
                "deadline_at": parse_date(deadline_raw),
                "published_at": datetime.now(timezone.utc),
                "portal_detail_url": detail_url,
                "status": "active",
            })

        return results

    def parse_ao_detail(
        self,
        html: str,
        ref_consultation: int,
        org_acronyme: str = "",
        base_card: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        soup = BeautifulSoup(html, "html.parser")
        full_text = soup.get_text(" ", strip=True)
        low = full_text.lower()

        data = dict(base_card or {})
        data.setdefault("portal_id", AO_PORTAL_ID_OFFSET + ref_consultation)
        data.setdefault("ref_consultation", ref_consultation)
        data.setdefault("org_acronyme", org_acronyme)
        data.setdefault("source_type", "ao")

        # Estimation & Caution provisoire
        est_match = re.search(r"estimation[^:\d]{0,30}[:\s]+([\d\s.,]+)\s*(?:dh|mad)", low)
        caution_match = re.search(r"caution\s+provisoire[^:\d]{0,30}[:\s]+([\d\s.,]+)\s*(?:dh|mad)", low)
        data["estimation_mad"] = _parse_mad_amount(est_match.group(1)) if est_match else None
        data["caution_provisoire_mad"] = _parse_mad_amount(caution_match.group(1)) if caution_match else None

        # Attribution mode
        if "mieux-disant" in low or "mieux disant" in low or "offre économiquement la plus avantageuse" in low:
            data["attribution_mode"] = "Mieux-disant"
        else:
            data["attribution_mode"] = "Moins-disant"

        # Visite des lieux
        visite_obligatoire = bool(re.search(r"visite\s+(?:des\s+lieux|obligatoire)", low))
        data["visite_obligatoire"] = visite_obligatoire
        visite_date_m = re.search(r"visite[^.\n]{0,60}?(\d{2}/\d{2}/\d{4}(?:\s+\d{2}[:h]\d{2})?)", low)
        data["visite_date"] = visite_date_m.group(1) if visite_date_m else None

        # DCE link
        dce_el = soup.select_one("a[href*='TelechargerDce'], a[href*='EntrepriseDownloadDce']")
        if dce_el and dce_el.get("href"):
            dce_href = dce_el["href"]
            data["dce_url"] = (
                f"https://www.marchespublics.gov.ma{dce_href}"
                if dce_href.startswith("/")
                else dce_href
            )
        else:
            data["dce_url"] = None

        # Lots extraction
        lots: List[Dict[str, Any]] = []
        lot_blocks = soup.select(".lot-item, tr[class*='lot'], .panel-lot")
        if lot_blocks:
            for idx, lb in enumerate(lot_blocks, start=1):
                l_txt = clean_text(lb.get_text(" "))
                l_est_m = re.search(r"estimation[^:\d]{0,20}[:\s]+([\d\s.,]+)", l_txt.lower())
                l_caut_m = re.search(r"caution[^:\d]{0,20}[:\s]+([\d\s.,]+)", l_txt.lower())
                lots.append({
                    "lot_num": idx,
                    "title": l_txt[:300],
                    "estimation_mad": _parse_mad_amount(l_est_m.group(1)) if l_est_m else None,
                    "caution_mad": _parse_mad_amount(l_caut_m.group(1)) if l_caut_m else None,
                })
        else:
            # Regex fallback for "Lot n° 1 : ..."
            for m_lot in re.finditer(r"lot\s*(?:n[°o]?\s*)?(\d+)\s*[:\-–]\s*([^\n.;]{8,220})", full_text, re.IGNORECASE):
                lots.append({
                    "lot_num": int(m_lot.group(1)),
                    "title": clean_text(m_lot.group(2)),
                    "estimation_mad": None,
                    "caution_mad": None,
                })

        data["lots"] = lots
        data["references_requises"] = (
            ["Attestations de référence similaires exigées"] if "attestation" in low or "référence" in low else []
        )
        return data

    async def fetch_active_ao(self, max_pages: int = 2) -> List[Dict[str, Any]]:
        """Fetches active AO cards and enriches them with detail page metadata."""
        all_cards: List[Dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            url = self.search_url if page == 1 else f"{self.search_url}&page={page}"
            try:
                html = await self.client.get(url)
                cards = self.parse_ao_listing(html)
                if not cards:
                    break
                all_cards.extend(cards)
            except Exception as e:
                logger.warning(f"AoIngestionSpider listing page {page} failed: {e}")
                break

        sem = asyncio.Semaphore(2)

        async def _enrich(card: Dict[str, Any]) -> Dict[str, Any]:
            async with sem:
                try:
                    detail_html = await self.client.get(card["portal_detail_url"])
                    return self.parse_ao_detail(
                        detail_html,
                        ref_consultation=card["ref_consultation"],
                        org_acronyme=card.get("org_acronyme", ""),
                        base_card=card,
                    )
                except Exception as e:
                    logger.debug(f"AO detail fetch failed for #{card['ref_consultation']}: {e}")
                    return card

        if not all_cards:
            return []
        return list(await asyncio.gather(*[_enrich(c) for c in all_cards]))
