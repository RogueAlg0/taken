"""Discover --topic: repos first, then their issues (issue #169)."""

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from taken import checks, discover
from taken.cli import main

GFI = "good first issue"


def topic_repos(count):
    return [f"game{n}/repo{n}" for n in range(1, count + 1)]


def repo_search_response(names, total=None):
    return {
        "total_count": len(names) if total is None else total,
        "incomplete_results": False,
        "items": [{"full_name": name} for name in names],
    }


def issue_item(full_name, number, days_ago):
    updated = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "number": number,
        "title": f"issue {number}",
        "user": {"id": 7, "login": "alice"},
        "repository_url": f"https://api.github.com/repos/{full_name}",
        "html_url": f"https://github.com/{full_name}/issues/{number}",
        "updated_at": updated,
        "state": "open",
        "labels": [],
        "assignees": [],
        "comments": 0,
        "created_at": "2026-01-01T00:00:00Z",
    }


def repo_qualifiers(query):
    return [part[len("repo:") :] for part in query.split() if part.startswith("repo:")]


def make_topic_fake(repo_response, issues_by_repo, calls, fail_repo=None):
    """Mocked gh_api: search/repositories, then search/issues by repo: qualifier.

    Every repo verifies as a GO with no comments; `calls` records the
    (endpoint, params) of each search call in order. A search/issues query
    naming `fail_repo` raises TakenError.
    """

    def fake(endpoint, params=None):
        if endpoint.startswith("search/"):
            calls.append((endpoint, dict(params or {})))
        if endpoint == "search/repositories":
            return repo_response
        if endpoint == "search/issues":
            names = repo_qualifiers((params or {}).get("q", ""))
            if fail_repo in names:
                raise checks.TakenError("secondary rate limit")
            items = [item for name in names for item in issues_by_repo.get(name, [])]
            return {"total_count": len(items), "incomplete_results": False, "items": items}
        if endpoint.startswith("users/"):
            login = endpoint.split("/", 1)[1]
            return {"id": 99, "login": login}
        if endpoint.endswith("/comments") or endpoint.endswith("/timeline"):
            return []
        if "/contents/" in endpoint:
            raise checks.NotFoundError(endpoint)
        if "/pulls" in endpoint or "/commits" in endpoint:
            return []
        if endpoint.count("/") == 2 and endpoint.startswith("repos/"):
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return {"pushed_at": now, "stargazers_count": 4}
        raise AssertionError(f"unexpected endpoint: {endpoint}")

    return fake


def test_build_repo_query():
    assert discover.build_repo_query("game", labels=["bug"]) == "topic:game"
    assert (
        discover.build_repo_query("game", language="python", labels=[GFI])
        == "topic:game language:python good-first-issues:>0"
    )
    assert (
        discover.build_repo_query("game", labels="help wanted")
        == "topic:game help-wanted-issues:>0"
    )
    assert (
        discover.build_repo_query("game", language="Jupyter Notebook", labels="bug")
        == 'topic:game language:"Jupyter Notebook"'
    )
    # No repo counter for labels repo search cannot count.
    assert discover.build_repo_query("game", labels=["beginner friendly"]) == "topic:game"
    assert discover.build_repo_query("game", labels=[GFI, "bug"]) == "topic:game"


def test_default_labels_use_the_good_first_issue_counter():
    # Without --label the repo search must still skip repos with no beginner
    # issues; sorted by updated it filled the cap with repos that had none.
    for labels in (None, discover.SEARCH_LABELS):
        assert discover.build_repo_query("python", labels=labels) == (
            "topic:python good-first-issues:>0"
        )
        assert discover.topic_repo_sort(labels) == "help-wanted-issues"


def test_repo_sort_follows_the_counter():
    assert discover.topic_repo_sort([GFI]) == "help-wanted-issues"
    assert discover.topic_repo_sort("help wanted") == "help-wanted-issues"
    # No counter: stars, never updated.
    assert discover.topic_repo_sort(["bug"]) == "stars"
    assert discover.topic_repo_sort(["beginner friendly"]) == "stars"


def test_build_query_adds_repo_qualifiers():
    q = discover.build_query(GFI, repos=["octo/repo", "game1/repo1"])
    assert (
        q == 'is:open is:issue no:assignee label:"good first issue" repo:octo/repo repo:game1/repo1'
    )
    with pytest.raises(ValueError, match="owner/name"):
        discover.build_query(GFI, repos=["octo/repo label:x"])


@pytest.mark.parametrize("topic", ["game repo:x", 'game"', "Game", "", "-game", "a" * 51])
def test_check_topic_rejects_non_topics(topic):
    with pytest.raises(ValueError, match="not a GitHub topic"):
        discover.check_topic(topic)


def test_cli_rejects_a_bad_topic_before_any_search(monkeypatch, capsys):
    def no_api_calls(*args, **kwargs):
        raise AssertionError("a bad topic must be rejected before any API call")

    monkeypatch.setattr(checks, "gh_api", no_api_calls)
    monkeypatch.setattr(discover, "discover", no_api_calls)
    with pytest.raises(SystemExit) as exc:
        main(["--discover", "--topic", "game repo:evil/x"])
    assert exc.value.code == 3
    assert "argument --topic:" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("label", "repo_query", "sort"),
    [
        (None, "topic:python good-first-issues:>0", "help-wanted-issues"),
        ("bug", "topic:python", "stars"),
    ],
)
def test_discover_repo_search_query_and_sort(monkeypatch, label, repo_query, sort):
    calls = []
    fake = make_topic_fake(repo_search_response(["octo/repo"]), {}, calls)
    monkeypatch.setattr(checks, "gh_api", fake)
    discover.discover(discover.DiscoverOptions(jobs=1, label=label, topic="python"))
    assert calls[0][0] == "search/repositories"
    assert calls[0][1]["q"] == repo_query
    assert calls[0][1]["sort"] == sort


def test_cli_lowercases_the_topic(monkeypatch, capsys):
    calls = []
    fake = make_topic_fake(repo_search_response(["octo/repo"]), {}, calls)
    monkeypatch.setattr(checks, "gh_api", fake)
    assert main(["--discover", "--topic", "Python", "--no-progress"]) == 0
    assert calls[0][1]["q"] == "topic:python good-first-issues:>0"
    # The library path lowercases too.
    calls.clear()
    discover.discover(discover.DiscoverOptions(jobs=1, topic="GAME"))
    assert calls[0][1]["q"] == "topic:game good-first-issues:>0"


def test_cli_says_when_no_repo_has_the_topic(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(checks, "gh_api", make_topic_fake(repo_search_response([]), {}, calls))
    assert main(["--discover", "--topic", "no-such-topic", "--no-progress"]) == 0
    err = capsys.readouterr().err
    assert "no repositories match the topic" in err
    assert "no candidates passed verification" not in err


def test_topic_searches_repos_first_then_their_issues(monkeypatch):
    names = topic_repos(12)
    issues = {
        "game1/repo1": [issue_item("game1/repo1", 1, 3)],
        "game12/repo12": [issue_item("game12/repo12", 2, 1)],
    }
    calls = []
    fake = make_topic_fake(repo_search_response(names), issues, calls)
    monkeypatch.setattr(checks, "gh_api", fake)
    searched = []
    results = discover.discover(
        discover.DiscoverOptions(
            jobs=1,
            limit=50,
            label=GFI,
            language="python",
            topic="game",
            on_searched=searched.append,
        )
    )

    endpoints = [endpoint for endpoint, _ in calls]
    assert endpoints == ["search/repositories", "search/issues", "search/issues"]
    repo_params = calls[0][1]
    assert repo_params["q"] == "topic:game language:python good-first-issues:>0"
    assert repo_params["per_page"] == str(discover.TOPIC_REPO_LIMIT)
    # 12 repos at 10 per search: two issue searches, every repo in exactly one.
    batches = [repo_qualifiers(params["q"]) for _, params in calls[1:]]
    assert batches == [names[:10], names[10:]]
    for _, params in calls[1:]:
        assert '"good first issue"' in params["q"]
        assert "language:python" in params["q"]
    # Both batches feed the pool, freshest first.
    assert [r["target"] for r in results] == ["game12/repo12#2", "game1/repo1#1"]
    assert results.search_errors == []
    assert searched == [[("topic:game", 12, 12), (GFI, 2, 2)]]


def test_topic_caps_the_repo_set(monkeypatch):
    # The API may hand back more rows than asked; only TOPIC_REPO_LIMIT are
    # searched, so the issue searches stay bounded.
    names = topic_repos(discover.TOPIC_REPO_LIMIT + 5)
    calls = []
    fake = make_topic_fake(repo_search_response(names, total=1066), {}, calls)
    monkeypatch.setattr(checks, "gh_api", fake)
    searched = []
    results = discover.discover(
        discover.DiscoverOptions(jobs=1, topic="game", on_searched=searched.append)
    )
    issue_calls = [params for endpoint, params in calls if endpoint == "search/issues"]
    expected = -(-discover.TOPIC_REPO_LIMIT // discover.TOPIC_REPOS_PER_SEARCH)
    assert len(issue_calls) == expected
    searched_repos = [name for params in issue_calls for name in repo_qualifiers(params["q"])]
    assert searched_repos == names[: discover.TOPIC_REPO_LIMIT]
    assert searched[0][0] == ("topic:game", discover.TOPIC_REPO_LIMIT, 1066)
    # More repos carry the topic than were searched: the result says so.
    assert results.truncated


def test_topic_skips_repo_names_that_cannot_be_a_qualifier(monkeypatch):
    response = repo_search_response(["octo/repo", "bad name/x", "evil/x label:y"])
    calls = []
    monkeypatch.setattr(checks, "gh_api", make_topic_fake(response, {}, calls))
    discover.discover(discover.DiscoverOptions(jobs=1, topic="game"))
    issue_queries = [params["q"] for endpoint, params in calls if endpoint == "search/issues"]
    assert [repo_qualifiers(q) for q in issue_queries] == [["octo/repo"]]


def test_topic_with_no_repos_makes_no_issue_search(monkeypatch):
    calls = []
    monkeypatch.setattr(checks, "gh_api", make_topic_fake(repo_search_response([]), {}, calls))
    results = discover.discover(discover.DiscoverOptions(jobs=1, topic="no-such-topic"))
    assert [endpoint for endpoint, _ in calls] == ["search/repositories"]
    assert list(results) == []
    assert results.total == 0


def test_topic_keeps_other_batches_when_one_issue_search_fails(monkeypatch):
    names = topic_repos(12)
    issues = {"game1/repo1": [issue_item("game1/repo1", 1, 1)]}
    calls = []
    fake = make_topic_fake(repo_search_response(names), issues, calls, fail_repo="game12/repo12")
    monkeypatch.setattr(checks, "gh_api", fake)
    results = discover.discover(discover.DiscoverOptions(jobs=1, limit=50, label=GFI, topic="game"))
    assert [r["target"] for r in results] == ["game1/repo1#1"]
    assert results.search_errors == [
        (f"{GFI} in repos 11 to 12 of topic:game", "secondary rate limit")
    ]
    assert results.truncated


def test_topic_raises_when_every_issue_search_fails(monkeypatch):
    calls = []
    fake = make_topic_fake(repo_search_response(["octo/repo"]), {}, calls, fail_repo="octo/repo")
    monkeypatch.setattr(checks, "gh_api", fake)
    with pytest.raises(checks.TakenError, match="secondary rate limit"):
        discover.discover(discover.DiscoverOptions(jobs=1, topic="game"))


def test_without_topic_there_is_no_repo_search(monkeypatch):
    calls = []
    fake = make_topic_fake(repo_search_response(["octo/repo"]), {}, calls)
    monkeypatch.setattr(checks, "gh_api", fake)
    discover.discover(discover.DiscoverOptions(jobs=1))
    assert [endpoint for endpoint, _ in calls] == ["search/issues"]


class FakeProc:
    def __init__(self, stdout):
        self.returncode = 0
        self.stdout = stdout
        self.stderr = ""


def test_topic_searches_are_paced_like_every_search(monkeypatch):
    # Through the real gh_api and a stubbed `gh` subprocess: the repo search
    # and both issue searches each wait out SEARCH_MIN_INTERVAL, the same
    # pacing the per-label fallback gets.
    monkeypatch.delenv("TAKEN_TRANSPORT", raising=False)
    endpoints = []

    def fake_run(cmd, *args, **kwargs):
        endpoint = cmd[cmd.index("GET") + 1]
        endpoints.append(endpoint)
        if endpoint == "search/repositories":
            return FakeProc(json.dumps(repo_search_response(topic_repos(12))))
        return FakeProc(json.dumps({"total_count": 0, "incomplete_results": False, "items": []}))

    monkeypatch.setattr(checks.subprocess, "run", fake_run)
    monkeypatch.setattr(checks, "_CACHE_ENABLED", False)
    sleeps = []
    monkeypatch.setattr(checks.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(checks, "SEARCH_MIN_INTERVAL", 30.0)
    # As if the previous search ran a full interval ago (see test_rate_limit).
    monkeypatch.setattr(checks, "_last_search_at", time.monotonic() - 30.0)
    discover.discover(discover.DiscoverOptions(jobs=1, limit=0, topic="game"))
    assert endpoints == ["search/repositories", "search/issues", "search/issues"]
    # The first search goes at once; each later one waits for the interval.
    assert len(sleeps) == 2
    assert all(seconds > 25 for seconds in sleeps)


def test_cli_topic_reports_both_searches(monkeypatch, capsys):
    issues = {"octo/repo": [issue_item("octo/repo", 1, 1)]}
    calls = []
    fake = make_topic_fake(repo_search_response(["octo/repo"], total=3), issues, calls)
    monkeypatch.setattr(checks, "gh_api", fake)
    assert main(["--discover", "--topic", "game", "--label", GFI, "--no-progress"]) == 0
    captured = capsys.readouterr()
    assert "octo/repo#1" in captured.out
    assert "searched: topic:game (1 of 3), good first issue (1 of 1)" in captured.err
    assert calls[0] == (
        "search/repositories",
        {
            "q": "topic:game good-first-issues:>0",
            "per_page": str(discover.TOPIC_REPO_LIMIT),
            "sort": "help-wanted-issues",
            "order": "desc",
        },
    )
