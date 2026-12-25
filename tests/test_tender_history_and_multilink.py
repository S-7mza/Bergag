from datetime import date, datetime, timezone
from types import SimpleNamespace

from src.api.routes.attachments import (
    _build_related_toks,
    assemble_tender_history_payload,
    enrich_related_tenders_with_outcomes,
)
from src.scraper.parser import parse_detail_page


def test_parse_detail_page_preserves_primary_cps_and_captures_annulation_link():
    html = """
    <html><body>
      <a href="/bdc/entreprise/consultation/download/annulation/429387/57490064">Avis d'annulation</a>
      <a href="/bdc/entreprise/consultation/download/429387/57485365">Télécharger le dossier</a>
      <a href="/bdc/entreprise/consultation/download/429387/57485365">Doublon</a>
    </body></html>
    """
    parsed = parse_detail_page(html, portal_id=429387)
    assert parsed["attachment_url"] == "/bdc/entreprise/consultation/download/429387/57485365"
    assert parsed["annulation_url"] == "/bdc/entreprise/consultation/download/annulation/429387/57490064"
    assert parsed["attachment_available"] is True
    assert len(parsed["attachment_links"]) == 2
    kinds = {x["kind"] for x in parsed["attachment_links"]}
    assert kinds == {"avis_cps", "annulation"}


def test_assemble_tender_history_surfaces_annulation_tz_flag_and_outcome():
    changes = [
        SimpleNamespace(
            field_name="attachment_url",
            old_value="/bdc/entreprise/consultation/download/429387/57485365",
            new_value="/bdc/entreprise/consultation/download/annulation/429387/57490064",
            detected_at=datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc),
        ),
        SimpleNamespace(
            field_name="deadline_at",
            old_value="2026-12-10T09:00:00+00:00",
            new_value="2026-12-10T10:00:00+00:00",
            detected_at=datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc),
        ),
        SimpleNamespace(
            field_name="deadline_at",
            old_value="2026-12-10T10:00:00+00:00",
            new_value="2026-12-15T10:00:00+00:00",
            detected_at=datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
        ),
        SimpleNamespace(
            field_name="line_item_count",
            old_value="3",
            new_value="5",
            detected_at=datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc),
        ),
    ]
    outcome = SimpleNamespace(
        outcome_status="annule",
        cancellation_reason="Erreur matérielle sur le bordereau",
        superseded_by_portal_id=430111,
        check_source="tgr_portal",
        last_checked_at=datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc),
    )
    payload = assemble_tender_history_payload(
        portal_id=429387,
        source_type="bdc",
        current_attachment_url="/bdc/entreprise/consultation/download/annulation/429387/57490064",
        change_rows=changes,
        outcome_row=outcome,
        related_tenders=[],
    )
    assert payload["has_updates"] is True
    assert payload["has_annulation_doc"] is True
    assert payload["minor_tz_count"] == 1
    assert len(payload["documents"]) == 2
    assert payload["documents"][0]["kind"] == "annulation"
    assert payload["documents"][1]["kind"] == "avis_cps"
    assert "initial" in payload["documents"][1]["label"]
    assert payload["outcome"]["superseded_by_portal_id"] == 430111
    assert payload["changes"][1]["is_minor_tz_shift"] is True
    assert "reportée (+5j)" in payload["changes"][2]["label"]


def test_assemble_tender_history_hidden_when_clean_single_doc():
    payload = assemble_tender_history_payload(
        portal_id=435000,
        source_type="bdc",
        current_attachment_url="/bdc/entreprise/consultation/download/435000/12345",
        change_rows=[],
        outcome_row=None,
        related_tenders=[],
    )
    assert payload["has_updates"] is False
    assert payload["has_annulation_doc"] is False
    assert len(payload["documents"]) == 1


def test_build_related_toks_strips_buyer_and_accents():
    buyer = _build_related_toks("Commune rurale de BNI OULID")
    t1 = _build_related_toks("ACQUISITION D’UNE TRACTOPELLE CAT 426 -07", buyer)
    t2 = _build_related_toks("acquisition d'une tractopelle Cat 426 -07 Commune Bni Oulid", buyer)
    assert t1 == t2 == {"426", "cat", "tractopelle"}


def test_enrich_related_tenders_covers_ttc_ht_multilot_placeholder_and_outcomes():
    base = [
        {"portal_id": 10000978118, "reference": "08/2026/ADA/CC", "title": "Communication ADA", "status": "awarded", "date_label": "04/12/2026"},
        {"portal_id": 10000978119, "reference": "09/2026", "title": "HT Only AO", "status": "awarded", "date_label": "04/12/2026"},
        {"portal_id": 10000978120, "reference": "10/2026", "title": "Multi-lot AO", "status": "awarded", "date_label": "04/12/2026"},
        {"portal_id": 10000978121, "reference": "11/2026", "title": "Placeholder AO", "status": "awarded", "date_label": "04/12/2026"},
        {"portal_id": 10000978122, "reference": "12/2026", "title": "Cancelled AO", "status": "closed", "date_label": "04/12/2026"},
        {"portal_id": 10000978123, "reference": "13/2026", "title": "Open AO", "status": "active", "date_label": "20/12/2026"},
    ]
    awards_by_tid = {
        10000978118: SimpleNamespace(status="Attribué", winner_name="EDITIONS HAMMOUCH", amount_ttc=712830.0, extraction_method="jal_llm_vision", published_at=datetime(2026, 2, 17, tzinfo=timezone.utc)),
        10000978119: SimpleNamespace(status="Attribué", winner_name="STE BETA", amount_ttc=0.0, extraction_method="jal_llm_vision", published_at=datetime(2026, 3, 10, tzinfo=timezone.utc)),
        10000978121: SimpleNamespace(status="Attribué", winner_name="Attribué (Voir Avis AO)", amount_ttc=0.0, extraction_method=None, published_at=None),
    }
    outcomes_by_tid = {
        10000978122: SimpleNamespace(outcome_status="annule", cancellation_reason="Vice de procédure", superseded_by_portal_id=None, awarded_at=None),
    }
    jal_by_tid = {
        10000978118: SimpleNamespace(outcome="attribue", tax_basis="ttc", amount_mad=712830.0, award_date=date(2026, 2, 17), opening_date=date(2026, 1, 13), raw_json={}),
        10000978119: SimpleNamespace(outcome="attribue", tax_basis="ht", amount_mad=600000.0, award_date=date(2026, 3, 10), opening_date=date(2026, 2, 20), raw_json={}),
    }
    lots_by_tid = {
        10000978120: [
            SimpleNamespace(lot_status="attribue", amount_mad=500000.0, tax_basis="ttc", winner_name="A"),
            SimpleNamespace(lot_status="attribue", amount_mad=750000.0, tax_basis="ttc", winner_name="B"),
        ],
    }

    res = enrich_related_tenders_with_outcomes(
        base,
        awards_by_tid=awards_by_tid,
        outcomes_by_tid=outcomes_by_tid,
        jal_by_tid=jal_by_tid,
        lots_by_tid=lots_by_tid,
    )
    by_id = {x["portal_id"]: x for x in res}

    assert by_id[10000978118]["outcome_label"] == "Attribué"
    assert by_id[10000978118]["date_label"] == "17/02/2026"
    assert by_id[10000978118]["outcome_summary"] == "712 830 DH TTC · EDITIONS HAMMOUCH"

    assert by_id[10000978119]["outcome_summary"] == "600 000 DH HT · STE BETA"
    assert by_id[10000978120]["outcome_summary"] == "2 lots · 1 250 000 DH TTC"
    assert by_id[10000978121]["outcome_summary"] == "Montant & titulaire non extraits"
    assert by_id[10000978122]["outcome_label"] == "Annulé"
    assert by_id[10000978122]["outcome_summary"] == "Vice de procédure"
    assert by_id[10000978123]["outcome_label"] == "En cours"
    assert by_id[10000978123]["outcome_summary"] is None
