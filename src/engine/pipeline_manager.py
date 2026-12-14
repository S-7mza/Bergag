import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional
from sqlalchemy import select, desc
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid, tenant_scoped_path
from src.models.profile import CompanyProfile, UserTenderAction
from src.models.tender import Tender

logger = logging.getLogger(__name__)

STORAGE_FILE = Path("data/pipeline_ledger.json")


class PipelineManager:
    """
    Manages the founder and team procurement pipeline:
    Shortlisted, In Preparation (Chiffrage), Bidded, Won, Lost, and Rejected tenders.
    Dual persistence per tenant: PostgreSQL with isolated JSON file fallback.
    """

    def __init__(self):
        self._tenant_pipelines: Dict[str, Dict[int, Dict[str, Any]]] = {}
        self._loaded_tenants: set[str] = set()

    def _resolve_tid_str(self, tenant_id: Optional[object] = None) -> str:
        tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
        return str(tid)

    def _storage_path(self, tid_str: str) -> Path:
        return tenant_scoped_path(STORAGE_FILE, tid_str)

    @property
    def _memory_pipeline(self) -> Dict[int, Dict[str, Any]]:
        tid_str = self._resolve_tid_str()
        if tid_str not in self._loaded_tenants:
            self._load_from_storage(tid_str)
        return self._tenant_pipelines.setdefault(tid_str, {})

    @_memory_pipeline.setter
    def _memory_pipeline(self, value: Dict[int, Dict[str, Any]]) -> None:
        tid_str = self._resolve_tid_str()
        self._tenant_pipelines[tid_str] = value
        self._loaded_tenants.add(tid_str)

    def _load_from_storage(self, tid_str: Optional[str] = None):
        """Loads saved actions from per-tenant disk fallback."""
        target_tid = tid_str or self._resolve_tid_str()
        path = self._storage_path(target_tid)
        loaded: Dict[int, Dict[str, Any]] = {}
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    loaded = {int(k): v for k, v in data.items()}
                logger.info(f"Loaded {len(loaded)} pipeline items for tenant {target_tid}.")
            except Exception as e:
                logger.warning(f"Could not read pipeline storage: {e}")
        self._tenant_pipelines[target_tid] = loaded
        self._loaded_tenants.add(target_tid)

    def _save_to_storage(self, tid_str: Optional[str] = None):
        """Saves per-tenant pipeline state to disk fallback."""
        target_tid = tid_str or self._resolve_tid_str()
        path = self._storage_path(target_tid)
        mem = self._tenant_pipelines.get(target_tid, {})
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(mem, f, indent=2, default=str)
        except Exception as e:
            logger.warning(f"Could not save pipeline to storage: {e}")

    async def record_action(
        self,
        portal_id: int,
        action: str,
        user_notes: Optional[str] = None,
        bid_amount_mad: Optional[float] = None,
        profile_id: Optional[str] = None,
        session: Optional[AsyncSession] = None,
        tender_metadata: Optional[Dict[str, Any]] = None,
        user_email: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Records or updates a tender in the user pipeline.
        Saves to memory/disk and syncs with PostgreSQL if available.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        action_id = str(uuid.uuid4())

        existing_entry = self._memory_pipeline.get(portal_id) or self._memory_pipeline.get(str(portal_id)) or {}
        eff_bid_amount = (
            float(bid_amount_mad)
            if bid_amount_mad is not None
            else existing_entry.get("bid_amount_mad")
        )

        # Build pipeline record
        entry = {
            "action_id": action_id,
            "portal_id": portal_id,
            "action": action,
            "user_notes": user_notes or "",
            "bid_amount_mad": eff_bid_amount,
            "actioned_at": now_iso,
            "profile_id": profile_id or "00000000-0000-0000-0000-000000000000"
        }

        # Merge any provided tender metadata
        if tender_metadata:
            entry.update({
                "reference": tender_metadata.get("reference", f"BDC/#{portal_id}"),
                "title": tender_metadata.get("title", f"Consultation #{portal_id}"),
                "buyer_name": tender_metadata.get("buyer_name", "Organisme Public"),
                "execution_location": tender_metadata.get("execution_location", "Maroc (National)"),
                "deadline_at": tender_metadata.get("deadline_at", "—"),
                "main_category": tender_metadata.get("main_category", "Fournitures"),
                "source_type": tender_metadata.get("source_type", "bdc"),
                "match_score": tender_metadata.get("match_score", 85.0)
            })
        elif existing_entry:
            # Preserve existing metadata
            for key in ["reference", "title", "buyer_name", "execution_location", "deadline_at", "main_category", "source_type", "match_score"]:
                if key in existing_entry:
                    entry[key] = existing_entry[key]
            if user_notes is None and existing_entry.get("user_notes"):
                entry["user_notes"] = existing_entry["user_notes"]
        entry["deleted"] = False

        if session and not entry.get("title"):
            try:
                t_row = (
                    await session.execute(
                        select(Tender)
                        .options(selectinload(Tender.buyer))
                        .where(Tender.portal_id == portal_id)
                    )
                ).scalar_one_or_none()
                if t_row:
                    entry.setdefault("reference", t_row.reference)
                    entry.setdefault("title", t_row.title)
                    entry.setdefault("buyer_name", t_row.buyer.official_name if t_row.buyer else "Acheteur Public")
                    entry.setdefault("execution_location", t_row.execution_location or "Maroc (National)")
                    entry.setdefault("deadline_at", t_row.deadline_at.strftime("%d/%m/%Y %H:%M") if t_row.deadline_at else "—")
                    entry.setdefault("main_category", t_row.main_category)
                    entry.setdefault("source_type", getattr(t_row, "source_type", "bdc") or "bdc")
            except Exception as e:
                logger.debug(f"Pipeline metadata lookup skipped for #{portal_id}: {e}")

        # 1. Resolve current tenant workspace
        tid = get_current_tenant_id()
        eff_prof_id = profile_id
        if not eff_prof_id and session:
            try:
                cp = (
                    await session.execute(
                        select(CompanyProfile.id).where(CompanyProfile.tenant_id == tid).limit(1)
                    )
                ).scalar_one_or_none()
                if cp is not None:
                    eff_prof_id = str(cp)
            except Exception:
                pass
        entry["profile_id"] = eff_prof_id or str(tid)
        entry["tenant_id"] = str(tid)

        # 2. Save to per-tenant memory & JSON
        self._memory_pipeline[portal_id] = entry
        self._save_to_storage()

        # 3. Sync to PostgreSQL if session is active
        if session:
            try:
                prof_uuid = parse_tenant_uuid(entry["profile_id"], default=tid)
                stmt = (
                    select(UserTenderAction)
                    .where(
                        UserTenderAction.tenant_id == tid,
                        UserTenderAction.tender_id == portal_id,
                    )
                    .order_by(desc(UserTenderAction.actioned_at))
                )
                res = await session.execute(stmt)
                existing_rows = list(res.scalars().all())
                now_dt = datetime.now(timezone.utc)

                if existing_rows:
                    keeper = next(
                        (r for r in existing_rows if r.profile_id == prof_uuid and r.action == action),
                        existing_rows[0],
                    )
                    for r in existing_rows:
                        if r is not keeper:
                            await session.delete(r)
                    await session.flush()
                    keeper.action = action
                    if user_notes is not None:
                        keeper.user_notes = user_notes
                    if user_email:
                        keeper.user_email = user_email
                    if hasattr(keeper, "extra_data"):
                        keeper.extra_data = entry
                    keeper.actioned_at = now_dt
                else:
                    new_action = UserTenderAction(
                        id=uuid.UUID(action_id),
                        tenant_id=tid,
                        profile_id=prof_uuid,
                        tender_id=portal_id,
                        user_email=user_email,
                        action=action,
                        user_notes=user_notes,
                        extra_data=entry,
                        actioned_at=now_dt,
                    )
                    session.add(new_action)
                await session.commit()
            except Exception as e:
                await session.rollback()
                logger.warning(f"DB sync error for pipeline action #{portal_id}: {e}")

            # Auto-follow / auto-mute in EntityWatch for lifecycle notifications scoped by tenant
            if user_email:
                try:
                    from src.models.notification import EntityWatch

                    clean_email = user_email.strip().lower()
                    act_l = (action or "").lower()
                    watch = (
                        await session.execute(
                            select(EntityWatch).where(
                                EntityWatch.tenant_id == tid,
                                EntityWatch.user_email == clean_email,
                                EntityWatch.entity_type == "tender",
                                EntityWatch.entity_key == str(portal_id),
                            )
                        )
                    ).scalar_one_or_none()
                    if act_l in ("shortlisted", "in_preparation", "in_prep", "bidded"):
                        if watch is None:
                            session.add(
                                EntityWatch(
                                    id=uuid.uuid4(),
                                    tenant_id=tid,
                                    user_email=clean_email,
                                    entity_type="tender",
                                    entity_key=str(portal_id),
                                    entity_label=entry.get("title") or f"Consultation #{portal_id}",
                                    watch_reason="auto_pipeline",
                                    muted=False,
                                )
                            )
                        else:
                            watch.muted = False
                            if entry.get("title"):
                                watch.entity_label = entry.get("title")
                        await session.commit()
                    elif act_l in ("rejected", "deleted") and watch is not None:
                        watch.muted = True
                        await session.commit()
                except Exception as we:
                    logger.debug(f"Auto-watch sync skipped for #{portal_id}: {we}")

        logger.info(f"Pipeline updated: tender #{portal_id} set to '{action}'")
        return entry

    async def get_pipeline_items(
        self,
        session: Optional[AsyncSession] = None,
        action_filter: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Retrieves all active items in the active tenant's pipeline.
        Tries DB first, then enriches with per-tenant memory store.
        """
        items: List[Dict[str, Any]] = []
        tid = get_current_tenant_id()

        if session:
            try:
                stmt = (
                    select(UserTenderAction, Tender)
                    .join(Tender, UserTenderAction.tender_id == Tender.portal_id)
                    .options(selectinload(Tender.buyer))
                    .where(
                        UserTenderAction.tenant_id == tid,
                        UserTenderAction.action != "deleted",
                    )
                    .order_by(desc(UserTenderAction.actioned_at))
                )
                if action_filter and action_filter != "all":
                    stmt = stmt.where(UserTenderAction.action == action_filter)

                res = await session.execute(stmt)
                rows = res.all()
                seen_db_ids = set()

                for act, t in rows:
                    if t.portal_id in seen_db_ids:
                        continue
                    seen_db_ids.add(t.portal_id)
                    mem_data = self._memory_pipeline.get(t.portal_id, {})
                    if mem_data.get("deleted") or mem_data.get("action") == "deleted":
                        continue
                    items.append({
                        "action_id": str(act.id),
                        "portal_id": t.portal_id,
                        "source_type": getattr(t, "source_type", "bdc") or "bdc",
                        "reference": t.reference,
                        "title": t.title,
                        "buyer_name": t.buyer.official_name if t.buyer else "Acheteur Public",
                        "execution_location": t.execution_location or "Maroc (National)",
                        "deadline_at": t.deadline_at.strftime("%d/%m/%Y %H:%M") if t.deadline_at else "—",
                        "main_category": t.main_category,
                        "action": act.action,
                        "user_notes": act.user_notes or mem_data.get("user_notes", ""),
                        "bid_amount_mad": (
                            mem_data.get("bid_amount_mad")
                            if mem_data.get("bid_amount_mad") is not None
                            else (act.extra_data or {}).get("bid_amount_mad")
                        ),
                        "match_score": mem_data.get("match_score", 88.0),
                        "actioned_at": act.actioned_at.strftime("%d/%m/%Y %H:%M") if act.actioned_at else ""
                    })
            except Exception as e:
                logger.debug(f"DB pipeline query fallback to storage: {e}")

        # Merge memory/disk items not yet returned from DB (or when DB session is offline)
        seen_ids = {int(it["portal_id"]) for it in items if it.get("portal_id")}
        for p_id, item in sorted(
            self._memory_pipeline.items(),
            key=lambda x: x[1].get("actioned_at", ""),
            reverse=True,
        ):
            if int(p_id) in seen_ids:
                continue
            if item.get("deleted") or item.get("action") == "deleted":
                continue
            if action_filter and action_filter != "all" and item.get("action") != action_filter:
                continue
            items.append(dict(item))

        # Hydrate any items missing title/reference/buyer_name/source_type from Tender table
        missing_meta_ids = [
            int(it["portal_id"])
            for it in items
            if it.get("portal_id") and (not it.get("title") or not it.get("reference") or not it.get("source_type"))
        ]
        if session and missing_meta_ids:
            try:
                t_rows = (
                    await session.execute(
                        select(Tender)
                        .options(selectinload(Tender.buyer))
                        .where(Tender.portal_id.in_(missing_meta_ids))
                    )
                ).scalars().all()
                t_map = {int(t.portal_id): t for t in t_rows}
                for it in items:
                    t_obj = t_map.get(int(it["portal_id"]))
                    if not t_obj:
                        continue
                    it["reference"] = it.get("reference") or t_obj.reference
                    it["title"] = it.get("title") or t_obj.title
                    it["buyer_name"] = it.get("buyer_name") or (t_obj.buyer.official_name if t_obj.buyer else "Acheteur Public")
                    it["execution_location"] = it.get("execution_location") or t_obj.execution_location or "Maroc (National)"
                    it["deadline_at"] = it.get("deadline_at") or (t_obj.deadline_at.strftime("%d/%m/%Y %H:%M") if t_obj.deadline_at else "—")
                    it["main_category"] = it.get("main_category") or t_obj.main_category
                    it["source_type"] = it.get("source_type") or getattr(t_obj, "source_type", "bdc") or "bdc"
            except Exception as e:
                logger.debug(f"Pipeline DB hydration skipped: {e}")

        # Fallback title & cached AI score if tender was not yet in DB
        try:
            from src.engine.ai_matching_agent import ai_matching_agent
        except Exception:
            ai_matching_agent = None
        for it in items:
            pid = it.get("portal_id")
            if not it.get("title") and pid:
                it["title"] = f"Consultation #{pid}"
            if (not it.get("match_score")) and pid and ai_matching_agent is not None:
                diag = ai_matching_agent.get_cached_diagnosis(int(pid))
                if diag and getattr(diag, "matching_rate", None) is not None:
                    it["match_score"] = round(float(diag.matching_rate), 1)

        try:
            from src.engine.dossier_followup import DossierFollowupService
            await DossierFollowupService.enrich_pipeline_items(session, items)
        except Exception as e:
            logger.debug(f"Dossier follow-up enrichment skipped: {e}")

        return items

    async def get_tender_action(self, portal_id: int, session: Optional[AsyncSession] = None) -> Optional[str]:
        """Returns the current active pipeline stage for a tender within current tenant (or None)."""
        tid = get_current_tenant_id()
        if session:
            try:
                stmt = (
                    select(UserTenderAction.action)
                    .where(
                        UserTenderAction.tenant_id == tid,
                        UserTenderAction.tender_id == portal_id,
                    )
                    .order_by(desc(UserTenderAction.actioned_at))
                    .limit(1)
                )
                act = (await session.execute(stmt)).scalar_one_or_none()
                if act and act != "deleted":
                    return str(act)
                if act == "deleted":
                    return None
            except Exception as e:
                logger.debug(f"DB get_tender_action fallback #{portal_id}: {e}")

        mem = self._memory_pipeline.get(int(portal_id))
        if mem and not mem.get("deleted") and mem.get("action") != "deleted":
            return mem.get("action")
        return None

    async def remove_item(
        self,
        portal_id: int,
        session: Optional[AsyncSession] = None,
        user_email: Optional[str] = None,
    ) -> bool:
        """Soft-deletes a tender from active tenant pipeline tracking while preserving audit history."""
        tid = get_current_tenant_id()
        now_iso = datetime.now(timezone.utc).isoformat()
        existing = dict(self._memory_pipeline.get(portal_id) or {"portal_id": portal_id})
        existing["action"] = "deleted"
        existing["deleted"] = True
        existing["deleted_at"] = now_iso
        existing["actioned_at"] = now_iso
        self._memory_pipeline[portal_id] = existing
        self._save_to_storage()

        if session:
            try:
                stmt = (
                    select(UserTenderAction)
                    .where(
                        UserTenderAction.tenant_id == tid,
                        UserTenderAction.tender_id == portal_id,
                    )
                    .order_by(desc(UserTenderAction.actioned_at))
                )
                res = await session.execute(stmt)
                rows = list(res.scalars().all())
                if rows:
                    keeper = next((r for r in rows if r.action == "deleted"), rows[0])
                    for r in rows:
                        if r is not keeper:
                            await session.delete(r)
                    await session.flush()
                    keeper.action = "deleted"
                    keeper.actioned_at = datetime.now(timezone.utc)
                    await session.commit()
            except Exception as e:
                await session.rollback()
                logger.warning(f"DB pipeline soft-delete error #{portal_id}: {e}")

            if user_email:
                try:
                    from src.models.notification import EntityWatch

                    watch = (
                        await session.execute(
                            select(EntityWatch).where(
                                EntityWatch.tenant_id == tid,
                                EntityWatch.user_email == user_email.strip().lower(),
                                EntityWatch.entity_type == "tender",
                                EntityWatch.entity_key == str(portal_id),
                            )
                        )
                    ).scalar_one_or_none()
                    if watch is not None:
                        watch.muted = True
                        await session.commit()
                except Exception:
                    pass

        return True

pipeline_manager = PipelineManager()
