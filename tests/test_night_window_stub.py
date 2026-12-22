"""
test_night_window_stub.py -- US-133 pinned test for the test suntime stub.

STATUS: new (US-133)
THREAD SAFETY: single-threaded (pytest fixtures are single-threaded)

INPUTS:
    - Env vars: FARMSURV_FARM_LAT, FARMSURV_FARM_LON (set by the test)

OUTPUTS:
    - Asserts is_night_at_edt returns real bools with a deterministic
      stub Sun (sunset 18:00 UTC, sunrise 06:00 UTC next day).

DOES NOT DO:
    - Make live network calls
    - Depend on the operator .env or the real suntime package
"""

from __future__ import annotations

from datetime import UTC, datetime


def test_is_night_at_edt_returns_bool_with_test_stub(
    monkeypatch,
) -> None:
    """US-133: is_night_at_edt returns a real bool with the test suntime stub.

    The stub Sun returns fixed tz-aware datetimes (sunset 18:00 UTC, sunrise
    06:00 UTC on the given calendar date, converted into time_zone -- same
    date semantics as the real suntime get_sunrise_time(at_date)) so the
    night-window comparison is datetime-vs-datetime, never
    datetime-vs-MagicMock (TypeError: '>=' not supported between datetime
    and MagicMock).
    """
    import infra.time_of_day as tod

    class _StubSun:
        def __init__(self, lat, lon):
            self.lat = lat
            self.lon = lon

        def _date(self, at_date, time_zone):
            if at_date is None:
                at_date = datetime.now(time_zone)
            if at_date.tzinfo is None:
                at_date = at_date.replace(tzinfo=UTC)
            return at_date.date()

        def get_sunset_time(self, at_date=None, time_zone=UTC):
            d = self._date(at_date, time_zone)
            return datetime(d.year, d.month, d.day, 18, 0, tzinfo=UTC).astimezone(time_zone)

        def get_sunrise_time(self, at_date=None, time_zone=UTC):
            d = self._date(at_date, time_zone)
            return datetime(d.year, d.month, d.day, 6, 0, tzinfo=UTC).astimezone(time_zone)

    monkeypatch.setenv("FARMSURV_FARM_LAT", "44.9778")
    monkeypatch.setenv("FARMSURV_FARM_LON", "-93.2650")
    monkeypatch.delenv("FARMSURV_NIGHT_TWILIGHT_BUFFER_MIN", raising=False)
    monkeypatch.delenv("FARMSURV_FARM_TIMEZONE", raising=False)
    monkeypatch.setattr(tod, "Sun", _StubSun)

    noon = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    night = datetime(2026, 12, 21, 19, 0, tzinfo=UTC)
    early = datetime(2026, 12, 21, 1, 0, tzinfo=UTC)

    day_result = tod.is_night_at_edt(noon)
    night_result = tod.is_night_at_edt(night)
    early_result = tod.is_night_at_edt(early)

    assert isinstance(day_result, bool) and day_result is False
    assert isinstance(night_result, bool) and night_result is True
    assert isinstance(early_result, bool) and early_result is True
