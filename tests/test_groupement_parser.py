"""Unit tests for zero-LLM Moroccan GROUPEMENT & separator parser."""

from __future__ import annotations

import pytest

from src.engine.groupement_parser import parse_consortium, split_multi_lot_summary
from src.ingestion.utils import company_group_key


@pytest.mark.parametrize(
    ("raw", "expected_members"),
    [
        ("Groupement ETAFAT / PARERA", ["ETAFAT", "PARERA"]),
        ("Groupement ETAFAT INGENIERIE/GROUPE PARERA", ["ETAFAT INGENIERIE", "GROUPE PARERA"]),
        ("Groupement SNI TRAVAUX-EGCA", ["SNI TRAVAUX", "EGCA"]),
        (
            "Groupement TRACTAFRIC VEHICULES INDUSTRIELS - YUTONG BUS CO",
            ["TRACTAFRIC VEHICULES INDUSTRIELS", "YUTONG BUS CO"],
        ),
        ("Groupement solidaire SICATRA & SAMA GEC", ["SICATRA", "SAMA GEC"]),
        ("GROUPEMENT CAPEP/NGE", ["CAPEP", "NGE"]),
        ("GROUPEMENT STE ROUANDI ET ALEQ", ["STE ROUANDI", "ALEQ"]),
        (
            "GROUPEMENT WINARUS ING, LA SOCIETE MP PROJECT ET LA SOCIETE CONFORAMA",
            ["WINARUS ING", "SOCIETE MP PROJECT", "SOCIETE CONFORAMA"],
        ),
        (
            "GROUPEMENT : BET2A SARL & STE ENGIMA CONSULTING",
            ["BET2A SARL", "STE ENGIMA CONSULTING"],
        ),
        ("GPT : MOUZHIR ELEC / TECHNOBEL TECHNOLOGIES", ["MOUZHIR ELEC", "TECHNOBEL TECHNOLOGIES"]),
        ("GPT : NOVAQUA / TSOR", ["NOVAQUA", "TSOR"]),
        ("Gpt : TSOR / NOVAQUA", ["TSOR", "NOVAQUA"]),
        ("GROUP SNTM /ATNER", ["SNTM", "ATNER"]),
        ("GR- STE GUW ET SASD", ["STE GUW", "SASD"]),
        ("GR STE OBTET ET STE BMEE", ["STE OBTET", "STE BMEE"]),
        ("GROUP: MGR TD SARL AU et STE A2H TRAVAUX DIVERS", ["MGR TD SARL AU", "STE A2H TRAVAUX DIVERS"]),
        (
            "GROUPEMENT CONJOINT ENTRE LA SOCIETE NOVEC SA (SALE), SOCIETE SAFTOP SARL (TEMARA) et SOCIETE GEOGIS CONSEIL SARL (RABAT)",
            ["SOCIETE NOVEC SA", "SOCIETE SAFTOP SARL", "SOCIETE GEOGIS CONSEIL SARL"],
        ),
        (
            "GROUPEMENT ERELAB-MEKNES /SOLID -MEKNES",
            ["ERELAB-MEKNES", "SOLID -MEKNES"],
        ),
        (
            "Groupement des Sté ALTITUDE PROJECTS SARL / Sté SETARYA Ingénierie",
            ["ALTITUDE PROJECTS SARL", "Sté SETARYA Ingénierie"],
        ),
    ],
)
def test_parse_consortium_splits_real_prod_cases(raw: str, expected_members: list[str]) -> None:
    res = parse_consortium(raw)
    assert res.is_consortium is True, f"Expected consortium for {raw!r}, got {res}"
    assert res.members == expected_members, f"For {raw!r}: got {res.members}"


@pytest.mark.parametrize(
    "raw",
    [
        "GROUPEMENT COMMERCIAL EL HAGOUNIA",
        "Groupement Universal Technology and Biomedical",
        "SOCIETE SOLUTION DES TRAVAUX MECANIQUES - 2STM",
        "SIMTIA SARL/AU",
        "société BEL-JA SARL Import/Export négoce",
        "STE LABOSUD - MARRAKECH",
        "MI - BAND TRAVAUX SARL",
        "B2G - STRUCTURE",
        "INGENIERIE DES MATERIAUX ET SOLS - IMASOLAB",
        "STE BEN DAWD INVEST ET NEGOCE SARL",
        "STE TRAVAUX PUBLIC ET TRANSPORT RAPIDO SARL",
        "218 LABS",
        "3 STD",
        "24 POWER SARL AU",
        "GROUPE ACHGHAL 2AMJ",
        "Sté. SICAT.RA:sarl",
        "Société : NEXUS TERRA ADVISORY SARL AU",
        "SANOFI-AVENTIS MAROC",
    ],
)
def test_parse_consortium_does_not_split_single_companies(raw: str) -> None:
    res = parse_consortium(raw)
    assert res.is_consortium is False, f"Unexpected split for {raw!r}: {res}"
    assert len(res.members) == 1


def test_parse_consortium_extracts_mandataire() -> None:
    res = parse_consortium("GROUPEMENT CONJOINT ETAFAT (mandataire) / PARERA")
    assert res.is_consortium is True
    assert res.members == ["ETAFAT", "PARERA"]
    assert res.mandataire == "ETAFAT"

    # Real prod #250: 4 hyphen-separated parts, unclosed "(", guillemets, duplicate "Mandataire ETAFAT"
    res250 = parse_consortium(
        "Groupement conjoint (ETAFAT-GROUPE PAPERA-CONSULTING ENGINEERING DEVELOPMENT« ETAFAT INGENIERIE »-Mandataire ETAFAT"
    )
    assert res250.is_consortium is True
    assert res250.mandataire == "ETAFAT"
    assert res250.members == [
        "ETAFAT",
        "GROUPE PAPERA",
        "CONSULTING ENGINEERING DEVELOPMENT ETAFAT INGENIERIE",
    ]

    # Balanced paren closing right before OCR guillemet (second prod #250 lot)
    res250b = parse_consortium(
        "Groupement conjoint (ETAFAT-GROUPE PAPERA-CONSULTING ENGINEERING DEVELOPMENT) << ETAFAT INGENIERIE"
    )
    assert res250b.is_consortium is True
    assert ")" not in res250b.members[2]
    assert res250b.members[2] == "CONSULTING ENGINEERING DEVELOPMENT ETAFAT INGENIERIE"


def test_split_multi_lot_summary_strips_lot_numbers_only_in_summary() -> None:
    assert split_multi_lot_summary("1 AGENTIS / 3 AGENTIS / 5 STERIFIL / 11 MEDICALEX") == [
        "AGENTIS",
        "STERIFIL",
        "MEDICALEX",
    ]
    # Standalone digit-prefixed company MUST stay untouched
    assert split_multi_lot_summary("218 LABS") == ["218 LABS"]
    assert split_multi_lot_summary("3 STD") == ["3 STD"]
    assert split_multi_lot_summary("SIMTIA SARL/AU") == ["SIMTIA SARL/AU"]


def test_company_group_key_order_independent_for_abbreviated_groupements() -> None:
    assert company_group_key("GPT : NOVAQUA / TSOR") == company_group_key("Gpt : TSOR / NOVAQUA")
    assert company_group_key("GROUPEMENT STE ROUANDI ET ALEQ") == company_group_key("Groupement ALEQ / ROUANDI")
    assert company_group_key("GROUPEMENT : BET2A SARL & STE ENIGMA CONSULTING") == company_group_key(
        "Groupement ENIGMA CONSULTING / BET2A"
    )
    assert company_group_key("218 LABS") == "218labs"
    assert company_group_key("SIMTIA SARL/AU") == "simtia"
    assert company_group_key("STE LABOSUD - MARRAKECH") == "labosud"
