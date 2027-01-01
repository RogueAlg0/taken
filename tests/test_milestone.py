"""The issue milestone is extracted from data already fetched (issue #215).

REST issue payloads, search items, and the GraphQL issue node all carry the
milestone, so surfacing it must cost zero extra API calls.
"""

import json
from datetime import datetime, timezone

from taken import checks, graphql
from taken.cli import format_discover_line, format_human, main

MILESTONE = {
    "title": "v1.0",
    "due_on": "2026-12-01T08:00:00Z",
    "number": 3,
    "state": "open",
}


def issue_response(milestone=None):
    return {
        "number": 1,
        "state": "open",
        "title": "issue 1",
        "labels": [{"name": "good first issue"}],
        "assignees": [],
        "comments": 0,
        "user": {"login": "alice"},
        "html_url": "https://github.com/octo/repo/issues/1",
        "created_at": "2026-01-01T00:00:00Z",
        "milestone": milestone,
    }


def make_fake(issue, calls):
    """A gh_api stand-in for one open, unclaimed issue in an active repo."""

    def fake(endpoint, params=None):
        calls.append(endpoint)
        if endpoint == "search/issues":
            item = dict(issue)
            item["repository_url"] = "https://api.github.com/repos/octo/repo"
            item["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return {"total_count": 1, "incomplete_results": False, "items": [item]}
        if endpoint == "repos/octo/repo/issues/1":
            return issue
        if endpoint.endswith(("/comments", "/timeline")):
            return []
        if "/contents/" in endpoint:
            raise checks.NotFoundError(endpoint)
        if endpoint.startswith(("repos/octo/repo/pulls", "repos/octo/repo/commits")):
            return []
        if endpoint == "repos/octo/repo":
            return {"pushed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        raise AssertionError(f"unexpected endpoint: {endpoint}")

    return fake


def test_milestone_summary_with_due_date():
    findings = {"issue": {"milestone": {"title": "v1.0", "due_on": "2026-12-01T08:00:00Z"}}}
    assert checks.milestone_summary(findings) == "v1.0 (due 2026-12-01)"


def test_milestone_summary_without_due_date():
    findings = {"issue": {"milestone": {"title": "Backlog", "due_on": None}}}
    assert checks.milestone_summary(findings) == "Backlog"


def test_milestone_summary_marks_closed():
    closed = {"title": "v0.9", "due_on": "2026-11-01T08:00:00Z", "state": "closed"}
    findings = {"issue": {"milestone": closed}}
    assert checks.milestone_summary(findings) == "v0.9 (due 2026-11-01) (closed)"
    closed = {"title": "Backlog", "due_on": None, "state": "closed"}
    assert checks.milestone_summary({"issue": {"milestone": closed}}) == "Backlog (closed)"
    still_open = {"title": "v1.0", "due_on": None, "state": "open"}
    assert checks.milestone_summary({"issue": {"milestone": still_open}}) == "v1.0"


def test_milestone_summary_none_when_absent():
    assert checks.milestone_summary({"issue": {"milestone": None}}) is None
    assert checks.milestone_summary({"issue": {}}) is None
    assert checks.milestone_summary({}) is None


def test_rest_get_extracts_milestone(monkeypatch):
    calls = []
    monkeypatch.setattr(checks, "gh_api", make_fake(issue_response(MILESTONE), calls))
    facts = checks.check_issue("octo", "repo", 1)
    assert facts["milestone"] == {
        "title": "v1.0",
        "due_on": "2026-12-01T08:00:00Z",
        "state": "open",
    }
    assert calls == ["repos/octo/repo/issues/1"]


def test_rest_get_without_milestone_is_none(monkeypatch):
    monkeypatch.setattr(checks, "gh_api", make_fake(issue_response(), []))
    assert checks.check_issue("octo", "repo", 1)["milestone"] is None


def test_search_payload_extracts_milestone_without_a_get(monkeypatch):
    calls = []
    monkeypatch.setattr(checks, "gh_api", make_fake(issue_response(MILESTONE), calls))
    facts = checks.check_issue("octo", "repo", 1, payload=issue_response(MILESTONE))
    assert facts["milestone"] == {
        "title": "v1.0",
        "due_on": "2026-12-01T08:00:00Z",
        "state": "open",
    }
    assert calls == []  # the search item already carried it


def test_graphql_maps_milestone_to_rest_shape():
    node = {"milestone": {"title": "v1.0", "dueOn": "2026-12-01T08:00:00Z", "state": "OPEN"}}
    facts = graphql._map_issue(node, 1)
    assert facts["milestone"] == {
        "title": "v1.0",
        "due_on": "2026-12-01T08:00:00Z",
        "state": "open",
    }
    assert graphql._map_issue({"milestone": None}, 1)["milestone"] is None


def test_graphql_lowercases_milestone_state():
    closed = {"title": "v0.9", "dueOn": None, "state": "CLOSED"}
    assert graphql._map_milestone(closed) == {"title": "v0.9", "due_on": None, "state": "closed"}
    assert graphql._map_milestone({"title": "v1.0"})["state"] is None


def test_graphql_query_requests_milestone():
    assert "milestone { title dueOn state }" in graphql.ISSUE_QUERY


def _findings(milestone):
    return {
        "target": "octo/repo#1",
        "issue": {
            "state": "open",
            "title": "issue 1",
            "labels": [],
            "assignees": [],
            "comment_count": 0,
            "url": "https://github.com/octo/repo/issues/1",
            "milestone": milestone,
        },
        "linked_prs": [],
        "claimants": [],
        "ai_policy": {"verdict": "none-found", "snippet": "", "source": None},
        "repo_health": {
            "pushed_at": "2026-09-26",
            "recent_merges": 0,
            "contributors": 3,
        },
    }


def test_format_human_shows_milestone():
    findings = _findings({"title": "v1.0", "due_on": "2026-12-01T08:00:00Z"})
    out = format_human(findings, "GO", ["no reason"])
    assert "  milestone: v1.0 (due 2026-12-01)" in out.splitlines()


def test_format_human_hides_milestone_when_absent():
    out = format_human(_findings(None), "GO", ["no reason"])
    assert "milestone" not in out


def test_discover_line_marks_milestone():
    result = {
        "score": 2,
        "target": "octo/repo#1",
        "why": ["updated 1d ago"],
        "friendly_labels": [],
        "welcoming": [],
        "findings": _findings({"title": "v1.0", "due_on": None}),
    }
    assert format_discover_line(result).endswith("[milestone: v1.0]")


def test_discover_line_shows_open_milestone_once():
    result = {
        "score": 3,
        "target": "octo/repo#1",
        "why": ["updated 1d ago", "milestoned: v1.0"],
        "friendly_labels": [],
        "welcoming": [],
        "findings": _findings({"title": "v1.0", "due_on": None}),
    }
    line = format_discover_line(result)
    assert line.count("v1.0") == 1
    assert line.endswith("updated 1d ago [milestone: v1.0]")
    assert result["why"] == ["updated 1d ago", "milestoned: v1.0"]


def test_single_issue_json_carries_milestone(monkeypatch, capsys):
    monkeypatch.setattr(checks, "gh_api", make_fake(issue_response(MILESTONE), []))
    main(["octo/repo#1", "--rest", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["findings"]["issue"]["milestone"] == {
        "title": "v1.0",
        "due_on": "2026-12-01T08:00:00Z",
        "state": "open",
    }


def test_closed_milestone_in_json_and_human_output(monkeypatch, capsys):
    closed = dict(MILESTONE, state="closed")
    monkeypatch.setattr(checks, "gh_api", make_fake(issue_response(closed), []))
    main(["octo/repo#1", "--rest", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["findings"]["issue"]["milestone"]["state"] == "closed"
    checks._MEM_CACHE.clear()
    main(["octo/repo#1", "--rest"])
    lines = capsys.readouterr().out.splitlines()
    assert "  milestone: v1.0 (due 2026-12-01) (closed)" in lines


def test_discover_line_marks_closed_milestone():
    result = {
        "score": 2,
        "target": "octo/repo#1",
        "why": ["updated 1d ago"],
        "friendly_labels": [],
        "welcoming": [],
        "findings": _findings({"title": "v1.0", "due_on": None, "state": "closed"}),
    }
    assert format_discover_line(result).endswith("[milestone: v1.0 (closed)]")


def test_discover_shows_milestone_with_no_extra_calls(monkeypatch, capsys):
    with_calls, without_calls = [], []
    monkeypatch.setattr(checks, "gh_api", make_fake(issue_response(), without_calls))
    assert main(["--discover", "--label", "good first issue"]) == 0
    assert "milestone" not in capsys.readouterr().out
    checks._MEM_CACHE.clear()
    monkeypatch.setattr(checks, "gh_api", make_fake(issue_response(MILESTONE), with_calls))
    assert main(["--discover", "--label", "good first issue"]) == 0
    assert "[milestone: v1.0 (due 2026-12-01)]" in capsys.readouterr().out
    assert sorted(with_calls) == sorted(without_calls)
