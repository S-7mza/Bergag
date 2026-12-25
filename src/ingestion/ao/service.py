import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.ao_classifier import classify_ao_contract
from src.engine.cps_extractor import CPSDeterministicExtractor
from src.ingestion.utils import is_non_company_winner, slugify
from src.ingestion.ao.dce_inbox import save_ao_extra_cache
from src.ingestion.coordinator import IngestionCoordinator, ao_active_cutoff_utc
from src.models.raw import RawIngestionLog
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
    def _coerce_utc_dt(val: Any, fallback: Optional[datetime]) -> Optional[datetime]:
        if isinstance(val, datetime):
            return val.astimezone(timezone.utc) if val.tzinfo else val.replace(tzinfo=timezone.utc)
        if isinstance(val, str) and val.strip():
            try:
                parsed = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
                return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        return fallback

    async def upsert_ao(self, ao_data: Dict[str, Any], batch_id: Optional[str] = None) -> Tender:
        portal_id = int(ao_data["portal_id"])
        buyer = await self._get_or_create_buyer(ao_data.get("buyer_name") or "Organisme Public")
        now_utc = datetime.now(timezone.utc)

        res = await self.session.execute(select(Tender).where(Tender.portal_id == portal_id))
        tender = res.scalar_one_or_none()

        published_at = self._coerce_utc_dt(ao_data.get("published_at"), now_utc) or now_utc
        parsed_deadline = self._coerce_utc_dt(ao_data.get("deadline_at"), None)
        if parsed_deadline is not None:
            deadline_at = parsed_deadline
        elif tender is not None and tender.deadline_at is not None:
            deadline_at = self._coerce_utc_dt(tender.deadline_at, now_utc + timedelta(days=15)) or (now_utc + timedelta(days=15))
        else:
            # Never default a missing deadline to already-expired now_utc; use +15d sentinel
            deadline_at = now_utc + timedelta(days=15)
            logger.warning(
                f"[AoIngestionService] Missing/unparseable deadline_at for AO #{portal_id}; using +15d fallback."
            )

        pub_verified = bool(ao_data.get("published_at_verified", ao_data.get("published_at") is not None))
        ref = (ao_data.get("reference") or f"AO-{portal_id}")[:64]
        compound_key = f"{buyer.slug}:{ref}:{published_at.year}"

        raw_html = ao_data.get("_raw_html")
        if raw_html and isinstance(raw_html, str):
            chash = hashlib.sha256(raw_html.encode("utf-8", errors="ignore")).hexdigest()
            dup = (
                await self.session.execute(
                    select(RawIngestionLog.id).where(RawIngestionLog.content_hash == chash).limit(1)
                )
            ).scalar_one_or_none()
            if dup is None:
                self.session.add(
                    RawIngestionLog(
                        source_url=str(ao_data.get("_raw_url") or ao_data.get("portal_detail_url") or "")[:1000],
                        portal_id=portal_id,
                        page_type="ao_detail",
                        http_status=200,
                        html_content=raw_html,
                        content_hash=chash,
                        scraper_version="2.0.0",
                    )
                )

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
                last_seen_on_portal_at=now_utc,
                missing_scan_strikes=0,
                published_at_verified=pub_verified,
            )
            self.session.add(tender)
            await self.session.flush()
        else:
            new_status = ao_data.get("status") or tender.status or "active"
            if (
                tender.status in ("closed", "withdrawn", "missing")
                and deadline_at >= ao_active_cutoff_utc()
                and new_status not in ("awarded", "cancelled", "annule", "annulé")
            ):
                new_status = "active"
            await IngestionCoordinator.record_tender_changes(
                self.session,
                portal_id=portal_id,
                batch_id=batch_id,
                changes={
                    "deadline_at": (tender.deadline_at.isoformat() if tender.deadline_at else None, deadline_at.isoformat()),
                    "status": (tender.status, new_status),
                    "title": (tender.title, ao_data.get("title") or tender.title),
                    "dce_url": (tender.attachment_url, ao_data.get("dce_url") or tender.attachment_url),
                },
            )
            tender.title = ao_data.get("title") or tender.title
            tender.deadline_at = deadline_at
            tender.status = new_status
            if pub_verified:
                tender.published_at = published_at
                tender.published_at_verified = True
            tender.last_seen_on_portal_at = now_utc
            tender.missing_scan_strikes = 0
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

        cached_dce_txt = CPSDeterministicExtractor.get_cached_attachment_text(portal_id)
        eff_lots = ao_data.get("lots") or (ao_det.lots if ao_det and ao_det.lots else []) or []
        eff_proc_raw = ao_data.get("procedure_label") or (ao_det.procedure_label if ao_det else None)
        eff_mode_raw = ao_data.get("mode_passation_raw") or (ao_det.mode_passation_raw if ao_det else None)
        eff_proc_hint = ao_data.get("procedure_type") or (ao_det.procedure_type if ao_det else None)
        if cached_dce_txt or not ao_data.get("contract_form"):
            cls_info = classify_ao_contract(
                title=tender.title or ao_data.get("title") or "",
                procedure_raw=eff_proc_raw,
                mode_passation_raw=eff_mode_raw,
                procedure_type_hint=eff_proc_hint,
                lots=eff_lots,
                dce_text=cached_dce_txt,
            )
            ao_data = {**ao_data, **cls_info}

        if ao_det is None:
            ao_det = AoDetail(
                tender_id=portal_id,
                ref_consultation=int(ao_data.get("ref_consultation") or portal_id),
                org_acronyme=ao_data.get("org_acronyme") or "",
                procedure_type=ao_data.get("procedure_type") or "AOO",
                procedure_label=ao_data.get("procedure_label"),
                mode_passation_raw=ao_data.get("mode_passation_raw"),
                attribution_mode=ao_data.get("attribution_mode") or "Mieux-disante (Art. 43–44)",
                contract_form=ao_data.get("contract_form") or "non_determine",
                is_alloti=ao_data.get("is_alloti"),
                lots_count=int(ao_data.get("lots_count") or 0),
                is_offre_spontanee=bool(ao_data.get("is_offre_spontanee")),
                ao_type_tags=ao_data.get("ao_type_tags") or [],
                ao_type_meta=ao_data.get("ao_type_meta") or {},
                estimation_mad=est,
                caution_provisoire_mad=caut,
                lots=ao_data.get("lots") or [],
                visite_obligatoire=bool(ao_data.get("visite_obligatoire")),
                visite_date=ao_data.get("visite_date"),
                references_requises=ao_data.get("references_requises") or [],
                dce_url=ao_data.get("dce_url"),
                portal_detail_url=ao_data.get("portal_detail_url") or "",
                dce_status="pending_auto" if ao_data.get("dce_url") else "none",
                dce_updated_at=now_utc if ao_data.get("dce_url") else None,
            )
            self.session.add(ao_det)
        else:
            await IngestionCoordinator.record_tender_changes(
                self.session,
                portal_id=portal_id,
                batch_id=batch_id,
                changes={
                    "estimation_mad": (str(ao_det.estimation_mad) if ao_det.estimation_mad is not None else None, str(est) if est is not None else None),
                    "caution_provisoire_mad": (str(ao_det.caution_provisoire_mad) if ao_det.caution_provisoire_mad is not None else None, str(caut) if caut is not None else None),
                    "procedure_type": (ao_det.procedure_type, ao_data.get("procedure_type") or ao_det.procedure_type),
                    "contract_form": (getattr(ao_det, "contract_form", None), ao_data.get("contract_form") or getattr(ao_det, "contract_form", None)),
                },
            )
            ao_det.procedure_type = ao_data.get("procedure_type") or ao_det.procedure_type
            if ao_data.get("procedure_label"):
                ao_det.procedure_label = ao_data["procedure_label"]
            if ao_data.get("mode_passation_raw"):
                ao_det.mode_passation_raw = ao_data["mode_passation_raw"]
            ao_det.attribution_mode = ao_data.get("attribution_mode") or ao_det.attribution_mode
            if ao_data.get("contract_form"):
                ao_det.contract_form = ao_data["contract_form"]
            if "is_alloti" in ao_data and ao_data["is_alloti"] is not None:
                ao_det.is_alloti = ao_data["is_alloti"]
            if ao_data.get("lots_count") is not None:
                ao_det.lots_count = int(ao_data["lots_count"])
            if ao_data.get("is_offre_spontanee") is not None:
                ao_det.is_offre_spontanee = bool(ao_data["is_offre_spontanee"])
            if ao_data.get("ao_type_tags") is not None:
                ao_det.ao_type_tags = ao_data["ao_type_tags"]
            if ao_data.get("ao_type_meta") is not None:
                ao_det.ao_type_meta = ao_data["ao_type_meta"]
            if est is not None:
                ao_det.estimation_mad = est
            if caut is not None:
                ao_det.caution_provisoire_mad = caut
            if ao_data.get("lots"):
                ao_det.lots = ao_data["lots"]
            ao_det.visite_obligatoire = bool(ao_data.get("visite_obligatoire"))
            if ao_data.get("dce_url"):
                ao_det.dce_url = ao_data["dce_url"]
                if getattr(ao_det, "dce_status", "none") == "none":
                    ao_det.dce_status = "pending_auto"
                    ao_det.dce_updated_at = now_utc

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
        awarded_amt_raw = ao_data.get("awarded_amount_mad")
        est_amt_raw = ao_data.get("estimation_mad")
        if awarded_amt_raw is not None and Decimal(str(awarded_amt_raw)) > 0:
            amt = Decimal(str(awarded_amt_raw))
            ao_amount_status = "published"
        elif est_amt_raw is not None and Decimal(str(est_amt_raw)) > 0:
            # Keep Award.amount_ttc distinct from AoDetail.estimation_mad (never mix estimates into awarded totals)
            amt = Decimal("0.00")
            ao_amount_status = "estimated"
        else:
            amt = Decimal("0.00")
            ao_amount_status = "unpublished"

        prov_source_url = ao_data.get("portal_detail_url") or getattr(tender, "portal_url", None)
        prov_extraction = ao_data.get("extraction_method") or "ao_result_card"
        _verified_methods = {"jal_llm_vision", "jal_llm_text", "jal_infructueux", "jal_annule", "manual_pdf_verified"}
        prov_verification = ao_data.get("verification_status") or (
            "verified_source" if (prov_source_url and prov_extraction in _verified_methods) else "unverified"
        )
        prov_tax_basis = ao_data.get("tax_basis") or ("ttc" if ao_amount_status == "published" else "unknown")
        prov_lifecycle = ao_data.get("record_lifecycle_status") or (
            "cancelled" if "annul" in str(ao_data.get("status") or "").lower() else "active"
        )
        raw_winner = (ao_data.get("winner_name") or "").strip()
        # Strip leading scraped session timestamps (e.g. "10h00 04/12/2026 CID", "Le 24/12/2026 ASTATRAM")
        raw_winner = re.sub(
            r"^(?:le\s+)?(?:\d{1,2}\s*h(?:\s*\d{2})?\s+)?\d{1,2}[/:]\d{1,2}[/:]\d{2,4}(?:\s+(?:à|a)\s+\d{1,2}\s*h(?:\s*\d{2})?)?\s+",
            "",
            raw_winner,
            flags=re.IGNORECASE,
        ).strip()
        winner_is_garbage = bool(raw_winner) and is_non_company_winner(raw_winner)
        real_winner = "" if (not raw_winner or winner_is_garbage) else raw_winner
        # If an unverified ao_result_card yields garbled OCR table text as winner, also quarantine its
        # amount (often misread column sums like 63.3M vs 2.85M) so the JAL LLM Vision wave re-extracts it.
        if prov_extraction == "ao_result_card" and winner_is_garbage:
            amt = Decimal("0.00")
            ao_amount_status = "unpublished"
            prov_tax_basis = "unknown"

        from src.engine.art91_mapping import build_art91_text_bundle
        from src.engine.award_enrichment import enrich_award

        ao_items = [
            {
                "designation": str(x.get("title") or x.get("designation") or ""),
                "technical_specs": str(x.get("technical_specs") or ""),
            }
            for x in (ao_data.get("lots") or ao_data.get("line_items") or [])
            if isinstance(x, dict)
        ]
        bundle = build_art91_text_bundle(tender.title, ao_items or None)

        if existing_aw is None:
            new_aw = Award(
                tender_id=portal_id,
                compound_ref_key=f"AO:{ao_data.get('ref_consultation', portal_id)}",
                reference=tender.reference,
                buyer_name_raw=ao_data.get("buyer_name") or "Organisme Public",
                title_raw=tender.title,
                winner_name=real_winner or "Attribué (Voir Avis AO)",
                amount_ttc=amt,
                status="Attribué",
                published_at=tender.published_at,
                source_category="ao_attribution",
                source_url=prov_source_url,
                extraction_method=prov_extraction,
                amount_status=ao_amount_status,
                verification_status=prov_verification,
                tax_basis=prov_tax_basis,
                record_lifecycle_status=prov_lifecycle,
            )
            enrich_award(
                new_aw,
                designations_text=bundle["designations_text"] or None,
                specs_text=bundle["specs_text"] or None,
                main_category=getattr(tender, "main_category", None),
            )
            self.session.add(new_aw)
            save_ao_extra_cache(portal_id, ao_data)
        else:
            existing_w = (existing_aw.winner_name or "").strip()
            if existing_w.lower().endswith("acheteur public"):
                existing_aw.winner_name = re.sub(r"\s+acheteur\s+public$", "", existing_w, flags=re.IGNORECASE).strip() or existing_w
            if real_winner and is_non_company_winner(existing_aw.winner_name):
                existing_aw.winner_name = real_winner
            elif not real_winner and is_non_company_winner(existing_aw.winner_name):
                existing_aw.winner_name = "Attribué (Voir Avis AO)"
            existing_amt = existing_aw.amount_ttc or Decimal("0.00")
            if ao_amount_status == "published" and amt > 0 and existing_amt <= 0:
                existing_aw.amount_ttc = amt
                existing_aw.amount_status = "published"
                existing_aw.tax_basis = prov_tax_basis
            elif existing_amt > 0:
                # Preserve previously verified published amounts (e.g. JAL OCR) on card re-ingest
                if not existing_aw.amount_status or existing_aw.amount_status in ("unpublished", "unknown", "estimated"):
                    existing_aw.amount_status = "published"
                if (existing_aw.tax_basis or "unknown") == "unknown" and prov_tax_basis in ("ttc", "ht"):
                    existing_aw.tax_basis = prov_tax_basis
            else:
                existing_aw.amount_status = ao_amount_status
                if prov_tax_basis in ("ttc", "ht") or not existing_aw.tax_basis:
                    existing_aw.tax_basis = prov_tax_basis
            # Do not downgrade a cancelled/superseded/duplicate lifecycle to active from a stale card
            if prov_lifecycle == "cancelled" or not existing_aw.record_lifecycle_status:
                existing_aw.record_lifecycle_status = prov_lifecycle
            if not existing_aw.source_category:
                existing_aw.source_category = "ao_attribution"
            if prov_source_url and not existing_aw.source_url:
                existing_aw.source_url = prov_source_url
            if not existing_aw.extraction_method:
                existing_aw.extraction_method = prov_extraction
            if prov_verification and not existing_aw.verification_status:
                existing_aw.verification_status = prov_verification
            enrich_award(
                existing_aw,
                designations_text=bundle["designations_text"] or None,
                specs_text=bundle["specs_text"] or None,
                main_category=getattr(tender, "main_category", None),
            )
            save_ao_extra_cache(portal_id, ao_data)
        await self.session.flush()
        return tender
