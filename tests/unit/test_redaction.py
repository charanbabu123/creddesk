"""Regex redaction core: the tricky-case fixture plus the `ensure_no_pii` guard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from app.guardrails.redaction import PIIDetected, ensure_no_pii, find_pii, redact

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "redaction_cases.yaml"
CASES: dict[str, Any] = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("text", CASES["survive"])
def test_ordinary_identifiers_and_dates_survive(text: str) -> None:
    result = redact(text)
    assert result.findings == (), [text[f.start : f.end] for f in result.findings]
    assert result.text == text
    assert result.phi is False


@pytest.mark.parametrize("case", CASES["catch"], ids=lambda c: c["text"][:40])
def test_pii_is_caught(case: dict[str, Any]) -> None:
    result = redact(case["text"])
    assert result.kinds == sorted(case["kinds"])
    assert result.phi is case["phi"]
    if "redacted" in case:
        assert result.text == case["redacted"]
    for finding in result.findings:
        assert case["text"][finding.start : finding.end] not in result.text


def test_redacted_text_has_nothing_left_to_find() -> None:
    for case in CASES["catch"]:
        assert find_pii(redact(case["text"]).text) == []


def test_findings_never_carry_values() -> None:
    finding = redact("SSN 900-12-3456").findings[0]
    assert set(vars(finding)) == {"kind", "start", "end"}


def test_ensure_no_pii_walks_messages_and_reports_kinds_only() -> None:
    clean = [
        {"role": "system", "content": "Write a ticket."},
        {"role": "user", "content": "NPI 1234567893"},
    ]
    ensure_no_pii(clean)
    dirty = [*clean, {"role": "user", "content": [{"type": "text", "text": "DOB: 01/02/1980"}]}]
    with pytest.raises(PIIDetected) as info:
        ensure_no_pii(dirty)
    assert info.value.kinds == ["dob"]
    assert "01/02/1980" not in str(info.value)


def test_placeholders_are_not_pii() -> None:
    ensure_no_pii("My SSN is [[SSN]] and my date of birth is [[DOB]]; patient [[PATIENT_NAME]].")
