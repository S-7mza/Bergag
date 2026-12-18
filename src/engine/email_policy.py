"""Shared company & personal email notification policy schema, inheritance, schedule, and filtering."""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_MOROCCO_TZ = "Africa/Casablanca"


def _norm_txt(text: Optional[str]) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower().strip()


def _clean_str_list(items: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for raw in items or []:
        val = str(raw or "").strip()
        if not val:
            continue
        key = val.lower()
        if key not in seen:
            seen.add(key)
            out.append(val)
    return out


def _clean_email_list(items: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for raw in items or []:
        val = str(raw or "").strip().lower()
        if not val:
            continue
        if not _EMAIL_RE.match(val):
            raise ValueError(f"Adresse e-mail invalide : {val}")
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _validate_days(days: Optional[List[int]]) -> List[int]:
    if not days:
        return [0, 1, 2, 3, 4]
    cleaned = sorted({int(d) for d in days if 0 <= int(d) <= 6})
    return cleaned or [0, 1, 2, 3, 4]


class CompanyEmailPolicy(BaseModel):
    """Workspace-level email notification policy controlled by a company admin."""

    enabled: bool = True
    override_mode: Literal["allow_user_override", "enforce_company_policy"] = "allow_user_override"

    recipient_mode: Literal["admins_only", "all_active_members", "selected_members", "shared_inbox"] = "admins_only"
    selected_member_emails: List[str] = Field(default_factory=list)
    shared_inbox_email: Optional[str] = None
    cc_emails: List[str] = Field(default_factory=list)

    timezone: str = _MOROCCO_TZ
    digest_enabled: bool = True
    digest_frequency: Literal["daily", "twice_daily", "weekly", "off"] = "daily"
    digest_hour: int = Field(default=8, ge=0, le=23)
    digest_minute: int = Field(default=30, ge=0, le=59)
    secondary_digest_hour: int = Field(default=16, ge=0, le=23)
    digest_days: List[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])

    instant_alerts_enabled: bool = True
    instant_min_score: float = Field(default=85.0, ge=0.0, le=100.0)
    quiet_hours_enabled: bool = True
    quiet_start: str = "20:00"
    quiet_end: str = "07:30"
    p0_bypass_quiet_hours: bool = True

    profile_ids: List[str] = Field(default_factory=list)
    source_types: List[Literal["bdc", "ao"]] = Field(default_factory=lambda: ["bdc", "ao"])
    min_score_bdc: float = Field(default=70.0, ge=0.0, le=100.0)
    min_score_ao: float = Field(default=65.0, ge=0.0, le=100.0)
    regions: List[str] = Field(default_factory=list)
    min_estimation_mad: Optional[float] = Field(default=None, ge=0.0)
    max_estimation_mad: Optional[float] = Field(default=None, ge=0.0)
    min_hours_to_deadline: int = Field(default=24, ge=0, le=720)
    include_keywords: List[str] = Field(default_factory=list)
    exclude_keywords: List[str] = Field(default_factory=list)
    include_new_offers: bool = True
    include_deadline_extensions: bool = True
    max_offers_per_email: int = Field(default=15, ge=1, le=50)
    send_empty_digest: bool = False

    @field_validator("selected_member_emails", "cc_emails", mode="before")
    @classmethod
    def _val_emails(cls, v: Any) -> List[str]:
        return _clean_email_list(v if isinstance(v, list) else [])

    @field_validator("shared_inbox_email", mode="before")
    @classmethod
    def _val_shared_inbox(cls, v: Any) -> Optional[str]:
        val = str(v or "").strip().lower()
        if not val:
            return None
        if not _EMAIL_RE.match(val):
            raise ValueError(f"Adresse e-mail boîte partagée invalide : {val}")
        return val

    @field_validator("digest_days", mode="before")
    @classmethod
    def _val_days(cls, v: Any) -> List[int]:
        return _validate_days(v if isinstance(v, list) else None)

    @field_validator("source_types", mode="before")
    @classmethod
    def _val_sources(cls, v: Any) -> List[str]:
        allowed = [s for s in (v or ["bdc", "ao"]) if s in ("bdc", "ao")]
        return list(dict.fromkeys(allowed)) or ["bdc", "ao"]

    @field_validator("profile_ids", "regions", "include_keywords", "exclude_keywords", mode="before")
    @classmethod
    def _val_str_lists(cls, v: Any) -> List[str]:
        return _clean_str_list(v if isinstance(v, list) else [])

    @field_validator("quiet_start", "quiet_end")
    @classmethod
    def _val_hhmm(cls, v: str) -> str:
        val = str(v or "").strip()
        if not _TIME_RE.match(val):
            raise ValueError(f"Format heure invalide (HH:MM attendu) : {val}")
        return val

    @field_validator("timezone")
    @classmethod
    def _val_tz(cls, v: str) -> str:
        val = str(v or _MOROCCO_TZ).strip() or _MOROCCO_TZ
        ZoneInfo(val)
        return val


class UserEmailOverride(BaseModel):
    """Per-user email schedule and filter preferences layered onto CompanyEmailPolicy."""

    inherit_company_policy: bool = True
    target_email: Optional[str] = None

    digest_enabled: bool = True
    digest_frequency: Literal["daily", "twice_daily", "weekly", "off"] = "daily"
    digest_hour: int = Field(default=8, ge=0, le=23)
    digest_minute: int = Field(default=30, ge=0, le=59)
    secondary_digest_hour: int = Field(default=16, ge=0, le=23)
    digest_days: List[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])

    email_instant_enabled: bool = True
    quiet_hours_enabled: bool = True
    quiet_start: str = "20:00"
    quiet_end: str = "07:30"
    p0_bypass_quiet_hours: bool = True

    profile_ids: List[str] = Field(default_factory=list)
    source_types: List[Literal["bdc", "ao"]] = Field(default_factory=lambda: ["bdc", "ao"])
    min_score_bdc: float = Field(default=70.0, ge=0.0, le=100.0)
    min_score_ao: float = Field(default=65.0, ge=0.0, le=100.0)
    regions: List[str] = Field(default_factory=list)
    min_estimation_mad: Optional[float] = Field(default=None, ge=0.0)
    max_estimation_mad: Optional[float] = Field(default=None, ge=0.0)
    min_hours_to_deadline: int = Field(default=24, ge=0, le=720)
    include_keywords: List[str] = Field(default_factory=list)
    exclude_keywords: List[str] = Field(default_factory=list)
    max_offers_per_email: int = Field(default=15, ge=1, le=50)

    @field_validator("target_email", mode="before")
    @classmethod
    def _val_target(cls, v: Any) -> Optional[str]:
        val = str(v or "").strip().lower()
        if not val:
            return None
        if not _EMAIL_RE.match(val):
            raise ValueError(f"Adresse e-mail personnelle invalide : {val}")
        return val

    @field_validator("digest_days", mode="before")
    @classmethod
    def _val_u_days(cls, v: Any) -> List[int]:
        return _validate_days(v if isinstance(v, list) else None)

    @field_validator("source_types", mode="before")
    @classmethod
    def _val_u_sources(cls, v: Any) -> List[str]:
        allowed = [s for s in (v or ["bdc", "ao"]) if s in ("bdc", "ao")]
        return list(dict.fromkeys(allowed)) or ["bdc", "ao"]

    @field_validator("profile_ids", "regions", "include_keywords", "exclude_keywords", mode="before")
    @classmethod
    def _val_u_lists(cls, v: Any) -> List[str]:
        return _clean_str_list(v if isinstance(v, list) else [])

    @field_validator("quiet_start", "quiet_end")
    @classmethod
    def _val_u_hhmm(cls, v: str) -> str:
        val = str(v or "").strip()
        if not _TIME_RE.match(val):
            raise ValueError(f"Format heure invalide (HH:MM attendu) : {val}")
        return val


def load_company_email_policy(tenant_settings: Optional[Mapping[str, Any]]) -> CompanyEmailPolicy:
    raw = (tenant_settings or {}).get("email_policy")
    if isinstance(raw, Mapping):
        try:
            return CompanyEmailPolicy.model_validate(dict(raw))
        except Exception:
            pass
    return CompanyEmailPolicy()


def load_user_email_override(
    tenant_settings: Optional[Mapping[str, Any]],
    account_email: str,
    pref: Optional[Any] = None,
) -> UserEmailOverride:
    clean = (account_email or "").strip().lower()
    raw_map = (tenant_settings or {}).get("email_user_overrides") or {}
    raw_user = raw_map.get(clean) if isinstance(raw_map, Mapping) else None
    data: Dict[str, Any] = dict(raw_user) if isinstance(raw_user, Mapping) else {}

    notif_map = (tenant_settings or {}).get("notification_emails") or {}
    if not data.get("target_email") and isinstance(notif_map, Mapping) and notif_map.get(clean):
        data["target_email"] = str(notif_map[clean]).strip().lower()

    if pref is not None:
        if "digest_enabled" not in data and getattr(pref, "digest_enabled", None) is not None:
            data["digest_enabled"] = bool(pref.digest_enabled)
        if "digest_hour" not in data and getattr(pref, "digest_hour", None) is not None:
            data["digest_hour"] = int(pref.digest_hour)
        if "email_instant_enabled" not in data and getattr(pref, "email_instant_enabled", None) is not None:
            data["email_instant_enabled"] = bool(pref.email_instant_enabled)
        if "quiet_hours_enabled" not in data and getattr(pref, "quiet_hours_enabled", None) is not None:
            data["quiet_hours_enabled"] = bool(pref.quiet_hours_enabled)
        if "quiet_start" not in data and getattr(pref, "quiet_start", None):
            data["quiet_start"] = str(pref.quiet_start)
        if "quiet_end" not in data and getattr(pref, "quiet_end", None):
            data["quiet_end"] = str(pref.quiet_end)
        if "p0_bypass_quiet_hours" not in data and getattr(pref, "p0_bypass_quiet_hours", None) is not None:
            data["p0_bypass_quiet_hours"] = bool(pref.p0_bypass_quiet_hours)

    try:
        return UserEmailOverride.model_validate(data)
    except Exception:
        return UserEmailOverride()


def resolve_effective_email_config(
    policy: CompanyEmailPolicy,
    user_override: Optional[UserEmailOverride] = None,
    *,
    fallback_profiles: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Resolves effective timing and matching parameters combining company policy + user overrides."""
    using_override = bool(
        user_override is not None
        and policy.override_mode == "allow_user_override"
        and not user_override.inherit_company_policy
    )
    src = user_override if using_override else policy

    resolved_profiles = list(src.profile_ids) or list(policy.profile_ids) or list(fallback_profiles or [])
    freq = getattr(src, "digest_frequency", policy.digest_frequency)
    digest_active = bool(policy.enabled and src.digest_enabled and freq != "off")
    if not using_override and not policy.digest_enabled:
        digest_active = False

    instant_enabled = bool(
        policy.enabled
        and (
            user_override.email_instant_enabled
            if (using_override and user_override is not None)
            else policy.instant_alerts_enabled
        )
    )

    return {
        "source_scope": "personal_override" if using_override else "company_policy",
        "enabled": bool(policy.enabled),
        "digest_enabled": digest_active,
        "digest_frequency": freq,
        "digest_hour": int(src.digest_hour),
        "digest_minute": int(src.digest_minute),
        "secondary_digest_hour": int(src.secondary_digest_hour),
        "digest_days": list(src.digest_days),
        "timezone": policy.timezone,
        "instant_alerts_enabled": instant_enabled,
        "instant_min_score": float(policy.instant_min_score),
        "quiet_hours_enabled": bool(src.quiet_hours_enabled),
        "quiet_start": str(src.quiet_start),
        "quiet_end": str(src.quiet_end),
        "p0_bypass_quiet_hours": bool(src.p0_bypass_quiet_hours),
        "profile_ids": resolved_profiles,
        "source_types": list(src.source_types),
        "min_score_bdc": float(src.min_score_bdc),
        "min_score_ao": float(src.min_score_ao),
        "regions": list(src.regions),
        "min_estimation_mad": src.min_estimation_mad,
        "max_estimation_mad": src.max_estimation_mad,
        "min_hours_to_deadline": int(src.min_hours_to_deadline),
        "include_keywords": list(src.include_keywords),
        "exclude_keywords": list(src.exclude_keywords),
        "include_new_offers": bool(policy.include_new_offers),
        "include_deadline_extensions": bool(policy.include_deadline_extensions),
        "max_offers_per_email": int(src.max_offers_per_email),
        "send_empty_digest": bool(policy.send_empty_digest),
    }


def _hhmm_to_minutes(hhmm: str) -> int:
    h, m = hhmm.split(":", 1)
    return int(h) * 60 + int(m)


def is_hhmm_in_quiet_window(now_local: datetime, quiet_start: str, quiet_end: str) -> bool:
    now_m = now_local.hour * 60 + now_local.minute
    start_m = _hhmm_to_minutes(quiet_start)
    end_m = _hhmm_to_minutes(quiet_end)
    if start_m <= end_m:
        return start_m <= now_m < end_m
    return now_m >= start_m or now_m < end_m


def is_digest_slot_due(
    effective_cfg: Mapping[str, Any],
    now_local: datetime,
    already_sent_slots: Optional[Mapping[str, str]] = None,
    recipient_key: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """
    Returns (True, slot_key) when the current local time falls in the user/company digest window
    for an enabled weekday and has not yet sent for that slot today.
    """
    if not effective_cfg.get("enabled", True) or not effective_cfg.get("digest_enabled", True):
        return False, None
    freq = str(effective_cfg.get("digest_frequency") or "daily")
    if freq == "off":
        return False, None

    days = [int(d) for d in (effective_cfg.get("digest_days") or [0, 1, 2, 3, 4])]
    if freq == "weekly":
        days = days[:1] or [0]
    if now_local.weekday() not in days:
        return False, None

    if effective_cfg.get("quiet_hours_enabled"):
        if is_hhmm_in_quiet_window(
            now_local,
            str(effective_cfg.get("quiet_start") or "20:00"),
            str(effective_cfg.get("quiet_end") or "07:30"),
        ):
            return False, None

    target_hours: List[Tuple[int, int]] = [
        (int(effective_cfg.get("digest_hour", 8)), int(effective_cfg.get("digest_minute", 30)))
    ]
    if freq == "twice_daily":
        sec_h = int(effective_cfg.get("secondary_digest_hour", 16))
        if sec_h != target_hours[0][0]:
            target_hours.append((sec_h, int(effective_cfg.get("digest_minute", 30))))

    now_mins = now_local.hour * 60 + now_local.minute
    today_str = now_local.strftime("%Y-%m-%d")
    sent_map = already_sent_slots or {}

    for th, tm in sorted(target_hours):
        target_mins = th * 60 + tm
        # 2-hour delivery grace window from scheduled HH:MM so minor worker restarts never drop a digest
        if target_mins <= now_mins <= target_mins + 119:
            slot_key = f"{today_str}:{th:02d}"
            if recipient_key and sent_map.get(recipient_key) == slot_key:
                continue
            return True, slot_key
    return False, None


def tender_matches_effective_policy(
    tender_dict: Mapping[str, Any],
    *,
    source_type: str,
    best_score: float,
    deadline_dt: Optional[datetime],
    effective_cfg: Mapping[str, Any],
    now_utc: Optional[datetime] = None,
) -> bool:
    """Applies unified email policy filtering (source types, BDC/AO score thresholds, regions, budget, deadline, keywords)."""
    src_norm = (source_type or "bdc").strip().lower()
    allowed_sources = [str(s).lower() for s in (effective_cfg.get("source_types") or ["bdc", "ao"])]
    if src_norm not in allowed_sources:
        return False

    min_score = float(
        effective_cfg.get("min_score_ao", 65.0)
        if src_norm == "ao"
        else effective_cfg.get("min_score_bdc", 70.0)
    )
    if float(best_score or 0.0) < min_score:
        return False

    ref_now = now_utc or datetime.now(timezone.utc)
    min_hrs = int(effective_cfg.get("min_hours_to_deadline") or 0)
    if deadline_dt is not None and min_hrs > 0:
        dl_utc = deadline_dt if deadline_dt.tzinfo else deadline_dt.replace(tzinfo=timezone.utc)
        hours_left = (dl_utc - ref_now).total_seconds() / 3600.0
        if hours_left < min_hrs:
            return False

    regions = [_norm_txt(r) for r in (effective_cfg.get("regions") or []) if _norm_txt(r)]
    if regions:
        loc_blob = _norm_txt(
            f"{tender_dict.get('normalized_region') or ''} {tender_dict.get('execution_location') or ''}"
        )
        if not any(reg in loc_blob for reg in regions):
            return False

    est_mad = tender_dict.get("estimation_mad")
    if est_mad is not None:
        est_f = float(est_mad)
        min_est = effective_cfg.get("min_estimation_mad")
        max_est = effective_cfg.get("max_estimation_mad")
        if min_est is not None and est_f < float(min_est):
            return False
        if max_est is not None and float(max_est) > 0 and est_f > float(max_est):
            return False

    inc_kws = [_norm_txt(k) for k in (effective_cfg.get("include_keywords") or []) if _norm_txt(k)]
    exc_kws = [_norm_txt(k) for k in (effective_cfg.get("exclude_keywords") or []) if _norm_txt(k)]
    if inc_kws or exc_kws:
        line_txt = " ".join(
            f"{li.get('designation') or ''} {li.get('technical_specs') or ''}"
            for li in (tender_dict.get("line_items") or [])
            if isinstance(li, Mapping)
        )
        haystack = _norm_txt(
            f"{tender_dict.get('title') or ''} {tender_dict.get('buyer_name') or ''} "
            f"{tender_dict.get('main_category') or ''} {line_txt}"
        )
        if inc_kws and not any(kw in haystack for kw in inc_kws):
            return False
        if exc_kws and any(kw in haystack for kw in exc_kws):
            return False

    return True
