from datetime import datetime, timezone

from src.engine.dedicated_risk import compute_business_hours
from src.ingestion.ao.service import AoIngestionService
from src.ingestion.ao.spider import _parse_ao_deadline
from src.scraper.parser import parse_date


def test_parse_date_supports_with_and_without_time_and_rejects_invalid():
    assert parse_date("27/11/2026 14:00") == "2026-11-27T14:00:00+01:00"
    assert parse_date("16 mars 2027 à 14:00") == "2027-03-16T14:00:00+01:00"
    assert parse_date("27/11/2026") == "2026-11-27T00:00:00+01:00"
    assert parse_date("31 déc. 2026") == "2026-12-31T00:00:00+01:00"
    assert parse_date("32/13/2026 10:00") is None


def test_parse_ao_deadline_always_returns_aware_datetime():
    dt_num = _parse_ao_deadline("20/12/2026 10:00")
    assert isinstance(dt_num, datetime)
    assert dt_num.tzinfo is not None
    assert (dt_num.year, dt_num.month, dt_num.day, dt_num.hour) == (2026, 12, 20, 10)

    dt_fr = _parse_ao_deadline("16 mars 2027 14:30")
    assert isinstance(dt_fr, datetime)
    assert dt_fr.tzinfo is not None
    assert (dt_fr.year, dt_fr.month, dt_fr.day, dt_fr.hour, dt_fr.minute) == (2027, 3, 16, 14, 30)

    assert _parse_ao_deadline("") is None


def test_ao_service_coerce_utc_dt_handles_iso_string_and_naive_datetime():
    fallback = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    from_str = AoIngestionService._coerce_utc_dt("2026-12-20T10:00:00+01:00", fallback)
    assert from_str == datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)

    from_naive = AoIngestionService._coerce_utc_dt(datetime(2026, 12, 20, 9, 0), fallback)
    assert from_naive == datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)

    assert AoIngestionService._coerce_utc_dt("not-a-date", fallback) == fallback


def test_compute_business_hours_normalizes_mixed_naive_and_utc_datetimes():
    # Naive 08:30 Morocco == 07:30 UTC; 15:30 UTC == 16:30 Morocco -> 8.0 working hours
    pub_naive_local = datetime(2026, 12, 7, 8, 30)
    dl_aware_utc = datetime(2026, 12, 7, 15, 30, tzinfo=timezone.utc)
    assert compute_business_hours(pub_naive_local, dl_aware_utc) == 8.0
