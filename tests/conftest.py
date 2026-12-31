"""Root pytest configuration and global state isolation fixtures."""

import time

import pytest

from taken import budget, checks


@pytest.fixture(autouse=True)
def _isolate_global_state(monkeypatch):
    """Isolate mutable global state across test runs.

    Resets budget tier, memoized identity, in-memory cache, API stats,
    and the --utc display switch
    to their known default baselines both before and after every test,
    ensuring test order and ambient environment credentials cannot leak
    between tests. Note: this resets state to default baselines rather
    than restoring prior ambient state. The token variables are unset
    because a token selects the httpx transport (issue #80).
    """
    for var in ("GH_TOKEN", "GITHUB_TOKEN", "TAKEN_TRANSPORT"):
        monkeypatch.delenv(var, raising=False)
    budget.reset()
    checks._IDENTITY = None
    checks._IDENTITY_LOGIN = None
    checks._IDENTITY_FETCHED = False
    checks._IDENTITY_FETCHED_AT = None
    checks._MEM_CACHE.clear()
    checks.reset_api_stats()
    checks._DISPLAY_UTC = False
    yield
    budget.reset()
    checks._IDENTITY = None
    checks._IDENTITY_LOGIN = None
    checks._IDENTITY_FETCHED = False
    checks._IDENTITY_FETCHED_AT = None
    checks._MEM_CACHE.clear()
    checks.reset_api_stats()
    checks._DISPLAY_UTC = False


@pytest.fixture
def local_tz_minus_6(monkeypatch):
    """Run the test with the process local timezone fixed at UTC-06:00.

    Uses a POSIX TZ string, so no timezone database is needed; skipped where
    time.tzset() does not exist (Windows).
    """
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset() is POSIX only")
    monkeypatch.setenv("TZ", "XST6")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()
