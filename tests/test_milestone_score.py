"""An open milestone scores +1 in discover (issue #604).

The milestone is read from the search item, like updated_at, so the
early-stop ceiling and the score always see the same value.
"""

import re
from datetime import datetime, timedelta, timezone

import pytest

from taken import checks, discover

OPEN = {"title": "v1.0", "due_on": "2026-12-01T08:00:00Z", "state": "open", "number": 3}
CLOSED = {"title": "v0.9", "due_on": None, "state": "closed", "number": 2}


def ts(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_open_milestone_scores_one_point():
    findings = {"repo_health": {"pushed_at": ""}}
    assert discover.score_candidate(findings, "", False, OPEN) == (
        1,
        ["milestoned: v1.0 (due 2026-12-01)"],
    )


def test_closed_or_missing_milestone_scores_nothing():
    findings = {"repo_health": {"pushed_at": ""}}
    for milestone in (CLOSED, None, {}, {"title": "", "state": "open"}):
        assert discover.score_candidate(findings, "", False, milestone) == (
            0,
            ["passed verification"],
        )


def test_milestone_point_comes_after_the_activity_signals(monkeypatch):
    monkeypatch.setattr(discover, "_days_ago", lambda value: 1)
    findings = {"repo_health": {"pushed_at": "2026-09-26"}}
    points, why = discover.score_candidate(findings, "2026-09-25T00:00:00Z", True, OPEN)
    assert points == 7
    assert why == [
        "maintainer replied",
        "updated 1d ago",
        "repo pushed 1d ago",
        "milestoned: v1.0 (due 2026-12-01)",
    ]


def test_score_ceiling_matrix():
    cases = ((ts(0), 6), (ts(7), 6), (ts(8), 4), (ts(400), 4), ("bad", 6), (None, 6))
    for updated_at, base in cases:
        assert discover._score_ceiling(updated_at) == base
        assert discover._score_ceiling(updated_at, None) == base
        assert discover._score_ceiling(updated_at, CLOSED) == base
        assert discover._score_ceiling(updated_at, OPEN) == base + 1


def _when(value):
    """Days ago as a timestamp; anything else is passed through as is."""
    return ts(value) if isinstance(value, int) else value


# Ages in days, not timestamps: parameter ids must not change between
# pytest-xdist workers collecting a second apart.
@pytest.mark.parametrize("updated", [0, 7, 8, 400, "bad", "", None])
@pytest.mark.parametrize("milestone", [OPEN, CLOSED, None])
@pytest.mark.parametrize("engaged", [True, False])
@pytest.mark.parametrize("pushed", [0, 30, ""])
def test_ceiling_is_never_below_the_score(updated, milestone, engaged, pushed):
    updated_at = _when(updated)
    findings = {"repo_health": {"pushed_at": _when(pushed)}}
    points, _ = discover.score_candidate(findings, updated_at, engaged, milestone)
    assert points <= discover._score_ceiling(updated_at, milestone)


def _issue(number, milestone):
    return {
        "number": number,
        "state": "open",
        "title": f"issue {number}",
        "labels": [{"name": "good first issue"}],
        "assignees": [],
        "comments": 0,
        "user": {"login": "alice"},
        "html_url": f"https://github.com/octo/repo/issues/{number}",
        "created_at": "2026-01-01T00:00:00Z",
        "milestone": milestone,
    }


def _fake_github(issues, updated):
    """gh_api stand-in: every issue is open, unclaimed, in an active repo."""

    def fake(endpoint, params=None):
        if endpoint == "search/issues":
            items = []
            for issue in issues:
                item = dict(issue)
                item["repository_url"] = "https://api.github.com/repos/octo/repo"
                item["updated_at"] = updated[issue["number"]]
                items.append(item)
            return {"total_count": len(items), "incomplete_results": False, "items": items}
        match = re.fullmatch(r"repos/octo/repo/issues/(\d+)", endpoint)
        if match:
            return next(i for i in issues if i["number"] == int(match.group(1)))
        if endpoint.endswith(("/comments", "/timeline")):
            return []
        if "/contents/" in endpoint:
            raise checks.NotFoundError(endpoint)
        if endpoint.startswith(("repos/octo/repo/pulls", "repos/octo/repo/commits")):
            return []
        if endpoint == "repos/octo/repo":
            return {"pushed_at": ts(0)}
        raise AssertionError(f"unexpected endpoint: {endpoint}")

    return fake


def test_discover_ranks_open_milestone_above_an_equal_candidate(monkeypatch):
    # Both are GO with the same activity signals; #1 is fresher, so it wins
    # today on updated_at alone. The open milestone on #2 lifts it above.
    issues = [_issue(1, None), _issue(2, OPEN), _issue(3, CLOSED)]
    updated = {1: ts(0), 2: ts(1), 3: ts(2)}
    monkeypatch.setattr(checks, "gh_api", _fake_github(issues, updated))
    results = discover.discover(discover.DiscoverOptions(label="good first issue", jobs=1))
    assert [r["target"] for r in results] == ["octo/repo#2", "octo/repo#1", "octo/repo#3"]
    assert [r["score"] for r in results] == [4, 3, 3]
    assert "milestoned: v1.0 (due 2026-12-01)" in results[0]["why"]
    assert not any(why.startswith("milestoned") for why in results[2]["why"])
    assert results[2]["findings"]["issue"]["milestone"] == {
        "title": "v0.9",
        "due_on": None,
        "state": "closed",
    }
