"""Capability probe: `uv run python -m app.integrations.llm.probe` (SPEC §30).

Per configured model: model listing and max context, basic chat, thinking control
(chat_template_kwargs vs /no_think), JSON schema and JSON mode enforcement, native tool calling,
streaming (TTFT), seed (accepted + repeatable), logprobs pass-through, response header names, and
latency/throughput at concurrency 1 and 2. Small by design (a hard cap of 30k tokens), sent through
the concurrency limiter, with an `llm_calls` row per request (budget `batch:probe-<ts>`) when the DB
is up.

Writes `config/model_capabilities.yaml` (keeping manual `max_context_override` values) and
`docs/PROVIDER_CAPABILITIES.md`, both scrubbed and checked for the gateway hostname first. Where the
docs and this probe disagree, the probe wins.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from app.core.logging import configure_logging
from app.core.prompts import Prompt, load_prompt
from app.core.scrub import Scrubber, build_scrubber_from_settings, configure_scrubber
from app.core.settings import Settings, get_settings
from app.integrations.llm.budget import CHARS_PER_TOKEN, BudgetScope, estimate_tokens
from app.integrations.llm.capabilities import (
    CAPABILITIES_PATH,
    ModelCapabilities,
    StructuredMode,
    ThinkingControl,
    ToolMode,
)
from app.integrations.llm.errors import LLMError, ProviderError
from app.integrations.llm.factory import LLMStack, build_llm_stack
from app.integrations.llm.parsing import JSONExtractError, extract_json, strip_think
from app.integrations.llm.provider import ChatRequest, ChatResponse, StreamResult
from app.integrations.llm.records import LLMCallRecord
from app.integrations.llm.roles import ModelRef, RoleMap
from app.integrations.llm.transport import CallStats

DOC_PATH = Path(__file__).resolve().parents[3] / "docs" / "PROVIDER_CAPABILITIES.md"
PROBE_TOKEN_CAP = 30_000
BENCH_REQUESTS = 8
BENCH_MAX_TOKENS = 200
_THINK_CONTENT = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)
_INTERESTING_HEADER = re.compile(
    r"^(x-|.*(latency|model|provider|request-id|ratelimit|retry|trace)).*", re.IGNORECASE
)
_SEED = 1234


class ProbeCity(BaseModel):
    city: str
    country: str
    is_capital: bool


WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    },
}


@dataclass
class Check:
    status: str
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.status} ({self.detail})" if self.detail else self.status


@dataclass
class Bench:
    concurrency: int
    ok: int = 0
    failed: int = 0
    p50_ms: float | None = None
    p95_ms: float | None = None
    per_request_tok_s: float | None = None
    aggregate_tok_s: float | None = None
    wall_s: float | None = None
    # Mean output tokens per request. A model that ignores `max_tokens` writes more than the cap,
    # so latencies are only comparable between models with similar output sizes.
    mean_tokens_out: int | None = None


@dataclass
class ModelReport:
    configured: str
    gateway_name: str
    listed: bool
    listing_note: str = ""
    # The provider-prefixed id from /v1/models. Used only if the bare name doesn't resolve; never
    # written to committed files otherwise (operator prefixes can name internal infrastructure).
    listed_name: str | None = None
    max_context: int | None = None
    max_tokens: Check = field(default_factory=lambda: Check("not run"))
    max_tokens_enforced: bool = False
    structured_tokens_out: int | None = None  # as reported by usage
    structured_reasoning: bool | None = None
    structured_reasoning_est: int | None = None  # chars / 3.5 of the reasoning text
    basic: Check = field(default_factory=lambda: Check("not run"))
    thinks_by_default: bool = False
    thinking_control: ThinkingControl = "none"
    thinking: Check = field(default_factory=lambda: Check("not run"))
    kwargs_accepted: bool | None = None
    json_schema: Check = field(default_factory=lambda: Check("not run"))
    json_object: Check = field(default_factory=lambda: Check("not run"))
    structured_mode: StructuredMode = "prompt"
    tools: Check = field(default_factory=lambda: Check("not run"))
    tool_mode: ToolMode = "json_actions"
    streaming: Check = field(default_factory=lambda: Check("not run"))
    ttft_ms: int | None = None
    usage_in_stream: bool | None = None
    seed: Check = field(default_factory=lambda: Check("not run"))
    seed_accepted: bool = False
    seed_repeatable: bool | None = None
    logprobs: Check = field(default_factory=lambda: Check("not run"))
    logprobs_ok: bool = False
    top_logprobs_ok: bool = False
    resolved_model: str | None = None
    header_names: set[str] = field(default_factory=set)
    upstream_latency_header: bool = False
    benches: list[Bench] = field(default_factory=list)
    tokens: int = 0
    calls: int = 0


def detect_thinking(response: ChatResponse) -> bool:
    if response.reasoning and response.reasoning.strip():
        return True
    content = response.content or ""
    if any(m.group(1).strip() for m in _THINK_CONTENT.finditer(content)):
        return True
    rest = _THINK_CONTENT.sub("", content)  # empty blocks (from /no_think) are not thinking
    lowered = rest.lower()
    if "<think>" in lowered:
        return True  # unterminated (truncated) reasoning
    close_at = lowered.find("</think>")
    return close_at > 0 and bool(rest[:close_at].strip())  # stray close: reasoning before it


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return float("nan")
    rank = (len(ordered) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


class Prober:
    def __init__(self, stack: LLMStack, scope: BudgetScope, scrubber: Scrubber) -> None:
        self.stack = stack
        self.scope = scope
        self.scrubber = scrubber
        self._lock = threading.Lock()  # the benchmark updates reports from two threads

    # ---------------------------------------------------------------- plumbing

    def say(self, text: str) -> None:
        print(self.scrubber.scrub(text), flush=True)

    def _short(self, err: Exception) -> str:
        return self.scrubber.scrub(str(err))[:160]

    def call(
        self,
        report: ModelReport,
        prompt: Prompt,
        *,
        user_suffix: str = "",
        thinking_off: bool = True,
        **params: Any,
    ) -> ChatResponse:
        """One guarded request + one `llm_calls` row. Raises `LLMError` on failure."""
        messages = [{"role": "user", "content": prompt.text.strip() + user_suffix}]
        messages, extra_body = self._thinking(report, messages, thinking_off, params)
        request = ChatRequest(
            model=report.gateway_name, messages=messages, extra_body=extra_body, **params
        )
        stats = CallStats()
        status = "ok"
        error_kind: str | None = None
        try:
            response = self.stack.transport.send(request, self.scope, stats)
        except LLMError as err:
            status = "error"
            error_kind = err.kind if isinstance(err, ProviderError) else type(err).__name__
            raise
        finally:
            with self._lock:
                report.calls += 1
                report.tokens += stats.tokens
                report.header_names |= {
                    h for h in stats.header_names if _INTERESTING_HEADER.match(h)
                }
            self.stack.recorder.record(
                LLMCallRecord(
                    role="probe",
                    provider=self.stack.transport.provider_name,
                    model=report.configured,
                    resolved_model=stats.resolved_model,
                    prompt_version=prompt.tag,
                    budget_key=self.scope.key,
                    status="ok" if status == "ok" else "error",
                    error_kind=error_kind,
                    tokens_in=stats.tokens_in,
                    tokens_out=stats.tokens_out,
                    latency_ms=stats.latency_ms,
                    upstream_latency_ms=stats.upstream_latency_ms,
                    retries=stats.retries,
                )
            )
        if response.resolved_model:
            report.resolved_model = response.resolved_model
        if response.upstream_latency_ms is not None:
            report.upstream_latency_header = True
        return response

    def _thinking(
        self,
        report: ModelReport,
        messages: list[dict[str, Any]],
        thinking_off: bool,
        params: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        extra_body: dict[str, Any] | None = params.pop("extra_body", None)
        if not thinking_off:
            return messages, extra_body
        if report.thinking_control == "chat_template_kwargs":
            extra_body = {**(extra_body or {}), "chat_template_kwargs": {"enable_thinking": False}}
        elif report.thinking_control == "no_think":
            messages = [{**messages[-1], "content": messages[-1]["content"] + "\n/no_think"}]
        return messages, extra_body

    # ---------------------------------------------------------------- checks

    def listing(self) -> tuple[dict[str, dict[str, Any]], str]:
        try:
            models = self.stack.provider.list_models()
        except LLMError as err:
            return {}, f"GET /v1/models failed: {self._short(err)}"
        return {str(m.get("id")): m for m in models if m.get("id")}, ""

    @staticmethod
    def match_model(name: str, listed: dict[str, dict[str, Any]]) -> tuple[str, bool, str]:
        if name in listed:
            return name, True, "listed as configured"
        suffix = [mid for mid in listed if mid.split("/")[-1] == name]
        if len(suffix) == 1:
            return suffix[0], True, "listed with a provider prefix"
        if len(suffix) > 1:
            return sorted(suffix)[0], True, f"{len(suffix)} provider-prefixed matches"
        return name, False, "not in /v1/models; using the configured name"

    @staticmethod
    def max_context(entry: dict[str, Any] | None) -> int | None:
        if not entry:
            return None
        for key in ("max_model_len", "context_length", "max_context_length", "context_window"):
            value = entry.get(key)
            if isinstance(value, int) and value > 0:
                return value
        return None

    def basic(self, report: ModelReport) -> bool:
        """Basic chat with the bare configured name; falls back to the listed prefixed name."""
        prompt = load_prompt("probe.basic")
        try:
            response = self.call(report, prompt, thinking_off=False, max_tokens=256, temperature=0)
        except LLMError as err:
            if not report.listed_name or report.listed_name == report.gateway_name:
                report.basic = Check("failed", self._short(err))
                return False
            report.gateway_name = report.listed_name
            report.listing_note += "; the bare name did not resolve, so the listed name is used"
            try:
                response = self.call(
                    report, prompt, thinking_off=False, max_tokens=256, temperature=0
                )
            except LLMError as err2:
                report.basic = Check("failed", self._short(err2))
                return False
        report.thinks_by_default = detect_thinking(response)
        text = strip_think(response.content)
        report.basic = Check(
            "ok",
            f"replied {text[:20]!r}; {response.tokens_out} output tokens"
            + ("; thinks by default" if report.thinks_by_default else ""),
        )
        return True

    def thinking(self, report: ModelReport) -> None:
        prompt = load_prompt("probe.thinking")
        params: dict[str, Any] = {"max_tokens": 96, "temperature": 0}
        kwargs_body = {"chat_template_kwargs": {"enable_thinking": False}}
        try:
            response = self.call(
                report, prompt, thinking_off=False, extra_body=dict(kwargs_body), **params
            )
            report.kwargs_accepted = True
            kwargs_ok = not detect_thinking(response) and "42" in strip_think(response.content)
        except ProviderError as err:
            report.kwargs_accepted = not err.unsupported
            kwargs_ok = False
        except LLMError:
            kwargs_ok = False
        if not report.thinks_by_default:
            report.thinking_control = "none"
            report.thinking = Check(
                "not needed",
                "no reasoning by default; chat_template_kwargs "
                + ("accepted" if report.kwargs_accepted else "rejected"),
            )
            return
        if kwargs_ok:
            report.thinking_control = "chat_template_kwargs"
            report.thinking = Check("chat_template_kwargs", "enable_thinking=false passed through")
            return
        try:
            response = self.call(
                report, prompt, user_suffix="\n/no_think", thinking_off=False, **params
            )
            if not detect_thinking(response) and "42" in strip_think(response.content):
                report.thinking_control = "no_think"
                report.thinking = Check("no_think", "kwargs had no effect; /no_think works")
                return
        except LLMError:
            pass
        report.thinking_control = "none"
        report.thinking = Check("none", "could not turn thinking off; <think> stripping only")

    def structured(self, report: ModelReport) -> None:
        prompt = load_prompt("probe.structured")
        schema_format = {
            "type": "json_schema",
            "json_schema": {"name": "ProbeCity", "schema": ProbeCity.model_json_schema()},
        }
        report.json_schema, response = self._structured_check(
            report, prompt, schema_format, lambda d: ProbeCity.model_validate(d)
        )
        if response is not None:
            report.structured_tokens_out = response.tokens_out
            report.structured_reasoning = detect_thinking(response)
            if response.reasoning:
                report.structured_reasoning_est = math.ceil(
                    len(response.reasoning) / CHARS_PER_TOKEN
                )
        report.json_object, _ = self._structured_check(
            report, prompt, {"type": "json_object"}, lambda d: d if isinstance(d, dict) else None
        )
        if report.json_schema.status == "enforced":
            report.structured_mode = "json_schema"
        elif report.json_object.status == "enforced":
            report.structured_mode = "json_object"
        else:
            report.structured_mode = "prompt"

    def _structured_check(
        self, report: ModelReport, prompt: Prompt, fmt: dict[str, Any], validate: Any
    ) -> tuple[Check, ChatResponse | None]:
        try:
            response = self.call(report, prompt, response_format=fmt, max_tokens=160, temperature=0)
        except ProviderError as err:
            return Check("rejected" if err.unsupported else "error", self._short(err)), None
        except LLMError as err:
            return Check("error", self._short(err)), None
        text = strip_think(response.content)
        try:
            value = validate(extract_json(text))
            if value is None:
                raise ValueError("not an object")
        except (JSONExtractError, ValidationError, ValueError):
            return Check(
                "not enforced", "accepted, but a prose prompt got non-conforming output"
            ), response
        try:
            json.loads(text)
            exact = True
        except json.JSONDecodeError:
            exact = False
        return Check(
            "enforced",
            "prose prompt still returned valid JSON" + ("" if exact else " (after extraction)"),
        ), response

    def max_tokens_cap(self, report: ModelReport) -> None:
        """Is `max_tokens` enforced? A long-answer prompt capped at 16 tokens should stop early
        (Bifrost may raise caps below 16 to 16, so up to 2x the cap still counts as enforced)."""
        cap = 16
        try:
            response = self.call(report, load_prompt("probe.bench"), max_tokens=cap, temperature=0)
        except LLMError as err:
            report.max_tokens = Check("error", self._short(err))
            return
        enforced = response.finish_reason == "length" or response.tokens_out <= cap * 2
        report.max_tokens_enforced = enforced
        report.max_tokens = Check(
            "enforced" if enforced else "ignored",
            f"asked for {cap}, got {response.tokens_out} output tokens "
            f"(finish_reason={response.finish_reason})",
        )

    def tools(self, report: ModelReport) -> None:
        try:
            response = self.call(
                report,
                load_prompt("probe.tools"),
                tools=[WEATHER_TOOL],
                tool_choice="auto",
                max_tokens=160,
                temperature=0,
            )
        except ProviderError as err:
            report.tools = Check("rejected" if err.unsupported else "error", self._short(err))
            report.tool_mode = "json_actions"
            return
        except LLMError as err:
            report.tools = Check("error", self._short(err))
            report.tool_mode = "json_actions"
            return
        call = response.tool_calls[0] if response.tool_calls else None
        if call and call.name == "get_weather":
            try:
                args = json.loads(call.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            if isinstance(args, dict) and "paris" in str(args.get("city", "")).lower():
                report.tools = Check("native", "structured tool_calls returned")
                report.tool_mode = "native"
                return
            report.tools = Check("partial", "tool_calls returned with unexpected arguments")
            report.tool_mode = "json_actions"
            return
        content = response.content or ""
        hint = "tool call emitted as text: no tool parser" if "get_weather" in content else ""
        report.tools = Check("no tool call", hint or "model answered in text")
        report.tool_mode = "json_actions"

    def streaming(self, report: ModelReport) -> None:
        prompt = load_prompt("probe.basic")
        messages, extra_body = self._thinking(
            report, [{"role": "user", "content": prompt.text.strip()}], True, {}
        )
        request = ChatRequest(
            model=report.gateway_name,
            messages=messages,
            max_tokens=32,
            temperature=0,
            extra_body=extra_body,
        )
        started = time.monotonic()
        result: StreamResult | None = None
        error: str | None = None
        try:
            self.stack.transport.budget.check(
                self.scope, estimate_tokens(messages, max_tokens=32) + report.tokens
            )
            with self.stack.transport.limiter.slot():
                result = self.stack.provider.chat_stream(request)
        except LLMError as err:
            error = self._short(err)
        tokens = (result.tokens_in or 0) + (result.tokens_out or 0) if result else 0
        report.calls += 1
        report.tokens += tokens
        self.stack.recorder.record(
            LLMCallRecord(
                role="probe",
                provider=self.stack.transport.provider_name,
                model=report.configured,
                prompt_version=prompt.tag,
                budget_key=self.scope.key,
                status="ok" if result else "error",
                tokens_in=(result.tokens_in or 0) if result else 0,
                tokens_out=(result.tokens_out or 0) if result else 0,
                latency_ms=int((time.monotonic() - started) * 1000),
                structured_mode="stream",
            )
        )
        if result is None:
            report.streaming = Check("failed", error or "")
            return
        report.ttft_ms = result.ttft_ms
        report.usage_in_stream = result.tokens_out is not None
        report.streaming = Check(
            "ok",
            f"{result.chunks} chunks; TTFT {result.ttft_ms} ms; usage in final chunk: "
            + ("yes" if report.usage_in_stream else "no"),
        )

    def seed(self, report: ModelReport) -> None:
        prompt = load_prompt("probe.seed")
        outputs: list[str] = []
        for _ in range(2):
            try:
                response = self.call(report, prompt, seed=_SEED, temperature=0.8, max_tokens=48)
            except ProviderError as err:
                if err.unsupported:
                    report.seed = Check("rejected", self._short(err))
                else:
                    report.seed = Check("error", self._short(err))
                return
            except LLMError as err:
                report.seed = Check("error", self._short(err))
                return
            outputs.append(strip_think(response.content))
        report.seed_accepted = True
        report.seed_repeatable = outputs[0] == outputs[1]
        report.seed = Check(
            "accepted",
            "repeatable at temperature 0.8"
            if report.seed_repeatable
            else "accepted, not repeatable",
        )

    def logprobs(self, report: ModelReport) -> None:
        try:
            response = self.call(
                report,
                load_prompt("probe.logprobs"),
                logprobs=True,
                top_logprobs=3,
                max_tokens=4,
                temperature=0,
            )
        except LLMError as err:
            report.logprobs = Check("rejected", self._short(err))
            return
        items = response.logprobs or []
        report.logprobs_ok = bool(items)
        report.top_logprobs_ok = any(item.top for item in items)
        if not items:
            report.logprobs = Check("dropped", "request accepted, no logprobs in the response")
        else:
            report.logprobs = Check(
                "passed through",
                f"{len(items)} tokens; top_logprobs " + ("yes" if report.top_logprobs_ok else "no"),
            )

    def bench(self, report: ModelReport, concurrency: int) -> Bench:
        prompt = load_prompt("probe.bench")
        result = Bench(concurrency=concurrency)
        latencies: list[float] = []
        rates: list[float] = []
        tokens_out = 0

        def one(_: int) -> tuple[float, int] | None:
            try:
                response = self.call(report, prompt, max_tokens=BENCH_MAX_TOKENS, temperature=0)
            except LLMError:
                return None
            return float(response.latency_ms), response.tokens_out

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            outcomes = list(pool.map(one, range(BENCH_REQUESTS)))
        result.wall_s = round(time.monotonic() - started, 2)
        for outcome in outcomes:
            if outcome is None:
                result.failed += 1
                continue
            latency, out = outcome
            result.ok += 1
            latencies.append(latency)
            tokens_out += out
            if latency > 0:
                rates.append(out / (latency / 1000))
        if latencies:
            result.p50_ms = round(percentile(latencies, 0.5))
            result.p95_ms = round(percentile(latencies, 0.95))
            result.per_request_tok_s = round(statistics.median(rates), 1) if rates else None
            result.aggregate_tok_s = round(tokens_out / result.wall_s, 1) if result.wall_s else None
            result.mean_tokens_out = round(tokens_out / result.ok)
        return result

    # ---------------------------------------------------------------- run

    def probe_model(
        self, ref: ModelRef, listed: dict[str, dict[str, Any]], note: str
    ) -> ModelReport:
        listed_name, is_listed, match_note = self.match_model(ref.model, listed)
        report = ModelReport(
            configured=ref.model,
            gateway_name=ref.model,  # prefer the bare name; basic() falls back if needed
            listed=is_listed,
            listing_note=note or match_note,
            listed_name=listed_name if is_listed else None,
            max_context=self.max_context(listed.get(listed_name)),
        )
        self.say(f"\n== {ref.model} ({report.listing_note})")
        if not self.basic(report):
            self.say(f"  basic chat: {report.basic} - skipping the remaining checks")
            return report
        self.say(f"  basic chat: {report.basic}")
        self.thinking(report)
        self.say(f"  thinking control: {report.thinking}")
        self.max_tokens_cap(report)
        self.say(f"  max_tokens: {report.max_tokens}")
        self.structured(report)
        self.say(f"  json_schema: {report.json_schema}")
        self.say(f"  json_object: {report.json_object}")
        self.tools(report)
        self.say(f"  native tools: {report.tools}")
        self.streaming(report)
        self.say(f"  streaming: {report.streaming}")
        self.seed(report)
        self.say(f"  seed: {report.seed}")
        self.logprobs(report)
        self.say(f"  logprobs: {report.logprobs}")
        for concurrency in (1, 2):
            bench = self.bench(report, concurrency)
            report.benches.append(bench)
            self.say(
                f"  bench c={concurrency}: ok {bench.ok}/{BENCH_REQUESTS}, p50 {bench.p50_ms} ms, "
                f"p95 {bench.p95_ms} ms, {bench.per_request_tok_s} tok/s per request, "
                f"{bench.aggregate_tok_s} tok/s aggregate"
            )
        self.say(f"  tokens used: {report.tokens} in {report.calls} calls")
        return report


# -------------------------------------------------------------------- outputs


def to_capabilities(report: ModelReport, previous: dict[str, Any] | None) -> ModelCapabilities:
    override = (previous or {}).get("max_context_override")
    return ModelCapabilities(
        gateway_name=report.gateway_name,
        structured_mode=report.structured_mode,
        tool_mode=report.tool_mode,
        thinking_control=report.thinking_control,
        thinks_by_default=report.thinks_by_default,
        supports_seed=report.seed_accepted,
        supports_logprobs=report.logprobs_ok,
        supports_streaming=report.streaming.status == "ok",
        max_tokens_enforced=report.max_tokens_enforced,
        max_context=report.max_context,
        max_context_override=override if isinstance(override, int) else None,
        probed=report.basic.status == "ok",
    )


def render_yaml(
    reports: list[ModelReport], previous: dict[str, Any], probed_at: str, prompt_tags: list[str]
) -> str:
    old_models: dict[str, Any] = previous.get("models") or {}
    models = {
        r.configured: to_capabilities(r, old_models.get(r.configured)).model_dump() for r in reports
    }
    for name, entry in old_models.items():  # keep models that weren't probed this time
        models.setdefault(name, entry)
    header = (
        "# Written by `uv run python -m app.integrations.llm.probe`. Re-run it whenever\n"
        "# the gateway or the models change. `max_context_override` is set by hand and\n"
        "# survives re-runs.\n"
    )
    body = {"probed_at": probed_at, "probe_prompts": prompt_tags, "models": models}
    return header + yaml.safe_dump(body, sort_keys=False)


def _fmt(value: Any, unit: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{value}{unit}"


def render_markdown(reports: list[ModelReport], probed_at: str, scope: BudgetScope) -> str:
    lines = [
        "# Provider capabilities",
        "",
        f"Measured by the capability probe (`uv run python -m app.integrations.llm.probe`) on "
        f"{probed_at} against a self-hosted OpenAI-compatible gateway (vLLM). The gateway is "
        "shared with production, so latency and throughput vary with its load. These are "
        "measurements, not assumptions. The probe is the source of truth where it disagrees "
        "with vendor docs.",
        "",
        "## Summary",
        "",
        "| | " + " | ".join(f"`{r.configured}`" for r in reports) + " |",
        "|---|" + "---|" * len(reports),
    ]

    def row(label: str, values: list[str]) -> None:
        lines.append(f"| {label} | " + " | ".join(values) + " |")

    row("Model name sent", [f"`{hide_prefix(r.gateway_name)}`" for r in reports])
    row(
        "Resolved model (response headers)",
        [f"`{hide_prefix(r.resolved_model)}`" if r.resolved_model else "n/a" for r in reports],
    )
    row("Structured output mode", [f"**{r.structured_mode}**" for r in reports])
    row("Tool-calling mode", [f"**{r.tool_mode}**" for r in reports])
    row("Thinking control", [f"**{r.thinking_control}**" for r in reports])
    row("Thinks by default", ["yes" if r.thinks_by_default else "no" for r in reports])
    row(
        "Reasoning in structured output",
        [
            "n/a"
            if r.structured_reasoning is None
            else (
                f"yes (~{r.structured_reasoning_est} reasoning tokens est.; usage reported "
                f"{_fmt(r.structured_tokens_out)})"
                if r.structured_reasoning
                else f"no ({_fmt(r.structured_tokens_out)} output tokens)"
            )
            for r in reports
        ],
    )
    row("`max_tokens` enforced", [str(r.max_tokens.status) for r in reports])
    row("Streaming", [str(r.streaming.status) for r in reports])
    row(
        "TTFT, streaming (first token, reasoning included)",
        [
            _fmt(r.ttft_ms, " ms")
            + (" (first reasoning token)" if reasons_always(r) and r.ttft_ms is not None else "")
            for r in reports
        ],
    )
    row(
        "Max context",
        [
            _fmt(r.max_context, " tokens") if r.max_context else "**not exposed — ask the owner**"
            for r in reports
        ],
    )
    row("Seed", [str(r.seed) for r in reports])
    row("Logprobs", [str(r.logprobs.status) for r in reports])
    row(
        "Mean output tokens per benchmark request, concurrency 1 / 2 "
        f"(`max_tokens` {BENCH_MAX_TOKENS})",
        [bench_sizes(r) for r in reports],
    )
    for c in (1, 2):
        row(
            f"p50 / p95 latency, concurrency {c}",
            [
                f"{_fmt(b.p50_ms, ' ms')} / {_fmt(b.p95_ms, ' ms')}"
                if (b := _bench_at(r, c))
                else "n/a"
                for r in reports
            ],
        )
        row(
            f"Throughput, concurrency {c} (per request / aggregate)",
            [
                f"{_fmt(b.per_request_tok_s)} / {_fmt(b.aggregate_tok_s)} tok/s"
                if (b := _bench_at(r, c))
                else "n/a"
                for r in reports
            ],
        )
    notes = table_notes(reports)
    if notes:
        lines += ["", "**Reading the table**", ""]
        lines += [f"- {note}" for note in notes]

    lines += ["", "## Details per model", ""]
    for r in reports:
        lines += [
            f"### `{r.configured}`",
            "",
            f"- Listing: {r.listing_note}.",
            f"- Basic chat: {r.basic}.",
            f"- Thinking: {r.thinking}.",
            f"- `max_tokens`: {r.max_tokens}.",
            f"- JSON schema (`response_format.json_schema`): {r.json_schema}.",
            f"- JSON mode (`response_format.json_object`): {r.json_object}.",
            f"- Native tools (`tools`, `tool_choice=auto`): {r.tools}.",
            f"- Streaming: {r.streaming}.",
            f"- Seed: {r.seed}.",
            f"- Logprobs: {r.logprobs}.",
            "- Upstream-latency header: "
            + ("present" if r.upstream_latency_header else "not seen")
            + ".",
            "- Response header names seen: "
            + (", ".join(f"`{h}`" for h in sorted(r.header_names)) or "none of interest")
            + ".",
            f"- Benchmark: {bench_detail(r)}",
            f"- Probe usage: {r.tokens} tokens in {r.calls} calls.",
            "",
        ]
    findings = findings_for(reports)
    if findings:
        lines += ["## Findings and open items for the gateway owner", ""]
        lines += [f"- {item}" for item in findings]
        lines.append("")
    always = [f"`{r.configured}`" for r in reports if reasons_always(r)]
    lines += [
        "## What CredDesk does with this",
        "",
        "- `LLMClient` starts at the structured mode above and steps down "
        "(json_schema -> json_object -> prompt) on a 400; outputs are always Pydantic-validated "
        "with at most 2 repair retries.",
        "- Tool steps use native tool calls only where the probe found them working, otherwise "
        "the JSON action protocol.",
        "- Thinking is switched off with whichever control the probe found working. Where none "
        "works"
        + (f" ({_join(always)})" if always else "")
        + ", the model still reasons on every call: the reasoning arrives in a separate field "
        "or `<think>` block, is stripped, is never stored or logged, and its tokens count "
        "toward the budget. `REASONING_THINKING=true` turns thinking on for the reasoning role "
        "only.",
        "- `seed` and `logprobs` are sent only to models where they passed through.",
        "- Model names are sent bare when the gateway resolves them, so operator-specific "
        "provider prefixes stay out of committed files.",
        f"- Probe budget key: `{scope.key}` (cap {scope.limit:,} tokens).",
        "",
    ]
    return "\n".join(lines)


def reasons_always(r: ModelReport) -> bool:
    """The model thinks by default and no control the probe tried turned that off."""
    return r.thinks_by_default and r.thinking_control == "none"


def _bench_at(r: ModelReport, concurrency: int) -> Bench | None:
    return next((b for b in r.benches if b.concurrency == concurrency), None)


def _join(items: Sequence[str]) -> str:
    """`a`, `a and b`, `a, b and c`."""
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def bench_sizes(r: ModelReport) -> str:
    """Summary cell: mean output tokens per benchmark request at concurrency 1 / 2."""
    sizes = [b.mean_tokens_out if (b := _bench_at(r, c)) else None for c in (1, 2)]
    if all(size is None for size in sizes):
        return "n/a"
    text = " / ".join(_fmt(size) for size in sizes)
    if any(size is not None and size > BENCH_MAX_TOKENS for size in sizes):
        text += " (cap ignored)"
    return text


def bench_detail(r: ModelReport) -> str:
    """Per-model benchmark line: the requested cap and the output size actually measured."""
    text = f"{BENCH_REQUESTS} requests at each concurrency with `max_tokens` {BENCH_MAX_TOKENS}"
    parts: list[str] = []
    over_cap = False
    for c in (1, 2):
        b = _bench_at(r, c)
        if b is None or b.mean_tokens_out is None:
            continue
        unit = "" if parts else " tokens"
        parts.append(f"{b.mean_tokens_out}{unit} at concurrency {c}")
        over_cap = over_cap or b.mean_tokens_out > BENCH_MAX_TOKENS
    if parts:
        text += "; mean output per request: " + ", ".join(parts)
    text += "."
    if over_cap:
        text += f" The model ignored the {BENCH_MAX_TOKENS}-token cap."
    return text


def table_notes(reports: list[ModelReport]) -> list[str]:
    """Caveats needed to read the summary table without drawing the wrong comparison."""
    notes: list[str] = []
    reasoning_first = [
        f"`{r.configured}`" for r in reports if reasons_always(r) and r.ttft_ms is not None
    ]
    if reasoning_first:
        notes.append(
            "TTFT is the time to the first streamed token of any kind. For "
            f"{_join(reasoning_first)} that is the first reasoning token, not the first visible "
            "answer text, which starts only after the reasoning ends."
        )
    sized: list[tuple[str, int, float | None]] = []
    for r in reports:
        b = _bench_at(r, 1)
        if b is not None and b.mean_tokens_out:
            sized.append((r.configured, b.mean_tokens_out, b.per_request_tok_s))
    sizes = [size for _, size, _ in sized]
    if len(sized) < 2 or max(sizes) <= 1.25 * min(sizes):
        return notes
    text = (
        "The latency rows don't compare like with like. Mean output per benchmark request at "
        "concurrency 1 was " + _join([f"{size} tokens for `{name}`" for name, size, _ in sized])
    )
    over_cap = [f"`{name}`" for name, size, _ in sized if size > BENCH_MAX_TOKENS]
    if over_cap:
        text += f" ({_join(over_cap)} ignored the {BENCH_MAX_TOKENS}-token cap)"
    text += "."
    rates = [(name, rate) for name, _, rate in sized if rate is not None]
    if len(rates) == len(sized):
        values = [rate for _, rate in rates]
        comparable = max(values) <= 1.25 * min(values)
        text += (
            " Per-token throughput is the fairer comparison"
            + (", and it was comparable: " if comparable else ": ")
            + _join([f"{rate} tok/s for `{name}`" for name, rate in rates])
            + " per request at concurrency 1"
            + (", so most of the latency gap comes from answer length." if comparable else ".")
        )
    notes.append(text)
    return notes


def hide_prefix(name: str) -> str:
    """`some-provider/qwen3-14b` -> `<provider>/qwen3-14b` (operator prefixes stay private)."""
    return f"<provider>/{name.rsplit('/', 1)[1]}" if "/" in name else name


def findings_for(reports: list[ModelReport]) -> list[str]:
    items: list[str] = []
    for r in reports:
        name = f"`{r.configured}`"
        if r.thinks_by_default and r.thinking_control == "none":
            items.append(
                f"{name} reasons before every answer: the request carried "
                "`chat_template_kwargs.enable_thinking=false` and, separately, `/no_think`, and "
                "neither changed the output. Ask the owner whether that provider forwards "
                "`chat_template_kwargs` to vLLM."
            )
        if r.structured_reasoning is False and r.thinks_by_default:
            items.append(
                f"{name} skips reasoning under `response_format` constraints "
                f"({_fmt(r.structured_tokens_out)} output tokens)."
            )
        if r.structured_reasoning and r.structured_reasoning_est:
            items.append(
                f"{name} still reasons under `response_format` constraints "
                f"(~{r.structured_reasoning_est} reasoning tokens, estimated from the text), but "
                f"`usage.completion_tokens` reported only {_fmt(r.structured_tokens_out)}. "
                "CredDesk's budget ledger charges the larger of reported usage and a text-length "
                "estimate (chars / 3.5) whenever reasoning comes back, so budgets stay honest; "
                "these calls are slower than their reported usage suggests."
            )
        if r.max_tokens.status == "ignored":
            items.append(
                f"{name} ignores `max_tokens` ({r.max_tokens.detail}); output length is bounded "
                "only by the request timeout, and budget pre-checks under-estimate these calls "
                "(the ledger still charges real usage). Ask the owner whether the cap is "
                "forwarded."
            )
        if r.max_context is None:
            items.append(
                f"{name}: max context is not exposed by `/v1/models`; set "
                "`max_context_override` in `config/model_capabilities.yaml` from the owner's "
                "answer."
            )
        b1 = next((b for b in r.benches if b.concurrency == 1), None)
        b2 = next((b for b in r.benches if b.concurrency == 2), None)
        c1 = b1.aggregate_tok_s if b1 else None
        c2 = b2.aggregate_tok_s if b2 else None
        if c1 and c2 and c2 < 1.2 * c1:
            items.append(
                f"{name}: concurrency 2 gave no throughput gain ({c1} -> {c2} tok/s aggregate); "
                "the upstream appears to serialize requests or was busy with production traffic "
                "during the run."
            )
    return items


def private_prefixes(reports: list[ModelReport]) -> list[str]:
    """Operator provider prefixes of listed names we didn't need (the bare name resolved)."""
    return sorted(
        {
            r.listed_name.rsplit("/", 1)[0]
            for r in reports
            if r.listed_name and "/" in r.listed_name and r.gateway_name != r.listed_name
        }
    )


def write_checked(path: Path, text: str, scrubber: Scrubber, private: Sequence[str] = ()) -> None:
    clean = scrubber.scrub(text)
    for prefix in private:
        clean = clean.replace(f"{prefix}/", "<provider>/")
    if scrubber.contains_sensitive(clean) or any(p in clean for p in private):
        raise RuntimeError(f"refusing to write {path.name}: gateway host or secret still present")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(clean, encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe the LLM gateway's capabilities")
    parser.add_argument("--models", help="comma-separated subset of configured model names")
    parser.add_argument("--no-write", action="store_true", help="print results only")
    args = parser.parse_args(argv)

    settings: Settings = get_settings()
    scrubber = build_scrubber_from_settings(settings)
    configure_scrubber(scrubber)
    configure_logging("WARNING", scrubber)
    if not settings.bifrost_base_url:
        print("BIFROST_BASE_URL is not set in .env", file=sys.stderr)
        return 2

    stack = build_llm_stack(settings)
    probed_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    scope = BudgetScope.batch(
        f"probe-{datetime.now(UTC):%Y%m%dT%H%M%S}",
        min(PROBE_TOKEN_CAP, settings.batch_token_budget),
    )
    prober = Prober(stack, scope, scrubber)
    refs = RoleMap(settings).all_models()
    if args.models:
        wanted = {m.strip() for m in args.models.split(",")}
        refs = [r for r in refs if r.model in wanted]
    prober.say(
        f"Probing {len(refs)} model(s) through a self-hosted OpenAI-compatible gateway (vLLM); "
        f"budget {scope.key} (cap {scope.limit:,} tokens); DB records: "
        + ("on" if stack.engine is not None else "off (DB unreachable)")
    )

    listed, listing_error = prober.listing()
    if listing_error:
        prober.say(listing_error)
    else:
        prober.say(f"/v1/models lists {len(listed)} model(s)")
    reports = [prober.probe_model(ref, listed, listing_error) for ref in refs]

    total = sum(r.tokens for r in reports)
    prober.say(f"\nTotal probe usage: {total} tokens")
    missing_ctx = [r.configured for r in reports if r.max_context is None]
    if missing_ctx:
        prober.say(
            "Max context is not exposed for: "
            + ", ".join(missing_ctx)
            + ". Ask the gateway owner and set `max_context_override` in "
            "config/model_capabilities.yaml."
        )
    if args.no_write:
        return 0

    previous: dict[str, Any] = {}
    if CAPABILITIES_PATH.is_file():
        previous = yaml.safe_load(CAPABILITIES_PATH.read_text(encoding="utf-8")) or {}
    prompt_tags = sorted(
        load_prompt(pid).tag
        for pid in (
            "probe.basic",
            "probe.thinking",
            "probe.structured",
            "probe.tools",
            "probe.seed",
            "probe.logprobs",
            "probe.bench",
        )
    )
    private = private_prefixes(reports)
    write_checked(
        CAPABILITIES_PATH,
        render_yaml(reports, previous, probed_at, prompt_tags),
        scrubber,
        private,
    )
    write_checked(DOC_PATH, render_markdown(reports, probed_at, scope), scrubber, private)
    prober.say(f"Wrote {CAPABILITIES_PATH.name} and {DOC_PATH.name}")
    return 0 if all(r.basic.status == "ok" for r in reports) else 1


if __name__ == "__main__":
    raise SystemExit(main())
