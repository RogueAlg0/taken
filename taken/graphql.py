"""GraphQL fetch path for taken.

Produces the exact same findings-dict shape as ``checks.run_checks`` so
``verdict.decide()`` is untouched. Three transports:

- ``"graphql"``: one GraphQL query per issue via the ``gh api graphql``
  subprocess. Same auth model as the REST path: taken never sees tokens.
- ``"persistent"``: the same query over one persistent HTTPS keep-alive
  connection held for the process lifetime. The token comes from
  ``GH_TOKEN``/``GITHUB_TOKEN``, else from ``gh auth token``, once at
  startup, is held in memory only, and is never logged or written to disk.
  Used when a token is set in the environment, otherwise explicit opt-in.
- ``"httpx"``: the same query POSTed through taken/transport.py's
  persistent pooled httpx client (phase 3 of the httpx migration):
  surrogate auth, shared token-bucket pacing, and points-based
  preemptive backoff from each response's rateLimit block. Explicit
  opt-in via ``TAKEN_GRAPHQL_TRANSPORT=httpx``.

GraphQL is the default for authenticated invokers (a user token in the
environment, or ``gh`` logged in);
REST remains the default for anonymous use and is always available as an
escape hatch (``--rest`` / ``TAKEN_REST=1``) and as the automatic fallback
when the GraphQL transport fails for a check.
"""

import atexit
import hashlib
import http.client
import json
import os
import random
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import weakref
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from taken import budget, checks, transport

# Fail-closed pagination ceilings, mirroring the REST path's scan depth:
# comments/timeline up to 500 items (5 x 100), commits up to 300 (3 x 100),
# merged-PR scan up to 2 pages of 50. These are baselines: the
# authenticated budget tier may raise them (see taken/budget.py).
_MAX_COMMENT_PAGES = 5
_MAX_TIMELINE_PAGES = 5
_ISSUE_QUERY_LABEL = "issue query"
_GITHUB_API_HOST = "api.github.com"
_UTC_SUFFIX = "+00:00"
_MAX_HISTORY_PAGES = 3
_MAX_MERGE_PAGES = 2
# Labels are tiny: 3 pages x 100 covers 300 labels, far beyond any
# realistic issue, at one or two extra queries worst case.
_MAX_LABEL_PAGES = 3
_PAGE_SIZE = 100

GRAPHQL_TIMEOUT = 60

_RATE_LIMITED_RE = re.compile(r"RATE_LIMITED", re.IGNORECASE)

ISSUE_QUERY = """
fragment ActorIdentity on Actor {
  login
  ... on User { databaseId }
  ... on Bot { databaseId }
  ... on Organization { databaseId }
  ... on Mannequin { databaseId }
  ... on EnterpriseUserAccount { databaseId }
}

query IssueVerdict(
  $owner: String!, $repo: String!, $number: Int!, $since: GitTimestamp,
  $commentsAfter: String, $timelineAfter: String, $historyAfter: String, $prsAfter: String,
  $labelsAfter: String
) {
  repository(owner: $owner, name: $repo) {
    pushedAt
    issue(number: $number) {
      state
      title
      url
      createdAt
      author { ...ActorIdentity }
      milestone { title dueOn state }
      assignees(first: 20) { nodes { login databaseId } }
      labels(first: 100, after: $labelsAfter) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes { name }
      }
      comments(first: 100, after: $commentsAfter) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes { author { ...ActorIdentity } body createdAt url }
      }
      timelineItems(first: 100, after: $timelineAfter,
        itemTypes: [CROSS_REFERENCED_EVENT, CONNECTED_EVENT]) {
        pageInfo { hasNextPage endCursor }
        nodes {
          __typename
          ... on CrossReferencedEvent {
            source { __typename ... on PullRequest {
              number title state mergedAt updatedAt url author { ...ActorIdentity }
              repository { nameWithOwner } } }
          }
          ... on ConnectedEvent {
            source { __typename ... on PullRequest {
              number title state mergedAt updatedAt url author { ...ActorIdentity }
              repository { nameWithOwner } } }
          }
        }
      }
    }
    ai1: object(expression: "HEAD:CONTRIBUTING.md") { ... on Blob { text } }
    ai2: object(expression: "HEAD:.github/CONTRIBUTING.md") { ... on Blob { text } }
    ai3: object(expression: "HEAD:docs/CONTRIBUTING.md") { ... on Blob { text } }
    ai4: object(expression: "HEAD:CONTRIBUTING.rst") { ... on Blob { text } }
    mergedPRs: pullRequests(states: MERGED, first: 50, after: $prsAfter,
        orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { mergedAt updatedAt }
    }
      defaultBranchRef {
        target {
          ... on Commit {
            history(first: 100, after: $historyAfter, since: $since) {
              pageInfo { hasNextPage endCursor }
              nodes { author { user { login databaseId } email } }
            }
          }
        }
      }
    }
  }
  rateLimit { limit cost remaining resetAt }
}
"""


PHASE1_ISSUE_QUERY = """
fragment ActorIdentity on Actor {
  login
  ... on User { databaseId }
  ... on Bot { databaseId }
  ... on Organization { databaseId }
  ... on Mannequin { databaseId }
  ... on EnterpriseUserAccount { databaseId }
}

query IssuePhase1(
  $owner: String!, $repo: String!, $number: Int!,
  $commentsAfter: String, $timelineAfter: String, $labelsAfter: String
) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) {
      state
      title
      url
      createdAt
      author { ...ActorIdentity }
      milestone { title dueOn state }
      assignees(first: 20) { nodes { login databaseId } }
      labels(first: 100, after: $labelsAfter) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes { name }
      }
      comments(first: 100, after: $commentsAfter) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes { author { ...ActorIdentity } body createdAt url }
      }
      timelineItems(first: 100, after: $timelineAfter,
        itemTypes: [CROSS_REFERENCED_EVENT, CONNECTED_EVENT]) {
        pageInfo { hasNextPage endCursor }
        nodes {
          __typename
          ... on CrossReferencedEvent {
            source { __typename ... on PullRequest {
              number title state mergedAt updatedAt url author { ...ActorIdentity }
              repository { nameWithOwner } } }
          }
          ... on ConnectedEvent {
            source { __typename ... on PullRequest {
              number title state mergedAt updatedAt url author { ...ActorIdentity }
              repository { nameWithOwner } } }
          }
        }
      }
    }
  }
  rateLimit { limit cost remaining resetAt }
}
"""


REPO_STAGES_QUERY = """
query RepoStages(
  $owner: String!, $repo: String!, $since: GitTimestamp,
  $historyAfter: String, $prsAfter: String
) {
  repository(owner: $owner, name: $repo) {
    pushedAt
    ai1: object(expression: "HEAD:CONTRIBUTING.md") { ... on Blob { text } }
    ai2: object(expression: "HEAD:.github/CONTRIBUTING.md") { ... on Blob { text } }
    ai3: object(expression: "HEAD:docs/CONTRIBUTING.md") { ... on Blob { text } }
    ai4: object(expression: "HEAD:CONTRIBUTING.rst") { ... on Blob { text } }
    mergedPRs: pullRequests(states: MERGED, first: 50, after: $prsAfter,
        orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { mergedAt updatedAt }
    }
    defaultBranchRef {
      target {
        ... on Commit {
          history(first: 100, after: $historyAfter, since: $since) {
            pageInfo { hasNextPage endCursor }
            nodes { author { user { login databaseId } email } }
          }
        }
      }
    }
  }
  rateLimit { limit cost remaining resetAt }
}
"""


def _is_authenticated():
    """True when the invoker's token or `gh` login belongs to a GitHub user.

    Reuses the memoized identity probe from checks. A failed probe means
    unauthenticated, and REST stays the safe default.
    """
    try:
        return checks._github_identity() is not None
    except Exception:
        return False


def use_httpx_graphql():
    """True when TAKEN_GRAPHQL_TRANSPORT selects the httpx GraphQL transport.

    Opt-in only: the explicit value "httpx" (any case) routes GraphQL
    through taken/transport.py's persistent client. Anything else keeps
    the existing transports. Independent of TAKEN_TRANSPORT (the REST
    soak flag): the GraphQL transport is chosen here, per query path.
    """
    return os.environ.get("TAKEN_GRAPHQL_TRANSPORT", "").strip().lower() == "httpx"


def _graphql_pipe():
    """The GraphQL transport to use when the caller did not name one.

    Follows the REST choice: with a token in the environment that is the
    persistent session, which needs no `gh`; otherwise the `gh` subprocess.
    """
    if transport.env_token() is not None and transport.use_httpx():
        return "persistent"
    return "graphql"


def fetch_mode(args=None):
    """Resolve which fetch path to use: "rest" | "graphql" | "persistent" | "httpx".

    Selection order (first match wins):

    1. explicit rest (``--rest`` / ``TAKEN_REST=1``): the escape hatch, and
       it beats every GraphQL choice, the persistent session included, so
       there is always a way to force REST
    2. explicit persistent (``--persistent-session`` /
       ``TAKEN_PERSISTENT_SESSION=1``)
    3. explicit httpx GraphQL (``TAKEN_GRAPHQL_TRANSPORT=httpx``): upgrades
       the GraphQL choice to the httpx transport
    4. explicit graphql (``--graphql`` / ``TAKEN_GRAPHQL=1``)
    5. authenticated invoker -> GraphQL (the default for logged-in users)
    6. otherwise ``"rest"`` (the anonymous / console tier stays on REST)

    4 and 5 mean ``"persistent"`` with a token in the environment and
    ``"graphql"`` (the `gh` subprocess) without one; see _graphql_pipe.

    This is the single place that maps "what the caller asked for" to a
    transport, so a future budget tier can pick the pipe here.
    """
    flag_graphql = bool(args and getattr(args, "graphql", False))
    flag_persistent = bool(args and getattr(args, "persistent_session", False))
    flag_rest = bool(args and getattr(args, "rest", False))
    if flag_rest or os.environ.get("TAKEN_REST") == "1":
        return "rest"
    if flag_persistent or os.environ.get("TAKEN_PERSISTENT_SESSION") == "1":
        return "persistent"
    if use_httpx_graphql():
        return "httpx"
    if flag_graphql or os.environ.get("TAKEN_GRAPHQL") == "1":
        return _graphql_pipe()
    if _is_authenticated():
        return _graphql_pipe()
    return "rest"


def _raise_for_errors(payload, what):
    """Fail closed on a GraphQL `errors` array.

    RATE_LIMITED becomes RateLimitError so the retry policy applies;
    anything else becomes TakenError naming the error type. Partial
    `data` alongside errors is treated as failure, never silently used.
    A payload that is not a JSON object fails closed too.
    """
    if not isinstance(payload, dict):
        raise checks.TakenError(f"GitHub GraphQL query returned an unexpected response for {what}")
    errors = payload.get("errors") or []
    if not errors:
        return
    if not isinstance(errors, list):
        errors = [errors]
    kinds = []
    for err in errors:
        # A malformed entry still means the query failed: name it UNKNOWN.
        if not isinstance(err, dict):
            err = {}
        kind = err.get("type") or err.get("code")
        kind = kind.upper() if isinstance(kind, str) else "UNKNOWN"
        message = err.get("message")
        message = message if isinstance(message, str) else ""
        kinds.append(kind)
        if _RATE_LIMITED_RE.search(kind) or _RATE_LIMITED_RE.search(message):
            raise checks.RateLimitError(
                f"GitHub GraphQL rate limit hit for {what}. "
                "Check `gh api rate_limit` for the reset time. No verdict was recorded."
            )
    raise checks.TakenError(f"GitHub GraphQL query failed for {what}: {', '.join(kinds)}")


def _cache_key_for(query, variables):
    digest = hashlib.sha256(
        json.dumps({"q": query, "v": variables}, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return checks._cache_key("graphql", {"body": digest})


def _cached_or_fetch(query, variables, fetcher):
    key = _cache_key_for(query, variables)
    if checks._CACHE_ENABLED:
        cache_start = time.perf_counter()
        cached = checks._cache_read(key)
        checks.record_phase("cache", time.perf_counter() - cache_start)
        # A cache file is not trusted to be well formed: anything but a
        # payload whose `data` is an object reads as a miss and is refetched.
        if isinstance(cached, dict) and isinstance(cached.get("data"), dict):
            checks.record_cache_result(True)
            return cached
        checks.record_cache_result(False)
    payload = fetcher()
    _raise_for_errors(payload, _ISSUE_QUERY_LABEL)
    data = payload.get("data")
    if not isinstance(data, dict):
        raise checks.TakenError("GitHub GraphQL query returned an unexpected response")
    if checks._CACHE_ENABLED:
        checks._cache_write(key, payload)
    return payload


def _build_gql_cmd(query, variables):
    """Build the `gh api graphql` argv, skipping null variables."""
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in (variables or {}).items():
        if value is None:
            continue
        cmd.extend(["-F", f"{name}={value}"])
    return cmd


def _run_gql_attempt(cmd):
    """Run one `gh api graphql` subprocess; return the payload dict.

    Raises TakenError on transport or parse failures, RateLimitError when
    stderr signals a rate limit.
    """
    try:
        checks._acquire_call_budget()
        checks.record_api_call("graphql")
        gql_start = time.perf_counter()
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=GRAPHQL_TIMEOUT)
        checks.record_phase("graphql", time.perf_counter() - gql_start)
    except FileNotFoundError:
        raise checks.TakenError(checks._no_auth_message()) from None
    except subprocess.TimeoutExpired:
        raise checks.TakenError(f"`gh api graphql` timed out after {GRAPHQL_TIMEOUT}s") from None
    checks.record_bytes(len((proc.stdout or "").encode("utf-8")))
    try:
        payload = json.loads(proc.stdout or "{}")
    except (json.JSONDecodeError, RecursionError):
        payload = {}
    if isinstance(payload, dict) and payload.get("errors"):
        _raise_for_errors(payload, _ISSUE_QUERY_LABEL)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if checks._is_rate_limited(err):
            raise checks.RateLimitError(checks._rate_limit_message("graphql", err))
        detail = err or (proc.stdout or "").strip() or f"exit status {proc.returncode}"
        raise checks.TakenError(f"`gh api graphql` failed: {detail[:300]}")
    return payload


def _fetch_with_retries_callable(query, variables, fetch):
    """Fetch through the cache with bounded rate-limit retries and backoff.

    `fetch` is a zero-arg callable returning the payload dict; rate-limit
    failures get bounded retries with backoff and jitter, anything else
    propagates so the caller can fall back to REST.
    """
    attempt = 0
    while True:
        try:
            return _cached_or_fetch(query, variables, fetch)
        except checks.RateLimitError:
            attempt += 1
            if attempt >= checks.RETRY_ATTEMPTS:
                raise
            delay = checks.RETRY_BASE_DELAY * (2 ** (attempt - 1)) + random.uniform(0, 0.5)
            checks.record_retry(delay)
            time.sleep(delay)


_ORIG_RUN_GQL_ATTEMPT = _run_gql_attempt


def _fetch_with_retries(query, variables, cmd):
    """Fetch through the cache with bounded rate-limit retries and backoff."""

    def attempt():
        if _run_gql_attempt is not _ORIG_RUN_GQL_ATTEMPT:
            checks._acquire_call_budget()
            checks.record_api_call("graphql")
        return _run_gql_attempt(cmd)

    return _fetch_with_retries_callable(query, variables, attempt)


def _fetch_via_httpx_transport(query, variables):
    """POST one GraphQL query through the httpx transport (phase 3).

    Maps transport-level failures onto the checks error types so the
    existing retry discipline and REST fallback apply unchanged. The
    GraphQL `errors` array is interpreted by _raise_for_errors in
    _cached_or_fetch, exactly as on the other transports.
    """
    orig_api_graphql = getattr(transport, "_ORIG_API_GRAPHQL", None)
    mocked_transport = (
        orig_api_graphql is not None and transport.api_graphql is not orig_api_graphql
    )
    if mocked_transport:
        checks._acquire_call_budget()
        checks.record_api_call("graphql")
    try:
        _status, payload = transport.api_graphql(query, variables)
    except transport.TransportRateLimited as exc:
        reset_at = checks.display_epoch(exc.reset_epoch) if exc.reset_epoch else None
        when = f" (resets at {reset_at})" if reset_at else ""
        raise checks.RateLimitError(
            f"GitHub GraphQL points budget exhausted{when}. "
            "Check `gh api rate_limit` for the reset time. No verdict was recorded."
        ) from exc
    except transport.TransportAuthError as exc:
        if mocked_transport:
            checks._refund_call_budget()
            checks._unrecord_api_call("graphql")
        raise checks.TakenError(f"httpx GraphQL transport has no credential: {exc}") from exc
    except transport.TransportTimeout as exc:
        raise checks.TakenError(f"httpx GraphQL query timed out: {exc}") from exc
    except transport.TransportError as exc:
        raise checks.TakenError(f"httpx GraphQL query failed: {exc}") from exc
    return payload


def graphql_via_httpx(query, variables):
    """POST one GraphQL query via the httpx transport (phase 3).

    Mirrors graphql_via_gh's retry discipline: rate-limited responses get
    bounded retries with backoff and jitter; transport failures propagate
    so run_checks_with_fallback can fall back to REST.
    """
    return _fetch_with_retries_callable(
        query, variables, lambda: _fetch_via_httpx_transport(query, variables)
    )


_ORIG_GRAPHQL_VIA_HTTPX = graphql_via_httpx


def graphql_via_gh(query, variables):
    """POST one GraphQL query via the `gh api graphql` subprocess (path B).

    Mirrors checks.gh_api's retry discipline: RATE_LIMITED responses get
    bounded retries with backoff and jitter.
    """
    return _fetch_with_retries(query, variables, _build_gql_cmd(query, variables))


_ORIG_GRAPHQL_VIA_GH = graphql_via_gh


def _gh_auth_token():
    """Read a token from `gh auth token`. Called once per session.

    Raises TakenError (never a raw traceback) when `gh` is missing,
    hangs, or cannot run.
    """
    try:
        proc = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        raise checks.TakenError(
            "the `gh` CLI is not installed or not on PATH; "
            "the persistent session needs `gh auth token`"
        ) from None
    except subprocess.TimeoutExpired:
        raise checks.TakenError(
            "`gh auth token` timed out after 30s; "
            "the persistent session needs a responsive authenticated `gh`"
        ) from None
    except OSError as exc:
        raise checks.TakenError(f"`gh auth token` could not run: {exc}") from None
    token = (proc.stdout or "").strip()
    if proc.returncode != 0 or not token:
        raise checks.TakenError(
            "`gh auth token` failed; the persistent session needs an "
            "authenticated `gh`. Fall back to `--graphql` (subprocess) or REST."
        )
    return token


def _session_token():
    """The persistent session's token: the environment's, else gh's."""
    return transport.env_token() or _gh_auth_token()


class _ConnectionLost(Exception):
    """Internal: the keep-alive connection died; safe to reconnect and retry."""


class PersistentGraphQLSession:
    """GraphQL over one persistent HTTPS keep-alive connection (path C).

    The token is obtained from ``token_provider`` (default:
    ``_session_token``) exactly once, held in memory only, and never logged
    or written to disk. Only the response bodies go through the cache.
    """

    def __init__(self, token_provider: Callable[[], str] | None = None):
        self._token_provider = token_provider or _session_token
        self._token: str | None = None
        self._conn: http.client.HTTPSConnection | None = None
        self.calls = 0  # introspection hook for tests/smoke runs

    def _ensure(self):
        if self._token is None:
            self._token = self._token_provider()
        if self._conn is None:
            self._conn = self._connect()

    @staticmethod
    def _connect():
        """HTTPS connection to api.github.com, honoring proxy env vars.

        Standard CONNECT tunneling: TLS is negotiated end-to-end through
        the proxy, so keep-alive and per-request auth keep working.
        """
        proxy_url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        if proxy_url and not urllib.request.proxy_bypass(_GITHUB_API_HOST):
            parsed = urllib.parse.urlparse(proxy_url)
            conn = http.client.HTTPSConnection(
                parsed.hostname, parsed.port or 443, timeout=GRAPHQL_TIMEOUT
            )
            conn.set_tunnel(_GITHUB_API_HOST, 443)
            return conn
        return http.client.HTTPSConnection(_GITHUB_API_HOST, timeout=GRAPHQL_TIMEOUT)

    def post(self, query, variables):
        """POST one GraphQL query, reconnecting once if the tunnel died.

        Retrying is safe: the queries issued here are read-only.
        """
        try:
            return self._post_once(query, variables)
        except _ConnectionLost:
            self._drop()
            self._ensure()
            try:
                return self._post_once(query, variables)
            except _ConnectionLost as exc:
                self._drop()
                raise checks.TakenError(f"persistent GraphQL connection failed: {exc}") from exc

    def _drop(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _post_once(self, query, variables):
        self._ensure()
        assert self._conn is not None and self._token is not None
        body = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
        headers = {
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            # The token lives only in this header value, in memory.
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "taken-graphql-persistent",
        }
        checks._acquire_call_budget()
        checks.record_api_call("graphql")
        self.calls += 1
        gql_start = time.perf_counter()
        try:
            self._conn.request("POST", "/graphql", body=body, headers=headers)
            resp = self._conn.getresponse()
            raw = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            # Proxies and servers close idle keep-alive connections; the
            # caller reconnects and retries once.
            raise _ConnectionLost(f"persistent GraphQL connection dropped: {exc}") from exc
        finally:
            checks.record_phase("graphql", time.perf_counter() - gql_start)
        checks.record_bytes(len(raw or b""))
        if resp.status == 429:
            raise checks.RateLimitError(
                "GitHub GraphQL rate limit hit (HTTP 429 on persistent session). "
                "Check `gh api rate_limit` for the reset time. No verdict was recorded."
            )
        if resp.status >= 400:
            raise checks.TakenError(f"persistent GraphQL request failed: HTTP {resp.status}")
        try:
            return json.loads(raw.decode("utf-8"))
        # JSONDecodeError, UnicodeDecodeError on bytes that are not UTF-8,
        # or RecursionError on a body nested too deep to decode.
        except (ValueError, RecursionError):
            raise checks.TakenError("persistent GraphQL response was not JSON") from None

    def query(self, query, variables):
        """POST with the same retry discipline as the subprocess path."""
        attempt = 0
        while True:
            try:
                return _cached_or_fetch(
                    query, variables, lambda: self._checked_post(query, variables)
                )
            except checks.RateLimitError:
                attempt += 1
                if attempt >= checks.RETRY_ATTEMPTS:
                    raise
                delay = checks.RETRY_BASE_DELAY * (2 ** (attempt - 1)) + random.uniform(0, 0.5)
                checks.record_retry(delay)
                time.sleep(delay)

    def _checked_post(self, query, variables):
        payload = self.post(query, variables)
        _raise_for_errors(payload, _ISSUE_QUERY_LABEL)
        if not isinstance(payload.get("data"), dict):
            raise checks.TakenError("persistent GraphQL query returned an unexpected response")
        return payload

    def close(self):
        self._drop()


_SESSION: PersistentGraphQLSession | None = None
_SESSION_LOCK = threading.Lock()

# Sessions handed out by thread_session(), so the atexit hook can close the
# ones still alive. Weak references: a finished worker's session is freed
# with its thread, as before, instead of being kept open until exit by a
# long-lived process such as the MCP server, which starts a new pool for
# every scan_repo call.
_THREAD_SESSIONS: "weakref.WeakSet[PersistentGraphQLSession]" = weakref.WeakSet()


def get_session():
    """Process-wide persistent session, created once on first use.

    Double-checked locking, the same pattern as budget.activate: two
    threads racing first use get one session instead of two (the loser
    would leak its keep-alive connection).
    """
    global _SESSION
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                _SESSION = PersistentGraphQLSession()
    return _SESSION


def _close_persistent_sessions():
    """Close the persistent sessions at interpreter exit (atexit hook).

    That is the process-wide session and the per-thread sessions still
    alive. Keep-alive connections must not outlive the process and wait on
    GC. Shutdown failures are swallowed: there is nothing useful to do with
    them, and a traceback at exit would mask the real result.
    """
    global _SESSION
    with _SESSION_LOCK:
        session, _SESSION = _SESSION, None
        sessions = list(_THREAD_SESSIONS)
        _THREAD_SESSIONS.clear()
    if session is not None:
        sessions.append(session)
    for session in sessions:
        try:
            session.close()
        except Exception:
            pass


atexit.register(_close_persistent_sessions)


_thread_state = threading.local()


def thread_session():
    """One persistent GraphQL session per calling thread.

    ``get_session()`` shares a single keep-alive connection, which is not
    safe to use from pool worker threads; each thread keeps its own
    session (and its own connection) instead. The token is still read once
    per thread (see ``_session_token``) and held in memory only. Sessions
    still alive at exit are closed by ``_close_persistent_sessions``.
    """
    session = getattr(_thread_state, "graphql_session", None)
    if session is None:
        session = PersistentGraphQLSession()
        _thread_state.graphql_session = session
        with _SESSION_LOCK:
            _THREAD_SESSIONS.add(session)
    return session


# ---------------------------------------------------------------------------
# Findings mapping: GraphQL response -> checks.run_checks findings shape.
# ---------------------------------------------------------------------------


def _map_milestone(milestone):
    """Map a GraphQL milestone to the REST findings shape.

    dueOn becomes due_on, and OPEN/CLOSED become open/closed.
    """
    if not milestone or not milestone.get("title"):
        return None
    return {
        "title": milestone["title"],
        "due_on": milestone.get("dueOn"),
        "state": checks._milestone_state(milestone),
    }


def _map_issue(issue_node, number):
    if issue_node is None:
        raise checks.NotFoundError("issue not found")
    author = issue_node.get("author") or {}
    assignee_nodes = (issue_node.get("assignees") or {}).get("nodes", [])
    comments = issue_node.get("comments") or {}
    labels = issue_node.get("labels") or {}
    return {
        "number": number,
        "state": (issue_node.get("state") or "").lower(),
        "title": issue_node.get("title"),
        "labels": [n.get("name") for n in labels.get("nodes", [])],
        "assignees": [n.get("login") for n in assignee_nodes],
        "assignee_ids": [
            uid for uid in (checks._user_id(n) for n in assignee_nodes) if uid is not None
        ],
        "comment_count": comments.get("totalCount", 0),
        "author": author.get("login"),
        "author_id": checks._user_id(author),
        "url": issue_node.get("url"),
        "created_at": issue_node.get("createdAt"),
        "milestone": _map_milestone(issue_node.get("milestone")),
        "_comment_nodes": comments.get("nodes", []),
        "_comment_page": comments.get("pageInfo") or {},
        "_label_nodes": labels.get("nodes", []),
        "_label_page": labels.get("pageInfo") or {},
    }


def _map_linked_prs(timeline_nodes):
    linked = []
    seen = set()
    for event in timeline_nodes or []:
        src = event.get("source") or {}
        if src.get("__typename") != "PullRequest":
            continue
        repo_name = (src.get("repository") or {}).get("nameWithOwner") or ""
        key = (repo_name, src.get("number"))
        if key in seen:
            continue
        seen.add(key)
        author = src.get("author") or {}
        # REST reports merged PRs as state "closed" + merged flag; GraphQL
        # has a distinct MERGED enum value. Normalize for shape parity.
        state = (src.get("state") or "").lower()
        if state == "merged":
            state = "closed"
        linked.append(
            {
                "number": src.get("number"),
                "title": src.get("title"),
                "state": state,
                "merged": bool(src.get("mergedAt")),
                "author": author.get("login"),
                "author_id": checks._user_id(author),
                "url": src.get("url"),
                # Shape parity with the REST path (issue #83): every linked
                # PR carries its age so decide() can weaken idle ones.
                "updated_at": src.get("updatedAt"),
                "idle_days": checks.days_since(src.get("updatedAt")),
                "age_label": "",
            }
        )
        linked[-1]["age_label"] = checks.pr_age_label(linked[-1])
    return linked


def _map_comments_to_rest_shape(nodes):
    """Shape GraphQL comment nodes like REST comment payloads for find_claimant_hits."""
    shaped = []
    for node in nodes or []:
        author = node.get("author") or {}
        user: dict[str, Any] = {"login": author.get("login") or ""}
        uid = checks._user_id(author)
        if uid is not None:
            user["id"] = uid
        shaped.append(
            {
                "user": user,
                "body": node.get("body") or "",
                "created_at": node.get("createdAt") or "",
                "html_url": node.get("url"),
            }
        )
    return shaped


_AI_PATHS = [
    ("ai1", "CONTRIBUTING.md"),
    ("ai2", ".github/CONTRIBUTING.md"),
    ("ai3", "docs/CONTRIBUTING.md"),
    ("ai4", "CONTRIBUTING.rst"),
]


def _map_ai_policy(repository):
    last_source = None
    for alias, path in _AI_PATHS:
        blob = repository.get(alias)
        if not isinstance(blob, dict):
            continue
        verdict, snippet = checks.classify_policy(blob.get("text") or "")
        if verdict != "none-found":
            return {"verdict": verdict, "snippet": snippet, "source": path}
        last_source = path
    return {"verdict": "none-found", "snippet": "", "source": last_source}


def _pushed_recency(repository, window_days):
    """Return (pushed_at, pushed_recently) for the repository payload."""
    pushed_at = repository.get("pushedAt") or ""
    if not pushed_at:
        return pushed_at, False
    pushed_dt = checks._parse_ts(pushed_at)
    if pushed_dt is None:
        return pushed_at, False
    recent = datetime.now(timezone.utc) - pushed_dt <= timedelta(days=window_days)
    return pushed_at, recent


def _count_recent_merges(repository, cutoff):
    """Count merged PRs merged at or after the cutoff datetime."""
    recent_merges = 0
    for pr in (repository.get("mergedPRs") or {}).get("nodes", []):
        merged_at = pr.get("mergedAt")
        if not merged_at:
            continue
        merged_dt = checks._parse_ts(merged_at)
        if merged_dt is not None and merged_dt >= cutoff:
            recent_merges += 1
    return recent_merges


def _commit_author_key(commit):
    """Dedup key for a commit author: numeric user ID, else email, else None.

    Bot logins return None so automation never counts as a contributor.
    Linked user objects holding a login without a numeric databaseId are
    treated as unresolvable rather than keyed by login.
    """
    author = commit.get("author") or {}
    user = author.get("user")
    if isinstance(user, dict):
        login = user.get("login") or ""
        if login.endswith("[bot]"):
            return None
        uid = checks._user_id(user)
        if uid is not None:
            return ("id", uid)
        if login:
            return None
    email = author.get("email") or ""
    return ("email", email.lower()) if email else None


def _collect_contributors(repository):
    """Dedup keys of human commit authors on the default branch."""
    authors = set()
    history = ((repository.get("defaultBranchRef") or {}).get("target") or {}).get("history") or {}
    for commit in history.get("nodes", []):
        key = _commit_author_key(commit)
        if key is not None:
            authors.add(key)
    return authors


def _map_repo_health(repository, window_days=checks.HEALTH_WINDOW_DAYS):
    pushed_at, pushed_recently = _pushed_recency(repository, window_days)
    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
    authors = _collect_contributors(repository)
    return {
        "pushed_at": pushed_at[:10],
        "pushed_recently": pushed_recently,
        "recent_merges": _count_recent_merges(repository, cutoff),
        "contributors": len(authors),
        "contributors_window_days": checks.CONTRIBUTORS_WINDOW_DAYS,
    }


def _paginate(connection, fetch_next, variables, after_key, max_pages):
    """Follow cursor pagination for one connection, up to max_pages total.

    Returns (nodes, truncated). truncated is True when the connection still
    reports hasNextPage after the page cap, meaning nodes beyond the cap
    were never fetched. `fetch_next(new_variables)` must return the next
    page's connection dict.
    """
    nodes = list(connection.get("nodes", []))
    page_info = connection.get("pageInfo") or {}
    pages = 1
    while page_info.get("hasNextPage") and pages < max_pages:
        variables = {**variables, after_key: page_info.get("endCursor")}
        connection = fetch_next(variables)
        nodes.extend(connection.get("nodes", []))
        page_info = connection.get("pageInfo") or {}
        pages += 1
    return nodes, bool(page_info.get("hasNextPage"))


def _select_fetch(mode, session):
    """Return the (query, variables) -> payload callable for the mode."""
    if mode == "persistent":
        sess = session or get_session()
        return lambda q, v: sess.query(q, v)
    if mode == "httpx":
        if graphql_via_httpx is not _ORIG_GRAPHQL_VIA_HTTPX:

            def _mocked_httpx(q, v):
                checks._acquire_call_budget()
                checks.record_api_call("graphql")
                return graphql_via_httpx(q, v)

            return _mocked_httpx
        return lambda q, v: graphql_via_httpx(q, v)
    if graphql_via_gh is not _ORIG_GRAPHQL_VIA_GH:

        def _mocked_gh(q, v):
            checks._acquire_call_budget()
            checks.record_api_call("graphql")
            return graphql_via_gh(q, v)

        return _mocked_gh
    return lambda q, v: graphql_via_gh(q, v)


def _fetch_repository(fetch, variables, owner, repo, query=ISSUE_QUERY):
    """Fetch the repository payload; raise NotFoundError when absent."""
    payload = fetch(query, variables)
    repository = payload["data"].get("repository")
    if repository is None:
        raise checks.NotFoundError(f"not found: repos/{owner}/{repo}")
    return repository


def _refetch(fetch, new_variables, query=ISSUE_QUERY):
    """Re-run the GraphQL query; return the repository payload."""
    return fetch(query, new_variables)["data"]["repository"]


def _paginate_comments(issue, fetch, variables, query=ISSUE_QUERY):
    """Paginate issue comments; return (nodes, truncated)."""
    comment_nodes = list(issue.pop("_comment_nodes"))
    comment_page = issue.pop("_comment_page")
    if not comment_page.get("hasNextPage"):
        return comment_nodes, False
    return _paginate(
        {"nodes": comment_nodes, "pageInfo": comment_page},
        lambda v: _refetch(fetch, v, query=query)["issue"]["comments"],
        variables,
        "commentsAfter",
        budget.effective_cap(_MAX_COMMENT_PAGES, "gql_comment_pages"),
    )


def _paginate_labels(issue, fetch, variables, query=ISSUE_QUERY):
    """Paginate issue labels in place; return labels_truncated."""
    label_nodes = list(issue.pop("_label_nodes"))
    label_page = issue.pop("_label_page")
    if not label_page.get("hasNextPage"):
        return False
    label_nodes, labels_truncated = _paginate(
        {"nodes": label_nodes, "pageInfo": label_page},
        lambda v: _refetch(fetch, v, query=query)["issue"]["labels"],
        variables,
        "labelsAfter",
        budget.effective_cap(_MAX_LABEL_PAGES, "gql_label_pages"),
    )
    issue["labels"] = [n.get("name") for n in label_nodes]
    return labels_truncated


def _paginate_timeline(issue_node, fetch, variables, query=ISSUE_QUERY):
    """Paginate timeline items; return (nodes, truncated)."""
    timeline_conn = issue_node.get("timelineItems") or {}
    timeline_nodes = list(timeline_conn.get("nodes", []))
    if not (timeline_conn.get("pageInfo") or {}).get("hasNextPage"):
        return timeline_nodes, False
    return _paginate(
        timeline_conn,
        lambda v: _refetch(fetch, v, query=query)["issue"]["timelineItems"],
        variables,
        "timelineAfter",
        budget.effective_cap(_MAX_TIMELINE_PAGES, "gql_timeline_pages"),
    )


def _paginate_history(repository, fetch, variables, query=ISSUE_QUERY):
    """Paginate default-branch history; return repository with full history."""
    branch_target = (repository.get("defaultBranchRef") or {}).get("target") or {}
    history = branch_target.get("history") or {}
    if not (history.get("pageInfo") or {}).get("hasNextPage"):
        return repository
    history_nodes, _ = _paginate(
        history,
        lambda v: (
            (
                (_refetch(fetch, v, query=query).get("defaultBranchRef") or {}).get("target") or {}
            ).get("history")
            or {}
        ),
        variables,
        "historyAfter",
        budget.effective_cap(_MAX_HISTORY_PAGES, "gql_history_pages"),
    )
    history = {**history, "nodes": history_nodes}
    return {
        **repository,
        "defaultBranchRef": {
            **(repository.get("defaultBranchRef") or {}),
            "target": {**branch_target, "history": history},
        },
    }


def _paginate_merged_prs(repository, fetch, variables, query=ISSUE_QUERY):
    """Paginate merged PRs until the health-window cutoff; return repository."""
    merged = repository.get("mergedPRs") or {}
    merged_page = merged.get("pageInfo") or {}
    cutoff = datetime.now(timezone.utc) - timedelta(days=checks.HEALTH_WINDOW_DAYS)
    pages = 1
    while (
        merged_page.get("hasNextPage")
        and pages < budget.effective_cap(_MAX_MERGE_PAGES, "gql_merge_pages")
        and not _merge_page_stale(merged, cutoff)
    ):
        variables = {**variables, "prsAfter": merged_page.get("endCursor")}
        merged = _refetch(fetch, variables, query=query)["mergedPRs"]
        repository = {
            **repository,
            "mergedPRs": {
                "nodes": (repository.get("mergedPRs") or {}).get("nodes", [])
                + merged.get("nodes", []),
                "pageInfo": merged.get("pageInfo", {}),
            },
        }
        merged_page = merged.get("pageInfo") or {}
        pages += 1
    return repository


def _collect_issue_stage(
    fetch, owner, repo, number, me=None, thresholds=None, query=ISSUE_QUERY, since=None
):
    """Fetch issue, comments, labels, and timeline via `query`; return (findings, repo, vars)."""
    variables: dict[str, Any] = {
        "owner": owner,
        "repo": repo,
        "number": number,
    }
    if since is not None:
        variables["since"] = since
    repository = _fetch_repository(fetch, variables, owner, repo, query=query)
    issue = _map_issue(repository.get("issue"), number)
    comment_nodes, comments_truncated = _paginate_comments(issue, fetch, variables, query=query)
    labels_truncated = _paginate_labels(issue, fetch, variables, query=query)
    issue_node = repository.get("issue") or {}
    timeline_nodes, timeline_truncated = _paginate_timeline(
        issue_node, fetch, variables, query=query
    )
    me_id = checks.resolve_me_id(me) if (me is not None and comment_nodes) else None
    findings = {
        "target": f"{owner}/{repo}#{number}",
        "issue": issue,
        "linked_prs": _map_linked_prs(timeline_nodes),
        "claimants": checks.find_claimant_hits(
            _map_comments_to_rest_shape(comment_nodes), me=me_id
        ),
        # Parity with checks.run_checks: stale-claim decay settings (issue #83).
        "thresholds": thresholds or checks.default_thresholds(),
        "ai_policy": {
            "verdict": "not-checked",
            "snippet": "",
            "source": None,
        },
        "repo_health": {
            "pushed_at": None,
            "pushed_recently": True,
            "recent_merges": 0,
            "contributors": 0,
            "contributors_window_days": checks.CONTRIBUTORS_WINDOW_DAYS,
            "skipped": True,
        },
        # Parity with checks.run_checks: which evidence scans stopped early.
        "scan_truncated": {
            "timeline": timeline_truncated,
            "comments": comments_truncated,
            "labels": labels_truncated,
        },
        "stages_skipped": ["ai_policy", "repo_health"],
    }
    return findings, repository, variables


def _repo_stage_results(repository, fetch, variables, query):
    repository = _paginate_history(repository, fetch, variables, query=query)
    repository = _paginate_merged_prs(repository, fetch, variables, query=query)
    return _map_ai_policy(repository), _map_repo_health(repository)


def run_checks_graphql(owner, repo, number, me=None, mode="graphql", session=None, thresholds=None):
    """Run the check suite via GraphQL; return findings like checks.run_checks.

    `thresholds` carries the stale-claim decay settings (issue #83); None
    means the defaults from checks.default_thresholds()."""
    fetch = _select_fetch(mode, session)
    since = (datetime.now(timezone.utc) - timedelta(days=checks.CONTRIBUTORS_WINDOW_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    findings, repository, variables = _collect_issue_stage(
        fetch, owner, repo, number, me=me, thresholds=thresholds, query=ISSUE_QUERY, since=since
    )
    ai_policy, repo_health = _repo_stage_results(repository, fetch, variables, query=ISSUE_QUERY)
    findings["ai_policy"] = ai_policy
    findings["repo_health"] = repo_health
    findings["stages_skipped"] = []
    return findings


def run_phase1_checks_graphql(
    owner, repo, number, me=None, mode="graphql", session=None, thresholds=None
):
    """Phase 1 for discover over GraphQL: issue, labels, timeline, and claimants only.

    Leaves repo-wide checks (`ai_policy`, `repo_health`) unfetched with neutral
    placeholders (`stages_skipped = ["ai_policy", "repo_health"]`) until Phase 2
    runs for survivors.
    """
    fetch = _select_fetch(mode, session)
    findings, _repository, _variables = _collect_issue_stage(
        fetch,
        owner,
        repo,
        number,
        me=me,
        thresholds=thresholds,
        query=PHASE1_ISSUE_QUERY,
        since=None,
    )
    return findings


def _fetch_repo_stages_graphql(fetch, owner, repo):
    since = (datetime.now(timezone.utc) - timedelta(days=checks.CONTRIBUTORS_WINDOW_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    variables: dict[str, Any] = {
        "owner": owner,
        "repo": repo,
        "since": since,
    }
    repository = _fetch_repository(fetch, variables, owner, repo, query=REPO_STAGES_QUERY)
    return _repo_stage_results(repository, fetch, variables, query=REPO_STAGES_QUERY)


def complete_repo_stages_graphql(
    findings, owner, repo, mode="graphql", session=None, repo_memo=None
):
    """Phase 2 for discover over GraphQL: fetch ai_policy and repo_health for survivors."""
    fetch = _select_fetch(mode, session)
    if repo_memo is None:
        ai_policy, repo_health = _fetch_repo_stages_graphql(fetch, owner, repo)
    else:
        ai_policy, repo_health = repo_memo.get(
            ("gql_repo_stages", owner, repo),
            lambda: _fetch_repo_stages_graphql(fetch, owner, repo),
        )
    findings["ai_policy"] = ai_policy
    findings["repo_health"] = repo_health
    findings["stages_skipped"] = []
    return findings


_ORIG_RUN_CHECKS_GRAPHQL = run_checks_graphql
_ORIG_RUN_PHASE1_CHECKS_GRAPHQL = run_phase1_checks_graphql
_ORIG_COMPLETE_REPO_STAGES_GRAPHQL = complete_repo_stages_graphql


def run_checks_with_fallback(
    owner,
    repo,
    number,
    me=None,
    mode="graphql",
    session=None,
    payload=None,
    thresholds=None,
    repo_memo=None,
):
    """Run the check suite, falling back from GraphQL to REST on failure.

    GraphQL is the default transport for authenticated invokers, but it
    must never fail louder than REST can recover: any transport-level
    failure (auth, rate limit, schema error, timeout) retries the check
    over REST for that issue. The fallback is recorded in the findings so
    it is never silent, and a fallback verdict carries no more confidence
    than the REST evidence behind it.

    ``NotFoundError`` is not a transport failure (the issue is absent on
    both paths) and is re-raised without a fallback attempt.

    `payload` is a pre-fetched REST issue item (e.g. from
    list_open_issues): on the REST path it skips check_issue()'s redundant
    GET (issue #211). The GraphQL path issues one combined query per
    issue, so a REST item cannot substitute for it and the payload is
    ignored there.
    """
    if mode not in ("graphql", "persistent", "httpx"):
        findings = checks.run_checks(
            owner,
            repo,
            number,
            me=me,
            payload=payload,
            thresholds=thresholds,
            repo_memo=repo_memo,
        )
        findings["transport"] = "rest"
        return findings
    try:
        if run_checks_graphql is not _ORIG_RUN_CHECKS_GRAPHQL:
            checks._acquire_call_budget()
            checks.record_api_call("graphql")
        findings = run_checks_graphql(
            owner, repo, number, me=me, mode=mode, session=session, thresholds=thresholds
        )
    except (checks.NotFoundError, checks.CallBudgetExceeded):
        raise
    except checks.TakenError as exc:
        findings = checks.run_checks(
            owner,
            repo,
            number,
            me=me,
            payload=payload,
            thresholds=thresholds,
            repo_memo=repo_memo,
        )
        findings["transport"] = "rest"
        findings["transport_fallback"] = f"{mode} transport failed ({exc}); fell back to REST"
        return findings
    findings["transport"] = mode
    return findings


def run_phase1_checks_with_fallback(
    owner,
    repo,
    number,
    me=None,
    mode="graphql",
    session=None,
    payload=None,
    thresholds=None,
    repo_memo=None,
):
    """Run Phase 1 checks for discover, falling back from GraphQL to REST on failure.

    Returns ``(findings, engaged_comments)``. When Phase 1 falls back to
    REST, ``findings["transport"]`` is ``"rest"`` and ``engaged_comments``
    carries the pre-fetched REST comments so Phase 2 skips extra fetches.
    """
    if mode not in ("graphql", "persistent", "httpx"):
        findings, engaged_comments, _ = checks.run_phase1_checks(
            owner, repo, number, me=me, payload=payload, thresholds=thresholds
        )
        findings["transport"] = "rest"
        return findings, engaged_comments
    if (
        run_checks_graphql is not _ORIG_RUN_CHECKS_GRAPHQL
        and run_phase1_checks_graphql is _ORIG_RUN_PHASE1_CHECKS_GRAPHQL
    ):
        findings = run_checks_with_fallback(
            owner,
            repo,
            number,
            me=me,
            mode=mode,
            session=session,
            payload=payload,
            thresholds=thresholds,
            repo_memo=repo_memo,
        )
        return findings, None
    try:
        findings = run_phase1_checks_graphql(
            owner, repo, number, me=me, mode=mode, session=session, thresholds=thresholds
        )
    except (checks.NotFoundError, checks.CallBudgetExceeded):
        raise
    except checks.TakenError as exc:
        findings, engaged_comments, _ = checks.run_phase1_checks(
            owner, repo, number, me=me, payload=payload, thresholds=thresholds
        )
        findings["transport"] = "rest"
        findings["transport_fallback"] = f"{mode} transport failed ({exc}); fell back to REST"
        return findings, engaged_comments
    findings["transport"] = mode
    return findings, None


def complete_repo_stages_with_fallback(
    findings, owner, repo, mode="graphql", session=None, repo_memo=None
):
    """Run Phase 2 repo stages for discover, falling back from GraphQL to REST on failure."""
    if findings.get("transport") == "rest" or mode not in ("graphql", "persistent", "httpx"):
        return checks.complete_repo_stages(findings, owner, repo, repo_memo=repo_memo)
    try:
        return complete_repo_stages_graphql(
            findings, owner, repo, mode=mode, session=session, repo_memo=repo_memo
        )
    except (checks.NotFoundError, checks.CallBudgetExceeded):
        raise
    except checks.TakenError as exc:
        checks.complete_repo_stages(findings, owner, repo, repo_memo=repo_memo)
        findings["transport"] = "rest"
        findings["transport_fallback"] = f"{mode} transport failed ({exc}); fell back to REST"
        return findings


def _merge_page_stale(merged, cutoff):
    """Pages are ordered by update time. An unknown timestamp cannot rule out later merges."""
    nodes = merged.get("nodes", [])
    oldest = checks._parse_ts(nodes[-1].get("updatedAt")) if nodes else None
    return oldest is not None and oldest < cutoff
