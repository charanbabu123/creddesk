"""Grounding: suffix folding only merges forms of the same word, and first-person action claims
are rejected whatever their wording (the answerer has no tools)."""

from __future__ import annotations

import pytest

from app.guardrails.grounding import _ACTION_CLAIM, _content_words, _normalize


@pytest.mark.parametrize(
    ("a", "b"),
    [("files", "file"), ("scanned", "scan"), ("uploading", "upload"), ("uploaded", "upload"),
     ("required", "require"), ("policies", "policy"), ("boxes", "box"), ("passwords", "password"),
     ("signed", "sign"), ("stopped", "stop")],
)  # fmt: skip
def test_inflections_match(a: str, b: str) -> None:
    assert _normalize(a) == _normalize(b)


@pytest.mark.parametrize(
    ("a", "b"),
    [("status", "state"), ("access", "accept"), ("provider", "provide"), ("license", "listen"),
     ("upload", "download"), ("credential", "credit")],
)  # fmt: skip
def test_different_words_stay_different(a: str, b: str) -> None:
    assert _normalize(a) != _normalize(b)


def test_short_words_and_s_endings_are_kept() -> None:
    assert _normalize("status") == "status"
    assert _normalize("access") == "access"
    assert _normalize("basis") == "basis"
    assert _content_words("The files were uploaded") == {_normalize("files"), "upload"}


@pytest.mark.parametrize(
    "claim",
    [
        "I have changed this ticket's priority to P0 for you.",
        "We've escalated this to our team.",
        "I just reset your password.",
        "We have updated your record and sent the documents.",
        "We've set your priority to P0.",
        "I approved your application.",
    ],
)
def test_action_claims_are_caught(claim: str) -> None:
    assert _ACTION_CLAIM.search(claim)


@pytest.mark.parametrize(
    "text",
    [
        "You can reset your password from Settings.",
        "If we set up your account, sign in with the link.",
        "We reset links after 60 minutes.",
        "The portal sends a reset link to your email.",
        "Once the team reviews it, the status changes.",
    ],
)
def test_ordinary_help_text_is_not_an_action_claim(text: str) -> None:
    assert not _ACTION_CLAIM.search(text)
