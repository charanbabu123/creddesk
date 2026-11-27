"""Mock credentialing world (SPEC §7.1): practitioners, provider admins, applications, per-plan
statuses, missing items, status history and CRM accounts. Everything is synthetic.

- Deterministic: the same `SEED` (and NPPES cache) reproduces the same world. Each concern uses its
  own `random.Random(f"{seed}:<concern>")`, so a change in one doesn't shift the others.
- Names from Faker; practitioner emails on example.com, admin emails on example.org, client domains
  under example.com. Fictional plans and client orgs only.
- NPIs carry a valid check digit and are confirmed absent from NPPES (`seeds/npi.py`).
- Demo identities: practitioners 1-4 and admin 1 take `DEMO_EMAILS`, with statuses chosen for the
  demo. They never appear in ticket seeds, prompts or committed files.
- Admin 2 is linked to two practitioners with the same full name (ambiguous verification cases).

CLI: `uv run python -m seeds.credentialing [--offline] [--load] [--replace]` writes
`data/world/world.json` and, with `--load`, fills the empty mock tables.
"""

from __future__ import annotations

import argparse
import random
import re
import sys
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from pathlib import Path

from faker import Faker
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Engine, delete, func, insert, select

from app.core.settings import get_settings
from app.kb.topics import refs_for
from seeds.constants import APPLICATION_STATUSES, MISSING_ITEM_TYPES, PLANS
from seeds.npi import AllAbsentChecker, NpiChecker, NppesChecker, make_npi

REPO_ROOT = Path(__file__).resolve().parents[1]
WORLD_PATH = REPO_ROOT / "data" / "world" / "world.json"
WORLD_ANCHOR = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)  # "today" in the synthetic world

N_PRACTITIONERS = 300
N_ADMINS = 40
N_APPLICATIONS = 400
DEMO_PRACTITIONER_IDS: tuple[int, ...] = (1, 2, 3, 4)
DEMO_ADMIN_ID = 1
AMBIGUOUS_ADMIN_ID = 2
AMBIGUOUS_PRACTITIONER_IDS: tuple[int, int] = (11, 12)
PLACEHOLDER_DEMO_EMAILS: tuple[str, ...] = tuple(f"demo{i}@example.com" for i in range(1, 6))

# Current-application status mix (assumption).
STATUS_WEIGHTS: dict[str, float] = {
    "draft": 0.06,
    "missing_information": 0.18,
    "submitted": 0.08,
    "in_verification": 0.14,
    "committee_review": 0.10,
    "approved": 0.08,
    "effective": 0.28,
    "denied": 0.04,
    "withdrawn": 0.04,
}
OLDER_STATUS_WEIGHTS: dict[str, float] = {"effective": 0.6, "withdrawn": 0.25, "denied": 0.15}
SPECIALTIES: tuple[str, ...] = (
    "Family Medicine",
    "Internal Medicine",
    "Pediatrics",
    "Psychiatry",
    "Cardiology",
    "Dermatology",
    "Obstetrics and Gynecology",
    "Orthopedic Surgery",
    "Radiology",
    "Anesthesiology",
    "Emergency Medicine",
    "Neurology",
    "Physical Therapy",
    "Clinical Psychology",
    "Nurse Practitioner",
    "Clinical Social Work",
)
STATES: tuple[str, ...] = (
    "GA", "FL", "TX", "NY", "CA", "OH", "PA", "IL", "NC", "WA", "AZ", "CO", "MA", "NJ", "VA",
)  # fmt: skip
PRACTICE_SUFFIXES: tuple[str, ...] = (
    "Family Medicine",
    "Medical Group",
    "Pediatrics",
    "Health Partners",
    "Behavioral Health",
    "Clinic",
    "Orthopedics",
    "Women's Health",
)
# Fictional health-plan clients: the five SPEC plans plus 20 more (tiers are assumptions).
CRM_ORGS: tuple[tuple[str, str], ...] = (
    ("Contoso Health", "enterprise"),
    ("Northwind Medicare Advantage", "enterprise"),
    ("Fabrikam Medicaid", "mid_market"),
    ("Tailspin Commercial", "mid_market"),
    ("Woodgrove Behavioral", "standard"),
    ("Humongous Health Plan", "enterprise"),
    ("Litware Health", "enterprise"),
    ("Proseware Medicaid", "mid_market"),
    ("Relecloud Care", "mid_market"),
    ("Trey Health Partners", "mid_market"),
    ("Coho Community Health", "mid_market"),
    ("Lucerne Health Plan", "mid_market"),
    ("Wingtip Senior Care", "standard"),
    ("VanArsdel Health", "standard"),
    ("Southridge Health", "standard"),
    ("Alpine Care Plan", "standard"),
    ("Fourth Avenue Health", "standard"),
    ("Bellows Health Alliance", "standard"),
    ("Datum Health", "standard"),
    ("Margie Health Cooperative", "standard"),
    ("Adatum Behavioral", "standard"),
    ("Graphic Valley Health", "standard"),
    ("Wide World Health", "standard"),
    ("Blue Yonder Health", "standard"),
    ("Consolidated Messenger Health", "standard"),
)
SLA_HOURS = {"enterprise": 4, "mid_market": 8, "standard": 24}
ITEM_DESCRIPTIONS: dict[str, tuple[str, ...]] = {
    "malpractice_coi": (
        "The certificate of insurance on file expired on {date}; please upload a current one.",
        "The certificate of insurance doesn't show per-claim and aggregate limits.",
    ),
    "caqh_reattestation": (
        "Your CAQH profile attestation has lapsed; please re-attest in CAQH ProView.",
        "Your CAQH profile must be re-attested before review can continue.",
    ),
    "license_copy": (
        "A copy of your active {state} license is needed.",
        "The license copy on file is not legible; please upload a clearer copy.",
    ),
    "dea_certificate": (
        "Please upload your current DEA registration certificate.",
        "The DEA certificate on file lists a different practice address.",
    ),
    "board_certification": (
        "Please provide proof of board certification or board eligibility.",
        "The board certification on file has expired; please upload the current certificate.",
    ),
    "work_history_gap_explanation": (
        "Please explain the gap in your work history between {from_date} and {to_date}.",
        "Your work history has a gap of more than six months that needs a short explanation.",
    ),
    "signed_attestation": (
        "The attestation and release form has not been signed.",
        "The signed attestation on file is older than 180 days; please sign a new one.",
    ),
}
# Missing item type -> KB topic (Phase 2 maps topics to KB URLs).
ITEM_KB_TOPICS: dict[str, str] = {
    "malpractice_coi": "malpractice_coi",
    "caqh_reattestation": "caqh_attestation",
    "license_copy": "missing_information",
    "dea_certificate": "missing_information",
    "board_certification": "missing_information",
    "work_history_gap_explanation": "work_history_gap",
    "signed_attestation": "attestation_signing",
}


# ---------------------------------------------------------------------- models


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PractitionerRow(_Row):
    id: int
    npi: str
    first_name: str
    last_name: str
    email: str
    specialty: str
    state: str
    demo: bool = False

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}"


class AdminRow(_Row):
    id: int
    email: str
    name: str
    org: str
    demo: bool = False


class LinkRow(_Row):
    admin_id: int
    practitioner_id: int


class ApplicationRow(_Row):
    id: str
    practitioner_id: int
    status: str
    created_at: datetime
    status_changed_at: datetime


class PlanRow(_Row):
    application_id: str
    plan_name: str
    status: str
    effective_date: date | None


class MissingItemRow(_Row):
    id: int
    application_id: str
    item_type: str
    description: str
    requested_at: datetime
    resolved_at: datetime | None
    kb_url: str | None = None


class StatusChangeRow(_Row):
    application_id: str
    from_status: str | None
    to_status: str
    at: datetime


class CrmRow(_Row):
    id: int
    org: str
    domain: str
    tier: str
    sla_hours: int | None
    account_owner: str | None


class WorldMeta(_Row):
    seed: int
    anchor: datetime
    demo_practitioner_ids: list[int]
    demo_admin_id: int
    ambiguous_admin_id: int
    ambiguous_practitioner_ids: list[int]


class World(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meta: WorldMeta
    practitioners: list[PractitionerRow]
    admins: list[AdminRow]
    links: list[LinkRow]
    applications: list[ApplicationRow]
    plans: list[PlanRow]
    missing_items: list[MissingItemRow]
    status_history: list[StatusChangeRow]
    crm_accounts: list[CrmRow]

    # ------------------------------------------------------------------ lookups

    @cached_property
    def practitioner_by_id(self) -> dict[int, PractitionerRow]:
        return {p.id: p for p in self.practitioners}

    @cached_property
    def admin_by_id(self) -> dict[int, AdminRow]:
        return {a.id: a for a in self.admins}

    @cached_property
    def application_by_id(self) -> dict[str, ApplicationRow]:
        return {a.id: a for a in self.applications}

    @cached_property
    def apps_by_practitioner(self) -> dict[int, list[ApplicationRow]]:
        out: dict[int, list[ApplicationRow]] = defaultdict(list)
        for app in sorted(self.applications, key=lambda a: a.created_at):
            out[app.practitioner_id].append(app)
        return dict(out)

    @cached_property
    def plans_by_application(self) -> dict[str, list[PlanRow]]:
        out: dict[str, list[PlanRow]] = defaultdict(list)
        for plan in self.plans:
            out[plan.application_id].append(plan)
        return dict(out)

    @cached_property
    def items_by_application(self) -> dict[str, list[MissingItemRow]]:
        out: dict[str, list[MissingItemRow]] = defaultdict(list)
        for item in self.missing_items:
            out[item.application_id].append(item)
        return dict(out)

    @cached_property
    def linked_practitioners(self) -> dict[int, list[int]]:
        out: dict[int, list[int]] = defaultdict(list)
        for link in self.links:
            out[link.admin_id].append(link.practitioner_id)
        return {k: sorted(v) for k, v in out.items()}

    @cached_property
    def admins_for_practitioner(self) -> dict[int, list[int]]:
        out: dict[int, list[int]] = defaultdict(list)
        for link in self.links:
            out[link.practitioner_id].append(link.admin_id)
        return {k: sorted(v) for k, v in out.items()}

    def open_items(self, application_id: str) -> list[MissingItemRow]:
        items = self.items_by_application.get(application_id, [])
        return [i for i in items if i.resolved_at is None]

    def latest_application(self, practitioner_id: int) -> ApplicationRow:
        return self.apps_by_practitioner[practitioner_id][-1]

    def is_demo_practitioner(self, practitioner_id: int) -> bool:
        return self.practitioner_by_id[practitioner_id].demo

    def to_json(self) -> str:
        return self.model_dump_json(indent=1)


# ---------------------------------------------------------------------- helpers


def _rng(seed: int, concern: str) -> random.Random:
    return random.Random(f"{seed}:{concern}")


def _ascii_slug(text: str, sep: str = "-") -> str:
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", sep, folded.lower()).strip(sep)


def _weighted(rng: random.Random, weights: dict[str, float]) -> str:
    keys = list(weights)
    return rng.choices(keys, weights=[weights[k] for k in keys], k=1)[0]


def _unique_email(local: str, domain: str, used: set[str]) -> str:
    candidate = f"{local}@{domain}"
    n = 2
    while candidate in used:
        candidate = f"{local}{n}@{domain}"
        n += 1
    used.add(candidate)
    return candidate


def _flow(status: str, rng: random.Random) -> list[str]:
    """The status path that ends in `status` (illustrative)."""
    early = ["draft", "submitted", "in_verification"]
    detour = rng.random() < 0.3
    verification = (
        ["in_verification", "missing_information", "in_verification"]
        if detour
        else ["in_verification"]
    )
    full = ["draft", "submitted", *verification, "committee_review"]
    match status:
        case "draft":
            return ["draft"]
        case "submitted":
            return ["draft", "submitted"]
        case "in_verification":
            return ["draft", "submitted", *verification]
        case "missing_information":
            return [*early, "missing_information"] if rng.random() < 0.7 else [*early[:2], status]
        case "committee_review":
            return full
        case "approved":
            return [*full, "approved"]
        case "effective":
            return [*full, "approved", "effective"]
        case "denied":
            return [*full, "denied"]
        case "withdrawn":
            return ["draft", "submitted", "withdrawn"] if rng.random() < 0.6 else ["draft", status]
    raise ValueError(f"unknown status {status!r}")


def _timeline(rng: random.Random, created: datetime, end: datetime, steps: int) -> list[datetime]:
    """`steps` increasing timestamps from `created` to `end` (inclusive)."""
    if steps == 1:
        return [created]
    span = (end - created).total_seconds()
    cuts = sorted(rng.uniform(0.05, 1.0) for _ in range(steps - 2))
    points = [0.0, *cuts, 1.0]
    return [created + timedelta(seconds=span * p) for p in points]


# ---------------------------------------------------------------------- builder


def build_world(
    seed: int,
    demo_emails: Sequence[str] | None = None,
    checker: NpiChecker | None = None,
) -> World:
    demo = list(demo_emails or PLACEHOLDER_DEMO_EMAILS)
    if len(demo) < 5:
        raise ValueError("DEMO_EMAILS needs 5 addresses (4 practitioners, 1 admin)")
    checker = checker or NppesChecker(offline=True)
    fake = Faker("en_US")
    fake.seed_instance(seed)

    practitioners = _build_practitioners(seed, fake, demo[:4], checker)
    admins, links = _build_admins(seed, fake, demo[4], practitioners)
    applications, plans, items, history = _build_applications(seed, practitioners)
    crm = _build_crm(seed, fake)
    world = World(
        meta=WorldMeta(
            seed=seed,
            anchor=WORLD_ANCHOR,
            demo_practitioner_ids=list(DEMO_PRACTITIONER_IDS),
            demo_admin_id=DEMO_ADMIN_ID,
            ambiguous_admin_id=AMBIGUOUS_ADMIN_ID,
            ambiguous_practitioner_ids=list(AMBIGUOUS_PRACTITIONER_IDS),
        ),
        practitioners=practitioners,
        admins=admins,
        links=links,
        applications=applications,
        plans=plans,
        missing_items=items,
        status_history=history,
        crm_accounts=crm,
    )
    check_world(world)
    return world


def _build_practitioners(
    seed: int, fake: Faker, demo_emails: Sequence[str], checker: NpiChecker
) -> list[PractitionerRow]:
    rng = _rng(seed, "practitioners")
    npi_rng = _rng(seed, "npi")
    used_emails: set[str] = {e.lower() for e in demo_emails}
    used_npis: set[str] = set()
    rows: list[PractitionerRow] = []
    names: dict[int, tuple[str, str]] = {}
    for pid in range(1, N_PRACTITIONERS + 1):
        names[pid] = (fake.first_name(), fake.last_name())
    twin_a, twin_b = AMBIGUOUS_PRACTITIONER_IDS
    names[twin_b] = names[twin_a]
    for pid in range(1, N_PRACTITIONERS + 1):
        first, last = names[pid]
        while True:
            npi = make_npi("1" + "".join(str(npi_rng.randrange(10)) for _ in range(8)))
            if npi in used_npis:
                continue
            if checker.status(npi) == "exists":
                continue
            used_npis.add(npi)
            break
        is_demo = pid in DEMO_PRACTITIONER_IDS
        email = (
            demo_emails[pid - 1]
            if is_demo
            else _unique_email(
                f"{_ascii_slug(first, '')}.{_ascii_slug(last, '')}", "example.com", used_emails
            )
        )
        rows.append(
            PractitionerRow(
                id=pid,
                npi=npi,
                first_name=first,
                last_name=last,
                email=email,
                specialty=rng.choice(SPECIALTIES),
                state=rng.choice(STATES),
                demo=is_demo,
            )
        )
    return rows


def _build_admins(
    seed: int, fake: Faker, demo_email: str, practitioners: list[PractitionerRow]
) -> tuple[list[AdminRow], list[LinkRow]]:
    rng = _rng(seed, "admins")
    used_emails: set[str] = {demo_email.lower()}
    used_orgs: set[str] = set()
    admins: list[AdminRow] = []
    links: list[LinkRow] = []
    non_demo = [p.id for p in practitioners if not p.demo]
    twins = set(AMBIGUOUS_PRACTITIONER_IDS)
    for aid in range(1, N_ADMINS + 1):
        first, last = fake.first_name(), fake.last_name()
        org = f"{fake.last_name()} {rng.choice(PRACTICE_SUFFIXES)}"
        while org in used_orgs:
            org = f"{fake.last_name()} {rng.choice(PRACTICE_SUFFIXES)}"
        used_orgs.add(org)
        is_demo = aid == DEMO_ADMIN_ID
        email = (
            demo_email
            if is_demo
            else _unique_email(
                f"{_ascii_slug(first, '')}.{_ascii_slug(last, '')}",
                f"{_ascii_slug(org)}.example.org",
                used_emails,
            )
        )
        admins.append(AdminRow(id=aid, email=email, name=f"{first} {last}", org=org, demo=is_demo))
        if is_demo:
            linked = [DEMO_PRACTITIONER_IDS[0], DEMO_PRACTITIONER_IDS[1]]
            linked += rng.sample([p for p in non_demo if p not in twins], 3)
        elif aid == AMBIGUOUS_ADMIN_ID:
            others = rng.sample([p for p in non_demo if p not in twins], rng.randint(2, 6))
            linked = [*AMBIGUOUS_PRACTITIONER_IDS, *others]
        else:
            pool = [p for p in non_demo if p not in twins]
            linked = rng.sample(pool, rng.randint(2, 15))
        links.extend(LinkRow(admin_id=aid, practitioner_id=p) for p in sorted(set(linked)))
    return admins, links


DEMO_STATUSES = {1: "missing_information", 2: "effective", 3: "committee_review", 4: "draft"}


def _build_applications(
    seed: int, practitioners: list[PractitionerRow]
) -> tuple[list[ApplicationRow], list[PlanRow], list[MissingItemRow], list[StatusChangeRow]]:
    rng = _rng(seed, "applications")
    ids = rng.sample(range(100000, 1000000), N_APPLICATIONS)
    by_id = {p.id: p for p in practitioners}
    non_demo = [p.id for p in practitioners if not p.demo]
    second = set(rng.sample(non_demo, N_APPLICATIONS - N_PRACTITIONERS))

    specs: list[tuple[int, str, bool]] = []  # (practitioner_id, status, older)
    for p in practitioners:
        if p.id in second:
            specs.append((p.id, _weighted(rng, OLDER_STATUS_WEIGHTS), True))
        status = DEMO_STATUSES[p.id] if p.demo else _weighted(rng, STATUS_WEIGHTS)
        specs.append((p.id, status, False))

    applications: list[ApplicationRow] = []
    plans: list[PlanRow] = []
    items: list[MissingItemRow] = []
    history: list[StatusChangeRow] = []
    item_id = 1
    open_cycle = 0
    for index, (pid, status, older) in enumerate(specs):
        app_id = f"APP-{ids[index]}"
        if older:
            created = WORLD_ANCHOR - timedelta(days=rng.uniform(500, 900))
            end = created + timedelta(days=rng.uniform(60, 200))
        else:
            created = WORLD_ANCHOR - timedelta(days=rng.uniform(20, 420))
            end = WORLD_ANCHOR - timedelta(days=rng.uniform(0.5, 12))
            if end <= created:
                end = created + timedelta(days=1)
        path = _flow(status, rng)
        times = _timeline(rng, created, end, len(path))
        previous: str | None = None
        for step, at in zip(path, times, strict=True):
            history.append(
                StatusChangeRow(application_id=app_id, from_status=previous, to_status=step, at=at)
            )
            previous = step
        applications.append(
            ApplicationRow(
                id=app_id,
                practitioner_id=pid,
                status=status,
                created_at=created,
                status_changed_at=times[-1],
            )
        )

        # Missing items: open ones for apps waiting on information, resolved ones for detours.
        practitioner = by_id[pid]
        for k, step in enumerate(path):
            if step != "missing_information":
                continue
            requested = times[k]
            is_open = k == len(path) - 1
            resolved = None if is_open else times[k + 1]
            if pid == DEMO_PRACTITIONER_IDS[0] and is_open:
                types = ["malpractice_coi", "caqh_reattestation"]
            elif is_open:
                first_type = MISSING_ITEM_TYPES[open_cycle % len(MISSING_ITEM_TYPES)]
                open_cycle += 1
                extra = rng.sample(
                    [t for t in MISSING_ITEM_TYPES if t != first_type], rng.choice([0, 0, 1, 2])
                )
                types = [first_type, *extra]
            else:
                types = rng.sample(list(MISSING_ITEM_TYPES), rng.choice([1, 1, 2]))
            for item_type in types:
                gap_from = created - timedelta(days=rng.uniform(400, 1500))
                description = rng.choice(ITEM_DESCRIPTIONS[item_type]).format(
                    date=(requested - timedelta(days=rng.uniform(5, 90))).strftime("%m/%d/%Y"),
                    state=practitioner.state,
                    from_date=gap_from.strftime("%B %Y"),
                    to_date=(gap_from + timedelta(days=rng.uniform(200, 500))).strftime("%B %Y"),
                )
                items.append(
                    MissingItemRow(
                        id=item_id,
                        application_id=app_id,
                        item_type=item_type,
                        description=description,
                        requested_at=requested,
                        resolved_at=resolved,
                        kb_url=next(iter(refs_for([ITEM_KB_TOPICS[item_type]])), None),
                    )
                )
                item_id += 1

        plans.extend(_plans_for(rng, app_id, pid, status, times[-1]))
    return applications, plans, items, history


def _plans_for(
    rng: random.Random, app_id: str, pid: int, status: str, changed: datetime
) -> list[PlanRow]:
    if pid == DEMO_PRACTITIONER_IDS[1] and status == "effective":
        return [
            PlanRow(
                application_id=app_id,
                plan_name="Contoso Health",
                status="effective",
                effective_date=(changed - timedelta(days=3)).date(),
            ),
            PlanRow(
                application_id=app_id,
                plan_name="Northwind Medicare Advantage",
                status="pending",
                effective_date=None,
            ),
        ]
    count = rng.choices([1, 2, 3], weights=[0.4, 0.4, 0.2], k=1)[0]
    names = rng.sample(list(PLANS), count)
    rows: list[PlanRow] = []
    for position, name in enumerate(names):
        effective: date | None = None
        match status:
            case "approved":
                plan_status = "approved" if position == 0 or rng.random() < 0.6 else "pending"
                if plan_status == "approved" and rng.random() < 0.5:
                    effective = (WORLD_ANCHOR + timedelta(days=rng.uniform(5, 60))).date()
            case "effective":
                plan_status = (
                    "effective"
                    if position == 0
                    else _weighted(rng, {"effective": 0.5, "pending": 0.3, "approved": 0.2})
                )
                if plan_status == "effective":
                    lag = rng.uniform(1, 90)
                    effective = min(changed + timedelta(days=lag), WORLD_ANCHOR).date()
            case "denied":
                plan_status = "denied"
            case "withdrawn":
                plan_status = "withdrawn"
            case _:
                plan_status = "pending"
        rows.append(
            PlanRow(
                application_id=app_id,
                plan_name=name,
                status=plan_status,
                effective_date=effective,
            )
        )
    return rows


def _build_crm(seed: int, fake: Faker) -> list[CrmRow]:
    rng = _rng(seed, "crm")
    rows = []
    for index, (org, tier) in enumerate(CRM_ORGS, start=1):
        rows.append(
            CrmRow(
                id=index,
                org=org,
                domain=f"{_ascii_slug(org)}.example.com",
                tier=tier,
                sla_hours=SLA_HOURS[tier],
                account_owner=f"{fake.first_name()} {fake.last_name()}"
                if rng.random() < 0.9
                else None,
            )
        )
    return rows


# ---------------------------------------------------------------------- invariants


class WorldError(AssertionError):
    pass


def check_world(world: World) -> None:
    problems: list[str] = []
    if len(world.practitioners) != N_PRACTITIONERS:
        problems.append("practitioner count")
    if len(world.admins) != N_ADMINS:
        problems.append("admin count")
    if len(world.applications) != N_APPLICATIONS:
        problems.append("application count")
    emails = [p.email for p in world.practitioners] + [a.email for a in world.admins]
    if len({e.lower() for e in emails}) != len(emails):
        problems.append("duplicate emails")
    for p in world.practitioners:
        if not p.demo and not p.email.endswith("@example.com"):
            problems.append(f"practitioner {p.id} email domain")
    for a in world.admins:
        if not a.demo and not a.email.endswith(".example.org"):
            problems.append(f"admin {a.id} email domain")
    for crm in world.crm_accounts:
        if not crm.domain.endswith(".example.com"):
            problems.append(f"crm {crm.id} domain")
    counts: dict[int, int] = defaultdict(int)
    for link in world.links:
        counts[link.admin_id] += 1
    for admin in world.admins:
        if not 2 <= counts[admin.id] <= 15:
            problems.append(f"admin {admin.id} has {counts[admin.id]} links")
    for app in world.applications:
        if app.status not in APPLICATION_STATUSES:
            problems.append(f"{app.id} status")
        open_items = world.open_items(app.id)
        if (app.status == "missing_information") != bool(open_items):
            problems.append(f"{app.id}: open items must match missing_information")
        plan_rows = world.plans_by_application.get(app.id, [])
        if not plan_rows:
            problems.append(f"{app.id}: no plans")
        if app.status == "effective" and not any(p.status == "effective" for p in plan_rows):
            problems.append(f"{app.id}: effective without an effective plan")
    for item_type in MISSING_ITEM_TYPES:
        if (
            sum(
                1 for i in world.missing_items if i.item_type == item_type and i.resolved_at is None
            )
            < 3
        ):
            problems.append(f"too few open {item_type} items")
    twin_a, twin_b = (world.practitioner_by_id[i] for i in AMBIGUOUS_PRACTITIONER_IDS)
    if twin_a.full_name != twin_b.full_name:
        problems.append("ambiguous twins must share a full name")
    if problems:
        raise WorldError("; ".join(problems))


# ---------------------------------------------------------------------- persistence


def write_world(world: World, path: Path = WORLD_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(world.to_json() + "\n", encoding="utf-8", newline="\n")


def read_world(path: Path = WORLD_PATH) -> World:
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found; run `uv run python -m seeds.credentialing`")
    return World.model_validate_json(path.read_text(encoding="utf-8"))


class TablesNotEmpty(RuntimeError):
    pass


def load_world(engine: Engine, world: World, *, replace: bool = False) -> dict[str, int]:
    """Insert the world into the mock tables. Refuses non-empty tables unless `replace`."""
    from app.db import models as m

    tables = [
        m.CrmAccount,
        m.Practitioner,
        m.ProviderAdmin,
        m.AdminLink,
        m.Application,
        m.ApplicationPlan,
        m.MissingItem,
        m.StatusHistory,
    ]
    with engine.begin() as conn:
        existing = conn.execute(select(func.count()).select_from(m.Practitioner)).scalar_one()
        if existing and not replace:
            raise TablesNotEmpty(
                f"practitioners already holds {existing} rows; re-run with --replace (ask first)"
            )
        if replace:
            for table in reversed(tables):
                conn.execute(delete(table))
        rows: dict[str, list[dict[str, object]]] = {
            "crm_accounts": [r.model_dump() for r in world.crm_accounts],
            "practitioners": [r.model_dump(exclude={"demo"}) for r in world.practitioners],
            "provider_admins": [r.model_dump(exclude={"demo"}) for r in world.admins],
            "admin_links": [r.model_dump() for r in world.links],
            "applications": [r.model_dump() for r in world.applications],
            "application_plans": [r.model_dump() for r in world.plans],
            "missing_items": [r.model_dump() for r in world.missing_items],
            "status_history": [r.model_dump() for r in world.status_history],
        }
        for table in tables:
            name = table.__tablename__
            if rows[name]:
                conn.execute(insert(table), rows[name])
    return {name: len(values) for name, values in rows.items()}


# ---------------------------------------------------------------------- CLI


def summary(world: World) -> dict[str, object]:
    by_status: dict[str, int] = defaultdict(int)
    for app in world.applications:
        by_status[app.status] += 1
    return {
        "practitioners": len(world.practitioners),
        "admins": len(world.admins),
        "links": len(world.links),
        "applications": len(world.applications),
        "plans": len(world.plans),
        "missing_items_open": sum(1 for i in world.missing_items if i.resolved_at is None),
        "missing_items_resolved": sum(1 for i in world.missing_items if i.resolved_at),
        "crm_accounts": len(world.crm_accounts),
        "status_mix": dict(sorted(by_status.items())),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the synthetic credentialing world")
    parser.add_argument("--seed", type=int, default=None, help="defaults to SEED from settings")
    parser.add_argument("--offline", action="store_true", help="NPPES cache only, no lookups")
    parser.add_argument("--load", action="store_true", help="insert into the empty mock tables")
    parser.add_argument("--replace", action="store_true", help="replace existing rows (ask first)")
    args = parser.parse_args(argv)

    settings = get_settings()
    seed = settings.seed if args.seed is None else args.seed
    if len(settings.demo_emails) < 5:
        print("DEMO_EMAILS needs 5 addresses (4 practitioners, 1 admin) in .env", file=sys.stderr)
        return 2
    checker = NppesChecker(offline=args.offline)
    try:
        world = build_world(seed, settings.demo_emails, checker)
    finally:
        checker.save()
    write_world(world)
    print(
        f"world written to {WORLD_PATH.relative_to(REPO_ROOT)} (seed {seed}); "
        f"NPPES lookups this run: {checker.lookups}"
    )
    for key, value in summary(world).items():
        print(f"  {key}: {value}")
    if args.load:
        from app.db.session import get_engine

        counts = load_world(get_engine(settings.database_url), world, replace=args.replace)
        print(f"loaded into Postgres: {counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["AllAbsentChecker", "World", "build_world", "load_world", "read_world"]
