"""Accuracy, hygiene, and regression tests for the Art. 91-style Sector Matcher & hard_filters."""
from __future__ import annotations

import json
from pathlib import Path

from scripts.lint_sectors import lint_sector_configs
from src.engine.art91_mapping import (
    UNRESOLVED_CODE,
    load_art91_mappings,
    match_annexe4_signals,
    resolve_legal_nature,
)
from src.engine.award_enrichment import compute_award_enrichment
from src.engine.competitor_radar import (
    UNCLASSIFIED_SECTOR_SLUG,
    classify_award_sector,
    get_radar_sector_catalog,
)
from src.engine.hard_filters import evaluate_hard_filters
from src.profiles.loader import load_profile

GOLD_PATH = Path(__file__).resolve().parent / "fixtures" / "sector_gold_set.jsonl"


def test_sector_yaml_configs_pass_strict_linter():
    errors, warnings = lint_sector_configs()
    assert errors == [], f"Sector YAML errors: {errors}"
    assert warnings == [], f"Sector YAML warnings: {warnings}"


def test_sector_gold_set_accuracy_and_all_19_sectors_covered():
    rows = [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    catalog_slugs = {s["slug"] for s in get_radar_sector_catalog()}
    assert len(catalog_slugs) == 19

    tested_slugs = {r["expected_slug"] for r in rows}
    assert catalog_slugs.issubset(tested_slugs), f"Missing sectors in gold set: {catalog_slugs - tested_slugs}"
    assert UNCLASSIFIED_SECTOR_SLUG in tested_slugs

    failures = []
    for row in rows:
        res = classify_award_sector(
            row["title"],
            designations_text=row.get("designations") or None,
            specs_text=row.get("specs") or None,
            main_category=row.get("main_category") or None,
        )
        if res["slug"] != row["expected_slug"]:
            failures.append(f"{row['id']}: got {res['slug']} (score={res['score']}, signals={res.get('matched_signals')}), expected {row['expected_slug']}")

    assert not failures, "Gold set mismatches:\n" + "\n".join(failures)


def test_weak_generic_words_do_not_fake_100_pct_confidence():
    # Single generic word like 'travaux' or 'fournitures' must not produce confidence=1.0
    res = classify_award_sector("Travaux divers non précisés")
    assert res["slug"] == UNCLASSIFIED_SECTOR_SLUG
    assert res["confidence"] == 0.0

    # Generic buyer name containing 'Développement Social' must not trigger software_data
    dev = classify_award_sector("Prestation pour l'Agence de Développement Social")
    assert dev["slug"] != "software_data"


def test_compute_award_enrichment_supports_line_item_bundle():
    vals = compute_award_enrichment(
        "ACHAT D'ARTICLES DE DROGUERIE",
        "ELEC PRO SARL",
        designations_text="Tube LED 120cm | Disjoncteur différentiel",
        main_category="Fournitures",
    )
    assert vals["sector_slug"] == "electricite_fluides"
    assert vals["winner_key"] == "elecpro"


def test_sector_slug_never_influences_legal_art91_resolution():
    # Strict architectural separation: commercial sector_slug is never accepted as legal_nature_code
    res = resolve_legal_nature(nature_raw=None, category_raw="froid_cuisines_equipement_hotelier")
    assert res["legal_nature_code"] == UNRESOLVED_CODE


def test_hard_filters_allow_btp_prestations_while_blocking_disjoint_ones():
    btp = load_profile("btp_construction")
    ok, reasons = evaluate_hard_filters(
        {
            "title": "Travaux de voirie et assainissement",
            "main_category": "Travaux",
            "prestation_type": "Travaux de construction, voirie et assainissement",
            "status": "active",
        },
        btp,
    )
    assert ok, f"BTP profile falsely disqualified its own prestation: {reasons}"

    sw = load_profile("software_data")
    bad, sw_reasons = evaluate_hard_filters(
        {
            "title": "Achat d'un camion",
            "main_category": "Fournitures",
            "prestation_type": "Achat de matériel de transport, de citernes et d'engins",
            "status": "active",
        },
        sw,
    )
    assert not bad
    assert any("incompatible" in r.lower() for r in sw_reasons)


def test_ramadan_aid_clothing_sports_gifts_and_velomoteurs_annexe4_and_sector():
    load_art91_mappings.cache_clear()
    annexe4_cat = load_art91_mappings()["annexe4_catalog"]
    cases = [
        (
            "Dons et secours en faveur des indigents à l’occasion du mois de Ramadan.",
            None,
            "annexe4_fourn_denrees_alimentaires",
            "restauration_alimentaire",
        ),
        (
            "Achat de vêtements pour enfants indigents en situation d’abandon, pris en charge par la Charité Islamique",
            "Fournitures",
            "annexe4_fourn_habillement",
            "textile_habillement_epi",
        ),
        (
            "Achat de cadeaux sportifs au profit des différentes manifestations sportives",
            "Fournitures",
            "annexe4_fourn_habillement",
            "textile_habillement_epi",
        ),
        (
            "ACQUISITION DES VELOMOTEURS POUR LES DIVERS SERVICES DU CONSEIL PROVINCIAL",
            "Fournitures",
            "annexe4_fourn_vehicules_engins",
            "transport_vehicules",
        ),
        (
            "Dons et secours : achat de fauteuils roulants pour personnes handicapées",
            "Fournitures",
            "annexe4_fourn_medicaments_reactifs",
            "medical_pharma",
        ),
        (
            "Achat de solution informatique 3DEXPERIENCE ACADEMIA",
            None,
            "annexe4_fourn_it_logiciels",
            "software_data",
        ),
        (
            "Achat de solution informatique 3DEXPERIENCE ACADEMIA",
            "Fournitures",
            "annexe4_fourn_it_logiciels",
            "software_data",
        ),
    ]
    for title, macro, exp_a4, exp_sec in cases:
        a4 = match_annexe4_signals(title, annexe4_cat, macro_category_hint=macro, title_text=title)
        assert a4 is not None and a4["code"] == exp_a4, f"Annexe 4 mismatch for {title!r}: {a4}"
        sec = classify_award_sector(title, main_category=macro)
        assert sec["slug"] == exp_sec, f"Sector mismatch for {title!r}: {sec}"
