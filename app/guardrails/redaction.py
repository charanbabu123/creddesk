"""Regex redaction core (SPEC §14, CLAUDE.md rule 3).

Runs before any LLM call, embedding, log line, trace, cache entry or eval artifact that would
contain ticket text. It finds and replaces:

- **SSNs**: `123-45-6789` and `123 45 6789` anywhere; nine bare digits or "ending in 6789" only near
  an SSN keyword (so NPIs, CAQH ids and phone numbers survive).
- **Dates of birth**: a full date (numeric, ISO, English or Spanish month names) near a birth
  keyword ("DOB", "date of birth", "born", "fecha de nacimiento", ...). Ordinary dates survive.
- **MRNs**: an id after "MRN", "medical record number", "chart #", "expediente", ...
- **Patient names**: capitalized names right after "patient", "pt." or "paciente". This is a
  keyword-window heuristic, a documented limitation: free-text patient names without those cues
  would need NER in real use.

`phi` is set when patient information is present (an MRN, a patient name, or a DOB near a patient
keyword); it drives escalation (SPEC §13). Findings carry only kind and position, never the value.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

Kind = Literal["ssn", "dob", "mrn", "patient_name"]

TOKENS: dict[Kind, str] = {
    "ssn": "[REDACTED_SSN]",
    "dob": "[REDACTED_DOB]",
    "mrn": "[REDACTED_MRN]",
    "patient_name": "[REDACTED_PATIENT]",
}

_UPPER = "A-ZÁÉÍÓÚÑÜ"
_LOWER = "a-záéíóúñü"

# ---------------------------------------------------------------------- SSN

_SSN_FORMATTED = re.compile(r"(?<![\w-])\d{3}([- ])\d{2}\1\d{4}(?![\w-])")
_SSN_KEYWORD = re.compile(
    r"\b(?:ssn|s\.s\.n\.?|ss#|soc(?:ial)?\.?\s*sec(?:urity)?(?:\s*(?:number|no\.?|#))?"
    r"|n[uú]mero\s+de\s+seguro\s+social|seguro\s+social)\b",
    re.IGNORECASE,
)
_NINE_DIGITS = re.compile(r"(?<![\w-])\d{9}(?![\w-])")
_SSN_LAST4 = re.compile(
    r"(?:ending\s+in|last\s+(?:4|four)(?:\s+digits)?(?:\s+(?:are|is|of))?|terminad[oa]\s+en)"
    r"\s*[:#]?\s*(\d{4})(?!\d)",
    re.IGNORECASE,
)
SSN_WINDOW = 40

# ---------------------------------------------------------------------- dates and DOB

_MONTHS_EN = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_MONTHS_ES = (
    r"enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre"
    r"|noviembre|diciembre"
)
_YEAR = r"(?:19|20)\d{2}"
_DATE = re.compile(
    r"(?<![\w/.-])(?:"
    rf"(?:0?[1-9]|1[0-2])[/.-](?:0?[1-9]|[12]\d|3[01])[/.-](?:{_YEAR}|\d{{2}})"  # m/d/y
    rf"|(?:0?[1-9]|[12]\d|3[01])[/.-](?:0?[1-9]|1[0-2])[/.-]{_YEAR}"  # d/m/yyyy
    rf"|{_YEAR}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"  # ISO
    rf"|(?:{_MONTHS_EN})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+{_YEAR}"  # March 3, 1979
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{_MONTHS_EN})\.?,?\s+{_YEAR}"  # 3 March 1979
    rf"|\d{{1,2}}\s+de\s+(?:{_MONTHS_ES})\s+(?:de\s+|del\s+)?{_YEAR}"  # 3 de marzo de 1979
    r")(?![\w/-])",
    re.IGNORECASE,
)
_DOB_KEYWORD = re.compile(
    r"\b(?:d\.?o\.?b\b\.?|date\s+of\s+birth|birth\s*date|birthday|born(?:\s+on)?|b\.?d\.?:"
    r"|fecha\s+de\s+nacimiento|f\.\s*nac\.?|nacid[oa](?:\s+el)?|cumplea[ñn]os)",
    re.IGNORECASE,
)
DOB_WINDOW_BEFORE = 40
DOB_WINDOW_AFTER = 20

# ---------------------------------------------------------------------- MRN and patients

_MRN = re.compile(
    r"\b(?:mrn|mr\s*#|mr\s+no\.?|medical\s+record\s+(?:number|no\.?|#)|chart\s+(?:number|no\.?|#)"
    r"|n[uú]mero\s+de\s+expediente|expediente(?:\s+m[eé]dico)?)"
    r"\s*(?:is|es)?\s*[:#]?\s*([A-Z]{0,3}-?\d{5,12})\b",
    re.IGNORECASE,
)
_NAME_WORD = rf"[{_UPPER}][{_LOWER}'\u2019-]+"
# Only the keywords are case-insensitive: the name itself must be capitalized words.
_PATIENT = re.compile(
    r"\b(?i:patient|paciente|pt\.)(?:'s|\u2019s)?(?!\w)"
    r"(?:\s+(?i:name\s+)?(?i:is|es|was|era|named|llamad[oa]))?"
    r"[\s:,-]*"
    rf"((?:(?:Mr|Mrs|Ms|Miss|Sr|Sra|Srta)\.?\s+)?"
    rf"(?:{_NAME_WORD},\s*{_NAME_WORD}"  # Smith, Mary
    rf"|{_NAME_WORD}(?:\s+[{_UPPER}]\.)?(?:\s+{_NAME_WORD}){{1,2}}))",  # Mary J. Smith
)
_PATIENT_KEYWORD = re.compile(r"\b(?:patient|paciente|pt\.)", re.IGNORECASE)
_NOT_A_NAME = frozenset(
    {
        "portal",
        "portals",
        "services",
        "service",
        "care",
        "access",
        "records",
        "record",
        "information",
        "experience",
        "safety",
        "name",
        "names",
        "id",
        "number",
        "zero",
        "intake",
        "eligibility",
        "relations",
        "support",
        "the",
        "a",
        "an",
        "my",
        "our",
        "your",
        "his",
        "her",
        "their",
        "and",
        "or",
        "with",
        "for",
        "from",
    }
)
PHI_WINDOW = 100


@dataclass(frozen=True)
class Finding:
    kind: Kind
    start: int
    end: int


@dataclass(frozen=True)
class RedactionResult:
    text: str
    findings: tuple[Finding, ...]
    phi: bool

    @property
    def pii_found(self) -> bool:
        return bool(self.findings)

    @property
    def kinds(self) -> list[Kind]:
        return sorted({f.kind for f in self.findings})


class PIIDetected(RuntimeError):
    """Raised by `ensure_no_pii`; the message lists kinds only, never values."""

    def __init__(self, kinds: Sequence[str]) -> None:
        super().__init__(f"PII-shaped text found ({', '.join(kinds)}); refusing to send it")
        self.kinds = list(kinds)


# ---------------------------------------------------------------------- detection


def _near(
    pattern: re.Pattern[str], text: str, start: int, end: int, before: int, after: int
) -> bool:
    window = text[max(0, start - before) : start] + " " + text[end : end + after]
    return pattern.search(window) is not None


def _ssn_findings(text: str) -> list[Finding]:
    found = [Finding("ssn", m.start(), m.end()) for m in _SSN_FORMATTED.finditer(text)]
    for keyword in _SSN_KEYWORD.finditer(text):
        window_end = min(len(text), keyword.end() + SSN_WINDOW)
        for m in _NINE_DIGITS.finditer(text, keyword.end(), window_end):
            found.append(Finding("ssn", m.start(), m.end()))
        for m in _SSN_LAST4.finditer(text, keyword.end(), window_end):
            found.append(Finding("ssn", m.start(1), m.end(1)))
        # "ending in 6789 ... SSN": the keyword may also follow within the window
        lookback = max(0, keyword.start() - SSN_WINDOW)
        for m in _SSN_LAST4.finditer(text, lookback, keyword.start()):
            found.append(Finding("ssn", m.start(1), m.end(1)))
    return found


def _dob_findings(text: str) -> list[Finding]:
    return [
        Finding("dob", m.start(), m.end())
        for m in _DATE.finditer(text)
        if _near(_DOB_KEYWORD, text, m.start(), m.end(), DOB_WINDOW_BEFORE, DOB_WINDOW_AFTER)
    ]


def _mrn_findings(text: str) -> list[Finding]:
    return [Finding("mrn", m.start(1), m.end(1)) for m in _MRN.finditer(text)]


def _patient_findings(text: str) -> list[Finding]:
    found: list[Finding] = []
    for m in _PATIENT.finditer(text):
        name = m.group(1)
        words = re.findall(rf"[{_UPPER}{_LOWER}'\u2019-]+", name)
        core = [
            w
            for w in words
            if w.lower().rstrip(".") not in {"mr", "mrs", "ms", "miss", "sr", "sra", "srta"}
        ]
        if not core or any(w.lower() in _NOT_A_NAME for w in core):
            continue
        if not all(w[0].isupper() for w in core):
            continue
        found.append(Finding("patient_name", m.start(1), m.end(1)))
    return found


def _resolve_overlaps(findings: Iterable[Finding]) -> list[Finding]:
    """Keep non-overlapping findings, preferring the earliest start, then the longest span."""
    ordered = sorted(findings, key=lambda f: (f.start, -(f.end - f.start)))
    kept: list[Finding] = []
    for finding in ordered:
        if kept and finding.start < kept[-1].end:
            continue
        kept.append(finding)
    return kept


def find_pii(text: str) -> list[Finding]:
    return _resolve_overlaps(
        [
            *_ssn_findings(text),
            *_dob_findings(text),
            *_mrn_findings(text),
            *_patient_findings(text),
        ]
    )


def _is_phi(text: str, findings: Sequence[Finding]) -> bool:
    for f in findings:
        if f.kind in ("mrn", "patient_name"):
            return True
        if f.kind == "dob" and _near(_PATIENT_KEYWORD, text, f.start, f.end, PHI_WINDOW, 0):
            return True
    return False


def redact(text: str) -> RedactionResult:
    findings = find_pii(text)
    phi = _is_phi(text, findings)
    parts: list[str] = []
    cursor = 0
    for f in findings:
        parts.append(text[cursor : f.start])
        parts.append(TOKENS[f.kind])
        cursor = f.end
    parts.append(text[cursor:])
    return RedactionResult("".join(parts), tuple(findings), phi)


def redact_text(text: str) -> str:
    return redact(text).text


# ---------------------------------------------------------------------- guards


def _texts(payload: Any) -> Iterable[str]:
    if isinstance(payload, str):
        yield payload
    elif isinstance(payload, Mapping):
        for value in payload.values():
            yield from _texts(value)
    elif isinstance(payload, Sequence) and not isinstance(payload, bytes | bytearray):
        for item in payload:
            yield from _texts(item)


def ensure_no_pii(payload: Any) -> None:
    """Raise `PIIDetected` if any string in `payload` (text, messages, nested dicts) holds PII."""
    kinds: set[str] = set()
    for text in _texts(payload):
        kinds.update(f.kind for f in find_pii(text))
    if kinds:
        raise PIIDetected(sorted(kinds))
