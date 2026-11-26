"""Classification schema loader (SPEC §3, §4): `config/schema.yaml` is the source of truth.

`load_schema()` validates the file: the ten fields, the enums, the priority facts and the priority
rule table (every condition key is a priority fact or `customer_tier`, every value is allowed, the
last rule is the fallback, P0 is never the applied level). `value_ok(name, value)` checks a value
for any field or enum.

`config/schema.lock.json` records the schema version and content hash. Changing the file without
bumping `schema_version` fails a test; refresh the lock with
`uv run python -m app.agent.schemas --update-lock`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from functools import cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO_ROOT / "config" / "schema.yaml"
SCHEMA_LOCK_PATH = REPO_ROOT / "config" / "schema.lock.json"

FIELD_NAMES: tuple[str, ...] = (
    "request_type",
    "product_area",
    "intent",
    "persona",
    "priority",
    "customer_tier",
    "channel",
    "component",
    "root_cause",
    "resolution_code",
)
PRIORITY_LEVELS: tuple[str, ...] = ("P0", "P1", "P2", "P3")
RULE_EXTRA_KEYS: frozenset[str] = frozenset({"customer_tier"})

ConditionValue = bool | str | list[str]


class SchemaError(ValueError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ValueSpec(_Strict):
    definition: str
    test_question: str | None = None
    first_response_goal: str | None = None
    resolution_goal: str | None = None


class FieldSpec(_Strict):
    number: int
    description: str
    set_when: Literal["intake", "resolution"]
    set_by: str
    jsm: str
    values: dict[str, ValueSpec]


class FactSpec(_Strict):
    type: Literal["bool", "enum"]
    enum: str | None = None
    description: str


class PriorityRule(_Strict):
    id: str
    description: str
    level: str
    when_any: list[dict[str, ConditionValue]] = Field(default_factory=list)
    otherwise: bool = False


class P0Policy(_Strict):
    applied_level: str
    label: str
    alert: bool


class SupportSchema(_Strict):
    schema_version: int = Field(ge=1)
    fields: dict[str, FieldSpec]
    enums: dict[str, dict[str, str]]
    priority_facts: dict[str, FactSpec]
    priority_rules: list[PriorityRule]
    p0_policy: P0Policy

    # ------------------------------------------------------------------ lookups

    def values(self, name: str) -> list[str]:
        """Allowed values of a field (`intent`) or an enum (`sentiment`), in file order."""
        if name in self.fields:
            return list(self.fields[name].values)
        if name in self.enums:
            return list(self.enums[name])
        raise SchemaError(f"unknown field or enum {name!r}")

    def value_ok(self, name: str, value: str) -> bool:
        return value in self.values(name)

    def definition(self, name: str, value: str) -> str:
        if name in self.fields:
            return self.fields[name].values[value].definition
        return self.enums[name][value]

    def fact_values(self, fact: str) -> list[bool] | list[str]:
        spec = self.priority_facts[fact]
        if spec.type == "bool":
            return [False, True]
        return self.values(spec.enum or "")

    # ------------------------------------------------------------------ validation

    @model_validator(mode="after")
    def _check(self) -> SupportSchema:
        problems: list[str] = []
        if tuple(self.fields) != FIELD_NAMES:
            got = tuple(self.fields)
            problems.append(f"fields must be exactly {FIELD_NAMES} in order, got {got}")
        for index, (name, spec) in enumerate(self.fields.items(), start=1):
            if spec.number != index:
                problems.append(f"{name}: number {spec.number}, expected {index}")
            if not spec.values:
                problems.append(f"{name}: no values")
        overlap = set(self.fields) & set(self.enums)
        if overlap:
            problems.append(f"names used for both a field and an enum: {sorted(overlap)}")
        if "priority" in self.fields and tuple(self.fields["priority"].values) != PRIORITY_LEVELS:
            problems.append(f"priority values must be {PRIORITY_LEVELS}")
        if "root_cause" in self.fields:
            for value, vspec in self.fields["root_cause"].values.items():
                if value != "unknown" and not vspec.test_question:
                    problems.append(f"root_cause.{value}: missing test_question")
        for fact, fspec in self.priority_facts.items():
            if fspec.type == "enum" and fspec.enum not in self.enums:
                problems.append(f"priority fact {fact}: unknown enum {fspec.enum!r}")
            if fspec.type == "bool" and fspec.enum is not None:
                problems.append(f"priority fact {fact}: bool facts take no enum")
        problems.extend(self._rule_problems())
        if problems:
            raise SchemaError("config/schema.yaml is invalid:\n- " + "\n- ".join(problems))
        return self

    def _allowed_for_key(self, key: str) -> list[bool] | list[str] | None:
        if key in self.priority_facts:
            spec = self.priority_facts[key]
            if spec.type == "bool":
                return [False, True]
            return list(self.enums.get(spec.enum or "", {}))
        if key in RULE_EXTRA_KEYS and key in self.fields:
            return list(self.fields[key].values)
        return None

    def _rule_problems(self) -> list[str]:
        problems: list[str] = []
        if not self.priority_rules:
            return ["priority_rules is empty"]
        seen: set[str] = set()
        for position, rule in enumerate(self.priority_rules):
            if rule.id in seen:
                problems.append(f"rule {rule.id}: duplicate id")
            seen.add(rule.id)
            if rule.level not in PRIORITY_LEVELS:
                problems.append(f"rule {rule.id}: unknown level {rule.level!r}")
            last = position == len(self.priority_rules) - 1
            if rule.otherwise != last:
                problems.append(f"rule {rule.id}: only the last rule is the `otherwise` fallback")
            if rule.otherwise and rule.when_any:
                problems.append(f"rule {rule.id}: the fallback takes no conditions")
            if not rule.otherwise and not rule.when_any:
                problems.append(f"rule {rule.id}: no conditions")
            for entry in rule.when_any:
                if not entry:
                    problems.append(f"rule {rule.id}: empty condition")
                for key, value in entry.items():
                    allowed = self._allowed_for_key(key)
                    if allowed is None:
                        problems.append(f"rule {rule.id}: unknown condition key {key!r}")
                        continue
                    wanted = value if isinstance(value, list) else [value]
                    for item in wanted:
                        if isinstance(item, bool) != isinstance(allowed[0], bool):
                            problems.append(f"rule {rule.id}: {key}={item!r} has the wrong type")
                        elif item not in allowed:
                            problems.append(f"rule {rule.id}: {key}={item!r} is not allowed")
        policy = self.p0_policy
        if policy.applied_level not in PRIORITY_LEVELS or policy.applied_level == "P0":
            problems.append("p0_policy.applied_level must be P1, P2 or P3 (P0 is never applied)")
        return problems


# ---------------------------------------------------------------------- loading and the lock


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def parse_schema(text: str) -> SupportSchema:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise SchemaError("config/schema.yaml must be a mapping")
    try:
        return SupportSchema.model_validate(data)
    except ValidationError as exc:
        raise SchemaError(str(exc)) from exc


@cache
def load_schema(path: Path = SCHEMA_PATH) -> SupportSchema:
    return parse_schema(_read_text(path))


def schema_hash(path: Path = SCHEMA_PATH) -> str:
    return hashlib.sha256(_read_text(path).strip().encode("utf-8")).hexdigest()


def lock_problems(path: Path = SCHEMA_PATH, lock_path: Path = SCHEMA_LOCK_PATH) -> list[str]:
    schema = parse_schema(_read_text(path))
    if not lock_path.is_file():
        return ["config/schema.lock.json is missing (run --update-lock)"]
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    same_hash = lock.get("sha256") == schema_hash(path)
    same_version = lock.get("schema_version") == schema.schema_version
    if not same_hash and same_version:
        version = schema.schema_version
        return [f"schema.yaml changed without a schema_version bump (still {version})"]
    if not same_hash or not same_version:
        return ["config/schema.lock.json is stale (run --update-lock)"]
    return []


def update_lock(path: Path = SCHEMA_PATH, lock_path: Path = SCHEMA_LOCK_PATH) -> list[str]:
    problems = lock_problems(path, lock_path)
    if any("without a schema_version bump" in p for p in problems):
        return problems
    schema = parse_schema(_read_text(path))
    lock = {"schema_version": schema.schema_version, "sha256": schema_hash(path)}
    lock_path.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8", newline="\n")
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Classification schema checks")
    parser.add_argument("--update-lock", action="store_true")
    args = parser.parse_args(argv)
    problems = update_lock() if args.update_lock else lock_problems()
    for problem in problems:
        print(problem)
    if not problems:
        print("schema lock updated" if args.update_lock else "schema.lock.json is current")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
