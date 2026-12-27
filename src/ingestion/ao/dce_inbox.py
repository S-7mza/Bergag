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
    "mode_passation_raw",
    "contract_form",
    "is_alloti",
    "lots_count",
    "is_offre_spontanee",
    "ao_type_tags",
    "ao_type_meta",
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
            if parsed.get("procedure_type"):
                ao_row.procedure_type = parsed["procedure_type"]
            if parsed.get("procedure_label"):
                ao_row.procedure_label = parsed["procedure_label"]
            if parsed.get("mode_passation_raw"):
                ao_row.mode_passation_raw = parsed["mode_passation_raw"]
            if not getattr(ao_row, "ao_type_meta", None) or not (ao_row.ao_type_meta or {}).get("dce_verified"):
                if parsed.get("contract_form"):
                    ao_row.contract_form = parsed["contract_form"]
                if parsed.get("is_alloti") is not None:
                    ao_row.is_alloti = parsed["is_alloti"]
                if parsed.get("lots_count") is not None:
                    ao_row.lots_count = int(parsed["lots_count"])
                if parsed.get("is_offre_spontanee") is not None:
                    ao_row.is_offre_spontanee = bool(parsed["is_offre_spontanee"])
                if parsed.get("ao_type_tags") is not None:
                    ao_row.ao_type_tags = parsed["ao_type_tags"]
                if parsed.get("ao_type_meta") is not None:
                    ao_row.ao_type_meta = parsed["ao_type_meta"]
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
            await reclassify_ao_from_dce(int(tender.portal_id), session=session, commit=False)
            matched.append(int(tender.portal_id))
    if matched:
        await session.commit()
    return {
        "scanned_ao_count": len(rows),
        "matched_count": len(matched),
        "matched_portal_ids": matched,
    }


async def reclassify_ao_from_dce(
    portal_id: int,
    *,
    session: Optional[AsyncSession] = None,
    commit: bool = True,
) -> Optional[Dict[str, Any]]:
    """Re-evaluates Decree 2-22-431 contract type for an AO using its cached DCE ZIP/text."""
    from src.engine.ao_classifier import classify_ao_contract
    from src.engine.cps_extractor import CPSDeterministicExtractor

    async def _run(sess: AsyncSession) -> Optional[Dict[str, Any]]:
        import asyncio as _asyncio

        tender = (await sess.execute(select(Tender).where(Tender.portal_id == int(portal_id)))).scalar_one_or_none()
        ao_row = (await sess.execute(select(AoDetail).where(AoDetail.tender_id == int(portal_id)))).scalar_one_or_none()
        if not tender or not ao_row:
            return None

        snapshot = {
            "portal_id": int(portal_id),
            "source_type": "ao",
            "title": tender.title,
            "prestation_type": tender.prestation_type,
            "ao_detail": {
                "procedure_type": ao_row.procedure_type,
                "procedure_label": getattr(ao_row, "procedure_label", None),
                "mode_passation_raw": getattr(ao_row, "mode_passation_raw", None),
                "lots": ao_row.lots or [],
            },
        }
        # Prefer cached extracted text if already written; run ZIP extraction off the event loop
        # and NEVER invoke extract_from_zip_bytes twice for the same scanned archive.
        cached_txt_path = Path("data/attachments/extracted") / f"{int(portal_id)}.txt"
        cached_txt = ""
        if cached_txt_path.exists():
            try:
                cached_txt = cached_txt_path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                cached_txt = ""

        if cached_txt.strip():
            findings = await _asyncio.to_thread(
                CPSDeterministicExtractor.extract,
                snapshot,
                attachment_text=cached_txt,
            )
            dce_text = cached_txt
        else:
            findings = await _asyncio.to_thread(
                CPSDeterministicExtractor.extract_multi_file_findings,
                snapshot,
            )
            dce_text = findings.cps_excerpt or ""

        cls_info = findings.ao_classification or classify_ao_contract(
            title=tender.title or "",
            procedure_raw=getattr(ao_row, "procedure_label", None),
            mode_passation_raw=getattr(ao_row, "mode_passation_raw", None),
            procedure_type_hint=ao_row.procedure_type,
            lots=ao_row.lots or [],
            dce_text=dce_text,
            dce_sources=findings.files_analyzed,
        )

        ao_row.procedure_type = cls_info["procedure_type"]
        if cls_info.get("procedure_label"):
            ao_row.procedure_label = cls_info["procedure_label"]
        if cls_info.get("mode_passation_raw"):
            ao_row.mode_passation_raw = cls_info["mode_passation_raw"]
        ao_row.contract_form = cls_info["contract_form"]
        ao_row.is_alloti = cls_info["is_alloti"]
        ao_row.lots_count = int(cls_info["lots_count"] or 0)
        ao_row.is_offre_spontanee = bool(cls_info["is_offre_spontanee"])
        ao_row.ao_type_tags = cls_info["ao_type_tags"]
        ao_row.ao_type_meta = cls_info["ao_type_meta"]
        if (cls_info.get("ao_type_meta") or {}).get("dce_verified"):
            ao_row.dce_status = "parsed"

        merged_cache = {**load_ao_extra_cache(int(portal_id)), **cls_info}
        save_ao_extra_cache(int(portal_id), merged_cache)
        if commit:
            await sess.commit()
        return cls_info

    if session is not None:
        return await _run(session)
    from src.database.session import async_session_factory
    async with async_session_factory() as own_sess:
        return await _run(own_sess)


async def backfill_ao_contract_types(
    session: AsyncSession,
    *,
    reparse_raw_html: bool = True,
    limit: int = 5000,
) -> Dict[str, Any]:
    """
    Backfills Decree 2-22-431 contract classifications across existing AO records using:
    1) stored `RawIngestionLog` (`ao_detail`) HTML when available,
    2) `Tender.title` + `AoDetail.lots`, and
    3) cached DCE ZIP/text in `data/attachments/`.
    """
    from src.engine.ao_classifier import classify_ao_contract
    from src.engine.cps_extractor import CPSDeterministicExtractor
    from src.models.raw import RawIngestionLog

    stmt = (
        select(Tender, AoDetail)
        .join(AoDetail, AoDetail.tender_id == Tender.portal_id)
        .where(Tender.source_type == "ao")
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    spider = AoIngestionSpider(PortalHttpClient()) if reparse_raw_html else None

    raw_html_map: Dict[int, str] = {}
    if reparse_raw_html and rows:
        pids = [int(t.portal_id) for t, _ in rows]
        raw_res = await session.execute(
            select(RawIngestionLog.portal_id, RawIngestionLog.html_content)
            .where(
                RawIngestionLog.portal_id.in_(pids),
                RawIngestionLog.page_type == "ao_detail",
            )
            .order_by(RawIngestionLog.fetched_at.desc())
        )
        for pid, html in raw_res.all():
            if pid is not None and int(pid) not in raw_html_map and html:
                raw_html_map[int(pid)] = html

    updated = 0
    dce_verified_count = 0
    by_form: Dict[str, int] = {}

    for tender, ao_row in rows:
        pid = int(tender.portal_id)
        proc_raw = getattr(ao_row, "procedure_label", None)
        mode_raw = getattr(ao_row, "mode_passation_raw", None)
        lots = list(ao_row.lots or [])
        html_text = ""

        if spider and pid in raw_html_map:
            parsed = spider.parse_ao_detail(
                raw_html_map[pid],
                ref_consultation=ao_row.ref_consultation,
                org_acronyme=ao_row.org_acronyme or "",
                base_card={"title": tender.title, "lots": lots},
            )
            proc_raw = parsed.get("procedure_label") or proc_raw
            mode_raw = parsed.get("mode_passation_raw") or mode_raw
            if parsed.get("lots") and not lots:
                lots = parsed["lots"]
                ao_row.lots = lots
            save_ao_extra_cache(pid, {**load_ao_extra_cache(pid), **parsed})

        dce_text = CPSDeterministicExtractor.get_cached_attachment_text(pid)
        cls_info = classify_ao_contract(
            title=tender.title or "",
            procedure_raw=proc_raw,
            mode_passation_raw=mode_raw,
            procedure_type_hint=ao_row.procedure_type,
            lots=lots,
            html_text=html_text,
            dce_text=dce_text,
        )

        ao_row.procedure_type = cls_info["procedure_type"]
        if cls_info.get("procedure_label"):
            ao_row.procedure_label = cls_info["procedure_label"]
        if cls_info.get("mode_passation_raw"):
            ao_row.mode_passation_raw = cls_info["mode_passation_raw"]
        ao_row.contract_form = cls_info["contract_form"]
        ao_row.is_alloti = cls_info["is_alloti"]
        ao_row.lots_count = int(cls_info["lots_count"] or 0)
        ao_row.is_offre_spontanee = bool(cls_info["is_offre_spontanee"])
        ao_row.ao_type_tags = cls_info["ao_type_tags"]
        ao_row.ao_type_meta = cls_info["ao_type_meta"]

        updated += 1
        if (cls_info.get("ao_type_meta") or {}).get("dce_verified"):
            dce_verified_count += 1
        cf = cls_info["contract_form"]
        by_form[cf] = by_form.get(cf, 0) + 1

    await session.commit()
    return {
        "total_ao": len(rows),
        "updated": updated,
        "dce_verified_count": dce_verified_count,
        "by_contract_form": by_form,
    }
