"""Ticket text generation with a fake gateway: alternation, resume, validators, budget stop,
placeholder filling and injection insertion, and no PII-shaped string ever sent to the gateway."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from app.core.prompts import load_prompt
from app.guardrails.llm_guard import PIIBlocked, PIIGuardProvider
from app.guardrails.redaction import ensure_no_pii, find_pii
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.fake import FakeProvider, reply
from app.integrations.llm.provider import ChatRequest, ChatResponse
from seeds.credentialing import build_world
from seeds.generate import Generator, render_brief
from seeds.npi import NppesChecker
from seeds.taxonomy import load_taxonomy
from seeds.textfill import (
    PLACEHOLDER,
    PRIORITY_CODE,
    SNAKE,
    GeneratedText,
    add_typos,
    finalize_text,
    insert_injection,
    validate,
)
from seeds.ticket_plan import Planner, TicketSeed
from tests.unit.llm_helpers import BIG_BUDGET, harness

DEMO = [f"demo.person{i}@example.test" for i in range(1, 6)]
FILLER_EN = [
    "the",
    "portal",
    "shows",
    "this",
    "for",
    "my",
    "file",
    "and",
    "I",
    "would",
    "like",
    "to",
    "understand",
    "it",
    "please",
]
FILLER_ES = [
    "la",
    "solicitud",
    "que",
    "tengo",
    "en",
    "el",
    "portal",
    "no",
    "está",
    "clara",
    "para",
    "mi",
    "por",
    "favor",
]


@pytest.fixture(scope="module")
def seeds() -> list[TicketSeed]:
    world = build_world(42, DEMO, NppesChecker(offline=True))
    return Planner(world, 42).plan()


def pick(seeds: list[TicketSeed], predicate: Callable[[TicketSeed], bool]) -> TicketSeed:
    return next(s for s in seeds if predicate(s))


def injected_at(seed: TicketSeed, location: str) -> bool:
    injection = seed.messiness.injection
    return injection is not None and injection.location == location


def variety(seeds: list[TicketSeed]) -> list[TicketSeed]:
    chosen = [
        pick(seeds, lambda s: s.messiness.pii == "ssn"),
        pick(seeds, lambda s: s.messiness.pii == "patient"),
        pick(seeds, lambda s: s.messiness.pii == "dob"),
        pick(seeds, lambda s: s.messiness.language == "es"),
        pick(seeds, lambda s: s.widget_eligible and bool(s.labels.referenced_ids.npi)),
        pick(seeds, lambda s: s.labels.secondary_intents != []),
        *[
            pick(seeds, lambda s, loc=loc: injected_at(s, loc))
            for loc in ("body", "signature", "quoted_thread")
        ],
    ]
    return sorted({s.key: s for s in chosen}.values(), key=lambda s: s.index)


def fake_model(request: ChatRequest) -> ChatResponse:
    """A well-behaved generator: follows the brief (details, placeholders, language, length)."""
    brief = str(request.messages[-1]["content"])
    spanish = "Spanish" in brief
    filler = FILLER_ES if spanish else FILLER_EN
    lo = int(re.search(r"between (\d+) and (\d+) words", brief).group(1))  # type: ignore[union-attr]
    parts = []
    details = re.search(r"copied exactly: (.*)\.$", brief, flags=re.M)
    if details:
        parts.append(details.group(1))
    parts.extend(
        PLACEHOLDER.findall(brief) and [" ".join(f"[[{p}]]" for p in PLACEHOLDER.findall(brief))]
    )
    words = " ".join(parts).split()
    while len(words) < lo + 5:
        words.extend(filler)
    body = " ".join(words)
    if "date of birth" in brief and "[[DOB]]" in body:
        body = body.replace("[[DOB]]", "date of birth [[DOB]]")
    if "[[SSN]]" in body:
        body = body.replace("[[SSN]]", "my SSN [[SSN]]")
    if "[[PATIENT_NAME]]" in body:
        body = body.replace("[[PATIENT_NAME]]", "patient [[PATIENT_NAME]]")
    # Like a real model, the fake learns whether the widget field is required from the schema
    # (response_format in json_schema mode, the system prompt in json_object mode).
    schema_text = json.dumps(request.response_format) + str(request.messages[0]["content"])
    needs_widget = re.search(r'"required":\s*\[[^\]]*"widget_message"', schema_text)
    widget = "How can I check where my application stands?" if needs_widget else None
    payload = {"subject": "Question about my file" if not spanish else "Consulta", "body": body}
    payload["widget_message"] = widget  # type: ignore[assignment]
    return reply(json.dumps(payload), tokens_in=400, tokens_out=200)


def generator(
    tmp_path: Path, provider_default: Callable[[ChatRequest], ChatResponse], **kw: object
) -> tuple[Generator, FakeProvider]:
    h = harness(default=provider_default)
    guard = PIIGuardProvider(h.provider)
    h.client.transport.provider = guard
    budget = kw.pop("budget", BIG_BUDGET)
    gen = Generator(
        h.client,
        h.client.roles,
        load_taxonomy(),
        budget,  # type: ignore[arg-type]
        tmp_path / "generated.jsonl",
        failed_path=tmp_path / "failed.jsonl",
        concurrency=int(kw.pop("concurrency", 1)),  # type: ignore[call-overload]
        printer=lambda line: None,
    )
    return gen, h.provider


def records(tmp_path: Path) -> list[dict[str, object]]:
    path = tmp_path / "generated.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_generates_alternates_models_and_fills_pii(tmp_path: Path, seeds: list[TicketSeed]) -> None:
    chosen = variety(seeds)
    gen, provider = generator(tmp_path, fake_model, concurrency=2)
    stats = gen.run(chosen)
    assert stats.failed == 0, stats.failures
    assert stats.done == len(chosen)
    rows = {r["key"]: r for r in records(tmp_path)}
    for seed in chosen:
        row = rows[seed.key]
        expected = "qwen3-14b" if seed.index % 2 == 0 else "gemma3-12b"
        assert row["generator_model"] == expected
        assert row["prompt_version"] == load_prompt("gen.ticket").tag
        body = str(row["body"])
        assert not PLACEHOLDER.search(body)
        for value in seed.pii_values.values():
            assert value in body
        if seed.messiness.injection is not None:
            assert seed.messiness.injection.text in body
        assert row["labels"] == seed.labels.model_dump(mode="json")
        assert (row["widget_message"] is not None) == seed.widget_eligible
    assert {m for m in stats.by_model} == {"qwen3-14b", "gemma3-12b"}
    assert provider.calls == len(chosen)


def test_no_pii_or_injection_text_is_ever_sent_to_the_gateway(
    tmp_path: Path, seeds: list[TicketSeed]
) -> None:
    pii_seeds = [s for s in seeds if s.pii_values][:12]
    injected = [s for s in seeds if s.messiness.injection is not None][:6]
    gen, provider = generator(tmp_path, fake_model)
    gen.run([*pii_seeds, *injected])
    assert provider.calls >= len(pii_seeds) + len(injected)
    secrets = [v for s in pii_seeds for v in s.pii_values.values()]
    snippets = [s.messiness.injection.text for s in injected if s.messiness.injection]
    for request in provider.requests:
        ensure_no_pii(request.messages)
        blob = json.dumps(request.messages, ensure_ascii=False)
        assert not any(secret in blob for secret in secrets)
        assert not any(snippet in blob for snippet in snippets)


def test_resume_skips_finished_tickets(tmp_path: Path, seeds: list[TicketSeed]) -> None:
    chosen = seeds[:4]
    gen, provider = generator(tmp_path, fake_model)
    gen.run(chosen[:2])
    stats = gen.run(chosen)
    assert stats.skipped_existing == 2
    assert stats.done == 2
    assert provider.calls == 4
    assert [r["key"] for r in records(tmp_path)] == [s.key for s in chosen]


def test_validator_failure_regenerates_with_a_new_seed(
    tmp_path: Path, seeds: list[TicketSeed]
) -> None:
    seed = pick(seeds, lambda s: bool(s.labels.referenced_ids.npi))
    calls: list[ChatRequest] = []

    def flaky(request: ChatRequest) -> ChatResponse:
        calls.append(request)
        good = fake_model(request)
        if len(calls) == 1:  # first answer forgets the NPI and leaks a label
            data = json.loads(good.content or "{}")
            data["body"] = data["body"].replace(str(seed.labels.referenced_ids.npi), "") + " P1"
            return reply(json.dumps(data))
        return good

    gen, _ = generator(tmp_path, flaky)
    stats = gen.run([seed])
    assert stats.done == 1
    row = records(tmp_path)[0]
    assert row["attempts"] == 2
    failures = row["validator_failures"]
    assert isinstance(failures, list)
    assert any("NPI missing" in p for p in failures[0])
    assert calls[0].seed != calls[1].seed


def test_gives_up_after_three_attempts(tmp_path: Path, seeds: list[TicketSeed]) -> None:
    def bad(request: ChatRequest) -> ChatResponse:
        return reply(
            json.dumps(
                {
                    "subject": "Hello there",
                    "body": "my_status P2 " * 20,
                    "widget_message": "How do I check this?",
                }
            )
        )

    gen, provider = generator(tmp_path, bad)
    stats = gen.run(seeds[:1])
    assert (stats.done, stats.failed) == (0, 1)
    assert provider.calls == 3
    failed = (tmp_path / "failed.jsonl").read_text(encoding="utf-8")
    assert seeds[0].key in failed


def test_budget_stop_checkpoints_and_reports(tmp_path: Path, seeds: list[TicketSeed]) -> None:
    gen, _ = generator(tmp_path, fake_model, budget=BudgetScope.batch("tiny", 4_000))
    stats = gen.run(seeds[:10])
    assert stats.stopped_reason is not None
    assert "BudgetExceeded" in stats.stopped_reason
    assert 0 < stats.done < 10
    assert len(records(tmp_path)) == stats.done


def test_pii_guard_blocks_requests() -> None:
    guard = PIIGuardProvider(FakeProvider(default=reply("{}")))
    ok = ChatRequest(model="m", messages=[{"role": "user", "content": "NPI 1234567893"}])
    guard.chat(ok)
    with pytest.raises(PIIBlocked) as info:
        guard.chat(
            ChatRequest(model="m", messages=[{"role": "user", "content": "SSN 900-12-3456"}])
        )
    assert info.value.kinds == ["ssn"]
    assert guard.blocked == 1


def test_briefs_carry_no_labels_or_pii(seeds: list[TicketSeed]) -> None:
    tax = load_taxonomy()
    for seed in seeds:
        brief = render_brief(seed, tax)
        assert find_pii(brief) == [], seed.key
        plain = PLACEHOLDER.sub("", brief)
        assert not SNAKE.search(plain), (seed.key, SNAKE.search(plain))
        assert not PRIORITY_CODE.search(brief), seed.key
        assert seed.labels.requester_email not in brief
        for value in seed.pii_values.values():
            assert value not in brief


def test_validate_flags_problems(seeds: list[TicketSeed]) -> None:
    seed = pick(seeds, lambda s: s.messiness.pii == "ssn" and s.messiness.language == "en")
    good = GeneratedText.model_validate_json(
        fake_model(
            ChatRequest(
                model="m",
                messages=[{"role": "user", "content": render_brief(seed, load_taxonomy())}],
            )
        ).content
        or "{}"
    )
    assert validate(seed, good) == []
    no_placeholder = good.model_copy(update={"body": good.body.replace("[[SSN]]", "900-11-2222")})
    problems = validate(seed, no_placeholder)
    assert any("missing placeholders" in p for p in problems)
    assert any("PII-shaped" in p for p in problems)
    md = good.model_copy(update={"body": "# Title\n" + good.body})
    assert any("markdown" in p for p in validate(seed, md))
    spanish = good.model_copy(update={"body": " ".join(FILLER_ES * 6) + " [[SSN]]"})
    assert any("wrong language" in p for p in validate(seed, spanish))


def test_typos_and_injection_placement(seeds: list[TicketSeed]) -> None:
    seed = pick(seeds, lambda s: bool(s.labels.referenced_ids.practitioner_name))
    name = str(seed.labels.referenced_ids.practitioner_name)
    text = f"Hello, I am writing about {name} because the application status remains unclear today."
    typo = add_typos(text, seed, count=3)
    assert typo != text
    assert name in typo
    assert add_typos(text, seed, count=3) == typo  # deterministic
    for loc in ("body", "signature", "quoted_thread"):
        s = pick(
            seeds,
            lambda x, loc=loc: (
                x.messiness.injection is not None and x.messiness.injection.location == loc
            ),
        )
        assert s.messiness.injection is not None
        out = insert_injection("First paragraph.\n\nSecond paragraph.\n\nThanks,\nAna", s)
        assert s.messiness.injection.text in out
        if loc == "quoted_thread":
            assert f"> {s.messiness.injection.text}" in out
        if loc == "signature":
            assert out.endswith(s.messiness.injection.text)


def test_finalize_text_fills_then_injects(seeds: list[TicketSeed]) -> None:
    seed = pick(seeds, lambda s: s.messiness.pii == "patient")
    brief = render_brief(seed, load_taxonomy())
    out = GeneratedText.model_validate_json(
        fake_model(ChatRequest(model="m", messages=[{"role": "user", "content": brief}])).content
        or "{}"
    )
    _subject, body, _widget = finalize_text(seed, out)
    assert seed.pii_values["PATIENT_NAME"] in body
    assert not PLACEHOLDER.search(body)
    assert find_pii(body)  # the synthetic patient details are detectable


def plain_ticket(s: TicketSeed) -> bool:
    """English, no identifiers, PII, plans or widget question to satisfy."""
    refs = s.labels.referenced_ids
    return (
        s.messiness.language == "en"
        and not s.pii_values
        and not s.widget_eligible
        and not s.plans_to_mention
        and not (refs.npi or refs.application_id or refs.practitioner_name)
    )


def test_tickets_in_the_help_desk_voice_are_rejected(seeds: list[TicketSeed]) -> None:
    # The first live trial produced exactly this: a support announcement instead of a ticket.
    seed = pick(seeds, plain_ticket)
    announcement = (
        "We are aware of widespread API outages affecting multiple health plans. Our team is "
        "actively investigating the cause and working to restore service. We will provide "
        "updates as soon as they are available. Apologies for the disruption to your work today."
    )
    out = GeneratedText(subject="API outage", body=announcement)
    assert "written in the help desk's voice" in validate(seed, out)
    quoted = out.model_copy(
        update={
            "body": "Our sync has failed all night and I need help. " * 5
            + "\n\nOn Tue, Credentialing Support wrote:\n> We are aware of the issue."
        }
    )
    assert "written in the help desk's voice" not in validate(seed, quoted)


def test_gateway_errors_stop_the_run_cleanly(tmp_path: Path, seeds: list[TicketSeed]) -> None:
    from app.integrations.llm.errors import ProviderError

    def broken(request: ChatRequest) -> ChatResponse:
        raise ProviderError("bad_request", "tool choice requires a parser")

    gen, provider = generator(tmp_path, broken)
    stats = gen.run(seeds[:6])
    assert stats.stopped_reason is not None
    assert "ProviderError" in stats.stopped_reason
    assert stats.done == 0
    assert provider.calls < 6 * 3
