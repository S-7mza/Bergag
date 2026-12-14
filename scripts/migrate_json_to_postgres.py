"""One-time idempotent migration script importing YAML profiles & RBAC subscriptions into PostgreSQL."""
import asyncio
import json
import uuid
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

from src.api.auth import SYSTEM_USERS, get_user_profile_scope, seed_initial_users_to_db
from src.core.tenant_context import use_tenant_context
from src.database.session import system_db_session
from src.models.profile import CompanyProfile, ProfileAlertSubscription
from src.models.tenant import DEFAULT_TENANT_ID
from src.profiles.loader import PROFILES_DIR, load_all_profiles


async def run_migration() -> None:
    with use_tenant_context(DEFAULT_TENANT_ID, is_platform_admin=True):
        async with system_db_session() as session:
            # 1. Seed users
            await seed_initial_users_to_db(session)

            # 2. Import YAML profiles as CompanyProfile rows
            for prof in load_all_profiles():
                yaml_path = PROFILES_DIR / f"{prof.profile_id}.yaml"
                yaml_text = yaml_path.read_text(encoding="utf-8") if yaml_path.exists() else ""
                existing = (
                    await session.execute(
                        select(CompanyProfile)
                        .where(
                            CompanyProfile.tenant_id == DEFAULT_TENANT_ID,
                            CompanyProfile.profile_slug == prof.profile_id,
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if existing is None:
                    session.add(
                        CompanyProfile(
                            id=uuid.uuid4(),
                            tenant_id=DEFAULT_TENANT_ID,
                            profile_slug=prof.profile_id,
                            profile_name=prof.profile_name,
                            config_yaml=yaml_text,
                            is_active=True,
                        )
                    )
                elif yaml_text and existing.config_yaml != yaml_text:
                    existing.config_yaml = yaml_text
                    existing.profile_name = prof.profile_name

            # 3. Seed per-profile alert subscriptions from user RBAC scopes
            for email, u in SYSTEM_USERS.items():
                scope = get_user_profile_scope(email, u.get("role", "viewer"))
                default_pid = scope.get("default_profile")
                if not default_pid or default_pid == "all":
                    continue
                sub_exists = (
                    await session.execute(
                        select(ProfileAlertSubscription).where(
                            ProfileAlertSubscription.tenant_id == DEFAULT_TENANT_ID,
                            ProfileAlertSubscription.profile_id == default_pid,
                            ProfileAlertSubscription.user_email == email,
                        )
                    )
                ).scalar_one_or_none()
                if sub_exists is None:
                    session.add(
                        ProfileAlertSubscription(
                            id=uuid.uuid4(),
                            tenant_id=DEFAULT_TENANT_ID,
                            profile_id=default_pid,
                            user_email=email,
                            min_score=Decimal("70.00"),
                            digest_enabled=True,
                            instant_enabled=True,
                            is_active=True,
                        )
                    )

            await session.commit()
    print("Migration to PostgreSQL single source completed.")


if __name__ == "__main__":
    asyncio.run(run_migration())
