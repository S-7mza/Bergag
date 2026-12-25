from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from src.engine.dossier_followup import _serialize_outcome


def test_serialize_outcome_marks_placeholder_winners_as_not_named():
    for raw in (
        None,
        "",
        "—",
        "Néant",
        "Attribué (Voir Avis AO)",
        "Infructueux (Voir Avis AO)",
        "Annulé (Voir Avis AO)",
        "Offre retenue",
    ):
        aw = SimpleNamespace(
            status="Attribué",
            extraction_method=None,
            winner_name=raw,
            amount_ttc=None,
            devis_received_count=None,
            published_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
        )
        out = _serialize_outcome(None, tender=None, award=aw)
        assert out["is_named_winner"] is False, f"Expected False for {raw!r}"


def test_serialize_outcome_marks_real_company_as_named():
    aw = SimpleNamespace(
        status="Attribué",
        extraction_method="jal_llm_vision",
        winner_name="STE AMALIA DES ETOILES D'OR",
        amount_ttc=14400.0,
        devis_received_count=23,
        published_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
    )
    out = _serialize_outcome(None, tender=None, award=aw)
    assert out["is_named_winner"] is True
    assert out["winner_name"] == "STE AMALIA DES ETOILES D'OR"


def test_attribution_banner_guards_concurrent_links_and_strips_punctuation():
    html = Path("src/api/templates/partials/offer_attribution_banner.html").read_text(encoding="utf-8")
    assert "isNamedWinnerObj(tender.outcome)" in html
    assert "isNamedWinnerObj(lot)" in html
    assert "similarSearchQuery(tender.title)" in html
    assert "&quot;" not in html.split("class=\"mt-2.5")[0]
    assert "Nom non encore extrait" in html
