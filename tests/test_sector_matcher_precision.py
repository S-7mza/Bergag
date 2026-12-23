"""Regression tests for high-precision commercial sector rules (medical/urology,
BTP hydraulic/roads, fire/rescue, digital comms) and anti-leakage guards."""

from __future__ import annotations

import pytest

from src.engine.art91_mapping import resolve_legal_nature
from src.engine.competitor_radar import classify_award_sector


@pytest.mark.parametrize(
    ("title", "expected_slug"),
    [
        # User's exact WOLF urology Avis
        (
            "Optique d’urologie autoclavable 4 mm 30° s’adaptant avec la colonne existante de marque WOLF. "
            "Le dépôt du certificat d’enregistrement est obligatoire, au plus tard le 27/12/2024 à 14h00",
            "medical_pharma",
        ),
        # Real prod 'autre' row (153,000 MAD)
        (
            "Achat d’instrumentation de chirurgie urologique au profit de l’hôpital prince Moulay Abdellah "
            "relevant du Centre Hospitalier",
            "medical_pharma",
        ),
        # Sibling without "d'urologie" (two contextual hits: autoclavable + colonne vidéo)
        ("Optique autoclavable 4 mm 30° pour colonne vidéo WOLF", "medical_pharma"),
        # High-precision lab & hospital equipment
        ("Fourniture de réactifs et consommables d'hématologie pour laboratoire", "medical_pharma"),
        ("Achat de lits médicalisés et brancards pour le CHU", "medical_pharma"),
        # Top prod Pareto clusters
        ("TRAVAUX D'EXTENSION DE LA DIGUE ET OUVRAGES ANNEXES MARINA DE SIDI ALI.", "btp_construction"),
        ("travaux relatives à la protection contre les risques d’érosion au niveau du Bouregreg", "btp_construction"),
        ("TRAVAUX DE PROTECTION DE LA VILLE DE NADOR CONTRE LES INONDATIONS DE L'OUED CABALLO.", "btp_construction"),
        ("Travaux d’élargissement et de renforcement de la RR303 du PK 34+400 au PK 44+900", "btp_construction"),
        ("l’acquisition des matériels de secours et de sauvetage avec accessoires", "incendie_securite_industrielle"),
        ("l’acquisition des unités de pompage remorquable avec accessoires", "incendie_securite_industrielle"),
        (
            "La sélection d’un prestataire chargé de l’accompagnement en communication digitale, marketing de contenu",
            "communication_event",
        ),
    ],
)
def test_positive_sector_classifications(title: str, expected_slug: str):
    res = classify_award_sector(title)
    assert res["slug"] == expected_slug, f"{title!r} -> {res}"


@pytest.mark.parametrize(
    ("title", "forbidden_slug", "expected_slug"),
    [
        # Real prod negative fixtures (must NOT flip to medical_pharma!)
        ("achat d'imprimés au service d'urologie", "medical_pharma", "communication_event"),
        ("FOURNITURE DES IMPRIMES POUR LA JOURNEE D UROLOGIE", "medical_pharma", "communication_event"),
        # Generic word traps
        ("Fourniture et pose de fibre optique", "medical_pharma", None),
        ("Travaux de colonne en béton armé pour bâtiment administratif", "medical_pharma", "btp_construction"),
        ("Achat de mobilier de bureau pour le centre hospitalier", "medical_pharma", "bureau_mobilier"),
        ("Prestation de nettoyage et produits désinfectants pour sanitaires", "medical_pharma", None),
        # Regressions caught by live prod dry-run flip audit
        ("Brancardage à l’intérieur des hôpitaux relevant du Centre Hospitalier Provincial de Sidi Kacem", "medical_pharma", None),
        ("Etude de l’ouvrage de protection contre les inondations de la ville de Fès sur l’Oued El Mehraz", "btp_construction", "etudes_conseil"),
    ],
)
def test_negative_no_cross_sector_leakage(title: str, forbidden_slug: str, expected_slug: str | None):
    res = classify_award_sector(title)
    assert res["slug"] != forbidden_slug, f"Leakage: {title!r} -> {res}"
    if expected_slug is not None:
        assert res["slug"] == expected_slug, f"{title!r} -> {res}"


def test_art91_legal_nature_isolated_from_commercial_sector():
    # resolve_legal_nature operates strictly on Art. 91 legal signals (never commercial sector_slug).
    import inspect
    sig = inspect.signature(resolve_legal_nature)
    assert "sector_slug" not in sig.parameters
    res = resolve_legal_nature(
        nature_raw="Optique d’urologie autoclavable 4 mm 30° pour colonne WOLF",
        category_raw="Fournitures",
    )
    assert isinstance(res, dict)
    assert "sector_slug" not in res
