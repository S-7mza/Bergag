"""Phase 1 tests: unified text bundle, span masking, IDF specificity, morphology, and runner-up margin."""
from __future__ import annotations

from src.engine.art91_mapping import (
    build_art91_text_bundle,
    load_art91_mappings,
    match_annexe4_signals,
)


def test_build_art91_text_bundle_keeps_separated_sections_beyond_old_caps():
    # 10 line items exceeding the legacy 6-item & 1200-char limit must still retain late items
    items = [(f"Poste {i:02d} fourniture standard", "details generiques") for i in range(1, 10)]
    items.append(("Photocopieur multifonction laser monochrome A3", "recto verso reseau"))

    bundle = build_art91_text_bundle("Acquisition d'équipements", items)
    assert "Photocopieur multifonction laser monochrome A3" in bundle["designations_text"]
    assert "recto verso reseau" in bundle["specs_text"]

    load_art91_mappings.cache_clear()
    cat = load_art91_mappings()["annexe4_catalog"]
    res = match_annexe4_signals(
        bundle["combined_text"],
        cat,
        title_text=bundle["title_text"],
        designations_text=bundle["designations_text"],
        specs_text=bundle["specs_text"],
    )
    assert res is not None
    assert res["code"] == "annexe4_fourn_it_logiciels"


def test_span_masking_stops_nested_phrase_double_counting():
    mini_cat = {
        "annexe4_cat_nested": {
            "macro_category": "Travaux",
            "label": "Nested lighting",
            "annexe4_exact_strings": ["travaux d'eclairage public"],
            "line_item_signals": {
                "strong": ["eclairage public"],
                "contextual": ["eclairage"],
            },
            "line_item_exclusions": [],
        },
        "annexe4_cat_other": {
            "macro_category": "Services",
            "label": "Other",
            "annexe4_exact_strings": [],
            "line_item_signals": {"strong": ["maintenance reseau"]},
            "line_item_exclusions": [],
        },
    }
    res = match_annexe4_signals("Travaux d'eclairage public et maintenance reseau", mini_cat)
    assert res is not None
    # With span masking, "travaux d'eclairage public" claims the entire span once (6.0),
    # NOT 6 + 3 ("eclairage public") + 1 ("eclairage") = 10.
    assert res["code"] == "annexe4_cat_nested"
    assert res["score"] == 6.0
    assert res["runner_up_code"] == "annexe4_cat_other"
    assert res["runner_up_score"] == 3.0
    assert res["margin"] == 3.0


def test_idf_downweights_ambiguous_terms_shared_across_categories():
    mini_cat = {
        "annexe4_cat_a": {
            "macro_category": "Services",
            "label": "A",
            "line_item_signals": {"strong": ["maintenance", "infogerance"]},
            "line_item_exclusions": [],
        },
        "annexe4_cat_b": {
            "macro_category": "Services",
            "label": "B",
            "line_item_signals": {"strong": ["maintenance", "climatisation"]},
            "line_item_exclusions": [],
        },
        "annexe4_cat_c": {
            "macro_category": "Services",
            "label": "C",
            "line_item_signals": {"strong": ["maintenance", "ascenseur"]},
            "line_item_exclusions": [],
        },
    }
    # "maintenance" appears in all 3 categories (IDF < 1.0); "climatisation" is unique (IDF = 1.0)
    res = match_annexe4_signals("maintenance et climatisation", mini_cat)
    assert res is not None
    assert res["code"] == "annexe4_cat_b"
    assert res["score"] < 6.0  # shared term weighted strictly less than 3.0


def test_morphology_handles_eau_eaux_and_short_nouns():
    mini_cat = {
        "annexe4_cat_panels": {
            "macro_category": "Fournitures",
            "label": "Panels & Kits",
            "line_item_signals": {"strong": ["panneau solaire", "kit medical"]},
            "line_item_exclusions": [],
        }
    }
    res = match_annexe4_signals("Fourniture de panneaux solaires et kits médicaux", mini_cat)
    assert res is not None
    assert res["code"] == "annexe4_cat_panels"
