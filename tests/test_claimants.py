"""Tests for claimant-pattern matching and AI policy classification."""

import pytest

from taken.checks import CLAIMANT_PATTERNS, classify_policy, find_claimant_hits


def make_comment(body, author="someone", author_id=101):
    user = {"login": author}
    if author_id is not None:
        user["id"] = author_id
    return {
        "user": user,
        "body": body,
        "created_at": "2026-09-20T10:00:00Z",
        "html_url": "https://github.com/octo/repo/issues/1#issuecomment-1",
    }


@pytest.mark.parametrize("phrase", CLAIMANT_PATTERNS)
def test_each_pattern_matches(phrase):
    hits = find_claimant_hits([make_comment(f"Hi! {phrase}, thanks!")])
    assert len(hits) == 1
    assert hits[0]["author"] == "someone"
    assert hits[0]["pattern"] == phrase


def test_matching_is_case_insensitive():
    hits = find_claimant_hits([make_comment("I'd LIKE to TAKE this one on, please.")])
    assert len(hits) == 1
    assert hits[0]["pattern"] == "i'd like to take"


def test_plain_comment_is_not_a_claim():
    hits = find_claimant_hits(
        [make_comment("I reproduced this locally; the trace points at the parser.")]
    )
    assert hits == []


def test_bot_reminder_is_not_a_claim_but_the_same_text_from_a_human_is():
    body = "Comment below if you are still working on this issue."
    comments = [
        make_comment(body, author="github-actions[bot]", author_id=42),
        make_comment(body, author="alice", author_id=99),
    ]
    assert [hit["author"] for hit in find_claimant_hits(comments)] == ["alice"]
    assert find_claimant_hits(comments, me=99) == []


def test_me_filtering_skips_own_comments():
    comments = [make_comment("Hi, I'd like to take this one on.", author="RogueAlg0", author_id=42)]
    assert find_claimant_hits(comments, me=42) == []
    assert find_claimant_hits(comments, me="42") == []
    assert len(find_claimant_hits(comments)) == 1


def test_me_filtering_survives_rename_and_rejects_recycled_login():
    renamed = [make_comment("Hi, I'd like to take this one on.", author="NewName", author_id=42)]
    recycled = [make_comment("Hi, I'd like to take this one on.", author="RogueAlg0", author_id=99)]
    legacy = [make_comment("Hi, I'd like to take this one on.", author="RogueAlg0", author_id=None)]
    # Same numeric ID under a new login is still skipped (same person).
    assert find_claimant_hits(renamed, me=42) == []
    # Same old login under a different numeric ID is not skipped (two people).
    recycled_hits = find_claimant_hits(recycled, me=42)
    assert len(recycled_hits) == 1
    assert recycled_hits[0]["author_id"] == 99
    # Pre-change comment without an ID is unresolvable: never matches by login.
    legacy_hits = find_claimant_hits(legacy, me="RogueAlg0")
    assert len(legacy_hits) == 1
    assert legacy_hits[0]["author_id"] is None
    assert find_claimant_hits(legacy, me=42) == legacy_hits


def test_resolve_me_id_uses_memoized_auth_identity_and_handles_missing_user(monkeypatch):
    from taken import checks

    monkeypatch.setattr(checks, "_IDENTITY", 42)
    monkeypatch.setattr(checks, "_IDENTITY_LOGIN", "roguealg0")
    monkeypatch.setattr(checks, "_IDENTITY_FETCHED", True)
    monkeypatch.setattr(checks, "_IDENTITY_FETCHED_AT", None)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("gh_api should not be called when auth identity matches")

    monkeypatch.setattr(checks, "gh_api", fail_if_called)
    assert checks.resolve_me_id("RogueAlg0") == 42
    assert checks.resolve_me_id("42") == 42
    assert checks.resolve_me_id("../evil") is None

    def missing_user(endpoint, params=None):
        raise checks.NotFoundError(endpoint)

    monkeypatch.setattr(checks, "gh_api", missing_user)
    assert checks.resolve_me_id("renamed-away") is None


def test_resolve_me_id_returns_none_for_bot_login_without_raising(monkeypatch):
    from taken import checks

    monkeypatch.setattr(checks, "_IDENTITY", None)
    monkeypatch.setattr(checks, "_IDENTITY_LOGIN", None)
    monkeypatch.setattr(checks, "_IDENTITY_FETCHED", False)

    def fake_gh_api(endpoint, params=None):
        if endpoint == "repos/o/r/issues/1/comments":
            return [make_comment("I would like to work on this", author="alice", author_id=77)]
        raise AssertionError(f"unexpected endpoint call: {endpoint}")

    monkeypatch.setattr(checks, "gh_api", fake_gh_api)
    assert checks.resolve_me_id("dependabot[bot]") is None
    assert checks.resolve_me_id("github-actions[bot]") is None
    hits, _, _ = checks.check_claimants("o", "r", 1, me="dependabot[bot]")
    assert len(hits) == 1
    assert hits[0]["author"] == "alice"


def test_snippet_is_trimmed_and_single_line():
    hits = find_claimant_hits([make_comment("please assign\nthis to me " + "x" * 300)])
    assert "\n" not in hits[0]["snippet"]
    assert len(hits[0]["snippet"]) <= 160


def test_policy_ban_detected():
    verdict, snippet = classify_policy("This project does not accept AI-generated contributions.")
    assert verdict == "ban"
    assert snippet != ""


def test_policy_disclosure_detected():
    verdict, _ = classify_policy("Please disclose AI assistance with an Assisted-by trailer.")
    assert verdict == "disclosure-required"


def test_policy_security_disclosure_is_not_ai_disclosure():
    text = "Please disclose security vulnerabilities by email, not in public issues."
    assert classify_policy(text) == ("none-found", "")


def test_policy_ai_disclosure_found_after_security_disclosure():
    ai_line = "Disclose any use of AI tools in the pull request."
    text = f"Please disclose security vulnerabilities by email.\n\n{ai_line}\n"
    assert classify_policy(text) == ("disclosure-required", ai_line)


def test_policy_none_found():
    verdict, snippet = classify_policy("Be kind. Write tests. Update the docs.")
    assert verdict == "none-found"
    assert snippet == ""


def test_policy_ban_wins_over_disclosure():
    text = "We do not accept AI-generated contributions per the Generative AI Policy."
    verdict, _ = classify_policy(text)
    assert verdict == "ban"


def test_policy_generative_ai_without_disclosure_is_none_found():
    assert classify_policy("Generative AI tools are welcome here.") == ("none-found", "")
    assert classify_policy("This project was built without generative AI.") == ("none-found", "")


def test_policy_generative_ai_with_disclosure_wording_detected():
    disclose_line = "Please disclose any generative AI use in your PR."
    assert classify_policy(disclose_line) == ("disclosure-required", disclose_line)
    declare_line = "Generative AI assistance must be declared."
    assert classify_policy(declare_line) == ("disclosure-required", declare_line)
    label_line = "Generative AI contributions must be labeled."
    assert classify_policy(label_line) == ("disclosure-required", label_line)
