"""Offline-first tests for 3-tier document registry matcher and standalone envelope templates."""

from __future__ import annotations

import io
import zipfile
from datetime import date, timedelta
from types import SimpleNamespace

from src.engine.compliance.registry_matcher import (
    enrich_documentation_register_with_tiers,
    match_document_entry,
)
from src.engine.v3 import envelope_templates as et


def _sample_tender():
    return SimpleNamespace(
        portal_id=10001047944,
        reference="97/2026",
        title="Refonte portails Internet & Intranet",
        source_type="ao",
        buyer=SimpleNamespace(official_name="ADII", name_raw="ADII"),
    )


def _sample_company():
    return {
        "raison_social": "BERGAG TECH SARL",
        "forme_juridique": "SARL",
        "ice": "001234567000089",
        "rc": "123456",
        "rc_ville": "Rabat",
        "cnss": "9876543",
        "identifiant_fiscal": "55556666",
        "patente": "77778888",
        "rib": "011 810 0000123456789012 34",
        "banque_nom": "BMCE",
        "banque_agence": "Hay Riad",
        "adresse": "Av. Annakhil",
        "ville": "Rabat",
        "nom": "Alami",
        "prenom": "Karim",
        "representant_qualite": "Gérant",
    }


def _sample_prep():
    return {
        "sourcing_items": [
            {
                "item_order": 1,
                "designation": "Portail Internet",
                "unit": "Ensemble",
                "quantity": 1,
                "sell_unit_ht": 170000,
                "tva_rate": 20,
            },
            {
                "item_order": 2,
                "designation": "Portail Intranet",
                "unit": "Ensemble",
                "quantity": 1,
                "sell_unit_ht": 125000,
                "tva_rate": 20,
            },
        ],
        "profiles_needed": [
            {"role": "Chef de projet", "diploma": "Ingénieur", "min_years": 8, "candidate_name": "Sara B."},
        ],
        "analysis_meta": {},
    }


def test_matcher_routes_all_10001047944_docs_accurately_with_no_false_fallbacks():
    cases = [
        ("Pouvoirs de la personne agissant au nom du concurrent", "VAULT", "env1_admin", "procuration_docx"),
        ("Déclaration sur l'honneur (modèle 9-1)", "TENDER_GEN", "env1_admin", "declaration_pdf"),
        ("Cautionnement provisoire dématérialisé (60 000 DH)", "EXTERNAL", "env1_admin", "caution_banque_docx"),
        ("Dossier technique (Note et attestations de référence)", "VAULT", "env1_tech", "reference_demande_docx"),
        ("Offre technique - Pièce 1 : Démarche et méthodologie", "TENDER_GEN", "env2_tech_offer", "tech_methodologie_docx"),
        ("Offre technique - Pièce 2 : Planning de réalisation", "TENDER_GEN", "env2_tech_offer", "tech_planning_xlsx"),
        ("Offre technique - Pièce 3 : Note sur les références similaires", "TENDER_GEN", "env2_tech_offer", "tech_references_docx"),
        ("Offre technique - Pièce 4 : Copies certifiées des diplômes", "VAULT", "env2_tech_offer", None),
        ("Offre technique - Pièce 5 : CV signés et liste récapitulative", "TENDER_GEN", "env2_tech_offer", "tech_cvs_docx"),
        ("Offre technique - Pièce 6 : Certifications technologiques et matrice", "VAULT", "env2_tech_offer", "tech_certifs_xlsx"),
        ("Offre technique - Pièce 7 : Attestation de l'éditeur de la solution", "EXTERNAL", "env2_tech_offer", "oem_demande_docx"),
        ("Acte d'engagement (Offre financière)", "TENDER_GEN", "env3_financial", "acte_pdf"),
        ("Bordereau des prix - détail estimatif", "TENDER_GEN", "env3_financial", "devis_xlsx"),
        ("Convention constitutive du groupement", "TENDER_GEN", "env1_admin", "convention_groupement_docx"),
        ("Attestation fiscale (<1 an)", "EXTERNAL", "post_award", None),
        ("Attestation CNSS (<1 an)", "EXTERNAL", "post_award", None),
        ("Certificat d'immatriculation au Registre de Commerce (Modèle 9)", "EXTERNAL", "post_award", None),
        ("Cautionnement définitif (3% du montant du marché)", "EXTERNAL", "post_award", "caution_definitive_docx"),
        ("Attestations d'assurances risques de l'exécution", "EXTERNAL", "post_award", "assurance_execution_docx"),
        ("Bon de livraison signé", "TENDER_GEN", "execution", "bon_livraison_xlsx"),
        ("Facture conforme HT/TTC", "TENDER_GEN", "execution", "facture_proforma_xlsx"),
        ("PV de réception / attestation de service fait", "TENDER_GEN", "execution", "pv_reception_docx"),
    ]
    for name, exp_tier, exp_env, exp_tpl in cases:
        res = match_document_entry({"document_name": name}, portal_id=10001047944)
        assert res["tier"] == exp_tier, f"{name}: got {res['tier']}"
        assert res["envelope"] == exp_env, f"{name}: got {res['envelope']}"
        tpl_types = [t["doc_type"] for t in res["templates"]]
        if exp_tpl is None:
            assert tpl_types == [], f"{name}: expected no template, got {tpl_types}"
        else:
            assert exp_tpl in tpl_types, f"{name}: missing {exp_tpl} in {tpl_types}"


def test_enrich_register_reflects_live_vault_status_and_summary():
    today = date(2026, 12, 27)
    doc_reg = {
        "submission_documents": [
            {"document_id": "S1", "document_name": "Pouvoirs de la personne agissant au nom du concurrent"},
            {"document_id": "S2", "document_name": "Déclaration sur l'honneur (modèle 9-1)"},
            {"document_id": "S3", "document_name": "Offre technique - Pièce 4 : Copies certifiées des diplômes"},
        ],
        "after_award_documents": [
            {"document_id": "A1", "document_name": "Attestation fiscale (<1 an)"},
            {"document_id": "A2", "document_name": "Attestation CNSS (<1 an)"},
        ],
    }
    vault_docs = [
        {"document_type_code": "procuration_pouvoirs", "title": "PV gérance", "expiry_date": None, "verification_status": "verified"},
        {"document_type_code": "attestation_fiscale", "title": "Fiscale 2026", "expiry_date": today + timedelta(days=120), "verification_status": "verified"},
        {"document_type_code": "attestation_cnss", "title": "CNSS 2025", "expiry_date": today - timedelta(days=10), "verification_status": "verified"},
    ]
    enriched = enrich_documentation_register_with_tiers(doc_reg, portal_id=10001047944, vault_docs=vault_docs, today=today)
    assert enriched["submission_documents"][0]["vault_status"] == "PRESENT_VALID"
    assert enriched["submission_documents"][1]["vault_status"] == "NOT_APPLICABLE"
    assert enriched["submission_documents"][2]["vault_status"] == "MISSING_IN_VAULT"
    assert enriched["after_award_documents"][0]["vault_status"] == "PRESENT_VALID"
    assert enriched["after_award_documents"][1]["vault_status"] == "EXPIRED"
    assert enriched["tier_summary"] == {
        "vault_total": 2,
        "vault_present": 1,
        "vault_pending": 0,
        "vault_missing": 1,
        "vault_expired": 0,
        "tender_gen_total": 1,
        "external_total": 2,
    }


def test_envelope_pack_zip_contains_all_separate_files_per_arrete_1692_23():
    fname, zbytes = et.generate_envelope_pack_zip(_sample_tender(), _sample_prep(), _sample_company(), final=False)
    assert fname == "Pack_Enveloppes_1692-23_10001047944.zip"
    assert len(zbytes) > 5000
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        names = set(zf.namelist())
    assert "00_Etat_des_Pieces_97-2026.docx" in names
    assert "01_Enveloppe_Admin_Tech/01_Declaration_Honneur_97-2026.docx" in names
    assert "02_Enveloppe_Offre_Technique/Piece1_Methodologie_97-2026.docx" in names
    assert "02_Enveloppe_Offre_Technique/Piece2_Planning_97-2026.xlsx" in names
    assert "02_Enveloppe_Offre_Technique/Piece3_Note_References_97-2026.docx" in names
    assert "02_Enveloppe_Offre_Technique/Piece5_Liste_CVs_97-2026.docx" in names
    assert "02_Enveloppe_Offre_Technique/Piece6_Matrice_Certifications_97-2026.xlsx" in names
    assert "03_Enveloppe_Offre_Financiere/Acte_Engagement_97-2026.docx" in names
    assert "03_Enveloppe_Offre_Financiere/BPDE_Devis_97-2026.xlsx" in names
    assert "04_Apres_Attribution_Execution/Bon_de_Livraison_97-2026.xlsx" in names
    assert "04_Apres_Attribution_Execution/Facture_Conforme_97-2026.xlsx" in names
    assert "04_Apres_Attribution_Execution/PV_Reception_97-2026.docx" in names


def test_resolve_authoritative_bpde_items_prefers_verified_multi_line_cps_over_generic_lot_row():
    from openpyxl import load_workbook
    from docx import Document
    from src.engine.bid_prep import normalize_financials, resolve_authoritative_bpde_items
    from src.engine.doc_generator import generate_acte_engagement_docx, generate_devis_xlsx

    prep = {
        "sourcing_items": [
            {
                "item_order": 1,
                "designation": "Refonte portails Internet et Intranet (lot unique)",
                "unit": "F",
                "quantity": 1.0,
                "buy_price_ht": 0.0,
                "sell_price_ht": None,
            }
        ],
        "analysis_meta": {
            "bpde_overrides": [
                {"ref": "BPDE-P1", "designation": "Nouveau portail internet", "unit": "Ensemble", "qty": 1.0, "pu_ht": 165000.0},
                {"ref": "BPDE-P2", "designation": "Nouveau portail intranet", "unit": "Ensemble", "qty": 1.0, "pu_ht": 125000.0},
                {"ref": "BPDE-P3", "designation": "Prise en charge des évolutions", "unit": "Jours*Hommes", "qty": 100.0, "pu_ht": 3500.0},
            ]
        },
    }
    rows = resolve_authoritative_bpde_items(prep)
    assert len(rows) == 3
    assert [r["designation"] for r in rows] == [
        "Nouveau portail internet",
        "Nouveau portail intranet",
        "Prise en charge des évolutions",
    ]
    fin = normalize_financials(rows, analysis_meta=prep["analysis_meta"])
    assert fin["total_sell_ht"] == 640000.0
    assert fin["total_tva_mad"] == 128000.0
    assert fin["total_sell_ttc"] == 768000.0

    # Verify Devis XLSX contains all 3 buyer rows (not the 1 generic row)
    wb = load_workbook(io.BytesIO(generate_devis_xlsx(_sample_tender(), prep, _sample_company(), final=False)))
    all_text = " ".join(str(v) for row in wb.active.iter_rows(values_only=True) for v in row if v is not None)
    assert "Nouveau portail internet" in all_text
    assert "Nouveau portail intranet" in all_text
    assert "Prise en charge des évolutions" in all_text
    assert "lot unique" not in all_text.lower()

    # Verify Acte d'engagement reflects 768 000 DH TTC (in French words)
    acte_doc = Document(io.BytesIO(generate_acte_engagement_docx(_sample_tender(), prep, _sample_company(), final=False)))
    acte_txt = "\n".join(p.text for p in acte_doc.paragraphs)
    assert "SEPT CENT SOIXANTE-HUIT MILLE DIRHAMS" in acte_txt

    # Verify Facture XLSX & BL XLSX contain all 3 lines and exact PU HT
    inv_wb = load_workbook(io.BytesIO(et.generate_facture_proforma_xlsx(_sample_tender(), prep, _sample_company())))
    inv_txt = " ".join(str(v) for row in inv_wb.active.iter_rows(values_only=True) for v in row if v is not None)
    assert "165000" in inv_txt and "125000" in inv_txt and "3500" in inv_txt
    assert "640000" in inv_txt and "768000" in inv_txt

    bl_wb = load_workbook(io.BytesIO(et.generate_bon_livraison_xlsx(_sample_tender(), prep, _sample_company())))
    bl_txt = " ".join(str(v) for row in bl_wb.active.iter_rows(values_only=True) for v in row if v is not None)
    assert "Prise en charge des évolutions" in bl_txt

    # Safety: never override real priced sourcing_items when bpde_overrides is NOT a larger verified multi-line CPS!
    priced_prep = {
        "sourcing_items": [{"item_order": 1, "designation": "Real quoted item", "quantity": 2.0, "buy_price_ht": 500.0}],
        "analysis_meta": {
            "bpde_overrides": [
                {"ref": "BPDE-P1", "designation": "Unverified OCR row", "unit": "U", "qty": 1.0, "pu_ht": 100.0},
            ]
        },
    }
    assert resolve_authoritative_bpde_items(priced_prep)[0]["designation"] == "Real quoted item"

    # Real prod #10001047944 case: 1 stale-priced portal summary row + stale logistics_cost_mad + 3 manual_user verified CPS rows -> MUST stay EXACTLY 640k HT / 768k TTC!
    stale_single_row_prep = {
        "sourcing_items": [{"item_order": 1, "designation": "Generic (lot unique)", "unit": "F", "quantity": 1.0, "buy_price_ht": 312500.0, "sell_price_ht": 375000.0}],
        "analysis_meta": {
            "pricing_override": {
                "target_margin_pct": 20.0,
                "logistics_cost_mad": 94289.38,
            },
            "bpde_overrides": [
                {"ref": "BPDE-P1", "designation": "Nouveau portail internet", "unit": "Ensemble", "qty": 1.0, "pu_ht": 165000.0, "source": "manual_user", "pu_source": "manual_quote"},
                {"ref": "BPDE-P2", "designation": "Nouveau portail intranet", "unit": "Ensemble", "qty": 1.0, "pu_ht": 125000.0, "source": "manual_user", "pu_source": "manual_quote"},
                {"ref": "BPDE-P3", "designation": "Prise en charge des évolutions", "unit": "Jours*Hommes", "qty": 100.0, "pu_ht": 3500.0, "source": "manual_user", "pu_source": "manual_quote"},
            ]
        },
    }
    exp_rows = resolve_authoritative_bpde_items(stale_single_row_prep)
    assert len(exp_rows) == 3
    exp_fin = normalize_financials(exp_rows, analysis_meta=stale_single_row_prep["analysis_meta"])
    assert exp_fin["total_sell_ht"] == 640000.0
    assert exp_fin["total_tva_mad"] == 128000.0
    assert exp_fin["total_sell_ttc"] == 768000.0
