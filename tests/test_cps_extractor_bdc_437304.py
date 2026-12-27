"""Deterministic offline regression test built from the exact raw #437304 Avis + DB line_items."""

from datetime import datetime, timezone
from types import SimpleNamespace

from src.engine.cps_extractor import CPSDeterministicExtractor
from src.engine.v3.prompts import build_manual_v3_context_block, build_manual_v3_prompt

RAW_AVIS_437304 = """--- File: AVIS D'ACHAT SUR BONS DE COMMANDE.docx ---
Ait-Melloul, le 26/12/2026
Avis d'achat sur bons de commande
Le Complexe Horticole d’Agadir procède à l’achat sur bons de commande   des prestations objet du présent avis, en application des dispositions de l’article 91 du décret n° 2-22-431 relatif aux marchés publics.
Objet de la prestation : Prestation d'assistance et d'accompagnement à l'amélioration de l'organisation et de la gestion administrative des activités pédagogiques du Complexe Horticole d'Agadir.
Consistance de la prestation :
Lieu d’exécution : Complexe Horticole d’Agadir ;
Délai d’exécution ou date de livraison de la prestation : 10 jours ;
Date et heure limites de réception des devis des concurrents : 28 décembre 2026 à 16h.
-Le prestataire est tenu de transmettre, par voie électronique à l'adresse suivante : ilham.akkaoui.cha@gmail.com, ou de déposer directement auprès du Service de la comptabilité du Complexe Horticole d'Agadir, avant la date limite de dépôt des offres, les documents suivants :
La liste nominative des intervenants proposés pour l'exécution des prestations objet du présent bon de commande, précisant pour chacun le profil, les qualifications et l'expérience professionnelle ;
Les CV détaillés et les copies des diplômes des intervenants proposés. Chaque CV doit être signé par l'intervenant concerné et contresigné par le gérant de la société.
Une note méthodologique présentant l'approche proposée pour réaliser la mission.
Un planning prévisionnel d'intervention sur les dix (10) jours.
-Le concurrent est tenu de déposer obligatoirement le cautionnement provisoire dont le montant est indiqué dans la rubrique « Garanties exigées », auprès du Service de la comptabilité du Complexe Horticole d'Agadir, avant la date limite de dépôt des offres.
Les plis des concurrents sont déposés par voie électronique dans le portail des marchés publics accessible à l'adresse www.marchespublics.gov.
(1) Préciser l'organisme dont relève le maître d'ouvrage (ministère, collectivité territoriale, établissement public, personne morale de droit public...).
(2) A compléter pour chaque prestation, lorsque la garantie est exigée.
(3) Sous réserve de l'application des dispositions de l'arrêté pris pour l'application de l'article 135 du décret n° 2-22-431 du 8 mars 2023 relatif aux marchés publics.
"""

RAW_TECH_SPEC_TEAM = (
    "Analyse des procédures existantes relatives à la planification des enseignements, au suivi des interventions "
    "et à la gestion des dossiers des enseignants. Qualifications et compétences de l’équipe d’intervention : "
    "L’équipe d’intervention devra être composée de trois (03) intervenants répondant aux qualifications et "
    "compétences suivantes : - Chaque intervenant devra justifier d’une expérience professionnelle minimale de "
    "cinq (05) ans dans les domaines de la gestion pédagogique, de la coordination des activités d’enseignement "
    "ou de la gestion administrative des établissements de formation ; - Un (01) intervenant titulaire d’un "
    "doctorat dans un domaine en rapport avec l’objet de la prestation ; - Deux (02) intervenants titulaires "
    "d’un diplôme de niveau Bac+5 au minimum en sciences de gestion, management, administration, ingénierie "
    "pédagogique ou dans un domaine équivalent en rapport avec l’objet de la prestation ; "
    "Livrables attendus : -Un modèle structuré de planning pédagogique. "
    "-Un tableau de suivi des heures et interventions des enseignants."
)

RAW_WARRANTY_FIELD = (
    "Une caution bancaire de 2 500.00 dhs(deux mille cinq cent dirhams) est obligatoire "
    "avant la date limite de dépôt des devis sur le portail des marchés publics."
)


def _make_tender_dict(with_portal_guarantee: bool = True) -> dict:
    return {
        "portal_id": 437304,
        "source_type": "bdc",
        "title": "Prestation d'assistance et d'accompagnement à l'amélioration de l'organisation et de la gestion administrative des activités pédagogiques",
        "prestation_type": "Prestations d’assistance et de conseil technique, juridique et comptable",
        "line_items": [
            {
                "designation": "Diagnostic de l'organisation pédagogique",
                "technical_specs": RAW_TECH_SPEC_TEAM,
                "warranty_required": RAW_WARRANTY_FIELD if with_portal_guarantee else None,
            },
            {
                "designation": "Accompagnement de l'équipe pédagogique",
                "technical_specs": "Appui méthodologique. Livrables attendus : -Un modèle structuré de planning pédagogique.",
                "warranty_required": RAW_WARRANTY_FIELD if with_portal_guarantee else None,
            },
        ],
    }


def test_cps_extractor_bdc_437304_with_portal_guarantee():
    findings = CPSDeterministicExtractor.extract(
        _make_tender_dict(with_portal_guarantee=True),
        attachment_text=RAW_AVIS_437304,
    )

    assert findings.caution_provisoire is not None
    assert "2 500.00 dhs" in findings.caution_provisoire.lower()
    assert findings.caution_amount_on_portal_only is False
    assert findings.caution_physical_deposit is True
    assert findings.execution_delay == "10 jours"
    assert findings.off_portal_contacts == ["ilham.akkaoui.cha@gmail.com"]
    assert any("Email hors portail" in ch for ch in findings.submission_channels)
    assert any("Dépôt physique" in ch for ch in findings.submission_channels)

    team_joined = " | ".join(findings.team_requirements)
    assert "trois (03)" in team_joined.lower()
    assert "doctorat" in team_joined.lower()
    assert "bac+5" in team_joined.lower()
    assert "cinq (05)" in team_joined.lower()
    assert "contresign" in team_joined.lower()
    assert "liste nominative" in team_joined.lower()

    alerts_joined = " \n ".join(findings.blocking_alerts)
    assert "2 500.00 dhs" in alerts_joined.lower()
    assert "Service de la comptabilité" in alerts_joined
    assert "Note méthodologique" in alerts_joined
    assert "Planning prévisionnel" in alerts_joined
    assert "gmail" in alerts_joined.lower()
    assert "10 jours" in alerts_joined
    assert "« Garantie\n" not in alerts_joined
    assert not alerts_joined.endswith("« Garantie")


def test_cps_extractor_bdc_437304_without_portal_guarantee_flags_portal_only():
    findings = CPSDeterministicExtractor.extract(
        _make_tender_dict(with_portal_guarantee=False),
        attachment_text=RAW_AVIS_437304,
    )
    assert findings.caution_amount_on_portal_only is True
    assert findings.caution_physical_deposit is True
    assert findings.caution_provisoire is not None
    assert "Garanties exigées" in findings.caution_provisoire
    assert not findings.caution_provisoire.endswith("« Garantie")
    assert any("montant absent du PDF" in a for a in findings.blocking_alerts)


def test_v3_prompt_injects_pydantic_cps_findings_tva_and_portal_guarantee():
    findings = CPSDeterministicExtractor.extract(
        _make_tender_dict(with_portal_guarantee=True),
        attachment_text=RAW_AVIS_437304,
    )
    tender_obj = SimpleNamespace(
        portal_id=437304,
        reference="06/12/BC/2026",
        title="Prestation d'assistance et d'accompagnement pédagogique",
        source_type="bdc",
        deadline_at=datetime(2026, 12, 28, 16, 0, tzinfo=timezone.utc),
        execution_location="Ait-Melloul",
        line_items=[
            SimpleNamespace(
                designation="Diagnostic de l'organisation pédagogique",
                technical_specs=RAW_TECH_SPEC_TEAM,
                unit="Jour",
                quantity=2,
                tva_rate="14%",
                brand=None,
                warranty_required=RAW_WARRANTY_FIELD,
            )
        ],
    )
    ctx = build_manual_v3_context_block(
        tender=tender_obj,
        source_type="bdc",
        buyer_name="COMPLEXE HORTICOLE D'AGADIR",
        dce_bundle={
            "files_included": [
                {"filename": "AVIS.docx", "role": "avis", "text": RAW_AVIS_437304}
            ],
            "files_skipped": [],
        },
        cps_findings=findings,  # Pydantic CPSFindings object (as passed by ao_brief.py)
    )
    prompt = build_manual_v3_prompt(ctx)

    assert "Clauses clés pré-détectées" in prompt
    assert "2 500.00 dhs" in prompt.lower()
    assert "Dépôt physique caution provisoire: OUI" in prompt
    assert "10 jours" in prompt
    assert "Équipe & profils exigés" in prompt
    assert "ilham.akkaoui.cha@gmail.com" in prompt
    assert "[ALERTE]" in prompt
    assert "Garanties exigées (rubrique portail)" in prompt
    assert "| 14% |" in prompt
    assert "Rétro-planning" in prompt
