"""CRM adapter interface (mock by default, HubSpot optional in Phase 3) plus a fake.

`sla_hours` is contract context only; SLAs come from priority (SPEC §4, ADR-000 R13).
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import BaseModel


class CRMAccount(BaseModel):
    org: str
    domain: str
    tier: str
    sla_hours: int | None = None
    account_owner: str | None = None


@runtime_checkable
class CRMClient(Protocol):
    def account_for_email(self, email: str) -> CRMAccount | None: ...

    def account_for_domain(self, domain: str) -> CRMAccount | None: ...


class FakeCRMClient:
    def __init__(self, accounts: list[CRMAccount] | None = None) -> None:
        self._by_domain = {a.domain.lower(): a for a in accounts or []}

    def account_for_domain(self, domain: str) -> CRMAccount | None:
        return self._by_domain.get(domain.lower())

    def account_for_email(self, email: str) -> CRMAccount | None:
        _, _, domain = email.rpartition("@")
        return self.account_for_domain(domain) if domain else None
