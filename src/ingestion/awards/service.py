import logging
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession
from src.scraper.client import PortalHttpClient
from src.scraper.results_spider import ResultsSpider
from src.ingestion.awards.matcher import AwardMatcher, compute_compound_ref_key
from src.ingestion.utils import slugify
from src.models.raw import RawIngestionLog
from src.models.tender import Award, Tender, Buyer

logger = logging.getLogger(__name__)

class AwardsIngestionService:
    """
    Dedicated domain service for Awards & Results ingestion:
    - Atomically ingests award records into the 'awards' table
    - Normalizes compound reference keys
    - Cross-links awards with existing active/closed Tenders
    - Updates Tender lifecycle status ('attribue', 'infructueux')
    - Resolves public buyer entities
    """
    def __init__(self, session: AsyncSession, client: Optional[PortalHttpClient] = None):
        self.session = session
        self.client = client
        self.spider = ResultsSpider(client) if client else None
        self.matcher = AwardMatcher(session)
        self._buyer_cache = {}

    async def get_or_create_buyer(self, official_name: str, location_hint: Optional[str] = None) -> Buyer:
        slug = slugify(official_name)[:255]
        if slug in self._buyer_cache:
            return self._buyer_cache[slug]

        stmt = select(Buyer).where(Buyer.slug == slug)
        res = await self.session.execute(stmt)
        buyer = res.scalar_one_or_none()

        if not buyer:
            buyer_type = "commune" if "commune" in official_name.lower() else "organisme"
            buyer = Buyer(
                slug=slug,
                official_name=official_name,
                buyer_type=buyer_type[:64],
                city=location_hint[:64] if location_hint else None
            )
            self.session.add(buyer)
            await self.session.flush()

        self._buyer_cache[slug] = buyer
        return buyer

    async def ingest_award(self, award_data: dict, raw_log: Optional[RawIngestionLog] = None) -> Award:
        """
        Idempotently inserts or updates an Award notice in the PostgreSQL database.
        Resolves compound natural key, links to canonical Tender if present,
        and ensures transactional consistency.
        """
        if raw_log:
            if getattr(raw_log, "id", None) is None:
                import uuid as _uuid
                raw_log.id = _uuid.uuid4()
            self.session.add(raw_log)

        buyer_name = (award_data.get("buyer_name") or "Acheteur Inconnu").strip()
        reference = (award_data.get("reference") or "").strip()[:64]
        title = (award_data.get("title") or "").strip()
        raw_winner = (award_data.get("winner_name") or "—").strip()
        winner_name = re.sub(
            r"^(?:\d{1,2}\s*h(?:\s*\d{2})?\s+)?\d{2}/\d{2}/\d{4}\s+",
            "",
            raw_winner,
            flags=re.IGNORECASE,
        ).strip() or raw_winner
        status = (award_data.get("status") or "Attribué").strip()[:32]

        # 1. Resolve Buyer entity
        await self.get_or_create_buyer(buyer_name)

        # 2. Compute canonical compound key
        compound_key = compute_compound_ref_key(buyer_name, reference)[:255]

        # 3. Attempt multi-pass cross-linking with strict source_type, date & title guards
        tender_id = await self.matcher.find_matching_tender(
            buyer_name=buyer_name,
            reference=reference,
            title=title,
            published_at=award_data.get("published_at"),
            source_type=award_data.get("source_type"),
            compound_ref_key=compound_key,
            devis_received_count=award_data.get("devis_received_count"),
            source_category=award_data.get("source_category"),
        )

        # 4. Safe datetime parsing with timezone
        pub_raw = award_data.get("published_at")
        if isinstance(pub_raw, datetime):
            pub_dt = pub_raw if pub_raw.tzinfo else pub_raw.replace(tzinfo=timezone.utc)
        elif isinstance(pub_raw, str):
            try:
                pub_dt = datetime.fromisoformat(pub_raw)
                if not pub_dt.tzinfo:
                    pub_dt = pub_dt.replace(tzinfo=timezone.utc)
            except Exception:
                pub_dt = datetime.now(timezone.utc)
        else:
            pub_dt = datetime.now(timezone.utc)

        # 5. Amount TTC and Devis count
        try:
            amount = Decimal(str(award_data.get("amount_ttc", 0.0) or 0.0))
            if not amount.is_finite():
                amount = Decimal("0.00")
            else:
                amount = amount.quantize(Decimal("0.01"))
        except Exception:
            amount = Decimal("0.00")

        devis_count = award_data.get("devis_received_count")
        if devis_count is not None:
            try:
                devis_count = int(devis_count)
            except (ValueError, TypeError):
                devis_count = None

        # 6. Idempotency check: query existing award by compound_ref_key and winner_name
        stmt = (
            select(Award)
            .where(Award.compound_ref_key == compound_key)
            .where(Award.winner_name == winner_name)
            .order_by(Award.scraped_at.desc())
        )
        res = await self.session.execute(stmt)
        try:
            award = res.scalar_one_or_none()
        except MultipleResultsFound:
            res_dup = await self.session.execute(stmt.limit(1))
            award = res_dup.scalars().first()

        prov_raw_log_id = getattr(raw_log, "id", None) if raw_log else None
        prov_source_url = (
            getattr(raw_log, "source_url", None) if raw_log else None
        ) or award_data.get("source_url")
        prov_source_category = award_data.get("source_category") or ("bdc_result" if raw_log else None)
        prov_extraction_method = award_data.get("extraction_method") or ("structured_html" if raw_log else None)
        prov_amount_status = "published" if amount > Decimal("0") else "unpublished"
        prov_verification = "verified_source" if (raw_log or prov_source_url) else None
        prov_tax_basis = award_data.get("tax_basis") or (
            "ttc" if (raw_log or (amount > Decimal("0") and not str(compound_key).startswith("AO:"))) else None
        )
        prov_lifecycle = award_data.get("record_lifecycle_status") or (
            "cancelled" if "annul" in status.lower() else "active"
        )
        from src.engine.art91_mapping import load_art91_mappings, resolve_art91_dimensions
        art91_maps = load_art91_mappings()
        art91_dims = resolve_art91_dimensions(
            published_at=pub_dt,
            buyer_name_raw=buyer_name,
            ordonnateur_hint=award_data.get("ordonnateur_hint"),
            nature_raw=award_data.get("nature_raw"),
            category_raw=award_data.get("category_raw"),
            explicit_authority_map=art91_maps["authority_scopes"],
            explicit_nature_map=art91_maps["legal_natures"],
            mapping_version=art91_maps["version"],
        )
        art91_conf = max(
            float(art91_dims["authority"]["confidence"]),
            float(art91_dims["legal_nature"]["confidence"]),
        ) if (art91_dims["authority_scope_key"] != "unresolved" or art91_dims["legal_nature_code"] != "unresolved") else 0.0

        if award:
            # Update existing record
            award.amount_ttc = amount
            award.amount_status = prov_amount_status
            award.record_lifecycle_status = prov_lifecycle
            if prov_tax_basis:
                award.tax_basis = prov_tax_basis
            award.devis_received_count = devis_count
            award.status = status
            award.title_raw = title
            award.buyer_name_raw = buyer_name
            if tender_id and not award.tender_id:
                award.tender_id = tender_id
            if prov_raw_log_id is not None:
                award.raw_log_id = prov_raw_log_id
            if prov_source_url and not award.source_url:
                award.source_url = prov_source_url
            if prov_source_category and not award.source_category:
                award.source_category = prov_source_category
            if prov_extraction_method and not award.extraction_method:
                award.extraction_method = prov_extraction_method
            if prov_verification and not award.verification_status:
                award.verification_status = prov_verification
            award.authority_scope_key = art91_dims["authority_scope_key"]
            award.legal_nature_code = art91_dims["legal_nature_code"]
            award.art91_mapping_version = art91_dims["mapping_version"]
            award.art91_mapping_confidence = art91_conf
            logger.debug(f"Updated existing award {compound_key} [{winner_name}]")
        else:
            # Create new award record
            winner_id = award_data.get("winner_identifier")
            award = Award(
                tender_id=tender_id,
                compound_ref_key=compound_key,
                reference=reference,
                buyer_name_raw=buyer_name,
                title_raw=title,
                winner_name=winner_name,
                winner_identifier=str(winner_id)[:64] if winner_id else None,
                amount_ttc=amount,
                devis_received_count=devis_count,
                status=status,
                published_at=pub_dt,
                raw_log_id=prov_raw_log_id,
                source_category=prov_source_category,
                source_url=prov_source_url,
                extraction_method=prov_extraction_method,
                amount_status=prov_amount_status,
                verification_status=prov_verification,
                tax_basis=prov_tax_basis,
                record_lifecycle_status=prov_lifecycle,
                authority_scope_key=art91_dims["authority_scope_key"],
                legal_nature_code=art91_dims["legal_nature_code"],
                art91_mapping_version=art91_dims["mapping_version"],
                art91_mapping_confidence=art91_conf,
            )
            self.session.add(award)
            logger.debug(f"Created new award {compound_key} [{winner_name}] -> #{tender_id or 'unlinked'}")

        # 7. If linked to an active tender, transition its status (never clobber 'annule' or cross-source)
        main_cat_hint = award_data.get("main_category")
        if tender_id:
            from src.ingestion.awards.matcher import is_award_compatible_with_tender
            stmt_tender = select(Tender).where(Tender.portal_id == tender_id)
            tender_res = await self.session.execute(stmt_tender)
            linked_tender = tender_res.scalar_one_or_none()
            if linked_tender and is_award_compatible_with_tender(
                tender_source_type=linked_tender.source_type,
                tender_published_at=linked_tender.published_at,
                tender_title=linked_tender.title,
                award_source_type=award_data.get("source_type") or "",
                award_published_at=pub_dt,
                award_title=title,
                award_devis_count=devis_count,
                award_compound_ref_key=compound_key,
            ):
                if (linked_tender.status or "").lower() not in ("annule", "cancelled"):
                    linked_tender.status = "attribue" if status == "Attribué" else "infructueux"
                if not main_cat_hint:
                    main_cat_hint = getattr(linked_tender, "main_category", None)
            elif linked_tender:
                award.tender_id = None
                tender_id = None

        raw_line_items = award_data.get("line_items")
        if (main_cat_hint or raw_line_items) and getattr(award, "sector_source", None) != "manual":
            from src.engine.art91_mapping import build_art91_text_bundle
            from src.engine.award_enrichment import enrich_award

            bundle = build_art91_text_bundle(title, raw_line_items if isinstance(raw_line_items, list) else None)
            enrich_award(
                award,
                designations_text=bundle["designations_text"] or None,
                specs_text=bundle["specs_text"] or None,
                main_category=main_cat_hint,
                legal_nature_code=getattr(award, "legal_nature_code", None),
            )

        await self.session.flush()
        return award
