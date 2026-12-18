"""Reject empty or padded discover filters before reaching GitHub (#653)."""

import pytest

from taken import cli, discover, graphql
from taken.mcp_server import discover_candidates


@pytest.fixture
def no_discover_io(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("Invalid filters must not reach discovery or authentication")

    monkeypatch.setattr(cli, "_run_with_stats", fail)
    monkeypatch.setattr(discover, "discover", fail)
    monkeypatch.setattr(graphql, "fetch_mode", fail)


@pytest.mark.parametrize("field", ["label", "language"])
@pytest.mark.parametrize("value", ["", "  ", " padded "])
def test_cli_rejects_invalid_discover_filter(field, value, no_discover_io, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--discover", f"--{field}", value])
    assert exc.value.code == 3
    assert f"argument --{field}: {field} must not" in capsys.readouterr().err


@pytest.mark.parametrize("field", ["label", "language"])
@pytest.mark.parametrize("value", ["", "  ", " padded "])
def test_mcp_rejects_invalid_discover_filter(field, value, no_discover_io):
    payload = discover_candidates(**{field: value})
    assert "results" not in payload
    assert f"{field} must not" in payload["error"]
