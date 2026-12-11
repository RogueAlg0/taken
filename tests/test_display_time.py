"""Absolute timestamps in human output: local timezone, --utc override (#115)."""

from datetime import datetime, timedelta, timezone

import pytest

from taken import checks, graphql, transport
from taken.cli import build_parser

# 2030-01-01 00:00 UTC.
EPOCH = 1893456000
RESET = datetime(2030, 1, 1, tzinfo=timezone.utc)


def test_display_time_uses_the_local_zone(local_tz_minus_6):
    assert checks.display_time(RESET) == "2029-12-31 18:00 UTC-06:00"


def test_display_time_utc_override(local_tz_minus_6, monkeypatch):
    monkeypatch.setattr(checks, "_DISPLAY_UTC", True)
    assert checks.display_time(RESET) == "2030-01-01 00:00 UTC"


@pytest.mark.parametrize(
    ("offset", "expected"),
    [
        (timedelta(0), "2030-01-01 00:00 UTC"),
        (timedelta(hours=5, minutes=30), "2030-01-01 05:30 UTC+05:30"),
        (timedelta(hours=-9, minutes=-30), "2029-12-31 14:30 UTC-09:30"),
    ],
)
def test_display_time_always_names_the_offset(monkeypatch, offset, expected):
    monkeypatch.setattr(checks, "_display_tz", lambda: timezone(offset))
    assert checks.display_time(RESET) == expected


def test_display_epoch_rejects_bad_values():
    assert checks.display_epoch("soon") is None
    assert checks.display_epoch(10**20) is None


def test_rest_rate_limit_message_shows_local_time(local_tz_minus_6):
    msg = checks._http_rate_limit_message("repos/o/r", reset_epoch=EPOCH)
    assert "Rate limit resets 2029-12-31 18:00 UTC-06:00." in msg


def test_graphql_rate_limit_message_shows_local_time(local_tz_minus_6, monkeypatch):
    def limited(query, variables=None, timeout=60.0):
        raise transport.TransportRateLimited(EPOCH)

    monkeypatch.setattr(transport, "api_graphql", limited)
    with pytest.raises(checks.RateLimitError) as exc:
        graphql._fetch_via_httpx_transport("query Q { x }", {})
    assert "(resets at 2029-12-31 18:00 UTC-06:00)" in str(exc.value)


def test_debug_json_reset_keeps_an_explicit_utc_offset(local_tz_minus_6, monkeypatch):
    """Machine output never turns into a bare local string, flag or not."""
    for utc in (False, True):
        monkeypatch.setattr(checks, "_DISPLAY_UTC", utc)
        assert checks._rate_limit_epoch_to_iso(EPOCH) == "2030-01-01T00:00:00+00:00"


def test_utc_flag_parses():
    parser = build_parser()
    assert parser.parse_args([]).utc is False
    assert parser.parse_args(["--utc"]).utc is True
