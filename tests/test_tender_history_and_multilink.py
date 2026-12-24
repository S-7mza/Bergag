from datetime import datetime, timezone
from types import SimpleNamespace

from src.api.routes.attachments import _build_related_toks, assemble_tender_history_payload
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
