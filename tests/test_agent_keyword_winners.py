"""Offline unit tests for query_radar_data(view='keyword_winners') deduplication & filtering."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

import pytest

from src.engine.agent.unified_tools import (
    QueryRadarDataArgs,
    _extract_keyword_winner_terms,
    _term_matches_title,
    tool_query_radar_data,
)


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    """Minimal AsyncSession double matching `tool_query_radar_data(view='keyword_winners')`."""

    def __init__(self, award_rows, alias_rows):
        self._award_rows = award_rows
        self._alias_rows = alias_rows

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    async def execute(self, stmt, *args, **kwargs):
        sql = str(stmt).lower()
        if "company_aliases" in sql:
            return _FakeResult(self._alias_rows)
        return _FakeResult(self._award_rows)


def test_extract_keyword_winner_terms_strips_filler_and_expands_license():
    terms = _extract_keyword_winner_terms(
        "give me from the database the list of companies selling licences like claude, gemini and chatgpt"
    )
    assert "claude" in terms
    assert "gemini" in terms
    assert "chatgpt" in terms
    assert "licence" in terms and "license" in terms and "licenses" in terms
    for noise in ("companies", "selling", "list", "database", "from", "like", "give"):
        assert noise not in terms


def test_term_matches_title_uses_word_boundaries():
    assert _term_matches_title("Abonnement Claude Pro IA 12 mois", ["ia"]) is True
    assert _term_matches_title("Travaux de matériaux divers", ["ia", "ai"]) is False
    assert _term_matches_title("Mairie et affaires courantes", ["ai"]) is False
    assert _term_matches_title("Location licences Office 365", ["office 365"]) is True
    assert _term_matches_title("Gardiennage 365 jours par an", ["office 365"]) is False


def test_extract_keyword_winner_terms_keeps_compound_products_and_drops_bare_digits():
    assert _extract_keyword_winner_terms("office 365") == ["office 365"]
    assert _extract_keyword_winner_terms("microsoft 365 and power bi 2026") == ["microsoft 365", "power bi"]
    from src.engine.agent.orchestrator import _is_keyword_winners_query
    darija_q = "chkoun homa l'charikat li rab7o sfa9at dyal Claude w ChatGPT w Gemini, w ch7al volume dyalhom?"
    assert _is_keyword_winners_query(darija_q) is True
    assert _extract_keyword_winner_terms(darija_q) == ["claude", "chatgpt", "gemini"]


@pytest.mark.asyncio
async def test_keyword_winners_merges_company_variants_and_duplicate_rows():
    award_rows = [
        # WARNA variants -> MUST merge into 1 company (176,300 DH, 3 awards)
        (uuid.uuid4(), "haca:1/2026:2026", "STE WARNA", "Location de logiciels ChatGPT Business et WatchGuard", 149900, datetime(2026, 7, 17, tzinfo=timezone.utc)),
        (uuid.uuid4(), "haca:2/2026:2026", "WARNA", "Abonnement ChatGPT Business Standard", 16400, datetime(2026, 12, 9, tzinfo=timezone.utc)),
        (uuid.uuid4(), "haca:3/2026:2026", "WARNA", "Abonnement logiciel Claude", 10000, datetime(2026, 12, 1, tzinfo=timezone.utc)),
        # Exact duplicate contract row under another spelling -> MUST count once
        (uuid.uuid4(), "haca:3/2026:2026", "STE WARNA SARL", "Abonnement logiciel Claude", 10000, datetime(2026, 12, 1, tzinfo=timezone.utc)),
        # ECS INFORMATIQUE 3 variants -> MUST merge into 1 company (14,305,969 DH, 3 awards)
        (uuid.uuid4(), "mte:10/2026:2026", "ECS INFORMATIQUE", "Location de licences logicielles", 7357244, datetime(2026, 11, 26, tzinfo=timezone.utc)),
        (uuid.uuid4(), "dde:11/2026:2026", "Sté ECS INFORMATIQUE", "Location des licences d'utilisation des logiciels", 3998321, datetime(2026, 9, 2, tzinfo=timezone.utc)),
        (uuid.uuid4(), "min:12/2026:2026", "STE ECS INFORMATIQUE SARL", "Location licences Office 365", 2950404, datetime(2026, 5, 18, tzinfo=timezone.utc)),
        # CASANET variants -> MUST merge into 1 company (5,401,816 DH, 2 awards)
        (uuid.uuid4(), "casa:1/2026:2026", "CASANET", "Réabonnement licence MS Project Plan3", 5344989, datetime(2026, 12, 4, tzinfo=timezone.utc)),
        (uuid.uuid4(), "casa:2/2026:2026", "CASANET S A", "Achat de licence ChatGPT Enterprise", 56827, datetime(2026, 12, 10, tzinfo=timezone.utc)),
        # Corrupted/placeholder winners -> MUST be excluded
        (uuid.uuid4(), "bad:1/2026:2026", "L’offre financière économiquement la plus avantageuse", "Renouvellement des licences plateforme sauvegarde", 3900504, datetime(2026, 12, 3, tzinfo=timezone.utc)),
        (uuid.uuid4(), "bad:2/2026:2026", "Infructueux", "Abonnement Claude Pro", 20000, datetime(2026, 12, 3, tzinfo=timezone.utc)),
        # Non-matching title (must be filtered out on SQLite Python-side word boundary)
        (uuid.uuid4(), "noise:1/2026:2026", "SOME BTP CO", "Travaux de matériaux divers", 500000, datetime(2026, 12, 3, tzinfo=timezone.utc)),
        # Alias registry merge
        (uuid.uuid4(), "hcp:1/2026:2026", "AREA PROTECTED", "Acquisition de licences Claude Team", 120000, datetime(2026, 10, 19, tzinfo=timezone.utc)),
        (uuid.uuid4(), "hcp:2/2026:2026", "AREA2", "Licence Claude Pro", 30000, datetime(2026, 11, 1, tzinfo=timezone.utc)),
    ]
    alias_rows = [("area2", "areaprotected", "AREA PROTECTED")]
    session = _FakeSession(award_rows, alias_rows)
    ctx = SimpleNamespace(session=session, radar_context=None, retrieved_source_refs=set())

    res = await tool_query_radar_data(
        ctx,
        QueryRadarDataArgs(view="keyword_winners", query="claude chatgpt licence", limit=20),
    )

    assert res["found"] is True
    assert res["unique_companies_count"] == 4, res["winners"]
    assert res["duplicates_merged"] == 1
    assert res["deduplicated_awards_count"] == 10
    assert res["name_variants_merged"] >= 4
    by_name = {w["company_name"]: w for w in res["winners"]}
    assert by_name["ECS INFORMATIQUE"]["award_count"] == 3
    assert by_name["ECS INFORMATIQUE"]["total_amount_ttc"] == 14305969.0
    assert by_name["CASANET"]["award_count"] == 2
    assert by_name["CASANET"]["total_amount_ttc"] == 5401816.0
    assert by_name["WARNA"]["award_count"] == 3
    assert by_name["WARNA"]["total_amount_ttc"] == 176300.0
    assert by_name["AREA PROTECTED"]["award_count"] == 2
    assert by_name["AREA PROTECTED"]["total_amount_ttc"] == 150000.0
    assert all("avantageuse" not in w["company_name"].lower() for w in res["winners"])
    assert all("infructueux" not in w["company_name"].lower() for w in res["winners"])
