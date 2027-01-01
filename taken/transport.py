"""In-process httpx transport for the GitHub REST API.

Phase 1 of the httpx migration: replaces one `gh api` subprocess per call
with a single persistent pooled httpx.Client per process. Phase 2 adds
ETag conditional requests: when the caller supplies an ETag, the transport
sends If-None-Match and surfaces 304 Not Modified for the caller
(taken/checks.py) to resolve against its response cache. Phase 3 adds
GraphQL: api_graphql POSTs queries through the same persistent client,
with points-based preemptive backoff read from each response's rateLimit
block. The credential is a broker surrogate that the egress proxy swaps
for the real one, or the token the invoker put in GH_TOKEN/GITHUB_TOKEN.
Either lives in memory only; it is never logged, never persisted.

Selection: a token in GH_TOKEN/GITHUB_TOKEN selects this transport, so
taken works without the `gh` CLI (issue #80). TAKEN_TRANSPORT overrides
that both ways: "httpx" opts in without a token, any other value keeps
the subprocess path. With neither set the subprocess path is used. When
httpx is selected but no credential is available, api_get raises
TransportAuthError and the caller falls back to the subprocess path:
degraded, not dead.

Pacing: every request first goes through the shared token-bucket pacer
when one is configured (TAKEN_THROTTLE_BIN_DIR), so old and new
transports share one budget during rollout. A second, additive layer
reads X-RateLimit-Remaining / X-RateLimit-Reset on every response and
sleeps preemptively when the budget is nearly spent.
"""

import atexit
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from datetime import datetime

from taken import __version__

API_BASE = "https://api.github.com/"
GRAPHQL_URL = "https://api.github.com/graphql"
DEFAULT_TIMEOUT = 60.0
_USER_AGENT = f"taken/{__version__} (httpx)"

# Prefix for the Authorization header value (S1192: defined once).
_BEARER_PREFIX = "Bearer "

# Optional locations for a credential broker and the shared token-bucket
# pacer, set through the environment (TAKEN_CREDENTIAL_BROKER_DIR and
# TAKEN_THROTTLE_BIN_DIR). When unset, auth falls back to
# GH_TOKEN/GITHUB_TOKEN (then to the subprocess path) and pacing relies
# on the header-aware backoff alone. There are no default paths: a
# hardcoded location would only ever be right on one machine.
_CREDENTIAL_BROKER_DIR = os.environ.get("TAKEN_CREDENTIAL_BROKER_DIR")
_THROTTLE_BIN_DIR = os.environ.get("TAKEN_THROTTLE_BIN_DIR")

# Preemptive rate-limit sleep: when the last response showed this many (or
# fewer) requests remaining, wait for the reset window before sending more.
_PREEMPTIVE_REMAINING_THRESHOLD = 10
# Longest preemptive sleep: beyond this, fail fast with TransportRateLimited
# instead of hanging the CLI (same philosophy as MAX_RETRY_AFTER_DELAY).
_MAX_PREEMPTIVE_SLEEP = 120.0


class TransportError(Exception):
    """Base class for httpx transport failures."""


class TransportAuthError(TransportError):
    """No credential available: the caller should use the subprocess path."""


class TransportTimeout(TransportError):
    """The request timed out."""


class TransportRateLimited(TransportError):
    """Preemptive backoff: the last response showed an exhausted budget."""

    def __init__(self, reset_epoch):
        # None (or 0) means the reset time is unknown, as on a bare 429.
        self.reset_epoch = reset_epoch
        when = f"; resets at {reset_epoch}" if reset_epoch else ""
        super().__init__(f"rate limit budget exhausted{when}")


_TOKEN_RE = re.compile(r"[\x21-\x7e]+")


def env_token():
    """The token in GH_TOKEN, then GITHUB_TOKEN; None when neither holds one.

    Surrounding whitespace is dropped. A value that is still not plain
    visible ASCII is ignored: it cannot go in a header, and the HTTP
    clients reject it with an error that quotes the whole value.
    """
    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(var, "").strip()
        if _TOKEN_RE.fullmatch(token):
            return token
    return None


def use_httpx():
    """True when REST calls should go over the httpx transport.

    An explicit TAKEN_TRANSPORT decides: "httpx" (any case) enables it and
    anything else keeps the subprocess path, which is the safe direction
    for a typo'd value. When it is unset, a token in the environment
    selects httpx, so `gh` is only needed when there is no token.
    """
    choice = os.environ.get("TAKEN_TRANSPORT", "").strip().lower()
    if choice:
        return choice == "httpx"
    return env_token() is not None


def quote_proxy_url(raw):
    """Rebuild a proxy URL with the userinfo percent-quoted.

    httpx rejects proxy URLs whose userinfo contains characters that
    urllib tolerates (raises InvalidURL on the raw form); quoting the
    username and password fixes it. URLs without userinfo pass through
    unchanged, as does input too malformed to parse (httpx will raise its
    own error for those).
    """
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port  # force the parse now, while we can fall back
    except ValueError:
        return raw
    if not parts.username:
        return raw
    userinfo = urllib.parse.quote(parts.username, safe="")
    if parts.password:
        userinfo += ":" + urllib.parse.quote(parts.password, safe="")
    host = parts.hostname or ""
    if port:
        host += f":{port}"
    netloc = f"{userinfo}@{host}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _raw_proxy_url():
    for var in ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        raw = os.environ.get(var)
        if raw:
            return raw
    return None


def _verify_arg():
    """CA bundle for TLS verification.

    With trust_env disabled httpx does not read SSL_CERT_FILE, so pass
    the bundle explicitly when the environment provides one (this
    environment's egress proxy intercepts TLS with an internal CA).
    Otherwise True (httpx/certifi default).
    """
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        path = os.environ.get(var)
        if path and os.path.isfile(path):
            return path
    return True


# httpx is imported lazily: the default subprocess transport path must work
# without the dependency installed, so nothing at module import time may
# require it. Only the httpx code path below touches it.
def _httpx():
    try:
        import httpx
    except ImportError as exc:
        raise TransportError("the httpx transport needs the 'httpx' package installed") from exc
    return httpx


def __getattr__(name):
    # PEP 562: keep `transport.httpx` working for existing consumers while
    # the real import stays lazy (see _httpx above).
    if name == "httpx":
        return _httpx()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _client_kwargs():
    kwargs = {
        "headers": {
            "Accept": "application/vnd.github+json",
            "User-Agent": _USER_AGENT,
        },
        "timeout": DEFAULT_TIMEOUT,
        "verify": _verify_arg(),
        "limits": _httpx().Limits(max_connections=20, max_keepalive_connections=20),
        # GitHub answers 301 for a renamed or moved repository. `gh` follows
        # it; httpx does not unless told to. The Authorization header is
        # dropped when a redirect leaves api.github.com.
        "follow_redirects": True,
    }
    raw_proxy = _raw_proxy_url()
    if raw_proxy is not None:
        # Explicit proxy with a quoted userinfo. trust_env must be off or
        # httpx would re-read (and choke on) the raw env URL itself.
        kwargs["proxy"] = quote_proxy_url(raw_proxy)
        kwargs["trust_env"] = False
    return kwargs


_client = None
_client_lock = threading.Lock()


def _get_client():
    """One persistent pooled client per process (httpx.Client is thread-safe)."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = _httpx().Client(**_client_kwargs())
                atexit.register(_close_client)
    return _client


def _close_client():
    global _client
    client, _client = _client, None
    if client is not None:
        client.close()


def _broker_entry_fn():
    """Return dynamic_credential_entry, or None when the broker is absent."""
    try:
        from dynamic_credentials import dynamic_credential_entry  # type: ignore[import-not-found]

        return dynamic_credential_entry
    except ImportError:
        pass
    if (
        _CREDENTIAL_BROKER_DIR
        and os.path.isdir(_CREDENTIAL_BROKER_DIR)
        and _CREDENTIAL_BROKER_DIR not in sys.path
    ):
        # Broker dir comes from TAKEN_CREDENTIAL_BROKER_DIR, when set.
        sys.path.insert(0, _CREDENTIAL_BROKER_DIR)
        try:
            from dynamic_credentials import (
                dynamic_credential_entry,
            )

            return dynamic_credential_entry
        except ImportError:
            return None
    return None


_surrogate = None
_surrogate_lock = threading.Lock()


def _resolve_bearer():
    """Return the Authorization header value, or None when unavailable.

    Surrogate first (this environment's authd; the egress proxy swaps it
    for the real credential), then the standard GH_TOKEN/GITHUB_TOKEN env
    vars. The value is never logged.
    """
    global _surrogate
    if _surrogate is not None:
        return _BEARER_PREFIX + _surrogate
    with _surrogate_lock:
        if _surrogate is not None:
            return _BEARER_PREFIX + _surrogate
        entry_fn = _broker_entry_fn()
        if entry_fn is not None:
            try:
                _surrogate = entry_fn("custom.github", "access_token")["surrogate"]
                return _BEARER_PREFIX + _surrogate
            except Exception:
                _surrogate = None
        token = env_token()
        if token is not None:
            return _BEARER_PREFIX + token
    return None


def has_credential():
    """True when api_get can authenticate, so it will not raise TransportAuthError."""
    return _resolve_bearer() is not None


def _clear_surrogate():
    global _surrogate
    with _surrogate_lock:
        _surrogate = None


_throttle_fn = None
_throttle_checked = False


def _load_throttle():
    """Return gh_throttle.throttle, or None when the pacer is absent."""
    global _throttle_fn, _throttle_checked
    if _throttle_checked:
        return _throttle_fn
    _throttle_checked = True
    try:
        from gh_throttle import throttle  # type: ignore[import-not-found]

        _throttle_fn = throttle
        return _throttle_fn
    except ImportError:
        pass
    if _THROTTLE_BIN_DIR and os.path.isdir(_THROTTLE_BIN_DIR) and _THROTTLE_BIN_DIR not in sys.path:
        sys.path.insert(0, _THROTTLE_BIN_DIR)
        try:
            from gh_throttle import throttle

            _throttle_fn = throttle
        except ImportError:
            _throttle_fn = None
    return _throttle_fn


def _pace(path):
    """Apply the shared token-bucket pace when the pacer is available."""
    throttle = _load_throttle()
    if throttle is not None:
        throttle(path)


_rate_limit_state = {"remaining": None, "reset": None}
_rate_limit_lock = threading.Lock()


def _note_rate_limit_headers(headers):
    try:
        remaining = headers.get("x-ratelimit-remaining")
        reset = headers.get("x-ratelimit-reset")
        with _rate_limit_lock:
            _rate_limit_state["remaining"] = int(remaining) if remaining is not None else None
            _rate_limit_state["reset"] = int(reset) if reset is not None else None
    except (TypeError, ValueError):
        pass


def _preemptive_sleep():
    """Sleep before sending when the last response showed a spent budget.

    Additive second layer under the token bucket: when remaining is at or
    below the threshold and the reset window is still in the future, wait
    it out instead of burning a request that would 403. A reset further
    out than _MAX_PREEMPTIVE_SLEEP raises TransportRateLimited so the CLI
    fails fast with a clear message instead of hanging.
    """
    with _rate_limit_lock:
        remaining = _rate_limit_state["remaining"]
        reset = _rate_limit_state["reset"]
    if remaining is None or reset is None or remaining > _PREEMPTIVE_REMAINING_THRESHOLD:
        return
    wait = reset - time.time()
    if wait <= 0:
        return
    if wait > _MAX_PREEMPTIVE_SLEEP:
        raise TransportRateLimited(reset)
    time.sleep(wait + 1.0)


def _single_get(endpoint, params, bearer, timeout, etag=None):
    client = _get_client()
    headers = {"Authorization": bearer}
    if etag is not None:
        headers["If-None-Match"] = etag
    try:
        resp = client.get(
            API_BASE + endpoint.lstrip("/"),
            params=params or {},
            headers=headers,
            timeout=timeout,
        )
    except _httpx().TimeoutException as exc:
        raise TransportTimeout(f"GET {endpoint} timed out after {timeout}s") from exc
    except _httpx().HTTPError as exc:
        raise TransportError(f"GET {endpoint} failed: {exc}") from exc
    _note_rate_limit_headers(resp.headers)
    return resp.status_code, resp.text, dict(resp.headers)


_request_hook = None


def set_request_hook(hook):
    """Register a callable(endpoint) invoked immediately before each HTTP send."""
    global _request_hook
    _request_hook = hook


def _before_http_request(endpoint):
    if _request_hook is not None:
        _request_hook(endpoint)


def api_get(endpoint, params=None, timeout=DEFAULT_TIMEOUT, etag=None):
    """GET one GitHub API path; return (status_code, body_text, headers).

    Single attempt: token-bucket pacing, preemptive rate-limit sleep, and
    one surrogate refresh on 401 all happen here. Retry policy stays with
    the caller (taken/checks.py). Raises TransportAuthError when no
    credential is available, TransportTimeout on timeout,
    TransportRateLimited when the budget is spent.

    When etag is given, the request is conditional (If-None-Match) and a
    304 Not Modified comes back as status 304 with an empty body; the
    caller resolves it against its cache. The etag parameter defaults to
    None so existing callers are unaffected.
    """
    _pace(endpoint)
    _preemptive_sleep()
    bearer = _resolve_bearer()
    if bearer is None:
        raise TransportAuthError("no credential available for the httpx transport")
    _before_http_request(endpoint)
    status, body, headers = _single_get(endpoint, params, bearer, timeout, etag=etag)
    if status == 401 and _surrogate is not None:
        # The surrogate may have expired: refresh once, retry once.
        _clear_surrogate()
        bearer = _resolve_bearer()
        if bearer is None:
            raise TransportAuthError("credential refresh failed for the httpx transport")
        _before_http_request(endpoint)
        status, body, headers = _single_get(endpoint, params, bearer, timeout, etag=etag)
    return status, body, headers


_ORIG_API_GET = api_get


# ---------------------------------------------------------------------------
# GraphQL (phase 3): POST queries through the same persistent client.
#
# GitHub's GraphQL budget is points-based, not call-based, so beside the
# shared token bucket (which paces calls) the transport tracks the
# points remaining/reset from each response's rateLimit block and sleeps
# preemptively when the points are nearly spent.
# ---------------------------------------------------------------------------

# Preemptive points sleep: when the last rateLimit block showed this many
# (or fewer) points remaining, wait for the reset window. The issue query
# costs on the order of tens of points; 100 leaves headroom for a few
# more queries before the reset.
_GRAPHQL_PREEMPTIVE_POINTS = 100
# Longest preemptive points sleep: beyond this, fail fast with
# TransportRateLimited instead of hanging (same philosophy as the REST
# layer's _MAX_PREEMPTIVE_SLEEP).
_GRAPHQL_MAX_PREEMPTIVE_SLEEP = 120.0

_graphql_rate_state = {"remaining": None, "reset": None}
_graphql_rate_lock = threading.Lock()


def _parse_graphql_ts(value):
    """Parse a GraphQL ISO-8601 timestamp to epoch seconds; None if unparseable."""
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _note_graphql_rate_limit(block):
    """Record remaining points/reset from a GraphQL rateLimit block."""
    try:
        remaining = block.get("remaining")
        reset = _parse_graphql_ts(block.get("resetAt"))
        with _graphql_rate_lock:
            _graphql_rate_state["remaining"] = int(remaining) if remaining is not None else None
            _graphql_rate_state["reset"] = reset
    # OverflowError: int() of a JSON number too big for a float (1e999).
    # OSError: a naive resetAt far from now has no local time on Windows.
    except (TypeError, ValueError, AttributeError, OverflowError, OSError):
        pass


def _preemptive_sleep_graphql():
    """Sleep before sending when the GraphQL points budget is nearly spent.

    Points-based twin of _preemptive_sleep: when the last rateLimit block
    showed at most _GRAPHQL_PREEMPTIVE_POINTS remaining and the reset is
    still in the future, wait it out instead of sending a query that
    would be rejected. A reset further out than
    _GRAPHQL_MAX_PREEMPTIVE_SLEEP raises TransportRateLimited so the
    caller fails fast with a clear message instead of hanging.
    """
    with _graphql_rate_lock:
        remaining = _graphql_rate_state["remaining"]
        reset = _graphql_rate_state["reset"]
    if remaining is None or reset is None or remaining > _GRAPHQL_PREEMPTIVE_POINTS:
        return
    wait = reset - time.time()
    if wait <= 0:
        return
    if wait > _GRAPHQL_MAX_PREEMPTIVE_SLEEP:
        raise TransportRateLimited(reset)
    time.sleep(wait + 1.0)


def _single_graphql_post(query, variables, bearer, timeout):
    client = _get_client()
    try:
        resp = client.post(
            GRAPHQL_URL,
            json={"query": query, "variables": variables or {}},
            headers={"Authorization": bearer, "Content-Type": "application/json"},
            timeout=timeout,
        )
    except _httpx().TimeoutException as exc:
        raise TransportTimeout(f"GraphQL query timed out after {timeout}s") from exc
    except _httpx().HTTPError as exc:
        raise TransportError(f"GraphQL query failed: {exc}") from exc
    return resp.status_code, resp.text


def api_graphql(query, variables=None, timeout=DEFAULT_TIMEOUT):
    """POST one GraphQL query; return (status_code, payload_dict).

    Single attempt: the shared token-bucket pace, the points-based
    preemptive sleep, and one surrogate refresh on 401 all happen here.
    Retry policy stays with the caller (taken/graphql.py). Raises
    TransportAuthError when no credential is available, TransportTimeout
    on timeout, TransportRateLimited when the points budget is spent (or
    the endpoint answers 429), and TransportError on transport failures
    or non-JSON responses. The GraphQL `errors` array is NOT interpreted
    here; the caller maps it to its own error types.
    """
    _pace("graphql")
    _preemptive_sleep()
    _preemptive_sleep_graphql()
    bearer = _resolve_bearer()
    if bearer is None:
        raise TransportAuthError("no credential available for the httpx transport")
    _before_http_request("graphql")
    status, text = _single_graphql_post(query, variables, bearer, timeout)
    if status == 401 and _surrogate is not None:
        # The surrogate may have expired: refresh once, retry once.
        _clear_surrogate()
        bearer = _resolve_bearer()
        if bearer is None:
            raise TransportAuthError("credential refresh failed for the httpx transport")
        _before_http_request("graphql")
        status, text = _single_graphql_post(query, variables, bearer, timeout)
    if status == 429:
        raise TransportRateLimited(None)
    if status >= 400:
        raise TransportError(f"GraphQL query failed: HTTP {status}")
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise TransportError("GraphQL response was not JSON") from exc
    if not isinstance(payload, dict):
        raise TransportError("GraphQL response was not a JSON object")
    data = payload.get("data")
    # The caller checks `data`; a non-object here must not crash the
    # rateLimit lookup before that check runs.
    rate_block = data.get("rateLimit") if isinstance(data, dict) else None
    if isinstance(rate_block, dict):
        _note_graphql_rate_limit(rate_block)
    return status, payload


_ORIG_API_GRAPHQL = api_graphql
