"""Deterministic identifier extraction from (redacted) ticket text: NPI, application id and a
practitioner name. Used for tool arguments so the LLM never chooses whose record is read."""

from __future__ import annotations

import re

_NPI = re.compile(r"(?<![\d-])([12]\d{9})(?![\d-])")
_APP = re.compile(r"\b(APP-\d{3,9})\b", re.I)
_NAME_WORD = r"[A-Z][a-zA-Z'-]+"
_DR_NAME = re.compile(rf"\b(?:Dr\.?|Doctor)\s+({_NAME_WORD}(?:\s+{_NAME_WORD}){{1,2}})")
_ABOUT_NAME = re.compile(
    rf"\b(?:about|for|regarding|practitioner)\s+({_NAME_WORD}\s+{_NAME_WORD})\b(?!\s+(?:Health|Medical|Clinic|Partners|Group))"
)


def extract_identifiers(text: str) -> dict[str, str | None]:
    npi = _NPI.search(text)
    app = _APP.search(text)
    name = _DR_NAME.search(text) or _ABOUT_NAME.search(text)
    return {
        "npi": npi.group(1) if npi else None,
        "application_id": app.group(1).upper() if app else None,
        "practitioner_name": name.group(1).strip() if name else None,
    }
