from typing import Any, Dict, List, Optional

from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.profile import CompanyProfile, ProfileAlertSubscription, ProfileMatch
from src.models.tender import Buyer, Tender


class TenderRepository:
    """Stateless async repository encapsulating PostgreSQL queries for feeds, details, and alerts."""

    @staticmethod
    def build_search_stmt(
        *,
        source_type: str = "all",
        search: Optional[str] = None,
        category: Optional[str] = None,
        status_filter: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ):
        stmt = (
            select(Tender)
            .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        )
        if source_type in ("bdc", "ao"):
            stmt = stmt.where(Tender.source_type == source_type)
        if category and category.lower() != "all":
            stmt = stmt.where(Tender.main_category.ilike(f"%{category}%"))
        if status_filter and status_filter.lower() != "all":
            stmt = stmt.where(Tender.status == status_filter)
        if search and search.strip():
            term = search.strip()
            like_pat = f"%{term}%"
            stmt = stmt.where(
                or_(
                    Tender.title.ilike(like_pat),
                    Tender.reference.ilike(like_pat),
                    Tender.execution_location.ilike(like_pat),
                    Tender.buyer.has(Buyer.official_name.ilike(like_pat)),
                )
            )
        return stmt.order_by(desc(Tender.published_at), desc(Tender.portal_id)).limit(limit).offset(offset)

    @staticmethod
    async def search_tenders(
        session: AsyncSession,
        *,
        source_type: str = "all",
        search: Optional[str] = None,
        category: Optional[str] = None,
        status_filter: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> List[Tender]:
        stmt = TenderRepository.build_search_stmt(
            source_type=source_type,
            search=search,
            category=category,
            status_filter=status_filter,
            limit=limit,
            offset=offset,
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    @staticmethod
    async def get_precomputed_match(
        session: AsyncSession,
        profile_slug: str,
        portal_id: int,
    ) -> Optional[ProfileMatch]:
        stmt = (
            select(ProfileMatch)
            .join(CompanyProfile, ProfileMatch.profile_id == CompanyProfile.id)
            .where(
                ProfileMatch.tender_id == portal_id,
                or_(
                    CompanyProfile.profile_slug == profile_slug,
                    CompanyProfile.profile_name.ilike(f"%{profile_slug}%"),
                ),
            )
            .limit(1)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    @staticmethod
    async def get_active_subscriptions_for_profile(
        session: AsyncSession,
        profile_id: str,
        *,
        digest_only: bool = False,
        instant_only: bool = False,
    ) -> List[ProfileAlertSubscription]:
        stmt = select(ProfileAlertSubscription).where(
            ProfileAlertSubscription.profile_id == profile_id,
            ProfileAlertSubscription.is_active.is_(True),
        )
        if digest_only:
            stmt = stmt.where(ProfileAlertSubscription.digest_enabled.is_(True))
        if instant_only:
            stmt = stmt.where(ProfileAlertSubscription.instant_enabled.is_(True))
        res = await session.execute(stmt)
        return list(res.scalars().all())
