"""Offline unit tests for the Dedicated Per-AO/BDC Preparation Hub & Document Wizard."""

from pathlib import Path

from src.api.routes.preparation import _normalize_wizard_kind
from src.engine.compliance.prep_folder_service import (
    _build_folder_display_name,
    resolve_envelope_key,
)


def test_resolve_envelope_key_mapping():
    # Env 3: Financial / Devis / BPDE / Acte
    assert resolve_envelope_key("bpde") == "env3"
    assert resolve_envelope_key("devis_bdc") == "env3"
    assert resolve_envelope_key("devis") == "env3"
    assert resolve_envelope_key("acte_engagement") == "env3"
    assert resolve_envelope_key("financial_offer") == "env3"
    assert resolve_envelope_key("bordereau_prix") == "env3"

    # Env 2: Technical offer & supporting technical pieces
    assert resolve_envelope_key("technical_offer") == "env2"
    assert resolve_envelope_key("memoire_technique") == "env2"
    assert resolve_envelope_key("tech_methodologie") == "env2"
    assert resolve_envelope_key("tech_cvs") == "env2"
    assert resolve_envelope_key("tech_certifs") == "env2"

    # Env 1: Administrative & Vault default
    assert resolve_envelope_key("cnss_attestation") == "env1"
    assert resolve_envelope_key("declaration_honneur") == "env1"
    assert resolve_envelope_key("cautionnement_provisoire") == "env1"
    assert resolve_envelope_key(None) == "env1"


def test_build_folder_display_name():
    assert (
        _build_folder_display_name("ao", 10001059427, "23/2026", "Fourniture climatiseurs")
        == "AO 23/2026 — Fourniture climatiseurs"
    )
    assert (
        _build_folder_display_name("bdc", 5544, None, "Achat fournitures bureau")
        == "BDC #5544 — Achat fournitures bureau"
    )
    assert _build_folder_display_name("ao", 999, None, None) == "AO #999"


def test_normalize_wizard_kind():
    assert _normalize_wizard_kind("bpde") == "devis"
    assert _normalize_wizard_kind("devis_bdc") == "devis"
    assert _normalize_wizard_kind("devis_pdf") == "devis"
    assert _normalize_wizard_kind("devis_xlsx") == "devis"
    assert _normalize_wizard_kind("acte_engagement") == "acte"
    assert _normalize_wizard_kind("acte_pdf") == "acte"
    assert _normalize_wizard_kind("declaration_honneur") == "declaration"
    assert _normalize_wizard_kind("cautionnement_provisoire") == "caution_banque"
    assert _normalize_wizard_kind("technical_offer") == "technique"
    assert _normalize_wizard_kind("tech_methodologie_docx") == "technique"
    assert _normalize_wizard_kind("unknown_type") == "devis"


def test_offer_analysis_template_has_hub_and_wizard_wiring():
    html = Path("src/api/templates/pages/offer_analysis.html").read_text(encoding="utf-8")
    assert "offer_analysis.js?v=20261230p18" in html
    assert "prepFolder" in html
    assert "docWizardOpen" in html
    assert "inlineVaultSignedFinal" in html
    assert "openInlineVaultUpload(" in html
    assert "openDocWizard(" in html
    assert "submitDocWizard()" in html


def test_preparation_route_explicit_query_defaults_and_re_import():
    src = Path("src/api/routes/preparation.py").read_text(encoding="utf-8")
    assert "\nimport re\n" in src
    assert "item_id=None," in src
    assert "lot_num=None," in src
    assert "final=False," in src
    assert "format=None," in src
