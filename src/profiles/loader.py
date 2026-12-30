from pathlib import Path
from typing import Optional, Dict, Any, Tuple
import yaml
from src.profiles.schema import CompanyProfileSchema

PROFILES_DIR = Path(__file__).parent / "configs"
_DEFAULT_PROFILES_DIR = PROFILES_DIR
TENANT_PROFILES_ROOT = Path("data/tenants")

_PROFILE_MTIME_CACHE: Dict[Path, Tuple[float, CompanyProfileSchema]] = {}
_ALL_PROFILES_CACHE: Dict[str, Tuple[Tuple[Tuple[str, float], ...], list[CompanyProfileSchema]]] = {}


def invalidate_profile_loader_cache() -> None:
    """Clears in-memory YAML profile caches after profile mutations."""
    _PROFILE_MTIME_CACHE.clear()
    _ALL_PROFILES_CACHE.clear()


def _resolve_active_tenant_id_str(tenant_id: Optional[object] = None) -> str:
    from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid
    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
    return str(tid)


def _tenant_profiles_dir(tenant_id: Optional[object] = None) -> Optional[Path]:
    from src.models.tenant import DEFAULT_TENANT_ID
    tid_str = _resolve_active_tenant_id_str(tenant_id)
    # Respect monkeypatched PROFILES_DIR in isolated tests unless explicit non-default tenant
    if PROFILES_DIR != _DEFAULT_PROFILES_DIR and tid_str == str(DEFAULT_TENANT_ID):
        return None
    return TENANT_PROFILES_ROOT / tid_str / "profiles"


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

DEFAULT_SECTOR_ICON_KEYS: Dict[str, str] = {
    "special_ai_hybrid": "sparkles",
    "it_hardware": "server",
    "software_data": "code",
    "cctv_security": "video",
    "btp_construction": "hard-hat",
    "electricite_fluides": "zap",
    "medical_pharma": "heart-pulse",
    "transport_vehicules": "truck",
    "nettoyage_gardiennage": "shield",
    "bureau_mobilier": "package",
    "etudes_conseil": "compass",
    "communication_event": "megaphone",
    "bascule_mondial": "scale",
    "chimie_labo_traitement_eau": "flask",
    "equipement_agriculture_irrig": "sprout",
    "froid_cuisines_equipement_hotelier": "snowflake",
    "incendie_securite_industrielle": "flame",
    "outillage_quincaillerie_atelier": "wrench",
    "restauration_alimentaire": "utensils",
    "textile_habillement_epi": "shirt",
}

DEFAULT_SECTOR_TONES: Dict[str, str] = {
    "special_ai_hybrid": "emerald",
    "software_data": "emerald",
    "it_hardware": "emerald",
    "electricite_fluides": "amber",
    "btp_construction": "amber",
    "outillage_quincaillerie_atelier": "amber",
    "incendie_securite_industrielle": "amber",
    "medical_pharma": "sky",
    "chimie_labo_traitement_eau": "sky",
    "froid_cuisines_equipement_hotelier": "sky",
    "cctv_security": "indigo",
    "etudes_conseil": "indigo",
    "bascule_mondial": "indigo",
    "communication_event": "indigo",
    "transport_vehicules": "slate",
    "nettoyage_gardiennage": "slate",
    "bureau_mobilier": "slate",
    "equipement_agriculture_irrig": "emerald",
    "restauration_alimentaire": "amber",
    "textile_habillement_epi": "slate",
}


def load_profile(profile_path: Path | str, tenant_id: Optional[object] = None) -> CompanyProfileSchema:
    path = Path(profile_path)
    if not path.is_absolute():
        raw_name = path if path.suffix else path.with_suffix(".yaml")
        tdir = _tenant_profiles_dir(tenant_id)
        tenant_cand = (tdir / raw_name) if tdir else None
        if tenant_cand is not None and tenant_cand.exists():
            path = tenant_cand
        else:
            path = PROFILES_DIR / raw_name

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


def load_all_profiles(
    include_inactive: bool = False,
    tenant_id: Optional[object] = None,
) -> list[CompanyProfileSchema]:
    tid_str = _resolve_active_tenant_id_str(tenant_id)
    base_files = sorted(PROFILES_DIR.glob("*.yaml")) if PROFILES_DIR.exists() else []
    tdir = _tenant_profiles_dir(tid_str)
    tenant_files = sorted(tdir.glob("*.yaml")) if (tdir is not None and tdir.exists()) else []

    merged_files: Dict[str, Path] = {p.name: p for p in base_files}
    for tf in tenant_files:
        merged_files[tf.name] = tf

    sig = tuple((name, merged_files[name].stat().st_mtime) for name in sorted(merged_files.keys()))
    cached_entry = _ALL_PROFILES_CACHE.get(tid_str)
    if cached_entry and cached_entry[0] == sig:
        cached_list = list(cached_entry[1])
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
        fname = f"{slug}.yaml"
        if fname in merged_files:
            profiles.append(load_profile(merged_files[fname], tenant_id=tid_str))
            seen.add(fname)

    # Any other custom profiles (alphabetical)
    for fname in sorted(merged_files.keys()):
        if fname not in seen:
            profiles.append(load_profile(merged_files[fname], tenant_id=tid_str))

    _ALL_PROFILES_CACHE[tid_str] = (sig, profiles)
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


def save_profile(
    profile_data: Dict[str, Any],
    slug: str,
    *,
    tenant_id: Optional[object] = None,
    global_template: bool = False,
) -> CompanyProfileSchema:
    """
    Saves or updates a sector profile YAML file.
    Global system templates (`src/profiles/configs/*.yaml`) are only written when `global_template=True`;
    all tenant customizations are isolated inside `data/tenants/<tenant_id>/profiles/<slug>.yaml`.
    """
    clean_slug = slug.strip().lower().replace(" ", "_")
    tdir = _tenant_profiles_dir(tenant_id)
    if global_template or tdir is None:
        PROFILES_DIR.mkdir(parents=True, exist_ok=True)
        target_path = PROFILES_DIR / f"{clean_slug}.yaml"
    else:
        tdir.mkdir(parents=True, exist_ok=True)
        target_path = tdir / f"{clean_slug}.yaml"

    validated = CompanyProfileSchema(**profile_data)
    validated.profile_id = clean_slug
    if not validated.icon:
        validated.icon = DEFAULT_SECTOR_ICONS.get(clean_slug, "🏷️")

    dump_dict = validated.model_dump(exclude={"profile_id"}, exclude_none=True)
    with open(target_path, "w", encoding="utf-8") as f:
        yaml.dump(dump_dict, f, allow_unicode=True, sort_keys=False)

    invalidate_profile_loader_cache()
    return validated


def set_profile_active(
    slug: str,
    is_active: bool,
    *,
    tenant_id: Optional[object] = None,
    global_template: bool = False,
) -> CompanyProfileSchema:
    """Toggles `is_active` in the tenant's sector YAML override (or global template if platform admin)."""
    clean_slug = slug.strip().lower().replace(" ", "_")
    prof = load_profile(clean_slug, tenant_id=tenant_id)
    data = prof.model_dump(exclude={"profile_id"})
    data["is_active"] = bool(is_active)
    return save_profile(data, clean_slug, tenant_id=tenant_id, global_template=global_template)


def delete_profile(
    slug: str,
    *,
    tenant_id: Optional[object] = None,
    global_template: bool = False,
) -> bool:
    """Deletes a custom profile YAML file inside tenant workspace (or global templates for platform admin)."""
    clean_slug = slug.strip().lower()
    deleted = False
    tdir = _tenant_profiles_dir(tenant_id)
    if tdir is not None:
        tpath = tdir / f"{clean_slug}.yaml"
        if tpath.exists():
            tpath.unlink()
            deleted = True
    from src.core.tenant_context import get_current_tenant_context

    if global_template or (tenant_id is None and get_current_tenant_context() is None):
        gpath = PROFILES_DIR / f"{clean_slug}.yaml"
        if gpath.exists():
            gpath.unlink()
            deleted = True
    if deleted:
        invalidate_profile_loader_cache()
    return deleted

