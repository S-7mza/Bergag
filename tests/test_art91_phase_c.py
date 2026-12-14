import ast
from datetime import datetime, timezone
from pathlib import Path

from src.engine.art91_mapping import (
    ART91_MAPPING_VERSION,
    STATUTORY_MACRO_CATEGORIES,
    UNRESOLVED_CODE,
    load_art91_mappings,
    resolve_art91_dimensions,
    resolve_authority_scope,
    resolve_budget_year,
    resolve_legal_nature,
)
from src.models.tender import Award


def test_migration_023_contract_and_award_fields():
    mig_path = Path("alembic/versions/023_art91_legal_dimensions.py")
    assert mig_path.exists()
    source = mig_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assigns = {}
    funcs = set()
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Constant):
            assigns[node.target.id] = node.value.value
        elif isinstance(node, ast.FunctionDef):
            funcs.add(node.name)
    assert assigns.get("revision") == "023_art91_legal_dimensions"
    assert assigns.get("down_revision") == "022_art91_coverage_and_tax_basis"
    assert {"upgrade", "downgrade"}.issubset(funcs)
    for col in ("authority_scope_key", "legal_nature_code", "art91_mapping_version", "art91_mapping_confidence"):
        assert hasattr(Award, col)


def test_authority_and_nature_stay_unresolved_without_explicit_mapping():
    auth = resolve_authority_scope("COMMUNE DE RABAT")
    assert auth["authority_scope_key"] == UNRESOLVED_CODE
    assert auth["mapping_status"] == UNRESOLVED_CODE
    assert auth["confidence"] == 0.0

    # Commercial sector_slug / raw title alone must never produce a legal nature code
    nat = resolve_legal_nature(nature_raw=None, category_raw=None, explicit_nature_map=None)
    assert nat["legal_nature_code"] == UNRESOLVED_CODE
    assert nat["mapping_status"] == UNRESOLVED_CODE
    assert nat["confidence"] == 0.0


def test_explicit_reviewed_mappings_resolve_with_version():
    auth_map = {"CHU IBN SINA": "ord_chu_ibn_sina_rabat"}
    nat_map = {"Fournitures de matériel informatique": "nat_equipement_it"}

    dims = resolve_art91_dimensions(
        published_at=datetime(2026, 11, 15, tzinfo=timezone.utc),
        buyer_name_raw="  CHU   IBN SINA ",
        nature_raw="Fournitures de matériel informatique",
        explicit_authority_map=auth_map,
        explicit_nature_map=nat_map,
    )
    assert dims["budget_year"] == 2026
    assert dims["authority_scope_key"] == "ord_chu_ibn_sina_rabat"
    assert dims["legal_nature_code"] == "nat_equipement_it"
    assert dims["is_fully_resolved"] is True
    assert dims["mapping_version"] == ART91_MAPPING_VERSION


def test_ordonnateur_hint_resolves_without_buyer_map():
    auth = resolve_authority_scope("MINISTERE X", ordonnateur_hint="Sous-Ordonnateur Délégation Casa")
    assert auth["authority_scope_key"] == "sous_ordonnateur_d_l_gation_casa"
    assert auth["mapping_status"] == "resolved_source"
    assert auth["confidence"] == 1.0
    assert resolve_budget_year(None) is None
    assert resolve_budget_year(None, fiscal_year_hint=2025) == 2025


def test_load_art91_mappings_yaml_and_custom_file(tmp_path):
    load_art91_mappings.cache_clear()
    default_maps = load_art91_mappings()
    assert default_maps["version"] == ART91_MAPPING_VERSION
    assert STATUTORY_MACRO_CATEGORIES == ("Travaux", "Fournitures", "Services")
    assert isinstance(default_maps["annexe4_catalog"], dict)
    assert isinstance(default_maps["legal_natures"], dict)
    assert isinstance(default_maps["authority_scopes"], dict)
    # Every mapped legal nature must point to a real Annexe 4 catalog entry (never commercial yaml_*)
    for code in default_maps["legal_natures"].values():
        assert code.startswith("annexe4_")
        assert code in default_maps["annexe4_catalog"]
        assert default_maps["annexe4_catalog"][code]["macro_category"] in STATUTORY_MACRO_CATEGORIES
    assert default_maps["legal_natures"].get("Services informatiques et développement logiciel") == "annexe4_serv_entretien_it"

    custom_yaml = tmp_path / "custom_art91.yaml"
    custom_yaml.write_text(
        'version: "2026.12.v2"\n'
        'legal_natures:\n'
        '  "Fournitures de bureau": "annex4_bureau"\n'
        'authority_scopes:\n'
        '  "COMMUNE TEST": "ord_commune_test"\n',
        encoding="utf-8",
    )
    loaded = load_art91_mappings(str(custom_yaml))
    assert loaded["version"] == "2026.12.v2"
    assert loaded["legal_natures"]["Fournitures de bureau"] == "annex4_bureau"
    assert loaded["authority_scopes"]["COMMUNE TEST"] == "ord_commune_test"
