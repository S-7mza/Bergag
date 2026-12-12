from pathlib import Path
from typing import Optional, Dict, Any, Tuple
import yaml
from src.profiles.schema import CompanyProfileSchema

PROFILES_DIR = Path(__file__).parent / "configs"

_PROFILE_MTIME_CACHE: Dict[Path, Tuple[float, CompanyProfileSchema]] = {}
_ALL_PROFILES_CACHE: Optional[Tuple[Tuple[Tuple[str, float], ...], list[CompanyProfileSchema]]] = None


def invalidate_profile_loader_cache() -> None:
    """Clears in-memory YAML profile caches after profile mutations."""
    global _ALL_PROFILES_CACHE
    _PROFILE_MTIME_CACHE.clear()
    _ALL_PROFILES_CACHE = None

DEFAULT_SECTOR_ICONS: Dict[str, str] = {
    "special_ai_hybrid": "⚡",
    "it_hardware": "🖥️",
    "software_data": "💻",
    "cctv_security": "📹",
    "btp_construction": "🏗️",
    "electricite_fluides": "⚡",
    "medical_pharma": "🏥",
    "transport_vehicules": "🚚",
    "nettoyage_gardiennage": "🧹",
    "bureau_mobilier": "📑",
    "etudes_conseil": "📊",
    "communication_event": "📢",
    "bascule_mondial": "⚖️"
}

def load_profile(profile_path: Path | str) -> CompanyProfileSchema:
    path = Path(profile_path)
    if not path.is_absolute():
        path = PROFILES_DIR / path
        if not path.suffix:
            path = path.with_suffix(".yaml")

    if not path.exists():
        raise FileNotFoundError(f"Profile configuration not found: {path}")

    mtime = path.stat().st_mtime
    cached = _PROFILE_MTIME_CACHE.get(path)
    if cached and cached[0] == mtime:
        return cached[1]

    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    prof = CompanyProfileSchema(**data)
    slug = path.stem
    prof.profile_id = slug
    if not prof.icon:
        prof.icon = DEFAULT_SECTOR_ICONS.get(slug, "🏷️")
    _PROFILE_MTIME_CACHE[path] = (mtime, prof)
    return prof

def load_all_profiles(include_inactive: bool = False) -> list[CompanyProfileSchema]:
    global _ALL_PROFILES_CACHE
    yaml_files = sorted(PROFILES_DIR.glob("*.yaml")) if PROFILES_DIR.exists() else []
    sig = tuple((p.name, p.stat().st_mtime) for p in yaml_files)
    if _ALL_PROFILES_CACHE and _ALL_PROFILES_CACHE[0] == sig:
        cached_list = list(_ALL_PROFILES_CACHE[1])
        return cached_list if include_inactive else [p for p in cached_list if getattr(p, "is_active", True)]

    profiles = []
    # Preferred display order
    order = [
        "special_ai_hybrid", "software_data", "it_hardware", "cctv_security", "btp_construction",
        "electricite_fluides", "medical_pharma", "transport_vehicules",
        "nettoyage_gardiennage", "bureau_mobilier", "etudes_conseil", "communication_event"
    ]
    seen = set()
    for slug in order:
        p_path = PROFILES_DIR / f"{slug}.yaml"
        if p_path.exists():
            profiles.append(load_profile(p_path))
            seen.add(p_path.name)

    # Any other custom profiles
    for yaml_file in yaml_files:
        if yaml_file.name not in seen:
            profiles.append(load_profile(yaml_file))
    _ALL_PROFILES_CACHE = (sig, profiles)
    return list(profiles) if include_inactive else [p for p in profiles if getattr(p, "is_active", True)]

def resolve_profile_slug(name_or_slug: Optional[str]) -> str:
    """Maps a CompanyProfile display name, unique tenant_id, or slug to its canonical profile_id slug."""
    raw = (name_or_slug or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    profiles = load_all_profiles(include_inactive=True)
    tenant_counts: Dict[str, int] = {}
    for p in profiles:
        tid = (p.tenant_id or "").strip().lower()
        if tid:
            tenant_counts[tid] = tenant_counts.get(tid, 0) + 1
    for p in profiles:
        pid = (p.profile_id or "").strip().lower()
        pname = (p.profile_name or "").strip().lower()
        tid = (p.tenant_id or "").strip().lower()
        if low == pid or low == pname:
            return pid
        if tid and low == tid and tenant_counts.get(tid, 0) == 1:
            return pid
    return low


def save_profile(profile_data: Dict[str, Any], slug: str) -> CompanyProfileSchema:
    """Saves or updates a sector profile YAML file on disk"""
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    clean_slug = slug.strip().lower().replace(" ", "_")
    target_path = PROFILES_DIR / f"{clean_slug}.yaml"

    # Validate against schema
    validated = CompanyProfileSchema(**profile_data)
    validated.profile_id = clean_slug
    if not validated.icon:
        validated.icon = DEFAULT_SECTOR_ICONS.get(clean_slug, "🏷️")

    # Serialize to clean YAML
    dump_dict = validated.model_dump(exclude={"profile_id"}, exclude_none=True)
    with open(target_path, "w", encoding="utf-8") as f:
        yaml.dump(dump_dict, f, allow_unicode=True, sort_keys=False)

    invalidate_profile_loader_cache()
    return validated

def set_profile_active(slug: str, is_active: bool) -> CompanyProfileSchema:
    """Toggles `is_active` in an existing sector YAML file and persists it cleanly."""
    clean_slug = slug.strip().lower().replace(" ", "_")
    prof = load_profile(clean_slug)
    data = prof.model_dump(exclude={"profile_id"})
    data["is_active"] = bool(is_active)
    return save_profile(data, clean_slug)


def delete_profile(slug: str) -> bool:
    """Deletes a custom profile configuration file"""
    clean_slug = slug.strip().lower()
    target_path = PROFILES_DIR / f"{clean_slug}.yaml"
    if target_path.exists():
        target_path.unlink()
        invalidate_profile_loader_cache()
        return True
    return False

