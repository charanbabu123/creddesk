"""Fake generated tickets for dataset-tool tests: planned seeds plus template text (no LLM)."""

from __future__ import annotations

from functools import cache
from typing import Any

from seeds.credentialing import build_world
from seeds.generate import scenario_by_id
from seeds.npi import NppesChecker
from seeds.taxonomy import load_taxonomy
from seeds.ticket_plan import Planner, TicketSeed

DEMO = [f"demo.person{i}@example.test" for i in range(1, 6)]


@cache
def planned() -> tuple[TicketSeed, ...]:
    return tuple(Planner(build_world(42, DEMO, NppesChecker(offline=True)), 42).plan())


def fake_record(seed: TicketSeed, generator: str | None = None) -> dict[str, Any]:
    tax = load_taxonomy()
    situation = scenario_by_id(tax, seed.scenario_id).situation
    refs = seed.labels.referenced_ids
    details = " ".join(v for v in (refs.practitioner_name, refs.npi, refs.application_id) if v)
    body = f"Hello, {situation} {details} Thanks, {seed.requester.name}"
    return {
        **seed.model_dump(mode="json"),
        "synthetic": True,
        "subject": situation.split(",")[0][:60],
        "body": body,
        "widget_message": "How do I check where my application stands?"
        if seed.widget_eligible
        else None,
        "generator_model": generator or ("qwen3-14b" if seed.index % 2 == 0 else "gemma3-12b"),
        "prompt_version": "gen.ticket@2",
        "attempts": 1,
        "validator_failures": [],
    }


def fake_records() -> list[dict[str, Any]]:
    return [fake_record(s) for s in planned()]
