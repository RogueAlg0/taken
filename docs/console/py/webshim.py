"""Web (Pyodide) driver for taken's real check pipeline.

This runs taken's ACTUAL checks.py / verdict.py in the visitor's browser.
The only thing swapped out is the transport: the real CLI shells out to
the `gh` binary, which cannot exist in a browser, so gh_api() is replaced
with a synchronous XMLHttpRequest against api.github.com. Every check,
every heuristic, every verdict rule is the real code.

Notes for maintainers:
- checks.py / verdict.py / budget.py / transport.py in this directory are
  byte-copies of main at the time of the last refresh (see git log for
  docs/console/py/checks.py). Re-copy them when the pipeline changes;
  verify with diff.
- MAX_SCAN_PAGES is capped at 1 here to respect GitHub's unauthenticated
  budget (60 req/hour per visitor). The CLI scans deeper.
- Live discover mirrors taken/discover.py but sequential and budget-capped:
  2 labels x 1 search page each, verify up to 3 candidates (~9 requests
  each). Scoring logic is the same (maintainer replied +3, updated in
  last 7 days +2, repo pushed in last 7 days +1).
- The file cache is disabled; there is no persistent disk in the page.
- Output streams (#220): pyconsole.js calls start_command() and then
  next_chunk() until it is done, handing control back to the browser in
  between, so a scan's verdict lines paint as each check finishes. Each
  chunk runs at most one issue check. run_command() returns the same
  chunks joined, for tests and callers that want the whole text.
- checks.py is a byte-copy of taken/checks.py, so it does
  `from taken import budget, transport` and
  `from taken.verdict import ...`. There is no taken package in the
  browser; this module synthesizes one (below) whose path is this
  directory, so taken.budget and taken.transport resolve to the vendored
  budget.py / transport.py. The synthesized package also carries
  __version__: transport.py reads it at import time.
"""

import importlib
import json
import os
import re
import sys
import types
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

# checks.py is a byte-copy of taken/checks.py, so it does
# `from taken import budget, transport` and
# `from taken.verdict import ...`, but there is no taken package in the
# Pyodide filesystem (only these flat vendored files). Synthesize a taken
# package pointing at this directory before loading checks, so taken.budget /
# taken.transport / taken.verdict resolve to the vendored budget.py /
# transport.py / verdict.py. importlib is used instead of plain imports
# because the loading must happen after this block (ruff E402).
_taken_pkg = types.ModuleType("taken")
_taken_pkg.__path__ = [os.path.dirname(os.path.abspath(__file__))]
# transport.py does `from taken import __version__` at import time. The real
# package reads the version from the installed distribution metadata; the
# synthesized package must carry the value directly. Keep it in sync with
# pyproject.toml, like the `taken --version` string below.
_taken_pkg.__version__ = "0.9.3"
sys.modules["taken"] = _taken_pkg

checks = importlib.import_module("checks")
_verdict = importlib.import_module("taken.verdict")
GO = _verdict.GO
decide = _verdict.decide

URL_RE = re.compile(r"^https?://github\.com/([^/\s]+)/([^/\s]+)/issues/(\d+)/?$")
SHORT_RE = re.compile(r"^([^/\s#]+)/([^/\s#]+)#(\d+)$")
PATH_RE = re.compile(r"^([^/\s]+)/([^/\s]+)/issues/(\d+)/?$")
REPO_RE = re.compile(r"^([^/\s#]+)/([^/\s#]+)$")

# Web console default: 5 issues per repo scan (each issue costs ~8 API
# requests; visitors get 60/hour unauthenticated). --limit can raise it
# to 10.
WEB_SCAN_DEFAULT = 5
WEB_SCAN_MAX = 10

# Rough request costs used for the pre-run budget note (#221): one issue
# check, and one discover candidate (the check plus its comments for the
# engagement score). Discover's label searches use GitHub's separate search
# bucket, so they don't count against the core budget.
WEB_CHECK_COST = 8
WEB_DISCOVER_COST = 9

# The visitor's core request budget, as GitHub last reported it (#221).
# Every API response carries X-RateLimit-* headers, which GitHub exposes to
# CORS, so this follows the real per-IP budget, other tabs included. None
# until GitHub has answered once.
_budget = {"limit": None, "remaining": None, "reset": None}

CLI_HINT = (
    "For deeper scans, use the CLI with your own login (5,000/hour): "
    "gh auth login, then uvx --from taken-gh taken owner/repo#123."
)


def _rate_from_headers(get_header):
    """{limit, remaining, reset} from X-RateLimit-* headers, or None if absent."""
    try:
        return {
            "limit": int(get_header("X-RateLimit-Limit")),
            "remaining": int(get_header("X-RateLimit-Remaining")),
            "reset": int(get_header("X-RateLimit-Reset")),
        }
    except Exception:  # the meter is optional; never break a check
        return None


def _http_get(url):
    """Synchronous GET via XHR. Returns (status, text, rate).

    rate is the response's X-RateLimit-* values (see _rate_from_headers).
    Synchronous XHR is deprecated but still works in every major browser,
    and it is the only way to keep taken's synchronous pipeline 100%
    unmodified in Pyodide.
    """
    from js import XMLHttpRequest

    xhr = XMLHttpRequest.new()
    xhr.open("GET", url, False)
    xhr.setRequestHeader("Accept", "application/vnd.github+json")
    xhr.send()
    return xhr.status, xhr.responseText, _rate_from_headers(xhr.getResponseHeader)


def _now():
    return datetime.now(timezone.utc).timestamp()


def _current_budget():
    """The last reported budget; full again once its reset time has passed."""
    reset = _budget["reset"]
    if reset is not None and _budget["limit"] is not None and reset <= _now():
        return {"limit": _budget["limit"], "remaining": _budget["limit"], "reset": None}
    return dict(_budget)


def _resets_in():
    """' (resets in N min)', or '' when the reset time is unknown."""
    reset = _current_budget()["reset"]
    if reset is None:
        return ""
    minutes = max(1, -(-int(reset - _now()) // 60))
    return f" (resets in {minutes} min)"


def budget_state():
    """The meter's numbers as JSON, for pyconsole.js to show under the terminal."""
    return json.dumps(_current_budget())


def refresh_budget():
    """Fill the meter from GET /rate_limit, which GitHub doesn't count."""
    try:
        status, text, _rate = _http_get("https://api.github.com/rate_limit")
        if status == 200:
            core = json.loads(text)["resources"]["core"]
            _budget.update(
                limit=int(core["limit"]),
                remaining=int(core["remaining"]),
                reset=int(core["reset"]),
            )
    except Exception:  # the meter is optional; never break page load
        pass
    return budget_state()


def _web_gh_api(endpoint, params=None):
    url = "https://api.github.com/" + endpoint.lstrip("/")
    if params:
        url += "?" + urlencode(params)
    status, text, rate = _http_get(url)
    # Search responses report the small search bucket, not the core budget.
    if rate is not None and not endpoint.lstrip("/").startswith("search/"):
        _budget.update(rate)
    if status == 200:
        try:
            return json.loads(text)
        except (ValueError, RecursionError):
            # A proxy or captive portal page, or a body nested too deep to
            # decode: fail like any other bad response, not with a traceback.
            raise checks.TakenError(f"GitHub API response for {endpoint} was not JSON") from None
    if status == 404:
        raise checks.NotFoundError(f"not found: {endpoint}")
    if status == 403:
        raise checks.TakenError(
            "GitHub API rate limit reached (60/hour for visitors without login)"
            f"{_resets_in()}. {CLI_HINT}"
        )
    raise checks.TakenError(f"GitHub API returned HTTP {status} for {endpoint}")


def _budget_note(cost, smaller=None):
    """A note when a run may not fit the remaining budget, else ''.

    The run goes ahead either way: the cost is an upper bound (early stop
    often spends less), and the note lets the visitor decide.
    """
    remaining = _current_budget()["remaining"]
    if remaining is None or cost <= remaining:
        return ""
    if remaining == 0:
        return (
            f"note: the 60/hour visitor budget is spent{_resets_in()}, "
            f"so this run will likely fail. {CLI_HINT}"
        )
    note = (
        f"note: this run may need about {cost} requests and {remaining} are left"
        f"{_resets_in()}; running it anyway."
    )
    if smaller:
        note += f" To stay inside the budget, try {smaller}."
    return note


def _with_note(note, output):
    # A rate-limit error already says when the budget resets and where to go.
    if not note or CLI_HINT in output:
        return output
    return f"{note}\n\n{output}"


checks.gh_api = _web_gh_api
checks._CACHE_ENABLED = False
checks.MAX_SCAN_PAGES = 1


def format_human(findings, verdict, reasons):
    """Same human output as the CLI (copied from taken/cli.py)."""
    issue = findings["issue"]
    health = findings["repo_health"]
    policy = findings["ai_policy"]
    # Stages skipped by the cheapest-decisive-first early stop (#125) are
    # reported as not checked, never as observed facts.
    skipped = set(findings.get("stages_skipped") or [])
    not_checked = "not checked (verdict already decided)"
    lines = [
        f"taken? {findings['target']}",
        f"verdict: {verdict}",
        "",
        f'  issue: {issue["state"]}, "{issue["title"]}"',
        f"         {issue['url']} ({issue['comment_count']} comments)",
    ]
    if "timeline" in skipped:
        lines.append(f"  linked PRs: {not_checked}")
    elif findings["linked_prs"]:
        for pr in findings["linked_prs"]:
            if pr["state"] == "open":
                status = "open"
            elif pr["merged"]:
                status = "merged"
            else:
                status = "closed"
            lines.append(f'  linked PR: #{pr["number"]} "{pr["title"]}" ({status})')
            lines.append(f"             {pr['url']}")
    else:
        lines.append("  linked PRs: none found in timeline")
    if issue["assignees"]:
        lines.append(f"  assignees: {', '.join(issue['assignees'])}")
    else:
        lines.append("  assignees: none")
    if "claimants" in skipped:
        lines.append(f"  claimants: {not_checked}")
    elif findings["claimants"]:
        for hit in findings["claimants"]:
            lines.append(
                f'  claimant: {hit["author"]} on {hit["date"]} (matched "{hit["pattern"]}")'
            )
            lines.append(f'            "{hit["snippet"]}"')
    else:
        lines.append("  claimants: none found in comments")
    if "ai_policy" in skipped:
        lines.append(f"  AI policy: {not_checked}")
    elif policy["source"]:
        lines.append(f"  AI policy: {policy['verdict']} ({policy['source']})")
        if policy["snippet"]:
            lines.append(f'             "{policy["snippet"]}"')
    else:
        lines.append("  AI policy: none found (no CONTRIBUTING file)")
    if "repo_health" in skipped:
        lines.append(f"  repo health: {not_checked}")
    else:
        lines.append(
            f"  repo health: pushed {health['pushed_at'] or 'unknown'}, "
            f"{health['recent_merges']} PRs merged in last 30 days, "
            f"{health['contributors']} contributors in last 90 days"
        )
    friendly = checks.friendly_labels(findings)
    if friendly:
        lines.append(f"  first-time friendly: {', '.join(friendly)}")
    welcoming = checks.welcoming_signals(findings)
    if welcoming:
        lines.append(f"  welcoming: {', '.join(welcoming)}")
    milestone = checks.milestone_summary(findings)
    if milestone:
        lines.append(f"  milestone: {milestone}")
    lines.append("")
    lines.append("why:")
    for reason in reasons:
        lines.append(f"  - {reason}")
    return "\n".join(lines)


HELP = """usage: taken [owner/repo#123 | issue URL | owner/repo] [--me login] [--limit N]

This console runs taken's real Python code in your browser (Pyodide),
doing live checks against GitHub's public API. No login, nothing installed.

  taken owner/repo#123
  taken https://github.com/owner/repo/issues/123
  taken owner/repo#123 --me mylogin   (ignore your own comments)
  taken owner/repo                (scan open issues, recommend GO ones)
  taken owner/repo --limit 3 --label "good first issue"

  taken --discover --limit 3   (live search + full verification)
  taken --discover --language python --min-contributors 3

offline (no API calls):
  taken --version
  clear

Repo scans check each issue live (~8 API requests each). Visitors get
60 requests/hour, so scans default to 5 issues (max 10). The line under
the console shows how much of the hour's budget is used. A scan prints
each verdict as soon as its check finishes; Ctrl-C stops a scan or
discover before the next issue."""

# Web live discover: 2 labels x 1 search page each, verify up to 3
# candidates (~9 requests each). ~30 requests total, inside the 60/hour
# visitor budget. Scoring mirrors taken/discover.py.
WEB_DISCOVER_LABELS = ["good first issue", "help wanted"]
WEB_DISCOVER_PER_LABEL = 5
WEB_DISCOVER_DEFAULT = 3
WEB_DISCOVER_MAX = 5


def _days_ago(iso_ts):
    try:
        dt = datetime.fromisoformat((iso_ts or "").replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - dt).days)


# Mirrors taken/discover.py::MAINTAINER_ASSOCIATIONS: only these comment
# author_associations count as maintainer engagement.
MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def _maintainer_comment(comment, issue_author_id, me_id):
    """True when a comment counts as maintainer engagement."""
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


def _maintainer_engaged(issue, comments, me=None):
    """A maintainer (OWNER/MEMBER/COLLABORATOR), not the author, bot, or --me, commented."""
    issue_author_id = issue.get("author_id")
    if issue_author_id is None and issue.get("author"):
        return False
    me_id = checks._parse_me_id(me)
    return any(_maintainer_comment(comment, issue_author_id, me_id) for comment in comments)


def _score_candidate(findings, updated_at, engaged, milestone=None):
    """Same explainable score as taken/discover.py.

    `milestone` is the search item's milestone; an open one scores +1.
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


def _checking(index, total):
    """The progress line for check `index` of `total`, None past the last one."""
    return f"checking {index} of {total}..." if index <= total else None


def _drain(chunks):
    """The whole text of a run, from its (lines, progress) chunks."""
    return "\n".join(line for lines, _progress in chunks for line in lines)


def run_discover_web(limit, language, label, min_contributors, me):
    """Live candidate discovery: search GitHub, verify each, rank GO ones."""
    return _drain(_discover_chunks(limit, language, label, min_contributors, me))


def _discover_chunks(limit, language, label, min_contributors, me):
    """Yield (lines, progress) chunks for run_discover_web.

    Ranking needs every candidate, so the lines all come in the last chunk;
    before each candidate's check, a chunk with no lines names it.
    """
    updated_after = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    labels = [label] if label else WEB_DISCOVER_LABELS
    candidates, seen = [], set()
    search_errors = []
    searched = 0
    for lab in labels:
        query = f'is:open is:issue no:assignee label:"{lab}" updated:>={updated_after}'
        if language:
            query += f" language:{language}"
        try:
            items = checks.search_issues(query, per_page=WEB_DISCOVER_PER_LABEL)
        except checks.TakenError as exc:
            # Record and continue: one failed label search must not abandon
            # the candidates already gathered (mirrors the engine's #162
            # partial-results fallback in taken/discover.py). On the
            # 60 req/hr visitor budget a rate-limited search is the expected
            # failure mode, not a corner case.
            search_errors.append((lab, str(exc)))
            continue
        searched += 1
        for item in items:
            url = (item.get("repository_url") or "").rstrip("/").split("/")
            if len(url) < 2:
                continue
            owner, repo = url[-2], url[-1]
            key = (owner, repo, item.get("number"))
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                (
                    owner,
                    repo,
                    item.get("number"),
                    item.get("updated_at") or "",
                    item.get("milestone"),
                )
            )
            if len(candidates) >= limit:
                break
        if len(candidates) >= limit:
            break
    if not candidates and search_errors and not searched:
        # Every label search failed: total failure stays an error, never a
        # silent empty success.
        yield [f"error: live discover failed: {search_errors[0][1]}"], None
        return
    ranked = []
    try:
        me_id = checks.resolve_me_id(me) if (me is not None and candidates) else None
    except checks.TakenError as exc:
        yield [f"error: live discover failed: {exc}"], None
        return
    for index, (owner, repo, number, updated_at, milestone) in enumerate(candidates, 1):
        yield [], _checking(index, len(candidates))
        try:
            findings = checks.run_checks(owner, repo, number, me=me_id)
        except checks.TakenError:
            continue  # fail-closed per issue; keep scanning the rest
        verdict, _reasons = decide(findings)
        if verdict != GO:
            continue
        if (findings["repo_health"].get("contributors") or 0) < min_contributors:
            continue
        try:
            # Truncation here only affects engagement scoring, not the verdict.
            comments, _ = checks.fetch_comments(owner, repo, number)
        except checks.TakenError:
            comments = []
        engaged = _maintainer_engaged(findings["issue"], comments, me=me_id)
        points, why = _score_candidate(findings, updated_at, engaged, milestone)
        markers = "".join(
            f" [{m}]" for m in checks.friendly_labels(findings) + checks.welcoming_signals(findings)
        )
        summary = checks.milestone_summary(findings)
        if summary:
            markers += f" [milestone: {summary}]"
        ranked.append((points, updated_at, f"{owner}/{repo}#{number}", why, markers))
    if not ranked:
        out = "no GO candidates found live. Try again later or widen with --language/--label."
        yield [out, *_search_error_notes(search_errors)], None
        return
    ranked.sort(key=lambda r: (r[0], r[1]), reverse=True)
    lines = [
        "taken? --discover",
        "live search + full verification, ranked by maintainer responsiveness.",
        "",
    ]
    for points, _updated_at, target, why, markers in ranked:
        lines.append(f"{points:3}  {target}  {'; '.join(why)}{markers}")
    lines.append("")
    lines.append(f"{len(ranked)} GO candidate(s). Only GO verdicts are ranked.")
    lines.extend(_search_error_notes(search_errors))
    yield lines, None


def _search_error_notes(search_errors):
    """One output line per failed label search, [] when none failed."""
    return [
        f'note: search for label "{lab}" failed ({err}); showing partial results.'
        for lab, err in search_errors
    ]


def _parse_target(text):
    text = text.strip()
    for pattern in (URL_RE, SHORT_RE, PATH_RE):
        match = pattern.match(text)
        if match:
            owner, repo, number = match.groups()
            return ("issue", owner, repo, int(number))
    match = REPO_RE.match(text)
    if match:
        owner, repo = match.groups()
        return ("repo", owner, repo)
    return None


def run_repo_scan(owner, repo, limit, label, me):
    """Scan a repo's open issues and recommend the GO ones."""
    return _drain(_scan_chunks(owner, repo, limit, label, me))


def _scan_chunks(owner, repo, limit, label, me):
    """Yield (lines, progress) chunks for run_repo_scan, one per checked issue.

    progress names the check that runs when the next chunk is pulled, so the
    console can show it while that check blocks; None once nothing is left.
    """
    try:
        issues = checks.list_open_issues(owner, repo, limit=limit, label=label)
        me_id = checks.resolve_me_id(me) if (me is not None and issues) else None
    except checks.TakenError as exc:
        yield [f"error: {owner}/{repo}: {exc}"], None
        return
    if not issues:
        yield [f"note: {owner}/{repo}: no open issues found"], None
        return
    total = len(issues)
    yield (
        [f"taken? {owner}/{repo}  (scanning {total} most recently updated open issues)", ""],
        _checking(1, total),
    )
    gos = []
    for index, item in enumerate(issues, 1):
        number = item["number"]
        try:
            # The listing already fetched this issue: reuse it instead of
            # refetching per issue (issue #211).
            findings = checks.run_checks(owner, repo, number, me=me_id, payload=item)
        except checks.TakenError as exc:
            yield [f"ERROR   {owner}/{repo}#{number}  {exc}"], _checking(index + 1, total)
            continue
        verdict, reasons = decide(findings)
        first = reasons[0] if reasons else ""
        if verdict == "GO":
            gos.append((f"{owner}/{repo}#{number}", checks.friendly_labels(findings)))
        yield [f"{verdict:7} {owner}/{repo}#{number}  {first}"], _checking(index + 1, total)
    if gos:
        # First-time-friendly issues first: the safest ones to adopt.
        gos.sort(key=lambda item: (not item[1], item[0]))
        noun = "candidate" if len(gos) == 1 else "candidates"
        parts = [f"{target} ({', '.join(labels)})" if labels else target for target, labels in gos]
        yield ["", f"{len(gos)} GO {noun}: " + ", ".join(parts)], None
    else:
        yield ["", "no GO candidates in this scan."], None


def _check_chunks(owner, repo, number, me):
    """Yield the one chunk of a single issue check."""
    try:
        findings = checks.run_checks(owner, repo, number, me=me)
    except checks.TakenError as e:
        yield [f"error: {e}"], None
        return
    verdict, reasons = decide(findings)
    yield [format_human(findings, verdict, reasons)], None


def run_command(line):
    """Run one console line; return the text to print."""
    note, kind, args = _plan(line)
    if kind == "text":
        return args[0]
    if kind == "scan":
        output = run_repo_scan(*args)
    elif kind == "discover":
        output = run_discover_web(*args)
    else:
        output = _drain(_check_chunks(*args))
    return _with_note(note, output)


# The command pyconsole.js is pulling chunks from, or None (#220).
_active = None


def start_command(line):
    """Start one console line; pyconsole.js then pulls its output with next_chunk()."""
    global _active
    stop_command()
    note, kind, args = _plan(line)
    if kind == "text":
        chunks = iter([([args[0]], None)])
    elif kind == "scan":
        chunks = _scan_chunks(*args)
    elif kind == "discover":
        chunks = _discover_chunks(*args)
    else:
        chunks = _check_chunks(*args)
    _active = _noted(note, chunks)


def _noted(note, chunks):
    """Put the pre-run note in front of the first chunk.

    A result that comes in one piece gets _with_note as before, so a
    rate-limit error is not printed under a note that says the same. A
    scan or discover can't know that yet, so its note goes out first.
    """
    first = True
    for lines, progress in chunks:
        if first and note:
            lines = [note, "", *lines] if progress else [_with_note(note, "\n".join(lines))]
        first = False
        yield lines, progress


def next_chunk():
    """The next piece of output as JSON: {lines, progress, done}.

    Running it may check one issue. progress, when set, is the line to show
    while the next call runs; done means the command has finished.
    """
    global _active
    if _active is None:
        return json.dumps({"lines": [], "progress": None, "done": True})
    try:
        lines, progress = next(_active)
    except StopIteration:
        _active = None
        return json.dumps({"lines": [], "progress": None, "done": True})
    except Exception:
        _active = None
        raise
    return json.dumps({"lines": lines, "progress": progress, "done": False})


def stop_command():
    """Drop the running command (Ctrl-C); no more checks run for it."""
    global _active
    if _active is not None:
        _active.close()
        _active = None


def _plan(line):
    """(note, kind, args) for one console line.

    kind is "text" (args holds the finished text), "scan", "discover" or
    "check" (args are the matching run function's arguments).
    """
    line = line.strip()
    if not line:
        return "", "text", ("",)
    low = line.lower()
    if low in ("taken --help", "help"):
        return "", "text", (HELP,)
    if low == "taken --version":
        return (
            "",
            "text",
            ("taken 0.9.3 (Pyodide build: taken's real Python code, running in your browser)",),
        )
    if low.startswith("taken --discover"):
        discover_rest = low[len("taken --discover") :].strip()
        dlimit = WEB_DISCOVER_DEFAULT
        dlimit_match = re.search(r"--limit\s+(\d+)", discover_rest)
        if dlimit_match:
            dlimit = min(int(dlimit_match.group(1)), WEB_DISCOVER_MAX)
        dlang = None
        dlang_match = re.search(r"--language\s+(\S+)", discover_rest)
        if dlang_match:
            dlang = dlang_match.group(1)
        dlabel = None
        dlabel_match = re.search(r'--label\s+"([^"]+)"|--label\s+(\S+)', discover_rest)
        if dlabel_match:
            dlabel = dlabel_match.group(1) or dlabel_match.group(2)
        dcontributors = 0
        dcontributors_match = re.search(r"--min-contributors\s+(\d+)", discover_rest)
        if dcontributors_match:
            dcontributors = int(dcontributors_match.group(1))
        dme = None
        dme_match = re.search(r"--me\s+(\S+)", discover_rest)
        if dme_match:
            dme = dme_match.group(1)
        remaining = _current_budget()["remaining"] or 0
        dfit = remaining // WEB_DISCOVER_COST
        note = _budget_note(
            dlimit * WEB_DISCOVER_COST, f"--limit {dfit}" if 1 <= dfit < dlimit else None
        )
        return note, "discover", (dlimit, dlang, dlabel, dcontributors, dme)
    m = re.match(r"^taken\s+(.+)$", line, re.I)
    if not m:
        return "", "text", ('unknown command. Try "taken --help".',)
    rest = m.group(1).strip()
    me = None
    me_match = re.search(r"--me\s+(\S+)", rest, re.I)
    if me_match:
        me = me_match.group(1)
        rest = re.sub(r"--me\s+\S+", "", rest, flags=re.I).strip()
    limit = WEB_SCAN_DEFAULT
    limit_match = re.search(r"--limit\s+(\d+)", rest, re.I)
    if limit_match:
        limit = min(int(limit_match.group(1)), WEB_SCAN_MAX)
        rest = re.sub(r"--limit\s+\d+", "", rest, flags=re.I).strip()
    label = None
    label_match = re.search(r'--label\s+"([^"]+)"|--label\s+(\S+)', rest, re.I)
    if label_match:
        label = label_match.group(1) or label_match.group(2)
        rest = re.sub(r'--label\s+("[^"]+"|\S+)', "", rest, flags=re.I).strip()
    target = _parse_target(rest)
    if not target:
        return (
            "",
            "text",
            ("need an issue target: taken owner/repo#123 (or taken owner/repo to scan)",),
        )
    if target[0] == "repo":
        _, owner, repo = target
        # One request lists the issues, then each one is checked.
        remaining = _current_budget()["remaining"] or 0
        fit = (remaining - 1) // WEB_CHECK_COST
        note = _budget_note(
            1 + limit * WEB_CHECK_COST, f"--limit {fit}" if 1 <= fit < limit else None
        )
        return note, "scan", (owner, repo, limit, label, me)
    _, owner, repo, number = target
    return _budget_note(WEB_CHECK_COST), "check", (owner, repo, number, me)
