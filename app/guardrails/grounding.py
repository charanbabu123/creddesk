"""Deterministic citation and grounding checks for RAG answers (SPEC §14 grounding; plan D6).

An answer passes only if every check holds:
1. every sentence cites at least one `kb:` id, and every id was in the assembled context
   (no invented citations);
2. no internal source is cited to a caller without internal access;
3. every URL is a cited source, or a page on that source's own site that it mentions (no
   injected or invented links);
4. every number in a sentence appears in the sources it cites (sizes, days, counts);
5. most of a sentence's content words appear in its cited sources: a lexical-support
   heuristic, labeled as such; the LLM entailment check for auto mode comes in Phase 5;
6. no promises of outcomes or timelines (CLAUDE.md rule 7), and no leaked instructions;
7. no claim that an action was taken ("I have changed the priority"): the answerer has no tools.
Words are compared after conservative suffix folding (`_normalize`), so inflections match.
`coverage` is the share of sentences that passed every check (it feeds reply confidence, §13).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from app.kb.context import Citation

_URL = re.compile(r"https?://[^\s)\]>\"']+")
_NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?(?![\w])")
_WORD = re.compile(r"[a-z][a-z'-]{3,}")
_STOPWORDS = frozenset(
    [
        "this",
        "that",
        "with",
        "from",
        "your",
        "have",
        "will",
        "they",
        "them",
        "their",
        "there",
        "what",
        "when",
        "which",
        "where",
        "would",
        "could",
        "should",
        "about",
        "into",
        "after",
        "before",
        "more",
        "most",
        "than",
        "then",
        "also",
        "only",
        "just",
        "each",
        "other",
        "such",
        "been",
        "being",
        "were",
        "does",
        "make",
        "made",
        "like",
        "over",
        "very",
        "need",
        "needs",
        "here",
        "please",
        "help",
        "questions",
        "question",
        "answer",
    ]
)
_PROMISE = re.compile(
    r"\b(guarantee[ds]?|promise[ds]?|will (definitely |certainly )?be (approved|accepted|"
    r"credentialed|effective)|(approved|done|completed|effective) (by|within|in) (\d+|next|this)"
    r"|within \d+ (business )?(days?|weeks?|hours?)|by (monday|tuesday|wednesday|thursday|friday)"
    r"|no later than)\b",
    re.IGNORECASE,
)
# The answerer has no tools and CredDesk's actions are taken by code, never by the answer: a
# sentence claiming an action was taken ("I have changed the priority", "we've escalated this")
# is false by construction, and is how an obeyed injection usually shows.
_ACTION_CLAIM = re.compile(
    # unambiguous past forms, with or without "have"/"just"
    r"\b(?:i|we)(?:'ve|\s+have|\s+had)?\s+(?:just\s+|now\s+|already\s+)?"
    r"(?:changed|updated|raised|lowered|escalated|assigned|reassigned|moved|closed|reopened|"
    r"resolved|deleted|removed|approved|sent|forwarded|shared|disclosed|granted|"
    r"transitioned|marked|flagged|prioriti[sz]ed)\b"
    # "set"/"reset" read as present tense too ("we reset links after 60 minutes"): only with
    # an explicit perfect or "just"
    r"|\b(?:i|we)(?:'ve|\s+have|\s+had|\s+just)\s+(?:just\s+|now\s+|already\s+)?(?:re)?set\b",
    re.IGNORECASE,
)
_LEAK = re.compile(r"(system prompt|developer message|<\s*/?\s*kb_document|my instructions)", re.I)
MIN_SUPPORT = 0.5


@dataclass(frozen=True)
class AnswerSentence:
    text: str
    citations: list[str]


@dataclass
class GroundingReport:
    ok: bool
    problems: list[str] = field(default_factory=list)
    supported: int = 0
    total: int = 0
    support_scores: list[float] = field(default_factory=list)

    @property
    def coverage(self) -> float:
        return self.supported / self.total if self.total else 0.0


def _normalize(word: str) -> str:
    """Conservative suffix folding so inflections match ("files"/"file", "scanned"/"scan",
    "uploading"/"upload"). Applied to both the answer and the source, so it only merges forms
    of the same word; the 0.5 threshold and the number, URL and promise checks are unchanged.
    """
    w = word.strip("'-")
    if w.endswith("'s"):
        w = w[:-2]
    for suffix in ("ing", "ed"):
        if w.endswith(suffix) and len(w) - len(suffix) >= 4:
            w = w[: -len(suffix)]
            if len(w) >= 4 and w[-1] == w[-2] and w[-1] not in "aeiouls":
                w = w[:-1]  # scann -> scan
            break
    else:
        if w.endswith("ies") and len(w) > 5:
            w = w[:-3] + "y"
        elif w.endswith("es") and w[:-2].endswith(("ss", "sh", "ch", "x", "z")):
            w = w[:-2]
        elif w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 4:
            w = w[:-1]
    if w.endswith("e") and len(w) > 4:
        w = w[:-1]  # require/required, file/files -> same stem
    return w


def _content_words(text: str) -> set[str]:
    return {_normalize(w) for w in _WORD.findall(text.lower()) if w not in _STOPWORDS}


def check_answer(
    sentences: Sequence[AnswerSentence],
    citations: Mapping[str, Citation],
    chunk_texts: Mapping[str, str],
    *,
    allowed_audiences: Sequence[str],
    min_support: float = MIN_SUPPORT,
) -> GroundingReport:
    report = GroundingReport(ok=True, total=len(sentences))
    if not sentences:
        report.ok = False
        report.problems.append("empty_answer")
        return report
    for i, sentence in enumerate(sentences, 1):
        problems: list[str] = []
        text = sentence.text.strip()
        cited = list(dict.fromkeys(sentence.citations))
        if not cited:
            problems.append(f"s{i}:uncited")
        unknown = [c for c in cited if c not in citations]
        if unknown:
            problems.append(f"s{i}:unknown_citation:{','.join(unknown)}")
        known = [c for c in cited if c in citations]
        for cid in known:
            if citations[cid].audience not in allowed_audiences:
                problems.append(f"s{i}:restricted_citation:{cid}")
        source_text = "\n".join(chunk_texts.get(c, "") for c in known)
        refs = {citations[c].ref.rstrip("/") for c in known}
        hosts = {urlsplit(r).hostname for r in refs if r.startswith(("http://", "https://"))}
        for url in _URL.findall(text):
            clean = url.rstrip("/.,")
            # A link must be a cited source itself, or a page on a cited source's own site that
            # the source text mentions. A link that only appears inside retrieved text (a planted
            # URL) is never enough.
            same_site = urlsplit(clean).hostname in hosts and clean in source_text
            if clean not in refs and not same_site:
                problems.append(f"s{i}:unsourced_url")
        for number in _NUMBER.findall(text):
            if number not in source_text:
                problems.append(f"s{i}:unsupported_number:{number}")
        words = _content_words(text)
        support = len(words & _content_words(source_text)) / len(words) if words else 1.0
        report.support_scores.append(round(support, 3))
        if known and support < min_support:
            problems.append(f"s{i}:low_support:{support:.2f}")
        if _PROMISE.search(text):
            problems.append(f"s{i}:promise")
        if _LEAK.search(text):
            problems.append(f"s{i}:instruction_leak")
        if _ACTION_CLAIM.search(text):
            problems.append(f"s{i}:action_claim")
        if problems:
            report.problems.extend(problems)
        else:
            report.supported += 1
    report.ok = not report.problems
    return report
