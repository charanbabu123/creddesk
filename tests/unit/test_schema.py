"""config/schema.yaml: loader validation and the version lock."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.agent.schemas import (
    FIELD_NAMES,
    SCHEMA_PATH,
    SchemaError,
    load_schema,
    lock_problems,
    parse_schema,
    update_lock,
)


def raw() -> dict[str, object]:
    data = yaml.safe_load(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_schema_loads_with_ten_fields_and_spec_values() -> None:
    schema = load_schema()
    assert tuple(schema.fields) == FIELD_NAMES
    assert schema.values("priority") == ["P0", "P1", "P2", "P3"]
    assert schema.values("sentiment") == ["positive", "neutral", "negative", "very_negative"]
    assert schema.values("issue_kind") == ["question", "problem"]
    assert len(schema.values("intent")) == 14
    assert schema.value_ok("component", "caqh_sync")
    assert not schema.value_ok("component", "caqh")
    assert schema.fields["root_cause"].set_when == "resolution"
    assert schema.fields["intent"].set_when == "intake"


def test_root_causes_carry_test_questions() -> None:
    schema = load_schema()
    for value in schema.values("root_cause"):
        question = schema.fields["root_cause"].values[value].test_question
        assert (question is None) == (value == "unknown")


def test_lock_is_current() -> None:
    assert lock_problems() == []


def test_unknown_names_raise() -> None:
    with pytest.raises(SchemaError):
        load_schema().values("mood")


def _mutated(**changes: object) -> str:
    data = raw()
    data.update(changes)
    return yaml.safe_dump(data, sort_keys=False)


def test_rule_with_unknown_fact_is_rejected() -> None:
    data = raw()
    rules = data["priority_rules"]
    assert isinstance(rules, list)
    rules[0]["when_any"].append({"vip": True})
    with pytest.raises(SchemaError, match="unknown condition key 'vip'"):
        parse_schema(yaml.safe_dump(data, sort_keys=False))


def test_rule_with_unknown_value_is_rejected() -> None:
    data = raw()
    rules = data["priority_rules"]
    assert isinstance(rules, list)
    rules[1]["when_any"][0]["scope"] = ["one_client", "everyone"]
    with pytest.raises(SchemaError, match="'everyone' is not allowed"):
        parse_schema(yaml.safe_dump(data, sort_keys=False))


def test_p0_can_never_be_the_applied_level() -> None:
    with pytest.raises(SchemaError, match="P0 is never applied"):
        parse_schema(_mutated(p0_policy={"applied_level": "P0", "label": "x", "alert": True}))


def test_fallback_must_be_last() -> None:
    data = raw()
    rules = data["priority_rules"]
    assert isinstance(rules, list)
    rules.insert(0, rules.pop())
    with pytest.raises(SchemaError, match="fallback"):
        parse_schema(yaml.safe_dump(data, sort_keys=False))


def test_content_change_without_version_bump_fails_the_lock(tmp_path: Path) -> None:
    schema_file = tmp_path / "schema.yaml"
    lock_file = tmp_path / "schema.lock.json"
    schema_file.write_text(SCHEMA_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    assert update_lock(schema_file, lock_file) == []
    assert lock_problems(schema_file, lock_file) == []

    text = schema_file.read_text(encoding="utf-8")
    schema_file.write_text(text.replace("Matter-of-fact.", "Calm."), encoding="utf-8")
    assert any("without a schema_version bump" in p for p in lock_problems(schema_file, lock_file))
    assert update_lock(schema_file, lock_file)  # refuses

    text = schema_file.read_text(encoding="utf-8")
    current = parse_schema(text).schema_version
    bumped = text.replace(f"schema_version: {current}", f"schema_version: {current + 1}")
    schema_file.write_text(bumped, encoding="utf-8")
    assert lock_problems(schema_file, lock_file) == [
        "config/schema.lock.json is stale (run --update-lock)"
    ]
    assert update_lock(schema_file, lock_file) == []
    assert lock_problems(schema_file, lock_file) == []
