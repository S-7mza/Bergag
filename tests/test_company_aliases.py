"""Unit tests for zero-LLM `company_aliases` entity resolution."""

from __future__ import annotations

import pytest

from src.engine.company_aliases import (
    VERIFIED_SEED_ALIASES,
    clean_display_name,
    core_brand_key,
    is_safe_typo_match,
    strip_maroc_tail,
)
from src.ingestion.utils import company_group_key
from src.models.tender import CompanyAlias


def test_company_alias_model_single_definition() -> None:
    assert CompanyAlias.__tablename__ == "company_aliases"
    cols = {c.name for c in CompanyAlias.__table__.columns}
    assert {"alias_key", "canonical_key", "canonical_name", "match_source", "confidence", "sector_slug"}.issubset(cols)


def test_core_brand_key_strips_legal_and_generic_tokens() -> None:
    assert core_brand_key("STE SANOFI-AVENTIS MAROC SARL") == "sanofiaventis"
    assert core_brand_key("AMZA TRAVAUX") == "amza"
    assert core_brand_key("COOPERATIVE JAWHARAT ANNKAA") == "jawharatannkaa"
    assert core_brand_key("STE SETARYA ENGENIERIE SARL") == "setaryaengenierie"


def test_strip_maroc_tail_requires_distinctive_stem() -> None:
    assert strip_maroc_tail("sanofiaventismaroc") == "sanofiaventis"
    assert strip_maroc_tail("novartispharmamaroc") == "novartispharma"
    # Too short (len < 11) -> untouched
    assert strip_maroc_tail("strmaroc") == "strmaroc"
    assert strip_maroc_tail("abc") == "abc"


@pytest.mark.parametrize(
    ("ao_name", "bdc_name"),
    [
        ("SANOFI ANENTIS MAROC", "SANOFI-AVENTIS MAROC"),
        ("BOLD TECHNOLOGIES LIMITED MARO", "BOLD TECHNOLOGIES LIMITED MAROC"),
        ("STE SETARYA ENGENIERIE SARL", "SETARYA INGENIERIE"),
        ("WEMACH DIGITAL", "WEMASH DIGITAL"),
    ],
)
def test_is_safe_typo_match_accepts_true_typos(ao_name: str, bdc_name: str) -> None:
    ok, sim = is_safe_typo_match(ao_name, bdc_name)
    assert ok is True, f"Expected safe typo match for {ao_name!r} vs {bdc_name!r} (sim={sim})"
    assert sim >= 0.92


@pytest.mark.parametrize(
    ("ao_name", "bdc_name"),
    [
        ("AMZA TRAVAUX", "AMAV TRAVAUX"),
        ("ALY TRAVAUX", "A.L.J TRAVAUX"),
        ("COOPERATIVE JAWHARAT ANNKAA", "COOPERATIVE JAWHARATE ANNADAFA"),
        ("STR MAROC", "STNC MAROC"),
        ("AFRIC-PHAR", "afric para medic"),
        ("Groupement SANOFI ET LAPROPHAN", "SANOFI-AVENTIS MAROC"),
        ("SANOFI-AVENTIS / LAPROPHAN", "SANOFI-AVENTIS MAROC"),
        ("STE SANOFI-AVENTIS MAROC", "SANOFI-AVENTIS MAROC"),  # exact same key
        ("RELANCE TRAVAUX", "REVALANCE TRAVAUX"),
        ("STE NOUVELLE TECHNOLOGIE D'HYGIENE", "Nouvelle technologie d'hygiène sud"),
    ],
)
def test_is_safe_typo_match_rejects_false_merges(ao_name: str, bdc_name: str) -> None:
    ok, sim = is_safe_typo_match(ao_name, bdc_name)
    assert ok is False, f"Unexpected false merge for {ao_name!r} vs {bdc_name!r} (sim={sim})"


def test_verified_seed_aliases_unify_sanofi_variants() -> None:
    alias_map = {ak: (ck, cn) for ak, ck, cn, _sc in VERIFIED_SEED_ALIASES}
    for variant in ("SANOFI", "SANOFI-AVENTIS", "SANOFI ANENTIS MAROC", "STE SANOFI-AVENTIS MAROC"):
        k = company_group_key(variant)
        resolved = alias_map.get(k, (k, variant))[0]
        assert resolved == "sanofiaventismaroc", f"{variant!r} -> {k!r} -> {resolved!r}"
    assert alias_map["sanofi"][1] == "SANOFI-AVENTIS MAROC"
    assert alias_map["groupepapera"] == ("groupeparera", "GROUPE PARERA")


def test_clean_display_name() -> None:
    assert clean_display_name("STE SANOFI-AVENTIS MAROC") == "SANOFI-AVENTIS MAROC"
    assert clean_display_name("Société LAPROPHAN") == "LAPROPHAN"
    assert clean_display_name("PROMAMEC") == "PROMAMEC"
