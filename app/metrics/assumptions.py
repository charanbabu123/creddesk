"""Editable assumptions (SPEC §23): defaults from config/assumptions.yaml `editable`, overrides in
`assumption_overrides`. Every value stays labeled as an assumption wherever it is shown."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models import AssumptionOverride

ASSUMPTIONS_PATH = Path(__file__).resolve().parents[2] / "config" / "assumptions.yaml"


class AssumptionError(ValueError):
    pass


@lru_cache(maxsize=2)
def editable_specs(path: Path = ASSUMPTIONS_PATH) -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(k): dict(v) for k, v in (data.get("editable") or {}).items()}


def current_values(engine: Engine | None) -> list[dict[str, Any]]:
    specs = editable_specs()
    overrides: dict[str, Any] = {}
    if engine is not None:
        with engine.connect() as conn:
            overrides = dict(
                conn.execute(select(AssumptionOverride.key, AssumptionOverride.value)).all()
            )
    return [
        {
            "key": key,
            "value": overrides.get(key, spec["value"]),
            "default": spec["value"],
            "unit": spec.get("unit"),
            "description": spec.get("description", ""),
            "min": spec.get("min"),
            "max": spec.get("max"),
            "overridden": key in overrides,
            "data_label": "assumption",
        }
        for key, spec in specs.items()
    ]


def value_map(engine: Engine | None) -> dict[str, float]:
    return {item["key"]: float(item["value"]) for item in current_values(engine)}


def set_value(engine: Engine, key: str, value: Any) -> dict[str, Any]:
    spec = editable_specs().get(key)
    if spec is None:
        raise KeyError(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise AssumptionError("value must be a number")
    lo, hi = spec.get("min"), spec.get("max")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise AssumptionError(f"value must be between {lo} and {hi}")
    stmt = pg_insert(AssumptionOverride).values(key=key, value=value)
    stmt = stmt.on_conflict_do_update(
        index_elements=[AssumptionOverride.key],
        set_={"value": stmt.excluded.value, "updated_at": stmt.excluded.updated_at},
    )
    with engine.begin() as conn:
        conn.execute(stmt)
    return next(item for item in current_values(engine) if item["key"] == key)
