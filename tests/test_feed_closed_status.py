from pathlib import Path


def test_feed_allows_closed_and_awarded_tenders_in_closed_and_search_modes():
    src = Path("src/api/routes/feed.py").read_text(encoding="utf-8")

    # Fast DB path must NOT hardcode Tender.status == "active" for status_filter == "closed"
    assert 'if status_filter == "closed":\n            status_cond = Tender.status.in_(["active", "closed", "awarded"])' in src
    assert 'elif status_filter == "cancelled":\n            status_cond = Tender.status.in_(["annule", "cancelled", "withdrawn", "infructueux"])' in src

    # Fallback SQL path must also include closed & awarded for closed tab and non-open search
    assert 'if status_filter == "closed":\n                    stmt = stmt.where(Tender.status.in_(["active", "closed", "awarded"]))' in src
    assert 'if has_search and not is_open_only_q:\n                        stmt = stmt.where(Tender.status.in_(["active", "closed", "awarded"]))' in src
