import logging
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.ingestion.utils import slugify
from src.ingestion.ao.dce_inbox import save_ao_extra_cache
from src.models.tender import AoDetail, Award, Buyer, LineItem, Tender

logger = logging.getLogger(__name__)


class AoIngestionService:
    """Idempotently stores Appels d'Offres (source_type='ao') and AoDetail metadata."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def _get_or_create_buyer(self, buyer_name: str) -> Buyer:
        slug = slugify(buyer_name)
        res = await self.session.execute(select(Buyer).where(Buyer.slug == slug))
        buyer = res.scalar_one_or_none()
        if buyer:
            return buyer
        buyer = Buyer(official_name=buyer_name.strip(), slug=slug)
        self.session.add(buyer)
        await self.session.flush()
        return buyer

    @staticmethod
    def _coerce_utc_dt(val: Any, fallback: datetime) -> datetime:
        if isinstance(val, datetime):
            return val.astimezone(timezone.utc) if val.tzinfo else val.replace(tzinfo=timezone.utc)
        if isinstance(val, str) and val.strip():
            try:
                parsed = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
                return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        return fallback

    async def upsert_ao(self, ao_data: Dict[str, Any]) -> Tender:
        portal_id = int(ao_data["portal_id"])
        buyer = await self._get_or_create_buyer(ao_data.get("buyer_name") or "Organisme Public")
        now_utc = datetime.now(timezone.utc)
        published_at = self._coerce_utc_dt(ao_data.get("published_at"), now_utc)
        deadline_at = self._coerce_utc_dt(ao_data.get("deadline_at"), now_utc)
        ref = (ao_data.get("reference") or f"AO-{portal_id}")[:64]
        compound_key = f"{buyer.slug}:{ref}:{published_at.year}"

        res = await self.session.execute(select(Tender).where(Tender.portal_id == portal_id))
        tender = res.scalar_one_or_none()

        if tender is None:
            tender = Tender(
                portal_id=portal_id,
                source_type="ao",
                reference=ref,
                compound_natural_key=compound_key,
                buyer_id=buyer.id,
                title=ao_data.get("title") or "Appel d'Offres",
                main_category=ao_data.get("main_category") or "Services",
                prestation_type=ao_data.get("prestation_type"),
                execution_location=ao_data.get("execution_location") or "Maroc",
                published_at=published_at,
                deadline_at=deadline_at,
                status=ao_data.get("status") or "active",
                attachment_available=bool(ao_data.get("dce_url")),
                attachment_url=ao_data.get("dce_url"),
            )
            self.session.add(tender)
            await self.session.flush()
        else:
            tender.title = ao_data.get("title") or tender.title
            tender.deadline_at = deadline_at
            tender.status = ao_data.get("status") or tender.status
            if ao_data.get("dce_url"):
                tender.attachment_available = True
                tender.attachment_url = ao_data["dce_url"]

        # Upsert LineItems from lots (only if none exist yet)
        existing_li = (
            await self.session.execute(select(LineItem).where(LineItem.tender_id == portal_id))
        ).scalars().all()
        if not existing_li:
            lots = ao_data.get("lots") or []
            if lots:
                tender.line_item_count = len(lots)
                for idx, lot in enumerate(lots, start=1):
                    self.session.add(LineItem(
                        tender_id=portal_id,
                        item_order=int(lot.get("lot_num") or idx),
                        designation=(lot.get("title") or f"Lot {idx}")[:500],
                        technical_specs=lot.get("title"),
                        unit="Lot",
                        quantity=Decimal("1.00"),
                    ))
            else:
                tender.line_item_count = 1
                self.session.add(LineItem(
                    tender_id=portal_id,
                    item_order=1,
                    designation=(ao_data.get("title") or "Marché Global")[:500],
                    technical_specs=ao_data.get("title"),
                    unit="F",
                    quantity=Decimal("1.00"),
                ))

        # Upsert AoDetail
        ao_res = await self.session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))
        ao_det = ao_res.scalar_one_or_none()
        est = Decimal(str(ao_data["estimation_mad"])) if ao_data.get("estimation_mad") is not None else None
        caut = Decimal(str(ao_data["caution_provisoire_mad"])) if ao_data.get("caution_provisoire_mad") is not None else None

        if ao_det is None:
            ao_det = AoDetail(
                tender_id=portal_id,
                ref_consultation=int(ao_data.get("ref_consultation") or portal_id),
                org_acronyme=ao_data.get("org_acronyme") or "",
                procedure_type=ao_data.get("procedure_type") or "AOO",
                attribution_mode=ao_data.get("attribution_mode") or "Moins-disant",
                estimation_mad=est,
                caution_provisoire_mad=caut,
                lots=ao_data.get("lots") or [],
                visite_obligatoire=bool(ao_data.get("visite_obligatoire")),
                visite_date=ao_data.get("visite_date"),
                references_requises=ao_data.get("references_requises") or [],
                dce_url=ao_data.get("dce_url"),
                portal_detail_url=ao_data.get("portal_detail_url") or "",
            )
            self.session.add(ao_det)
        else:
            ao_det.attribution_mode = ao_data.get("attribution_mode") or ao_det.attribution_mode
            if est is not None:
                ao_det.estimation_mad = est
            if caut is not None:
                ao_det.caution_provisoire_mad = caut
            if ao_data.get("lots"):
                ao_det.lots = ao_data["lots"]
            ao_det.visite_obligatoire = bool(ao_data.get("visite_obligatoire"))
            if ao_data.get("dce_url"):
                ao_det.dce_url = ao_data["dce_url"]

        save_ao_extra_cache(portal_id, ao_data)
        await self.session.flush()
        return tender

    async def upsert_ao_award(self, ao_data: Dict[str, Any]) -> Tender:
        """Stores an awarded Appel d'Offres (status='awarded') and records an Award row."""
        ao_data = {**ao_data, "status": "awarded"}
        tender = await self.upsert_ao(ao_data)
        portal_id = int(tender.portal_id)

        existing_aw = (
            await self.session.execute(select(Award).where(Award.tender_id == portal_id))
        ).scalar_one_or_none()
        raw_amt = ao_data.get("awarded_amount_mad") or ao_data.get("estimation_mad")
        amt = Decimal(str(raw_amt)) if raw_amt is not None else Decimal("0.00")
        real_winner = (ao_data.get("winner_name") or "").strip()

        if existing_aw is None:
            self.session.add(Award(
                tender_id=portal_id,
                compound_ref_key=f"AO:{ao_data.get('ref_consultation', portal_id)}",
                reference=tender.reference,
                buyer_name_raw=ao_data.get("buyer_name") or "Organisme Public",
                title_raw=tender.title,
                winner_name=real_winner or "Attribué (Voir Avis AO)",
                amount_ttc=amt,
                status="Attribué",
                published_at=tender.published_at,
            ))
            save_ao_extra_cache(portal_id, ao_data)
        else:
            existing_w = (existing_aw.winner_name or "").strip()
            if existing_w.lower().endswith("acheteur public"):
                existing_aw.winner_name = re.sub(r"\s+acheteur\s+public$", "", existing_w, flags=re.IGNORECASE).strip() or existing_w
            if real_winner and existing_aw.winner_name in ("", "—", "Attribué (Voir Avis AO)"):
                existing_aw.winner_name = real_winner
            if amt > 0 and (existing_aw.amount_ttc or Decimal("0.00")) <= 0:
                existing_aw.amount_ttc = amt
            save_ao_extra_cache(portal_id, ao_data)
        await self.session.flush()
        return tender
