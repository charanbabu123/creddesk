"""Deterministic reply policy checks (SPEC §14 "Policy"), run on every reply before any mode is
final: no outcome or timeline promises, no other practitioner's data, no echoed PII, no verbatim
internal documents. Returns rule names; any violation downgrades the mode (policies.py)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from app.guardrails.redaction import find_pii

_PROMISES = [
    re.compile(
        r"\b(will|shall|is going to|are going to)\s+(definitely\s+|certainly\s+)?be\s+"
        r"(approved|accepted|credentialed|enrolled|in[- ]network|effective|completed|done)\b",
        re.I,
    ),
    re.compile(r"\b(guarantee|guaranteed|promise|assure you)\b", re.I),
    re.compile(
        r"\b(by|before|no later than)\s+(monday|tuesday|wednesday|thursday|friday|saturday|"
        r"sunday|tomorrow|next week|the end of (the|this) (week|month))\b",
        re.I,
    ),
    re.compile(
        r"\bwithin\s+(\d+|a few|one|two|three|several)\s+(business\s+)?(days?|weeks?|hours?)\b",
        re.I,
    ),
]
_NPI = re.compile(r"(?<!\d)\d{10}(?!\d)")
_APP = re.compile(r"\bAPP-\d{3,9}\b", re.I)
_WORD = re.compile(r"[a-z0-9']+")
NGRAM = 12  # a run of 12 identical words from an internal document counts as verbatim


@dataclass
class PolicyReport:
    violations: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations


def _ngrams(text: str, n: int = NGRAM) -> set[tuple[str, ...]]:
    words = _WORD.findall(text.lower())
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


def check_reply(
    text: str,
    *,
    allowed_identifiers: Iterable[str] = (),
    internal_texts: Iterable[str] = (),
) -> PolicyReport:
    report = PolicyReport()
    if any(p.search(text) for p in _PROMISES):
        report.violations.append("promise")
    allowed = {a.upper() for a in allowed_identifiers}
    seen = {m.group(0) for m in _NPI.finditer(text)} | {
        m.group(0).upper() for m in _APP.finditer(text)
    }
    if seen - allowed:
        report.violations.append("other_practitioner_data")
    if find_pii(text):
        report.violations.append("echoed_pii")
    reply_grams = _ngrams(text)
    if reply_grams and any(reply_grams & _ngrams(doc) for doc in internal_texts):
        report.violations.append("verbatim_internal")
    return report
