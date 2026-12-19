"""Web console request-budget meter and pre-run warning (#221).

docs/console/py/webshim.py imports cleanly under CPython, so these tests
drive it with `_http_get` stubbed: no browser, no network. The fixture
sandboxes webshim's synthetic `taken` package so it cannot leak into the
rest of the test session.
"""

import json
import os
import sys
import time

import pytest

SHIM_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "docs", "console", "py"))


@pytest.fixture
def webshim():
    import importlib.util

    saved = {
        key: sys.modules[key] for key in ("taken", "taken.verdict", "checks") if key in sys.modules
    }
    for key in ("taken", "taken.verdict", "checks"):
        sys.modules.pop(key, None)
    sys.path.insert(0, SHIM_DIR)
    try:
        spec = importlib.util.spec_from_file_location(
            "webshim", os.path.join(SHIM_DIR, "webshim.py")
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["webshim"] = mod
        spec.loader.exec_module(mod)
        yield mod
    finally:
        sys.path.remove(SHIM_DIR)
        for key in ("webshim", "taken", "taken.verdict", "checks"):
            sys.modules.pop(key, None)
        sys.modules.update(saved)


def rate(limit=60, remaining=50, reset=None):
    return {
        "limit": limit,
        "remaining": remaining,
        "reset": reset if reset is not None else int(time.time()) + 1800,
    }


def stub_http(monkeypatch, shim, responses, calls=None):
    """responses maps a URL substring to (status, body, rate)."""

    def fake_get(url):
        if calls is not None:
            calls.append(url)
        for part, response in responses.items():
            if part in url:
                status, body, rate_info = response
                return status, json.dumps(body), rate_info
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(shim, "_http_get", fake_get)


def state(shim):
    return json.loads(shim.budget_state())


def test_budget_unknown_until_github_answers(webshim):
    assert state(webshim) == {"limit": None, "remaining": None, "reset": None}


def test_rate_from_headers_reads_github_headers(webshim):
    headers = {"X-RateLimit-Limit": "60", "X-RateLimit-Remaining": "41", "X-RateLimit-Reset": "99"}
    assert webshim._rate_from_headers(headers.get) == {"limit": 60, "remaining": 41, "reset": 99}


def test_rate_from_headers_without_headers_is_none(webshim):
    # The browser returns null for a header it can't read.
    assert webshim._rate_from_headers(lambda name: None) is None


def test_rate_from_headers_survives_a_throwing_getter(webshim):
    # Under Pyodide a JS-side throw arrives as a JsException, not a TypeError.
    def get_header(name):
        raise RuntimeError("getResponseHeader failed")

    assert webshim._rate_from_headers(get_header) is None


def test_core_response_updates_the_meter(monkeypatch, webshim):
    stub_http(monkeypatch, webshim, {"repos/octo/repo": (200, {}, rate(remaining=41))})
    webshim._web_gh_api("repos/octo/repo")
    assert state(webshim)["remaining"] == 41
    assert state(webshim)["limit"] == 60


def test_search_response_leaves_the_meter_alone(monkeypatch, webshim):
    # Search has its own small bucket; its headers would make the core
    # meter jump to 10 per minute.
    stub_http(
        monkeypatch,
        webshim,
        {
            "repos/octo/repo": (200, {}, rate(remaining=41)),
            "search/issues": (200, {"items": []}, rate(limit=10, remaining=9)),
        },
    )
    webshim._web_gh_api("repos/octo/repo")
    webshim._web_gh_api("search/issues", {"q": "x"})
    assert state(webshim)["remaining"] == 41
    assert state(webshim)["limit"] == 60


def test_refresh_budget_reads_core_from_rate_limit(monkeypatch, webshim):
    body = {
        "resources": {
            "core": {"limit": 60, "remaining": 37, "reset": 2000000000},
            "search": {"limit": 10, "remaining": 10, "reset": 2000000000},
        }
    }
    stub_http(monkeypatch, webshim, {"/rate_limit": (200, body, None)})
    assert json.loads(webshim.refresh_budget()) == {
        "limit": 60,
        "remaining": 37,
        "reset": 2000000000,
    }


def test_refresh_budget_failure_keeps_meter_unknown(monkeypatch, webshim):
    stub_http(monkeypatch, webshim, {"/rate_limit": (500, {}, None)})
    assert json.loads(webshim.refresh_budget())["remaining"] is None


def test_budget_after_reset_reads_full(monkeypatch, webshim):
    stub_http(monkeypatch, webshim, {"repos/octo/repo": (200, {}, rate(remaining=3, reset=1))})
    webshim._web_gh_api("repos/octo/repo")
    assert state(webshim) == {"limit": 60, "remaining": 60, "reset": None}


def set_remaining(monkeypatch, shim, remaining):
    stub_http(monkeypatch, shim, {"repos/octo/repo": (200, {}, rate(remaining=remaining))})
    shim._web_gh_api("repos/octo/repo")


def test_scan_over_budget_warns_and_still_runs(monkeypatch, webshim):
    set_remaining(monkeypatch, webshim, 20)
    scans = []
    monkeypatch.setattr(webshim, "run_repo_scan", lambda *args: scans.append(args) or "scan output")
    out = webshim.run_command("taken octo/repo")
    assert scans, "the scan must still run"
    first, _, rest = out.partition("\n")
    assert first.startswith("note: this run may need about 41 requests and 20 are left")
    assert "resets in" in first
    assert "--limit 2" in first
    assert rest.strip() == "scan output"


def test_discover_over_budget_suggests_smaller_limit(monkeypatch, webshim):
    set_remaining(monkeypatch, webshim, 10)
    monkeypatch.setattr(webshim, "run_discover_web", lambda *args: "discover output")
    out = webshim.run_command("taken --discover --limit 3")
    assert out.startswith("note: this run may need about 27 requests and 10 are left")
    assert "--limit 1" in out.splitlines()[0]
    assert out.endswith("discover output")


def test_single_check_over_budget_has_no_smaller_scope(monkeypatch, webshim):
    set_remaining(monkeypatch, webshim, 5)
    monkeypatch.setattr(webshim.checks, "run_checks", lambda *a, **k: {})
    monkeypatch.setattr(webshim, "decide", lambda findings: ("GO", []))
    monkeypatch.setattr(webshim, "format_human", lambda *a: "check output")
    out = webshim.run_command("taken octo/repo#7")
    first = out.splitlines()[0]
    assert first.startswith("note: this run may need about 8 requests and 5 are left")
    assert "try" not in first
    assert out.endswith("check output")


def test_within_budget_prints_no_note(monkeypatch, webshim):
    set_remaining(monkeypatch, webshim, 59)
    monkeypatch.setattr(webshim, "run_repo_scan", lambda *args: "scan output")
    assert webshim.run_command("taken octo/repo --limit 3") == "scan output"


def test_unknown_budget_prints_no_note(monkeypatch, webshim):
    monkeypatch.setattr(webshim, "run_repo_scan", lambda *args: "scan output")
    assert webshim.run_command("taken octo/repo") == "scan output"


def test_offline_commands_print_no_note(monkeypatch, webshim):
    set_remaining(monkeypatch, webshim, 0)
    assert not webshim.run_command("taken --version").startswith("note:")
    assert not webshim.run_command("taken --help").startswith("note:")


def test_spent_budget_points_at_the_cli(monkeypatch, webshim):
    set_remaining(monkeypatch, webshim, 0)
    monkeypatch.setattr(webshim, "run_repo_scan", lambda *args: "scan output")
    out = webshim.run_command("taken octo/repo")
    first = out.splitlines()[0]
    assert first.startswith("note: the 60/hour visitor budget is spent")
    assert "gh auth login" in first
    assert out.endswith("scan output")


def test_spent_note_not_repeated_over_rate_limit_error(monkeypatch, webshim):
    stub_http(monkeypatch, webshim, {"repos/octo/repo": (403, {}, rate(remaining=0))})
    with pytest.raises(webshim.checks.TakenError):
        webshim._web_gh_api("repos/octo/repo")
    out = webshim.run_command("taken octo/repo#7")
    assert out.startswith("error: GitHub API rate limit reached")
    assert out.count("gh auth login") == 1


def test_rate_limited_error_gives_reset_and_cli(monkeypatch, webshim):
    stub_http(monkeypatch, webshim, {"repos/octo/repo": (403, {}, rate(remaining=0))})
    with pytest.raises(webshim.checks.TakenError) as excinfo:
        webshim._web_gh_api("repos/octo/repo")
    message = str(excinfo.value)
    assert message.startswith("GitHub API rate limit reached (60/hour for visitors without login)")
    assert "resets in" in message
    assert "gh auth login" in message
    assert state(webshim)["remaining"] == 0


@pytest.mark.parametrize(
    "body",
    ["<html>busy</html>", "[" * 100_000 + "]" * 100_000],
    ids=["html", "too-deep"],
)
def test_body_that_is_not_json_is_a_taken_error(monkeypatch, webshim, body):
    monkeypatch.setattr(webshim, "_http_get", lambda url: (200, body, None))
    with pytest.raises(webshim.checks.TakenError, match="was not JSON"):
        webshim._web_gh_api("repos/octo/repo")
    out = webshim.run_command("taken octo/repo#7")
    assert out.startswith("error: GitHub API response for repos/octo/repo")
