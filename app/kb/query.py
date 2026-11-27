"""Conservative query preprocessing (plan D5).

- Unicode NFKC, invisible characters removed, whitespace collapsed, length capped.
- PII is redacted *before* the query is embedded, logged or traced (CLAUDE.md rule 3).
- Exact identifiers are detected (acronyms such as CAQH or DEA, codes such as UPL-102, and
  application status names) so keyword search can match them exactly, including the ones English
  full-text search drops as stopwords (state codes like OR or IN, the DO degree).
- Live, account-specific questions ("where is my application", an NPI or an application id) are
  flagged: they need authorized tools after identity verification, never KB retrieval.
- Injection signals are reported for the caller's policy; the query text is never rewritten by an
  LLM here (query rewriting and decomposition are off by default, see config/retrieval.yaml).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from app.guardrails.injection import InjectionScan
from app.guardrails.injection import scan as scan_injection
from app.guardrails.redaction import redact
from app.kb.normalize import clean_text

MAX_QUERY_CHARS = 1000
# C0 control characters (except tab and newline) and DEL: Postgres rejects NUL in text, and none of
# them carry meaning in a question.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Status names from the mock credentialing world (kb_internal/status_glossary.md, SPEC §5).
STATUS_NAMES = (
    "draft", "missing information", "missing_information", "submitted", "in verification",
    "in_verification", "committee review", "committee_review", "approved", "effective", "denied",
    "withdrawn",
)  # fmt: skip
_ACRONYM = re.compile(r"\b[A-Z]{2,6}\b")
_CODE = re.compile(r"\b[A-Z]{2,5}-\d{2,5}\b")
_NOT_IDENTIFIERS = frozenset({"I", "A", "OK", "HI", "PS", "FYI", "ASAP", "THE", "AND", "PLEASE"})
_STATUS = re.compile(
    r"\b(" + "|".join(re.escape(s).replace("_", "[_ ]") for s in STATUS_NAMES) + r")\b",
    re.IGNORECASE,
)
_LIVE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("npi", re.compile(r"\b\d{10}\b")),
    ("application_id", re.compile(r"\bAPP-\d{4,}\b", re.IGNORECASE)),
    (
        "my_application",
        re.compile(
            r"\b(my|our|his|her|their|dr\.?\s+\w+'s)\s+(application|credentialing|enrollment|"
            r"file|status|request)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "where_is",
        re.compile(
            r"\b(where|what)\s+(is|does|'s)\s+(my|our|the)\s+(application|status|credentialing)",
            re.IGNORECASE,
        ),
    ),
    (
        "which_items_for_me",
        re.compile(r"\b(what|which)\b[^.?]{0,30}\b(am i|are we|do i|do we)\s+missing\b", re.I),
    ),
    (
        "someone_else",
        re.compile(
            r"\b(status|application|file|credentialing)\s+(of|for|on)\s+([Dd]r\.?\s+)?"
            r"[A-Z][a-z]+\s+[A-Z][a-z]+",
        ),
    ),
]


@dataclass(frozen=True)
class PreparedQuery:
    text: str
    original_chars: int
    truncated: bool
    pii_kinds: list[str]
    identifiers: list[str]
    live_signals: list[str]
    injection: InjectionScan = field(default_factory=InjectionScan)

    @property
    def needs_live_data(self) -> bool:
        return bool(self.live_signals)

    @property
    def query_hash(self) -> str:
        return hashlib.sha256(self.text.lower().encode()).hexdigest()[:16]

    @property
    def keyword_identifiers(self) -> list[str]:
        """Identifier tokens safe to place in a `simple` tsquery (letters, digits, hyphen)."""
        out: list[str] = []
        for ident in self.identifiers:
            token = ident.lower().replace("_", " ")
            out.extend(t for t in re.split(r"[^a-z0-9-]+", token) if t)
        return sorted(set(out))


def prepare_query(raw: str, *, max_chars: int = MAX_QUERY_CHARS) -> PreparedQuery:
    cleaned = " ".join(clean_text(_CONTROL.sub(" ", raw)).split())
    truncated = len(cleaned) > max_chars
    cleaned = cleaned[:max_chars]
    redaction = redact(cleaned)
    text = redaction.text
    identifiers: list[str] = []
    for match in _CODE.finditer(text):
        identifiers.append(match.group(0))
    for match in _ACRONYM.finditer(text):
        token = match.group(0)
        if token not in _NOT_IDENTIFIERS and not token.startswith("REDACTED"):
            identifiers.append(token)
    for match in _STATUS.finditer(text):
        identifiers.append(match.group(0).lower().replace(" ", "_"))
    live = [name for name, pattern in _LIVE_PATTERNS if pattern.search(cleaned)]
    return PreparedQuery(
        text=text,
        original_chars=len(raw),
        truncated=truncated,
        pii_kinds=[str(k) for k in redaction.kinds],
        identifiers=list(dict.fromkeys(identifiers)),
        live_signals=live,
        injection=scan_injection(text),
    )
