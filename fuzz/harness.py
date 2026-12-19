"""Shared fuzz harness for the GitHub API response parsing paths (issue #468).

Each target feeds raw bytes through the same entry point the CLI uses,
with the network replaced by in-memory fakes: the `gh` subprocess, the
httpx client, and the persistent GraphQL connection all return the fuzz
input as their response. Nothing here touches the network or the real
cache.

The contract under test is fail closed: whatever GitHub (or a proxy, or
a corrupted cache file) sends, taken either returns parsed data or raises
its own error type (checks.TakenError and subclasses). Any other
exception (AttributeError, TypeError, KeyError, ...) escapes the target
and the fuzzer reports it as a crash.

The first input byte selects the path (transport, status, consumer); the
rest is the response body. This module does not import atheris, so the
seed corpus can be replayed under plain pytest (tests/test_fuzz_targets.py).
"""

import os
import subprocess
import tempfile
import time

import httpx

from taken import checks, graphql, transport

# Variables for the GraphQL issue query. Fixed so the cache key is stable.
GRAPHQL_VARIABLES = {
    "owner": "octo",
    "repo": "repo",
    "number": 1,
    "since": "2026-01-01T00:00:00Z",
}

REST_ISSUE = "repos/octo/repo/issues/1"
REST_COMMENTS = "repos/octo/repo/issues/1/comments"


def _noop(*_args, **_kwargs):
    return None


class _State:
    """Per-input response that the fakes below serve."""

    use_httpx = False
    status = 200
    returncode = 0
    body = ""
    raw = b""
    headers: dict = {}


STATE = _State()


class _FakeResponse:
    def __init__(self, status, text, headers):
        self.status_code = status
        self.status = status
        self.text = text
        self.headers = headers
        self._raw = STATE.raw

    def read(self):
        return self._raw


class _FakeClient:
    """Stands in for the pooled httpx.Client in taken/transport.py."""

    def get(self, url, params=None, headers=None, timeout=None):
        # Build the real request (no network): httpx validates the URL,
        # params and headers here, as the pooled client would.
        httpx.Request("GET", url, params=params, headers=headers)
        if headers and "If-None-Match" in headers and STATE.status == 304:
            return _FakeResponse(304, "", dict(STATE.headers))
        status = 200 if STATE.status == 304 else STATE.status
        return _FakeResponse(status, STATE.body, dict(STATE.headers))

    def post(self, url, json=None, headers=None, timeout=None):
        httpx.Request("POST", url, json=json, headers=headers)
        return _FakeResponse(STATE.status, STATE.body, dict(STATE.headers))


class _FakeConn:
    """Stands in for the persistent session's http.client.HTTPSConnection."""

    def request(self, method, url, body=None, headers=None):
        return None

    def getresponse(self):
        return _FakeResponse(STATE.status, "", {})

    def close(self):
        return None


def _fake_run(cmd, **_kwargs):
    """Stands in for subprocess.run: every `gh` call answers with the input."""
    if STATE.returncode == 0:
        return subprocess.CompletedProcess(cmd, 0, stdout=STATE.body, stderr="")
    return subprocess.CompletedProcess(cmd, STATE.returncode, stdout="", stderr=STATE.body)


def setup(patch=setattr, cache_root=None):
    """Replace the network and the clock with fakes.

    `patch(obj, name, value)` defaults to setattr for the fuzzers; the
    pytest replay passes monkeypatch.setattr so everything is restored.
    The cache lives in `cache_root`, or in a new temporary directory.
    """
    patch(time, "sleep", _noop)
    patch(subprocess, "run", _fake_run)
    patch(transport, "use_httpx", lambda: STATE.use_httpx)
    patch(transport, "_get_client", lambda: _FakeClient())
    patch(transport, "_resolve_bearer", lambda: "Bearer fuzz")
    patch(transport, "_load_throttle", lambda: None)
    patch(graphql.PersistentGraphQLSession, "_connect", staticmethod(lambda: _FakeConn()))
    patch(checks, "SEARCH_MIN_INTERVAL", 0.0)
    patch(checks, "_CACHE_ENABLED", False)
    root = str(cache_root or tempfile.mkdtemp(prefix="taken-fuzz-cache-"))
    patch(checks, "_cache_dir", lambda: root)
    # A fixed numeric identity, so cache keys are namespaced as in a real run.
    patch(checks, "_github_identity", lambda: 1)


def _reset(body_bytes):
    transport._rate_limit_state.update(remaining=None, reset=None)
    transport._graphql_rate_state.update(remaining=None, reset=None)
    checks._MEM_CACHE.clear()
    STATE.raw = body_bytes
    STATE.body = body_bytes.decode("utf-8", "replace")
    STATE.headers = {}
    STATE.use_httpx = False
    STATE.status = 200
    STATE.returncode = 0


def _split(data):
    if not data:
        return 0, b""
    return data[0], data[1:]


# REST: (transport, status or exit code, consumer). The consumer is the
# shape check the CLI applies to that endpoint.
_REST_PATHS = [
    ("gh", 0, "dict"),
    ("gh", 0, "list"),
    ("gh", 0, "search"),
    ("gh", 1, "dict"),
    ("httpx", 200, "dict"),
    ("httpx", 200, "list"),
    ("httpx", 200, "search"),
    ("httpx", 403, "dict"),
    ("httpx", 404, "dict"),
    ("httpx", 429, "dict"),
    ("httpx", 500, "dict"),
]


def rest_one_input(data):
    """REST decoding: checks.gh_api, then the shape check its caller applies."""
    selector, body = _split(data)
    kind, code, consumer = _REST_PATHS[selector % len(_REST_PATHS)]
    _reset(body)
    STATE.use_httpx = kind == "httpx"
    if kind == "httpx":
        STATE.status = code
        STATE.headers = {"etag": '"fuzz"'}
    else:
        STATE.returncode = code
    try:
        if consumer == "dict":
            checks._require_dict(checks.gh_api(REST_ISSUE), REST_ISSUE)
        elif consumer == "list":
            checks._paged_list(REST_COMMENTS)
        else:
            checks.search_issues_page("is:issue is:open")
    except checks.TakenError:
        pass


# GraphQL: (fetch mode, status or exit code).
_GRAPHQL_PATHS = [
    ("graphql", 0),
    ("graphql", 1),
    ("httpx", 200),
    ("httpx", 429),
    ("httpx", 500),
    ("persistent", 200),
    ("persistent", 429),
    ("persistent", 500),
]


def graphql_one_input(data):
    """GraphQL decoding on all three transports, up to the repository lookup."""
    selector, body = _split(data)
    mode, code = _GRAPHQL_PATHS[selector % len(_GRAPHQL_PATHS)]
    _reset(body)
    if mode == "graphql":
        STATE.returncode = code
    else:
        STATE.status = code
    session = None
    if mode == "persistent":
        session = graphql.PersistentGraphQLSession(token_provider=lambda: "fuzz")
    fetch = graphql._select_fetch(mode, session)
    try:
        graphql._fetch_repository(fetch, dict(GRAPHQL_VARIABLES), "octo", "repo")
    except checks.TakenError:
        pass


# Cache: which cached response the file holds, and how the refetch goes.
_CACHE_PATHS = [
    ("rest", "gh"),
    ("rest", "httpx-200"),
    ("rest", "httpx-304"),
    ("graphql", "gh"),
]

_VALID_REST_BODY = '{"state": "open"}'
_VALID_GRAPHQL_BODY = '{"data": {"repository": {"issue": null}}}'


def cache_one_input(data):
    """Cache loading: a corrupted cache file must read as a miss, never crash."""
    selector, file_bytes = _split(data)
    kind, refetch = _CACHE_PATHS[selector % len(_CACHE_PATHS)]
    _reset(b"")
    checks._CACHE_ENABLED = True
    try:
        if kind == "rest":
            key = checks._cache_key(REST_ISSUE, None)
            STATE.body = _VALID_REST_BODY
            STATE.use_httpx = refetch != "gh"
            STATE.status = 304 if refetch == "httpx-304" else 200
            STATE.headers = {"etag": '"fuzz"'}
        else:
            key = graphql._cache_key_for(graphql.ISSUE_QUERY, GRAPHQL_VARIABLES)
            STATE.body = _VALID_GRAPHQL_BODY
        path = checks._cache_file(checks._namespaced_key(key))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(file_bytes)
        try:
            if kind == "rest":
                checks._require_dict(checks.gh_api(REST_ISSUE), REST_ISSUE)
            else:
                fetch = graphql._select_fetch("graphql", None)
                graphql._fetch_repository(fetch, dict(GRAPHQL_VARIABLES), "octo", "repo")
        except checks.TakenError:
            pass
    finally:
        checks._CACHE_ENABLED = False
