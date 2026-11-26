"""NPI check digits and the NPPES absence checker (no network: httpx MockTransport)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from seeds.npi import (
    CacheMiss,
    NppesChecker,
    NppesUnavailable,
    is_valid_npi,
    make_npi,
    npi_check_digit,
)


def test_cms_worked_example() -> None:
    # CMS NPIcheckdigit.pdf: base 123456789 -> check digit 3.
    assert npi_check_digit("123456789") == 3
    assert make_npi("123456789") == "1234567893"
    assert is_valid_npi("1234567893")
    assert not is_valid_npi("1234567890")
    assert not is_valid_npi("123456789")
    assert not is_valid_npi("12345678a3")


def checker(
    tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response], **kw: object
) -> tuple[NppesChecker, list[float]]:
    sleeps: list[float] = []
    client = httpx.Client(transport=httpx.MockTransport(handler))
    c = NppesChecker(
        tmp_path / "cache.json",
        client=client,
        sleep=sleeps.append,
        clock=lambda: 0.0,
        **kw,  # type: ignore[arg-type]
    )
    return c, sleeps


def test_absent_and_existing_numbers_are_cached(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["version"] == "2.1"
        number = request.url.params["number"]
        seen.append(number)
        if number == "1234567893":
            return httpx.Response(200, json={"result_count": 1, "results": [{"number": number}]})
        return httpx.Response(200, json={"result_count": 0, "results": []})

    sleeps: list[float] = []
    client = httpx.Client(
        transport=httpx.MockTransport(handler), headers={"User-Agent": "creddesk-test"}
    )
    c = NppesChecker(tmp_path / "cache.json", client=client, sleep=sleeps.append, clock=lambda: 0.0)
    absent = make_npi("100000000")
    assert c.status(absent) == "absent"
    assert c.status("1234567893") == "exists"
    assert c.status(absent) == "absent"  # cached
    assert seen == [absent, "1234567893"]
    c.save()
    saved = json.loads((tmp_path / "cache.json").read_text(encoding="utf-8"))
    assert saved["checked"][absent]["exists"] is False
    assert saved["checked"]["1234567893"]["exists"] is True

    offline = NppesChecker(tmp_path / "cache.json", offline=True)
    assert offline.status("1234567893") == "exists"
    with pytest.raises(CacheMiss):
        offline.status(make_npi("100000001"))


def test_unknown_answers_are_retried_never_counted_as_absent(tmp_path: Path) -> None:
    responses = iter(
        [
            httpx.Response(429),
            httpx.Response(200, text="<html>busy</html>"),
            httpx.Response(200, json={"result_count": 0, "results": []}),
        ]
    )
    c, sleeps = checker(tmp_path, lambda request: next(responses))
    assert c.status(make_npi("100000000")) == "absent"
    assert c.lookups == 3
    assert len(sleeps) >= 2


def test_gives_up_after_repeated_failures(tmp_path: Path) -> None:
    c, _ = checker(tmp_path, lambda request: httpx.Response(503))
    with pytest.raises(NppesUnavailable, match="HTTP 503"):
        c.status(make_npi("100000000"))


def test_invalid_request_raises(tmp_path: Path) -> None:
    error = {"Errors": [{"description": "NPI must be 10 digits", "field": "number"}]}
    c, _ = checker(tmp_path, lambda request: httpx.Response(200, json=error))
    with pytest.raises(ValueError, match="rejected"):
        c.status(make_npi("100000000"))


def test_rejects_invalid_npis_before_any_request(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    c, _ = checker(tmp_path, handler)
    with pytest.raises(ValueError, match="valid NPI"):
        c.status("1234567890")


def test_throttles_to_one_request_per_interval(tmp_path: Path) -> None:
    times = iter([0.0, 0.2, 0.2])  # 1st request at 0.0; 2nd asks at 0.2, then records 0.2
    sleeps: list[float] = []
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"result_count": 0, "results": []})
        )
    )
    c = NppesChecker(
        tmp_path / "c.json", client=client, sleep=sleeps.append, clock=lambda: next(times)
    )
    c.status(make_npi("100000000"))
    c.status(make_npi("100000001"))
    assert sleeps == [pytest.approx(0.8)]


def test_default_client_sends_a_generic_user_agent() -> None:
    c = NppesChecker(Path("unused.json"), offline=True)
    assert c._client_or_new().headers["User-Agent"] == "creddesk-synthetic-seeder/1.0"
