# taken?

[![PyPI](https://img.shields.io/pypi/v/taken-gh?cacheSeconds=3600)](https://pypi.org/project/taken-gh/)
[![npm](https://img.shields.io/npm/v/taken-gh?cacheSeconds=3600)](https://www.npmjs.com/package/taken-gh)
[![CI](https://github.com/RogueAlg0/taken/actions/workflows/ci.yml/badge.svg)](https://github.com/RogueAlg0/taken/actions)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/RogueAlg0/taken/badge)](https://scorecard.dev/viewer/?uri=github.com/RogueAlg0/taken)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/14960/badge)](https://www.bestpractices.dev/projects/14960)
[![SonarCloud Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=RogueAlg0_taken&metric=alert_status)](https://sonarcloud.io/project/overview?id=RogueAlg0_taken)
[![License: MIT](https://img.shields.io/github/license/RogueAlg0/taken)](LICENSE)
[![Python](https://img.shields.io/badge/python-%3E%3D3.10-blue)](https://pypi.org/project/taken-gh/)
[![MCP Registry](https://img.shields.io/badge/MCP%20Registry-io.github.RogueAlg0%2Ftaken-blue)](https://registry.modelcontextprotocol.io)

<!-- mcp-name: io.github.RogueAlg0/taken -->

`taken?` answers one question before you volunteer for a GitHub issue: is it
already taken?

In plain terms, it checks an issue before you start work: is it still open to
contributions, is anyone already on it, and is the repo responsive enough that
your PR will get reviewed.

Try it without installing anything: the [live console](https://roguealg0.github.io/taken/console/)
runs the real checks in your browser.

The catch it was built for: GitHub shows "linked a pull request" events in the
issue timeline, but never in the comments. You can read every comment on an
issue and still miss that someone already opened a PR for it. `taken?` checks
the timeline, scans comments for people claiming the work, looks at assignees,
reads CONTRIBUTING.md for AI contribution policies, and checks whether the
repo is still active. Then it gives a verdict, GO, TAKEN, or CAUTION, with the
evidence cited.

## Requirements

- Python 3.10 or newer
- GitHub authentication, one of:
  - a token in `GH_TOKEN` (or `GITHUB_TOKEN`), which suits CI, containers and
    MCP hosts; public repositories need no extra scopes
  - the [GitHub CLI](https://cli.github.com/) (`gh`), logged in with
    `gh auth login`

A token in the environment wins over the `gh` login, as it does in `gh`
itself. `taken?` sends it only to `api.github.com`, keeps it in memory, and
never logs it or writes it to disk. Without one, API calls go through `gh` and
`taken?` does not see your token, except with `--persistent-session`. Either
way it only reads: it never writes anything to GitHub.

The `GITHUB_TOKEN` of a GitHub Actions job works, but it does not belong to a
user, so `taken?` treats that run as anonymous: smaller scans and no response
cache. Use a personal access token in `GH_TOKEN` to get the full limits.

## Install

    uv tool install taken-gh

Or with pipx:

    pipx install taken-gh

Then:

    taken owner/repo#123

A full issue URL works too:

    taken https://github.com/owner/repo/issues/123

## The verdict

TAKEN wins over CAUTION, which wins over GO.

- TAKEN: the issue is closed, an open PR links to it, or someone is assigned.
- CAUTION: a comment says someone wants it (soft claim, they may have moved
  on), a linked PR was merged but the issue is still open, the repo has an AI
  policy to respect, the repo looks inactive, or a beginner-friendly label
  sits alongside a long discussion thread or a design-level label (worth
  skimming before you start).
- GO: none of the above.

The claimant scan skips logins ending in `[bot]` so automated reminders
cannot count as claims. It looks for phrases in other comments and prints
the evidence so you can judge for yourself.

Exit codes: 0 means GO, 1 means TAKEN, 2 means CAUTION, 3 means something
broke (bad target or flag, no authentication, API error).

A pull request number is an invalid issue target: it returns an error
(exit 3 in the CLI), without a contribution verdict.

## Examples

An issue with a PR already fixing it:

    $ taken Exodus-Privacy/exodus#300
    taken? Exodus-Privacy/exodus#300
    verdict: TAKEN
      ...
      why:
        - open PR #700 already covers this: https://github.com/Exodus-Privacy/exodus/pull/700

An issue someone is already assigned to:

    $ taken chahe-dridi/vscode-agent-bell#200
    taken? chahe-dridi/vscode-agent-bell#200
    verdict: TAKEN
      ...
      why:
        - assigned to: dk5488

A clean issue, with your own volunteering comment filtered out:

    $ taken snowflakedb/snowflake-cli#3145 --me RogueAlg0
    taken? snowflakedb/snowflake-cli#3145
    verdict: GO
      ...
      why:
        - no linked PRs, no assignees, no claimants, repo is active

## Useful flags

- `--json`: print the full findings as JSON instead of the human summary
- `--me LOGIN`: ignore your own comments when scanning for claimants
- `--no-cache`: bypass the one-hour API response cache
- `--utc`: show absolute times, such as a rate limit reset, in UTC instead of
  your local timezone (`--json` output always carries an explicit offset)
- `--rest`: force the REST fetch path (the default is GraphQL for logged-in users)
- `--health`: maintainer report for one repo instead of a contributor verdict

`taken --help` lists everything.

Health reports warn when either the issue listing or the PR listing reaches
its scan cap. With `--health --json`, `truncated` describes the issue listing
and `pr_scan_truncated` describes the PR listing; stale PR counts may be
incomplete when the latter is true.

## Batch mode and repo scans

Give `taken` several targets and it prints one verdict line per target:

    taken owner/repo#123 owner/repo#124 --me mylogin
    TAKEN   owner/repo#123  assigned to: dk5488
    GO      owner/repo#124  no linked PRs, no assignees, no claimants, repo is active

A bare `owner/repo` scans the repo automatically: its open issues
(most recently updated first, PRs excluded) are each checked:

    taken django/django --label "good first issue" --limit 10

API responses are cached for one hour in `~/.cache/taken`
(override with `TAKEN_CACHE_DIR`), so repeated scans stay cheap.

With a token in the environment, REST calls use an in-process HTTP client
instead of one `gh` process per call. `TAKEN_TRANSPORT=httpx` selects that
client explicitly, and `TAKEN_TRANSPORT=subprocess` goes back to `gh`. The
client preserves both JSON objects and arrays, including empty listings.
Response ETags are cached alongside either shape: after expiry, a
`304 Not Modified` reuses the cached body and refreshes its TTL.
So that a later run can revalidate them for free, entries with an ETag stay
on disk for up to seven days after they were last fetched or revalidated;
entries without one are removed after the hour. The cache therefore holds at
most one small JSON file per distinct REST request made in the last seven
days. The GraphQL modes and the subprocess transport write no ETags, so their
entries still go after the hour.

## Discover mode

`taken --discover` finds contribution candidates across GitHub: it takes raw
candidates from GitHub's issue search, runs taken's full verification on each
one, and ranks the survivors. Only GO verdicts make the list, scored on the
signal no aggregator filters on: maintainer responsiveness.

    taken --discover --language python --min-contributors 3 --limit 10
      6  octocat/hello-world#42  maintainer replied; updated 1d ago; repo pushed 0d ago
      4  octocat/other-repo#7    updated 3d ago; repo pushed 2d ago

For discovery, `--label` and `--language` reject empty values and values with leading or
trailing whitespace. Spaces inside values, such as `good first issue`, are allowed.

Each line explains its own score. An open milestone on the issue adds one
point (`milestoned: v1.0`); a closed one scores nothing and shows as
`(closed)`. Candidates are verified in parallel (8 workers by default;
`--jobs N` tunes it).

To stay inside one domain, add `--topic` with a GitHub topic:

    taken --discover --topic game --label "good first issue"

GitHub's issue search ignores `topic:`, so discover first searches
repositories carrying the topic (with `--language` when given), keeps 20, then
searches their issues. Without `--label`, or with `good first issue` or
`help wanted`, only repos with open issues under that label count, the ones
with the most open `help wanted` issues first; with any other label, the most
starred repos come first. That is one repository search plus two issue
searches, paced like every other search. The topic is matched in lowercase,
like GitHub does.

For logged-in users (`gh auth login` or a user token), `--pool N` widens the
candidate pool beyond the default 80 (paginating search results when `N > 100`,
capped at GitHub's 1,000-result search ceiling with a warning), `--labels`
takes comma-separated labels OR'd in the search query, `--stop-after N` stops
once `N` GO candidates are ranked, and `--budget-calls N` enforces a hard API
call cap (continuing zero-cost cached candidates and returning partial ranked
results when reached). Logged-in runs also use two-phase verification in both
GraphQL and `--rest` modes (checking issue, labels, linked PRs, and claimants
before repo health and AI policy), while anonymous callers keep the
40-candidate cap and single-phase behavior. Every run reports verified count,
API calls spent (matching `budget_line()`), and GO count to stderr.

Before verifying, discover checks your rate limit. When the pool may need more
calls than you have left, it prints a warning to stderr with the estimate, the
calls left and the reset time, then runs anyway: the estimate is an upper
bound, and early stop usually spends less.

## MCP server

`taken` also ships as an MCP server, so coding agents can check issues with a
tool call instead of shelling out to the CLI. Same setup: `GH_TOKEN` in the
server's environment or a logged-in `gh`, read-only API calls either way.

    uvx --from "taken-gh[mcp]" taken-mcp

Three tools: `check_issue`, `scan_repo`, `discover_candidates`. Published in
the official [MCP Registry](https://registry.modelcontextprotocol.io) as
`io.github.RogueAlg0/taken`.

Clients that request MCP progress receive updates while `scan_repo` checks
issues and `discover_candidates` verifies candidates. The updates use the
current request's progress channel; clients that do not request progress
keep the same results. Discovery can finish before its total is reached
when the best results are already decided.

## Result completeness for machine callers

MCP `scan_repo` and `discover_candidates` responses include `truncated`,
`considered` and `returned`, even for empty results. Discovery also reports
`verified`, the number of candidates submitted for verification. `truncated`
means results may be incomplete because a listing/search/pool cap was reached,
ranking stopped early, the result limit excluded matches, or discovery had
verification/search errors. A full API page is conservatively marked limited
when exhaustion cannot be established without another request.

Counts describe observed work, not the total number of issues on GitHub.
For MCP scans, `considered` counts issues in fetched listing pages (excluding
PRs); for discovery it counts candidates admitted to the verification pool.
`returned` counts rows in `results`.

**CLI JSON migration:** `--discover --json` and bare-repository scans with
`--json` now return an object containing `results` and this metadata. Consumers
of the former array should read `payload["results"]`. Repository batches also
include `scans`, with per-repository listing counts and limits; their top-level
`considered` counts check jobs. Batches containing only explicit issue targets
keep their JSON array format. Human-readable output is unchanged. Discovery
emits its JSON object even when no candidate is returned.

## Development

    uv sync          # install dev tools (ruff, pytest)
    uv run pytest
    uv run ruff check
    uv run ruff format --check

## AI assistance

This project is built with AI assistance, and says so openly. Every
contribution is reviewed and understood by its author before it lands.

## Security

See [SECURITY.md](SECURITY.md) for the supported versions and how to report
a vulnerability. Please use private vulnerability reporting, not a public
issue.
