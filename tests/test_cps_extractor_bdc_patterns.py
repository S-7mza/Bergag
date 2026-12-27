"""Regression tests for BDC OCR extraction patterns (9 real prod clauses + false positives)."""

from __future__ import annotations

from pathlib import Path

from src.engine.cps_extractor import CPSDeterministicExtractor


def test_real_bdc_audit_oec_bac5_and_delivery_delay():
    txt = (
        "L'auditeur confirme être inscrit à l'Ordre des Experts Comptables du Maroc. "
        "Diplôme Bac+5 exigé. Délai d'exécution ou date de livraison de la prestation : 12 mois."
    )
    f = CPSDeterministicExtractor.extract({"portal_id": 410121, "source_type": "bdc"}, attachment_text=txt)
    assert f.execution_delay == "12 mois"
    assert any("OEC" in c for c in f.certifications_required)
    assert any("Ordre" in a for a in f.blocking_alerts)
    assert any("CV" in a or "diplôm" in a.lower() for a in f.blocking_alerts)


def test_real_bdc_formation_word_number_expert_formateur_and_rejection():
    txt = (
        "Délai d'exécution ou date de livraison de la prestation : trois (3) mois à compter de l'OS. "
        "CV détaillé de chaque expert-formateur, à défaut, son pli sera écarté."
    )
    f = CPSDeterministicExtractor.extract({"portal_id": 434866, "source_type": "bdc"}, attachment_text=txt)
    assert f.execution_delay == "3 mois"
    assert any("ÉLIMINATOIRE" in a for a in f.blocking_alerts)
    assert any("CV" in a for a in f.blocking_alerts)


def test_real_bdc_progiciel_named_partners_and_irrecevable():
    txt = (
        "Attestation d'agrément en tant que Partenaire Agréé GENERAFI, "
        "Attestation d'agrément en tant que Partenaire Agréé Sage, délivrée par l'éditeur. "
        "Toute offre ne comportant pas ces documents sera déclarée irrecevable."
    )
    f = CPSDeterministicExtractor.extract({"portal_id": 435999, "source_type": "bdc"}, attachment_text=txt)
    assert any("GENERAFI" in a and "Sage" in a for a in f.blocking_alerts)
    assert any("ÉLIMINATOIRE" in a for a in f.blocking_alerts)
    assert "Agrément requis" not in f.certifications_required


def test_real_bdc_travaux_qualification_code_samples_and_datasheets():
    txt = (
        "Fiches techniques détaillées ainsi que les échantillons des matériaux. "
        "Chaque soumissionnaire n'ayant la qualification LA ne sera pas retenu."
    )
    f = CPSDeterministicExtractor.extract({"portal_id": 431834, "source_type": "bdc"}, attachment_text=txt)
    assert any("Qualification requise : LA" == a for a in f.blocking_alerts)
    assert any("Échantillon" in a for a in f.blocking_alerts)
    assert any("ÉLIMINATOIRE" in a for a in f.blocking_alerts)
    assert any("Fiches techniques" in d for d in f.required_docs)


def test_real_bdc_btp_word_number_un_mois_and_it_leading_zero():
    f_btp = CPSDeterministicExtractor.extract(
        {"portal_id": 434114, "source_type": "bdc"},
        attachment_text="Délai d'exécution : Un mois à partir du lendemain de la date de notification.",
    )
    assert f_btp.execution_delay == "1 mois"

    f_it = CPSDeterministicExtractor.extract(
        {"portal_id": 433319, "source_type": "bdc"},
        attachment_text="Délai d'exécution ou date de livraison :01 Mois à partir de la notification. Prospectus, notices et catalogues.",
    )
    assert f_it.execution_delay == "1 Mois"
    assert any("Fiches techniques" in d for d in f_it.required_docs)


def test_real_bdc_medical_refs_count_sterile_and_rejection():
    txt = (
        "Polyclinique CNSS Mohammedia. Produits stériles, à usage unique. "
        "Pièces demandées : Le dépôt de la fiche technique , de deux attestations de référence pour prestations similaires. "
        "Si l'une des composantes n'est pas déposée votre offre sera écartée."
    )
    f = CPSDeterministicExtractor.extract({"portal_id": 435268, "source_type": "bdc"}, attachment_text=txt)
    assert any("2 attestation(s)" in d for d in f.required_docs)
    assert any("stérile" in d.lower() for d in f.required_docs)
    assert any("ÉLIMINATOIRE" in a for a in f.blocking_alerts)
    assert not any("cnss" in a.lower() for a in f.blocking_alerts)


def test_real_bdc_mobilier_warranty_and_cameras_ocr_glitches():
    f_mob = CPSDeterministicExtractor.extract(
        {"portal_id": 426065, "source_type": "bdc"},
        attachment_text="Garantie exigée : 1 an minimum contre les défauts de fabrication.",
    )
    assert f_mob.warranty_period == "1 an"
    assert any("Garantie : 1 an" in t for t in f_mob.commercial_terms)

    f_cam = CPSDeterministicExtractor.extract(
        {"portal_id": 425892, "source_type": "bdc"},
        attachment_text="Les attestations de référence de prestations similaires à fournir avant !a date limite. Support 24h/24 elTi/7.",
    )
    assert any("Attestations de référence" in d for d in f_cam.required_docs)
    assert any("SAV" in t for t in f_cam.commercial_terms)


def test_no_false_positives_on_french_boilerplate():
    txt = (
        "Dans ce cadre, la qualification la plus élevée sera appréciée selon les normes en vigueur. "
        "Garanties : voir texte applicable. Restauration des fichiers de sauvegarde en cas de panne."
    )
    f = CPSDeterministicExtractor.extract({"portal_id": 999999, "source_type": "bdc"}, attachment_text=txt)
    assert f.warranty_period is None
    assert f.certifications_required == []
    assert f.blocking_alerts == []
    assert f.required_docs == []


def test_read_offer_documents_allows_full_index_over_8_chunks():
    src = Path("src/engine/agent/tools.py").read_text(encoding="utf-8")
    assert "min(8 if q else 60, int(top_k or 4))" in src
    store_src = Path("src/engine/agent/dce_store.py").read_text(encoding="utf-8")
    assert "max_chunks: int = 60" in store_src
