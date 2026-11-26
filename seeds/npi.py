"""Synthetic NPIs that are confirmed absent from the public NPPES registry (SPEC §7.1).

Check digit (CMS): Luhn over the 9-digit base with the 80840 prefix, i.e. double every other
digit starting from the rightmost base digit, add the constant 24, check = (10 - sum % 10) % 10.
https://www.cms.gov/Regulations-and-Guidance/Administrative-Simplification/NationalProvIdentStand/Downloads/NPIcheckdigit.pdf

NPPES NPI Registry API v2.1: `GET https://npiregistry.cms.hhs.gov/api/?version=2.1&number=<npi>`
(https://npiregistry.cms.hhs.gov/api-page, parameters at https://npiregistry.cms.hhs.gov/demo-api).
Observed responses: `{"result_count": 0, "results": []}` = absent; `result_count >= 1` = exists;
an `Errors` array = invalid request. Anything else (non-JSON, 429, 5xx, timeout) is unknown and is
retried, never counted as absent. No rate limit is documented; we send at most 1 request per
second with a generic User-Agent and cache every answer in `seeds/nppes_cache.json` (committed,
public data), so the world rebuilds offline and tests never touch the network. Only synthetic NPIs
are sent.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

import httpx

from app.core.backoff import full_jitter

NPPES_URL = "https://npiregistry.cms.hhs.gov/api/"
NPPES_VERSION = "2.1"
CACHE_PATH = Path(__file__).resolve().parent / "nppes_cache.json"
USER_AGENT = "creddesk-synthetic-seeder/1.0"
MAX_ATTEMPTS = 4

NpiStatus = Literal["absent", "exists"]


def npi_check_digit(base9: str) -> int:
    if len(base9) != 9 or not base9.isdigit():
        raise ValueError("an NPI base is 9 digits")
    total = 24  # the 80840 prefix
    for position, char in enumerate(reversed(base9)):
        digit = int(char)
        if position % 2 == 0:  # rightmost base digit and every other one
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return (10 - total % 10) % 10


def is_valid_npi(npi: str) -> bool:
    return len(npi) == 10 and npi.isdigit() and npi_check_digit(npi[:9]) == int(npi[9])


def make_npi(base9: str) -> str:
    return f"{base9}{npi_check_digit(base9)}"


class NppesUnavailable(RuntimeError):
    pass


class CacheMiss(LookupError):
    pass


class NpiChecker(Protocol):
    def status(self, npi: str) -> NpiStatus: ...


class AllAbsentChecker:
    """For tests with seeds other than the committed one: treats every NPI as absent."""

    def status(self, npi: str) -> NpiStatus:
        return "absent"


class NppesChecker:
    def __init__(
        self,
        cache_path: Path = CACHE_PATH,
        *,
        offline: bool = False,
        client: httpx.Client | None = None,
        min_interval_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cache_path = cache_path
        self.offline = offline
        self._client = client
        self.min_interval_s = min_interval_s
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self.lookups = 0
        self._cache: dict[str, dict[str, object]] = {}
        if cache_path.is_file():
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            self._cache = dict(data.get("checked", {}))
        self._dirty = False

    # ------------------------------------------------------------------ public

    def status(self, npi: str) -> NpiStatus:
        if not is_valid_npi(npi):
            raise ValueError("not a valid NPI")
        cached = self._cache.get(npi)
        if cached is not None:
            return "exists" if cached.get("exists") else "absent"
        if self.offline:
            raise CacheMiss(f"NPI {npi} is not in {self.cache_path.name} and lookups are off")
        exists = self._lookup(npi)
        self._cache[npi] = {
            "exists": exists,
            "checked_at": datetime.now(UTC).date().isoformat(),
        }
        self._dirty = True
        return "exists" if exists else "absent"

    def save(self) -> None:
        if not self._dirty:
            return
        payload = {
            "source": f"NPPES NPI Registry API v{NPPES_VERSION} (public); synthetic NPIs only",
            "checked": dict(sorted(self._cache.items())),
        }
        self.cache_path.write_text(
            json.dumps(payload, indent=1) + "\n", encoding="utf-8", newline="\n"
        )
        self._dirty = False

    # ------------------------------------------------------------------ network

    def _client_or_new(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT})
        return self._client

    def _throttle(self) -> None:
        if self._last_request is not None:
            wait = self.min_interval_s - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def _lookup(self, npi: str) -> bool:
        client = self._client_or_new()
        last_problem = "no attempt"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._throttle()
            self.lookups += 1
            try:
                response = client.get(NPPES_URL, params={"version": NPPES_VERSION, "number": npi})
            except httpx.HTTPError as exc:
                last_problem = type(exc).__name__
            else:
                verdict = _parse(response)
                if isinstance(verdict, bool):
                    return verdict
                last_problem = verdict
            self._sleep(full_jitter(attempt, base_s=2.0, cap_s=30.0) + 1.0)
        raise NppesUnavailable(f"NPPES lookup failed after {MAX_ATTEMPTS} attempts: {last_problem}")


def _parse(response: httpx.Response) -> bool | str:
    """True = exists, False = absent, a string = unknown (the reason)."""
    if response.status_code != 200:
        return f"HTTP {response.status_code}"
    try:
        data = response.json()
    except ValueError:
        return "non-JSON response"
    if not isinstance(data, dict):
        return "unexpected JSON"
    if "Errors" in data:
        raise ValueError(f"NPPES rejected the request: {data['Errors']!r}")
    count = data.get("result_count")
    results = data.get("results")
    if count == 0 and results == []:
        return False
    if isinstance(count, int) and count >= 1:
        return True
    return "unexpected response shape"
