"""One-time idempotent migration script importing YAML profiles & RBAC subscriptions into PostgreSQL."""
import asyncio
from decimal import Decimal
import logging
import uuid

from sqlalchemy import select, text

from src.api.auth import SYSTEM_USERS, get_user_profile_scope, seed_initial_users_to_db
from src.core.tenant_context import use_tenant_context
from src.database.session import system_db_session
from src.models.profile import CompanyProfile, ProfileAlertSubscription
from src.models.tenant import DEFAULT_TENANT_ID
from src.profiles.loader import PROFILES_DIR, load_all_profiles

logger = logging.getLogger(__name__)


async def _run_with_lock_retry(fn, label: str, attempts: int = 4) -> None:
    for attempt in range(1, attempts + 1):
        try:
            await fn()
            return
        except Exception as exc:
            is_transient = isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "lock" in str(exc).lower() or "timeout" in str(exc).lower()
            if not is_transient or attempt >= attempts:
                raise
            logger.warning(f"[migrate_json_to_postgres] Transient lock/timeout on {label} (attempt {attempt}/{attempts}), retrying...")
            await asyncio.sleep(3 * attempt)


async def _apply_pg_lock_timeout(session) -> None:
    dialect = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", None)
    if dialect == "postgresql":
        await session.execute(text("SET LOCAL lock_timeout = '8s'"))


async def run_migration() -> None:
    with use_tenant_context(DEFAULT_TENANT_ID, is_platform_admin=True):
        # 1. Seed users
        async def _seed_users():
            async with system_db_session() as session:
                await _apply_pg_lock_timeout(session)
                await seed_initial_users_to_db(session)

        await _run_with_lock_retry(_seed_users, "seed_users")

        # 2. Import YAML profiles as CompanyProfile rows (one short transaction per profile)
        for prof in load_all_profiles():
            yaml_path = PROFILES_DIR / f"{prof.profile_id}.yaml"
            yaml_text = yaml_path.read_text(encoding="utf-8") if yaml_path.exists() else ""

            async def _sync_prof(p=prof, ytxt=yaml_text):
                async with system_db_session() as session:
                    await _apply_pg_lock_timeout(session)
                    existing = (
                        await session.execute(
                            select(CompanyProfile)
                            .where(
                                CompanyProfile.tenant_id == DEFAULT_TENANT_ID,
                                CompanyProfile.profile_slug == p.profile_id,
                            )
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if existing is None:
                        session.add(
                            CompanyProfile(
                                id=uuid.uuid4(),
                                tenant_id=DEFAULT_TENANT_ID,
                                profile_slug=p.profile_id,
                                profile_name=p.profile_name,
                                config_yaml=ytxt,
                                is_active=True,
                            )
                        )
                    elif ytxt and ((existing.config_yaml or "") != ytxt or (existing.profile_name or "") != p.profile_name):
                        existing.config_yaml = ytxt
                        existing.profile_name = p.profile_name

            await _run_with_lock_retry(_sync_prof, f"profile:{prof.profile_id}")

        # 3. Seed per-profile alert subscriptions from user RBAC scopes
        async def _seed_subs():
            async with system_db_session() as session:
                await _apply_pg_lock_timeout(session)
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

        await _run_with_lock_retry(_seed_subs, "alert_subscriptions")

    print("Migration to PostgreSQL single source completed.")


if __name__ == "__main__":
    asyncio.run(run_migration())
