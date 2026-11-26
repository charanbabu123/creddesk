"""Loader for `seeds/taxonomy.yaml` (SPEC §3 intent table, §7.2), validated against the schema.

Every value in the taxonomy must exist in `config/schema.yaml`; shares and mixes must sum to 1;
every (intent, priority level) with a positive weight must have at least one (persona, scenario)
pair that can produce it; and the implied overall priority mix must sit within one point of the
target. All rates in the file are assumptions.
"""

from __future__ import annotations

import math
from functools import cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agent.schemas import PRIORITY_LEVELS, SupportSchema, load_schema
from seeds.constants import APPLICATION_STATUSES, MISSING_ITEM_TYPES, PLAN_STATUSES

TAXONOMY_PATH = Path(__file__).resolve().parent / "taxonomy.yaml"
MODES: tuple[str, ...] = ("auto", "draft", "escalate")
MIX_TOLERANCE = 0.01
SUM_TOLERANCE = 1e-6

PersonaGroup = Literal["provider", "client"]


class TaxonomyError(ValueError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AppNeeds(_Strict):
    status: list[str] | None = None
    plan_status: list[str] | None = None
    plan_split: bool = False


class Needs(_Strict):
    application: AppNeeds | None = None
    missing_item: str | None = None


class Scenario(_Strict):
    id: str
    situation: str
    issue_kind: str
    product_area: str
    component: str
    root_cause: str
    resolution_code: str
    kb_topics: list[str] = Field(default_factory=list)
    weight: float = Field(gt=0)
    personas: list[str] | None = None
    p0_route: Literal["exposure", "outage"] | None = None
    needs: Needs | None = None

    @property
    def needs_application(self) -> bool:
        return self.needs is not None and (
            self.needs.application is not None or self.needs.missing_item is not None
        )


class IntentSpec(_Strict):
    meaning: str
    verify: bool
    default_mode: str
    mode_condition: str | None = None
    tools: list[str]
    share: float = Field(gt=0)
    request_type: str
    personas: dict[str, float]
    priority_mix: dict[str, float]
    widget_eligible: bool
    secondary: list[str]
    scenarios: list[Scenario]


class Targets(_Strict):
    n_tickets: int = Field(gt=0)
    priority_mix: dict[str, float]
    splits: dict[str, int]
    messiness: dict[str, float]
    style: dict[str, float]
    channel_mix: dict[str, dict[str, float]]
    sentiment: dict[str, dict[str, float]]


class Taxonomy(_Strict):
    taxonomy_version: int = Field(ge=1)
    schema_version: int = Field(ge=1)
    targets: Targets
    persona_groups: dict[str, list[str]]
    tools: list[str]
    intents: dict[str, IntentSpec]

    def group_of(self, persona: str) -> PersonaGroup:
        for group in ("provider", "client"):
            if persona in self.persona_groups[group]:
                return group
        raise TaxonomyError(f"persona {persona!r} is in no group")

    def implied_priority_mix(self) -> dict[str, float]:
        mix = dict.fromkeys(PRIORITY_LEVELS, 0.0)
        for spec in self.intents.values():
            for level, weight in spec.priority_mix.items():
                mix[level] += spec.share * weight
        return mix

    def compatible(self, scenario: Scenario, persona: str, level: str) -> bool:
        return scenario_compatible(scenario, persona, level, self.group_of(persona))


def scenario_compatible(scenario: Scenario, persona: str, level: str, group: PersonaGroup) -> bool:
    """Can this scenario, written by this persona, carry this priority level?

    P3 needs a question and P2 a problem. P1 comes from a 48-hour deadline (provider personas) or
    a blocked client workflow (client personas, problems only). P0 needs a scenario with a P0 route:
    an exposure (anyone) or an outage across clients (client personas). P0 scenarios are used only
    for P0.
    """
    if scenario.personas is not None and persona not in scenario.personas:
        return False
    if level == "P0":
        if scenario.p0_route is None:
            return False
        return scenario.p0_route == "exposure" or group == "client"
    if scenario.p0_route is not None:
        return False
    if level == "P3":
        return scenario.issue_kind == "question"
    if level == "P2":
        return scenario.issue_kind == "problem"
    return group == "provider" or scenario.issue_kind == "problem"


def _sum_problem(name: str, weights: dict[str, float]) -> str | None:
    total = sum(weights.values())
    if not math.isclose(total, 1.0, abs_tol=SUM_TOLERANCE):
        return f"{name} sums to {total:.6f}, not 1"
    return None


def validate_taxonomy(tax: Taxonomy, schema: SupportSchema) -> list[str]:
    problems: list[str] = []

    def check(field: str, value: str, where: str) -> None:
        if not schema.value_ok(field, value):
            problems.append(f"{where}: {field}={value!r} is not in config/schema.yaml")

    if tax.schema_version != schema.schema_version:
        problems.append(
            f"taxonomy schema_version {tax.schema_version} != schema {schema.schema_version}"
        )
    if list(tax.intents) != schema.values("intent"):
        problems.append("intents must match the schema's intent values, in order")
    for group in ("provider", "client"):
        for persona in tax.persona_groups.get(group, []):
            check("persona", persona, f"persona_groups.{group}")
    grouped = [p for members in tax.persona_groups.values() for p in members]
    if sorted(grouped) != sorted(schema.values("persona")) or len(set(grouped)) != len(grouped):
        problems.append("persona_groups must cover every persona exactly once")
    targets = tax.targets
    for name, weights in [
        ("targets.priority_mix", targets.priority_mix),
        *[(f"targets.channel_mix.{k}", v) for k, v in targets.channel_mix.items()],
        *[(f"targets.sentiment.{k}", v) for k, v in targets.sentiment.items()],
    ]:
        if (p := _sum_problem(name, weights)) is not None:
            problems.append(p)
    for level in targets.priority_mix:
        check("priority", level, "targets.priority_mix")
    for mix in targets.channel_mix.values():
        for channel in mix:
            check("channel", channel, "targets.channel_mix")
    for mix in targets.sentiment.values():
        for value in mix:
            check("sentiment", value, "targets.sentiment")
    if sum(targets.splits.values()) != targets.n_tickets:
        problems.append("targets.splits must add up to n_tickets")
    for tool in tax.tools:
        if not tool.isidentifier():
            problems.append(f"bad tool name {tool!r}")

    shares = {name: spec.share for name, spec in tax.intents.items()}
    if (p := _sum_problem("intent shares", shares)) is not None:
        problems.append(p)

    for name, spec in tax.intents.items():
        where = f"intents.{name}"
        if spec.default_mode not in MODES:
            problems.append(f"{where}: default_mode {spec.default_mode!r} not in {MODES}")
        check("request_type", spec.request_type, where)
        for tool in spec.tools:
            if tool not in tax.tools:
                problems.append(f"{where}: unknown tool {tool!r}")
        for persona in spec.personas:
            check("persona", persona, where)
        for level in spec.priority_mix:
            check("priority", level, where)
        for other in spec.secondary:
            check("intent", other, f"{where}.secondary")
            if other == name:
                problems.append(f"{where}: an intent can't be its own secondary")
        for label, weights in [("personas", spec.personas), ("priority_mix", spec.priority_mix)]:
            if (p := _sum_problem(f"{where}.{label}", weights)) is not None:
                problems.append(p)
        if not spec.scenarios:
            problems.append(f"{where}: no scenarios")
        for scenario in spec.scenarios:
            swhere = f"scenario {scenario.id}"
            if not scenario.id.startswith(f"{name}."):
                problems.append(f"{swhere}: id must start with '{name}.'")
            check("issue_kind", scenario.issue_kind, swhere)
            check("product_area", scenario.product_area, swhere)
            check("component", scenario.component, swhere)
            check("root_cause", scenario.root_cause, swhere)
            check("resolution_code", scenario.resolution_code, swhere)
            for persona in scenario.personas or []:
                if persona not in spec.personas:
                    problems.append(f"{swhere}: persona {persona!r} is not one of {name}'s")
            needs = scenario.needs
            if needs is not None:
                if needs.missing_item is not None and needs.missing_item not in MISSING_ITEM_TYPES:
                    problems.append(f"{swhere}: unknown missing item {needs.missing_item!r}")
                app = needs.application
                for status in (app.status or []) if app else []:
                    if status not in APPLICATION_STATUSES:
                        problems.append(f"{swhere}: unknown application status {status!r}")
                for status in (app.plan_status or []) if app else []:
                    if status not in PLAN_STATUSES:
                        problems.append(f"{swhere}: unknown plan status {status!r}")
            if spec.verify and not scenario.needs_application:
                problems.append(
                    f"{swhere}: a verify intent's scenario must reference an application"
                )
        for level, weight in spec.priority_mix.items():
            if weight <= 0:
                continue
            feasible = any(
                tax.compatible(s, persona, level)
                for persona, pw in spec.personas.items()
                if pw > 0
                for s in spec.scenarios
            )
            if not feasible:
                problems.append(f"{where}: no persona/scenario can produce {level}")

    implied = tax.implied_priority_mix()
    for level, target in targets.priority_mix.items():
        if abs(implied[level] - target) > MIX_TOLERANCE:
            problems.append(
                f"implied {level} share {implied[level]:.4f} is more than {MIX_TOLERANCE} "
                f"from the target {target}"
            )
    return problems


def parse_taxonomy(text: str, schema: SupportSchema | None = None) -> Taxonomy:
    try:
        tax = Taxonomy.model_validate(yaml.safe_load(text))
    except ValidationError as exc:
        raise TaxonomyError(str(exc)) from exc
    problems = validate_taxonomy(tax, schema or load_schema())
    if problems:
        raise TaxonomyError("seeds/taxonomy.yaml is invalid:\n- " + "\n- ".join(problems))
    return tax


@cache
def load_taxonomy(path: Path = TAXONOMY_PATH) -> Taxonomy:
    return parse_taxonomy(path.read_text(encoding="utf-8"))
