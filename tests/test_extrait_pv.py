from datetime import date

from src.ingestion.ao.extrait_pv import extract_extrait_pv_url, parse_extrait_pv_html


_BNI_OULID_EMPTY_PV = """
<html><body>
<div>Extrait du PV</div>
<div>Détails de la consultation</div>
<div>Référence : 01/2026</div>
<div>Date de mise en ligne : Jeu 19 Nov 2026 15:06</div>
<div>Date et heure limite de remise des plis : Mar 01 Dec 2026 10:00</div>
<div>Procédure : Appel d'offres ouvert simplifié | Sur offre de prix</div>
<div>Catégorie principale : Fournitures</div>
<div>Liste des concurrents ayant déposé un pli</div>
<div>Dossier Administratif</div>
<div>Liste des concurrents ou architectes évincés</div><div>Néant</div>
<div>Liste des concurrents ou architectes admissibles sans réserve</div><div>Néant</div>
<div>Liste des concurrents ou architectes admissibles avec réserve</div><div>Néant</div>
<div>Offre Technique</div>
<div>Liste des concurrents ou architectes évincés</div><div>Néant</div>
<div>Montant des actes d'engagement des concurrents</div><div>Néant</div>
<div>Concurrents Retenus</div><div>Néant</div>
<div>Justification du choix de l'attributaire</div><div>Néant</div>
<div>Déclaration Infructueux</div><div>Néant</div>
<div>Date d'achèvement des travaux de la commission (ou du jury) : 01/12/2026</div>
<div>Retour Copyright © 2007 Trésorerie Générale du Royaume.</div>
</body></html>
"""


def test_extract_extrait_pv_url_found_and_absent():
    html_yes = '<a href="?page=entreprise.ExtraitPV&amp;refConsultation=1057485&amp;orgAcronyme=d0q">Extrait du PV</a>'
    assert extract_extrait_pv_url(html_yes) == (
        "https://www.marchespublics.gov.ma/?page=entreprise.ExtraitPV&refConsultation=1057485&orgAcronyme=d0q"
    )
    assert extract_extrait_pv_url('<a href="?page=entreprise.EntrepriseDownloadAvisJAL">Avis</a>') is None


def test_parse_bni_oulid_all_neant_completed_pv_marks_inferred_infructueux():
    parsed = parse_extrait_pv_html(_BNI_OULID_EMPTY_PV)
    assert parsed is not None
    assert parsed.outcome == "infructueux"
    assert parsed.inferred_from_empty_pv is True
    assert parsed.publication_date == date(2026, 11, 19)
    assert parsed.commission_end_date == date(2026, 12, 1)
    assert parsed.procedure_label == "Appel d'offres ouvert simplifié"
    assert "01/12/2026" in (parsed.cancellation_reason or "")
    rec = parsed.to_jal_record()
    assert rec["doc_type"] == "extrait_pv_html"
    assert rec["opening_date"] == "2026-12-01"


def test_parse_explicit_infructueux_declaration():
    html = _BNI_OULID_EMPTY_PV.replace(
        "<div>Déclaration Infructueux</div><div>Néant</div>",
        "<div>Déclaration Infructueux</div><div>Aucune offre financière conforme reçue</div>",
    )
    parsed = parse_extrait_pv_html(html)
    assert parsed is not None
    assert parsed.outcome == "infructueux"
    assert parsed.inferred_from_empty_pv is False
    assert parsed.cancellation_reason == "Aucune offre financière conforme reçue"


def test_parse_retained_winner_marks_attribue_with_amount():
    html = _BNI_OULID_EMPTY_PV.replace(
        "<div>Concurrents Retenus</div><div>Néant</div>",
        "<div>Concurrents Retenus</div><div>STE EXEMPLE SARL - 420 500,00 DH TTC</div>",
    ).replace(
        "<div>Justification du choix de l'attributaire</div><div>Néant</div>",
        "<div>Justification du choix de l'attributaire</div><div>Offre moins-disante conforme</div>",
    )
    parsed = parse_extrait_pv_html(html)
    assert parsed is not None
    assert parsed.outcome == "attribue"
    assert parsed.winner_names == ["STE EXEMPLE SARL - 420 500,00 DH TTC"]
    assert parsed.amount_mad == 420500.0
    assert parsed.justification == "Offre moins-disante conforme"


def test_parse_incomplete_pv_without_commission_date_returns_none():
    html = _BNI_OULID_EMPTY_PV.replace(
        "Date d'achèvement des travaux de la commission (ou du jury) : 01/12/2026",
        "Date d'achèvement des travaux de la commission (ou du jury) : ",
    )
    assert parse_extrait_pv_html(html) is None
