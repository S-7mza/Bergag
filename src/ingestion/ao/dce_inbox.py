import json
import logging
import re
import shutil
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.settings import settings
from src.ingestion.ao.spider import AO_PORTAL_ID_OFFSET, AoIngestionSpider
from src.models.tender import AoDetail, Tender
from src.scraper.client import PortalHttpClient

logger = logging.getLogger(__name__)

AO_EXTRA_CACHE_DIR = Path("data/ao_details_cache")
ATTACHMENTS_CACHE_DIR = Path("data/attachments")
DEFAULT_DCE_INBOX_DIR = Path("data/dce_inbox")

EXTRA_KEYS = (
    "procedure_label",
    "domaines_activite",
    "modalites_reponse",
    "execution_location",
    "lieu_ouverture_plis",
    "adresse_retrait",
    "adresse_depot",
    "tpe_pme_reserved",
    "considerations_env",
    "qualifications",
    "agrements",
    "echantillons_prospectus",
    "reunion_info",
    "variante_autorisee",
    "contact_administratif",
    "dce_size_label",
)


def _ao_cache_path(portal_id: int) -> Path:
    AO_EXTRA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return AO_EXTRA_CACHE_DIR / f"ao_{portal_id}.json"


def load_ao_extra_cache(portal_id: int) -> Dict[str, Any]:
    path = AO_EXTRA_CACHE_DIR / f"ao_{portal_id}.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug(f"Failed to read AO cache for #{portal_id}: {e}")
        return {}


def save_ao_extra_cache(portal_id: int, parsed: Dict[str, Any]) -> Dict[str, Any]:
    extra = {k: parsed.get(k) for k in EXTRA_KEYS if parsed.get(k) is not None}
    if not extra:
        return {}
    try:
        _ao_cache_path(portal_id).write_text(
            json.dumps(extra, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        logger.debug(f"Failed to write AO cache for #{portal_id}: {e}")
    return extra


async def ensure_ao_enriched(
    tender: Tender,
    ao_row: Optional[AoDetail],
    session: AsyncSession,
) -> Dict[str, Any]:
    """
    Loads rich EntrepriseDetailConsultation metadata from disk cache, or fetches & caches it
    automatically on first view if missing so every AO popup shows full specs with zero clicks.
    """
    portal_id = int(tender.portal_id)
    cached = load_ao_extra_cache(portal_id)
    if cached:
        return cached

    detail_url = ao_row.portal_detail_url if ao_row and ao_row.portal_detail_url else None
    if not detail_url and ao_row and ao_row.ref_consultation:
        detail_url = (
            f"https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailConsultation"
            f"&refConsultation={ao_row.ref_consultation}&orgAcronyme={ao_row.org_acronyme or ''}"
        )
    if not detail_url:
        return {}

    ref_c = (
        int(ao_row.ref_consultation)
        if ao_row and ao_row.ref_consultation
        else (portal_id - AO_PORTAL_ID_OFFSET if portal_id > AO_PORTAL_ID_OFFSET else portal_id)
    )
    org_a = ao_row.org_acronyme if ao_row else ""

    client = PortalHttpClient()
    try:
        html = await client.get(detail_url)
        spider = AoIngestionSpider(client)
        parsed = spider.parse_ao_detail(html, ref_consultation=ref_c, org_acronyme=org_a)
        extra = save_ao_extra_cache(portal_id, parsed)

        if parsed.get("execution_location") and (not tender.execution_location or tender.execution_location == "Maroc"):
            tender.execution_location = parsed["execution_location"]
        if ao_row:
            if parsed.get("estimation_mad") is not None and ao_row.estimation_mad is None:
                ao_row.estimation_mad = parsed["estimation_mad"]
            if parsed.get("caution_provisoire_mad") is not None and ao_row.caution_provisoire_mad is None:
                ao_row.caution_provisoire_mad = parsed["caution_provisoire_mad"]
            if parsed.get("lots") and not ao_row.lots:
                ao_row.lots = parsed["lots"]
            if parsed.get("references_requises") and not ao_row.references_requises:
                ao_row.references_requises = parsed["references_requises"]
        await session.commit()
        return extra
    except Exception as e:
        logger.debug(f"Live AO detail enrichment skipped for #{portal_id}: {e}")
        return {}
    finally:
        await client.close()


def _get_inbox_dirs(extra_dirs: Optional[List[Path]] = None) -> List[Path]:
    dirs: List[Path] = [DEFAULT_DCE_INBOX_DIR]
    if settings.dce_inbox_dir:
        dirs.append(Path(settings.dce_inbox_dir).expanduser())
    try:
        from src.api.routes.company_profile import COMPANY_PROFILE_PATH, load_company_profile

        if COMPANY_PROFILE_PATH.exists():
            saved_dir = (load_company_profile().get("dce_inbox_dir") or "").strip()
            if saved_dir:
                dirs.append(Path(saved_dir).expanduser())
    except Exception:
        pass
    if extra_dirs:
        dirs.extend(extra_dirs)
    seen = set()
    unique: List[Path] = []
    for d in dirs:
        try:
            res = d.resolve()
        except Exception:
            res = d
        if res not in seen and d.exists() and d.is_dir():
            seen.add(res)
            unique.append(d)
    return unique


def _reference_tokens(reference: Optional[str]) -> List[str]:
    if not reference:
        return []
    raw = reference.strip().upper()
    tokens = {raw}
    tokens.add(re.sub(r"[/\\\s]+", "_", raw))
    tokens.add(re.sub(r"[/\\\s]+", "-", raw))
    tokens.add(re.sub(r"[^A-Z0-9]", "", raw))
    return [t for t in tokens if len(t) >= 4]


def _zip_matches_tender(
    zip_path: Path,
    ref_consultation: Optional[int],
    reference: Optional[str],
) -> bool:
    """Matches an inbox .zip by refConsultation or consultation reference in filename or entry names."""
    if not zip_path.is_file() or zip_path.suffix.lower() != ".zip":
        return False
    try:
        if zip_path.stat().st_size == 0:
            return False
    except OSError:
        return False

    name_upper = zip_path.name.upper()
    ref_c_str = str(ref_consultation) if ref_consultation else ""
    ref_tokens = _reference_tokens(reference)

    if ref_c_str and len(ref_c_str) >= 5 and ref_c_str in name_upper:
        return True
    if any(tok in name_upper for tok in ref_tokens):
        return True

    try:
        if not zipfile.is_zipfile(zip_path):
            return False
        with zipfile.ZipFile(zip_path, "r") as zf:
            members_blob = " ".join(zf.namelist()).upper()
            if ref_c_str and len(ref_c_str) >= 5 and ref_c_str in members_blob:
                return True
            if any(tok in members_blob for tok in ref_tokens):
                return True
    except Exception:
        return False
    return False


def scan_and_match_dce_for_tender(
    portal_id: int,
    ref_consultation: Optional[int],
    reference: Optional[str],
    extra_dirs: Optional[List[Path]] = None,
) -> Optional[Path]:
    """
    Automatically finds a downloaded DCE .zip in data/dce_inbox/ (or DCE_INBOX_DIR)
    matching this AO and caches it to data/attachments/tender_{portal_id}.zip.
    """
    ATTACHMENTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    target = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"
    if target.exists() and target.stat().st_size > 0:
        return target

    for inbox_dir in _get_inbox_dirs(extra_dirs):
        try:
            candidates = sorted(
                inbox_dir.glob("*.zip"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            continue
        for zip_path in candidates:
            if _zip_matches_tender(zip_path, ref_consultation, reference):
                try:
                    shutil.copy2(zip_path, target)
                    logger.info(f"Auto-matched DCE ZIP {zip_path.name} -> {target.name}")
                    return target
                except Exception as e:
                    logger.warning(f"Failed copying matched DCE {zip_path}: {e}")
    return None


async def scan_dce_inbox_all(
    session: AsyncSession,
    extra_dirs: Optional[List[Path]] = None,
) -> Dict[str, Any]:
    """Scans DCE inbox directories and binds all matching .zip files to active AO tenders."""
    DEFAULT_DCE_INBOX_DIR.mkdir(parents=True, exist_ok=True)
    stmt = select(Tender, AoDetail).outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id).where(
        Tender.source_type == "ao"
    )
    rows = (await session.execute(stmt)).all()
    matched: List[int] = []
    for tender, ao_row in rows:
        ref_c = (
            ao_row.ref_consultation
            if ao_row and ao_row.ref_consultation
            else (tender.portal_id - AO_PORTAL_ID_OFFSET if tender.portal_id > AO_PORTAL_ID_OFFSET else tender.portal_id)
        )
        found = scan_and_match_dce_for_tender(
            portal_id=int(tender.portal_id),
            ref_consultation=ref_c,
            reference=tender.reference,
            extra_dirs=extra_dirs,
        )
        if found:
            if not tender.attachment_available:
                tender.attachment_available = True
            matched.append(int(tender.portal_id))
    if matched:
        await session.commit()
    return {
        "scanned_ao_count": len(rows),
        "matched_count": len(matched),
        "matched_portal_ids": matched,
    }
