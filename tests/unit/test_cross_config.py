"""Every value used in a config file must exist in config/schema.yaml (Phase 1 acceptance)."""

from __future__ import annotations

from pathlib import Path

import yaml

from app.agent.schemas import FIELD_NAMES, load_schema
from seeds.histories import AI_FIELDS, RESOLUTION_FIELDS, load_params
from seeds.taxonomy import load_taxonomy

CONFIG = Path(__file__).resolve().parents[2] / "config"


def test_jsm_fields_reference_schema_fields_and_values() -> None:
    schema = load_schema()
    data = yaml.safe_load((CONFIG / "jsm_fields.yaml").read_text(encoding="utf-8"))
    for entry in data["custom_fields"]:
        source = entry.get("values_from")
        if source:
            assert source.startswith("schema:")
            assert source.removeprefix("schema:") in FIELD_NAMES
        for value in entry.get("values", []):
            assert value in ("auto", "draft", "escalate")  # AI mode = the three modes
    assert list(data["native"]["priority"]) == schema.values("priority")
    # SPEC §10: fields 2-4 and 8-10 plus AI confidence, AI mode and Customer tier.
    keys = {e["key"] for e in data["custom_fields"]}
    assert keys == {
        "product_area",
        "intent",
        "persona",
        "component",
        "root_cause",
        "resolution_code",
        "customer_tier",
        "ai_mode",
        "ai_confidence",
    }


def test_history_parameters_use_schema_values() -> None:
    schema = load_schema()
    params = load_params()
    for field in params["override_rates"]:
        assert field in FIELD_NAMES
    assert set(params["override_rates"]) == set(AI_FIELDS) | set(RESOLUTION_FIELDS)
    for table in ("first_response_minutes", "resolution_active_minutes"):
        assert set(params[table]) == set(schema.values("priority"))
    for table in params["sla_goals"].values():
        if isinstance(table, dict):
            assert set(table) == set(schema.values("priority"))
    modes = {"auto", "draft", "escalate"}
    assert set(params["waiting_for_customer_probability"]) == modes
    assert set(params["reopen_probability"]) == modes


def test_taxonomy_loads_against_the_schema() -> None:
    tax = load_taxonomy()  # the loader validates every value against the schema
    assert tax.schema_version == load_schema().schema_version
