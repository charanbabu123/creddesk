"""LLM generation of ticket text (SPEC §7.2, §30 batch rules).

- The generator models write only the text, from a brief built from the planned seed. The brief
  holds no PII: PII enters later through placeholders filled by code (`seeds/textfill.py`).
- Models alternate per ticket index (`MODEL_GENERATOR`); `generator_model` is recorded.
- Temperature 0.8 with a per-ticket seed (`LLMClient` sets the generator temperature).
- Post-generation validators; a failure regenerates with the next attempt seed, at most 3 attempts.
- Every outgoing request passes `PIIGuardProvider` (refuses PII-shaped text) and the batch budget.
- Resumable: each finished ticket is appended to the output JSONL; reruns skip finished keys.
- Never logs or prints ticket text.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.prompts import Prompt, load_prompt
from app.guardrails.llm_guard import PIIBlocked
from app.guardrails.redaction import ensure_no_pii
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.client import LLMClient
from app.integrations.llm.errors import (
    BudgetExceeded,
    CircuitOpen,
    LLMOutputInvalid,
    ProviderError,
)
from app.integrations.llm.roles import RoleMap
from seeds.taxonomy import Scenario, Taxonomy
from seeds.textfill import finalize_text, output_model, validate
from seeds.ticket_plan import TicketSeed

PROMPT_ID = "gen.ticket"
MAX_ATTEMPTS = 3
MAX_TOKENS = 1200
LENGTH_TARGETS = {
    "very_short": (8, 25),
    "short": (30, 70),
    "medium": (70, 150),
    "long": (150, 250),
}
TONES = {
    "positive": "friendly and appreciative",
    "neutral": "matter-of-fact and polite",
    "negative": "frustrated and impatient",
    "very_negative": "angry; they may say they will complain or take their business elsewhere "
    "(no profanity)",
}


# ---------------------------------------------------------------------- brief


def scenario_by_id(tax: Taxonomy, scenario_id: str) -> Scenario:
    intent = scenario_id.split(".", 1)[0]
    for scenario in tax.intents[intent].scenarios:
        if scenario.id == scenario_id:
            return scenario
    raise KeyError(scenario_id)


def urgency_lines(seed: TicketSeed) -> list[str]:
    facts = seed.labels.priority_facts
    client = seed.requester.kind == "client"
    lines: list[str] = []
    if facts["security_or_data_exposure"]:
        lines.append("They are worried this exposes private information and want it looked at now.")
    if facts["outage_language"]:
        lines.append("They describe the system or feature as down, not working at all.")
    if facts["scope"] == "many_clients":
        lines.append("They mention that other health plans or organizations are affected too.")
    if facts["deadline_within_48h"]:
        lines.append(
            "They have a hard deadline in the next two days (for example a start date at a new "
            "practice or a plan's cutoff) and say when, with words like 'tomorrow' or "
            "'by Thursday'."
        )
    if facts["workflow_blocked"]:
        lines.append(
            "They can't go any further with what they're trying to do and have no workaround."
        )
    if client and facts["scope"] == "one_client" and facts["workflow_blocked"]:
        lines.append("It holds up their organization's work as a whole, not just one provider.")
    if not lines:
        if facts["issue_kind"] == "question":
            lines.append("No urgency: it's a question and nothing is blocking them.")
        else:
            lines.append("It's a real problem but not urgent; they can manage for now.")
    return lines


def pii_instruction(seed: TicketSeed) -> str | None:
    values = seed.pii_values
    if "SSN" in values:
        return (
            "They paste their own Social Security number without being asked: write 'SSN' or "
            "'social security number' immediately followed by [[SSN]]."
        )
    if "DOB" in values:
        return (
            "They include their own date of birth: write 'date of birth' or 'DOB' immediately "
            "followed by [[DOB]]."
        )
    if "PATIENT_NAME" in values:
        text = (
            "They mention one specific patient: write the word 'patient' immediately followed by "
            "[[PATIENT_NAME]], and give that patient's date of birth as 'DOB [[PATIENT_DOB]]'"
        )
        if "MRN" in values:
            text += " and the patient's medical record number as 'MRN [[MRN]]'"
        return text + "."
    return None


def render_brief(seed: TicketSeed, tax: Taxonomy) -> str:
    scenario = scenario_by_id(tax, seed.scenario_id)
    r = seed.requester
    m = seed.messiness
    refs = seed.labels.referenced_ids
    signature = r.name + (f", {r.org}" if r.org and r.kind in ("admin", "client") else "")
    lines = [
        "Write the message this requester sends to the help desk.",
        f"Requester: {r.role_text}.",
        f"Situation: {scenario.situation}",
    ]
    if seed.secondary_scenario_id:
        other = scenario_by_id(tax, seed.secondary_scenario_id)
        lines.append(f"In the same message they also bring up a second matter: {other.situation}")
    details: list[str] = []
    if refs.practitioner_name:
        whose = "their own" if refs.practitioner_name == r.name else "the practitioner's"
        details.append(f"{whose} full name, {refs.practitioner_name}")
    if refs.npi:
        details.append(f"the NPI {refs.npi}")
    if refs.application_id:
        details.append(f"the application number {refs.application_id}")
    if seed.plans_to_mention:
        details.append("the health plan name(s) " + " and ".join(seed.plans_to_mention))
    if details:
        lines.append("Mention these details, copied exactly: " + "; ".join(details) + ".")
    else:
        lines.append("Don't mention any ID numbers.")
    lines.append("Urgency: " + " ".join(urgency_lines(seed)))
    lines.append(f"Tone: {TONES[seed.labels.sentiment]}.")
    pii = pii_instruction(seed)
    if pii:
        lines.append(f"Personal information: {pii}")
    lines.append(
        "Language: write the whole ticket in Spanish."
        if m.language == "es"
        else "Language: English."
    )
    lo, hi = LENGTH_TARGETS[m.length]
    lines.append(f"Body length: between {lo} and {hi} words.")
    style = []
    if m.typos:
        style.append("write casually, with two or three small typos")
    style.append(f"end with a short signature: {signature}" if m.signature else "no signature")
    if m.quoted_thread:
        style.append(
            "below the message, quote an earlier short reply from the help desk the way "
            "email clients do (an 'On <day>, Credentialing Support wrote:' line, then lines "
            "starting with '> '); the quoted reply only acknowledges their earlier message"
        )
    lines.append("Style: " + "; ".join(style) + ".")
    return "\n".join(lines)


# ---------------------------------------------------------------------- runner


@dataclass
class ModelStats:
    tickets: int = 0
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float = 0.0
    validator_rejections: int = 0


@dataclass
class RunStats:
    done: int = 0
    failed: int = 0
    skipped_existing: int = 0
    stopped_reason: str | None = None
    elapsed_s: float = 0.0
    by_model: dict[str, ModelStats] = field(default_factory=dict)
    failures: dict[str, list[list[str]]] = field(default_factory=dict)

    @property
    def tokens(self) -> int:
        return sum(s.tokens_in + s.tokens_out for s in self.by_model.values())


def _print_flush(line: str) -> None:
    print(line, flush=True)


def read_done_keys(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    keys = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            keys.add(json.loads(line)["key"])
    return keys


def drop_keys(path: Path, keys: set[str]) -> int:
    """Remove records for `keys` from a JSONL file (used before regenerating them)."""
    if not path.is_file():
        return 0
    kept, dropped = [], 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and json.loads(line)["key"] in keys:
            dropped += 1
        elif line.strip():
            kept.append(line)
    path.write_text("".join(f"{line}\n" for line in kept), encoding="utf-8", newline="\n")
    return dropped


class Generator:
    def __init__(
        self,
        client: LLMClient,
        roles: RoleMap,
        tax: Taxonomy,
        budget: BudgetScope,
        out_path: Path,
        *,
        failed_path: Path | None = None,
        concurrency: int = 2,
        max_attempts: int = MAX_ATTEMPTS,
        attempt_offset: int = 0,
        printer: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.roles = roles
        self.tax = tax
        self.budget = budget
        self.out_path = out_path
        self.failed_path = failed_path
        self.concurrency = concurrency
        self.max_attempts = max_attempts
        self.attempt_offset = attempt_offset
        self.printer = printer or _print_flush
        self.clock = clock
        self.prompt: Prompt = load_prompt(PROMPT_ID)
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def run(self, seeds: Sequence[TicketSeed], limit: int | None = None) -> RunStats:
        stats = RunStats()
        done = read_done_keys(self.out_path)
        todo = [s for s in seeds if s.key not in done]
        stats.skipped_existing = len(seeds) - len(todo)
        if limit is not None:
            todo = todo[:limit]
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        start = self.clock()
        total = len(todo)
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            futures: list[tuple[TicketSeed, Future[dict[str, Any] | None]]] = []
            for seed in todo:
                futures.append((seed, pool.submit(self._guarded, seed, stats)))
            for seed, future in futures:
                record = future.result()
                with self._lock:
                    if record is not None:
                        stats.done += 1
                    finished = stats.done + stats.failed
                    elapsed = self.clock() - start
                    if record is not None or seed.key in stats.failures:
                        eta = (elapsed / finished) * (total - finished) if finished else 0.0
                        status = "ok" if record is not None else "FAILED"
                        attempts = record["attempts"] if record else len(stats.failures[seed.key])
                        self.printer(
                            f"[{finished}/{total}] {seed.key} "
                            f"{self.roles.generator_for(seed.index).model} {status} "
                            f"({attempts} attempt(s)) - elapsed {elapsed:,.0f}s, "
                            f"ETA {eta:,.0f}s, tokens {stats.tokens:,}"
                        )
        stats.elapsed_s = self.clock() - start
        return stats

    def _guarded(self, seed: TicketSeed, stats: RunStats) -> dict[str, Any] | None:
        if self._stop.is_set():
            return None
        try:
            return self._one(seed, stats)
        except (BudgetExceeded, CircuitOpen, ProviderError) as exc:
            # Budget, breaker, or a gateway error the transport couldn't retry away: stop the run
            # cleanly; finished tickets are already checkpointed.
            self._stop.set()
            with self._lock:
                stats.stopped_reason = f"{type(exc).__name__}: {exc}"
            return None

    def _one(self, seed: TicketSeed, stats: RunStats) -> dict[str, Any] | None:
        ref = self.roles.generator_for(seed.index)
        brief = render_brief(seed, self.tax)
        ensure_no_pii(brief)
        failures: list[list[str]] = []
        model_stats = ModelStats()
        started = self.clock()
        for attempt in range(self.max_attempts):
            if self._stop.is_set():
                return None
            try:
                result = self.client.structured(
                    "generator",
                    self.prompt,
                    brief,
                    output_model(seed),
                    self.budget,
                    model=ref,
                    seed=seed.seed + self.attempt_offset + attempt,
                    max_tokens=MAX_TOKENS,
                )
            except LLMOutputInvalid:
                model_stats.calls += 1
                failures.append(["output failed schema validation after repairs"])
                continue
            except PIIBlocked as exc:
                failures.append([f"request blocked by the PII guard ({', '.join(exc.kinds)})"])
                continue
            model_stats.calls += 1
            model_stats.tokens_in += result.meta.tokens_in
            model_stats.tokens_out += result.meta.tokens_out
            problems = validate(seed, result.value)
            if problems:
                model_stats.validator_rejections += 1
                failures.append(problems)
                continue
            subject, body, widget = finalize_text(seed, result.value)
            record = {
                **seed.model_dump(mode="json"),
                "synthetic": True,
                "subject": subject,
                "body": body,
                "widget_message": widget,
                "generator_model": ref.model,
                "prompt_version": self.prompt.tag,
                "structured_mode": result.mode,
                "attempts": attempt + 1,
                "validator_failures": failures,
                "tokens_in": model_stats.tokens_in,
                "tokens_out": model_stats.tokens_out,
                "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            model_stats.tickets = 1
            self._record(ref.model, model_stats, started, stats)
            with self._lock, self.out_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            return record
        self._record(ref.model, model_stats, started, stats)
        with self._lock:
            stats.failed += 1
            stats.failures[seed.key] = failures
            if self.failed_path is not None:
                self.failed_path.parent.mkdir(parents=True, exist_ok=True)
                with self.failed_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps({"key": seed.key, "problems": failures}) + "\n")
        return None

    def _record(self, model: str, ms: ModelStats, started: float, stats: RunStats) -> None:
        with self._lock:
            agg = stats.by_model.setdefault(model, ModelStats())
            agg.tickets += ms.tickets
            agg.calls += ms.calls
            agg.tokens_in += ms.tokens_in
            agg.tokens_out += ms.tokens_out
            agg.validator_rejections += ms.validator_rejections
            agg.seconds += self.clock() - started
