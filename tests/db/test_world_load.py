"""Loading the synthetic world into the mock credentialing tables (migration 0002)."""

from __future__ import annotations

import pytest
from sqlalchemy import Engine, func, select

from app.db import models as m
from seeds.credentialing import TablesNotEmpty, build_world, load_world
from seeds.npi import AllAbsentChecker


def test_load_counts_refusal_and_replace(engine: Engine) -> None:
    world = build_world(7, None, AllAbsentChecker())
    counts = load_world(engine, world)
    assert counts["practitioners"] == 300
    assert counts["applications"] == 400

    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(m.Practitioner)).scalar_one() == 300
        assert conn.execute(select(func.count()).select_from(m.AdminLink)).scalar_one() == len(
            world.links
        )
        statuses = conn.execute(select(m.Application.status).distinct()).scalars().all()
        assert set(statuses) <= {a.status for a in world.applications}

    with pytest.raises(TablesNotEmpty):
        load_world(engine, world)

    assert load_world(engine, world, replace=True)["missing_items"] == len(world.missing_items)
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(m.MissingItem)).scalar_one() == len(
            world.missing_items
        )
