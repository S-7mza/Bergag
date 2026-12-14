import logging
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.notification import NotificationPreference, NotificationRule
from src.models.profile import CompanyProfile, ProfileMatch
from src.models.tender import AoDetail, Tender
from src.profiles.loader import resolve_profile_slug

logger = logging.getLogger(__name__)


def _norm_text(value: Optional[str]) -> str:
    raw = (value or "").strip().lower()
    if not raw:
        return ""
    decomposed = unicodedata.normalize("NFKD", raw)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _coerce_datetime(val: Any) -> Optional[datetime]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str):
        raw = val.strip()
        if not raw or raw == "—":
            return None
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
            try:
                dt = datetime.strptime(raw.replace("Z", "+0000"), fmt)
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


@dataclass
class RuleMatchResult:
    matched: bool
    reason: str
    rule_id: Optional[str] = None
    rule_name: Optional[str] = None
    tier: str = "core"
    priority: str = "P2"
    channels: List[str] = None  # type: ignore[assignment]
    grouping_mode: str = "rollup"

    def __post_init__(self) -> None:
        if self.channels is None:
            self.channels = ["in_app"]


def evaluate_rule_against_tender(
    rule: NotificationRule | Dict[str, Any],
    tender_data: Dict[str, Any],
    *,
    score: float,
    profile_id: str,
    now_utc: Optional[datetime] = None,
) -> RuleMatchResult:
    """Evaluates a single user NotificationRule against a scored tender snapshot."""
    now = now_utc or datetime.now(timezone.utc)

    def _get(field: str, default: Any = None) -> Any:
        if isinstance(rule, dict):
            return rule.get(field, default)
        return getattr(rule, field, default)

    rule_id = str(_get("id", "")) or None
    rule_name = str(_get("name", "Règle"))
    tier = str(_get("tier", "core") or "core").lower()
    channels = list(_get("channels") or ["in_app"])
    grouping_mode = str(_get("grouping_mode", "rollup") or "rollup").lower()

    if not bool(_get("is_active", True)):
        return RuleMatchResult(False, "rule_inactive", rule_id, rule_name, tier)

    # 1. Sector / profile match
    allowed_pids = [str(p).strip().lower() for p in (_get("profile_ids") or []) if str(p).strip()]
    clean_pid = (profile_id or "").strip().lower()
    if allowed_pids and "*" not in allowed_pids and "all" not in allowed_pids:
        if clean_pid not in allowed_pids:
            return RuleMatchResult(False, "sector_mismatch", rule_id, rule_name, tier)

    # 2. Source type match (bdc / ao)
    src = str(tender_data.get("source_type") or "bdc").strip().lower()
    allowed_sources = [str(s).strip().lower() for s in (_get("source_types") or ["bdc", "ao"]) if str(s).strip()]
    if allowed_sources and src not in allowed_sources:
        return RuleMatchResult(False, "source_type_mismatch", rule_id, rule_name, tier)

    # 3. Threshold check (separate BDC vs AO score floor)
    min_score = float(_get("min_score_ao", 65.0) if src == "ao" else _get("min_score_bdc", 75.0))
    if float(score) < min_score:
        return RuleMatchResult(False, "score_below_threshold", rule_id, rule_name, tier)

    # 4. Deadline guard (ignore already expired or unactionable notices)
    min_hours = int(_get("min_hours_to_deadline", 24) or 0)
    dl = _coerce_datetime(tender_data.get("deadline_at"))
    if dl is not None:
        remaining_hours = (dl - now).total_seconds() / 3600.0
        if remaining_hours <= 0 or (min_hours > 0 and remaining_hours < min_hours):
            return RuleMatchResult(False, "deadline_too_close", rule_id, rule_name, tier)

    # 5. Geographic filter
    regions = [_norm_text(str(r)) for r in (_get("regions") or []) if str(r).strip()]
    if regions:
        loc_blob = _norm_text(
            f"{tender_data.get('execution_location', '')} {tender_data.get('region', '')} {tender_data.get('city', '')}"
        )
        if not any(r in loc_blob for r in regions):
            return RuleMatchResult(False, "region_mismatch", rule_id, rule_name, tier)

    # 6. Estimation MAD filter (when estimation is known)
    est_raw = tender_data.get("estimation_mad")
    if est_raw is not None:
        try:
            est_val = float(est_raw)
            min_est = _get("min_estimation_mad")
            max_est = _get("max_estimation_mad")
            if min_est is not None and est_val < float(min_est):
                return RuleMatchResult(False, "estimation_below_min", rule_id, rule_name, tier)
            if max_est is not None and est_val > float(max_est):
                return RuleMatchResult(False, "estimation_above_max", rule_id, rule_name, tier)
        except (TypeError, ValueError):
            pass

    # 7. Keyword exclude / include overrides
    text_blob = _norm_text(
        f"{tender_data.get('title', '')} {tender_data.get('buyer_name', '')} "
        f"{tender_data.get('reference', '')} {tender_data.get('line_items_text', '')}"
    )
    excludes = [_norm_text(str(k)) for k in (_get("exclude_keywords") or []) if str(k).strip()]
    if excludes and any(kw in text_blob for kw in excludes):
        return RuleMatchResult(False, "excluded_keyword", rule_id, rule_name, tier)

    includes = [_norm_text(str(k)) for k in (_get("include_keywords") or []) if str(k).strip()]
    if includes and not any(kw in text_blob for kw in includes):
        return RuleMatchResult(False, "missing_include_keyword", rule_id, rule_name, tier)

    # Priority routing: P1 for Core high-fit (>=85 or AO) or explicit instant rules; P2 for rollup/digest
    if grouping_mode == "instant" or (tier == "core" and (float(score) >= 85.0 or src == "ao")):
        priority = "P1"
    else:
        priority = "P2"

    return RuleMatchResult(
        matched=True,
        reason="matched",
        rule_id=rule_id,
        rule_name=rule_name,
        tier=tier,
        priority=priority,
        channels=channels,
        grouping_mode=grouping_mode,
    )


def match_user_rules_for_tender(
    rules: Sequence[NotificationRule | Dict[str, Any]],
    tender_data: Dict[str, Any],
    *,
    score: float,
    profile_id: str,
    now_utc: Optional[datetime] = None,
) -> Optional[RuleMatchResult]:
    """Returns the highest-priority matching rule for a tender, or None."""
    best: Optional[RuleMatchResult] = None
    rank = {"P0": 0, "P1": 1, "P2": 2}
    for rule in rules:
        res = evaluate_rule_against_tender(
            rule,
            tender_data,
            score=score,
            profile_id=profile_id,
            now_utc=now_utc,
        )
        if not res.matched:
            continue
        if best is None or rank.get(res.priority, 9) < rank.get(best.priority, 9):
            best = res
    return best


async def ensure_user_notification_defaults(
    session: AsyncSession,
    *,
    user_email: str,
    default_profile: str = "special_ai_hybrid",
    allowed_profiles: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Idempotently ensures a user has a NotificationPreference row and at least one
    sensible default NotificationRule matching their RBAC sector scope.
    """
    from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid

    clean_email = (user_email or "").strip().lower()
    if not clean_email:
        return {"created_pref": False, "created_rules": 0}

    tid = get_current_tenant_id()
    pref = (
        await session.execute(
            select(NotificationPreference).where(
                NotificationPreference.tenant_id == tid,
                NotificationPreference.user_email == clean_email,
            )
        )
    ).scalar_one_or_none()
    created_pref = False
    if pref is None:
        pref = NotificationPreference(
            id=uuid.uuid4(),
            tenant_id=tid,
            user_email=clean_email,
            timezone="Africa/Casablanca",
            quiet_hours_enabled=True,
            quiet_start="20:00",
            quiet_end="07:30",
            p0_bypass_quiet_hours=True,
            digest_enabled=True,
            digest_hour=8,
            email_instant_enabled=True,
            pwa_push_enabled=True,
        )
        session.add(pref)
        created_pref = True

    existing_rules = list(
        (
            await session.execute(
                select(NotificationRule).where(
                    NotificationRule.tenant_id == tid,
                    NotificationRule.user_email == clean_email,
                )
            )
        ).scalars().all()
    )

    created_rules = 0
    updated_rules = False
    scope = [p for p in (allowed_profiles or ["*"]) if p]
    primary_sector = (default_profile or (scope[0] if scope and scope[0] != "*" else "special_ai_hybrid")).strip().lower()

    if not existing_rules:
        core_rule = NotificationRule(
            id=uuid.uuid4(),
            tenant_id=tid,
            user_email=clean_email,
            name="Secteur Principal — Sniper BDC & AO",
            tier="core",
            profile_ids=[primary_sector],
            source_types=["bdc", "ao"],
            min_score_bdc=Decimal("70.00"),
            min_score_ao=Decimal("65.00"),
            regions=[],
            min_hours_to_deadline=2,
            include_keywords=[],
            exclude_keywords=[],
            channels=["in_app", "pwa_push", "email_digest"],
            grouping_mode="rollup",
            is_active=True,
        )
        session.add(core_rule)
        created_rules += 1

        # Add an adjacent high-bar rule if user can access multiple sectors or '*'
        has_multi = "*" in scope or len([p for p in scope if p != primary_sector]) > 0
        if has_multi:
            adj_profiles = ["*"] if "*" in scope else [p for p in scope if p != primary_sector]
            adj_rule = NotificationRule(
                id=uuid.uuid4(),
                tenant_id=tid,
                user_email=clean_email,
                name="Secteurs Adjacents — Haute Pertinence",
                tier="adjacent",
                profile_ids=adj_profiles,
                source_types=["bdc", "ao"],
                min_score_bdc=Decimal("85.00"),
                min_score_ao=Decimal("80.00"),
                regions=[],
                min_hours_to_deadline=2,
                include_keywords=[],
                exclude_keywords=[],
                channels=["in_app", "email_digest"],
                grouping_mode="digest",
                is_active=True,
            )
            session.add(adj_rule)
            created_rules += 1
    else:
        # Keep untouched auto-seeded core/adjacent defaults aligned with >=70% PWA alerts & active sector switches
        for r in existing_rules:
            if r.name == "Secteur Principal — Sniper BDC & AO":
                cur_pids = [str(p).strip().lower() for p in (r.profile_ids or []) if str(p).strip()]
                can_access_primary = "*" in scope or primary_sector in {s.strip().lower() for s in scope}
                if can_access_primary and "*" not in cur_pids and primary_sector not in cur_pids:
                    r.profile_ids = [*cur_pids, primary_sector]
                    updated_rules = True
                if r.min_score_bdc == Decimal("75.00") and int(r.min_hours_to_deadline or 0) == 24:
                    r.min_score_bdc = Decimal("70.00")
                    r.min_hours_to_deadline = 2
                    updated_rules = True
            elif r.name == "Secteurs Adjacents — Haute Pertinence":
                if r.min_score_bdc == Decimal("90.00") and int(r.min_hours_to_deadline or 0) == 24:
                    r.min_score_bdc = Decimal("85.00")
                    r.min_score_ao = Decimal("80.00")
                    r.min_hours_to_deadline = 2
                    updated_rules = True

    if created_pref or created_rules > 0 or updated_rules:
        await session.commit()

    return {"created_pref": created_pref, "created_rules": created_rules}


async def preview_rule_matches(
    session: AsyncSession,
    *,
    rule_data: Dict[str, Any],
    allowed_profiles: Iterable[str],
    days: int = 7,
    limit: int = 20,
) -> Dict[str, Any]:
    """
    Simulates how many recent tenders (last N days) would trigger a candidate rule.
    Helps pre-sales users tune thresholds before saving to avoid alert fatigue.
    """
    from src.core.tenant_context import get_current_tenant_id

    tid = get_current_tenant_id()
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max(1, min(int(days), 30)))

    stmt = (
        select(ProfileMatch, CompanyProfile, Tender, AoDetail)
        .join(CompanyProfile, ProfileMatch.profile_id == CompanyProfile.id)
        .join(Tender, ProfileMatch.tender_id == Tender.portal_id)
        .outerjoin(AoDetail, AoDetail.tender_id == Tender.portal_id)
        .options(selectinload(Tender.buyer))
        .where(
            CompanyProfile.tenant_id == tid,
            Tender.status == "active",
            Tender.published_at >= cutoff,
        )
        .order_by(desc(ProfileMatch.overall_score), desc(Tender.published_at))
        .limit(400)
    )
    rows = (await session.execute(stmt)).all()

    allowed_set = {str(p).strip().lower() for p in allowed_profiles if str(p).strip()}
    allow_all = "*" in allowed_set

    matched_items: List[Dict[str, Any]] = []
    seen_portals: set[int] = set()
    bdc_count = 0
    ao_count = 0

    for pm, cp, tender, ao in rows:
        pid_slug = resolve_profile_slug(cp.profile_name)
        if not allow_all and pid_slug not in allowed_set:
            continue
        if int(tender.portal_id) in seen_portals:
            continue

        t_dict = {
            "portal_id": int(tender.portal_id),
            "source_type": getattr(tender, "source_type", "bdc") or "bdc",
            "reference": tender.reference,
            "title": tender.title,
            "buyer_name": tender.buyer.official_name if tender.buyer else "",
            "execution_location": tender.execution_location or "",
            "deadline_at": tender.deadline_at,
            "estimation_mad": float(ao.estimation_mad) if ao and ao.estimation_mad is not None else None,
        }
        res = evaluate_rule_against_tender(
            rule_data,
            t_dict,
            score=float(pm.overall_score),
            profile_id=pid_slug,
            now_utc=now,
        )
        if not res.matched:
            continue

        seen_portals.add(int(tender.portal_id))
        if t_dict["source_type"] == "ao":
            ao_count += 1
        else:
            bdc_count += 1

        if len(matched_items) < limit:
            matched_items.append(
                {
                    "portal_id": int(tender.portal_id),
                    "source_type": t_dict["source_type"],
                    "reference": tender.reference,
                    "title": tender.title,
                    "buyer_name": t_dict["buyer_name"],
                    "sector": pid_slug,
                    "score": round(float(pm.overall_score), 1),
                    "priority": res.priority,
                    "deadline_at": tender.deadline_at.strftime("%d/%m/%Y %H:%M") if tender.deadline_at else "—",
                }
            )

    return {
        "days": days,
        "matched_count": bdc_count + ao_count,
        "bdc_count": bdc_count,
        "ao_count": ao_count,
        "sample_items": matched_items,
    }
