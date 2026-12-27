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
