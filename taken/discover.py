"""Candidate discovery for taken.

Piggybacks on GitHub's issue search API, the same source the web aggregators
use, for raw candidates. What the aggregators don't do (and we do): run
taken's full verification on every candidate and rank by maintainer
responsiveness, the signal that best predicts whether volunteering will go
anywhere. No aggregator filters on that.
"""

import concurrent.futures
import dataclasses
import random
import re
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import budget, checks, graphql
from .verdict import GO, decide

SEARCH_LABELS = ["good first issue", "good-first-issue", "beginner friendly", "help wanted"]
SEARCH_PER_PAGE = 50
# GitHub's search API returns at most 100 rows per page and 1000 results total.
SEARCH_MAX_PER_PAGE = 100
SEARCH_MAX_RESULTS = 1000
# --topic (issue #169): issue search does not filter on repo topics, so the
# repos carrying the topic come first from search/repositories, then their
# issues from search/issues through repo: qualifiers. The repo set stays
# small so the extra searches stay bounded: one repo search plus at most
# TOPIC_REPO_LIMIT / TOPIC_REPOS_PER_SEARCH issue searches, each paced by
# checks.gh_api like every other search call.
TOPIC_REPO_LIMIT = 20
TOPIC_REPOS_PER_SEARCH = 10
# Repo search counts open issues under these two labels, so when the label
# is one of them the repo set skips repos that have none. The default label
# set uses the good first issue counter: one repo search, and every repo kept
# has at least one beginner issue open.
TOPIC_LABEL_COUNTS = {"good first issue": "good-first-issues", "help wanted": "help-wanted-issues"}
TOPIC_DEFAULT_COUNTER = "good-first-issues"
# Repo sort order. With a counter, repos with the most open help wanted
# issues come first: in live runs on the python, game and cli topics it
# found the most candidates of updated, stars and help-wanted-issues in 8 of
# 9 cases. Without one (any other label), stars: sorting by updated fills
# the capped set with fresh repos that have no matching issues at all.
TOPIC_SORT_WITH_COUNTER = "help-wanted-issues"
TOPIC_SORT_WITHOUT_COUNTER = "stars"
# GitHub topics: lowercase letters, digits and hyphens, at most 50 chars.
_TOPIC_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,49}")
# owner/name as GitHub allows them, so a repo: qualifier holds nothing else.
_REPO_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# Baseline verify-pool size; the authenticated budget tier raises it
# (see taken/budget.py).
VERIFY_POOL = 40
DEFAULT_JOBS = 8
# Rough cold-cache cost of verifying the pool, for the rate-limit preflight
# (issue #156). From --debug runs of an 80-candidate pool: REST spent about
# 2 calls per issue (comments, timeline) plus linked-PR lookups, and up to
# 14 per repo (repo, commit and pull pages, CONTRIBUTING probes), which
# RepoMemo shares across a repo's candidates. GraphQL spent well under a
# point per issue, plus one REST comments fetch per GO candidate for the
# engagement score. These are upper bounds: cached responses cost nothing
# and early stop (#214) often ends the run before the pool is spent.
REST_CALLS_PER_CANDIDATE = 3
REST_CALLS_PER_REPO = 14
GRAPHQL_POINTS_PER_CANDIDATE = 1
GRAPHQL_REST_CALLS_PER_CANDIDATE = 1


@dataclass
class DiscoverOptions:
    """All the knobs for discover(), in one place (issue #45).

    limit: max candidates returned; negative values clamp to 0, and 0
        skips verification entirely.
    language: only consider repositories in this language (None: no filter).
    label: issue label to search (None: good-first-issue style labels).
    min_contributors: only consider repos with at least this many
        contributors in the last 90 days.
    me: GitHub login; the caller's own comments are ignored in the
        claimant scan.
    jobs: max concurrent verifications.
    on_progress: called as on_progress(done, total) from the calling
        thread as each candidate finishes, so callers can drive a
        progress bar.
    on_searched: called as on_searched([(label, count, total)]) after the
        search phase, so callers can report what was searched. count is the
        length of the page that was read; total is the search API's
        total_count (None when the response has none), often much larger.
    mode: verification fetch path: "rest" (default), "graphql", "httpx",
        or "persistent" (see graphql.fetch_mode).
    thresholds: stale-claim decay settings (issue #83); None means the
        defaults.
    allocation: how verify-pool slots are assigned across repos: "bandit"
        (default, issue #130) spends them by Thompson sampling on each
        repo's observed GO yield, with an exploration floor so unseen
        repos keep getting tried; "recency" keeps the previous
        freshest-first order.
    explore_floor: probability (0..1) that a bandit pick ignores the
        sampled means and chooses uniformly among repos with candidates
        still queued (default 0.15). Clamped to [0, 1].
    on_budget_warning: called as on_budget_warning(message) before
        verification starts, once per rate-limit budget that looks too
        small for the verify pool (issue #156). The run goes ahead either
        way. discover only fetches `rate_limit` when this is set.
    topic: only consider repositories carrying this GitHub topic (None: no
        filter). Searches repos first, then their issues (issue #169).
    labels: sequence or comma-separated string of issue labels to OR in
        the search query (None: use `label` or SEARCH_LABELS).
    pool: verify-pool size override (None: 40 anonymous / 80 logged in).
        Anonymous tier caps pool size at VERIFY_POOL (40).
    stop_after: stop verifying once this many GO candidates are ranked
        (None: no GO-count cap).
    budget_calls: hard cap on API calls for the run; stops gracefully
        with partial ranked results when hit (None: uncapped).
    two_phase: run cheap decisive checks across candidates before repo
        health/AI policy checks (None: enabled when authenticated,
        disabled on anonymous tier).
    """

    limit: int = 10
    language: str | None = None
    label: str | None = None
    min_contributors: int = 0
    me: str | None = None
    jobs: int = DEFAULT_JOBS
    on_progress: Callable | None = None
    on_searched: Callable | None = None
    mode: str = "rest"
    thresholds: dict | None = None
    allocation: str = "bandit"
    explore_floor: float = 0.15
    on_budget_warning: Callable | None = None
    topic: str | None = None
    labels: Sequence[str] | str | None = None
    pool: int | None = None
    stop_after: int | None = None
    budget_calls: int | None = None
    two_phase: bool | None = None


def _uses_graphql(mode):
    """True when verification goes through GraphQL for this fetch mode."""
    return mode in ("graphql", "persistent")


def budget_warnings(snapshot, candidates, mode, budget_calls=None):
    """Warn when the rate-limit snapshot looks short for verifying `candidates`.

    `snapshot` is checks.rate_limit_snapshot() (None when unavailable);
    `candidates` is the verify pool [(owner, repo, number, item)]. Returns
    one message per budget the estimate does not fit, empty when it fits or
    the snapshot has no numbers. The estimate is an upper bound (see
    REST_CALLS_PER_CANDIDATE), so callers warn and let the run go ahead.
    """
    snapshot = snapshot or {}
    count = len(candidates)
    if _uses_graphql(mode):
        needs = [
            ("graphql", count * GRAPHQL_POINTS_PER_CANDIDATE, "GraphQL points"),
            ("core", count * GRAPHQL_REST_CALLS_PER_CANDIDATE, "REST calls"),
        ]
    else:
        repos = len({(owner, repo) for owner, repo, _, _ in candidates})
        needed = count * REST_CALLS_PER_CANDIDATE + repos * REST_CALLS_PER_REPO
        needs = [("core", needed, "REST calls")]
    warnings = []
    for bucket, needed, unit in needs:
        capped_needed = min(needed, max(0, budget_calls)) if budget_calls is not None else needed
        remaining = snapshot.get(f"{bucket}_remaining")
        if not isinstance(remaining, int) or remaining >= capped_needed:
            continue
        reset_at = checks._parse_ts(snapshot.get(f"{bucket}_reset"))
        reset = checks.display_time(reset_at) if reset_at else "an unknown time"
        warnings.append(
            f"rate limit: verifying {count} candidates may take about {needed} {unit}, "
            f"{remaining} left until {reset}; continuing, since early stop usually spends less"
        )
    return warnings


def _verify_pool_size():
    """Candidates fully verified per run: baseline, raised when logged in."""
    return budget.effective_cap(VERIFY_POOL, "discover_pool")


def _resolve_pool_size(pool=None):
    """Effective verify-pool size; anonymous tier stays capped at VERIFY_POOL."""
    tier_pool = _verify_pool_size()
    if pool is None:
        return tier_pool
    requested = max(0, pool)
    if not budget.is_authenticated():
        return min(requested, tier_pool)
    return min(requested, SEARCH_MAX_RESULTS)


def _combined_page_size(pool_size):
    """Rows the combined search asks for: the whole pool plus one (#330).

    The extra row is what lets _collect_candidates tell a pool that is
    exactly full from one that left issues behind. Never fewer than
    SEARCH_PER_PAGE, never more than the search API's 100-per-page limit.
    """
    return min(SEARCH_MAX_PER_PAGE, max(SEARCH_PER_PAGE, pool_size + 1))


# author_association values that mean the commenter can speak for the repo.
# A random "+1" from a passerby (NONE/CONTRIBUTOR/...) is not maintainer
# engagement and must not earn the +3 "maintainer replied" points.
MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def _thread_graphql_session():
    """One persistent GraphQL session per verify-pool thread.

    graphql.get_session() shares a single keep-alive connection, which is
    not safe to use from the pool's worker threads; each thread keeps its
    own session (and its own connection) instead. The token is still read
    once per thread from `gh auth token` and held in memory only.
    """
    return graphql.thread_session()


def check_label(label):
    """Raise ValueError if `label` cannot be put inside a quoted search term.

    GitHub search has no escape for a double quote inside a quoted value,
    so a label like `help" OR repo:x` would end the quotes early and the
    rest would be read as query syntax (issue #334).
    """
    if not label.strip():
        raise ValueError("label must not be empty")
    if label != label.strip():
        raise ValueError("label must not have leading or trailing whitespace")
    if '"' in label:
        raise ValueError(
            f"label {label!r} contains a double quote, which a search query can't hold"
        )


def parse_labels(value):
    """Normalize a comma-separated string or sequence of labels and validate each.

    Returns a deduplicated list preserving order. Raises ValueError when no
    non-empty label remains or when any label contains a double quote.
    """
    raw = value.split(",") if isinstance(value, str) else list(value)
    labels = []
    seen = set()
    for entry in raw:
        lab = entry.strip()
        if not lab:
            continue
        check_label(lab)
        if lab not in seen:
            seen.add(lab)
            labels.append(lab)
    if not labels:
        raise ValueError("must contain at least one label")
    return labels


def _resolve_labels(options):
    if options.labels is not None and options.label is not None:
        raise ValueError("specify either label or labels, not both")
    if options.labels is not None:
        return parse_labels(options.labels)
    if options.label is not None:
        check_label(options.label)
        return [options.label]
    return list(SEARCH_LABELS)


def check_language(language):
    """Raise ValueError if `language` cannot be put in a language: qualifier.

    GitHub search has no escape for a double quote inside a quoted value,
    so a language like `Python" OR repo:x` would end the quotes early and
    the rest would be read as query syntax, the same way labels could before
    #334 (issue #550).
    """
    if not language.strip():
        raise ValueError("language must not be empty")
    if language != language.strip():
        raise ValueError("language must not have leading or trailing whitespace")
    if '"' in language:
        raise ValueError(
            f"language {language!r} contains a double quote, which a search query can't hold"
        )


def check_topic(topic):
    """Raise ValueError if `topic` is not a GitHub topic name.

    Topics are lowercase letters, digits and hyphens, so anything else
    (a space, a quote, a colon) could only smuggle extra query syntax into
    the topic: qualifier.
    """
    if not _TOPIC_RE.fullmatch(topic):
        raise ValueError(
            f"topic {topic!r} is not a GitHub topic "
            "(lowercase letters, digits and hyphens, at most 50 characters)"
        )


def _language_part(language):
    check_language(language)
    lang_part = f'"{language}"' if any(char.isspace() for char in language) else language
    return f"language:{lang_part}"


def topic_label_counter(labels=None):
    """The repo search issue counter for these labels, or None.

    None or the default label set (SEARCH_LABELS) map to
    TOPIC_DEFAULT_COUNTER; a single label repo search can count maps to its
    counter; any other label has none.
    """
    if isinstance(labels, str):
        labels = [labels]
    if not labels or list(labels) == SEARCH_LABELS:
        return TOPIC_DEFAULT_COUNTER
    if len(labels) == 1:
        return TOPIC_LABEL_COUNTS.get(labels[0].strip().lower())
    return None


def topic_repo_sort(labels=None):
    """The search/repositories sort for these labels (see TOPIC_SORT_*)."""
    if topic_label_counter(labels):
        return TOPIC_SORT_WITH_COUNTER
    return TOPIC_SORT_WITHOUT_COUNTER


def build_repo_query(topic, language=None, labels=None):
    """Build the search/repositories query for --topic (issue #169).

    Issue search ignores topic:, repository search honors it. When repo
    search can count issues for the labels (topic_label_counter), the query
    also asks for at least one open issue under that counter, so the capped
    repo set is not spent on repos with nothing to offer. None means the
    default label set.
    """
    check_topic(topic)
    parts = [f"topic:{topic}"]
    if language:
        parts.append(_language_part(language))
    counter = topic_label_counter(labels)
    if counter:
        parts.append(f"{counter}:>0")
    return " ".join(parts)


def build_query(labels, language=None, updated_after=None, repos=None):
    """Build a search/issues query matching any of the given labels.

    Accepts a single label string or a list. Multiple labels are OR'd with
    comma-separated values inside one label: qualifier, so one search call
    covers every label instead of one call per label (GitHub's secondary
    rate limits throttle burst velocity, not budget, and the old per-label
    loop died 12.5s into a cold run with zero verdicts).

    `repos` is an optional list of owner/name strings; each one becomes a
    repo: qualifier, which GitHub ORs together (the --topic path, #169).

    Raises ValueError for a label check_label() refuses, or a language
    check_language() refuses, rather than sending a query that searches
    for something else.
    """
    if isinstance(labels, str):
        labels = [labels]
    for lab in labels:
        check_label(lab)
    label_part = ",".join(f'"{lab}"' for lab in labels)
    parts = ["is:open", "is:issue", "no:assignee", f"label:{label_part}"]
    if updated_after:
        parts.append(f"updated:>={updated_after}")
    if language:
        parts.append(_language_part(language))
    for name in repos or ():
        if not _REPO_NAME_RE.fullmatch(name):
            raise ValueError(f"repo {name!r} is not an owner/name pair")
        parts.append(f"repo:{name}")
    return " ".join(parts)


def repo_of(search_item):
    """Extract (owner, repo) from a search result's repository_url."""
    url = (search_item.get("repository_url") or "").rstrip("/").split("/")
    if len(url) < 2:
        return None
    return url[-2], url[-1]


def _maintainer_comment(comment, issue_author_id, me_id):
    """True when a comment counts as maintainer engagement.

    The commenter must be identifiable, not a bot, not the issue author,
    and not the invoker (--me); only then does the author_association
    decide.
    """
    user = comment.get("user") or {}
    login = user.get("login") or ""
    commenter_id = checks._user_id(user)
    if not login or commenter_id is None or login.endswith("[bot]"):
        return False
    if issue_author_id is not None and commenter_id == issue_author_id:
        return False
    if me_id is not None and commenter_id == me_id:
        return False
    return comment.get("author_association") in MAINTAINER_ASSOCIATIONS


def maintainer_engaged(issue, comments, me=None):
    """Heuristic: a maintainer, not the author, you, or a bot, commented.

    A maintainer reply is the strongest cheap signal that volunteering on
    the issue will get a response. Only OWNER/MEMBER/COLLABORATOR
    author_associations count; bots and the issue author never do, and
    neither does your own numeric user ID (see --me).
    """
    issue_author_id = issue.get("author_id")
    if issue_author_id is None and issue.get("author"):
        # Pre-change/unresolvable issue record without a numeric author ID:
        # fail closed rather than guessing author identity from login.
        return False
    me_id = checks._parse_me_id(me)
    return any(_maintainer_comment(comment, issue_author_id, me_id) for comment in comments)


def _days_ago(iso_ts):
    try:
        dt = datetime.fromisoformat((iso_ts or "").replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - dt).days)


def score_candidate(findings, updated_at, engaged, milestone=None):
    """Explainable score. Returns (points, [reasons]).

    `milestone` is the search item's milestone, passed in like `updated_at`
    so _score_ceiling reads the same value before the candidate is verified.
    An open milestone is a maintainer's plan for the issue: +1. A closed or
    missing one scores nothing.
    """
    points = 0
    why = []
    if engaged:
        points += 3
        why.append("maintainer replied")
    age_days = _days_ago(updated_at)
    if age_days is not None and age_days <= 7:
        points += 2
        why.append(f"updated {age_days}d ago")
    push_days = _days_ago(findings["repo_health"].get("pushed_at") or "")
    if push_days is not None and push_days <= 7:
        points += 1
        why.append(f"repo pushed {push_days}d ago")
    if checks.milestone_is_open(milestone):
        points += 1
        why.append(f"milestoned: {checks.milestone_text(milestone)}")
    if not why:
        why.append("passed verification")
    return points, why


def _score_ceiling(updated_at, milestone=None):
    """Max score a candidate can still reach, from its search item.

    score_candidate awards at most 3 (maintainer reply) + 2 (updated within
    7 days) + 1 (repo pushed within 7 days) + 1 (open milestone). The +2
    recency points are gone for candidates updated more than 7 days ago.
    An unparseable timestamp is conservatively treated as fresh: never
    assume stale. The milestone comes from the same search item the score
    reads, so its point is known exactly.
    """
    age_days = _days_ago(updated_at)
    ceiling = 6 if age_days is None or age_days <= 7 else 4
    if checks.milestone_is_open(milestone):
        ceiling += 1
    return ceiling


def _build_entry(owner, repo, number, item, findings, reasons, verdict, engaged_comments, me):
    """Score a verified GO candidate and build its ranked output dict."""
    if engaged_comments is not None:
        comments = engaged_comments
    else:
        comments, _ = checks.fetch_comments(owner, repo, number)
    engaged = maintainer_engaged(findings["issue"], comments, me=me)
    points, why = score_candidate(findings, item.get("updated_at"), engaged, item.get("milestone"))
    return {
        "target": f"{owner}/{repo}#{number}",
        "score": points,
        "why": why,
        "verdict": verdict,
        "reasons": reasons,
        "findings": findings,
        "updated_at": item.get("updated_at") or "",
        "friendly_labels": checks.friendly_labels(findings),
        "welcoming": checks.welcoming_signals(findings),
    }


def _verify_candidate(
    owner,
    repo,
    number,
    item,
    min_contributors,
    me,
    mode="rest",
    thresholds=None,
    repo_memo=None,
):
    """Run the full check on one candidate.

    Kept separate so the pool can be verified concurrently; each call only
    does idempotent GETs through the (thread-safe) cache. `mode` selects
    the fetch path: "rest" (default), "graphql" (one query per issue via
    `gh api graphql`), or "persistent" (GraphQL over a per-thread
    keep-alive session).

    `thresholds` carries the stale-claim decay settings (issue #83);
    None means the defaults.

    `repo_memo` is a checks.RepoMemo shared across the run's candidates:
    repo-level stages are fetched once per repo instead of once per
    candidate (matters on a cold cache / --no-cache).

    Returns (entry, error): the ranked entry (or None when the candidate
    was filtered by a real verdict), and the TakenError/CallBudgetExceeded
    when verification did not complete (or None).
    """
    try:
        if _uses_graphql(mode):
            session = _thread_graphql_session() if mode == "persistent" else None
            # The wrapper falls back to REST per candidate when the GraphQL
            # transport fails, and records the fallback in the findings.
            findings = graphql.run_checks_with_fallback(
                owner,
                repo,
                number,
                me=me,
                mode=mode,
                session=session,
                thresholds=thresholds,
                repo_memo=repo_memo,
            )
            engaged_comments = None
        else:
            # The search item already carries every field check_issue()
            # needs, so the per-issue GET is skipped (issue #153): one
            # fewer API call per candidate, up to VERIFY_POOL per run.
            # include_comments=True reuses the claimant scan's comment
            # pages for maintainer-engagement scoring instead of
            # fetching them a second time.
            findings, engaged_comments, _ = checks.run_checks(
                owner,
                repo,
                number,
                me=me,
                payload=item,
                thresholds=thresholds,
                include_comments=True,
                repo_memo=repo_memo,
            )
    except checks.CallBudgetExceeded as exc:
        return None, exc
    except checks.TakenError as exc:
        return None, exc  # fail-closed per issue; keep scanning the rest
    verdict, reasons = decide(findings)
    if verdict != GO:
        return None, None
    if (findings["repo_health"].get("contributors") or 0) < min_contributors:
        return None, None
    try:
        # The verdict above already reflects the verified evidence; the
        # engagement check reuses the claimant scan's comment pages when
        # the REST path fetched them, and falls back to a fresh fetch when
        # it did not (early TAKEN exit, or the GraphQL path). A truncated
        # page cap here is not a verdict risk.
        return (
            _build_entry(
                owner, repo, number, item, findings, reasons, verdict, engaged_comments, me
            ),
            None,
        )
    except checks.CallBudgetExceeded as exc:
        return None, exc
    except checks.TakenError as exc:
        return None, exc  # one bad comments fetch must not abort the run


def _verify_phase1(
    owner,
    repo,
    number,
    item,
    me,
    mode="rest",
    thresholds=None,
    repo_memo=None,
):
    """Phase 1 of two-phase verify: cheap decisive checks (issue, timeline, claimants).

    Returns (status, survivor, error):
    - ("survived", (findings, reasons, engaged_comments), None) if still GO
    - ("filtered", None, None) if eliminated by TAKEN/CAUTION
    - ("budget", None, exc) if API call budget cap was reached
    - ("error", None, exc) if verification failed with TakenError
    """
    try:
        if _uses_graphql(mode):
            session = _thread_graphql_session() if mode == "persistent" else None
            findings, engaged_comments = graphql.run_phase1_checks_with_fallback(
                owner,
                repo,
                number,
                me=me,
                mode=mode,
                session=session,
                payload=item,
                thresholds=thresholds,
                repo_memo=repo_memo,
            )
        else:
            findings, engaged_comments, _ = checks.run_phase1_checks(
                owner,
                repo,
                number,
                me=me,
                payload=item,
                thresholds=thresholds,
            )
    except checks.CallBudgetExceeded as exc:
        return "budget", None, exc
    except checks.TakenError as exc:
        return "error", None, exc
    verdict, reasons = decide(findings)
    if verdict != GO:
        return "filtered", None, None
    return "survived", (findings, reasons, engaged_comments), None


def _verify_phase2(
    owner,
    repo,
    number,
    item,
    survivor,
    min_contributors,
    me,
    mode="rest",
    repo_memo=None,
):
    """Phase 2 of two-phase verify: repo health, AI policy, engagement scoring."""
    findings, reasons, engaged_comments = survivor
    try:
        pending_repo_stages = bool(
            {"ai_policy", "repo_health"} & set(findings.get("stages_skipped") or ())
        )
        if pending_repo_stages:
            if _uses_graphql(mode) and findings.get("transport") != "rest":
                session = _thread_graphql_session() if mode == "persistent" else None
                graphql.complete_repo_stages_with_fallback(
                    findings,
                    owner,
                    repo,
                    mode=mode,
                    session=session,
                    repo_memo=repo_memo,
                )
            else:
                checks.complete_repo_stages(findings, owner, repo, repo_memo=repo_memo)
        verdict, reasons = decide(findings)
        if verdict != GO:
            return "filtered", None, None
        if (findings["repo_health"].get("contributors") or 0) < min_contributors:
            return "filtered", None, None
        entry = _build_entry(
            owner, repo, number, item, findings, reasons, verdict, engaged_comments, me
        )
        return "go", entry, None
    except checks.CallBudgetExceeded as exc:
        return "budget", None, exc
    except checks.TakenError as exc:
        return "error", None, exc


class DiscoverResults(list):
    """Ranked candidates plus verification stats.

    errors: candidates that failed with TakenError instead of a verdict.
    total: candidates that entered the verify pool.
    verified: candidates whose verification was submitted to the pool
        (<= total; strictly lower when the #214 early stop fires before
        the queue drains). Counts submitted work, not consumed
        completions, so it measures the API spend the stop is meant to
        save.
    search_errors: [(label, error)] for label searches that failed during
        the per-label fallback; empty when the combined search succeeded, so
        callers can tell "partial results" apart from "everything worked".
    topic_repos: how many repos the --topic repo search kept (None when no
        topic was given), so callers can tell "no repo has this topic" apart
        from "no issue passed verification".
    api_calls: total non-cached API calls spent during this discover() run.
    budget_exhausted: True when --budget-calls stopped the run early.
    """

    def __init__(
        self,
        items=(),
        *,
        errors=0,
        total=0,
        verified=0,
        search_errors=(),
        truncated=False,
        topic_repos=None,
        api_calls=0,
        budget_exhausted=False,
    ):
        super().__init__(items)
        self.topic_repos = topic_repos
        self.errors = errors
        self.total = total
        self.verified = verified
        self.search_errors = list(search_errors)
        self.truncated = truncated
        self.api_calls = api_calls
        self.budget_exhausted = budget_exhausted


def _pool_from_items(items, seen, limit):
    """Fill the verify pool from search items, freshest first.

    Items are deduplicated by (owner, repo, number) as a safety net; seen
    is shared so the per-label fallback cannot re-add an issue found under
    an earlier label. Adds at most `limit` candidates.
    """
    candidates = []
    for item in items:
        if len(candidates) >= limit:
            break
        where = repo_of(item)
        if not where:
            continue
        owner, repo = where
        key = (owner, repo, item.get("number"))
        if key in seen:
            continue
        seen.add(key)
        candidates.append((owner, repo, item.get("number"), item))
    return candidates


class _CandidatePool(list):
    truncated = False
    topic_repos = None
    budget_exhausted = False


def _search_truncated(
    observed,
    pool_size,
    raw_count,
    per_page,
    total,
    last_items,
    page,
    any_incomplete,
    search_errors,
    budget_exhausted,
):
    if budget_exhausted or search_errors or len(observed) > pool_size or any_incomplete:
        return True
    if last_items is None:
        return False
    if page == 1:
        return getattr(last_items, "truncated", len(last_items) >= per_page)
    if total is not None:
        return total > raw_count
    if len(last_items) < per_page:
        return getattr(last_items, "truncated", False)
    return getattr(last_items, "truncated", len(last_items) >= per_page)


def _fetch_search_page(query, per_page, page):
    if page == 1:
        return checks.search_issues_page(query, per_page=per_page)
    return checks.search_issues_page(query, per_page=per_page, page=page)


def _first_total(total, page_total):
    """Keep the first reported search total; later pages may disagree."""
    if total is None and page_total is not None:
        return page_total
    return total


def _collect_candidates(labels, language, updated_after, pool=None):
    """Search with all labels OR'd (paging if needed) and fill the verify pool.

    A single search/issues call covers every label per page, so a cold
    discover run avoids back-to-back per-label bursts into GitHub's
    secondary rate limit. When `pool` exceeds one search page (100 rows),
    additional pages are fetched up to GitHub's 1,000-result cap.

    When page 1 of the combined search raises TakenError, falls back to
    one paced search per label (issue #162). Later-page failures or a hit
    call budget keep the candidates already gathered as partial results.
    """
    query = build_query(labels, language=language, updated_after=updated_after)
    pool_size = _resolve_pool_size(pool)
    if pool_size == 0:
        empty = _CandidatePool()
        empty.truncated = True
        return empty, [(", ".join(labels), 0, None)], []
    per_page = _combined_page_size(pool_size)
    seen = set()
    observed = []
    raw_count = 0
    total = None
    any_incomplete = False
    last_items = None
    search_errors = []
    budget_exhausted = False
    page = 1
    while len(observed) < pool_size and (page - 1) * per_page < SEARCH_MAX_RESULTS:
        try:
            items, page_total = _fetch_search_page(query, per_page, page)
        except checks.CallBudgetExceeded:
            budget_exhausted = True
            break
        except checks.TakenError as exc:
            if page == 1:
                return _collect_candidates_per_label(
                    labels, language, updated_after, pool=pool_size
                )
            search_errors.append((f"{', '.join(labels)} (page {page})", str(exc)))
            break
        last_items = items
        raw_count += len(items)
        total = _first_total(total, page_total)
        any_incomplete = any_incomplete or getattr(items, "incomplete", False)
        observed.extend(_pool_from_items(items, seen, pool_size + 1 - len(observed)))
        if len(items) < per_page:
            break
        page += 1
    return _assemble_search_results(
        labels,
        observed,
        pool_size,
        raw_count,
        per_page,
        total,
        last_items,
        page,
        any_incomplete,
        search_errors,
        budget_exhausted,
    )


def _assemble_search_results(
    labels,
    observed,
    pool_size,
    raw_count,
    per_page,
    total,
    last_items,
    page,
    any_incomplete,
    search_errors,
    budget_exhausted,
):
    candidates = _CandidatePool(observed[:pool_size])
    candidates.budget_exhausted = budget_exhausted
    candidates.truncated = _search_truncated(
        observed,
        pool_size,
        raw_count,
        per_page,
        total,
        last_items,
        page,
        any_incomplete,
        search_errors,
        budget_exhausted,
    )
    searched = [(", ".join(labels), raw_count, total)] if last_items is not None else []
    return candidates, searched, search_errors


def _collect_candidates_per_label(labels, language, updated_after, pool=None):
    """Fallback: one search per label when the combined query fails.

    Keeps the candidates from the labels that succeeded and records which
    label failed and why. Each search goes through the same pacing as the
    normal path, so the fallback cannot burst into the secondary rate
    limit it is trying to recover from.
    """
    pool_size = _resolve_pool_size(pool)
    candidates = _CandidatePool()
    searched = []
    search_errors = []
    seen = set()
    for index, label in enumerate(labels):
        query = build_query(label, language=language, updated_after=updated_after)
        try:
            items, total = checks.search_issues_page(query, per_page=SEARCH_PER_PAGE)
        except checks.CallBudgetExceeded:
            candidates.budget_exhausted = True
            candidates.truncated = True
            break
        except checks.TakenError as exc:
            search_errors.append((label, str(exc)))
            continue
        searched.append((label, len(items), total))
        remaining = pool_size - len(candidates)
        observed = _pool_from_items(items, seen, remaining + 1)
        candidates.truncated |= (
            getattr(items, "truncated", len(items) >= SEARCH_PER_PAGE) or len(observed) > remaining
        )
        candidates.extend(observed[:remaining])
        if len(candidates) >= pool_size:
            candidates.truncated |= index + 1 < len(labels)
            break
    if not candidates and search_errors and not searched and not candidates.budget_exhausted:
        # Every label failed: re-raise instead of returning an empty
        # success that looks like "no candidates found".
        raise checks.TakenError(search_errors[0][1])
    return candidates, searched, search_errors


def _repo_names(items):
    """owner/name of each search/repositories row, deduplicated, in order.

    A name that could not be a repo: qualifier is skipped, so a malformed
    row can never add query syntax to the issue searches.
    """
    names = []
    for item in items:
        name = item.get("full_name") if isinstance(item, dict) else None
        if isinstance(name, str) and _REPO_NAME_RE.fullmatch(name) and name not in names:
            names.append(name)
    return names


def _search_topic_repos(topic, language, labels):
    """Return (repos, total, truncated) for the repos carrying `topic`.

    One search/repositories call through checks.gh_api, so it waits on the
    same search pace as the issue searches. At most TOPIC_REPO_LIMIT repos,
    in topic_repo_sort() order. truncated is True when the API reported
    more repos than the cap kept.
    """
    query = build_repo_query(topic, language=language, labels=labels)
    sort = topic_repo_sort(labels)
    data = checks._call_gh_api(
        "search/repositories",
        {"q": query, "per_page": str(TOPIC_REPO_LIMIT), "sort": sort, "order": "desc"},
    )
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise checks.TakenError("search/repositories returned an unexpected response")
    repos = _repo_names(items)[:TOPIC_REPO_LIMIT]
    total = data.get("total_count")
    if not isinstance(total, int) or isinstance(total, bool):
        total = None
    truncated = bool(data.get("incomplete_results")) or (total is not None and total > len(repos))
    return repos, total, truncated


def _fetch_topic_batches(candidates, repos, labels, language, updated_after, topic, per_page):
    label_text = ", ".join(labels)
    items = []
    search_errors = []
    pages = 0
    total = 0
    for start in range(0, len(repos), TOPIC_REPOS_PER_SEARCH):
        batch = repos[start : start + TOPIC_REPOS_PER_SEARCH]
        query = build_query(labels, language=language, updated_after=updated_after, repos=batch)
        try:
            page, page_total = checks.search_issues_page(query, per_page=per_page)
        except checks.CallBudgetExceeded:
            candidates.budget_exhausted = True
            candidates.truncated = True
            break
        except checks.TakenError as exc:
            where = f"repos {start + 1} to {start + len(batch)} of topic:{topic}"
            search_errors.append((f"{label_text} in {where}", str(exc)))
            continue
        pages += 1
        items.extend(page)
        total = None if total is None or page_total is None else total + page_total
        candidates.truncated |= getattr(page, "truncated", len(page) >= per_page)
    return items, search_errors, pages, total


def _collect_topic_candidates(labels, language, updated_after, topic, pool=None):
    """Repos first, then their issues: the --topic search (issue #169).

    One repo search finds up to TOPIC_REPO_LIMIT repos carrying the topic;
    then one issue search per TOPIC_REPOS_PER_SEARCH of them, with repo:
    qualifiers. Every search goes through checks.gh_api, so each one waits
    out SEARCH_MIN_INTERVAL like the per-label fallback does. The issue
    pages are merged freshest first before the pool is filled, the same
    order the combined search gives.

    A failed issue search is recorded in search_errors and the run keeps the
    other batches; when every batch fails the first error is re-raised.
    A failed repo search raises: without repos there is nothing to search.
    Returns (candidates, searched, search_errors) like _collect_candidates.
    """
    pool_size = _resolve_pool_size(pool)
    if pool_size == 0:
        empty = _CandidatePool()
        empty.truncated = True
        return empty, [(f"topic:{topic}", 0, None)], []
    try:
        repos, repo_total, repos_truncated = _search_topic_repos(topic, language, labels)
    except checks.CallBudgetExceeded:
        empty = _CandidatePool()
        empty.truncated = True
        empty.budget_exhausted = True
        return empty, [], []
    searched = [(f"topic:{topic}", len(repos), repo_total)]
    candidates = _CandidatePool()
    candidates.truncated = repos_truncated
    candidates.topic_repos = len(repos)
    if not repos:
        return candidates, searched, []
    label_text = ", ".join(labels)
    per_page = _combined_page_size(pool_size)
    items, search_errors, pages, total = _fetch_topic_batches(
        candidates, repos, labels, language, updated_after, topic, per_page
    )
    if not pages and not candidates.budget_exhausted:
        raise checks.TakenError(search_errors[0][1])
    items.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
    observed = _pool_from_items(items, set(), pool_size + 1)
    candidates.extend(observed[:pool_size])
    candidates.truncated |= len(observed) > pool_size
    if pages:
        searched.append((label_text, len(items), total))
    return candidates, searched, search_errors


class _RepoBandit:
    """Thompson-sampling allocator that spends verify budget across repos.

    Issue #130. Each repo is an arm; the reward is 1 when a verified
    candidate banks GO and 0 when it verifies cleanly to a non-GO
    verdict. Transport failures (TakenError) carry no signal about the
    repo, so they leave the arm untouched.

    Arms start at the uniform Beta(1, 1) prior, so unseen repos are
    genuinely competitive from the first draw. The exploration floor is
    an extra guarantee: with probability `explore_floor` the pick is
    uniform over every repo that still has candidates queued, so a
    low-mean arm can never starve the unseen ones out entirely.

    `rng` is injectable for deterministic tests; defaults to a fresh
    random.Random.
    """

    def __init__(self, explore_floor=0.15, rng=None):
        self.explore_floor = max(0.0, min(1.0, explore_floor))
        self.rng = rng if rng is not None else random.Random()
        self.arms = {}

    def pick(self, repos):
        """Choose the next repo to verify a candidate from.

        `repos` is the non-empty list of repos with candidates still
        queued. Returns one of them.
        """
        if self.rng.random() < self.explore_floor:
            return self.rng.choice(repos)
        best, best_sample = repos[0], -1.0
        for repo in repos:
            alpha, beta = self.arms.get(repo, (1.0, 1.0))
            sample = self.rng.betavariate(alpha, beta)
            if sample > best_sample:
                best, best_sample = repo, sample
        return best

    def update(self, repo, success):
        """Record one verified candidate: True banked GO, False did not."""
        alpha, beta = self.arms.get(repo, (1.0, 1.0))
        if success:
            alpha += 1
        else:
            beta += 1
        self.arms[repo] = (alpha, beta)


class _RollingVerifier:
    """Rolling verification loop for discover().

    At most `workers` candidates are ever in flight, and the stop proof
    is evaluated after every completion and BEFORE replacement work is
    submitted, so no candidate is ever submitted once the top-`limit`
    ranking is decided (issue #214). Eagerly submitting the whole pool up
    front would let fast workers start every verification before the
    proof can fire, doing all the API work the stop exists to save.

    Ceilings cover every candidate that has not banked a score yet:
    queued and in-flight alike. .verified counts submitted verification
    work, not consumed completions: one submission is one
    _verify_candidate run, and nothing is ever cancelled, so every
    submission runs.
    """

    def __init__(self, candidates, options, limit, call_budget=None):
        self.candidates = candidates
        self.options = options
        self.limit = limit
        self.stop_after = None if options.stop_after is None else max(0, options.stop_after)
        self.two_phase = (
            budget.is_authenticated() if options.two_phase is None else options.two_phase
        )
        self.call_budget = call_budget
        self.budget_exhausted = False
        self.workers = max(1, options.jobs)
        # One repo-level memo per run: repo_health and ai_policy are
        # per-repo data, so candidates from the same repo share a single
        # fetch even on a cold cache / --no-cache.
        self.repo_memo = checks.RepoMemo()
        self.ranked = []
        self.errors = 0
        self.verified = 0
        self.stopped_early = False
        self.banked_scores = []
        self.ceilings = {
            idx: _score_ceiling(item.get("updated_at"), item.get("milestone"))
            for idx, (_, _, _, item) in enumerate(candidates)
        }
        self.in_flight = {}
        self.in_flight_phase = {}
        self.phase2_queue = deque()
        self.bandit = None
        self.repo_queues = None
        self.queue = deque(range(len(candidates)))
        if options.allocation == "bandit":
            # Group the pool by repo, keeping recency order inside each
            # repo: the bandit chooses the repo, recency still chooses the
            # candidate within it.
            self.bandit = _RepoBandit(explore_floor=options.explore_floor)
            self.repo_queues = {}
            for idx, (owner, repo, _, _) in enumerate(candidates):
                self.repo_queues.setdefault((owner, repo), deque()).append(idx)
            self.queue = None

    def _has_phase1_work(self):
        if self.bandit is not None:
            return any(self.repo_queues.values())
        return bool(self.queue)

    def has_work(self):
        return bool(self.phase2_queue) or self._has_phase1_work()

    def _next_phase1_queue(self):
        if self.bandit is not None:
            live = [r for r, q in self.repo_queues.items() if q]
            repo = self.bandit.pick(live)
            return self.repo_queues[repo]
        return self.queue

    def submit_next(self, pool):
        if self.phase2_queue:
            idx, survivor = self.phase2_queue.popleft()
            owner, repo, number, item = self.candidates[idx]
            try:
                future = checks.submit_with_context(
                    pool,
                    _verify_phase2,
                    owner,
                    repo,
                    number,
                    item,
                    survivor,
                    self.options.min_contributors,
                    self.options.me,
                    self.options.mode,
                    repo_memo=self.repo_memo,
                )
            except Exception:
                self.phase2_queue.appendleft((idx, survivor))
                raise
            self.in_flight[future] = idx
            self.in_flight_phase[future] = 2
            return
        queue = self._next_phase1_queue()
        idx = queue.popleft()
        owner, repo, number, item = self.candidates[idx]
        try:
            if self.two_phase:
                future = checks.submit_with_context(
                    pool,
                    _verify_phase1,
                    owner,
                    repo,
                    number,
                    item,
                    self.options.me,
                    self.options.mode,
                    thresholds=self.options.thresholds,
                    repo_memo=self.repo_memo,
                )
            else:
                future = checks.submit_with_context(
                    pool,
                    _verify_candidate,
                    owner,
                    repo,
                    number,
                    item,
                    self.options.min_contributors,
                    self.options.me,
                    self.options.mode,
                    thresholds=self.options.thresholds,
                    repo_memo=self.repo_memo,
                )
        except Exception:
            # pool.submit can raise (e.g. RuntimeError from a closed
            # executor during interpreter shutdown). The index is already
            # popped, so restore it to the front of its queue: a candidate
            # must never be silently lost (issue #335).
            queue.appendleft(idx)
            raise
        self.in_flight[future] = idx
        self.in_flight_phase[future] = 1
        self.verified += 1

    def ranking_decided(self):
        remaining_ceiling = max(self.ceilings.values(), default=-1)
        return sum(1 for s in self.banked_scores if s > remaining_ceiling) >= self.limit

    def _rank_stopped(self):
        if self.stop_after is not None and len(self.ranked) >= self.stop_after:
            return True
        return self.ranking_decided()

    def _prime(self, pool):
        # Keep submitting even when budget is exhausted: cached or payload-decided
        # candidates acquire zero slots, and an HTTP 304 refund can free one.
        while self.has_work() and len(self.in_flight) < self.workers:
            self.submit_next(pool)

    def _finish_candidate(self, idx, done):
        del self.ceilings[idx]
        done += 1
        if self.options.on_progress is not None:
            self.options.on_progress(done, len(self.candidates))
        return done

    def _record_bandit(self, idx, success):
        if self.bandit is not None:
            owner, repo, _, _ = self.candidates[idx]
            self.bandit.update((owner, repo), success)

    def _consume_single(self, idx, result, done):
        entry, error = result
        done = self._finish_candidate(idx, done)
        if isinstance(error, checks.CallBudgetExceeded):
            self.budget_exhausted = True
            self.verified = max(0, self.verified - 1)
        elif error is None:
            # A clean verification is one Bernoulli trial for the repo:
            # GO banked or not. A transport error says nothing about the
            # repo's yield, so it is skipped.
            self._record_bandit(idx, entry is not None)
        if error is not None and not isinstance(error, checks.CallBudgetExceeded):
            self.errors += 1
        elif error is None and entry is not None:
            self.ranked.append(entry)
            self.banked_scores.append(entry["score"])
        return done

    def _consume_phase1(self, idx, result, done):
        status, payload, _error = result
        if status == "survived":
            self.phase2_queue.append((idx, payload))
            return done
        done = self._finish_candidate(idx, done)
        if status == "budget":
            self.budget_exhausted = True
            self.verified = max(0, self.verified - 1)
        elif status == "error":
            self.errors += 1
        else:
            self._record_bandit(idx, False)
        return done

    def _consume_phase2(self, idx, result, done):
        status, entry, _error = result
        done = self._finish_candidate(idx, done)
        if status == "budget":
            self.budget_exhausted = True
            self.verified = max(0, self.verified - 1)
        elif status == "error":
            self.errors += 1
        elif status == "go":
            self._record_bandit(idx, True)
            self.ranked.append(entry)
            self.banked_scores.append(entry["score"])
        else:
            self._record_bandit(idx, False)
        return done

    def _consume(self, future, done):
        idx = self.in_flight.pop(future)
        phase = self.in_flight_phase.pop(future, 1)
        result = future.result()
        if not self.two_phase:
            return self._consume_single(idx, result, done)
        if phase == 1:
            return self._consume_phase1(idx, result, done)
        return self._consume_phase2(idx, result, done)

    def run(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as pool:
            self._prime(pool)
            done = 0
            stopped = False
            while self.in_flight and not stopped:
                finished, _ = concurrent.futures.wait(
                    self.in_flight, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for future in finished:
                    done = self._consume(future, done)
                    if self._rank_stopped():
                        self.stopped_early = bool(self.in_flight) or self.has_work()
                        # The ranking is decided or --stop-after reached: no
                        # remaining candidate needs to be submitted. In-flight
                        # futures finish during executor shutdown; their
                        # results are discarded.
                        stopped = True
                        break
                if not stopped:
                    self._prime(pool)
            if self.budget_exhausted and (self.in_flight or self.has_work()):
                self.stopped_early = True
        return self.ranked, self.errors, self.verified


def _skip_verification(
    candidates,
    total,
    search_limited,
    search_errors,
    api_calls,
    budget_exhausted,
):
    return DiscoverResults(
        [],
        errors=0,
        total=total,
        verified=0,
        search_errors=search_errors,
        topic_repos=getattr(candidates, "topic_repos", None),
        truncated=search_limited or total > 0 or budget_exhausted,
        api_calls=api_calls,
        budget_exhausted=budget_exhausted,
    )


def _warn_pool_cap(options):
    tier_pool = _verify_pool_size()
    if options.on_budget_warning is None or options.pool is None:
        return
    if not budget.is_authenticated() and options.pool > tier_pool:
        options.on_budget_warning(
            f"pool size {options.pool} capped at {tier_pool} on anonymous tier; "
            "run `gh auth login` to widen"
        )
    elif budget.is_authenticated() and options.pool > SEARCH_MAX_RESULTS:
        options.on_budget_warning(
            f"pool size {options.pool} capped at {SEARCH_MAX_RESULTS} (GitHub search API limit)"
        )


def _resolve_discover_me(options, candidates):
    if options.me is None or not candidates:
        return options, False
    try:
        return dataclasses.replace(options, me=checks.resolve_me_id(options.me)), False
    except checks.CallBudgetExceeded:
        return options, True


def _prepare_discover(options):
    """Clamp and validate discover options; resolve labels and date floor."""
    # A negative limit is meaningless; clamp to 0 (empty result) instead of
    # letting ranked[:limit] silently drop the top candidates. This also
    # covers the MCP discover_candidates path, which bypasses argparse.
    limit = max(0, options.limit)
    stop_after = None if options.stop_after is None else max(0, options.stop_after)
    if options.allocation not in ("bandit", "recency"):
        raise ValueError(
            f"unknown allocation: {options.allocation!r} (expected 'bandit' or 'recency')"
        )
    labels = _resolve_labels(options)
    if options.language is not None:
        check_language(options.language)
    _warn_pool_cap(options)
    updated_after = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    return limit, stop_after, labels, updated_after


def _collect_for_options(options, labels, updated_after):
    """Collect candidates via the topic or label search path."""
    if options.topic:
        topic = options.topic.lower()
        if options.pool is None:
            return _collect_topic_candidates(labels, options.language, updated_after, topic)
        return _collect_topic_candidates(
            labels, options.language, updated_after, topic, pool=options.pool
        )
    if options.pool is None:
        return _collect_candidates(labels, options.language, updated_after)
    return _collect_candidates(labels, options.language, updated_after, pool=options.pool)


def _maybe_budget_warnings(options, candidates, call_budget):
    """Send rate-limit budget warnings when a callback is registered."""
    if options.on_budget_warning is not None and candidates and not call_budget.exhausted():
        snapshot = checks.rate_limit_snapshot()
        for message in budget_warnings(
            snapshot, candidates, options.mode, budget_calls=options.budget_calls
        ):
            options.on_budget_warning(message)


def _early_skip(
    candidates,
    total,
    search_limited,
    search_errors,
    call_budget,
    limit,
    stop_after,
    budget_exhausted,
):
    """Skip-verification result when nothing may be verified, else None."""
    if limit == 0 or stop_after == 0:
        return _skip_verification(
            candidates, total, search_limited, search_errors, call_budget.used, budget_exhausted
        )
    if budget_exhausted and not candidates:
        return _skip_verification(
            candidates, total, search_limited, search_errors, call_budget.used, True
        )
    return None


def discover(options=None):
    """Search, verify, and rank contribution candidates.

    Takes a single DiscoverOptions object (issue #45) instead of a
    sprawling keyword list; None means all defaults. Candidates are
    verified concurrently (options.jobs threads). Returns a
    DiscoverResults (a list of dicts sorted by score (desc), then recency
    (desc)) with .errors / .total / .api_calls / .budget_exhausted stats,
    plus .search_errors [(label, error)] when the search phase fell back
    to per-label queries and some of them failed.

    Verification stops early (issue #214) once the top-`limit` ranking is
    provably decided, when `--stop-after` GO candidates are banked, or
    when `--budget-calls` is reached. On the authenticated tier, two-phase
    verification runs cheap decisive checks first and repo-level checks
    only on survivors.
    """
    if options is None:
        options = DiscoverOptions()
    limit, stop_after, labels, updated_after = _prepare_discover(options)
    with checks.call_budget_scope(options.budget_calls) as call_budget:
        candidates, searched, search_errors = _collect_for_options(options, labels, updated_after)
        if options.on_searched is not None and searched:
            options.on_searched(searched)

        total = len(candidates)
        budget_exhausted = getattr(candidates, "budget_exhausted", False)
        search_limited = (
            getattr(candidates, "truncated", False) or bool(search_errors) or budget_exhausted
        )
        if options.on_progress is not None:
            options.on_progress(0, total)
        early = _early_skip(
            candidates,
            total,
            search_limited,
            search_errors,
            call_budget,
            limit,
            stop_after,
            budget_exhausted,
        )
        if early is not None:
            return early
        _maybe_budget_warnings(options, candidates, call_budget)
        resolved_options, me_budget_hit = _resolve_discover_me(options, candidates)
        if me_budget_hit:
            return _skip_verification(
                candidates, total, search_limited, search_errors, call_budget.used, True
            )
        verifier = _RollingVerifier(candidates, resolved_options, limit, call_budget=call_budget)
        ranked, errors, verified = verifier.run()
        budget_exhausted = budget_exhausted or verifier.budget_exhausted
        api_calls = call_budget.used

    # Score desc, then recency desc: the freshest candidate wins ties.
    # (A single sort; the old double-sort accidentally left equal scores
    # oldest-first because the second stable sort preserved the first.)
    ranked.sort(key=lambda r: (r["score"], r["updated_at"]), reverse=True)
    return DiscoverResults(
        ranked[:limit],
        errors=errors,
        total=total,
        verified=verified,
        search_errors=search_errors,
        topic_repos=getattr(candidates, "topic_repos", None),
        truncated=(
            search_limited
            or verifier.stopped_early
            or verified < total
            or len(ranked) > limit
            or errors > 0
            or budget_exhausted
        ),
        api_calls=api_calls,
        budget_exhausted=budget_exhausted,
    )
