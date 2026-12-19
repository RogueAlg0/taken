"""Tests for issue #230: widened discover pool, labels, early stop, budget cap, two-phase."""

import base64
import json
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone

import pytest

from taken import budget, checks, cli, discover, graphql, transport


def _uid(login):
    return zlib.crc32(login.lower().encode("utf-8")) + 1


def _ts(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _search_item(
    owner,
    repo,
    number,
    *,
    days_ago=1,
    state="open",
    labels=(),
    assignees=(),
    comments=0,
    milestone=None,
):
    return {
        "number": number,
        "state": state,
        "title": f"{repo} issue {number}",
        "labels": [{"name": name} for name in labels],
        "assignees": [{"id": _uid(a), "login": a} for a in assignees],
        "comments": comments,
        "user": {"id": _uid("alice"), "login": "alice"},
        "repository_url": f"https://api.github.com/repos/{owner}/{repo}",
        "updated_at": _ts(days_ago),
        "html_url": f"https://github.com/{owner}/{repo}/issues/{number}",
        "created_at": "2026-01-01T00:00:00Z",
        "milestone": milestone,
    }


def _comment(login, body="looks good", author_association="CONTRIBUTOR", days_ago=1):
    return {
        "user": {"id": _uid(login), "login": login},
        "body": body,
        "author_association": author_association,
        "created_at": _ts(days_ago),
        "html_url": "https://github.com/o/r/issues/1#issuecomment-1",
    }


def _make_multi_repo_api(items_by_page, repos_spec, issues_spec, call_log=None):
    """Build a fake gh_api supporting paged search and per-issue/per-repo specs."""

    def fake(endpoint, params=None):
        if call_log is not None:
            call_log.append((endpoint, dict(params or {})))
        if endpoint == "search/issues":
            page = int((params or {}).get("page", "1"))
            per_page = int((params or {}).get("per_page", "50"))
            if isinstance(items_by_page, dict):
                page_items, total_count = items_by_page.get(page, ([], 0))
            else:
                start = (page - 1) * per_page
                page_items = items_by_page[start : start + per_page]
                total_count = len(items_by_page)
            return {
                "total_count": total_count,
                "incomplete_results": False,
                "items": page_items,
            }
        if endpoint.startswith("users/"):
            login = endpoint.split("/", 1)[1]
            return {"id": _uid(login), "login": login}
        if "/issues/" in endpoint:
            parts = endpoint.split("/")
            owner, repo, number = parts[1], parts[2], int(parts[4])
            spec = issues_spec[(owner, repo, number)]
            if endpoint.endswith("/timeline"):
                return spec.get("timeline", [])
            if endpoint.endswith("/comments"):
                return spec.get("comments", [])
            return spec["issue"]
        if "/pulls/" in endpoint:
            parts = endpoint.split("/")
            owner, repo, pr_num = parts[1], parts[2], int(parts[4])
            return repos_spec[(owner, repo)]["prs"][pr_num]
        if "/contents/" in endpoint:
            parts = endpoint.split("/")
            owner, repo = parts[1], parts[2]
            policy_text = repos_spec.get((owner, repo), {}).get("contributing")
            if policy_text is not None and endpoint.endswith("/CONTRIBUTING.md"):
                encoded = base64.b64encode(policy_text.encode("utf-8")).decode("ascii")
                return {"content": encoded}
            raise checks.NotFoundError(endpoint)
        if endpoint.endswith("/pulls"):
            parts = endpoint.split("/")
            owner, repo = parts[1], parts[2]
            return repos_spec.get((owner, repo), {}).get("recent_pulls", [])
        if endpoint.endswith("/commits"):
            parts = endpoint.split("/")
            owner, repo = parts[1], parts[2]
            n_contrib = repos_spec.get((owner, repo), {}).get("contributors", 3)
            return [
                {"author": {"id": 1000 + i, "login": f"dev{i}"}, "commit": {"author": {}}}
                for i in range(n_contrib)
            ]
        if endpoint.startswith("repos/"):
            parts = endpoint.split("/")
            owner, repo = parts[1], parts[2]
            spec = repos_spec.get((owner, repo), {})
            pushed_days = spec.get("pushed_days_ago", 1)
            return {"pushed_at": _ts(pushed_days), "stargazers_count": 10}
        raise AssertionError(f"unexpected endpoint: {endpoint}")

    return fake


# --- CLI flags, --help, and validation ------------------------------------


def test_cli_help_documents_new_discover_flags(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    for flag in ("--pool", "--labels", "--stop-after", "--budget-calls"):
        assert flag in help_text


def test_cli_forwards_new_discover_flags_to_options(monkeypatch):
    captured = {}

    def fake_discover(options=None):
        captured["options"] = options
        return discover.DiscoverResults()

    monkeypatch.setattr(discover, "discover", fake_discover)
    monkeypatch.setattr(checks, "_github_identity", lambda: "someone")
    rc = cli.main(
        [
            "--discover",
            "--pool",
            "200",
            "--labels",
            "good first issue, help wanted, documentation",
            "--stop-after",
            "5",
            "--budget-calls",
            "1500",
        ]
    )
    assert rc == 0
    opts = captured["options"]
    assert opts.pool == 200
    assert opts.labels == "good first issue, help wanted, documentation"
    assert opts.stop_after == 5
    assert opts.budget_calls == 1500


@pytest.mark.parametrize("flag", ["--pool", "--stop-after", "--budget-calls"])
def test_cli_rejects_negative_discover_knobs(flag, monkeypatch, capsys):
    monkeypatch.setattr(
        checks, "_github_identity", lambda: (_ for _ in ()).throw(AssertionError("no probe"))
    )
    with pytest.raises(SystemExit) as exc:
        cli.main(["--discover", flag, "-1"])
    assert exc.value.code == 3
    assert f"argument {flag}: must be non-negative" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "snippet"),
    [
        (["--discover", "--label", "bug", "--labels", "bug,docs"], "either --label or --labels"),
        (["--discover", "--labels", " ,  ,"], "argument --labels:"),
        (["--discover", "--labels", 'good first issue,bad" OR repo:x'], "argument --labels:"),
    ],
)
def test_cli_rejects_invalid_labels_before_identity_probe(argv, snippet, monkeypatch, capsys):
    probes = []
    monkeypatch.setattr(checks, "_github_identity", lambda: probes.append(1))
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 3
    assert snippet in capsys.readouterr().err
    assert probes == []


def test_parse_labels_normalizes_and_deduplicates():
    assert discover.parse_labels(" good first issue , help wanted , good first issue , docs ") == [
        "good first issue",
        "help wanted",
        "docs",
    ]
    with pytest.raises(ValueError, match="at least one label"):
        discover.parse_labels(" , ")
    with pytest.raises(ValueError, match="double quote"):
        discover.parse_labels(['ok",bad'])


# --- Pool sizing, search paging, and anonymous tier cap -------------------


def test_authenticated_pool_pages_beyond_100(monkeypatch):
    all_items = [_search_item("o", f"r{i}", i) for i in range(1, 251)]
    calls = []
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(all_items, {}, {}, call_log=calls))
    budget.activate(identity="someone")
    candidates, searched, search_errors = discover._collect_candidates(
        discover.SEARCH_LABELS, None, "2026-01-01", pool=200
    )
    search_calls = [p for ep, p in calls if ep == "search/issues"]
    assert len(search_calls) == 2
    assert search_calls[0]["per_page"] == "100"
    assert "page" not in search_calls[0]
    assert search_calls[1]["per_page"] == "100"
    assert search_calls[1]["page"] == "2"
    assert len(candidates) == 200
    assert candidates.truncated is True
    assert searched == [(", ".join(discover.SEARCH_LABELS), 200, 250)]
    assert search_errors == []


def test_authenticated_pool_exact_exhaustion_is_not_truncated(monkeypatch):
    all_items = [_search_item("o", f"r{i}", i) for i in range(1, 151)]
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(all_items, {}, {}))
    budget.activate(identity="someone")
    candidates, searched, _ = discover._collect_candidates(
        discover.SEARCH_LABELS, None, "2026-01-01", pool=200
    )
    assert len(candidates) == 150
    assert candidates.truncated is False
    assert searched == [(", ".join(discover.SEARCH_LABELS), 150, 150)]


def test_authenticated_pool_respects_smaller_pool(monkeypatch):
    all_items = [_search_item("o", f"r{i}", i) for i in range(1, 101)]
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(all_items, {}, {}))
    budget.activate(identity="someone")
    candidates, _, _ = discover._collect_candidates(
        discover.SEARCH_LABELS, None, "2026-01-01", pool=10
    )
    assert len(candidates) == 10
    assert candidates.truncated is True


def test_anonymous_tier_caps_widened_pool_at_40(monkeypatch, capsys):
    all_items = [_search_item("o", "r", i) for i in range(1, 101)]
    repos_spec = {("o", "r"): {"contributors": 3}}
    issues_spec = {("o", "r", i): {"issue": all_items[i - 1]} for i in range(1, 101)}
    monkeypatch.setattr(checks, "_github_identity", lambda: None)
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(all_items, repos_spec, issues_spec))
    monkeypatch.setattr(checks, "rate_limit_snapshot", lambda: None)
    assert cli.main(["--discover", "--pool", "200", "--limit", "50", "--rest"]) == 0
    out = capsys.readouterr()
    assert len(out.out.strip().splitlines()) == 40
    assert "capped at 40 on anonymous tier" in out.err


def test_anonymous_tier_can_shrink_pool_below_40(monkeypatch):
    all_items = [_search_item("o", f"r{i}", i) for i in range(1, 51)]
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(all_items, {}, {}))
    budget.activate(identity=None)
    candidates, _, _ = discover._collect_candidates(
        discover.SEARCH_LABELS, None, "2026-01-01", pool=12
    )
    assert len(candidates) == 12
    assert candidates.truncated is True


def test_pool_zero_collects_nothing(monkeypatch):
    def no_search(*_a, **_kw):
        raise AssertionError("search must not run when pool=0")

    monkeypatch.setattr(checks, "search_issues_page", no_search)
    budget.activate(identity="someone")
    results = discover.discover(discover.DiscoverOptions(pool=0))
    assert results == []
    assert results.total == 0
    assert results.verified == 0
    assert results.truncated is True


def test_later_search_page_failure_keeps_first_page_candidates(monkeypatch):
    page1 = [_search_item("o", f"r{i}", i) for i in range(1, 101)]

    def fake_search(query, per_page=50, page=1):
        if page == 1:
            return checks.SearchResults(page1, truncated=True), 250
        raise checks.TakenError("secondary rate limit on page 2")

    monkeypatch.setattr(checks, "search_issues_page", fake_search)
    budget.activate(identity="someone")
    candidates, searched, search_errors = discover._collect_candidates(
        discover.SEARCH_LABELS, None, "2026-01-01", pool=200
    )
    assert len(candidates) == 100
    assert candidates.truncated is True
    assert len(search_errors) == 1
    assert "page 2" in search_errors[0][0]
    assert searched[0][1] == 100


# --- --labels search query -------------------------------------------------


def test_labels_flag_ors_all_labels_in_single_search(monkeypatch):
    calls = []
    items = [_search_item("o", "r", 1)]
    repos = {("o", "r"): {"contributors": 3}}
    issues = {("o", "r", 1): {"issue": items[0]}}
    monkeypatch.setattr(
        checks, "gh_api", _make_multi_repo_api(items, repos, issues, call_log=calls)
    )
    results = discover.discover(
        discover.DiscoverOptions(
            labels="good first issue, help wanted, documentation, beginner friendly",
            jobs=1,
        )
    )
    search_queries = [p["q"] for ep, p in calls if ep == "search/issues"]
    assert len(search_queries) == 1
    assert (
        'label:"good first issue","help wanted","documentation","beginner friendly"'
        in search_queries[0]
    )
    assert [r["target"] for r in results] == ["o/r#1"]


# --- --stop-after early stop ----------------------------------------------


@pytest.mark.parametrize("authenticated", [False, True])
def test_stop_after_halts_verification_once_m_go_ranked(monkeypatch, authenticated):
    # All candidates are fresh (ceiling 6) with score 3, so #214 ranking
    # certainty would verify the entire pool of 10; --stop-after 3 must
    # halt once 3 GO candidates are banked.
    items = [_search_item("o", f"r{i}", i, days_ago=1) for i in range(1, 11)]
    repos = {("o", f"r{i}"): {"pushed_days_ago": 1, "contributors": 3} for i in range(1, 11)}
    issues = {("o", f"r{i}", i): {"issue": items[i - 1]} for i in range(1, 11)}
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, repos, issues))
    budget.activate(identity="someone" if authenticated else None)
    results = discover.discover(
        discover.DiscoverOptions(
            limit=10,
            stop_after=3,
            jobs=1,
            allocation="recency",
            mode="rest",
        )
    )
    assert len(results) == 3
    assert results.verified == 3
    assert results.total == 10
    assert results.truncated is True


def test_stop_after_zero_verifies_nothing(monkeypatch):
    items = [_search_item("o", "r", 1)]
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, {}, {}))
    monkeypatch.setattr(
        checks,
        "rate_limit_snapshot",
        lambda: (_ for _ in ()).throw(AssertionError("must not snapshot")),
    )
    results = discover.discover(
        discover.DiscoverOptions(stop_after=0, on_budget_warning=lambda _m: None)
    )
    assert results == []
    assert results.verified == 0
    assert results.total == 1


# --- --budget-calls hard cap ----------------------------------------------


@pytest.mark.parametrize("authenticated", [False, True])
def test_budget_calls_stops_gracefully_with_partial_ranked_results(
    monkeypatch, authenticated, capsys
):
    # 10 valid candidates across 10 repos; each candidate takes ~8 calls in
    # REST cold cache. Budget cap of 18 allows search (1) + ~2 candidates,
    # then stops gracefully and returns those partial ranked results.
    items = [_search_item("o", f"r{i}", i, days_ago=1) for i in range(1, 11)]
    repos = {("o", f"r{i}"): {"pushed_days_ago": 1, "contributors": 3} for i in range(1, 11)}
    issues = {("o", f"r{i}", i): {"issue": items[i - 1]} for i in range(1, 11)}
    calls = []
    monkeypatch.setattr(
        checks, "gh_api", _make_multi_repo_api(items, repos, issues, call_log=calls)
    )
    monkeypatch.setattr(checks, "rate_limit_snapshot", lambda: None)
    monkeypatch.setattr(checks, "_github_identity", lambda: "someone" if authenticated else None)

    rc = cli.main(
        [
            "--discover",
            "--rest",
            "--jobs",
            "1",
            "--allocation",
            "recency",
            "--budget-calls",
            "18",
        ]
    )
    assert rc == 0
    out = capsys.readouterr()
    ranked_lines = out.out.strip().splitlines()
    assert 1 <= len(ranked_lines) <= 3
    assert len(calls) <= 18
    assert "warning: partial results: API call budget cap (18) reached" in out.err
    assert "API calls" in out.err


def test_budget_calls_hit_before_any_go_is_not_silent_empty_success(monkeypatch, capsys):
    items = [_search_item("o", "r1", 1)]
    repos = {("o", "r1"): {"contributors": 3}}
    issues = {("o", "r1", 1): {"issue": items[0]}}
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, repos, issues))
    monkeypatch.setattr(checks, "rate_limit_snapshot", lambda: None)
    monkeypatch.setattr(checks, "_github_identity", lambda: None)

    # Search consumes 1 call, leaving 1 call (enough for timeline, not comments/health).
    rc = cli.main(["--discover", "--rest", "--jobs", "1", "--budget-calls", "2", "--json"])
    assert rc == 0
    out = capsys.readouterr()
    payload = json.loads(out.out)
    assert payload["results"] == []
    assert payload["truncated"] is True
    assert payload["budget_exhausted"] is True
    assert payload["api_calls"] == 2
    assert "warning: partial results: API call budget cap (2) reached" in out.err
    assert "API call budget cap reached" in out.err


def test_budget_calls_ignores_cache_hits(monkeypatch, tmp_path):
    class Proc:
        def __init__(self, payload):
            self.returncode = 0
            self.stdout = json.dumps(payload)
            self.stderr = ""

    monkeypatch.setenv("TAKEN_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(checks, "_CACHE_ENABLED", True)
    monkeypatch.setattr(checks, "_IDENTITY", 12345)
    monkeypatch.setattr(checks, "_IDENTITY_FETCHED", True)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 9, 4, 0, 0, tzinfo=tz or timezone.utc)

    monkeypatch.setattr(checks, "datetime", FixedDatetime)
    monkeypatch.setattr(checks, "_IDENTITY", 12345)
    monkeypatch.setattr(checks, "_IDENTITY_FETCHED", True)

    item = _search_item("o", "r1", 1)
    real_calls = []

    def fake_run(cmd, capture_output=None, text=None, timeout=None):
        endpoint = cmd[4]
        real_calls.append(endpoint)
        if endpoint == "search/issues":
            return Proc({"total_count": 1, "incomplete_results": False, "items": [item]})
        if endpoint.endswith("/timeline") or endpoint.endswith("/comments"):
            return Proc([])
        if "/contents/" in endpoint:
            return Proc({})
        if endpoint.endswith("/pulls") or endpoint.endswith("/commits"):
            return Proc([])
        if endpoint == "repos/o/r1":
            return Proc({"pushed_at": _ts(1)})
        raise AssertionError(f"unexpected subprocess cmd: {cmd}")

    # First run warms the cache (all endpoints cached except 404 contents).
    # Keep contributing present so every call caches 200.
    def fake_run_warm(cmd, capture_output=None, text=None, timeout=None):
        endpoint = cmd[4]
        if "/contents/" in endpoint:
            encoded = base64.b64encode(b"Be kind.").decode("ascii")
            real_calls.append(endpoint)
            return Proc({"content": encoded})
        return fake_run(cmd, capture_output, text, timeout)

    monkeypatch.setattr(checks.subprocess, "run", fake_run_warm)
    first = discover.discover(discover.DiscoverOptions(jobs=1, mode="rest"))
    assert [r["target"] for r in first] == ["o/r1#1"]
    assert first.api_calls == len(real_calls) > 1

    # Second run on warm cache with budget_calls=1 succeeds with 0 real API calls!
    real_calls.clear()
    second = discover.discover(discover.DiscoverOptions(jobs=1, mode="rest", budget_calls=1))
    assert [r["target"] for r in second] == ["o/r1#1"]
    assert real_calls == []
    assert second.api_calls == 0
    assert second.budget_exhausted is False


def test_budget_exceeded_does_not_trigger_graphql_rest_fallback(monkeypatch):
    def fake_gql(*_a, **_kw):
        raise checks.CallBudgetExceeded("cap hit")

    def no_rest(*_a, **_kw):
        raise AssertionError("REST fallback must not run on CallBudgetExceeded")

    monkeypatch.setattr(graphql, "run_checks_graphql", fake_gql)
    monkeypatch.setattr(checks, "run_checks", no_rest)
    with pytest.raises(checks.CallBudgetExceeded):
        graphql.run_checks_with_fallback("o", "r", 1, mode="graphql")


def test_call_budget_refund_restores_slot():
    with checks.call_budget_scope(1) as cb:
        cb.acquire()
        assert cb.exhausted() is True
        cb.refund()
        assert cb.exhausted() is False
        assert cb.used == 0
        cb.acquire()
        with pytest.raises(checks.CallBudgetExceeded):
            cb.acquire()


# --- Two-phase verification: parity, savings, anonymous isolation --------


def _parity_fixture_data():
    """Mixed pool testing every verdict path and scoring signal."""
    ms_open = {"title": "v1.0", "due_on": None, "state": "open"}
    items = [
        _search_item("o", "r_go_engaged", 1, days_ago=1, comments=1, milestone=ms_open),
        _search_item("o", "r_go_plain", 2, days_ago=10, comments=0),
        _search_item("o", "r_closed", 3, days_ago=1, state="closed"),
        _search_item("o", "r_assigned", 4, days_ago=1, assignees=["bob"]),
        _search_item("o", "r_open_pr", 5, days_ago=1),
        _search_item("o", "r_merged_pr", 6, days_ago=1),
        _search_item("o", "r_claimant", 7, days_ago=1, comments=1),
        _search_item("o", "r_stale_claim", 8, days_ago=1, comments=1),
        _search_item("o", "r_design", 9, days_ago=1, labels=["good first issue", "needs design"]),
        _search_item("o", "r_ai_ban", 10, days_ago=1),
        _search_item("o", "r_stale_repo", 11, days_ago=1),
        _search_item("o", "r_low_contrib", 12, days_ago=1),
    ]
    repos = {
        ("o", "r_go_engaged"): {
            "pushed_days_ago": 1,
            "contributors": 5,
            "contributing": "Welcome!",
        },
        ("o", "r_go_plain"): {"pushed_days_ago": 2, "contributors": 4},
        ("o", "r_closed"): {"pushed_days_ago": 1, "contributors": 5},
        ("o", "r_assigned"): {"pushed_days_ago": 1, "contributors": 5},
        ("o", "r_open_pr"): {
            "pushed_days_ago": 1,
            "contributors": 5,
            "prs": {
                50: {
                    "number": 50,
                    "title": "WIP",
                    "state": "open",
                    "merged_at": None,
                    "user": {"id": 99, "login": "dev"},
                    "html_url": "https://github.com/o/r_open_pr/pull/50",
                    "updated_at": _ts(1),
                }
            },
        },
        ("o", "r_merged_pr"): {
            "pushed_days_ago": 1,
            "contributors": 5,
            "prs": {
                60: {
                    "number": 60,
                    "title": "Fix",
                    "state": "closed",
                    "merged_at": _ts(2),
                    "user": {"id": 99, "login": "dev"},
                    "html_url": "https://github.com/o/r_merged_pr/pull/60",
                    "updated_at": _ts(2),
                }
            },
        },
        ("o", "r_claimant"): {"pushed_days_ago": 1, "contributors": 5},
        ("o", "r_stale_claim"): {"pushed_days_ago": 1, "contributors": 5},
        ("o", "r_design"): {"pushed_days_ago": 1, "contributors": 5},
        ("o", "r_ai_ban"): {
            "pushed_days_ago": 1,
            "contributors": 5,
            "contributing": "We do not accept AI-generated PRs.",
        },
        ("o", "r_stale_repo"): {"pushed_days_ago": 60, "contributors": 5},
        ("o", "r_low_contrib"): {"pushed_days_ago": 1, "contributors": 1},
    }
    issues = {
        ("o", "r_go_engaged", 1): {
            "issue": items[0],
            "comments": [_comment("maint", "happy to review a PR", "MEMBER", days_ago=1)],
        },
        ("o", "r_go_plain", 2): {"issue": items[1]},
        ("o", "r_closed", 3): {"issue": items[2]},
        ("o", "r_assigned", 4): {"issue": items[3]},
        ("o", "r_open_pr", 5): {
            "issue": items[4],
            "timeline": [
                {
                    "event": "cross-referenced",
                    "source": {"issue": {"html_url": "https://github.com/o/r_open_pr/pull/50"}},
                }
            ],
        },
        ("o", "r_merged_pr", 6): {
            "issue": items[5],
            "timeline": [
                {
                    "event": "cross-referenced",
                    "source": {"issue": {"html_url": "https://github.com/o/r_merged_pr/pull/60"}},
                }
            ],
        },
        ("o", "r_claimant", 7): {
            "issue": items[6],
            "comments": [_comment("eager", "I'd like to take this!", days_ago=1)],
        },
        ("o", "r_stale_claim", 8): {
            "issue": items[7],
            "comments": [_comment("ghost", "I'd like to take this", days_ago=30)],
        },
        ("o", "r_design", 9): {"issue": items[8]},
        ("o", "r_ai_ban", 10): {"issue": items[9]},
        ("o", "r_stale_repo", 11): {"issue": items[10]},
        ("o", "r_low_contrib", 12): {"issue": items[11]},
    }
    return items, repos, issues


def test_two_phase_parity_with_full_verify(monkeypatch):
    items, repos, issues = _parity_fixture_data()
    full_calls = []
    two_phase_calls = []

    budget.activate(identity="someone")
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, repos, issues, full_calls))
    full = discover.discover(
        discover.DiscoverOptions(
            limit=20,
            min_contributors=3,
            jobs=1,
            allocation="recency",
            mode="rest",
            two_phase=False,
        )
    )

    monkeypatch.setattr(
        checks, "gh_api", _make_multi_repo_api(items, repos, issues, two_phase_calls)
    )
    two_phase = discover.discover(
        discover.DiscoverOptions(
            limit=20,
            min_contributors=3,
            jobs=1,
            allocation="recency",
            mode="rest",
            two_phase=True,
        )
    )

    assert list(two_phase) == list(full)
    assert [r["target"] for r in two_phase] == [
        "o/r_go_engaged#1",
        "o/r_stale_claim#8",
        "o/r_go_plain#2",
    ]
    assert two_phase.total == full.total == 12
    assert two_phase.verified == full.verified == 12
    # Two-phase must spend strictly fewer API calls than single-phase because
    # phase-1 eliminated repos (claimant, merged PR, design label) skip
    # repo_health and ai_policy completely.
    assert two_phase.api_calls < full.api_calls
    for skipped_repo in (
        "r_closed",
        "r_assigned",
        "r_open_pr",
        "r_merged_pr",
        "r_claimant",
        "r_design",
    ):
        assert not any(
            ep.startswith(f"repos/o/{skipped_repo}/contents")
            or ep == f"repos/o/{skipped_repo}"
            or ep == f"repos/o/{skipped_repo}/pulls"
            or ep == f"repos/o/{skipped_repo}/commits"
            for ep, _ in two_phase_calls
        ), f"phase 2 must not fetch repo data for phase-1-eliminated {skipped_repo}"


def test_two_phase_reuses_phase1_comments_for_scoring(monkeypatch):
    items = [_search_item("o", "r1", 1, days_ago=1, comments=1)]
    repos = {("o", "r1"): {"pushed_days_ago": 1, "contributors": 5}}
    issues = {
        ("o", "r1", 1): {
            "issue": items[0],
            "comments": [_comment("maint", "PR welcome", "OWNER", days_ago=1)],
        }
    }
    calls = []
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, repos, issues, calls))
    budget.activate(identity="someone")
    results = discover.discover(discover.DiscoverOptions(jobs=1, mode="rest"))
    assert [r["target"] for r in results] == ["o/r1#1"]
    assert "maintainer replied" in results[0]["why"]
    comment_fetches = [ep for ep, _ in calls if ep == "repos/o/r1/issues/1/comments"]
    assert len(comment_fetches) == 1


def test_anonymous_tier_keeps_single_phase_behavior(monkeypatch):
    items = [_search_item("o", "r1", 1)]
    repos = {("o", "r1"): {"contributors": 3}}
    issues = {("o", "r1", 1): {"issue": items[0]}}
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, repos, issues))
    phase1_calls = []
    full_calls = []
    real_run_checks = checks.run_checks
    real_phase1 = checks.run_phase1_checks

    def spy_full(*a, **kw):
        full_calls.append(a)
        return real_run_checks(*a, **kw)

    def spy_phase1(*a, **kw):
        phase1_calls.append(a)
        return real_phase1(*a, **kw)

    monkeypatch.setattr(checks, "run_checks", spy_full)
    monkeypatch.setattr(checks, "run_phase1_checks", spy_phase1)

    budget.activate(identity=None)
    discover.discover(discover.DiscoverOptions(jobs=1, mode="rest"))
    assert len(full_calls) == 1
    assert phase1_calls == []

    full_calls.clear()
    budget.reset()
    budget.activate(identity="someone")
    discover.discover(discover.DiscoverOptions(jobs=1, mode="rest"))
    assert len(phase1_calls) == 1
    assert full_calls == []


def test_two_phase_graphql_skips_comment_fetch_on_non_go(monkeypatch):
    items = [_search_item("o", "r1", 1), _search_item("o", "r2", 2)]
    repos = {
        ("o", "r1"): {"contributors": 3},
        ("o", "r2"): {"contributors": 3},
    }
    issues = {("o", "r1", 1): {"issue": items[0]}, ("o", "r2", 2): {"issue": items[1]}}
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, repos, issues))
    comment_fetches = []

    def fake_gql(owner, repo, number, me=None, mode="graphql", session=None, thresholds=None):
        return {
            "target": f"{owner}/{repo}#{number}",
            "issue": {
                "state": "closed" if number == 1 else "open",
                "title": f"issue {number}",
                "labels": [],
                "assignees": [],
                "comment_count": 0,
                "author": "alice",
                "author_id": _uid("alice"),
                "url": f"https://github.com/{owner}/{repo}/issues/{number}",
                "created_at": "2026-01-01T00:00:00Z",
            },
            "linked_prs": [],
            "claimants": [],
            "ai_policy": {"verdict": "none-found", "snippet": "", "source": None},
            "repo_health": {
                "pushed_at": _ts(1),
                "pushed_recently": True,
                "recent_merges": 1,
                "contributors": 3,
                "contributors_window_days": 90,
            },
        }

    def spy_fetch_comments(owner, repo, number):
        comment_fetches.append(number)
        return [], False

    monkeypatch.setattr(graphql, "run_checks_graphql", fake_gql)
    monkeypatch.setattr(checks, "fetch_comments", spy_fetch_comments)
    budget.activate(identity="someone")
    results = discover.discover(discover.DiscoverOptions(jobs=1, mode="graphql"))
    assert [r["target"] for r in results] == ["o/r2#2"]
    assert comment_fetches == [2]


# --- Spend summary output --------------------------------------------------


def test_spend_summary_printed_on_stderr_and_stdout_stays_clean(monkeypatch, capsys):
    items = [_search_item("o", "r1", 1), _search_item("o", "r2", 2, state="closed")]
    repos = {("o", "r1"): {"contributors": 3}, ("o", "r2"): {"contributors": 3}}
    issues = {("o", "r1", 1): {"issue": items[0]}, ("o", "r2", 2): {"issue": items[1]}}
    calls = []
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, repos, issues, calls))
    monkeypatch.setattr(checks, "rate_limit_snapshot", lambda: None)
    monkeypatch.setattr(checks, "_github_identity", lambda: "someone")

    assert cli.main(["--discover", "--rest", "--jobs", "1"]) == 0
    out = capsys.readouterr()
    assert len(out.out.strip().splitlines()) == 1
    assert out.out.strip().startswith("3  o/r1#1")
    expected_calls = len(calls)
    assert f"verified 2 candidates, {expected_calls} API calls, 1 GO" in out.err
    assert "verified " not in out.out


def test_spend_summary_formats_thousands_and_singular(monkeypatch, capsys):
    monkeypatch.setattr(checks, "_github_identity", lambda: "someone")
    monkeypatch.setattr(
        discover,
        "discover",
        lambda _opts: discover.DiscoverResults(
            [
                {
                    "target": "o/r#1",
                    "score": 3,
                    "why": ["ok"],
                    "verdict": "GO",
                    "reasons": [],
                    "findings": {},
                    "friendly_labels": [],
                    "welcoming": [],
                }
            ],
            total=200,
            verified=200,
            api_calls=1140,
        ),
    )
    assert cli.main(["--discover"]) == 0
    out = capsys.readouterr()
    assert "verified 200 candidates, 1,140 API calls, 1 GO" in out.err

    monkeypatch.setattr(
        discover,
        "discover",
        lambda _opts: discover.DiscoverResults([], total=1, verified=1, api_calls=1),
    )
    assert cli.main(["--discover"]) == 0
    out = capsys.readouterr()
    assert "verified 1 candidate, 1 API call, 0 GO" in out.err


def test_budget_calls_zero_on_cold_search_stops_cleanly(monkeypatch):
    def no_search(*_a, **_kw):
        raise AssertionError("gh_api must not be reached once budget_calls=0")

    monkeypatch.setattr(checks, "gh_api", no_search)
    results = discover.discover(discover.DiscoverOptions(budget_calls=0))
    assert results == []
    assert results.budget_exhausted is True
    assert results.truncated is True
    assert results.api_calls == 0


def test_budget_calls_hit_during_me_resolution(monkeypatch):
    items = [_search_item("o", "r1", 1)]
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, {}, {}))
    results = discover.discover(discover.DiscoverOptions(me="someone", budget_calls=1))
    assert results == []
    assert results.budget_exhausted is True
    assert results.truncated is True
    assert results.api_calls == 1


def test_two_phase_handles_phase1_and_phase2_errors_and_phase2_budget(monkeypatch):
    items = [_search_item("o", f"r{i}", i) for i in range(1, 5)]
    repos = {("o", f"r{i}"): {"contributors": 3, "contributing": "Welcome!"} for i in range(1, 5)}
    issues = {("o", f"r{i}", i): {"issue": items[i - 1]} for i in range(1, 5)}
    base = _make_multi_repo_api(items, repos, issues)

    def flaky(endpoint, params=None):
        if endpoint == "repos/o/r2/issues/2/timeline":
            raise checks.TakenError("phase1 timeline boom")
        if endpoint == "repos/o/r3/pulls":
            raise checks.TakenError("phase2 repo health boom")
        return base(endpoint, params)

    monkeypatch.setattr(checks, "gh_api", flaky)
    budget.activate(identity="someone")
    # search (1) + r1 (10) + r2 phase1 error (1) + r3 phase1(2)+phase2 error(8) = 22 calls;
    # r4 finishes phase1 (2 -> 24) and hits budget_calls=25 inside phase2.
    results = discover.discover(
        discover.DiscoverOptions(jobs=1, allocation="recency", mode="rest", budget_calls=25)
    )
    assert [r["target"] for r in results] == ["o/r1#1"]
    assert results.errors == 2
    assert results.budget_exhausted is True
    assert results.api_calls == 25


def test_two_phase_parallel_bandit_matches_full_verify(monkeypatch):
    items, repos, issues = _parity_fixture_data()
    budget.activate(identity="someone")
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, repos, issues))
    full = discover.discover(
        discover.DiscoverOptions(
            limit=20, min_contributors=3, jobs=4, allocation="bandit", mode="rest", two_phase=False
        )
    )
    two_phase = discover.discover(
        discover.DiscoverOptions(
            limit=20, min_contributors=3, jobs=4, allocation="bandit", mode="rest", two_phase=True
        )
    )
    assert [r["target"] for r in two_phase] == [r["target"] for r in full]
    assert [r["score"] for r in two_phase] == [r["score"] for r in full]


def test_phase2_submit_raise_restores_survivor_queue():
    candidates = [("o", "r", 1, {"number": 1})]
    options = discover.DiscoverOptions(two_phase=True, jobs=1)
    verifier = discover._RollingVerifier(candidates, options, limit=5)
    survivor = ({"issue": {}}, [], [])
    verifier.phase2_queue.append((0, survivor))

    class ExplodingPool:
        def submit(self, *_a, **_kw):
            raise RuntimeError("pool shut down")

    pool = ExplodingPool()
    with pytest.raises(RuntimeError, match="shut down"):
        verifier.submit_next(pool)
    assert list(verifier.phase2_queue) == [(0, survivor)]
    assert verifier.in_flight == {}


# --- PR review fixes: transport budget, GraphQL two-phase, cache/304, contextvars ---


def test_httpx_auth_fallback_does_not_double_count_rest(monkeypatch):
    monkeypatch.setenv("TAKEN_TRANSPORT", "httpx")
    monkeypatch.setattr(checks, "_CACHE_ENABLED", False)
    monkeypatch.setattr(transport, "_resolve_bearer", lambda: None)

    class Proc:
        returncode = 0
        stdout = json.dumps({"state": "closed", "title": "x"})
        stderr = ""

    monkeypatch.setattr(checks.subprocess, "run", lambda *_a, **_kw: Proc())
    with checks.call_budget_scope(1) as cb:
        data = checks.gh_api("repos/o/r/issues/1")
        assert data["state"] == "closed"
        assert cb.used == 1
        assert checks.api_stats_data()["calls"] == {"repos/o/r/issues/1": 1}


def test_httpx_auth_fallback_does_not_double_count_graphql(monkeypatch):
    monkeypatch.setattr(checks, "_CACHE_ENABLED", False)
    monkeypatch.setattr(transport, "_resolve_bearer", lambda: None)

    class Proc:
        returncode = 0
        stdout = json.dumps({"state": "closed", "title": "x", "labels": [], "assignees": []})
        stderr = ""

    monkeypatch.setattr(checks.subprocess, "run", lambda *_a, **_kw: Proc())
    with checks.call_budget_scope(1) as cb:
        findings = graphql.run_checks_with_fallback("o", "r", 1, mode="httpx")
        assert findings["transport"] == "rest"
        assert "httpx" in findings["transport_fallback"]
        assert cb.used == 1
        assert checks.api_stats_data()["calls"] == {"repos/o/r/issues/1": 1}


def test_httpx_401_refresh_retry_counts_each_http_request_rest(monkeypatch):
    monkeypatch.setenv("TAKEN_TRANSPORT", "httpx")
    monkeypatch.setattr(checks, "_CACHE_ENABLED", False)
    tokens = iter(["expired-token", "fresh-token", "expired-token", "fresh-token"])
    monkeypatch.setattr(transport, "_resolve_bearer", lambda: next(tokens))
    monkeypatch.setattr(transport, "_surrogate", "stale-surrogate")
    monkeypatch.setattr(transport, "_clear_surrogate", lambda: None)
    sent = []

    def fake_single_get(endpoint, params, bearer, timeout, etag=None):
        sent.append(bearer)
        if len(sent) % 2 == 1:
            return 401, "", {}
        return 200, json.dumps({"ok": True}), {}

    monkeypatch.setattr(transport, "_single_get", fake_single_get)

    with checks.call_budget_scope(1) as cb1:
        with pytest.raises(checks.CallBudgetExceeded):
            checks.gh_api("repos/o/r")
        assert sent == ["expired-token"]
        assert cb1.used == 1

    sent.clear()
    with checks.call_budget_scope(2) as cb2:
        data = checks.gh_api("repos/o/r")
        assert data == {"ok": True}
        assert sent == ["expired-token", "fresh-token"]
        assert cb2.used == 2


def test_httpx_401_refresh_retry_counts_each_http_request_graphql(monkeypatch):
    monkeypatch.setattr(checks, "_CACHE_ENABLED", False)
    tokens = iter(["expired-token", "fresh-token", "expired-token", "fresh-token"])
    monkeypatch.setattr(transport, "_resolve_bearer", lambda: next(tokens))
    monkeypatch.setattr(transport, "_surrogate", "stale-surrogate")
    monkeypatch.setattr(transport, "_clear_surrogate", lambda: None)
    posts = []

    def fake_post(query, variables, bearer, timeout):
        posts.append(bearer)
        if len(posts) % 2 == 1:
            return 401, ""
        return 200, json.dumps({"data": {"viewer": {"login": "alice"}}})

    monkeypatch.setattr(transport, "_single_graphql_post", fake_post)

    with checks.call_budget_scope(1) as cb1:
        with pytest.raises(checks.CallBudgetExceeded):
            graphql.graphql_via_httpx("query Q { x }", {})
        assert posts == ["expired-token"]
        assert cb1.used == 1

    posts.clear()
    with checks.call_budget_scope(2) as cb2:
        payload = graphql.graphql_via_httpx("query Q { x }", {})
        assert payload["data"]["viewer"]["login"] == "alice"
        assert posts == ["expired-token", "fresh-token"]
        assert cb2.used == 2


def _gql_phase_fixture():
    items = [
        _search_item("o", "r_go", 1, days_ago=1),
        _search_item("o", "r_banned", 2, days_ago=1),
        _search_item("o", "r_closed", 3, days_ago=1),
        _search_item("o", "r_claimed", 4, days_ago=1),
    ]
    issues = {
        ("o", "r_go", 1): {"state": "OPEN", "comments": []},
        ("o", "r_banned", 2): {"state": "OPEN", "comments": []},
        ("o", "r_closed", 3): {"state": "CLOSED", "comments": []},
        ("o", "r_claimed", 4): {
            "state": "OPEN",
            "comments": [
                {
                    "author": {"login": "claimer", "databaseId": _uid("claimer")},
                    "body": "I'll take this",
                    "createdAt": _ts(1),
                    "url": "https://github.com/o/r_claimed/issues/4#issuecomment-1",
                }
            ],
        },
    }
    repos = {
        "r_go": {"contributors": 4, "ai_text": "Be kind."},
        "r_banned": {"contributors": 4, "ai_text": "We do not accept AI-generated PRs."},
        "r_closed": {"contributors": 4, "ai_text": "Be kind."},
        "r_claimed": {"contributors": 4, "ai_text": "Be kind."},
    }
    return items, issues, repos


def _make_gql_query_handler(issues, repos, call_log):
    def issue_block(owner, repo, number):
        spec = issues[(owner, repo, number)]
        c_nodes = spec.get("comments", [])
        return {
            "state": spec.get("state", "OPEN"),
            "title": f"{repo} issue {number}",
            "url": f"https://github.com/{owner}/{repo}/issues/{number}",
            "createdAt": _ts(10),
            "author": {"login": "alice", "databaseId": _uid("alice")},
            "milestone": None,
            "assignees": {"nodes": []},
            "labels": {
                "totalCount": 0,
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [],
            },
            "comments": {
                "totalCount": len(c_nodes),
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": c_nodes,
            },
            "timelineItems": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [],
            },
        }

    def repo_block(repo):
        spec = repos[repo]
        ai_text = spec.get("ai_text")
        return {
            "pushedAt": _ts(1),
            "ai1": {"text": ai_text} if ai_text is not None else None,
            "ai2": None,
            "ai3": None,
            "ai4": None,
            "mergedPRs": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{"mergedAt": _ts(2), "updatedAt": _ts(2)}],
            },
            "defaultBranchRef": {
                "target": {
                    "history": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            {
                                "author": {
                                    "user": {"login": f"dev{k}", "databaseId": _uid(f"dev{k}")},
                                    "email": None,
                                }
                            }
                            for k in range(spec.get("contributors", 3))
                        ],
                    }
                }
            },
        }

    def fake_gql(query, variables):
        call_log.append((query, dict(variables)))
        owner = variables["owner"]
        repo = variables["repo"]
        if query == graphql.PHASE1_ISSUE_QUERY:
            repo_data = {"issue": issue_block(owner, repo, variables["number"])}
        elif query == graphql.REPO_STAGES_QUERY:
            repo_data = repo_block(repo)
        else:
            repo_data = {**repo_block(repo), "issue": issue_block(owner, repo, variables["number"])}
        return {
            "data": {
                "repository": repo_data,
                "rateLimit": {"limit": 5000, "cost": 1, "remaining": 4999, "resetAt": None},
            }
        }

    return fake_gql


def test_graphql_two_phase_eliminates_before_repo_stages_and_filters_phase2(monkeypatch):
    items, issues, repos = _gql_phase_fixture()
    gql_calls = []
    comment_fetches = []

    monkeypatch.setattr(
        discover,
        "_collect_candidates",
        lambda *_a, **_kw: (
            [
                ("o", item["repository_url"].rsplit("/", 1)[-1], item["number"], item)
                for item in items
            ],
            [("good first issue", len(items), len(items))],
            [],
        ),
    )
    monkeypatch.setattr(
        graphql, "graphql_via_gh", _make_gql_query_handler(issues, repos, gql_calls)
    )
    monkeypatch.setattr(
        checks,
        "fetch_comments",
        lambda owner, repo, num: (comment_fetches.append(repo) or [], False),
    )
    budget.activate(identity="someone")

    results = discover.discover(discover.DiscoverOptions(jobs=1, mode="graphql"))
    assert [r["target"] for r in results] == ["o/r_go#1"]
    phase1_repos = {v["repo"] for q, v in gql_calls if q == graphql.PHASE1_ISSUE_QUERY}
    phase2_repos = {v["repo"] for q, v in gql_calls if q == graphql.REPO_STAGES_QUERY}
    assert phase1_repos == {"r_go", "r_banned", "r_closed", "r_claimed"}
    assert phase2_repos == {"r_go", "r_banned"}
    assert all(q in (graphql.PHASE1_ISSUE_QUERY, graphql.REPO_STAGES_QUERY) for q, _ in gql_calls)
    assert comment_fetches == ["r_go"]


def test_graphql_two_phase_matches_full_graphql_and_memoizes_same_repo(monkeypatch):
    items = [
        _search_item("o", "shared", 10, days_ago=1, comments=1),
        _search_item("o", "shared", 11, days_ago=2),
        _search_item("o", "shared", 12, days_ago=1, state="closed"),
    ]
    issues = {
        ("o", "shared", 10): {"state": "OPEN", "comments": []},
        ("o", "shared", 11): {"state": "OPEN", "comments": []},
        ("o", "shared", 12): {"state": "CLOSED", "comments": []},
    }
    repos = {"shared": {"contributors": 4, "ai_text": "Welcome contributors."}}
    gql_calls = []

    monkeypatch.setattr(
        discover,
        "_collect_candidates",
        lambda *_a, **_kw: (
            [("o", "shared", item["number"], item) for item in items],
            [("good first issue", len(items), len(items))],
            [],
        ),
    )
    monkeypatch.setattr(
        graphql, "graphql_via_gh", _make_gql_query_handler(issues, repos, gql_calls)
    )
    monkeypatch.setattr(checks, "fetch_comments", lambda *_a, **_kw: ([], False))
    budget.activate(identity="someone")

    two_phase = discover.discover(discover.DiscoverOptions(jobs=1, mode="graphql", two_phase=True))
    repo_stage_calls = [v for q, v in gql_calls if q == graphql.REPO_STAGES_QUERY]
    assert len(repo_stage_calls) == 1

    gql_calls.clear()
    full = discover.discover(discover.DiscoverOptions(jobs=1, mode="graphql", two_phase=False))
    assert (
        [r["target"] for r in two_phase]
        == [r["target"] for r in full]
        == ["o/shared#10", "o/shared#11"]
    )
    assert [r["score"] for r in two_phase] == [r["score"] for r in full]


def test_graphql_two_phase_fallback_to_rest_in_phase1_and_phase2(monkeypatch):
    items = [
        _search_item("o", "r1", 1, days_ago=1),
        _search_item("o", "r2", 2, days_ago=1),
    ]
    issues = {("o", "r1", 1): {"state": "OPEN"}, ("o", "r2", 2): {"state": "OPEN"}}
    repos = {
        "r1": {"contributors": 4, "ai_text": "Welcome"},
        "r2": {"contributors": 4, "ai_text": "We do not accept AI-generated PRs."},
    }
    gql_calls = []
    base_gql = _make_gql_query_handler(issues, repos, gql_calls)

    def flaky_gql(query, variables):
        if query == graphql.PHASE1_ISSUE_QUERY and variables["repo"] == "r1":
            raise checks.TakenError("phase1 gql error")
        if query == graphql.REPO_STAGES_QUERY and variables["repo"] == "r2":
            raise checks.TakenError("phase2 gql error")
        return base_gql(query, variables)

    rest_repos = {
        ("o", "r1"): {"contributors": 4, "contributing": "Welcome"},
        ("o", "r2"): {"contributors": 4, "contributing": "We do not accept AI-generated PRs."},
    }
    rest_issues = {("o", "r1", 1): {"issue": items[0]}, ("o", "r2", 2): {"issue": items[1]}}
    monkeypatch.setattr(
        discover,
        "_collect_candidates",
        lambda *_a, **_kw: (
            [
                ("o", "r1", 1, items[0]),
                ("o", "r2", 2, items[1]),
            ],
            [("good first issue", 2, 2)],
            [],
        ),
    )
    monkeypatch.setattr(graphql, "graphql_via_gh", flaky_gql)
    monkeypatch.setattr(checks, "gh_api", _make_multi_repo_api(items, rest_repos, rest_issues))
    budget.activate(identity="someone")

    results = discover.discover(discover.DiscoverOptions(jobs=1, mode="graphql"))
    assert [r["target"] for r in results] == ["o/r1#1"]
    assert results[0]["findings"]["transport"] == "rest"


def test_budget_cap_still_completes_warm_cached_and_payload_candidates(monkeypatch, tmp_path):
    class Proc:
        def __init__(self, payload):
            self.returncode = 0
            self.stdout = json.dumps(payload)
            self.stderr = ""

    monkeypatch.setenv("TAKEN_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(checks, "_CACHE_ENABLED", True)
    monkeypatch.setattr(checks, "_IDENTITY", 12345)
    monkeypatch.setattr(checks, "_IDENTITY_FETCHED", True)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 9, 4, 0, 0, tzinfo=tz or timezone.utc)

    monkeypatch.setattr(checks, "datetime", FixedDatetime)

    item1 = _search_item("o", "r1", 1, days_ago=1)
    item2 = _search_item("o", "r2", 2, days_ago=1)
    item3_closed = _search_item("o", "r3", 3, days_ago=1, state="closed")
    search_items = [item2]
    all_items = [item1, item2, item3_closed]
    real_calls = []

    def fake_run(cmd, capture_output=None, text=None, timeout=None):
        endpoint = cmd[4]
        real_calls.append(endpoint)
        if endpoint == "search/issues":
            return Proc(
                {
                    "total_count": len(search_items),
                    "incomplete_results": False,
                    "items": search_items,
                }
            )
        if endpoint.endswith("/timeline") or endpoint.endswith("/comments"):
            return Proc([])
        if "/contents/" in endpoint:
            return Proc({"content": base64.b64encode(b"Be kind.").decode("ascii")})
        if endpoint.endswith("/pulls") or endpoint.endswith("/commits"):
            return Proc([])
        if endpoint.startswith("repos/o/"):
            return Proc({"pushed_at": _ts(1)})
        raise AssertionError(f"unexpected subprocess cmd: {cmd}")

    monkeypatch.setattr(checks.subprocess, "run", fake_run)
    # Warm cache for o/r2#2 only.
    warm = discover.discover(discover.DiscoverOptions(jobs=1, mode="rest"))
    assert [r["target"] for r in warm] == ["o/r2#2"]

    search_items = all_items
    real_calls.clear()
    # budget_calls=1 lets search run (1 call, hitting cap), yet cached r2#2 and
    # payload-decided closed r3#3 still complete with 0 extra network calls.
    monkeypatch.setattr(
        discover,
        "_collect_candidates",
        lambda *_a, **_kw: (
            [
                ("o", "r1", 1, item1),
                ("o", "r2", 2, item2),
                ("o", "r3", 3, item3_closed),
            ],
            [("good first issue", 3, 3)],
            [],
        ),
    )
    partial = discover.discover(
        discover.DiscoverOptions(jobs=1, mode="rest", allocation="recency", budget_calls=1)
    )
    assert [r["target"] for r in partial] == ["o/r2#2"]
    assert partial.budget_exhausted is True
    assert partial.api_calls == 1
    assert real_calls == ["repos/o/r1/issues/1/timeline"]


def test_budget_304_refund_reopens_budget_for_next_cold_candidate(monkeypatch, tmp_path):
    monkeypatch.setenv("TAKEN_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("TAKEN_TRANSPORT", "httpx")
    monkeypatch.setattr(checks, "_CACHE_ENABLED", True)
    monkeypatch.setattr(checks, "_IDENTITY", 12345)
    monkeypatch.setattr(checks, "_IDENTITY_FETCHED", True)
    monkeypatch.setattr(transport, "_resolve_bearer", lambda: "token")

    # Seed an expired ETag entry for r1/issues/1 so its first check triggers a 304 refund.
    key = checks._cache_key("repos/o/r1/issues/1", None)
    namespaced = checks._namespaced_key(key)
    path = checks._cache_file(namespaced)
    import os

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "fetched_at": time.time() - 999999,
                "etag": '"v1"',
                "data": {
                    "state": "closed",
                    "title": "closed",
                    "labels": [],
                    "assignees": [],
                    "comments": 0,
                    "user": {"id": 1, "login": "a"},
                    "html_url": "https://github.com/o/r1/issues/1",
                    "created_at": _ts(5),
                },
            },
            handle,
        )

    seen_calls = []

    def fake_single_get(endpoint, params, bearer, timeout, etag=None):
        seen_calls.append((endpoint, etag))
        if endpoint == "repos/o/r1/issues/1" and etag == '"v1"':
            return 304, "", {"etag": '"v1"'}
        return 200, json.dumps({"state": "closed", "title": "closed"}), {}

    monkeypatch.setattr(transport, "_single_get", fake_single_get)
    # Remove required payload fields so both candidates execute GETs.
    monkeypatch.setattr(
        discover,
        "_collect_candidates",
        lambda *_a, **_kw: (
            [
                ("o", "r1", 1, {"number": 1, "updated_at": _ts(1)}),
                ("o", "r2", 2, {"number": 2, "updated_at": _ts(1)}),
            ],
            [("good first issue", 2, 2)],
            [],
        ),
    )

    results = discover.discover(
        discover.DiscoverOptions(jobs=1, mode="rest", allocation="recency", budget_calls=1)
    )
    assert results == []
    assert results.verified == 2
    assert results.budget_exhausted is False
    assert results.api_calls == 1
    assert seen_calls == [("repos/o/r1/issues/1", '"v1"'), ("repos/o/r2/issues/2", None)]


def test_concurrent_discover_calls_isolate_call_budgets(monkeypatch):
    items = [_search_item("o", f"r{i}", i) for i in range(1, 4)]
    repos = {("o", f"r{i}"): {"contributors": 3} for i in range(1, 4)}
    issues = {("o", f"r{i}", i): {"issue": items[i - 1]} for i in range(1, 4)}
    base = _make_multi_repo_api(items, repos, issues)
    barrier = threading.Barrier(2)

    def synchronized_api(endpoint, params=None):
        if endpoint == "repos/o/r1/issues/1/timeline":
            barrier.wait(timeout=5)
        return base(endpoint, params)

    monkeypatch.setattr(checks, "gh_api", synchronized_api)
    out = {}

    def run_tight():
        out["tight"] = discover.discover(
            discover.DiscoverOptions(jobs=2, mode="rest", allocation="recency", budget_calls=2)
        )

    def run_wide():
        out["wide"] = discover.discover(
            discover.DiscoverOptions(jobs=2, mode="rest", allocation="recency", budget_calls=50)
        )

    t1 = threading.Thread(target=run_tight)
    t2 = threading.Thread(target=run_wide)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert out["tight"].budget_exhausted is True
    assert out["tight"].api_calls == 2
    assert out["wide"].budget_exhausted is False
    assert len(out["wide"]) == 3


def test_spend_summary_api_calls_matches_budget_report_with_rate_limit(monkeypatch, capsys):
    class Proc:
        def __init__(self, payload):
            self.returncode = 0
            self.stdout = json.dumps(payload)
            self.stderr = ""

    items = [_search_item("o", "r1", 1)]
    repos = {("o", "r1"): {"contributors": 3}}
    issues = {("o", "r1", 1): {"issue": items[0]}}
    base = _make_multi_repo_api(items, repos, issues)

    monkeypatch.setattr(checks, "gh_api", base)
    monkeypatch.setattr(checks, "_github_identity", lambda: "someone")
    monkeypatch.setattr(
        checks.subprocess,
        "run",
        lambda *_a, **_kw: Proc(
            {
                "resources": {
                    "core": {"remaining": 4999, "limit": 5000, "reset": 0},
                    "search": {"remaining": 29, "limit": 30, "reset": 0},
                    "graphql": {"remaining": 4999, "limit": 5000, "reset": 0},
                }
            }
        ),
    )

    assert cli.main(["--discover", "--rest", "--jobs", "1", "--json"]) == 0
    out = capsys.readouterr()
    payload = json.loads(out.out)
    spend = payload["api_calls"]
    reported = checks.budget_report()["requests_used"]
    assert spend == reported
    assert f"{spend} API calls" in out.err
    assert f"{reported} requests used" in out.err


def test_authenticated_pool_above_1000_caps_and_warns(monkeypatch):
    budget.activate(identity="someone")
    warnings = []
    seen_per_page = []

    def fake_api(endpoint, params=None):
        seen_per_page.append((params or {}).get("per_page"))
        return {"total_count": 0, "incomplete_results": False, "items": []}

    monkeypatch.setattr(checks, "gh_api", fake_api)
    results = discover.discover(
        discover.DiscoverOptions(pool=1500, on_budget_warning=warnings.append)
    )
    assert results == []
    assert seen_per_page == ["100"]
    assert any("1,000" in w or "1000" in w for w in warnings)


def test_budget_calls_and_stop_after_concurrent_workers(monkeypatch):
    items = [_search_item("o", f"r{i}", i, days_ago=1) for i in range(1, 13)]
    repos = {("o", f"r{i}"): {"pushed_days_ago": 1, "contributors": 3} for i in range(1, 13)}
    issues = {("o", f"r{i}", i): {"issue": items[i - 1]} for i in range(1, 13)}
    calls = []
    monkeypatch.setattr(
        checks, "gh_api", _make_multi_repo_api(items, repos, issues, call_log=calls)
    )
    budget.activate(identity="someone")

    capped = discover.discover(
        discover.DiscoverOptions(jobs=4, mode="rest", allocation="recency", budget_calls=15)
    )
    assert capped.budget_exhausted is True
    assert capped.api_calls <= 15
    assert len(calls) <= 15

    calls.clear()
    stopped = discover.discover(
        discover.DiscoverOptions(jobs=4, mode="rest", allocation="recency", stop_after=2, limit=10)
    )
    assert len(stopped) == 2
    assert stopped.truncated is True


# --- Integration with upstream --topic discovery ---------------------------


def test_topic_with_labels_pool_stop_after_and_graphql_two_phase(monkeypatch):
    items = [
        _search_item("o", "r1", 1, days_ago=1),
        _search_item("o", "r2", 2, days_ago=2, state="closed"),
        _search_item("o", "r3", 3, days_ago=3),
    ]
    seen_searches = []

    def fake_rest(endpoint, params=None):
        seen_searches.append((endpoint, dict(params or {})))
        if endpoint == "search/repositories":
            return {
                "total_count": 3,
                "incomplete_results": False,
                "items": [{"full_name": f"o/r{i}"} for i in range(1, 4)],
            }
        if endpoint == "search/issues":
            return {"total_count": 3, "incomplete_results": False, "items": items}
        raise AssertionError(f"unexpected REST call: {endpoint}")

    issues = {
        ("o", "r1", 1): {"state": "OPEN"},
        ("o", "r2", 2): {"state": "CLOSED"},
        ("o", "r3", 3): {"state": "OPEN"},
    }
    repos = {
        "r1": {"contributors": 4, "ai_text": "Be kind."},
        "r2": {"contributors": 4, "ai_text": "Be kind."},
        "r3": {"contributors": 4, "ai_text": "Be kind."},
    }
    gql_calls = []

    monkeypatch.setattr(checks, "gh_api", fake_rest)
    monkeypatch.setattr(
        graphql, "graphql_via_gh", _make_gql_query_handler(issues, repos, gql_calls)
    )
    monkeypatch.setattr(checks, "fetch_comments", lambda *_a, **_kw: ([], False))
    budget.activate(identity="someone")

    results = discover.discover(
        discover.DiscoverOptions(
            jobs=1,
            mode="graphql",
            topic="game",
            labels="good first issue,enhancement",
            pool=120,
            stop_after=1,
            allocation="recency",
        )
    )
    assert len(results) == 1
    assert results[0]["target"] == "o/r1#1"
    assert results.topic_repos == 3
    assert seen_searches[0][1]["sort"] == "stars"
    assert 'label:"good first issue","enhancement"' in seen_searches[1][1]["q"]
    assert seen_searches[1][1]["per_page"] == "100"
    phase2_repos = {v["repo"] for q, v in gql_calls if q == graphql.REPO_STAGES_QUERY}
    assert phase2_repos == {"r1"}


def test_topic_respects_budget_calls_and_pool_zero(monkeypatch):
    def fake_api(endpoint, params=None):
        if endpoint == "search/repositories":
            return {
                "total_count": 2,
                "incomplete_results": False,
                "items": [{"full_name": "o/r1"}, {"full_name": "o/r2"}],
            }
        raise AssertionError(f"unexpected endpoint: {endpoint}")

    monkeypatch.setattr(checks, "gh_api", fake_api)
    budget.activate(identity="someone")

    zero = discover.discover(discover.DiscoverOptions(topic="game", budget_calls=0))
    assert zero == []
    assert zero.budget_exhausted is True
    assert zero.api_calls == 0

    one = discover.discover(discover.DiscoverOptions(topic="game", budget_calls=1))
    assert one == []
    assert one.budget_exhausted is True
    assert one.topic_repos == 2
    assert one.api_calls == 1

    pooled_zero = discover.discover(discover.DiscoverOptions(topic="game", pool=0))
    assert pooled_zero == []
    assert pooled_zero.topic_repos is None
    assert pooled_zero.api_calls == 0
