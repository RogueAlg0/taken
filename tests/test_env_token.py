"""Running on a token from the environment, without the `gh` CLI (issue #80).

Hermetic: the network is an httpx.MockTransport or a fake connection, and
`gh` is a stubbed subprocess.run.
"""

import json
import subprocess
from types import SimpleNamespace

import httpx
import pytest

from taken import budget, checks, discover, graphql, mcp_server, transport
from taken.cli import main

TOKEN = "test-token"
USER = {"id": 7, "login": "Octo"}
RATE_LIMIT = {"resources": {"core": {"limit": 5000, "remaining": 4999, "reset": 1893456000}}}


@pytest.fixture(autouse=True)
def fresh_transport(monkeypatch, tmp_path):
    monkeypatch.setattr(transport, "_client", None)
    monkeypatch.setattr(transport, "_surrogate", None)
    monkeypatch.setattr(transport, "_broker_entry_fn", lambda: None)
    monkeypatch.setattr(transport, "_load_throttle", lambda: None)
    monkeypatch.setattr(transport, "_rate_limit_state", {"remaining": None, "reset": None})
    monkeypatch.setenv("TAKEN_CACHE_DIR", str(tmp_path / "cache"))


@pytest.fixture
def no_gh(monkeypatch):
    """`gh` is not on PATH."""

    def missing(cmd, **_kwargs):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(subprocess, "run", missing)


@pytest.fixture
def github(monkeypatch):
    """Serve api.github.com from `routes`; return the requests it received."""
    requests = []
    routes = {
        "/user": lambda _request: httpx.Response(200, json=USER),
        "/rate_limit": lambda _request: httpx.Response(200, json=RATE_LIMIT),
        "/repos/o/r": lambda _request: httpx.Response(200, json={"full_name": "o/r"}),
    }

    def handler(request):
        requests.append(request)
        return routes[request.url.path](request)

    client = httpx.Client(**transport._client_kwargs(), transport=httpx.MockTransport(handler))
    monkeypatch.setattr(transport, "_client", client)
    yield SimpleNamespace(requests=requests, routes=routes)
    client.close()


def _gh(monkeypatch, returncode=0, stdout="", stderr=""):
    """Stub `gh`; return the list of commands it was called with."""
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


# --- which token, which transport -------------------------------------------


@pytest.mark.parametrize(
    ("gh_token", "github_token", "expected"),
    [
        (None, None, None),
        ("a", None, "a"),
        (None, "b", "b"),
        ("a", "b", "a"),
        ("", "b", "b"),
        (" a\n", None, "a"),
        ("a\nb", "c", "c"),
        ("a\u00e9", None, None),
    ],
)
def test_env_token(monkeypatch, gh_token, github_token, expected):
    for name, value in (("GH_TOKEN", gh_token), ("GITHUB_TOKEN", github_token)):
        if value is not None:
            monkeypatch.setenv(name, value)
    assert transport.env_token() == expected
    assert transport.has_credential() is (expected is not None)


@pytest.mark.parametrize(
    ("choice", "token", "expected"),
    [
        (None, None, False),
        (None, TOKEN, True),
        ("", TOKEN, True),
        ("httpx", None, True),
        ("subprocess", TOKEN, False),
    ],
)
def test_token_selects_httpx_unless_told_otherwise(monkeypatch, choice, token, expected):
    if choice is not None:
        monkeypatch.setenv("TAKEN_TRANSPORT", choice)
    if token is not None:
        monkeypatch.setenv("GH_TOKEN", token)
    assert transport.use_httpx() is expected


# --- a token and no gh ------------------------------------------------------


def test_token_serves_rest_identity_and_rate_limit_without_gh(monkeypatch, no_gh, github):
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    assert checks.gh_api("repos/o/r") == {"full_name": "o/r"}
    assert checks._github_identity() == 7
    assert checks._IDENTITY_LOGIN == "octo"
    assert checks.rate_limit_snapshot()["core_remaining"] == 4999
    assert budget.activate() == budget.TIER_AUTHENTICATED
    assert {r.headers["authorization"] for r in github.requests} == {f"Bearer {TOKEN}"}
    # Cached under the numeric identity, so the second read sends nothing.
    sent = len(github.requests)
    assert checks.gh_api("repos/o/r") == {"full_name": "o/r"}
    assert len(github.requests) == sent
    # The snapshot counts once, the identity probe not at all, as with `gh`.
    assert checks.api_stats_data()["calls"] == {"repos/o/r": 1, "rate_limit": 1}


def test_identity_probe_survives_a_spent_call_budget(monkeypatch, no_gh, github):
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    with checks.call_budget_scope(0) as spent:
        assert checks._github_identity() == 7
        assert spent.used == 0


def test_token_without_a_user_is_anonymous(monkeypatch, no_gh, github):
    # The GITHUB_TOKEN of an Actions job: REST works, `user` answers 403.
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    github.routes["/user"] = lambda _request: httpx.Response(403, json={"message": "no"})
    assert checks._github_identity() is None
    assert budget.activate() == budget.TIER_ANONYMOUS
    assert graphql.fetch_mode() == "rest"
    assert checks.gh_api("repos/o/r") == {"full_name": "o/r"}


def test_renamed_repository_is_followed(monkeypatch, no_gh, github):
    # `gh` follows GitHub's 301 for a renamed repository; so must httpx.
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    github.routes["/repos/old/name"] = lambda _request: httpx.Response(
        301, headers={"location": "https://api.github.com/repositories/1"}
    )
    github.routes["/repositories/1"] = lambda _request: httpx.Response(200, json={"id": 1})
    assert checks.gh_api("repos/old/name") == {"id": 1}
    assert github.requests[-1].headers["authorization"] == f"Bearer {TOKEN}"


def test_redirect_to_another_host_drops_the_token(monkeypatch, no_gh, github):
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    github.routes["/repos/old/name"] = lambda _request: httpx.Response(
        301, headers={"location": "https://example.com/elsewhere"}
    )
    github.routes["/elsewhere"] = lambda _request: httpx.Response(200, json={})
    checks.gh_api("repos/old/name")
    assert github.requests[-1].url.host == "example.com"
    assert "authorization" not in github.requests[-1].headers


@pytest.mark.parametrize("forced", [False, True])
def test_graphql_uses_the_persistent_session_with_a_token(monkeypatch, forced):
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setattr(checks, "_github_identity", lambda: None if forced else 7)
    if forced:
        monkeypatch.setenv("TAKEN_GRAPHQL", "1")
    assert graphql.fetch_mode() == "persistent"
    # The way back to `gh` covers GraphQL too.
    monkeypatch.setenv("TAKEN_TRANSPORT", "subprocess")
    assert graphql.fetch_mode() == "graphql"


def test_session_sends_the_environment_token(monkeypatch, no_gh):
    sent = []

    class FakeResponse:
        status = 200

        def read(self):
            return b'{"data": {}}'

    class FakeConnection:
        def request(self, _method, _path, body=None, headers=None):
            sent.append(headers["Authorization"])

        def getresponse(self):
            return FakeResponse()

    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setattr(
        graphql.PersistentGraphQLSession, "_connect", staticmethod(lambda: FakeConnection())
    )
    graphql.PersistentGraphQLSession().post("query", {})
    assert sent == [f"Bearer {TOKEN}"]


# --- no token: gh, or a clear error -----------------------------------------


def test_session_falls_back_to_gh_auth_token(monkeypatch):
    calls = _gh(monkeypatch, stdout="token-from-gh\n")
    assert graphql._session_token() == "token-from-gh"
    assert calls == [["gh", "auth", "token"]]


def test_no_token_keeps_every_call_on_gh(monkeypatch, github):
    calls = _gh(monkeypatch, stdout=json.dumps(USER))
    assert checks.gh_api("repos/o/r") == USER
    assert checks._github_identity() == 7
    assert graphql.fetch_mode() == "graphql"
    assert ["gh", "api", "user"] in calls
    assert ["gh", "api", "--method", "GET", "repos/o/r"] in calls
    assert github.requests == []


def _not_logged_in(monkeypatch):
    # What `gh` 2.x prints, with exit code 4, when it has no login.
    _gh(monkeypatch, returncode=4, stderr="To get started with GitHub CLI, please run: ...")


@pytest.mark.parametrize("gh_state", ["missing", "not logged in"])
def test_no_authentication_says_how_to_fix_it(monkeypatch, capsys, request, gh_state):
    if gh_state == "missing":
        request.getfixturevalue("no_gh")
    else:
        _not_logged_in(monkeypatch)
    assert main(["octo/repo#1"]) == 3
    err = capsys.readouterr().err
    assert "GH_TOKEN" in err and "gh auth login" in err
    assert "Traceback" not in err
    payload = mcp_server.check_issue("octo", "repo", 1)
    assert payload["error_code"] == "auth_failed"
    assert "GH_TOKEN" in payload["error"]


def test_forced_gh_does_not_ask_for_the_token_that_is_set(monkeypatch, no_gh):
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setenv("TAKEN_TRANSPORT", "subprocess")
    with pytest.raises(checks.TakenError, match="unset TAKEN_TRANSPORT") as excinfo:
        checks.gh_api("repos/o/r")
    assert TOKEN not in str(excinfo.value)


def test_anonymous_pool_hint_names_both_ways_in(monkeypatch):
    warnings = []
    options = discover.DiscoverOptions(pool=500, on_budget_warning=warnings.append)
    discover._warn_pool_cap(options)
    assert "gh auth login" in warnings[0] and "GH_TOKEN" in warnings[0]
