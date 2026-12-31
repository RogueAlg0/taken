"""Read-only GitHub checks used by taken.

REST access uses the invoker's own authentication. A token in GH_TOKEN or
GITHUB_TOKEN goes over the in-process httpx transport (taken/transport.py),
held in memory only; without one, calls shell out to the `gh` CLI and taken
never sees a token. TAKEN_TRANSPORT overrides the choice.
"""

import base64
import concurrent.futures
import contextlib
import contextvars
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from taken import budget, transport
from taken.verdict import FIRST_TIME_LABELS, GO, TAKEN, age_phrase, decide

API_TIMEOUT = 60
HEALTH_WINDOW_DAYS = 30
CONTRIBUTORS_WINDOW_DAYS = 90
CACHE_TTL_SECONDS = 3600
# A cache file that carries an ETag stays on disk this long past its last
# write (issue #127). After the TTL the httpx transport revalidates it with
# If-None-Match, and a 304 costs no rate-limit budget; a 304 rewrites the
# file, so the window restarts each time the entry is revalidated.
CACHE_ETAG_RETENTION_SECONDS = 7 * 24 * 3600

# Stale-claim decay thresholds (issue #83). PR_IDLE_DAYS is the number of
# days an open linked PR may sit without activity before its TAKEN signal
# weakens to CAUTION. CLAIM_SILENCE_DAYS is how long one claimant comment
# blocks as CAUTION on a simple issue (CLAIM_SILENCE_COMPLEX_DAYS on a
# complex one); the clock resets on any further activity by that claimant.
# All three are configurable via CLI flags; these are the defaults.
DEFAULT_PR_IDLE_DAYS = 90
DEFAULT_CLAIM_SILENCE_DAYS = 7
DEFAULT_CLAIM_SILENCE_COMPLEX_DAYS = 14


def default_thresholds():
    """The stale-claim decay thresholds decide() reads from the findings."""
    return {
        "pr_idle_days": DEFAULT_PR_IDLE_DAYS,
        "claim_silence_days": DEFAULT_CLAIM_SILENCE_DAYS,
        "claim_silence_complex_days": DEFAULT_CLAIM_SILENCE_COMPLEX_DAYS,
    }


_UTC_SUFFIX = "+00:00"
_BOT_SUFFIX = "[bot]"


def _parse_ts(ts):
    """Parse an ISO-8601 timestamp to an aware datetime; None when unknown."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", _UTC_SUFFIX))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def days_since(ts, now=None):
    """Whole days from an ISO-8601 timestamp until now; None when unknown."""
    dt = _parse_ts(ts)
    if dt is None:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0, (now - dt).days)


# Set to True (via --utc) to show absolute timestamps in UTC instead of the
# local timezone (issue #115). Display only: all time math stays in UTC.
_DISPLAY_UTC = False


def _display_tz():
    """Timezone for human output: UTC under --utc, else None (the local zone)."""
    return timezone.utc if _DISPLAY_UTC else None


def display_time(dt):
    """Format an aware datetime for humans, e.g. "2026-09-25 22:00 UTC-06:00".

    Converts to the local timezone (UTC under --utc) and always names the
    offset, so the reader never has to guess which zone a time is in.
    """
    shown = dt.astimezone(_display_tz())
    offset = shown.utcoffset() or timedelta(0)
    if not offset:
        return f"{shown:%Y-%m-%d %H:%M} UTC"
    sign = "-" if offset < timedelta(0) else "+"
    minutes = abs(offset) // timedelta(minutes=1)
    return f"{shown:%Y-%m-%d %H:%M} UTC{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def display_epoch(epoch):
    """display_time() for a Unix epoch; None when the epoch is not a valid time."""
    try:
        return display_time(datetime.fromtimestamp(epoch, tz=timezone.utc))
    except (TypeError, OverflowError, OSError, ValueError):
        return None


def pr_age_label(pr):
    """One-line age label for a linked-PR finding dict."""
    state = pr.get("state")
    if state == "open":
        word = "open"
    elif pr.get("merged"):
        word = "merged"
    else:
        word = state or "PR"
    return f"{word} PR #{pr.get('number')}, last activity {age_phrase(pr.get('idle_days'))}"


# Endpoints become positional arguments to the `gh api` subprocess, so keep
# them to a safe alphabet: no leading dash (which `gh` would parse as a
# flag), no whitespace or control characters. Every endpoint the codebase
# builds (repos/..., search/..., graphql, contents/...) fits this shape.
_ENDPOINT_SAFE_RE = re.compile(r"[A-Za-z0-9_./][A-Za-z0-9_./-]*")


def _require_safe_endpoint(endpoint):
    """Reject an endpoint string that could not be a plain API path."""
    if not isinstance(endpoint, str) or not _ENDPOINT_SAFE_RE.fullmatch(endpoint):
        raise TakenError(f"refusing to call unsafe API endpoint: {endpoint!r}")


# Timeline and comment scans page through the API instead of trusting the
# first 100 results: on a busy issue a linked PR or a claimant comment can
# hide on a later page, which would silently flip a verdict to GO.
# This is the baseline cap; the authenticated budget tier may raise it
# (see taken/budget.py), and embedders may lower it (the docs console
# sets it to 1 for its 60/hr budget).
MAX_SCAN_PAGES = 5

# Repo-health scan depths: merged-PR pages and commit pages per repo.
# Baselines; the authenticated budget tier may raise them.
_REPO_PULLS_PAGES = 1
_REPO_COMMITS_PAGES = 1

# Set to False (via --no-cache) to bypass the response cache.
_CACHE_ENABLED = True

# API usage stats for --verbose: per-endpoint subprocess call counts plus
# cache hits/misses. Recorded in gh_api (REST) and graphql._cached_or_fetch,
# the two funnels every GitHub request passes through. Guarded by a lock
# because --discover verifies candidates from a thread pool.
#
# --debug extends this with timing and cost stats: response bytes, retry
# counts, backoff sleep time, and per-phase timings ("cache", "rest",
# "graphql"). Only counts, timings, and sizes are recorded: never headers,
# tokens, or response bodies.
_API_STATS: dict[str, Any] = {
    "calls": {},
    "cache_hits": 0,
    "cache_misses": 0,
    "bytes_total": 0,
    "retries": 0,
    "backoff_seconds": 0.0,
    "phases": {},
}
_API_STATS_LOCK = threading.Lock()


def reset_api_stats() -> None:
    """Zero the --verbose/--debug API usage counters (called once per CLI run)."""
    with _API_STATS_LOCK:
        _API_STATS["calls"].clear()
        _API_STATS["cache_hits"] = 0
        _API_STATS["cache_misses"] = 0
        _API_STATS["bytes_total"] = 0
        _API_STATS["retries"] = 0
        _API_STATS["backoff_seconds"] = 0.0
        _API_STATS["phases"].clear()


def record_api_call(endpoint: str) -> None:
    """Count one real GitHub REST call against an endpoint."""
    with _API_STATS_LOCK:
        calls = _API_STATS["calls"]
        calls[endpoint] = calls.get(endpoint, 0) + 1


def _unrecord_api_call(endpoint: str) -> None:
    """Undo one API call count when an attempt failed before consuming quota."""
    with _API_STATS_LOCK:
        calls = _API_STATS["calls"]
        count = calls.get(endpoint, 0)
        if count <= 1:
            calls.pop(endpoint, None)
        else:
            calls[endpoint] = count - 1


def record_cache_result(hit: bool) -> None:
    """Count one cache lookup as a hit or a miss."""
    with _API_STATS_LOCK:
        if hit:
            _API_STATS["cache_hits"] += 1
        else:
            _API_STATS["cache_misses"] += 1


def record_bytes(count: int) -> None:
    """Add response body bytes to the --debug total (sizes only, never bodies)."""
    with _API_STATS_LOCK:
        _API_STATS["bytes_total"] += max(0, count)


def record_retry(backoff_seconds: float) -> None:
    """Count one backoff retry and accumulate the seconds slept for it."""
    with _API_STATS_LOCK:
        _API_STATS["retries"] += 1
        _API_STATS["backoff_seconds"] += max(0.0, backoff_seconds)


def record_phase(name: str, seconds: float) -> None:
    """Accumulate wall-clock seconds spent in a phase ("cache"/"rest"/"graphql").

    Sums across threads: with --discover's worker pool the total can exceed
    wall-clock time, which is the point (it measures API time, not elapsed).
    """
    with _API_STATS_LOCK:
        phases = _API_STATS["phases"]
        phases[name] = phases.get(name, 0.0) + max(0.0, seconds)


def api_stats_data() -> dict[str, Any]:
    """A lock-protected copy of the raw stats for the --debug JSON report."""
    with _API_STATS_LOCK:
        return {
            "calls": dict(_API_STATS["calls"]),
            "cache_hits": _API_STATS["cache_hits"],
            "cache_misses": _API_STATS["cache_misses"],
            "bytes_total": _API_STATS["bytes_total"],
            "retries": _API_STATS["retries"],
            "backoff_seconds": _API_STATS["backoff_seconds"],
            "phases": dict(_API_STATS["phases"]),
        }


def api_stats_summary() -> str:
    """One short --verbose report: tier, totals, per-endpoint call counts."""
    b = budget.current()
    with _API_STATS_LOCK:
        calls = dict(_API_STATS["calls"])
        hits = _API_STATS["cache_hits"]
        misses = _API_STATS["cache_misses"]
    total = sum(calls.values())
    lines = [
        f"Budget tier: {b.tier} ({b.hourly_requests:,} requests/hour); {total} used this run",
        f"API usage: {total} call{'s' if total != 1 else ''}, "
        f"{hits} cache hit{'s' if hits != 1 else ''}, "
        f"{misses} cache miss{'es' if misses != 1 else ''}",
    ]
    for endpoint in sorted(calls):
        count = calls[endpoint]
        lines.append(f"  {endpoint}: {count} call{'s' if count != 1 else ''}")
    return "\n".join(lines)


def budget_report() -> dict[str, Any]:
    """JSON-serializable per-run budget accounting for --json envelopes.

    Local only: built from the in-process request counters. Nothing
    leaves the process.
    """
    b = budget.current()
    return {
        "tier": b.tier,
        "hourly_budget": b.hourly_requests,
        "requests_used": sum(api_stats_data()["calls"].values()),
    }


def budget_line() -> str:
    """One concise stderr line: tier and requests used this run."""
    report = budget_report()
    return (
        f"budget: {report['tier']} tier, "
        f"{report['requests_used']} request{'s' if report['requests_used'] != 1 else ''} used "
        f"({report['hourly_budget']:,}/hour)"
    )


def _rate_limit_epoch_to_iso(epoch):
    try:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _probes_use_httpx():
    """True when _probe goes over httpx: it is selected and can authenticate."""
    return transport.use_httpx() and transport.has_credential()


def _probe(endpoint):
    """GET an endpoint outside the cache and the retry loop; None on failure.

    For the identity and rate-limit probes, whose endpoints are literals.
    Transport and subprocess errors propagate; both callers treat them as
    "unavailable".
    """
    if _probes_use_httpx():
        status, body, _headers = transport.api_get(endpoint, timeout=API_TIMEOUT)
        return body if status == 200 else None
    proc = subprocess.run(
        ["gh", "api", endpoint], capture_output=True, text=True, timeout=API_TIMEOUT
    )
    return (proc.stdout or "") if proc.returncode == 0 else None


def rate_limit_snapshot() -> dict[str, Any] | None:
    """Best-effort GitHub rate-limit state for --debug and the discover preflight.

    Reads `rate_limit` outside the response cache (caching would freeze the
    numbers) but records the call under the "rate_limit" endpoint so the
    totals stay honest. Never raises: returns None when unavailable.
    """
    try:
        if not _probes_use_httpx():
            # On httpx the transport's request hook does both.
            _acquire_call_budget()
            record_api_call("rate_limit")
        start = time.perf_counter()
        body = _probe("rate_limit")
        record_phase("rest", time.perf_counter() - start)
        if body is None:
            return None
        record_bytes(len(body.encode("utf-8")))
        resources = (json.loads(body or "{}") or {}).get("resources") or {}
        core = resources.get("core") or {}
        search = resources.get("search") or {}
        graphql = resources.get("graphql") or {}
        return {
            "core_remaining": core.get("remaining"),
            "core_limit": core.get("limit"),
            "core_reset": _rate_limit_epoch_to_iso(core.get("reset")),
            "search_remaining": search.get("remaining"),
            "search_limit": search.get("limit"),
            "search_reset": _rate_limit_epoch_to_iso(search.get("reset")),
            "graphql_remaining": graphql.get("remaining"),
            "graphql_limit": graphql.get("limit"),
            "graphql_reset": _rate_limit_epoch_to_iso(graphql.get("reset")),
        }
    except Exception:
        return None


def debug_report(
    total_seconds: float, rate_start: dict[str, Any] | None, rate_end: dict[str, Any] | None
) -> str:
    """Machine-readable --debug report: timings, cost, retries, rate limits.

    Safe by construction: only counts, timings, sizes, and rate-limit
    numbers. No request/response bodies, headers, or tokens ever pass
    through these counters.
    """
    data = api_stats_data()
    report = {
        "total_seconds": round(total_seconds, 3),
        "phases": {name: round(secs, 3) for name, secs in sorted(data["phases"].items())},
        "api_calls": sum(data["calls"].values()),
        "cache_hits": data["cache_hits"],
        "cache_misses": data["cache_misses"],
        "endpoints": dict(sorted(data["calls"].items())),
        "bytes_total": data["bytes_total"],
        "retries": data["retries"],
        "backoff_seconds": round(data["backoff_seconds"], 3),
        "rate_limit": {"start": rate_start, "end": rate_end},
    }
    return json.dumps(report, indent=2)


# In-process cache in front of the file cache: within one run, repeated
# reads of the same key (e.g. repo health for several issues in one repo)
# never touch disk at all.
_MEM_CACHE: dict[str, dict[str, Any]] = {}
_MEM_LOCK = threading.Lock()

PR_URL_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)")

CLAIMANT_PATTERNS = [
    "assign me",
    "can i work on",
    "i'd like to take",
    "i would like to work",
    "please assign",
    "working on this",
    "i'll take this",
    "i will take",
    "i'd love to take",
    "i'd love to work on",
    "could you assign",
    "assign this issue to me",
]

BAN_PHRASES = [
    "does not accept ai",
    "do not accept ai",
    "will not accept ai",
    "no ai-generated",
]

DISCLOSURE_PHRASES = [
    "assisted-by",
    "ai-assisted",
    "generative ai",
]

# "disclose" alone usually means reporting a vulnerability, so it only counts
# as an AI-disclosure policy on a line that is also about AI assistance.
AI_CONTEXT_RE = re.compile(
    r"\b(?:ai|artificial intelligence|genai|llms?|language models?"
    r"|chatgpt|claude|copilot|gemini)\b",
    re.IGNORECASE,
)

CONTRIBUTING_PATHS = [
    "CONTRIBUTING.md",
    ".github/CONTRIBUTING.md",
    "docs/CONTRIBUTING.md",
    "CONTRIBUTING.rst",
]

# FIRST_TIME_LABELS lives in taken/verdict.py so decide() can use it without
# a circular import; it is imported at the top of this module.


def friendly_labels(findings):
    """Issue labels marking it as first-time-contributor friendly.

    Returns the matching label names in their original casing.
    """
    labels = (findings.get("issue") or {}).get("labels") or []
    return [label for label in labels if label.lower() in FIRST_TIME_LABELS]


def welcoming_signals(findings):
    """Repo-level signs that outside contributions are welcome.

    Cheap: both signals come from data the check suite already fetches,
    so this adds no extra API calls.
    """
    signals = []
    source = (findings.get("ai_policy") or {}).get("source")
    if source:
        signals.append(f"has {source.split('/')[-1]}")
    merges = (findings.get("repo_health") or {}).get("recent_merges") or 0
    if merges:
        noun = "PR" if merges == 1 else "PRs"
        signals.append(f"{merges} {noun} merged recently")
    return signals


def milestone_text(milestone):
    """One line for a milestone, or None when there is none.

    Takes the findings shape or a raw REST milestone object. A closed
    milestone is still shown, marked "(closed)": the maintainer did triage
    the issue, but that plan is over.
    """
    if not isinstance(milestone, dict) or not milestone.get("title"):
        return None
    text = milestone["title"]
    due_on = milestone.get("due_on")
    if due_on:
        text += f" (due {due_on[:10]})"
    if _milestone_state(milestone) == "closed":
        text += " (closed)"
    return text


def milestone_is_open(milestone):
    """True when there is a milestone and its state is open."""
    return milestone_text(milestone) is not None and _milestone_state(milestone) == "open"


def milestone_summary(findings):
    """One-line milestone summary for the issue, or None when it has none.

    A milestone (especially one with a due date) means a maintainer has
    planned for the issue. It comes from the issue payload the check suite
    already fetches, so this adds no extra API calls.
    """
    return milestone_text((findings.get("issue") or {}).get("milestone"))


class TakenError(Exception):
    """Something went wrong talking to GitHub."""


class NotFoundError(TakenError):
    """A GitHub resource did not exist (HTTP 404)."""


class RateLimitError(TakenError):
    """GitHub API rate limit hit after retries: wait for the reset."""


class CallBudgetExceeded(Exception):
    """Raised when a run's API call budget cap is reached."""


class CallBudget:
    """Thread-safe API call counter and optional hard cap for a run."""

    def __init__(self, limit: int | None = None) -> None:
        self.limit = limit
        self.used = 0
        self._lock = threading.Lock()

    def exhausted(self) -> bool:
        """True when no uncached call slots remain."""
        with self._lock:
            return self.limit is not None and self.used >= self.limit

    def acquire(self) -> None:
        """Consume one API call slot or raise CallBudgetExceeded at the cap."""
        with self._lock:
            if self.limit is not None and self.used >= self.limit:
                raise CallBudgetExceeded(f"API call budget cap ({self.limit}) reached")
            self.used += 1

    def refund(self) -> None:
        """Refund one slot when an attempt did not consume budget (e.g. HTTP 304)."""
        with self._lock:
            if self.used > 0:
                self.used -= 1


_CALL_BUDGET_VAR: contextvars.ContextVar[CallBudget | None] = contextvars.ContextVar(
    "taken_call_budget", default=None
)


@contextlib.contextmanager
def call_budget_scope(limit: int | None = None):
    """Bind a per-run CallBudget via ContextVar for concurrent run isolation."""
    budget_obj = CallBudget(limit=limit)
    token = _CALL_BUDGET_VAR.set(budget_obj)
    try:
        yield budget_obj
    finally:
        _CALL_BUDGET_VAR.reset(token)


def submit_with_context(pool, fn, *args, **kwargs):
    """Submit work to a ThreadPoolExecutor preserving the caller's ContextVars."""
    ctx = contextvars.copy_context()
    return pool.submit(ctx.run, fn, *args, **kwargs)


def _acquire_call_budget() -> None:
    budget_obj = _CALL_BUDGET_VAR.get()
    if budget_obj is not None:
        budget_obj.acquire()


def _refund_call_budget() -> None:
    budget_obj = _CALL_BUDGET_VAR.get()
    if budget_obj is not None:
        budget_obj.refund()


@contextlib.contextmanager
def _uncounted(endpoint: str):
    """Keep an httpx call to `endpoint` out of the call budget and the totals."""
    token = _CALL_BUDGET_VAR.set(None)
    try:
        yield
    finally:
        _CALL_BUDGET_VAR.reset(token)
        _unrecord_api_call(endpoint)


def _on_transport_request(endpoint: str) -> None:
    _acquire_call_budget()
    record_api_call(endpoint)


transport.set_request_hook(_on_transport_request)


# Retry policy for the `gh` subprocess. Transient 5xx failures and rate-limit
# responses both get a bounded number of retries with backoff and jitter; the
# jitter keeps parallel discover workers from retrying in lockstep and
# multiplying budget burn. Throttles are retried (not a hard stop) because a
# brief pause rides out GitHub's secondary limits, which are about request
# velocity rather than spent budget; `Retry-After` is honored when the
# response carries one.
RETRY_ATTEMPTS = 3
RETRY_BASE_DELAY = 1.0
# Longest we will sleep for a single Retry-After directive: a huge value
# would hang the CLI, so cap it and let the final error surface instead.
MAX_RETRY_AFTER_DELAY = 120.0

# Minimum gap between search/issues calls. GitHub's secondary rate limits
# throttle request velocity, not budget, and they stay invisible to
# `gh api rate_limit`: a cold discover run died 12.5s in on back-to-back
# searches. Kept a module constant (not a flag) until --debug data argues
# for tuning it.
SEARCH_MIN_INTERVAL = 2.0

_search_lock = threading.Lock()
_last_search_at = 0.0


def _wait_search_pace():
    """Sleep until SEARCH_MIN_INTERVAL has passed since the last search.

    The caller must already hold _search_lock. Keeping the pace wait
    under the same lock that guards the search subprocess is what caps
    in-flight search requests at one: a thread cannot even start pacing
    its next search until the previous search (pace wait, subprocess,
    and retries) has fully finished.
    """
    global _last_search_at
    wait = SEARCH_MIN_INTERVAL - (time.monotonic() - _last_search_at)
    if wait > 0:
        time.sleep(wait)
    _last_search_at = time.monotonic()


_TRANSIENT_5XX_RE = re.compile(
    r"\b50[0234]\b|internal server error|bad gateway|service unavailable|gateway timeout",
    re.IGNORECASE,
)
_SECONDARY_RATE_LIMIT_RE = re.compile(r"secondary rate limit", re.IGNORECASE)
_RETRY_AFTER_RE = re.compile(r"retry-?after[:\s]+(\d+)", re.IGNORECASE)
# A bare "404" substring also matches IDs like 40412; require a word boundary
# so only a real HTTP 404 status is treated as not-found.
_HTTP_404_RE = re.compile(r"\b404\b")


def _retry_after_seconds(err):
    """Parse a Retry-After directive (seconds) from an error message, if any."""
    match = _RETRY_AFTER_RE.search(err or "")
    if not match:
        return None
    try:
        seconds = int(match.group(1))
    except ValueError:
        return None
    return max(0.0, min(float(seconds), MAX_RETRY_AFTER_DELAY))


def _require_dict(value, endpoint):
    """Fail closed: a check that got a non-object response must error, not guess."""
    if not isinstance(value, dict):
        raise TakenError(f"`gh api {endpoint}` returned an unexpected response")
    return value


class SearchResults(list):
    """Search rows retaining GitHub's partial-result signal."""

    def __init__(self, items=(), *, truncated=False, incomplete=False):
        super().__init__(items)
        self.truncated = truncated
        self.incomplete = incomplete


def search_issues(query, per_page=50):
    """Search issues via the GitHub search API.

    This is the same source the web aggregators use; we piggyback on it for
    candidates and do our own verification and ranking on top.
    """
    items, _total = search_issues_page(query, per_page=per_page)
    return items


def search_issues_page(query, per_page=50, page=1):
    """Search issues and return (items, total_count).

    items is the one page the API returned (at most per_page); total_count
    is the number of matches the API reports, which can be far larger.
    total_count is None when the response has no integer there.
    """
    params = {"q": query, "per_page": str(per_page), "sort": "updated", "order": "desc"}
    if page > 1:
        params["page"] = str(page)
    data = _require_dict(
        _call_gh_api("search/issues", params),
        "search/issues",
    )
    items = data.get("items")
    if not isinstance(items, list):
        raise TakenError("search/issues returned an unexpected response")
    total = data.get("total_count")
    if not isinstance(total, int) or isinstance(total, bool):
        total = None
    incomplete = bool(data.get("incomplete_results"))
    limited = incomplete or (total is not None and total > len(items))
    return SearchResults(
        items,
        truncated=limited or (total is None and len(items) >= per_page),
        incomplete=incomplete,
    ), total


def _require_list(value, endpoint):
    """Fail closed: a check that got a non-list response must error, not guess."""
    if not isinstance(value, list):
        raise TakenError(f"`gh api {endpoint}` returned an unexpected response")
    return value


_CACHE_FILE_SUFFIX = ".json"
# Legacy single-file cache name (was duplicated 3x, S1192).
_LEGACY_CACHE_FILENAME = "api_cache.json"
# Temp-file prefix for atomic cache writes (was duplicated 3x, S1192).
_CACHE_TMP_PREFIX = ".cache-"


def _cache_dir():
    """Location of the API response cache. Overridable via TAKEN_CACHE_DIR."""
    raw = os.environ.get("TAKEN_CACHE_DIR")
    if raw:
        # Expand ~ for convenience and to make safety checks reliable.
        return os.path.expanduser(raw)
    return os.path.join(os.path.expanduser("~"), ".cache", "taken")


def cache_dir():
    """Public location of the API response cache, for callers outside this module.

    The CLI uses it to name the directory in its --clear-cache messages.
    """
    return _cache_dir()


def _cache_path():
    """Legacy single-file cache location (kept for one migration step)."""
    return os.path.join(_cache_dir(), _LEGACY_CACHE_FILENAME)


def _cache_file(key):
    """One file per cache key.

    The old design kept every entry in a single JSON file, so each write
    under threads re-read and re-wrote tens of megabytes while holding a
    lock, serializing all workers. Per-key files with atomic replace need
    no lock at all: concurrent writers to different keys never conflict,
    and same-key races resolve to last-writer-wins with a valid file.
    """
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return os.path.join(_cache_dir(), "v2", digest + _CACHE_FILE_SUFFIX)


def _cache_key(endpoint, params):
    parts = [endpoint.lstrip("/")]
    for key in sorted(params or {}):
        parts.append(f"{key}={(params or {})[key]}")
    return "|".join(parts)


_IDENTITY = None
_IDENTITY_LOGIN = None
_IDENTITY_FETCHED = False
_IDENTITY_FETCHED_AT = None
# Re-resolve the gh identity after this TTL so that a `gh auth switch` in a
# long-running process (e.g. the MCP server) cannot keep serving a stale
# identity's cache namespace for its whole lifetime.
_IDENTITY_TTL_SECONDS = 30.0

_LOGIN_SAFE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?(?:\[bot\])?$")


def _user_id(user):
    """Extract a positive integer GitHub user ID from a user dict, or None."""
    if not isinstance(user, dict):
        return None
    for key in ("databaseId", "id"):
        uid = user.get(key)
        if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
            return uid
    return None


def _parse_me_id(me):
    """Extract a numeric user ID from an explicit `--me` value without network I/O."""
    if isinstance(me, bool) or me is None:
        return None
    if isinstance(me, int):
        return me if me > 0 else None
    if isinstance(me, str):
        text = me.strip()
        if text.isascii() and text.isdigit():
            uid = int(text)
            return uid if uid > 0 else None
        return None
    if isinstance(me, dict):
        return _user_id(me)
    return None


def resolve_me_id(me):
    """Resolve `--me` (numeric user ID or GitHub login) to a numeric user ID.

    Numeric IDs resolve directly without API calls. A login matches the
    memoized authenticated `gh` identity when available (without triggering
    a new subprocess probe), otherwise looks up `users/<login>`. Unresolvable
    Unresolvable, bot-suffixed, or unknown logins return None (fail closed:
    never guess a match on login).
    """
    uid = _parse_me_id(me)
    if uid is not None:
        return uid
    if not isinstance(me, str):
        return None
    login = me.strip()
    if not login or ".." in login or not _LOGIN_SAFE_RE.fullmatch(login):
        return None
    if _IDENTITY_FETCHED:
        now = time.monotonic()
        if _IDENTITY_FETCHED_AT is None or (now - _IDENTITY_FETCHED_AT) < _IDENTITY_TTL_SECONDS:
            if (
                _IDENTITY_LOGIN == login.lower()
                and isinstance(_IDENTITY, int)
                and not isinstance(_IDENTITY, bool)
                and _IDENTITY > 0
            ):
                return _IDENTITY
    if login.endswith(_BOT_SUFFIX):
        return None
    endpoint = f"users/{login}"
    _require_safe_endpoint(endpoint)
    try:
        data = _require_dict(_call_gh_api(endpoint), endpoint)
    except NotFoundError:
        return None
    return _user_id(data)


def _github_identity():
    """Return the authenticated numeric user ID, memoized with a short TTL.

    Cache entries are namespaced by numeric user ID so that account renames
    keep cache continuity while switching identities (`gh auth switch`, or a
    shared TAKEN_CACHE_DIR on a shared machine) cannot serve one identity's
    cached data to another. Returns None when the numeric ID cannot be
    determined; callers fail closed in that case. The GITHUB_TOKEN of a
    GitHub Actions job ends there too: it belongs to an app, not a user, and
    cannot read `user`.
    """
    global _IDENTITY, _IDENTITY_LOGIN, _IDENTITY_FETCHED, _IDENTITY_FETCHED_AT
    now = time.monotonic()
    if _IDENTITY_FETCHED:
        # A None timestamp (e.g. a seeded/reset state) counts as freshly
        # resolved; only a real fetch records a timestamp to TTL against.
        if _IDENTITY_FETCHED_AT is None or (now - _IDENTITY_FETCHED_AT) < _IDENTITY_TTL_SECONDS:
            return _IDENTITY
    _IDENTITY_FETCHED = True
    _IDENTITY_FETCHED_AT = now
    _IDENTITY = None
    _IDENTITY_LOGIN = None
    try:
        # Uncounted on both transports: a run whose call budget is spent
        # must not lose its identity, and with it the cache.
        with _uncounted("user"):
            body = _probe("user")
        if body:
            data = json.loads(body)
            uid = _user_id(data)
            if uid is not None:
                _IDENTITY = uid
                login = (data.get("login") or "").strip().lower()
                _IDENTITY_LOGIN = login or None
    except Exception:
        _IDENTITY = None
        _IDENTITY_LOGIN = None
    return _IDENTITY


def _namespaced_key(key):
    """Bind a cache key to the authenticated GitHub numeric user ID.

    Returns None when the numeric ID is unknown; the cache then behaves as a
    permanent miss (fail closed) rather than risk cross-identity leakage or
    matching legacy login-keyed entries.
    """
    identity = _github_identity()
    if not isinstance(identity, int) or isinstance(identity, bool) or identity <= 0:
        return None
    return f"github-user-id:{identity}|{key}"


def _mem_get(key):
    with _MEM_LOCK:
        entry = _MEM_CACHE.get(key)
    if not entry:
        return None
    if time.time() - entry["fetched_at"] > CACHE_TTL_SECONDS:
        return None
    return entry["data"]


def _mem_put(key, entry):
    with _MEM_LOCK:
        _MEM_CACHE[key] = entry


def _sweep_expired():
    """Best-effort removal of stale cache files, run probabilistically.

    A file past the TTL goes unless it carries an ETag: the httpx transport
    can still revalidate that one with a free 304, so it stays until
    CACHE_ETAG_RETENTION_SECONDS (issue #127).
    """
    try:
        now = time.time()
        for name in os.listdir(os.path.join(_cache_dir(), "v2")):
            if not name.endswith(_CACHE_FILE_SUFFIX):
                continue
            path = os.path.join(_cache_dir(), "v2", name)
            try:
                age = now - os.path.getmtime(path)
                if age <= CACHE_TTL_SECONDS:
                    continue
                if age <= CACHE_ETAG_RETENTION_SECONDS and _carries_etag(path):
                    continue
                os.unlink(path)
            except OSError:
                pass
    except OSError:
        pass


def _carries_etag(path):
    """True when the cache file at path holds an entry a 304 could reuse."""
    entry = _read_cache_entry(path)
    return entry is not None and bool(entry.get("etag"))


_PROTECTED_ROOTS = {
    "",
    "/",
    "/home",
    "/Users",
    "/root",
    "/etc",
    "/var",
    "/tmp",
    "/usr",
    "/bin",
    "/sbin",
    "/private",
    "/private/etc",
    "/private/var",
    "/private/tmp",
    "/System",
    "/Library",
    "/Applications",
    "/Volumes",
    "/System/Volumes",
    "/System/Volumes/Data",
    "/System/Volumes/Data/home",
    "/System/Volumes/Data/Users",
    "/System/Volumes/Data/root",
    "/System/Volumes/Data/private",
}


def _list_dir(path):
    """List a real directory's entries, or None if it is not listable.

    Symlinks never qualify, and any OSError (missing dir, permission
    denied, listdir failure) yields None instead of raising.
    """
    try:
        if not os.path.isdir(path) or os.path.islink(path):
            return None
        return os.listdir(path)
    except OSError:
        return None


def _is_plain_file(path):
    """True if path is a regular file and not a symlink (OSError -> False)."""
    try:
        return os.path.isfile(path) and not os.path.islink(path)
    except OSError:
        return False


def _v2_entry_ok(v2_path, v2_name):
    """True if one v2/ entry is an acceptable taken cache artifact."""
    try:
        if os.path.isdir(v2_path) or os.path.islink(v2_path):
            return False
    except OSError:
        return False
    if v2_name == _LEGACY_CACHE_FILENAME:
        return False
    return v2_name.endswith(_CACHE_FILE_SUFFIX) or v2_name.startswith(_CACHE_TMP_PREFIX)


def _v2_dir_ok(path):
    """True if path is a listable v2 dir with only acceptable entries."""
    entries = _list_dir(path)
    return entries is not None and all(
        _v2_entry_ok(os.path.join(path, name), name) for name in entries
    )


def _root_entry_status(name, path):
    """Classify one cache-dir root entry.

    Returns "indicator" for a cache artifact proving a taken cache,
    "tolerated" for an allowed temp file, or None when the entry
    disqualifies the directory.
    """
    if name == "v2":
        return "indicator" if _v2_dir_ok(path) else None
    if name == _LEGACY_CACHE_FILENAME:
        return "indicator" if _is_plain_file(path) else None
    if name.startswith(_CACHE_TMP_PREFIX):
        return "tolerated" if _is_plain_file(path) else None
    return None


def _looks_like_taken_cache(cache_dir):
    """Return True if cache_dir matches the exact taken cache structure.

    taken's on-disk cache contains only api_cache.json at the top level and
    v2/<digest>.json entry files directly under v2/. Temporary files created
    during atomic writes (prefix '.cache-') under v2/ or at the root are also
    tolerated.

    Any unexpected file, unexpected subdirectory (including empty directories),
    nested directory under v2/, or nested api_cache.json disqualifies the
    directory. An arbitrary empty directory without taken cache artifacts
    does not qualify.
    """
    root_entries = _list_dir(cache_dir)
    if not root_entries:
        return False

    indicators = 0
    for name in root_entries:
        status = _root_entry_status(name, os.path.join(cache_dir, name))
        if status is None:
            return False
        if status == "indicator":
            indicators += 1

    return indicators > 0


def _is_cache_dir_safe(cache_dir):
    """Return True only if cache_dir is safe to delete wholesale.

    Accepts the default cache location (and paths inside it) outright. Any
    other path is accepted only if the directory actually looks like a taken
    cache — containing nothing but our own cache files. This fails closed: a
    malicious or accidental TAKEN_CACHE_DIR value (e.g. "/" or "/etc") can
    never cause unrelated directories to be deleted via shutil.rmtree().
    """
    try:
        raw_expanded = os.path.expanduser(cache_dir)
        raw_abs = os.path.abspath(raw_expanded).rstrip(os.path.sep)
        resolved = os.path.realpath(cache_dir).rstrip(os.path.sep)
    except (OSError, ValueError):
        return False

    # Block root itself.
    if (
        not resolved
        or resolved in ("/", os.path.sep)
        or not raw_abs
        or raw_abs in ("/", os.path.sep)
    ):
        return False

    # Block user home directory (raw and resolved).
    try:
        home_raw = os.path.abspath(os.path.expanduser("~")).rstrip(os.path.sep)
        home_resolved = os.path.realpath(os.path.expanduser("~")).rstrip(os.path.sep)
        if resolved in (home_raw, home_resolved) or raw_abs in (home_raw, home_resolved):
            return False
    except (OSError, ValueError):
        return False

    # Block protected system roots (checking both raw and resolved paths to handle
    # firmlinks and symlinks).
    if raw_abs in _PROTECTED_ROOTS or resolved in _PROTECTED_ROOTS:
        return False

    # Allow the default cache location and any explicitly set absolute path
    # that lives inside it.
    default_cache = os.path.realpath(
        os.path.join(os.path.expanduser("~"), ".cache", "taken")
    ).rstrip(os.path.sep)
    if resolved == default_cache or resolved.startswith(default_cache + os.path.sep):
        return True

    # Anything else must prove it is a taken cache: it must exist and contain
    # nothing but our own cache files. A missing directory has nothing to
    # clear, and refusing surfaces a misconfigured TAKEN_CACHE_DIR instead of
    # silently reporting "cleared 0".
    return os.path.isdir(resolved) and _looks_like_taken_cache(resolved)


def clear_cache():
    """Delete the on-disk API response cache.

    Counts the cache entry files first so callers can report what was
    removed. Also drops the in-memory cache. Never raises: cache
    problems must not break the tool.

    Returns the number of cache entry files removed, or -1 if the path
    was rejected as unsafe (no deletion performed).
    """
    cache_dir = _cache_dir()
    if not _is_cache_dir_safe(cache_dir):
        _MEM_CACHE.clear()
        return -1
    removed = 0
    for _root, _dirs, files in os.walk(cache_dir):
        removed += sum(1 for name in files if name.endswith(_CACHE_FILE_SUFFIX))
    try:
        shutil.rmtree(cache_dir)
    except OSError:
        pass
    _MEM_CACHE.clear()
    return removed


def _load_cache_file(key):
    """Read the cache file for key; see _read_cache_entry."""
    return _read_cache_entry(_cache_file(key))


def _read_cache_entry(path):
    """Read one cache file; None when it is absent, unreadable, or malformed.

    The file is local but not trusted to be well formed: a crash, a full
    disk, or another writer can leave anything there. Only a JSON object
    with a "data" key counts as an entry; anything else reads as a miss.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            entry = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(entry, dict) or "data" not in entry:
        return None
    # The ETag goes back out as an If-None-Match header, which must be an
    # ASCII string: anything else would crash the conditional request.
    etag = entry.get("etag")
    if etag is not None and not (isinstance(etag, str) and etag.isascii()):
        return None
    return entry


def _cache_read(key):
    key = _namespaced_key(key)
    if key is None:
        return None
    cached = _mem_get(key)
    if cached is not None:
        return cached
    entry = _load_cache_file(key)
    if entry is None:
        return None
    try:
        if time.time() - entry["fetched_at"] > CACHE_TTL_SECONDS:
            return None
    except (KeyError, TypeError, OverflowError):
        return None
    _mem_put(key, entry)
    return entry["data"]


def _cache_entry(key):
    """Return the raw cache entry for key, ignoring TTL.

    Used for ETag revalidation: a TTL-expired entry still carries its ETag
    and body, so a conditional request can avoid a full fetch. Returns None
    when the entry is absent or unreadable. The entry dict has fetched_at,
    data, and etag keys; etag may be absent in entries written before ETag
    support, so callers must use .get("etag").
    """
    namespaced = _namespaced_key(key)
    if namespaced is None:
        return None
    with _MEM_LOCK:
        entry = _MEM_CACHE.get(namespaced)
    if entry is None:
        entry = _load_cache_file(namespaced)
    return entry


def _cache_write(key, data, etag=None):
    key = _namespaced_key(key)
    if key is None:
        return
    entry = {"fetched_at": time.time(), "data": data, "etag": etag}
    _mem_put(key, entry)
    try:
        path = _cache_file(key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # Atomic write: readers never see a half-written file.
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=_CACHE_TMP_PREFIX)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(entry, fh)
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        # Drop the legacy single-file cache the first time we write new style.
        try:
            os.unlink(_cache_path())
        except OSError:
            pass
        # S2245 false positive: non-crypto use; this only jitters
        # how often the cache sweeps expired entries.
        if random.random() < 0.05:  # NOSONAR
            _sweep_expired()
    except OSError:
        pass  # the cache must never break the tool


def _is_rate_limited(err):
    """Detect rate-limit signals in `gh` stderr (HTTP 429 / 403 rate limit)."""
    lowered = err.lower()
    return "rate limit" in lowered or "429" in lowered or "too many requests" in lowered


def _rate_limit_message(endpoint, err):
    """Dedicated rate-limit message, with the reset time when gh reports one.

    Secondary-limit throttles get their own wording: GitHub's reset-time
    advice does not apply to them, and `gh api rate_limit` does not show
    them, so pointing the user there would be misleading.
    """
    if _SECONDARY_RATE_LIMIT_RE.search(err or ""):
        return (
            f"GitHub API secondary rate limit hit for `gh api {endpoint}`. "
            "GitHub asks clients to wait a few minutes before retrying; this "
            "limit is not shown by `gh api rate_limit`. "
            "No verdict was recorded."
        )
    reset = None
    match = re.search(r"reset\D*?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?)", err, re.IGNORECASE)
    if match:
        reset = match.group(1).replace("T", " ")
    else:
        match = re.search(
            r"(?:try again in|retry after|resets? in)\s+([^\n.]{1,40})", err, re.IGNORECASE
        )
        if match:
            reset = "in " + match.group(1).strip()
    when = (
        f" Rate limit resets {reset}."
        if reset
        else " Check `gh api rate_limit` for the reset time."
    )
    return (
        f"GitHub API rate limit exceeded for `gh api {endpoint}`.{when} "
        "No verdict was recorded: wait for the reset instead of retrying."
    )


# `gh` exits with this code when it has no login and no token to use.
_GH_EXIT_NOT_LOGGED_IN = 4


def _no_auth_message():
    """Say how to authenticate, for when `gh` is needed but not usable."""
    if transport.env_token() is not None:
        # Only an explicit TAKEN_TRANSPORT gets here with a token set.
        return (
            "the `gh` CLI is not installed or not on PATH, and TAKEN_TRANSPORT asks for it; "
            "unset TAKEN_TRANSPORT to use the token from the environment"
        )
    return (
        "no GitHub authentication found: set GH_TOKEN (or GITHUB_TOKEN) to a token, "
        "or install the `gh` CLI (https://cli.github.com) and run `gh auth login`"
    )


def _gh_api_attempt(cmd, endpoint):
    """Run one `gh api` subprocess attempt; return the completed process.

    Raises TakenError when `gh` is missing or the call times out.
    """
    try:
        _acquire_call_budget()
        record_api_call(endpoint)
        rest_start = time.perf_counter()
        # S6350 (command argument injection) is a false positive here:
        # list-form argv with shell=False, endpoint allowlisted after
        # normalization (see _gh_api_run), so no argument can be read as a
        # flag. The marker is on both lines because the sink spans them.
        proc = subprocess.run(  # NOSONAR
            cmd, capture_output=True, text=True, timeout=API_TIMEOUT
        )  # NOSONAR
        record_phase("rest", time.perf_counter() - rest_start)
        return proc
    except FileNotFoundError:
        raise TakenError(_no_auth_message()) from None
    except subprocess.TimeoutExpired:
        raise TakenError(f"`gh api {endpoint}` timed out after {API_TIMEOUT}s") from None


def _gh_api_backoff(err, attempt, honor_retry_after):
    """Sleep with jittered exponential backoff before the next retry.

    Throttled responses honor Retry-After when present; a brief pause rides
    out secondary limits, which are about request velocity rather than spent
    budget. Jitter keeps parallel discover workers from retrying in lockstep.
    """
    delay = None
    if honor_retry_after:
        delay = _retry_after_seconds(err)
    if delay is None:
        delay = RETRY_BASE_DELAY * (2 ** (attempt - 1)) + random.uniform(0, 0.5)
    record_retry(delay)
    time.sleep(delay)


def _gh_api_maybe_retry(endpoint, proc, attempt):
    """Handle a failed attempt: sleep, then return the next attempt count.

    Raises when the failure is terminal. Rate-limit signals are checked
    first: a throttled response may cite numeric IDs (e.g. installation
    40412) that must not be misread as HTTP 404 below.
    """
    if proc.returncode == _GH_EXIT_NOT_LOGGED_IN:
        raise TakenError(_no_auth_message())
    err = (proc.stderr or "").strip()
    if _is_rate_limited(err):
        attempt += 1
        if attempt >= RETRY_ATTEMPTS:
            raise RateLimitError(_rate_limit_message(endpoint, err))
        # Throttled: back off with jitter so parallel discover workers
        # don't retry in lockstep.
        _gh_api_backoff(err, attempt, honor_retry_after=True)
        return attempt
    if _HTTP_404_RE.search(err) or "Not Found" in err:
        raise NotFoundError(f"not found: {endpoint}")
    attempt += 1
    if not _TRANSIENT_5XX_RE.search(err) or attempt >= RETRY_ATTEMPTS:
        raise TakenError(f"`gh api {endpoint}` failed: {err[:300]}")
    # Transient 5xx: back off with jitter so parallel discover workers
    # don't retry in lockstep.
    _gh_api_backoff(err, attempt, honor_retry_after=False)
    return attempt


def _gh_api_run(cmd, endpoint, paced):
    """Run one `gh api` call through the retry loop; return parsed JSON.

    When paced is True, every attempt starts with the search pace wait.
    The caller must hold _search_lock for the whole call, so the pace
    wait, the subprocess, and any retry backoff are all serialized and
    two search subprocesses can never be in flight at once.
    """
    # Defense in depth: re-validate the endpoint at the subprocess boundary
    # so no future caller can reach subprocess.run with an unvalidated path.
    # The allowlist admits only plain API path characters (never a leading
    # dash, a space, or shell metacharacters), and the command is passed as
    # a list without shell=True, so argument injection is not possible.
    _require_safe_endpoint(endpoint)
    attempt = 0
    while True:
        if paced:
            _wait_search_pace()
        proc = _gh_api_attempt(cmd, endpoint)
        if proc.returncode == 0:
            break
        attempt = _gh_api_maybe_retry(endpoint, proc, attempt)
    record_bytes(len((proc.stdout or "").encode("utf-8")))
    try:
        data = json.loads(proc.stdout)
    except (json.JSONDecodeError, RecursionError):
        raise TakenError(f"`gh api {endpoint}` did not return JSON") from None
    return data


def gh_api(endpoint, params=None):
    """GET a GitHub API endpoint and return parsed JSON.

    transport.use_httpx() picks the transport: with a token in the
    environment (or TAKEN_TRANSPORT=httpx) the persistent in-process client
    in taken/transport.py, otherwise one `gh api` subprocess per call. The
    httpx path falls back to the subprocess path when no credential is
    available.

    On the httpx path, a TTL-expired cache entry that carries an ETag is
    revalidated with a conditional GET (If-None-Match) instead of a full
    fetch; a 304 serves the stale body with a refreshed TTL and consumes
    no rate-limit budget. Response ETags are persisted alongside the body
    so the next expiry can revalidate again.
    """
    # Normalize before validating: the allowlist must see exactly the string
    # that reaches the transport. Stripping first also closes the theoretical
    # "/-" edge where a leading slash could hide a leading dash.
    endpoint = endpoint.lstrip("/") if isinstance(endpoint, str) else endpoint
    _require_safe_endpoint(endpoint)
    key = _cache_key(endpoint, params)
    stale_etag = None
    stale_data = None
    if _CACHE_ENABLED:
        cache_start = time.perf_counter()
        cached = _cache_read(key)
        record_phase("cache", time.perf_counter() - cache_start)
        if cached is not None:
            record_cache_result(True)
            return cached
        record_cache_result(False)
        # TTL-expired entry: keep its ETag and body for conditional
        # revalidation. Entries written before ETag support have no etag.
        entry = _cache_entry(key)
        if entry is not None and entry.get("etag") and "data" in entry:
            stale_etag = entry["etag"]
            stale_data = entry["data"]
    try:
        if endpoint.startswith("search/"):
            # Search pacing: hold the lock through the pace wait AND the
            # entire retry loop, so parallel discover workers and retry
            # bursts can never have two search requests in flight at once.
            # Non-search endpoints never touch this lock and stay fully
            # parallel.
            with _search_lock:
                data = _rest_get(endpoint, params, paced=True, etag=stale_etag)
        else:
            data = _rest_get(endpoint, params, paced=False, etag=stale_etag)
    except _NotModified:
        # 304 Not Modified: the cached body is still current. Refresh its
        # timestamp so the TTL restarts; the caller sees the same parsed
        # JSON as a 200.
        data = stale_data
        response_etag = stale_etag
        if _CACHE_ENABLED:
            _cache_write(key, data, etag=response_etag)
        return data
    if _CACHE_ENABLED:
        # The httpx path returns a dict or list carrying the response ETag;
        # the subprocess path returns plain parsed JSON (etag None).
        _cache_write(key, data, etag=getattr(data, "etag", None))
    return data


_ORIG_GH_API = gh_api
_UNSET_PARAMS = object()


def _call_gh_api(endpoint, params=_UNSET_PARAMS):
    """Invoke gh_api, enforcing budget/stats even when gh_api is monkeypatched."""
    if gh_api is _ORIG_GH_API:
        return gh_api(endpoint) if params is _UNSET_PARAMS else gh_api(endpoint, params)
    _acquire_call_budget()
    record_api_call(endpoint)
    return gh_api(endpoint) if params is _UNSET_PARAMS else gh_api(endpoint, params)


def _rest_get(endpoint, params, paced, etag=None):
    """Dispatch one REST GET to the selected transport.

    The etag is forwarded to the httpx path for conditional revalidation;
    the subprocess path is etag-unaware and keeps its historical behavior
    exactly. The extra kwarg is only passed through when set so mocked
    collaborators with the historical 3-arg signature keep working.
    """
    if transport.use_httpx():
        try:
            if etag is None:
                return _gh_api_run_httpx(endpoint, params, paced)
            return _gh_api_run_httpx(endpoint, params, paced, etag=etag)
        except transport.TransportAuthError:
            # No credential for the httpx path: degraded, not dead.
            pass
    cmd = ["gh", "api", "--method", "GET", endpoint]
    # Pin the method explicitly: stock `gh` switches to POST whenever -f
    # parameters are added, which would turn reads into writes (e.g. POST
    # /repos/{o}/{r}/issues reads as "create an issue"). The GraphQL path
    # builds its own command and intentionally keeps the auto-POST.
    for key_param, value in (params or {}).items():
        cmd.extend(["-f", f"{key_param}={value}"])
    return _gh_api_run(cmd, endpoint, paced=paced)


class _NotModified(Exception):
    """Internal control flow: the httpx transport got 304 Not Modified.

    Raised when a conditional GET (If-None-Match) finds the resource
    unchanged. The caller (gh_api) resolves it against the stale cache
    entry: same parsed JSON as a 200, refreshed TTL, no rate-limit budget
    consumed.
    """


class _EtaggedData(dict):
    """Parsed JSON response carrying the response ETag.

    Lets the httpx transport report the ETag alongside the body without
    changing _gh_api_run_httpx's return contract: a dict subclass compares
    equal to a plain dict, so existing callers and tests see no difference.
    The etag attribute is None when the response carried no ETag (or when
    the data came from the subprocess path, which is etag-unaware).
    """

    etag: str | None = None


class _EtaggedList(list):
    """Parsed JSON array carrying an ETag without changing list behavior."""

    etag: str | None = None


def _gh_api_run_httpx(endpoint, params, paced, etag=None):
    """Run one httpx GET through the retry loop; return parsed JSON.

    The returned dict or list carries the response ETag in its .etag
    attribute, so gh_api can persist it for conditional revalidation.
    The etag kwarg is only forwarded when set so the historical call shape
    is preserved for existing collaborators.
    """
    data, response_etag = _gh_api_run_httpx_impl(endpoint, params, paced, etag)
    if not isinstance(data, (dict, list)):
        # A JSON scalar (null, a number, a string) cannot carry an ETag.
        # Return it as the subprocess path does, so the caller's
        # _require_dict/_require_list fails closed with a TakenError.
        return data
    result = _EtaggedList(data) if isinstance(data, list) else _EtaggedData(data)
    result.etag = response_etag
    return result


def _httpx_single_attempt(endpoint, params, etag):
    """Run one httpx GET attempt; return (status, body, headers).

    Transport errors are mapped onto the taken error types here so the
    retry loop in _gh_api_run_httpx_impl stays readable (S3776).
    """
    custom_api_get = transport.api_get is not getattr(transport, "_ORIG_API_GET", None)
    if custom_api_get:
        _acquire_call_budget()
        record_api_call(endpoint)
    try:
        rest_start = time.perf_counter()
        if etag is None:
            status, body, headers = transport.api_get(endpoint, params, API_TIMEOUT)
        else:
            status, body, headers = transport.api_get(endpoint, params, API_TIMEOUT, etag=etag)
        record_phase("rest", time.perf_counter() - rest_start)
    except transport.TransportAuthError:
        if custom_api_get:
            _refund_call_budget()
            _unrecord_api_call(endpoint)
        raise
    except transport.TransportTimeout:
        raise TakenError(f"`gh api {endpoint}` timed out after {API_TIMEOUT}s") from None
    except transport.TransportRateLimited as exc:
        raise RateLimitError(
            _http_rate_limit_message(endpoint, reset_epoch=exc.reset_epoch)
        ) from None
    except transport.TransportError as exc:
        raise TakenError(f"`gh api {endpoint}` failed: {exc}") from None
    return status, body, headers


def _gh_api_run_httpx_impl(endpoint, params, paced, etag=None):
    """Run one httpx GET through the retry loop; return (data, response_etag).

    Mirrors _gh_api_run's policy: the same endpoint allowlist check at the
    boundary, the same search pacing/lock discipline (the caller holds
    _search_lock for search endpoints), the same retry budget, backoff, and
    error types. Only the attempt mechanism differs (in-process httpx
    instead of a `gh api` subprocess), so Retry-After comes from the
    response header rather than parsed stderr text.

    When etag is given, the request is conditional (If-None-Match). A 304
    raises _NotModified; GitHub does not charge 304s against the
    rate-limit budget, so the attempt is not counted as a consuming call.
    response_etag is the response's ETag header value, or None when the
    response carried none.
    """
    # Defense in depth, same as _gh_api_run: re-validate at the boundary.
    _require_safe_endpoint(endpoint)
    attempt = 0
    while True:
        if paced:
            _wait_search_pace()
        status, body, headers = _httpx_single_attempt(endpoint, params, etag)
        if status == 304:
            # Conditional revalidation hit: the cached body is still
            # current. Undo the call count for this attempt: a 304 is a
            # real HTTP request but consumes no rate-limit budget.
            _refund_call_budget()
            _unrecord_api_call(endpoint)
            raise _NotModified(endpoint)
        if status == 200:
            break
        attempt = _http_maybe_retry(endpoint, status, body, headers, attempt)
    record_bytes(len(body.encode("utf-8")))
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, RecursionError):
        raise TakenError(f"`gh api {endpoint}` did not return JSON") from None
    return data, headers.get("etag")


def _is_http_rate_limited(status, body, headers):
    """Detect rate-limit signals in an httpx response (HTTP 429 / 403)."""
    if status == 429:
        return True
    if status != 403:
        return False
    if headers.get("x-ratelimit-remaining") == "0":
        return True
    lowered = (body or "").lower()
    return "rate limit" in lowered or "too many requests" in lowered


def _http_backoff(headers, attempt):
    """Sleep with jittered exponential backoff before the next httpx retry.

    Mirrors _gh_api_backoff: the Retry-After response header is honored
    when present (capped so a huge value cannot hang the CLI); otherwise
    exponential backoff with jitter keeps parallel discover workers from
    retrying in lockstep.
    """
    delay = None
    raw = (headers or {}).get("retry-after")
    if raw is not None:
        try:
            delay = max(0.0, min(float(raw), MAX_RETRY_AFTER_DELAY))
        except (TypeError, ValueError):
            delay = None
    if delay is None:
        delay = RETRY_BASE_DELAY * (2 ** (attempt - 1)) + random.uniform(0, 0.5)
    record_retry(delay)
    time.sleep(delay)


def _http_rate_limit_message(endpoint, reset_epoch=None, secondary=False):
    """Rate-limit message for the httpx path, mirroring _rate_limit_message."""
    if secondary:
        return (
            f"GitHub API secondary rate limit hit for `gh api {endpoint}`. "
            "GitHub asks clients to wait a few minutes before retrying; this "
            "limit is not shown by `gh api rate_limit`. "
            "No verdict was recorded."
        )
    when = " Check `gh api rate_limit` for the reset time."
    reset_at = display_epoch(reset_epoch) if reset_epoch else None
    if reset_at:
        when = f" Rate limit resets {reset_at}."
    return (
        f"GitHub API rate limit exceeded for `gh api {endpoint}`.{when} "
        "No verdict was recorded: wait for the reset instead of retrying."
    )


def _http_maybe_retry(endpoint, status, body, headers, attempt):
    """Handle a failed httpx attempt: sleep, then return the next attempt count.

    Mirrors _gh_api_maybe_retry's policy for the in-process transport:
    rate limits back off honoring the Retry-After header, 404 is terminal,
    transient 5xx retry with backoff, anything else is terminal.
    """
    if _is_http_rate_limited(status, body, headers):
        attempt += 1
        secondary = "secondary rate limit" in (body or "").lower()
        if attempt >= RETRY_ATTEMPTS:
            raise RateLimitError(_http_rate_limit_message(endpoint, secondary=secondary))
        # Throttled: back off with jitter so parallel discover workers
        # don't retry in lockstep.
        _http_backoff(headers, attempt)
        return attempt
    if status == 404:
        raise NotFoundError(f"not found: {endpoint}")
    attempt += 1
    if status not in (500, 502, 503, 504) or attempt >= RETRY_ATTEMPTS:
        raise TakenError(f"`gh api {endpoint}` failed: HTTP {status}")
    # Transient 5xx: back off with jitter so parallel discover workers
    # don't retry in lockstep.
    _http_backoff(headers, attempt)
    return attempt


def _paged_list(endpoint, params=None):
    """GET every page of a list endpoint, up to the page cap.

    Returns (items, truncated). truncated is True when the loop fetched a
    full final page at the page cap, meaning more items may exist that were
    never scanned. Stops early on a short page. Each page goes through
    _require_list, so a bad page errors out instead of silently truncating
    the scan.

    The cap is MAX_SCAN_PAGES, raised by the authenticated budget tier
    (taken/budget.py) and never lowered by it, so embedder overrides
    such as the docs console's MAX_SCAN_PAGES = 1 keep working.
    """
    max_pages = budget.effective_cap(MAX_SCAN_PAGES, "scan_pages")
    items = []
    truncated = False
    for page in range(1, max_pages + 1):
        batch = _require_list(
            _call_gh_api(endpoint, {**(params or {}), "per_page": "100", "page": str(page)}),
            endpoint,
        )
        items.extend(batch)
        if len(batch) < 100:
            break
        if page == max_pages:
            # Full page at the cap: the API may hold more items we did not fetch.
            truncated = True
    return items, truncated


# Raw fields check_issue() reads from an issue payload. A search/issues
# result item carries every one of them, so the discover path can skip the
# redundant per-issue GET when they are all present (issue #153).
_ISSUE_PAYLOAD_FIELDS = (
    "state",
    "title",
    "labels",
    "assignees",
    "comments",
    "user",
    "html_url",
    "created_at",
)


def _milestone_state(milestone):
    """The milestone state as "open" or "closed", or None when it is missing.

    REST sends lowercase, GraphQL sends OPEN/CLOSED.
    """
    state = milestone.get("state")
    return state.lower() if isinstance(state, str) and state else None


def _milestone_facts(milestone):
    """Reduce a REST milestone object to its title, due date and state.

    Returns None when the issue has no milestone (the API sends null) or
    the value is not a milestone object.
    """
    if not isinstance(milestone, dict) or not milestone.get("title"):
        return None
    return {
        "title": milestone["title"],
        "due_on": milestone.get("due_on"),
        "state": _milestone_state(milestone),
    }


def _issue_facts(number, data):
    """Build the normalized issue dict from a REST issue or search payload."""
    assignees = data.get("assignees") or []
    user = data.get("user") or {}
    return {
        "number": number,
        "state": data.get("state"),
        "title": data.get("title"),
        "labels": [label["name"] for label in (data.get("labels") or [])],
        "assignees": [assignee["login"] for assignee in assignees],
        "assignee_ids": [uid for uid in (_user_id(a) for a in assignees) if uid is not None],
        "comment_count": data.get("comments", 0),
        "author": user.get("login"),
        "author_id": _user_id(user),
        "url": data.get("html_url"),
        "created_at": data.get("created_at"),
        "milestone": _milestone_facts(data.get("milestone")),
    }


def _issue_facts_from_payload(payload, number):
    """Build check_issue()'s facts dict from a search/issues item.

    Returns None when the payload is missing anything check_issue() would
    extract, so the caller falls back to the plain GET instead of
    verdicting on incomplete evidence.
    """
    if not isinstance(payload, dict):
        return None
    try:
        if any(payload.get(field) is None for field in _ISSUE_PAYLOAD_FIELDS):
            return None
        return _issue_facts(number, payload)
    except (KeyError, TypeError, AttributeError):
        # Malformed payload: not evidence of anything. The caller falls
        # back to the plain GET.
        return None


def check_issue(owner, repo, number, payload=None):
    """Fetch the basic facts about an issue.

    When `payload` is a pre-fetched search/issues item carrying every field
    above, the redundant GET is skipped. An incomplete payload falls back
    to the GET, so the plain path behaves exactly as before.
    """
    if isinstance(payload, dict) and "pull_request" in payload:
        raise TakenError(f"{owner}/{repo}#{number} is a pull request, not an issue")
    if payload is not None:
        facts = _issue_facts_from_payload(payload, number)
        if facts is not None:
            return facts
    endpoint = f"repos/{owner}/{repo}/issues/{number}"
    data = _require_dict(_call_gh_api(endpoint), endpoint)
    if "pull_request" in data:
        raise TakenError(f"{owner}/{repo}#{number} is a pull request, not an issue")
    return _issue_facts(number, data)


def _timeline_event_pr(event, seen):
    """Parse one timeline event into (pr_owner, pr_repo, pr_number), or None.

    Returns None for events that are not linked-PR cross-references, for
    unparseable PR URLs, and for PRs already seen; new keys are added to
    `seen` as they are accepted.
    """
    if event.get("event") not in ("cross-referenced", "connected"):
        return None
    src = (event.get("source") or {}).get("issue") or {}
    match = PR_URL_RE.match(src.get("html_url") or "")
    if not match:
        return None
    pr_owner, pr_repo, pr_number = match.groups()
    key = (pr_owner, pr_repo, pr_number)
    if key in seen:
        return None
    seen.add(key)
    return pr_owner, pr_repo, pr_number


def _timeline_pr_info(pr_owner, pr_repo, pr_number):
    """Fetch a linked PR and build its info dict."""
    endpoint = f"repos/{pr_owner}/{pr_repo}/pulls/{pr_number}"
    pr = _require_dict(_call_gh_api(endpoint), endpoint)
    updated_at = pr.get("updated_at")
    user = pr.get("user") or {}
    pr_info = {
        "number": int(pr_number),
        "title": pr.get("title"),
        "state": pr.get("state"),
        "merged": bool(pr.get("merged_at")),
        "author": user.get("login"),
        "author_id": _user_id(user),
        "url": pr.get("html_url"),
        "updated_at": updated_at,
        "idle_days": days_since(updated_at),
    }
    pr_info["age_label"] = pr_age_label(pr_info)
    return pr_info


def _is_taken_decisive(pr_info, pr_idle_days):
    """True when this linked PR alone decides TAKEN in decide().

    Mirrors decide()'s TAKEN branch exactly, including the fail-closed
    treatment of unknown idle time.
    """
    idle = pr_info["idle_days"]
    return pr_info["state"] == "open" and not (idle is not None and idle > pr_idle_days)


def _parse_timeline_prs(batch, seen):
    """Parse timeline events into [(pr_owner, pr_repo, pr_number)], in order."""
    parsed_prs = []
    for event in batch:
        parsed = _timeline_event_pr(event, seen)
        if parsed is not None:
            parsed_prs.append(parsed)
    return parsed_prs


def _iter_timeline_pr_infos(parsed_prs):
    """Yield one PR info dict per parsed (owner, repo, number), in order.

    Linked PRs are independent fetches, so callers with more than one
    batch worker fetch the page's PRs concurrently (issue #216); the
    anonymous tier keeps the exact sequential behavior. Futures are
    submitted up front and consumed in submission order, so linked-PR
    ordering, the decisive-PR early exit, and first-error semantics are
    identical either way.
    """
    workers = min(len(parsed_prs), budget.current().batch_workers)
    if workers > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [submit_with_context(pool, _timeline_pr_info, *p) for p in parsed_prs]
            for future in futures:
                yield future.result()
    else:
        for parsed in parsed_prs:
            yield _timeline_pr_info(*parsed)


def check_timeline(owner, repo, number, pr_idle_days=None):
    """Find PRs linked to the issue via timeline cross-reference events.

    These events never appear in the issue comments, which is the main
    reason this tool exists.

    Stops early (issues #166, #217) as soon as a TAKEN-decisive linked PR
    is found: an open PR whose idle time does not exceed pr_idle_days
    decides TAKEN on its own in decide(), so fetching further timeline
    pages or PR details cannot change the verdict. The stop predicate
    mirrors decide()'s TAKEN branch exactly, including the fail-closed
    treatment of unknown idle time.

    Returns (linked, truncated): truncated is True when the scan stopped
    early at the page cap with a full final page OR stopped early on a
    decisive PR, so a linked PR beyond the scan may have been missed.
    run_checks reports the truncation and decide() still lets TAKEN win
    over the CAUTION the truncation adds.
    """
    if pr_idle_days is None:
        pr_idle_days = DEFAULT_PR_IDLE_DAYS
    endpoint = f"repos/{owner}/{repo}/issues/{number}/timeline"
    max_pages = budget.effective_cap(MAX_SCAN_PAGES, "scan_pages")
    linked = []
    seen = set()
    truncated = False
    for page in range(1, max_pages + 1):
        batch = _require_list(
            _call_gh_api(endpoint, {"per_page": "100", "page": str(page)}),
            endpoint,
        )
        parsed_prs = _parse_timeline_prs(batch, seen)
        for pr_info in _iter_timeline_pr_infos(parsed_prs):
            linked.append(pr_info)
            if _is_taken_decisive(pr_info, pr_idle_days):
                # TAKEN-decisive: decide() reports TAKEN on this PR alone.
                # Note: truncated=True here is over-conservative when the
                # decisive PR is the last item of a short final page (the
                # scan was actually complete), but harmless: TAKEN outranks
                # the CAUTION that truncation adds in decide().
                return linked, True
        if len(batch) < 100:
            break
        if page == max_pages:
            # Full page at the cap: the API may hold more items we did not fetch.
            truncated = True
    return linked, truncated


def _latest_activity_by_author(comments):
    """Map each comment author's numeric user ID to (timestamp, display name).

    Scans ALL comments: the silence clock resets on any claimant activity,
    not just claimant-language comments. Comments without a numeric user ID
    are unresolvable and never grouped by login.
    """
    latest_activity = {}
    for comment in comments:
        user = comment.get("user") or {}
        uid = _user_id(user)
        if uid is None:
            continue
        author = user.get("login", "") or ""
        ts = _parse_ts(comment.get("created_at"))
        if ts is None:
            continue
        if uid not in latest_activity or ts > latest_activity[uid][0]:
            latest_activity[uid] = (ts, author)
    return latest_activity


def _claimant_hit(comment, me_id, now, latest_activity):
    """Build the hit dict for one comment, or None when it is not a hit."""
    user = comment.get("user") or {}
    author = user.get("login", "")
    if isinstance(author, str) and author.endswith(_BOT_SUFFIX):
        return None
    author_id = _user_id(user)
    if me_id is not None and author_id == me_id:
        return None
    body = comment.get("body") or ""
    lowered = body.lower()
    matched = next((p for p in CLAIMANT_PATTERNS if p in lowered), None)
    if matched is None:
        return None
    snippet = " ".join(body.split())
    created_at = comment.get("created_at") or ""
    age_days = days_since(created_at, now)
    latest = latest_activity.get(author_id) if author_id is not None else None
    if latest is None:
        since_activity = None
    else:
        since_activity = max(0, (now - latest[0]).days)
    return {
        "author": author,
        "author_id": author_id,
        "date": created_at[:10],
        "pattern": matched,
        "snippet": snippet[:160],
        "url": comment.get("html_url"),
        "age_days": age_days,
        "days_since_claimant_activity": since_activity,
        "age_label": f"expressed interest {age_phrase(age_days)}",
    }


def find_claimant_hits(comments, me=None, now=None):
    """Scan comment bodies for claimant language, skipping bots and the given user ID.

    Each hit carries its age in days plus the days since the claimant's
    latest comment of any kind on the issue, so the silence-window rule in
    decide() can tell a live claim from a stale one. `now` is an override
    for the reference time (tests); None means the current time.
    """
    if not isinstance(comments, list):
        raise TakenError("comment scan got an unexpected response")
    now = now or datetime.now(timezone.utc)
    # Latest activity per author across ALL comments: the silence clock
    # resets on any claimant activity, not just claimant-language comments.
    latest_activity = _latest_activity_by_author(comments)
    hits = []
    me_id = _parse_me_id(me)
    for comment in comments:
        hit = _claimant_hit(comment, me_id, now, latest_activity)
        if hit is not None:
            hits.append(hit)
    return hits


def fetch_comments(owner, repo, number):
    """Fetch raw issue comments (cached like everything else).

    Returns (comments, truncated): truncated is True when the comment scan
    hit the page cap with a full final page, so comments beyond the cap
    were never scanned.
    """
    endpoint = f"repos/{owner}/{repo}/issues/{number}/comments"
    return _paged_list(endpoint)


def check_claimants(owner, repo, number, me=None):
    """Fetch issue comments and scan them for claimant language.

    Returns (hits, comments, truncated): truncated is True when the comment
    scan hit the page cap, so a claimant comment beyond the cap may have
    been missed. Callers that only need hits ignore the middle element.
    """
    comments, truncated = fetch_comments(owner, repo, number)
    me_id = resolve_me_id(me) if (me is not None and comments) else None
    hits = find_claimant_hits(comments, me=me_id)
    return hits, comments, truncated


class RepoMemo:
    """Per-run memo for repo-level fetches (ai_policy, repo_health).

    discover() creates one per run; candidates from the same repo share a
    single fetch even with --no-cache or a cold cache. Thread-safe: only
    fetches for the SAME key serialize (via a per-key in-flight event),
    so different repos still fetch in parallel and the memo never narrows
    the run's concurrency. Findings are identical to the unmemoized path
    because the underlying data cannot change within a run.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._data = {}
        self._inflight = {}

    def get(self, key, fn):
        """Return the memoized value for key, computing it once via fn()."""
        while True:
            with self._lock:
                if key in self._data:
                    return self._data[key]
                ev = self._inflight.get(key)
                if ev is None:
                    ev = threading.Event()
                    self._inflight[key] = ev
                    owner = True
                else:
                    owner = False
            if not owner:
                # Another thread is fetching this key; wait, then re-check.
                # A failed fetch clears the in-flight marker, so a waiter
                # whose fetch failed retries as the owner.
                ev.wait()
                continue
            try:
                val = fn()
            except Exception:
                with self._lock:
                    del self._inflight[key]
                    ev.set()
                raise
            with self._lock:
                self._data[key] = val
                del self._inflight[key]
                ev.set()
            return val


def _first_line_with(text, phrase):
    for line in text.splitlines():
        if phrase in line.lower():
            return line.strip()[:160]
    return ""


def classify_policy(text):
    """Classify a CONTRIBUTING-style document: ban, disclosure-required, or none-found."""
    for phrase in BAN_PHRASES:
        snippet = _first_line_with(text, phrase)
        if snippet:
            return "ban", snippet
    for phrase in DISCLOSURE_PHRASES:
        snippet = _first_line_with(text, phrase)
        if snippet:
            return "disclosure-required", snippet
    for line in text.splitlines():
        if "disclose" in line.lower() and AI_CONTEXT_RE.search(line):
            return "disclosure-required", line.strip()[:160]
    return "none-found", ""


def check_ai_policy(owner, repo):
    """Look for an AI contribution policy in CONTRIBUTING files."""
    last_source = None
    for path in CONTRIBUTING_PATHS:
        endpoint = f"repos/{owner}/{repo}/contents/{path}"
        try:
            data = _call_gh_api(endpoint)
        except NotFoundError:
            continue
        # A path that exists but is unreadable is a real failure, not "no policy".
        _require_dict(data, endpoint)
        try:
            raw = base64.b64decode(data.get("content") or "")
        except Exception as exc:
            raise TakenError(f"could not decode {path}: {exc}") from exc
        text = raw.decode("utf-8", errors="replace")
        verdict, snippet = classify_policy(text)
        if verdict != "none-found":
            return {"verdict": verdict, "snippet": snippet, "source": path}
        last_source = path
    return {"verdict": "none-found", "snippet": "", "source": last_source}


class IssueListing(list):
    """Issue rows plus the extent of the listing actually examined."""

    def __init__(self, items=(), *, considered=0, truncated=False):
        super().__init__(items)
        self.considered = considered
        self.truncated = truncated


def result_metadata(results):
    """Describe this result set without claiming a count of unseen candidates."""
    metadata = {
        "truncated": getattr(results, "truncated", False),
        "considered": getattr(results, "considered", getattr(results, "total", len(results))),
        "returned": len(results),
    }
    if hasattr(results, "verified"):
        metadata["verified"] = results.verified
    return metadata


def list_open_issues(owner, repo, limit=20, label=None):
    """List open issues (not PRs) for a repo, most recently updated first.

    Returns the raw issue items (dicts), so callers can pass them as
    `payload=` into run_checks() and skip the per-issue refetch of data
    the listing already returned (issue #211). Items lacking any field
    check_issue() needs are still safe to pass: the payload is rejected
    and the plain GET runs instead.
    """
    endpoint = f"repos/{owner}/{repo}/issues"
    params = {"state": "open", "per_page": "100", "sort": "updated", "direction": "desc"}
    if label:
        params["labels"] = label
    found = []
    considered = 0
    truncated = limit <= 0
    page = 1
    while len(found) < limit:
        params["page"] = str(page)
        items = _require_list(_call_gh_api(endpoint, params), endpoint)
        if not items:
            break
        issues = [item for item in items if "pull_request" not in item]
        considered += len(issues)
        remaining = limit - len(found)
        found.extend(issues[:remaining])
        # A full page cannot establish that the listing is exhausted. Do not
        # spend another request merely to disprove a possible truncation.
        truncated = len(issues) > remaining or (len(found) >= limit and len(items) == 100)
        if len(items) < 100:
            break
        page += 1
    return IssueListing(found, considered=considered, truncated=truncated)


def _commit_author_key(commit):
    """Normalized author key for one commit dict, or None when unusable.

    Bots are excluded. Keys linked GitHub users on numeric user ID; falls
    back to the commit email when the commit has no linked GitHub user.
    Linked user dicts holding a login without a numeric ID are treated as
    unresolvable rather than keyed by login.
    """
    author = commit.get("author")
    if isinstance(author, dict):
        login = author.get("login") or ""
        if login.endswith(_BOT_SUFFIX):
            return None
        uid = _user_id(author)
        if uid is not None:
            return ("id", uid)
        if login:
            return None
    email = ((commit.get("commit") or {}).get("author") or {}).get("email") or ""
    if email:
        return ("email", email.lower())
    return None


def count_recent_contributors(owner, repo, days=CONTRIBUTORS_WINDOW_DAYS):
    """Count distinct people who landed commits in the last `days` days.

    Bots are excluded. Only the most recent 300 commits are scanned, so for
    very active repos this is a lower bound, not an exact census. Contributor
    breadth is a healthier signal than star count: stars accumulate forever,
    while contributors show who is actually landing changes right now.
    """
    endpoint = f"repos/{owner}/{repo}/commits"
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    authors = set()
    commits_pages = budget.effective_cap(_REPO_COMMITS_PAGES, "repo_commits_pages")
    for page in range(1, commits_pages + 1):
        commits = _require_list(
            _call_gh_api(endpoint, {"since": since, "per_page": "100", "page": str(page)}),
            endpoint,
        )
        if not commits:
            break
        for commit in commits:
            key = _commit_author_key(commit)
            if key is not None:
                authors.add(key)
        if len(commits) < 100:
            break
    return len(authors)


def _repo_push_info(owner, repo, window_days=HEALTH_WINDOW_DAYS):
    """Fetch the repo record; return (pushed_at, pushed_recently)."""
    endpoint = f"repos/{owner}/{repo}"
    data = _require_dict(_call_gh_api(endpoint), endpoint)
    pushed_at = data.get("pushed_at") or ""
    pushed_recently = False
    if pushed_at:
        pushed_dt = _parse_ts(pushed_at)
        if pushed_dt is not None:
            pushed_recently = datetime.now(timezone.utc) - pushed_dt <= timedelta(days=window_days)
    return pushed_at, pushed_recently


def _page_stale(prs, cutoff):
    """True when a full page's oldest `updated_at` falls below the cutoff.

    Pages arrive `sort=updated desc`, so the oldest entry is last. A
    missing or malformed `updated_at` fails closed (False) so paging
    continues exactly as before.
    """
    oldest_updated = _parse_ts(prs[-1].get("updated_at"))
    return oldest_updated is not None and oldest_updated < cutoff


def _count_page_merges(prs, cutoff):
    """Count PRs in one pulls page merged since `cutoff`."""
    count = 0
    for pr in prs:
        merged_at = pr.get("merged_at")
        if not merged_at:
            continue
        merged_dt = _parse_ts(merged_at)
        if merged_dt is not None and merged_dt >= cutoff:
            count += 1
    return count


def _repo_recent_merges(owner, repo, cutoff, pulls_pages):
    """Count PRs merged since `cutoff`.

    Pages stay sequential with the early break on a short page, so the
    parallel health check issues exactly the calls the sequential one did.
    A second early break fires when a full page's oldest `updated_at`
    falls below the cutoff: pages are `sort=updated desc`, and every
    merged PR satisfies `updated_at >= merged_at`, so no later page can
    hold an in-window merge and the call is provably redundant
    (issue #218).
    """
    recent_merges = 0
    for page in range(1, pulls_pages + 1):
        pulls_endpoint = f"repos/{owner}/{repo}/pulls"
        prs = _require_list(
            _call_gh_api(
                pulls_endpoint,
                {
                    "state": "closed",
                    "per_page": "50",
                    "page": str(page),
                    "sort": "updated",
                    "direction": "desc",
                },
            ),
            pulls_endpoint,
        )
        if not prs:
            break
        recent_merges += _count_page_merges(prs, cutoff)
        if len(prs) < 50:
            break
        if _page_stale(prs, cutoff):
            break
    return recent_merges


def check_repo_health(owner, repo, window_days=HEALTH_WINDOW_DAYS):
    """Check recent pushes, merged PRs, and contributor breadth as activity signals.

    The repo record, the pulls scan, and the commits scan are independent
    fetches, so authenticated callers run them concurrently (issue #213);
    the anonymous tier keeps the exact sequential behavior. The assembled
    findings dict is identical either way.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
    pulls_pages = budget.effective_cap(_REPO_PULLS_PAGES, "repo_pulls_pages")
    workers = min(3, budget.current().batch_workers)
    if workers > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            push_future = submit_with_context(pool, _repo_push_info, owner, repo, window_days)
            merges_future = submit_with_context(
                pool, _repo_recent_merges, owner, repo, cutoff, pulls_pages
            )
            contributors_future = submit_with_context(pool, count_recent_contributors, owner, repo)
            pushed_at, pushed_recently = push_future.result()
            recent_merges = merges_future.result()
            contributors = contributors_future.result()
    else:
        pushed_at, pushed_recently = _repo_push_info(owner, repo, window_days)
        recent_merges = _repo_recent_merges(owner, repo, cutoff, pulls_pages)
        contributors = count_recent_contributors(owner, repo)
    return {
        "pushed_at": pushed_at[:10],
        "pushed_recently": pushed_recently,
        "recent_merges": recent_merges,
        "contributors": contributors,
        "contributors_window_days": CONTRIBUTORS_WINDOW_DAYS,
    }


def _base_findings(owner, repo, number, issue, thresholds=None):
    """Build the normalized findings dict with neutral placeholders for unrun stages."""
    return {
        "target": f"{owner}/{repo}#{number}",
        "issue": issue,
        "linked_prs": [],
        "claimants": [],
        # Stale-claim decay settings (issue #83). decide() reads them here
        # so the early-stop checks below weaken signals exactly like the
        # final verdict does.
        "thresholds": thresholds or default_thresholds(),
        # Neutral placeholders for stages not yet fetched: decide() reads
        # "not-checked" / a skipped-healthy repo as no signal either way.
        # recent_merges is 0 (not 1) so welcoming_signals() stays silent;
        # pushed_recently=True keeps decide() neutral on its own.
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
            "contributors_window_days": CONTRIBUTORS_WINDOW_DAYS,
            "skipped": True,
        },
        # Which evidence scans stopped early at the page cap. decide() uses
        # this to avoid a silent GO on incomplete evidence. The REST issue
        # payload carries every label, so "labels" is always False here;
        # the key exists for shape parity with the GraphQL findings.
        "scan_truncated": {
            "timeline": False,
            "comments": False,
            "labels": False,
        },
        # Stages never fetched because decide() already reported TAKEN.
        # format_human() renders these as "not checked" so a skipped stage
        # is never presented as an observed fact.
        "stages_skipped": ["timeline", "claimants", "ai_policy", "repo_health"],
    }


def _get_repo_ai_policy(owner, repo, repo_memo=None):
    if repo_memo is None:
        return check_ai_policy(owner, repo)
    return repo_memo.get(("ai_policy", owner, repo), lambda: check_ai_policy(owner, repo))


def _get_repo_health(owner, repo, repo_memo=None):
    if repo_memo is None:
        return check_repo_health(owner, repo)
    return repo_memo.get(("repo_health", owner, repo), lambda: check_repo_health(owner, repo))


def _early_stop_hit(findings, stop_on_caution):
    verdict = decide(findings)[0]
    return verdict != GO if stop_on_caution else verdict == TAKEN


def _run_issue_and_timeline(
    owner, repo, number, payload=None, thresholds=None, stop_on_caution=False
):
    """Run issue + timeline stages, stopping early when decisive."""
    issue = check_issue(owner, repo, number, payload=payload)
    findings = _base_findings(owner, repo, number, issue, thresholds)
    if _early_stop_hit(findings, stop_on_caution):
        return findings, True
    linked_prs, timeline_truncated = check_timeline(
        owner,
        repo,
        number,
        pr_idle_days=findings["thresholds"].get("pr_idle_days", DEFAULT_PR_IDLE_DAYS),
    )
    findings["linked_prs"] = linked_prs
    findings["scan_truncated"]["timeline"] = timeline_truncated
    findings["stages_skipped"] = ["claimants", "ai_policy", "repo_health"]
    if _early_stop_hit(findings, stop_on_caution):
        return findings, True
    return findings, False


def run_phase1_checks(owner, repo, number, me=None, payload=None, thresholds=None):
    """Phase 1 for discover: issue, timeline, and claimant checks only.

    Stops early as soon as the issue is not GO (TAKEN or CAUTION), leaving
    the expensive repo-level checks (ai_policy, repo_health) unfetched
    until phase 2 runs on survivors.
    """
    findings, stopped = _run_issue_and_timeline(
        owner,
        repo,
        number,
        payload=payload,
        thresholds=thresholds,
        stop_on_caution=True,
    )
    if stopped:
        return findings, None, False
    claimants, claim_comments, comments_truncated = check_claimants(owner, repo, number, me=me)
    findings["claimants"] = claimants
    findings["scan_truncated"]["comments"] = comments_truncated
    findings["stages_skipped"] = ["ai_policy", "repo_health"]
    return findings, claim_comments, comments_truncated


def complete_repo_stages(findings, owner, repo, repo_memo=None):
    """Phase 2 for discover: fetch ai_policy and repo_health for phase-1 survivors."""
    workers = min(2, budget.current().batch_workers)
    if workers > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            policy_future = submit_with_context(pool, _get_repo_ai_policy, owner, repo, repo_memo)
            health_future = submit_with_context(pool, _get_repo_health, owner, repo, repo_memo)
            ai_policy = policy_future.result()
            repo_health = health_future.result()
    else:
        ai_policy = _get_repo_ai_policy(owner, repo, repo_memo)
        repo_health = _get_repo_health(owner, repo, repo_memo)
    findings["ai_policy"] = ai_policy
    findings["repo_health"] = repo_health
    findings["stages_skipped"] = []
    return findings


def run_checks(
    owner,
    repo,
    number,
    me=None,
    payload=None,
    thresholds=None,
    include_comments=False,
    repo_memo=None,
):
    """Run the full read-only check suite on one issue; return findings.

    `payload` is an optional pre-fetched search/issues item: when it
    carries every field check_issue() needs, the per-issue GET is skipped
    (issue #153). The plain path passes nothing and behaves exactly as
    before.

    `thresholds` carries the stale-claim decay settings (issue #83);
    None means the defaults from default_thresholds(). decide() reads
    them from the findings, so the early-stop checks below apply the
    same weakening rules as the final verdict.

    `include_comments`: when True, return (findings, comments, truncated)
    where comments are the raw issue comments fetched by the claimant
    scan (None when the scan never ran because decide() stopped early).
    Lets callers score maintainer engagement without re-fetching.

    `repo_memo`: an optional checks.RepoMemo. Repo-level stages
    (ai_policy, repo_health) are fetched once per repo per run instead of
    once per candidate, which matters on a cold cache or --no-cache where
    the response cache cannot absorb the duplicates.

    Fetches run cheapest-decisive-first and stop early as soon as decide()
    reports TAKEN: the issue call alone settles closed and assigned issues,
    and the timeline settles issues with an open linked PR, so the expensive
    comment, policy, and health scans only run while the verdict is still
    open. Stages after the stop point keep neutral placeholders so the
    findings shape never changes, and "stages_skipped" names them so
    format_human() reports skipped stages as not checked, never as
    observed facts.

    The early stop is sound because decide() itself is the stop condition,
    evaluated after each stage: the stages after the last check (claimants,
    policy, health) can only append CAUTION reasons, never overturn a
    TAKEN. Every TAKEN-capable signal (issue state/assignees, then linked
    PRs) is fully fetched before its decide() check runs (issue #125).
    """
    findings, stopped = _run_issue_and_timeline(
        owner,
        repo,
        number,
        payload=payload,
        thresholds=thresholds,
        stop_on_caution=False,
    )
    if stopped:
        return _finish(findings, include_comments)

    # The tail stages are provably independent: no decide() runs between
    # them, so they can only append CAUTION reasons, never overturn a
    # verdict. Authenticated callers run them concurrently (issue #213);
    # the anonymous tier keeps the exact sequential behavior. Futures are
    # consumed in submission order, so the first error surfaces exactly
    # as it did sequentially.
    #
    # Repo-level stages go through the per-run memo when one is supplied:
    # one fetch per repo instead of one per candidate.
    claim_comments = None
    workers = min(3, budget.current().batch_workers)
    if workers > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            claimants_future = submit_with_context(
                pool, check_claimants, owner, repo, number, me=me
            )
            policy_future = submit_with_context(pool, _get_repo_ai_policy, owner, repo, repo_memo)
            health_future = submit_with_context(pool, _get_repo_health, owner, repo, repo_memo)
            claimants, claim_comments, comments_truncated = claimants_future.result()
            ai_policy = policy_future.result()
            repo_health = health_future.result()
    else:
        claimants, claim_comments, comments_truncated = check_claimants(owner, repo, number, me=me)
        ai_policy = _get_repo_ai_policy(owner, repo, repo_memo)
        repo_health = _get_repo_health(owner, repo, repo_memo)
    findings["claimants"] = claimants
    findings["scan_truncated"]["comments"] = comments_truncated
    findings["ai_policy"] = ai_policy
    findings["repo_health"] = repo_health
    findings["stages_skipped"] = []
    return _finish(findings, include_comments, claim_comments, comments_truncated)


def _finish(findings, include_comments, comments=None, truncated=False):
    """Shape run_checks()' return for the include_comments flag."""
    if include_comments:
        return findings, comments, truncated
    return findings
