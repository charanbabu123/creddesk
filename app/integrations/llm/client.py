"""`LLMClient`: the single path for every LLM call (SPEC §30, CLAUDE.md rule 9).

- `structured()`: JSON schema -> JSON mode -> prompt-only, starting at the probed mode and stepping
  down on a 400 (remembered for the process). Output is Pydantic-validated with at most 2 repair
  retries, then `LLMOutputInvalid` (fail closed).
- `tool_step()`: native tool calling -> a JSON action protocol
  `{"action": "<tool>" | "final", "args": {...}}`, one action per step, same repair rule.
- Thinking is turned off by default (only the reasoning role honors REASONING_THINKING) with
  whichever control the probe found working: `chat_template_kwargs` or `/no_think`. Where neither
  works (qwen3-14b on the current gateway, ADR-006), the model still reasons; its reasoning is
  stripped and never stored, and its tokens count toward the budget.
- Temperature 0 for triage/judge/reasoning, 0.8 + seed for the generator. `seed` and `logprobs`
  are sent only where the probe found them supported.
- One `llm_calls` row per logical call.

Request shapes follow the openai SDK and vLLM docs:
https://github.com/openai/openai-python/blob/main/api.md (response_format, tools, logprobs, seed)
https://docs.vllm.ai/en/stable/features/structured_outputs.html
https://docs.vllm.ai/en/stable/features/tool_calling.html
https://docs.vllm.ai/en/stable/features/reasoning_outputs.html (enable_thinking)
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import BaseModel, ValidationError

from app.cache.keys import exact_key
from app.core.prompts import Prompt, load_prompt
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.capabilities import (
    STRUCTURED_ORDER,
    CapabilityRegistry,
    ModelCapabilities,
    StructuredMode,
    ToolMode,
)
from app.integrations.llm.errors import (
    BudgetExceeded,
    CircuitOpen,
    LLMError,
    LLMOutputInvalid,
    ProviderError,
)
from app.integrations.llm.parsing import JSONExtractError, extract_json, strip_think
from app.integrations.llm.provider import ChatRequest, ChatResponse, TokenLogprob
from app.integrations.llm.records import CallRecorder, CallStatus, LLMCallRecord
from app.integrations.llm.roles import ModelRef, Role, RoleMap
from app.integrations.llm.transport import CallStats, GuardedTransport
from app.tracing.base import RunHandle, Tracer

if TYPE_CHECKING:
    from app.cache.exact import ExactCacheProtocol

log = logging.getLogger(__name__)

MAX_REPAIRS = 2
GENERATOR_TEMPERATURE = 0.8
MAX_ERRORS_IN_REPAIR = 10
NO_THINK_SWITCH = "/no_think"

T = TypeVar("T", bound=BaseModel)


class FinalAnswer(BaseModel):
    text: str


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]

    def json_schema(self) -> dict[str, Any]:
        return self.args_model.model_json_schema()


@dataclass
class CallMeta:
    model: str
    gateway_name: str
    resolved_model: str | None
    tokens_in: int
    tokens_out: int
    latency_ms: int
    retries: int
    repairs: int


@dataclass
class StructuredResult[T: BaseModel]:
    value: T
    mode: StructuredMode
    meta: CallMeta
    logprobs: list[TokenLogprob] | None = None


@dataclass
class ToolDecision:
    action: str  # a tool name, or "final"
    args: BaseModel
    mode: ToolMode
    meta: CallMeta
    tool_call_id: str | None = None

    @property
    def is_final(self) -> bool:
        return self.action == "final"


class _Invalid(Exception):
    """Output failed validation; `errors` goes into the repair prompt."""

    def __init__(self, errors: str) -> None:
        super().__init__(errors)
        self.errors = errors


def _format_validation_error(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors(include_url=False, include_input=False)[:MAX_ERRORS_IN_REPAIR]:
        loc = ".".join(str(part) for part in err["loc"]) or "(root)"
        lines.append(f"- {loc}: {err['msg']}")
    return "\n".join(lines)


def _schema_name(model: type[BaseModel]) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", model.__name__)[:64] or "output"


def decoding_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The output model's JSON schema with every *top-level* property required.

    Pydantic leaves fields with defaults out of `required`, and guided decoding treats those as
    optional: on 2026-11-27 qwen3-14b returned `{"abstain": false, "clarifying_question": null}`
    for every RAG question, omitting `answer`, which validated and read as an abstention.
    Requiring the root's keys makes the model state each top-level field explicitly.

    Nested objects keep Pydantic's own `required`: forcing every nested key made gemma3-12b loop
    on whitespace inside `referenced_ids` (the grammar allowed only whitespace or a comma where
    the model wanted to close the object) until max_tokens, on 3/3 tickets tried; root-only
    passed 3/3. Pydantic still validates the full result against the model.
    """
    schema = model.model_json_schema()
    props = schema.get("properties")
    if isinstance(props, dict) and props:
        schema["required"] = list(props)
    return schema


class LLMClient:
    def __init__(
        self,
        transport: GuardedTransport,
        roles: RoleMap,
        capabilities: CapabilityRegistry,
        recorder: CallRecorder,
        *,
        reasoning_thinking: bool = False,
        tracer: Tracer | None = None,
        cache: ExactCacheProtocol | None = None,
    ) -> None:
        self.transport = transport
        # Optional exact cache (SPEC §15); off unless a caller passes one.
        self.cache = cache
        self.roles = roles
        self.capabilities = capabilities
        self.recorder = recorder
        self.reasoning_thinking = reasoning_thinking
        self.tracer = tracer
        self._structured_floor: dict[str, StructuredMode] = {}
        self._native_tools_off: set[str] = set()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ public API

    def structured(
        self,
        role: Role,
        prompt: Prompt,
        user: str | Sequence[dict[str, Any]],
        output_model: type[T],
        budget: BudgetScope,
        *,
        model: ModelRef | None = None,
        seed: int | None = None,
        max_tokens: int = 1024,
        logprobs: bool = False,
        top_logprobs: int | None = None,
        run: RunHandle | None = None,
    ) -> StructuredResult[T]:
        ref = self._resolve(role, model)
        caps = self.capabilities.get(ref.model)
        mode = self._start_structured_mode(ref.model, caps)
        schema = decoding_schema(output_model)
        conversation = self._as_messages(user)
        stats = CallStats()
        repairs = 0
        response: ChatResponse | None = None
        cache_key: str | None = None
        if self.cache is not None and self.cache.accepts(role) and not logprobs:
            cache_key = exact_key(
                provider=ref.provider,
                model=ref.model,
                prompt_tag=prompt.tag,
                prompt_hash=prompt.content_hash,
                schema=schema,
                messages=conversation,
                params={"max_tokens": max_tokens, "seed": seed, "t": self._temperature(role)},
            )
            hit = self.cache.get(cache_key)
            if hit is not None:
                try:
                    cached_value = output_model.model_validate(hit["value"])
                except (ValidationError, KeyError, TypeError):
                    cached_value = None
                if cached_value is not None:
                    return StructuredResult(
                        value=cached_value, mode=mode, meta=self._meta(ref, caps, stats, 0)
                    )

        while True:
            request = ChatRequest(
                model=caps.gateway_name,
                messages=self._with_thinking(
                    [
                        {
                            "role": "system",
                            "content": self._structured_system(prompt, mode, schema),
                        },
                        *conversation,
                    ],
                    role,
                    caps,
                ),
                temperature=self._temperature(role),
                max_tokens=max_tokens,
                response_format=self._response_format(mode, output_model, schema),
                seed=seed if (seed is not None and caps.supports_seed) else None,
                logprobs=logprobs and caps.supports_logprobs,
                top_logprobs=top_logprobs if (logprobs and caps.supports_logprobs) else None,
                extra_body=self._thinking_body(role, caps),
            )
            try:
                response = self.transport.send(request, budget, stats)
            except ProviderError as err:
                if err.unsupported and mode != "prompt":
                    mode = self._step_down(ref.model, mode, err)
                    continue
                self._fail(role, ref, prompt, budget, stats, run, mode, None, err)
                raise
            except LLMError as err:
                self._fail(role, ref, prompt, budget, stats, run, mode, None, err)
                raise

            text = strip_think(response.content)
            try:
                value = self._validate(text, output_model)
            except _Invalid as invalid:
                if repairs < MAX_REPAIRS:
                    repairs += 1
                    conversation = [*conversation, *self._repair_turns(text, invalid.errors)]
                    continue
                self._record(role, ref, prompt, budget, stats, run, mode, None, "invalid_output")
                raise LLMOutputInvalid(
                    f"{prompt.tag}: output invalid after {MAX_REPAIRS} repairs"
                ) from None

            self._record(role, ref, prompt, budget, stats, run, mode, None, "ok")
            if cache_key is not None and self.cache is not None:
                self.cache.put(
                    cache_key,
                    {"value": value.model_dump(mode="json")},
                    tokens=stats.tokens_in + stats.tokens_out,
                )
            return StructuredResult(
                value=value,
                mode=mode,
                meta=self._meta(ref, caps, stats, repairs),
                logprobs=response.logprobs,
            )

    def tool_step(
        self,
        role: Role,
        prompt: Prompt,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[ToolSpec],
        budget: BudgetScope,
        *,
        model: ModelRef | None = None,
        max_tokens: int = 1024,
        run: RunHandle | None = None,
    ) -> ToolDecision:
        """Ask for the next action: one tool call, or a final answer."""
        if not tools:
            raise ValueError("tool_step needs at least one tool")
        by_name = {tool.name: tool for tool in tools}
        if "final" in by_name:
            raise ValueError("'final' is reserved for the final answer")
        ref = self._resolve(role, model)
        caps = self.capabilities.get(ref.model)
        mode: ToolMode = self._start_tool_mode(ref.model, caps)
        conversation = list(messages)
        stats = CallStats()
        repairs = 0

        while True:
            structured_mode: StructuredMode | None = None
            if mode == "native":
                request = ChatRequest(
                    model=caps.gateway_name,
                    messages=self._with_thinking(
                        [{"role": "system", "content": prompt.text}, *conversation], role, caps
                    ),
                    temperature=self._temperature(role),
                    max_tokens=max_tokens,
                    tools=[
                        {
                            "type": "function",
                            "function": {
                                "name": tool.name,
                                "description": tool.description,
                                "parameters": tool.json_schema(),
                            },
                        }
                        for tool in tools
                    ],
                    tool_choice="auto",
                    extra_body=self._thinking_body(role, caps),
                )
            else:
                structured_mode = "json_object" if caps.structured_mode != "prompt" else "prompt"
                request = ChatRequest(
                    model=caps.gateway_name,
                    messages=self._with_thinking(
                        [
                            {"role": "system", "content": self._actions_system(prompt, tools)},
                            *conversation,
                        ],
                        role,
                        caps,
                    ),
                    temperature=self._temperature(role),
                    max_tokens=max_tokens,
                    response_format=(
                        {"type": "json_object"} if structured_mode == "json_object" else None
                    ),
                    extra_body=self._thinking_body(role, caps),
                )
            try:
                response = self.transport.send(request, budget, stats)
            except ProviderError as err:
                if err.unsupported and mode == "native":
                    mode = self._native_tools_unsupported(ref.model, err)
                    continue
                self._fail(role, ref, prompt, budget, stats, run, structured_mode, mode, err)
                raise
            except LLMError as err:
                self._fail(role, ref, prompt, budget, stats, run, structured_mode, mode, err)
                raise

            call_id: str | None = None
            try:
                if mode == "native":
                    action, args, call_id = self._parse_native(response, by_name)
                else:
                    action, args = self._parse_action(strip_think(response.content), by_name)
            except _Invalid as invalid:
                if repairs < MAX_REPAIRS:
                    repairs += 1
                    shown = attempted_text(response)
                    conversation = [*conversation, *self._repair_turns(shown, invalid.errors)]
                    continue
                self._record(
                    role, ref, prompt, budget, stats, run, structured_mode, mode, "invalid_output"
                )
                raise LLMOutputInvalid(
                    f"{prompt.tag}: tool action invalid after {MAX_REPAIRS} repairs"
                ) from None

            self._record(role, ref, prompt, budget, stats, run, structured_mode, mode, "ok")
            return ToolDecision(
                action=action,
                args=args,
                mode=mode,
                meta=self._meta(ref, caps, stats, repairs),
                tool_call_id=call_id,
            )

    # ------------------------------------------------------------------ modes

    def _resolve(self, role: Role, model: ModelRef | None) -> ModelRef:
        if model is not None:
            return model
        if role == "probe" or role == "smoke":
            raise ValueError(f"role {role!r} needs an explicit model")
        return self.roles.ref(role)

    def _start_structured_mode(self, model: str, caps: ModelCapabilities) -> StructuredMode:
        floor = self._structured_floor.get(model)
        mode = caps.structured_mode
        if floor is not None and STRUCTURED_ORDER.index(floor) > STRUCTURED_ORDER.index(mode):
            mode = floor
        return mode

    def _step_down(self, model: str, mode: StructuredMode, err: ProviderError) -> StructuredMode:
        next_mode = STRUCTURED_ORDER[STRUCTURED_ORDER.index(mode) + 1]
        with self._lock:
            self._structured_floor[model] = next_mode
        log.warning(
            "structured mode unsupported; stepping down",
            extra={"model": model, "from_mode": mode, "to_mode": next_mode, "status": err.status},
        )
        return next_mode

    def _start_tool_mode(self, model: str, caps: ModelCapabilities) -> ToolMode:
        if caps.tool_mode == "native" and model not in self._native_tools_off:
            return "native"
        return "json_actions"

    def _native_tools_unsupported(self, model: str, err: ProviderError) -> ToolMode:
        with self._lock:
            self._native_tools_off.add(model)
        log.warning(
            "native tools unsupported; using JSON actions",
            extra={"model": model, "status": err.status},
        )
        return "json_actions"

    # ------------------------------------------------------------------ request building

    @staticmethod
    def _as_messages(user: str | Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        if isinstance(user, str):
            return [{"role": "user", "content": user}]
        return [dict(message) for message in user]

    @staticmethod
    def _structured_system(prompt: Prompt, mode: StructuredMode, schema: dict[str, Any]) -> str:
        if mode == "json_schema":
            return prompt.text
        instructions = load_prompt("llm.schema_instructions").render(
            schema=json.dumps(schema, indent=2)
        )
        return f"{prompt.text.rstrip()}\n\n{instructions}"

    @staticmethod
    def _actions_system(prompt: Prompt, tools: Sequence[ToolSpec]) -> str:
        described = "\n".join(
            json.dumps(
                {"name": t.name, "description": t.description, "args_schema": t.json_schema()}
            )
            for t in tools
        )
        actions = load_prompt("llm.json_actions").render(tools=described)
        return f"{prompt.text.rstrip()}\n\n{actions}"

    @staticmethod
    def _response_format(
        mode: StructuredMode, output_model: type[BaseModel], schema: dict[str, Any]
    ) -> dict[str, Any] | None:
        if mode == "json_schema":
            return {
                "type": "json_schema",
                "json_schema": {"name": _schema_name(output_model), "schema": schema},
            }
        if mode == "json_object":
            return {"type": "json_object"}
        return None

    @staticmethod
    def _temperature(role: Role) -> float:
        return GENERATOR_TEMPERATURE if role == "generator" else 0.0

    def _thinking_enabled(self, role: Role) -> bool:
        return role == "reasoning" and self.reasoning_thinking

    def _thinking_body(self, role: Role, caps: ModelCapabilities) -> dict[str, Any] | None:
        if caps.thinking_control != "chat_template_kwargs":
            return None
        return {"chat_template_kwargs": {"enable_thinking": self._thinking_enabled(role)}}

    def _with_thinking(
        self, messages: list[dict[str, Any]], role: Role, caps: ModelCapabilities
    ) -> list[dict[str, Any]]:
        """Append `/no_think` to the last user message when that is how thinking is turned off."""
        if caps.thinking_control != "no_think" or self._thinking_enabled(role):
            return messages
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if message.get("role") == "user" and isinstance(message.get("content"), str):
                updated = dict(message)
                updated["content"] = f"{message['content'].rstrip()}\n{NO_THINK_SWITCH}"
                return [*messages[:index], updated, *messages[index + 1 :]]
        return messages

    @staticmethod
    def _repair_turns(previous: str, errors: str) -> list[dict[str, Any]]:
        repair = load_prompt("llm.repair").render(errors=errors)
        return [
            {"role": "assistant", "content": previous[:4000] or "(empty reply)"},
            {"role": "user", "content": repair},
        ]

    # ------------------------------------------------------------------ parsing

    @staticmethod
    def _validate(text: str, output_model: type[T]) -> T:
        try:
            data = extract_json(text)
        except JSONExtractError as exc:
            raise _Invalid(f"- the reply was not a JSON object ({exc})") from None
        try:
            return output_model.model_validate(data)
        except ValidationError as exc:
            raise _Invalid(_format_validation_error(exc)) from None

    @staticmethod
    def _parse_args(tool: ToolSpec, args: Any) -> BaseModel:
        try:
            return tool.args_model.model_validate(args)
        except ValidationError as exc:
            raise _Invalid(f"arguments for {tool.name}:\n{_format_validation_error(exc)}") from None

    def _parse_native(
        self, response: ChatResponse, by_name: dict[str, ToolSpec]
    ) -> tuple[str, BaseModel, str | None]:
        if response.tool_calls:
            call = response.tool_calls[0]
            tool = by_name.get(call.name)
            if tool is None:
                raise _Invalid(f"- unknown tool {call.name!r}; use one of {sorted(by_name)}")
            try:
                raw_args = json.loads(call.arguments or "{}")
            except json.JSONDecodeError:
                raise _Invalid(f"- arguments for {call.name} were not valid JSON") from None
            return call.name, self._parse_args(tool, raw_args), call.id
        text = strip_think(response.content)
        if not text:
            raise _Invalid("- the reply had neither a tool call nor an answer")
        return "final", FinalAnswer(text=text), None

    def _parse_action(self, text: str, by_name: dict[str, ToolSpec]) -> tuple[str, BaseModel]:
        try:
            data = extract_json(text)
        except JSONExtractError as exc:
            raise _Invalid(f"- the reply was not a JSON object ({exc})") from None
        if not isinstance(data, dict):
            raise _Invalid("- the reply must be a JSON object")
        action = data.get("action")
        args = data.get("args", {})
        if action == "final":
            try:
                return "final", FinalAnswer.model_validate(args)
            except ValidationError as exc:
                raise _Invalid(f"final args:\n{_format_validation_error(exc)}") from None
        if not isinstance(action, str) or action not in by_name:
            raise _Invalid(f"- unknown action {action!r}; use one of {[*sorted(by_name), 'final']}")
        return action, self._parse_args(by_name[action], args)

    # ------------------------------------------------------------------ records

    @staticmethod
    def _meta(ref: ModelRef, caps: ModelCapabilities, stats: CallStats, repairs: int) -> CallMeta:
        return CallMeta(
            model=ref.model,
            gateway_name=caps.gateway_name,
            resolved_model=stats.resolved_model,
            tokens_in=stats.tokens_in,
            tokens_out=stats.tokens_out,
            latency_ms=stats.latency_ms,
            retries=stats.retries,
            repairs=repairs,
        )

    def _fail(
        self,
        role: Role,
        ref: ModelRef,
        prompt: Prompt,
        budget: BudgetScope,
        stats: CallStats,
        run: RunHandle | None,
        structured_mode: StructuredMode | None,
        tool_mode: ToolMode | None,
        err: LLMError,
    ) -> None:
        status: CallStatus = "error"
        error_kind: str = type(err).__name__
        if isinstance(err, BudgetExceeded):
            status = "budget_exceeded"
        elif isinstance(err, CircuitOpen):
            status = "circuit_open"
        elif isinstance(err, ProviderError):
            error_kind = err.kind
        self._record(
            role, ref, prompt, budget, stats, run, structured_mode, tool_mode, status, error_kind
        )

    def _record(
        self,
        role: Role,
        ref: ModelRef,
        prompt: Prompt,
        budget: BudgetScope,
        stats: CallStats,
        run: RunHandle | None,
        structured_mode: StructuredMode | None,
        tool_mode: ToolMode | None,
        status: CallStatus,
        error_kind: str | None = None,
    ) -> None:
        rec = LLMCallRecord(
            role=role,
            provider=ref.provider,
            model=ref.model,
            resolved_model=stats.resolved_model,
            prompt_version=prompt.tag,
            structured_mode=structured_mode,
            tool_mode=tool_mode,
            tokens_in=stats.tokens_in,
            tokens_out=stats.tokens_out,
            latency_ms=stats.latency_ms,
            upstream_latency_ms=stats.upstream_latency_ms,
            retries=stats.retries,
            budget_key=budget.key,
            status=status,
            error_kind=error_kind,
            run_id=run.id if run is not None else None,
        )
        self.recorder.record(rec)
        if run is not None and self.tracer is not None:
            self.tracer.record_llm_call(run, rec)


def attempted_text(response: ChatResponse) -> str:
    """What the model tried, shown back to it in a repair turn (never its reasoning)."""
    if response.tool_calls:
        call = response.tool_calls[0]
        return json.dumps({"tool": call.name, "arguments": call.arguments})
    return strip_think(response.content)
