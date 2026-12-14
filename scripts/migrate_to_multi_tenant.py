"""Idempotent data migration script: backfills legacy data/*.json singletons into multi-tenant PostgreSQL tables."""

import argparse
import asyncio
import json
import logging
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict
import uuid

from sqlalchemy import select, text

from src.database.session import async_session_factory
from src.models.preparation import TenderPreparation
from src.models.profile import CompanyProfile, UserTenderAction
from src.models.tenant import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_SLUG,
    ProfileFeedback,
    RadarShareLink,
    Tenant,
    TenderStudy,
    TunerState,
)
from src.models.user import User as UserORM

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("migrate_to_multi_tenant")

DATA_DIR = Path("data")


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed reading %s: %s", path, exc)
        return default


async def backfill_multi_tenant(dry_run: bool = False) -> Dict[str, Any]:
    """Migrates legacy data/*.json files & tenant files under DEFAULT_TENANT_ID cleanly and idempotently."""
    summary: Dict[str, int] = {
        "company_details": 0,
        "rbac_users": 0,
        "preparations": 0,
        "studies": 0,
        "feedbacks": 0,
        "tuner_states": 0,
        "radar_shares": 0,
        "pipeline_actions": 0,
        "files_copied": 0,
    }

    async with async_session_factory() as session:
        # Run under platform admin RLS context during migration
        if session.bind and session.bind.dialect.name == "postgresql":
            await session.execute(text("SET LOCAL app.is_platform_admin = 'true'"))

        tenant = (
            await session.execute(select(Tenant).where(Tenant.id == DEFAULT_TENANT_ID))
        ).scalar_one_or_none()
        if tenant is None:
            tenant = Tenant(
                id=DEFAULT_TENANT_ID,
                slug=DEFAULT_TENANT_SLUG,
                company_name="Bergag Workspace",
                plan="enterprise",
                is_active=True,
                company_details={},
                settings={},
            )
            session.add(tenant)
            await session.flush()

        # 1. Company profile JSON -> Tenant.company_details
        company_json = _load_json(DATA_DIR / "company_profile.json", {})
        if isinstance(company_json, dict) and company_json:
            if not tenant.company_details:
                tenant.company_details = company_json
                if company_json.get("company_name"):
                    tenant.company_name = str(company_json["company_name"])[:255]
                summary["company_details"] = 1

        # 2. User profile RBAC -> users.default_profile / allowed_profiles
        rbac_json = _load_json(DATA_DIR / "user_profile_rbac.json", {})
        if isinstance(rbac_json, dict):
            for email_key, scope in rbac_json.items():
                if not isinstance(scope, dict):
                    continue
                db_user = (
                    await session.execute(
                        select(UserORM).where(UserORM.email == str(email_key).strip().lower())
                    )
                ).scalar_one_or_none()
                if db_user is not None:
                    db_user.default_profile = str(scope.get("default_profile") or "special_ai_hybrid")
                    db_user.allowed_profiles = list(scope.get("allowed_profiles") or ["*"])
                    summary["rbac_users"] += 1

        # 3. Preparations ledger -> tender_preparations
        prep_json = _load_json(DATA_DIR / "preparations_ledger.json", {})
        if isinstance(prep_json, dict):
            for pid_str, entry in prep_json.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    pid = int(pid_str)
                except ValueError:
                    continue
                existing = (
                    await session.execute(
                        select(TenderPreparation).where(
                            TenderPreparation.tenant_id == DEFAULT_TENANT_ID,
                            TenderPreparation.portal_id == pid,
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    session.add(
                        TenderPreparation(
                            tenant_id=DEFAULT_TENANT_ID,
                            portal_id=pid,
                            source_type=str(entry.get("source_type") or "bdc"),
                            checklist=entry.get("checklist") or [],
                            sourcing_items=entry.get("sourcing_items") or [],
                            profiles_needed=entry.get("profiles_needed") or [],
                            equipment_needed=entry.get("equipment_needed") or [],
                            analysis_meta=entry.get("analysis_meta") or {},
                            notes=entry.get("notes"),
                            updated_by=entry.get("updated_by"),
                        )
                    )
                    summary["preparations"] += 1

        # 4. Expert studies ledger -> tender_studies
        studies_json = _load_json(DATA_DIR / "expert_studies_ledger.json", {})
        if isinstance(studies_json, dict):
            for pid_str, entry in studies_json.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    pid = int(pid_str)
                except ValueError:
                    continue
                existing = (
                    await session.execute(
                        select(TenderStudy).where(
                            TenderStudy.tenant_id == DEFAULT_TENANT_ID,
                            TenderStudy.portal_id == pid,
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    session.add(
                        TenderStudy(
                            tenant_id=DEFAULT_TENANT_ID,
                            portal_id=pid,
                            source_type=str(entry.get("source_type") or "bdc"),
                            study_status=str(entry.get("study_status") or entry.get("status") or "pending"),
                            study_data=entry,
                            ai_diagnosis=entry.get("ai_diagnosis"),
                            study_markdown=entry.get("study_markdown"),
                        )
                    )
                    summary["studies"] += 1

        # 5. Sector feedback -> profile_feedbacks
        feedback_json = _load_json(DATA_DIR / "sector_feedback.json", {})
        if isinstance(feedback_json, dict):
            for profile_slug, entries in feedback_json.items():
                if not isinstance(entries, dict):
                    continue
                for pid_str, entry in entries.items():
                    if not isinstance(entry, dict):
                        continue
                    try:
                        pid = int(pid_str)
                    except ValueError:
                        continue
                    existing = (
                        await session.execute(
                            select(ProfileFeedback).where(
                                ProfileFeedback.tenant_id == DEFAULT_TENANT_ID,
                                ProfileFeedback.profile_slug == str(profile_slug),
                                ProfileFeedback.portal_id == pid,
                            )
                        )
                    ).scalar_one_or_none()
                    if existing is None:
                        session.add(
                            ProfileFeedback(
                                tenant_id=DEFAULT_TENANT_ID,
                                profile_slug=str(profile_slug),
                                portal_id=pid,
                                decision=str(entry.get("decision") or "accept"),
                                reason=entry.get("reason"),
                                keywords=entry.get("keywords") or [],
                                buyer_name=entry.get("buyer_name"),
                                category=entry.get("category"),
                                metadata_json=entry,
                            )
                        )
                        summary["feedbacks"] += 1

        # 6. Tuner ledger -> tuner_states
        tuner_json = _load_json(DATA_DIR / "tuner_ledger.json", {})
        if isinstance(tuner_json, dict):
            for profile_slug, state in tuner_json.items():
                if not isinstance(state, dict):
                    continue
                existing = (
                    await session.execute(
                        select(TunerState).where(
                            TunerState.tenant_id == DEFAULT_TENANT_ID,
                            TunerState.profile_slug == str(profile_slug),
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    session.add(
                        TunerState(
                            tenant_id=DEFAULT_TENANT_ID,
                            profile_slug=str(profile_slug),
                            state_data=state,
                        )
                    )
                    summary["tuner_states"] += 1

        # 7. Radar shares -> radar_share_links
        radar_shares = _load_json(DATA_DIR / "radar_shares.json", {})
        if isinstance(radar_shares, dict):
            now = datetime.now(timezone.utc)
            for token, item in radar_shares.items():
                if not isinstance(item, dict):
                    continue
                existing = (
                    await session.execute(
                        select(RadarShareLink).where(RadarShareLink.token == str(token))
                    )
                ).scalar_one_or_none()
                if existing is None:
                    exp_raw = item.get("expires_at")
                    try:
                        exp_dt = datetime.fromisoformat(str(exp_raw)) if exp_raw else (now + timedelta(days=30))
                    except Exception:
                        exp_dt = now + timedelta(days=30)
                    session.add(
                        RadarShareLink(
                            tenant_id=DEFAULT_TENANT_ID,
                            token=str(token),
                            radar_type=str(item.get("radar_type") or "buyer"),
                            target_key=str(item.get("target_key") or ""),
                            title=item.get("title"),
                            created_by_email=str(item.get("created_by_email") or "admin@bergag.ma"),
                            snapshot_data=item.get("snapshot") or {},
                            pin_hash=item.get("pin_hash"),
                            expires_at=exp_dt,
                            view_count=int(item.get("view_count") or 0),
                        )
                    )
                    summary["radar_shares"] += 1

        # 8. Pipeline ledger -> ensure default CompanyProfile & backfill UserTenderAction
        pipeline_json = _load_json(DATA_DIR / "pipeline_ledger.json", {})
        if isinstance(pipeline_json, dict) and pipeline_json:
            cp = (
                await session.execute(
                    select(CompanyProfile).where(CompanyProfile.tenant_id == DEFAULT_TENANT_ID).limit(1)
                )
            ).scalar_one_or_none()
            if cp is None:
                cp = CompanyProfile(
                    id=uuid.uuid4(),
                    tenant_id=DEFAULT_TENANT_ID,
                    profile_name="special_ai_hybrid",
                    config_yaml="# Backfilled default tenant profile",
                    is_active=True,
                )
                session.add(cp)
                await session.flush()

            for pid_str, entry in pipeline_json.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    pid = int(pid_str)
                except ValueError:
                    continue
                action = str(entry.get("action") or "shortlisted")
                existing = (
                    await session.execute(
                        select(UserTenderAction).where(
                            UserTenderAction.tenant_id == DEFAULT_TENANT_ID,
                            UserTenderAction.tender_id == pid,
                            UserTenderAction.action == action,
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    session.add(
                        UserTenderAction(
                            tenant_id=DEFAULT_TENANT_ID,
                            profile_id=cp.id,
                            tender_id=pid,
                            action=action,
                            rejection_reason=entry.get("rejection_reason"),
                            user_notes=entry.get("notes") or entry.get("user_notes"),
                            extra_data=entry,
                        )
                    )
                    summary["pipeline_actions"] += 1

        # 9. Tenant-scope local file stores (brief_images)
        legacy_img_dir = DATA_DIR / "brief_images"
        tenant_img_dir = DATA_DIR / "tenants" / str(DEFAULT_TENANT_ID) / "brief_images"
        if legacy_img_dir.exists() and not dry_run:
            tenant_img_dir.mkdir(parents=True, exist_ok=True)
            for src_file in legacy_img_dir.rglob("*"):
                if src_file.is_file():
                    rel = src_file.relative_to(legacy_img_dir)
                    dst = tenant_img_dir / rel
                    if not dst.exists():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_file, dst)
                        summary["files_copied"] += 1

        if dry_run:
            await session.rollback()
            logger.info("DRY RUN complete (no changes committed): %s", summary)
        else:
            await session.commit()
            logger.info("Multi-tenant backfill committed: %s", summary)

    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backfill legacy data/*.json into multi-tenant PostgreSQL.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect counts without committing DB changes.")
    args = parser.parse_args()
    asyncio.run(backfill_multi_tenant(dry_run=args.dry_run))
