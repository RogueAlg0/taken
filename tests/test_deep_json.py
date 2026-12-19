"""A response nested deeper than the JSON decoder can recurse (issue #622).

json.loads raises RecursionError, not JSONDecodeError, on input like
"[" * N + "]" * N. Every decode site must treat that like any other body
that is not JSON: the usual TakenError, a cache miss, or None from the
rate limit probe, never a traceback.

N is 100,000 because Python 3.14 decodes 10,000 levels without error.
"""

import sys
from pathlib import Path

import pytest

from taken import checks, graphql

FUZZ_DIR = Path(__file__).resolve().parent.parent / "fuzz"
sys.path.insert(0, str(FUZZ_DIR))

import harness  # noqa: E402

DEPTH = 100_000
DEEP = "[" * DEPTH + "]" * DEPTH


@pytest.fixture
def fake_net(monkeypatch, tmp_path):
    harness.setup(monkeypatch.setattr, cache_root=tmp_path)
    harness._reset(DEEP.encode())


def test_body_is_too_deep_for_the_decoder():
    import json

    with pytest.raises(RecursionError):
        json.loads(DEEP)


@pytest.mark.parametrize("use_httpx", [False, True], ids=["gh", "httpx"])
def test_rest_deep_body_is_not_json(fake_net, monkeypatch, use_httpx):
    monkeypatch.setattr(harness.STATE, "use_httpx", use_httpx)
    with pytest.raises(checks.TakenError, match="did not return JSON"):
        checks.gh_api(harness.REST_ISSUE)


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("graphql", None),
        ("httpx", "GraphQL response was not JSON"),
        ("persistent", "persistent GraphQL response was not JSON"),
    ],
)
def test_graphql_deep_body_is_not_json(fake_net, mode, message):
    session = None
    if mode == "persistent":
        session = graphql.PersistentGraphQLSession(token_provider=lambda: "fake")
    fetch = graphql._select_fetch(mode, session)
    # The gh subprocess path reads an undecodable body as an empty payload
    # and fails on the missing data; the other two name the bad body.
    with pytest.raises(checks.TakenError, match=message):
        fetch(graphql.ISSUE_QUERY, dict(harness.GRAPHQL_VARIABLES))


def test_deep_cache_file_reads_as_a_miss(fake_net, monkeypatch):
    monkeypatch.setattr(checks, "_CACHE_ENABLED", True)
    key = checks._namespaced_key(checks._cache_key(harness.REST_ISSUE, None))
    path = Path(checks._cache_file(key))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DEEP, encoding="utf-8")
    assert checks._load_cache_file(key) is None

    # A lookup falls through to the network and returns the fresh body.
    monkeypatch.setattr(harness.STATE, "body", '{"state": "open"}')
    assert checks.gh_api(harness.REST_ISSUE) == {"state": "open"}


def test_rate_limit_probe_returns_none(fake_net):
    assert checks.rate_limit_snapshot() is None
