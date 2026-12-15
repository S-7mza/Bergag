"""Deterministic linter and integrity checker for `src/profiles/configs/*.yaml` Radar sectors."""
from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import sys
from typing import Any, Dict, List, Mapping, Optional, Tuple

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.engine.art91_mapping import _strip_accents_lower, load_art91_mappings  # noqa: E402
from src.profiles.schema import CompanyProfileSchema  # noqa: E402

PROFILES_DIR = REPO_ROOT / "src" / "profiles" / "configs"
SIGNAL_TIERS = ("priority", "strong", "contextual")
VALID_WORK_TYPES = {"fourniture", "installation", "maintenance", "travaux", "service", "etude", "concession"}
ALLOWED_SHORT_TERMS = {"pc", "ia", "bi", "cvc", "erp", "crm", "ged", "nvr", "dvr", "chu", "vrd", "gpu", "ssd", "led", "ria", "hse", "epi"}


def _lint_single_profile_dict(
    raw: Any,
    slug: str,
    *,
    annexe4_cat: Mapping[str, Any],
    annexe4_owners: Dict[str, List[str]],
    priority_owners: Dict[str, List[str]],
    strong_owners: Dict[str, List[str]],
    label_owners: Dict[str, List[str]],
) -> Tuple[List[str], List[str]]:
    """Validates one parsed profile dict and registers its owned Radar labels, codes, and signals."""
    errors: List[str] = []
    warnings: List[str] = []

    if not isinstance(raw, dict):
        return [f"`{slug}` top-level YAML must be a mapping."], []

    try:
        prof = CompanyProfileSchema(**raw)
    except Exception as exc:
        return [f"`{slug}` schema validation failed: {exc}"], []

    r_cfg = prof.radar
    if not r_cfg.enabled:
        return errors, warnings

    lbl = (r_cfg.display_label or prof.profile_name or "").strip()
    short_lbl = (r_cfg.short_label or lbl).strip()
    if not lbl:
        errors.append(f"`{slug}` radar.enabled=true is missing display_label / profile_name.")
    if not short_lbl:
        errors.append(f"`{slug}` radar.enabled=true is missing short_label.")
    if lbl:
        label_owners[lbl.lower()].append(slug)

    for wt in r_cfg.work_types:
        if wt.strip().lower() not in VALID_WORK_TYPES:
            errors.append(f"`{slug}` invalid radar.work_types entry: `{wt}`")

    for a4_code in r_cfg.annexe4_codes:
        if a4_code not in annexe4_cat:
            errors.append(f"`{slug}` unknown annexe4_codes entry: `{a4_code}`")
        annexe4_owners[a4_code].append(slug)

    for raw_kw in r_cfg.keywords:
        kw_s = str(raw_kw)
        if kw_s != kw_s.strip():
            errors.append(f"`{slug}` radar.keywords contains unstripped whitespace: `{kw_s!r}`")
        nt = _strip_accents_lower(kw_s).strip()
        if not nt:
            errors.append(f"`{slug}` radar.keywords contains empty item.")
        elif len(nt) < 3 and nt not in ALLOWED_SHORT_TERMS:
            errors.append(f"`{slug}` radar.keywords term too short (<3 chars): `{raw_kw}`")

    own_terms: set[str] = set()
    if not r_cfg.signals and not r_cfg.keywords:
        errors.append(f"`{slug}` has neither `radar.signals` nor `radar.keywords`.")

    for tier in SIGNAL_TIERS:
        bucket = r_cfg.signals.get(tier) or []
        seen_tier: set[str] = set()
        for raw_term in bucket:
            t_s = str(raw_term)
            if t_s != t_s.strip():
                errors.append(f"`{slug}.signals.{tier}` contains unstripped whitespace: `{t_s!r}`")
            nt = _strip_accents_lower(t_s).strip()
            if not nt:
                errors.append(f"`{slug}.signals.{tier}` contains empty term.")
                continue
            if len(nt) < 3 and nt not in ALLOWED_SHORT_TERMS:
                errors.append(f"`{slug}.signals.{tier}` term too short (<3 chars): `{raw_term}`")
            elif len(nt) < 4 and nt not in ALLOWED_SHORT_TERMS:
                warnings.append(f"`{slug}.signals.{tier}` very short term (<4 chars): `{raw_term}`")
            if nt in seen_tier:
                warnings.append(f"`{slug}.signals.{tier}` duplicate normalized term: `{raw_term}`")
            seen_tier.add(nt)
            if nt in own_terms:
                warnings.append(f"`{slug}` term appears in multiple signal tiers: `{raw_term}`")
            own_terms.add(nt)
            if tier == "priority":
                priority_owners[nt].append(slug)
            elif tier == "strong":
                strong_owners[nt].append(slug)

    excl_terms = {
        _strip_accents_lower(str(x)).strip()
        for x in (
            list(r_cfg.exclude_keywords)
            + list(r_cfg.title_exclusions)
            + list(r_cfg.line_item_exclusions)
            + list(r_cfg.negative_signals)
        )
        if str(x).strip()
    }
    self_conflict = own_terms & excl_terms
    if self_conflict:
        errors.append(f"`{slug}` has terms in both signals and exclusions/negatives: {sorted(self_conflict)}")

    return errors, warnings


def _collect_cross_sector_issues(
    annexe4_owners: Dict[str, List[str]],
    label_owners: Dict[str, List[str]],
    priority_owners: Dict[str, List[str]],
    strong_owners: Dict[str, List[str]],
    *,
    focus_slug: Optional[str] = None,
) -> Tuple[List[str], List[str]]:
    """Detects cross-sector annexe4_codes / label collisions and signal overlaps."""
    errors: List[str] = []
    warnings: List[str] = []

    for code, owners in sorted(annexe4_owners.items()):
        uniq = sorted(set(owners))
        if len(uniq) > 1 and (focus_slug is None or focus_slug in uniq):
            errors.append(f"`annexe4_codes` collision for `{code}`: {uniq} (must map 1-way to at most one sector)")

    for lbl, owners in sorted(label_owners.items()):
        uniq = sorted(set(owners))
        if len(uniq) > 1 and (focus_slug is None or focus_slug in uniq):
            errors.append(f"Duplicate Radar display_label `{lbl}` across {uniq}")

    for tier_name, owner_map in (("priority", priority_owners), ("strong", strong_owners)):
        for term, owners in sorted(owner_map.items()):
            uniq = sorted(set(owners))
            if len(uniq) > 1 and (focus_slug is None or focus_slug in uniq):
                warnings.append(f"Cross-sector {tier_name} overlap `{term}` -> {uniq}")

    return errors, warnings


def lint_sector_profile_dict(
    raw: Any,
    slug: str,
    *,
    annexe4_cat: Optional[Mapping[str, Any]] = None,
    other_profiles_dir: Optional[Path] = PROFILES_DIR,
) -> Tuple[List[str], List[str]]:
    """Validates one edited profile dict against single-sector rules and sibling Radar collisions."""
    cat = annexe4_cat if annexe4_cat is not None else (load_art91_mappings().get("annexe4_catalog") or {})
    annexe4_owners: Dict[str, List[str]] = defaultdict(list)
    priority_owners: Dict[str, List[str]] = defaultdict(list)
    strong_owners: Dict[str, List[str]] = defaultdict(list)
    label_owners: Dict[str, List[str]] = defaultdict(list)

    errors, warnings = _lint_single_profile_dict(
        raw,
        slug,
        annexe4_cat=cat,
        annexe4_owners=annexe4_owners,
        priority_owners=priority_owners,
        strong_owners=strong_owners,
        label_owners=label_owners,
    )

    if other_profiles_dir is not None and other_profiles_dir.exists():
        for path in sorted(other_profiles_dir.glob("*.yaml")):
            other_slug = path.stem
            if other_slug == slug:
                continue
            try:
                other_raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            _lint_single_profile_dict(
                other_raw,
                other_slug,
                annexe4_cat=cat,
                annexe4_owners=annexe4_owners,
                priority_owners=priority_owners,
                strong_owners=strong_owners,
                label_owners=label_owners,
            )

    c_errs, c_warns = _collect_cross_sector_issues(
        annexe4_owners,
        label_owners,
        priority_owners,
        strong_owners,
        focus_slug=slug,
    )
    errors.extend(c_errs)
    warnings.extend(c_warns)
    return errors, warnings


def lint_sector_configs(profiles_dir: Path = PROFILES_DIR) -> Tuple[List[str], List[str]]:
    """Returns `(errors, warnings)` across all sector YAML configs."""
    errors: List[str] = []
    warnings: List[str] = []

    if not profiles_dir.exists():
        return [f"Missing profiles dir: {profiles_dir}"], []

    yaml_files = sorted(profiles_dir.glob("*.yaml"))
    if not yaml_files:
        return [f"No YAML files found in {profiles_dir}"], []

    annexe4_cat = load_art91_mappings().get("annexe4_catalog") or {}
    annexe4_owners: Dict[str, List[str]] = defaultdict(list)
    priority_owners: Dict[str, List[str]] = defaultdict(list)
    strong_owners: Dict[str, List[str]] = defaultdict(list)
    label_owners: Dict[str, List[str]] = defaultdict(list)

    for path in yaml_files:
        slug = path.stem
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"`{slug}` YAML parse error: {exc}")
            continue
        p_errs, p_warns = _lint_single_profile_dict(
            raw,
            slug,
            annexe4_cat=annexe4_cat,
            annexe4_owners=annexe4_owners,
            priority_owners=priority_owners,
            strong_owners=strong_owners,
            label_owners=label_owners,
        )
        errors.extend(p_errs)
        warnings.extend(p_warns)

    c_errs, c_warns = _collect_cross_sector_issues(
        annexe4_owners,
        label_owners,
        priority_owners,
        strong_owners,
    )
    errors.extend(c_errs)
    warnings.extend(c_warns)
    return errors, warnings


def main() -> int:
    parser = argparse.ArgumentParser(description="Lint src/profiles/configs/*.yaml Radar sector definitions")
    parser.add_argument("--dir", type=Path, default=PROFILES_DIR, help="Directory of profile YAMLs")
    parser.add_argument("--strict-warnings", action="store_true", help="Treat warnings as non-zero exit")
    args = parser.parse_args()

    errors, warnings = lint_sector_configs(args.dir)
    print(f"LINT {args.dir}: {len(errors)} error(s), {len(warnings)} warning(s)")
    for w in warnings[:25]:
        print(f"  WARN: {w}")
    if len(warnings) > 25:
        print(f"  ... ({len(warnings) - 25} more warning(s))")
    for e in errors:
        print(f"  ERROR: {e}")

    if errors or (args.strict_warnings and warnings):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
