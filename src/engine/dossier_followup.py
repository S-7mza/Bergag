import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.engine.award_similarity import _stem_fr, extract_meaningful_tokens, normalize_text
from src.engine.cancellation_tracker import (
    extract_target_cancelled_reference,
    is_cancellation_notice,
)
from src.ingestion.awards.matcher import (
    clean_procurement_reference,
    compute_compound_ref_key,
)
from src.ingestion.utils import is_non_company_winner
from src.models.tender import Award, Buyer, Tender, TenderOutcome

logger = logging.getLogger(__name__)

_RELAUNCH_NOISE_EXTRA: Set[str] = {
    "achat", "fourniture", "fournitures", "acquisition", "prestation", "prestations",
    "profit", "ecole", "nationale", "sciences", "appliquees", "faculte", "universite",
    "institut", "superieure", "haute", "performance", "scientifique", "scientifiques",
    "portable", "bureau", "informatique", "informatiques", "technique", "techniques",
    "service", "services", "lot", "lots", "unique", "equipement", "materiel",
    "pour", "compte", "besoins", "berrechid", "berrchid",
}


def compute_bdc_relaunch_chain(
    target_portal_id: int,
    target_title: str,
    target_published_at: Optional[datetime],
    buyer_name: str,
    candidates: Sequence[Any],
    max_days: int = 45,
) -> Dict[str, List[Dict[str, Any]]]:
    """Identify earlier/later same-buyer BDC rounds matching the same object (pure helper)."""
    buyer_tokens = {
        _stem_fr(t)
        for t in normalize_text(buyer_name or "").split()
        if len(t) >= 3
    }

    def _subject_key(title: str) -> Tuple[str, Set[str]]:
        norm = normalize_text(title or "")
        toks = [
            _stem_fr(t)
            for t in extract_meaningful_tokens(title or "")
            if _stem_fr(t) not in buyer_tokens and _stem_fr(t) not in _RELAUNCH_NOISE_EXTRA and t not in _RELAUNCH_NOISE_EXTRA
        ]
        return norm, set(toks)

    def _coerce_utc(dt: Optional[datetime]) -> Optional[datetime]:
        if dt is None:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    t_norm, t_stems = _subject_key(target_title)
    t_pub = _coerce_utc(target_published_at)
    if not t_norm or (not t_stems and len(t_norm) < 12):
        return {"previous": [], "next": []}

    prev_items: List[Dict[str, Any]] = []
    next_items: List[Dict[str, Any]] = []

    for c in candidates:
        c_pid = int(getattr(c, "portal_id"))
        if c_pid == int(target_portal_id):
            continue
        c_pub = _coerce_utc(getattr(c, "published_at", None))
        if t_pub and c_pub and abs((c_pub - t_pub).days) > max_days:
            continue

        c_norm, c_stems = _subject_key(getattr(c, "title", "") or "")
        if not c_norm:
            continue

        exact = c_norm == t_norm
        if not exact:
            if not t_stems or not c_stems:
                continue
            shared = t_stems & c_stems
            if len(shared) < 2:
                continue
            # Either high Jaccard overlap OR full containment of the shorter specific subject
            shorter = min(len(t_stems), len(c_stems))
            jaccard = len(shared) / max(len(t_stems | c_stems), 1)
            if jaccard < 0.72 and len(shared) < shorter:
                continue

        c_dl = _coerce_utc(getattr(c, "deadline_at", None))
        c_status = str(getattr(c, "status", "") or "").lower().strip()
        item = {
            "portal_id": c_pid,
            "reference": getattr(c, "reference", None) or f"#{c_pid}",
            "status": c_status,
            "status_label": {
                "active": "Active",
                "open": "Active",
                "withdrawn": "Retirée",
                "closed": "Clôturée",
                "attribue": "Attribuée",
                "awarded": "Attribuée",
                "infructueux": "Infructueuse",
                "annule": "Annulée",
            }.get(c_status, c_status or "—"),
            "published_at": c_pub.strftime("%d/%m/%Y") if c_pub else None,
            "deadline_at": c_dl.strftime("%d/%m/%Y %H:%M") if c_dl else None,
            "is_exact_match": exact,
            "_sort_pub": c_pub.isoformat() if c_pub else "",
        }
        if c_pid > int(target_portal_id):
            next_items.append(item)
        else:
            prev_items.append(item)

    # Prefer active rounds first in `next`, then newest; in `previous`, show chronological oldest->newest
    next_items.sort(key=lambda x: (1 if x["status"] in ("active", "open") else 0, x["_sort_pub"], x["portal_id"]), reverse=True)
    prev_items.sort(key=lambda x: (x["_sort_pub"], x["portal_id"]))
    for lst in (prev_items, next_items):
        for it in lst:
            it.pop("_sort_pub", None)

    return {"previous": prev_items[:5], "next": next_items[:5]}


def _serialize_outcome(
    outcome: Optional[TenderOutcome],
    tender: Optional[Tender] = None,
    award: Optional[Award] = None,
    bid_amount_mad: Optional[float] = None,
) -> Dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    status = "open"
    winner_name = None
    awarded_amount = None
    devis_count = None
    awarded_at = None
    cancellation_mode = None
    cancellation_source_portal_id = None
    cancellation_source_ref = None
    cancellation_reason = None
    superseded_by_portal_id = None
    last_checked_at = None
    check_source = "db"

    if outcome is not None:
        status = outcome.outcome_status or "open"
        winner_name = outcome.winner_name
        awarded_amount = float(outcome.awarded_amount_ttc) if outcome.awarded_amount_ttc is not None else None
        devis_count = outcome.devis_count
        awarded_at = outcome.awarded_at.strftime("%d/%m/%Y") if outcome.awarded_at else None
        cancellation_mode = outcome.cancellation_mode
        cancellation_source_portal_id = outcome.cancellation_source_portal_id
        cancellation_source_ref = outcome.cancellation_source_ref
        cancellation_reason = outcome.cancellation_reason
        superseded_by_portal_id = outcome.superseded_by_portal_id
        last_checked_at = outcome.last_checked_at.strftime("%d/%m/%Y %H:%M") if outcome.last_checked_at else None
        check_source = outcome.check_source or "db"

    if award is not None and status in ("open", "awaiting_result", "attribue", "infructueux"):
        ext_m = (getattr(award, "extraction_method", None) or "").strip().lower()
        if ext_m == "jal_annule" or award.status == "Annulé":
            status = "annule"
            cancellation_mode = cancellation_mode or "in_place"
            awarded_at = awarded_at or (award.published_at.strftime("%d/%m/%Y") if award.published_at else None)
        elif ext_m == "jal_infructueux" or award.status == "Infructueux":
            status = "infructueux"
            awarded_at = awarded_at or (award.published_at.strftime("%d/%m/%Y") if award.published_at else None)
        elif award.status == "Attribué":
            status = "attribue"
            winner_name = winner_name or award.winner_name
            if awarded_amount is None and award.amount_ttc is not None:
                awarded_amount = float(award.amount_ttc)
            devis_count = devis_count if devis_count is not None else award.devis_received_count
            awarded_at = awarded_at or (award.published_at.strftime("%d/%m/%Y") if award.published_at else None)

    if tender is not None and status in ("open", "awaiting_result"):
        t_status = (tender.status or "active").lower().strip()
        if t_status in ("annule", "annulé", "cancelled"):
            status = "annule"
            cancellation_mode = cancellation_mode or "in_place"
            cancellation_reason = cancellation_reason or "Consultation marquée annulée sur la fiche du portail"
        elif t_status in ("attribue", "awarded"):
            status = "attribue"
        elif t_status == "infructueux":
            status = "infructueux"
        elif tender.deadline_at:
            dl = tender.deadline_at if tender.deadline_at.tzinfo else tender.deadline_at.replace(tzinfo=timezone.utc)
            if dl <= now_utc:
                status = "awaiting_result"

    bid_amt_clean = round(float(bid_amount_mad), 2) if bid_amount_mad is not None and float(bid_amount_mad) > 0 else None
    bid_delta_mad = None
    if awarded_amount is not None and bid_amt_clean is not None:
        bid_delta_mad = round(bid_amt_clean - float(awarded_amount), 2)

    is_named_winner = bool(winner_name and not is_non_company_winner(winner_name))

    return {
        "status": status,
        "winner_name": winner_name,
        "is_named_winner": is_named_winner,
        "awarded_amount_ttc": awarded_amount,
        "bid_amount_mad": bid_amt_clean,
        "bid_delta_mad": bid_delta_mad,
        "devis_count": devis_count,
        "awarded_at": awarded_at,
        "cancellation_mode": cancellation_mode,
        "cancellation_source_portal_id": cancellation_source_portal_id,
        "cancellation_source_ref": cancellation_source_ref,
        "cancellation_reason": cancellation_reason,
        "superseded_by_portal_id": superseded_by_portal_id,
        "last_checked_at": last_checked_at,
        "check_source": check_source,
    }


class DossierFollowupService:
    """
    Resolves and persists lifecycle outcomes for tracked dossiers (BDC & AO):
    - Completed / Awarded (winner, exact price TTC, devis count, delta vs your bid)
    - Infructueux
    - Cancelled & HOW (in_place vs dedicated_notice vs annule_et_remplace replacement)
    """

    @staticmethod
    async def enrich_pipeline_items(
        session: Optional[AsyncSession],
        items: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        if not items or session is None:
            for it in items:
                it.setdefault("outcome", _serialize_outcome(None, bid_amount_mad=it.get("bid_amount_mad")))
            return items

        pids = [int(it["portal_id"]) for it in items if it.get("portal_id")]
        if not pids:
            return items

        outcomes_map: Dict[int, TenderOutcome] = {}
        tenders_map: Dict[int, Tender] = {}
        awards_map: Dict[int, Award] = {}

        try:
            o_res = await session.execute(select(TenderOutcome).where(TenderOutcome.tender_id.in_(pids)))
            for o in o_res.scalars().all():
                outcomes_map[int(o.tender_id)] = o
        except Exception as e:
            logger.debug(f"TenderOutcome batch query skipped: {e}")

        try:
            t_res = await session.execute(select(Tender).where(Tender.portal_id.in_(pids)))
            for t in t_res.scalars().all():
                tenders_map[int(t.portal_id)] = t
        except Exception as e:
            logger.debug(f"Tender batch query skipped: {e}")

        try:
            a_res = await session.execute(
                select(Award)
                .where(Award.tender_id.in_(pids))
                .order_by(desc(Award.amount_ttc))
            )
            for a in a_res.scalars().all():
                if a.tender_id is not None and int(a.tender_id) not in awards_map:
                    awards_map[int(a.tender_id)] = a
        except Exception as e:
            logger.debug(f"Award batch query skipped: {e}")

        for it in items:
            pid = int(it["portal_id"])
            it["outcome"] = _serialize_outcome(
                outcomes_map.get(pid),
                tender=tenders_map.get(pid),
                award=awards_map.get(pid),
                bid_amount_mad=it.get("bid_amount_mad"),
            )
        return items

    @staticmethod
    async def _find_unlinked_award_for_tender(
        session: AsyncSession,
        tender: Tender,
    ) -> Optional[Award]:
        from src.ingestion.awards.matcher import is_award_compatible_with_tender
        buyer_name = tender.buyer.official_name if tender.buyer else ""
        clean_ref, year = clean_procurement_reference(tender.reference or "")
        if tender.published_at:
            year = tender.published_at.year
        compound_key = compute_compound_ref_key(buyer_name, tender.reference or "", year)

        def _compatible(aw_cand: Award) -> bool:
            return is_award_compatible_with_tender(
                tender_source_type=tender.source_type,
                tender_published_at=tender.published_at,
                tender_title=tender.title,
                award_source_type="",
                award_published_at=aw_cand.published_at,
                award_title=aw_cand.title_raw,
                award_devis_count=aw_cand.devis_received_count,
                award_compound_ref_key=aw_cand.compound_ref_key,
                tender_published_at_verified=bool(getattr(tender, "published_at_verified", False)),
            )

        # 1. Compound ref key match in awards (strict compatibility guard)
        cands_ck = (
            await session.execute(
                select(Award)
                .where(Award.compound_ref_key.ilike(compound_key))
                .order_by(desc(Award.amount_ttc))
                .limit(5)
            )
        ).scalars().all()
        for aw in cands_ck:
            if _compatible(aw):
                return aw

        # 2. Match by buyer_name_raw + normalized reference + same year (strict compatibility guard)
        if buyer_name and tender.reference:
            cands = (
                await session.execute(
                    select(Award)
                    .where(Award.buyer_name_raw.ilike(f"%{buyer_name[:35]}%"))
                    .order_by(desc(Award.published_at))
                    .limit(150)
                )
            ).scalars().all()
            for cand in cands:
                c_ref, c_yr = clean_procurement_reference(cand.reference or "")
                if c_ref == clean_ref and c_yr == year and _compatible(cand):
                    return cand
        return None

    @classmethod
    async def find_bdc_relaunch_chain(
        cls,
        session: AsyncSession,
        tender: Tender,
        max_days: int = 45,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Query same-buyer BDCs within ±max_days using unified line-item & timing classifier."""
        if (getattr(tender, "source_type", "bdc") or "bdc").lower() != "bdc" or not getattr(tender, "buyer_id", None):
            return {"previous": [], "next": []}
        pub = tender.published_at
        if pub is None:
            return {"previous": [], "next": []}
        from src.engine.bdc_relations import BdcLineItem, BdcRelationRow, classify_bdc_relations
        from src.models.tender import LineItem

        pub_utc = pub if pub.tzinfo else pub.replace(tzinfo=timezone.utc)
        peers = (
            await session.execute(
                select(Tender)
                .where(Tender.source_type == "bdc")
                .where(Tender.buyer_id == tender.buyer_id)
                .where(Tender.portal_id != tender.portal_id)
                .where(Tender.published_at >= pub_utc - timedelta(days=max_days))
                .where(Tender.published_at <= pub_utc + timedelta(days=max_days))
                .order_by(desc(Tender.published_at))
                .limit(80)
            )
        ).scalars().all()
        if not peers:
            return {"previous": [], "next": []}

        all_pids = [int(tender.portal_id)] + [int(p.portal_id) for p in peers]
        li_rows = (
            await session.execute(
                select(
                    LineItem.tender_id,
                    LineItem.designation,
                    LineItem.quantity,
                    LineItem.unit,
                    LineItem.technical_specs,
                )
                .where(LineItem.tender_id.in_(all_pids))
                .order_by(LineItem.tender_id, LineItem.item_order)
            )
        ).all()
        li_by_pid: Dict[int, List[BdcLineItem]] = {}
        for tid, desig, qty, unit, specs in li_rows:
            li_by_pid.setdefault(int(tid), []).append(
                BdcLineItem(
                    designation=desig or "",
                    quantity=qty,
                    unit=unit,
                    technical_specs=specs,
                )
            )

        def _to_row(t_obj: Tender) -> BdcRelationRow:
            pid = int(t_obj.portal_id)
            return BdcRelationRow(
                portal_id=pid,
                reference=t_obj.reference or "",
                title=t_obj.title or "",
                status=t_obj.status or "",
                published_at=t_obj.published_at,
                deadline_at=t_obj.deadline_at,
                last_seen_on_portal_at=getattr(t_obj, "last_seen_on_portal_at", None),
                source_type="bdc",
                line_items=li_by_pid.get(pid, ()),
            )

        buyer_name = tender.buyer.official_name if getattr(tender, "buyer", None) else ""
        relations = classify_bdc_relations(
            _to_row(tender),
            [_to_row(p) for p in peers],
            buyer_name=buyer_name,
            max_results=10,
            max_relaunch_days=max_days,
        )

        # Top banner only surfaces VERIFIED relaunches (not companion lots or recurring awards)
        prev_items = [r for r in relations if r["is_relaunch"] and not r["is_newer"]]
        next_items = [r for r in relations if r["is_relaunch"] and r["is_newer"]]
        next_items.sort(key=lambda x: (1 if x["status"] in ("active", "open") else 0, x["portal_id"]), reverse=True)
        prev_items.sort(key=lambda x: x["portal_id"])
        return {"previous": prev_items[:5], "next": next_items[:5]}

    @staticmethod
    async def _find_cancellation_notice_in_db(
        session: AsyncSession,
        tender: Tender,
    ) -> Optional[Dict[str, Any]]:
        clean_ref, _ = clean_procurement_reference(tender.reference or "")
        stmt = select(Tender).where(
            Tender.portal_id != tender.portal_id,
            or_(
                Tender.title.ilike("%annulation%"),
                Tender.title.ilike("%annule et remplace%"),
                Tender.reference.ilike("DA%"),
            ),
        )
        if tender.buyer_id:
            stmt = stmt.where(Tender.buyer_id == tender.buyer_id)
        rows = (await session.execute(stmt)).scalars().all()
        for cand in rows:
            target_ref = extract_target_cancelled_reference(cand.title, cand.reference)
            if not target_ref:
                continue
            target_clean, _ = clean_procurement_reference(target_ref)
            if target_ref.lower() == (tender.reference or "").strip().lower() or target_clean == clean_ref:
                is_rep = bool("annule et remplace" in (cand.title or "").lower())
                return {
                    "mode": "annule_et_remplace" if is_rep else "dedicated_notice",
                    "outcome_status": "replaced" if is_rep else "annule",
                    "source_portal_id": int(cand.portal_id),
                    "source_ref": cand.reference,
                    "reason": cand.title,
                    "superseded_by_portal_id": int(cand.portal_id) if is_rep else None,
                }
        return None

    @classmethod
    async def resolve_dossier_outcome(
        cls,
        session: AsyncSession,
        portal_id: int,
        force_live: bool = False,
        bid_amount_mad: Optional[float] = None,
    ) -> Dict[str, Any]:
        tender = (
            await session.execute(
                select(Tender).options(selectinload(Tender.buyer)).where(Tender.portal_id == portal_id)
            )
        ).scalar_one_or_none()

        if not tender:
            return _serialize_outcome(None, bid_amount_mad=bid_amount_mad)

        outcome = (
            await session.execute(select(TenderOutcome).where(TenderOutcome.tender_id == portal_id))
        ).scalar_one_or_none()
        if outcome is None:
            outcome = TenderOutcome(tender_id=portal_id, outcome_status="open", check_source="db")
            session.add(outcome)

        # Step 1: Check local awards table (linked or unlinked)
        award = (
            await session.execute(
                select(Award).where(Award.tender_id == portal_id).order_by(desc(Award.amount_ttc)).limit(1)
            )
        ).scalars().first()
        if award is None:
            award = await cls._find_unlinked_award_for_tender(session, tender)
            if award is not None and award.tender_id is None:
                award.tender_id = portal_id

        if award is not None:
            outcome.award_id = award.id
            outcome.check_source = "db_award"
            if award.status == "Attribué":
                outcome.outcome_status = "attribue"
                outcome.winner_name = award.winner_name
                outcome.awarded_amount_ttc = award.amount_ttc
                outcome.devis_count = award.devis_received_count
                outcome.awarded_at = award.published_at
                tender.status = "attribue"
            else:
                outcome.outcome_status = "infructueux"
                tender.status = "infructueux"
            outcome.last_checked_at = datetime.now(timezone.utc)
            await session.commit()
            return _serialize_outcome(outcome, tender=tender, award=award, bid_amount_mad=bid_amount_mad)

        # Step 2: Check local cancellation / replacement notices
        cancel_info = await cls._find_cancellation_notice_in_db(session, tender)
        if cancel_info:
            outcome.outcome_status = cancel_info["outcome_status"]
            outcome.cancellation_mode = cancel_info["mode"]
            outcome.cancellation_source_portal_id = cancel_info["source_portal_id"]
            outcome.cancellation_source_ref = (cancel_info["source_ref"] or "")[:64] or None
            outcome.cancellation_reason = cancel_info["reason"]
            outcome.superseded_by_portal_id = cancel_info["superseded_by_portal_id"]
            outcome.check_source = "db_cancellation"
            tender.status = "annule"
            outcome.last_checked_at = datetime.now(timezone.utc)
            await session.commit()
            return _serialize_outcome(outcome, tender=tender, bid_amount_mad=bid_amount_mad)

        # Step 2b: In-place cancellation already tagged on Tender
        if (tender.status or "").lower().strip() in ("annule", "annulé", "cancelled"):
            outcome.outcome_status = "annule"
            outcome.cancellation_mode = outcome.cancellation_mode or "in_place"
            outcome.cancellation_reason = outcome.cancellation_reason or "Consultation annulée directement sur la fiche"
            outcome.last_checked_at = datetime.now(timezone.utc)
            await session.commit()
            return _serialize_outcome(outcome, tender=tender, bid_amount_mad=bid_amount_mad)

        # Step 3: Targeted Live Portal Check (only when explicitly requested)
        if force_live:
            await cls._probe_live_portal(session, tender, outcome)

        if outcome.outcome_status in ("open", "awaiting_result"):
            now_utc = datetime.now(timezone.utc)
            dl = tender.deadline_at if (tender.deadline_at and tender.deadline_at.tzinfo) else (
                tender.deadline_at.replace(tzinfo=timezone.utc) if tender.deadline_at else None
            )
            outcome.outcome_status = "awaiting_result" if (dl and dl <= now_utc) else "open"

        outcome.last_checked_at = datetime.now(timezone.utc)
        await session.commit()
        return _serialize_outcome(outcome, tender=tender, bid_amount_mad=bid_amount_mad)

    @classmethod
    async def _probe_live_portal(
        cls,
        session: AsyncSession,
        tender: Tender,
        outcome: TenderOutcome,
    ) -> None:
        from src.scraper.client import PortalHttpClient

        t_src = (getattr(tender, "source_type", "bdc") or "bdc").lower()
        client = PortalHttpClient()
        try:
            if t_src == "bdc":
                # 3a. Check /show/{portal_id} for in-place cancellation
                try:
                    from src.scraper.detail_spider import DetailSpider
                    _, detail_data = await DetailSpider(client).fetch_detail(tender.portal_id)
                    if (detail_data.get("status") or "").lower() in ("annule", "annulé", "cancelled"):
                        tender.status = "annule"
                        outcome.outcome_status = "annule"
                        outcome.cancellation_mode = "in_place"
                        outcome.cancellation_reason = "Annulation constatée sur la fiche TGR (/show)"
                        outcome.check_source = "portal_detail"
                        return
                except Exception as e:
                    logger.debug(f"Live detail probe skipped for #{tender.portal_id}: {e}")

                # 3b. Query /resultat filtered by tender reference
                try:
                    from src.scraper.results_spider import ResultsSpider
                    from src.ingestion.awards.service import AwardsIngestionService

                    _, cards, _ = await ResultsSpider(client).fetch_results(
                        page=1,
                        page_size=25,
                        keyword=tender.reference,
                    )
                    clean_target, _ = clean_procurement_reference(tender.reference or "")
                    svc = AwardsIngestionService(session, client)
                    for card in cards:
                        c_ref, _ = clean_procurement_reference(card.get("reference") or "")
                        if c_ref == clean_target:
                            award = await svc.ingest_award(card)
                            if award.tender_id is None:
                                award.tender_id = tender.portal_id
                            outcome.award_id = award.id
                            outcome.check_source = "portal_results"
                            if award.status == "Attribué":
                                outcome.outcome_status = "attribue"
                                outcome.winner_name = award.winner_name
                                outcome.awarded_amount_ttc = award.amount_ttc
                                outcome.devis_count = award.devis_received_count
                                outcome.awarded_at = award.published_at
                                tender.status = "attribue"
                            else:
                                outcome.outcome_status = "infructueux"
                                tender.status = "infructueux"
                            return
                except Exception as e:
                    logger.debug(f"Live results probe skipped for #{tender.portal_id}: {e}")
        finally:
            await client.close()
