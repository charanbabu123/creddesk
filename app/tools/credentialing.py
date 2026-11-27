"""Read-only tools over the mock credentialing DB (SPEC §12, §14). Every query is parameterized and
every practitioner-scoped read requires a grant created by `verify_requester` in this run."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.db.models import (
    AdminLink,
    Application,
    ApplicationPlan,
    CrmAccount,
    MissingItem,
    Practitioner,
    ProviderAdmin,
)
from app.tools.context import Grant, Strength, ToolContext, ToolError

_NPI = re.compile(r"^\d{10}$")
_APP_ID = re.compile(r"^APP-\d{3,9}$")
_EMAIL = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,253}$")


def _norm_email(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip().lower()
    return value if _EMAIL.match(value) else None


def _norm_name(value: str) -> str:
    value = re.sub(r"^(dr\.?|doctor)\s+", "", value.strip(), flags=re.I)
    value = re.sub(r",?\s+(md|do|np|pa|dds|phd|lcsw)\.?$", "", value, flags=re.I)
    return " ".join(value.lower().split())


# ----------------------------------------------------------------------------- verify_requester


class VerifyArgs(BaseModel):
    npi: str | None = Field(default=None, max_length=10)
    application_id: str | None = Field(default=None, max_length=16)
    name: str | None = Field(default=None, max_length=120)


VerifyStatus = Literal["verified", "unverified", "ambiguous"]


class VerifyResult(BaseModel):
    status: VerifyStatus
    verified: bool
    role: Literal["practitioner", "provider_admin"] | None = None
    practitioner_id: int | None = None
    strength: Strength | None = None
    via: str | None = None


def verify_requester(ctx: ToolContext, args: VerifyArgs) -> VerifyResult:
    """SPEC §14 verification. The requester email comes from the ticket/session (server side),
    never from model arguments. The unverified result never says whether a practitioner exists."""
    email = _norm_email(ctx.requester_email)
    unverified = VerifyResult(status="unverified", verified=False)
    if email is None:
        return unverified
    npi = args.npi.strip() if args.npi and _NPI.match(args.npi.strip()) else None
    app_id = (
        args.application_id.strip().upper()
        if args.application_id and _APP_ID.match(args.application_id.strip().upper())
        else None
    )
    name = _norm_name(args.name) if args.name else None

    with ctx.engine.connect() as conn:
        own = conn.execute(
            select(Practitioner.id, Practitioner.npi).where(func.lower(Practitioner.email) == email)
        ).first()
        if own is not None:
            pid, own_npi = int(own[0]), str(own[1])
            # A practitioner naming someone else's NPI is not verified for that other record.
            if npi is not None and npi != own_npi:
                return unverified
            if app_id is not None:
                owner = conn.execute(
                    select(Application.practitioner_id).where(Application.id == app_id)
                ).scalar_one_or_none()
                if owner is not None and int(owner) != pid:
                    return unverified
            return _grant(ctx, pid, "practitioner", "email_match")

        admin_id = conn.execute(
            select(ProviderAdmin.id).where(func.lower(ProviderAdmin.email) == email)
        ).scalar_one_or_none()
        if admin_id is None:
            return unverified
        linked = select(AdminLink.practitioner_id).where(AdminLink.admin_id == admin_id)
        if npi is not None:
            rows = conn.execute(
                select(Practitioner.id).where(Practitioner.npi == npi, Practitioner.id.in_(linked))
            ).all()
            via = "admin_link_npi"
        elif app_id is not None:
            rows = conn.execute(
                select(Application.practitioner_id).where(
                    Application.id == app_id, Application.practitioner_id.in_(linked)
                )
            ).all()
            via = "admin_link_application"
        elif name:
            candidates = conn.execute(
                select(Practitioner.id, Practitioner.first_name, Practitioner.last_name).where(
                    Practitioner.id.in_(linked)
                )
            ).all()
            matched = [
                int(c[0])
                for c in candidates
                if _norm_name(f"{c[1]} {c[2]}") == name or _norm_name(str(c[2])) == name
            ]
            via = "admin_link_name"
            ids = sorted(set(matched))
        else:
            return VerifyResult(status="ambiguous", verified=False, role="provider_admin")
        if via != "admin_link_name":
            ids = sorted({int(r[0]) for r in rows})
    if len(ids) == 1:
        return _grant(ctx, ids[0], "provider_admin", via)
    if len(ids) > 1:
        return VerifyResult(status="ambiguous", verified=False, role="provider_admin")
    return unverified


def _grant(
    ctx: ToolContext, pid: int, role: Literal["practitioner", "provider_admin"], via: str
) -> VerifyResult:
    strength = ctx.strength
    ctx.grants[pid] = Grant(practitioner_id=pid, role=role, strength=strength, via=via)
    return VerifyResult(
        status="verified",
        verified=True,
        role=role,
        practitioner_id=pid,
        strength=strength,
        via=via,
    )


# ------------------------------------------------------------------------ application status


class StatusArgs(BaseModel):
    practitioner_id: int = Field(ge=1)


class PlanStatus(BaseModel):
    plan_name: str
    status: str
    effective_date: date | None = None


class ApplicationStatus(BaseModel):
    application_id: str
    status: str
    status_changed_at: datetime
    plans: list[PlanStatus]
    open_missing_items: int


class StatusResult(BaseModel):
    practitioner_id: int
    applications: list[ApplicationStatus]


def get_application_status(ctx: ToolContext, args: StatusArgs) -> StatusResult:
    ctx.grant_for(args.practitioner_id)
    with ctx.engine.connect() as conn:
        apps = conn.execute(
            select(Application.id, Application.status, Application.status_changed_at)
            .where(Application.practitioner_id == args.practitioner_id)
            .order_by(Application.created_at.desc())
        ).all()
        out: list[ApplicationStatus] = []
        for app_id, status, changed in apps:
            plans = conn.execute(
                select(
                    ApplicationPlan.plan_name,
                    ApplicationPlan.status,
                    ApplicationPlan.effective_date,
                )
                .where(ApplicationPlan.application_id == app_id)
                .order_by(ApplicationPlan.plan_name)
            ).all()
            missing = conn.execute(
                select(func.count())
                .select_from(MissingItem)
                .where(MissingItem.application_id == app_id, MissingItem.resolved_at.is_(None))
            ).scalar_one()
            out.append(
                ApplicationStatus(
                    application_id=str(app_id),
                    status=str(status),
                    status_changed_at=changed,
                    plans=[
                        PlanStatus(plan_name=p[0], status=p[1], effective_date=p[2]) for p in plans
                    ],
                    open_missing_items=int(missing),
                )
            )
    return StatusResult(practitioner_id=args.practitioner_id, applications=out)


# ---------------------------------------------------------------------------- missing items


class MissingArgs(BaseModel):
    application_id: str = Field(pattern=r"^APP-\d{3,9}$")


class MissingItemOut(BaseModel):
    type: str
    description: str | None  # strong identity only (SPEC §14)
    requested_at: datetime
    kb_url: str | None


class MissingResult(BaseModel):
    application_id: str
    items: list[MissingItemOut]


def list_missing_items(ctx: ToolContext, args: MissingArgs) -> MissingResult:
    with ctx.engine.connect() as conn:
        owner = conn.execute(
            select(Application.practitioner_id).where(Application.id == args.application_id)
        ).scalar_one_or_none()
        # Unknown application and someone else's application fail the same way.
        if owner is None or int(owner) not in ctx.grants:
            raise ToolError("not_authorized", "the requester is not verified for this record")
        grant = ctx.grant_for(int(owner))
        rows = conn.execute(
            select(
                MissingItem.item_type,
                MissingItem.description,
                MissingItem.requested_at,
                MissingItem.kb_url,
            )
            .where(
                MissingItem.application_id == args.application_id, MissingItem.resolved_at.is_(None)
            )
            .order_by(MissingItem.requested_at)
        ).all()
    strong = grant.strength == "strong"
    return MissingResult(
        application_id=args.application_id,
        items=[
            MissingItemOut(
                type=r[0], description=r[1] if strong else None, requested_at=r[2], kb_url=r[3]
            )
            for r in rows
        ],
    )


# ------------------------------------------------------------------------- customer context


class CustomerArgs(BaseModel):
    pass  # the requester email is taken from the context, never from the model


class CustomerResult(BaseModel):
    found: bool
    org: str | None = None
    tier: str = "provider_self_serve"
    sla_hours: int | None = None
    account_owner: str | None = None


def get_customer_context(ctx: ToolContext, args: CustomerArgs) -> CustomerResult:
    email = _norm_email(ctx.requester_email)
    if email is None:
        return CustomerResult(found=False)
    domain = email.rsplit("@", 1)[1]
    with ctx.engine.connect() as conn:
        row = conn.execute(
            select(
                CrmAccount.org, CrmAccount.tier, CrmAccount.sla_hours, CrmAccount.account_owner
            ).where(func.lower(CrmAccount.domain) == domain)
        ).first()
    if row is None:
        return CustomerResult(found=False)
    return CustomerResult(
        found=True, org=row[0], tier=row[1], sla_hours=row[2], account_owner=row[3]
    )
