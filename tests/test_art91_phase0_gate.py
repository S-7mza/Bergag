"""Phase 0 CI gate: YAML linter, canonical symmetry, Hors_Champ exclusion, and gold-set verification."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from scripts.lint_art91 import lint_art91_yaml
from src.engine.art91_mapping import (
    DEFAULT_MAPPINGS_PATH,
    load_art91_mappings,
    match_annexe4_signals,
    resolve_legal_nature,
)
from src.engine.buyer_radar import compute_art91_monitor


def test_lint_art91_yaml_has_zero_errors():
    errors, _warnings = lint_art91_yaml(DEFAULT_MAPPINGS_PATH)
    assert errors == [], f"Art. 91 YAML lint errors: {errors}"


def test_all_statutory_categories_have_exact_strings_and_legal_nature_routes():
    load_art91_mappings.cache_clear()
    data = load_art91_mappings()
    cat = data["annexe4_catalog"]
    ln = data["legal_natures"]

    ln_targets = set(ln.values())
    for code, entry in cat.items():
        if entry.get("macro_category") == "Hors_Champ":
            assert code not in ln_targets
            continue
        assert entry.get("annexe4_exact_strings"), f"{code} missing annexe4_exact_strings"
        assert code in ln_targets, f"{code} missing from legal_natures"

    # Conflict regression check: software/hardware exact nature resolves to annexe4_fourn_it_logiciels consistently
    nat_str = "Achat de matériel technique, de logiciels et de matériel informatique"
    resolved = resolve_legal_nature(nature_raw=nat_str, explicit_nature_map=ln)
    assert resolved["legal_nature_code"] == "annexe4_fourn_it_logiciels"
    sig = match_annexe4_signals(nat_str, cat)
    assert sig is not None and sig["code"] == "annexe4_fourn_it_logiciels"


def test_compute_art91_monitor_excludes_hors_champ_concessions():
    dt_2026 = datetime(2026, 5, 10, tzinfo=timezone.utc)
    records = [
        {
            "amount_ttc": 400_000.00,
            "tax_basis": "ttc",
            "record_lifecycle_status": "active",
            "authority_scope_key": "ord_commune_test",
            "legal_nature_code": "annexe4_fourn_bureau_papeterie",
            "_pub_dt": dt_2026,
        },
        {
            "amount_ttc": 900_000.00,
            "tax_basis": "ttc",
            "record_lifecycle_status": "active",
            "authority_scope_key": "ord_commune_test",
            "legal_nature_code": "hors_champ_affermage_concession",
            "_pub_dt": dt_2026,
        },
    ]

    mon = compute_art91_monitor(records, fiscal_year=2026, coverage_rows=[])
    assert mon["eligible_count"] == 1
    assert mon["excluded_count"] == 1
    assert mon["excluded_counts_by_reason"] == {"hors_champ_art91": 1}
    assert mon["confirmed_ttc_mad"] == 400_000.00
    assert len(mon["groups"]) == 1
    assert mon["groups"][0]["legal_nature_code"] == "annexe4_fourn_bureau_papeterie"


def test_gold_set_verified_rows_and_catalog_coverage():
    gold_path = Path("tests/fixtures/art91_gold_set.jsonl")
    assert gold_path.exists()
    rows = [json.loads(line) for line in gold_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    verified = [r for r in rows if r.get("label_status") == "verified"]
    assert len(verified) >= 29

    load_art91_mappings.cache_clear()
    cat = load_art91_mappings()["annexe4_catalog"]
    seen_codes = set()

    for r in verified:
        combined = f"{r['title']} {r.get('detail') or ''}".strip()
        m = match_annexe4_signals(combined, cat, title_text=r["title"])
        got = m["code"] if m else "unresolved"
        assert got == r["expected_code"], f"{r['id']}: got {got}, expected {r['expected_code']}"
        seen_codes.add(r["expected_code"])

    # Every catalog category is exercised by at least one verified anchor
    assert set(cat.keys()).issubset(seen_codes)
