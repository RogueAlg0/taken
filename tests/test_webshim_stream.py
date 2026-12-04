"""Web console streams scan and discover output as each check lands (#220).

pyconsole.js pulls one chunk at a time with webshim.start_command() /
webshim.next_chunk() and hands control back to the browser in between, so
these tests check that each chunk runs at most one issue check, and that
the chunks add up to exactly what run_command() returns.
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


def stub_scan(monkeypatch, shim, numbers, verdicts=None, fail=(), calls=None):
    """A repo whose open issues are `numbers`; `fail` numbers raise TakenError."""
    verdicts = verdicts or {}

    def fake_list(owner, repo, limit=None, label=None):
        return [{"number": n} for n in numbers]

    def fake_run_checks(owner, repo, number, me=None, payload=None):
        if calls is not None:
            calls.append(number)
        if number in fail:
            raise shim.checks.TakenError(f"boom on {number}")
        return {"number": number}

    monkeypatch.setattr(shim.checks, "list_open_issues", fake_list)
    monkeypatch.setattr(shim.checks, "run_checks", fake_run_checks)
    monkeypatch.setattr(shim.checks, "friendly_labels", lambda findings: [])
    monkeypatch.setattr(
        shim,
        "decide",
        lambda findings: (verdicts.get(findings["number"], "GO"), [f"reason {findings['number']}"]),
    )


def stub_discover(monkeypatch, shim, numbers, calls=None):
    def fake_search(query, per_page=50):
        return [
            {
                "number": n,
                "repository_url": "https://api.github.com/repos/octo/repo",
                "updated_at": "2026-09-20T12:00:00Z",
            }
            for n in numbers
        ]

    def fake_run_checks(owner, repo, number, me=None):
        if calls is not None:
            calls.append(number)
        return {"repo_health": {"contributors": 5, "pushed_at": ""}, "issue": {"author": "a"}}

    monkeypatch.setattr(shim.checks, "search_issues", fake_search)
    monkeypatch.setattr(shim.checks, "run_checks", fake_run_checks)
    monkeypatch.setattr(shim.checks, "fetch_comments", lambda *a, **k: ([], None))
    monkeypatch.setattr(shim.checks, "friendly_labels", lambda findings: [])
    monkeypatch.setattr(shim.checks, "welcoming_signals", lambda findings: [])
    monkeypatch.setattr(shim.checks, "milestone_summary", lambda findings: None)
    monkeypatch.setattr(shim, "decide", lambda findings: (shim.GO, []))


def pull(shim):
    return json.loads(shim.next_chunk())


def pull_all(shim, line):
    shim.start_command(line)
    chunks = []
    while True:
        chunk = pull(shim)
        if chunk["done"]:
            return chunks
        chunks.append(chunk)


def joined(chunks):
    return "\n".join(line for chunk in chunks for line in chunk["lines"])


def set_remaining(monkeypatch, shim, remaining):
    rate = {"limit": 60, "remaining": remaining, "reset": int(time.time()) + 1800}
    monkeypatch.setattr(shim, "_http_get", lambda url: (200, "{}", rate))
    shim._web_gh_api("repos/octo/repo")


def test_scan_yields_each_verdict_before_the_next_check(monkeypatch, webshim):
    calls = []
    stub_scan(monkeypatch, webshim, [1, 2, 3], verdicts={2: "TAKEN"}, calls=calls)
    webshim.start_command("taken octo/repo")

    header = pull(webshim)
    assert header["lines"][0].startswith("taken? octo/repo  (scanning 3 ")
    assert header["progress"] == "checking 1 of 3..."
    assert calls == []

    first = pull(webshim)
    assert first["lines"] == ["GO      octo/repo#1  reason 1"]
    assert first["progress"] == "checking 2 of 3..."
    assert calls == [1]

    second = pull(webshim)
    assert second["lines"] == ["TAKEN   octo/repo#2  reason 2"]
    assert second["progress"] == "checking 3 of 3..."
    assert calls == [1, 2]

    third = pull(webshim)
    assert third["lines"] == ["GO      octo/repo#3  reason 3"]
    assert third["progress"] is None

    summary = pull(webshim)
    assert summary["lines"] == ["", "2 GO candidates: octo/repo#1, octo/repo#3"]
    assert summary["progress"] is None
    assert pull(webshim)["done"] is True


def test_streamed_scan_adds_up_to_run_command(monkeypatch, webshim):
    stub_scan(monkeypatch, webshim, [4, 5], verdicts={5: "CAUTION"})
    assert joined(pull_all(webshim, "taken octo/repo")) == webshim.run_command("taken octo/repo")


def test_scan_error_mid_run_keeps_going(monkeypatch, webshim):
    calls = []
    stub_scan(monkeypatch, webshim, [1, 2, 3], fail={2}, calls=calls)
    chunks = pull_all(webshim, "taken octo/repo")
    assert calls == [1, 2, 3]
    assert chunks[2]["lines"] == ["ERROR   octo/repo#2  boom on 2"]
    assert chunks[2]["progress"] == "checking 3 of 3..."
    assert joined(chunks) == webshim.run_command("taken octo/repo")


def test_scan_note_comes_before_the_first_check(monkeypatch, webshim):
    set_remaining(monkeypatch, webshim, 20)
    calls = []
    stub_scan(monkeypatch, webshim, [1, 2], calls=calls)
    webshim.start_command("taken octo/repo")
    first = pull(webshim)
    assert first["lines"][0].startswith("note: this run may need about 41 requests")
    assert first["lines"][1] == ""
    assert first["lines"][2].startswith("taken? octo/repo")
    assert calls == []


def test_streamed_scan_with_note_adds_up_to_run_command(monkeypatch, webshim):
    set_remaining(monkeypatch, webshim, 20)
    stub_scan(monkeypatch, webshim, [1, 2])
    assert joined(pull_all(webshim, "taken octo/repo")) == webshim.run_command("taken octo/repo")


def test_discover_shows_progress_per_candidate(monkeypatch, webshim):
    calls = []
    stub_discover(monkeypatch, webshim, [7, 8], calls=calls)
    webshim.start_command("taken --discover --limit 2 --label bug")

    first = pull(webshim)
    assert first == {"lines": [], "progress": "checking 1 of 2...", "done": False}
    assert calls == []
    second = pull(webshim)
    assert second == {"lines": [], "progress": "checking 2 of 2...", "done": False}
    assert calls == [7]
    ranked = pull(webshim)
    assert ranked["lines"][0] == "taken? --discover"
    assert ranked["progress"] is None
    assert calls == [7, 8]
    assert pull(webshim)["done"] is True


def test_streamed_discover_adds_up_to_run_command(monkeypatch, webshim):
    stub_discover(monkeypatch, webshim, [7, 8])
    line = "taken --discover --limit 2 --label bug"
    assert joined(pull_all(webshim, line)) == webshim.run_command(line)


def test_single_check_is_one_chunk(monkeypatch, webshim):
    monkeypatch.setattr(webshim.checks, "run_checks", lambda *a, **k: {})
    monkeypatch.setattr(webshim, "decide", lambda findings: ("GO", []))
    monkeypatch.setattr(webshim, "format_human", lambda *a: "check output")
    chunks = pull_all(webshim, "taken octo/repo#7")
    assert chunks == [{"lines": ["check output"], "progress": None, "done": False}]


def test_offline_commands_stream_as_one_chunk(webshim):
    for line in ("taken --version", "taken --help", "nonsense"):
        assert joined(pull_all(webshim, line)) == webshim.run_command(line)


def test_stop_command_checks_nothing_more(monkeypatch, webshim):
    calls = []
    stub_scan(monkeypatch, webshim, [1, 2, 3], calls=calls)
    webshim.start_command("taken octo/repo")
    pull(webshim)
    pull(webshim)
    webshim.stop_command()
    assert pull(webshim)["done"] is True
    assert calls == [1]


def test_next_chunk_without_a_command_is_done(webshim):
    assert pull(webshim) == {"lines": [], "progress": None, "done": True}
