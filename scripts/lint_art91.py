"""Deterministic linter and integrity checker for `src/profiles/art91_mappings.yaml`."""
from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import sys
from typing import Any, Dict, List, Tuple

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.engine.art91_mapping import (  # noqa: E402
    DEFAULT_MAPPINGS_PATH,
    STATUTORY_MACRO_CATEGORIES,
    _strip_accents_lower,
)

VALID_MACRO_CATEGORIES = set(STATUTORY_MACRO_CATEGORIES) | {"Hors_Champ"}
SIGNAL_TIERS = ("priority", "high_weight", "strong", "contextual")


def lint_art91_yaml(yaml_path: Path = DEFAULT_MAPPINGS_PATH) -> Tuple[List[str], List[str]]:
    """Returns `(errors, warnings)` for an Art. 91 Annexe 4 YAML file."""
    if not yaml_path.exists():
        return [f"Missing YAML file: {yaml_path}"], []

    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    return lint_art91_dict(raw, require_exact_strings=True)


def lint_art91_dict(
    raw: Any,
    *,
    require_exact_strings: bool = True,
) -> Tuple[List[str], List[str]]:
    """Validates an in-memory `art91_mappings.yaml` dictionary."""
    errors: List[str] = []
    warnings: List[str] = []

    if not isinstance(raw, dict):
        return ["Top-level YAML document must be a mapping."], []

    cat = raw.get("annexe4_catalog")
    ln = raw.get("legal_natures")
    if not isinstance(cat, dict) or not cat:
        errors.append("`annexe4_catalog` must be a non-empty mapping.")
        return errors, warnings
    if not isinstance(ln, dict):
        errors.append("`legal_natures` must be a mapping.")
        ln = {}

    exact_owners: Dict[str, List[str]] = defaultdict(list)
    priority_owners: Dict[str, List[str]] = defaultdict(list)
    strong_owners: Dict[str, List[str]] = defaultdict(list)
    ctx_owners: Dict[str, List[str]] = defaultdict(list)

    for code, entry in cat.items():
        if not (code.startswith("annexe4_") or code.startswith("hors_champ_")):
            errors.append(f"Invalid catalog key prefix: `{code}`")
        if not isinstance(entry, dict):
            errors.append(f"`{code}` entry must be a mapping.")
            continue

        macro = str(entry.get("macro_category") or "").strip()
        if macro not in VALID_MACRO_CATEGORIES:
            errors.append(f"`{code}` has invalid macro_category `{macro}`.")
        if not str(entry.get("label") or "").strip():
            errors.append(f"`{code}` is missing a non-empty `label`.")

        exact_list = entry.get("annexe4_exact_strings") or []
        if require_exact_strings and macro != "Hors_Champ" and not exact_list:
            errors.append(f"`{code}` is missing `annexe4_exact_strings`.")
        for s in exact_list:
            ns = _strip_accents_lower(str(s))
            if not ns:
                errors.append(f"`{code}` has empty item in `annexe4_exact_strings`.")
                continue
            exact_owners[ns].append(code)

        signals = entry.get("line_item_signals") or {}
        if not isinstance(signals, dict):
            errors.append(f"`{code}.line_item_signals` must be a mapping.")
            continue

        own_terms: set[str] = set()
        for tier in SIGNAL_TIERS:
            bucket = signals.get(tier) or []
            seen_tier: set[str] = set()
            for raw_term in bucket:
                nt = _strip_accents_lower(str(raw_term))
                if not nt:
                    errors.append(f"`{code}.{tier}` contains empty term.")
                    continue
                if len(nt) < 3:
                    errors.append(f"`{code}.{tier}` term too short (<3 chars): `{raw_term}`")
                elif len(nt) < 4:
                    warnings.append(f"`{code}.{tier}` very short term (<4 chars): `{raw_term}`")
                if nt in seen_tier:
                    warnings.append(f"`{code}.{tier}` duplicate normalized term: `{raw_term}`")
                seen_tier.add(nt)
                own_terms.add(nt)
                if tier in ("priority", "high_weight"):
                    priority_owners[nt].append(code)
                elif tier == "strong":
                    strong_owners[nt].append(code)
                else:
                    ctx_owners[nt].append(code)

        excl_terms = {
            _strip_accents_lower(str(x))
            for field in ("line_item_exclusions", "title_exclusions", "negative_signals")
            for x in (entry.get(field) or [])
            if str(x).strip()
        }
        self_conflict = own_terms & excl_terms
        if self_conflict:
            errors.append(f"`{code}` has terms in both signals and exclusions/negatives: {sorted(self_conflict)}")

    # Check exact_strings collisions
    for term, owners in sorted(exact_owners.items()):
        uniq = sorted(set(owners))
        if len(uniq) > 1:
            errors.append(f"`annexe4_exact_strings` collision for `{term}`: {uniq}")

    # Check legal_natures validity & conflicts with annexe4_exact_strings
    for nat_str, target_code in ln.items():
        if target_code not in cat:
            errors.append(f"`legal_natures['{nat_str}']` points to unknown catalog key `{target_code}`.")
            continue
        t_macro = str(cat[target_code].get("macro_category") or "")
        if t_macro not in STATUTORY_MACRO_CATEGORIES:
            errors.append(f"`legal_natures['{nat_str}']` points to non-statutory macro `{t_macro}`.")
        norm_nat = _strip_accents_lower(nat_str)
        if norm_nat in exact_owners:
            ex_targets = sorted(set(exact_owners[norm_nat]))
            if target_code not in ex_targets:
                errors.append(
                    f"Conflict `{nat_str}`: `legal_natures` -> `{target_code}` vs `annexe4_exact_strings` -> {ex_targets}"
                )

    # Warn on priority / strong cross-category duplicates
    for tier_name, owner_map in (("priority", priority_owners), ("strong", strong_owners)):
        for term, owners in sorted(owner_map.items()):
            uniq = sorted(set(owners))
            if len(uniq) > 1:
                warnings.append(f"Cross-category {tier_name} overlap `{term}` -> {uniq}")

    return errors, warnings


def main() -> int:
    parser = argparse.ArgumentParser(description="Lint src/profiles/art91_mappings.yaml")
    parser.add_argument("--path", type=Path, default=DEFAULT_MAPPINGS_PATH, help="YAML path to lint")
    parser.add_argument("--strict-warnings", action="store_true", help="Treat warnings as non-zero exit")
    args = parser.parse_args()

    errors, warnings = lint_art91_yaml(args.path)
    print(f"LINT {args.path}: {len(errors)} error(s), {len(warnings)} warning(s)")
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
