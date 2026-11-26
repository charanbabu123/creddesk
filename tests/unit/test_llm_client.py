"""LLMClient: structured-output fallbacks, repairs, tool modes, thinking, determinism, records."""

from __future__ import annotations

import json

import pytest

from app.core.prompts import load_prompt
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.client import FinalAnswer, ToolSpec
from app.integrations.llm.errors import (
    BudgetExceeded,
    CircuitOpen,
    LLMOutputInvalid,
    ProviderError,
)
from app.integrations.llm.fake import reply
from app.integrations.llm.roles import ModelRef
from tests.unit.llm_helpers import BIG_BUDGET, GEMMA, QWEN, Answer, WeatherArgs, harness

PROMPT = load_prompt("smoke.extract")
GOOD = json.dumps({"city": "Paris", "population_millions": 2.1})
UNSUPPORTED = ProviderError("bad_request", "response_format not supported", status=400)


# ---------------------------------------------------------------- structured: modes


def test_json_schema_success_records_one_call() -> None:
    h = harness([reply(GOOD, tokens_in=30, tokens_out=12)])
    result = h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)

    assert result.value == Answer(city="Paris", population_millions=2.1)
    assert result.mode == "json_schema"
    request = h.provider.last_request()
    assert request.model == "vllm/qwen3-14b"
    assert request.response_format is not None
    assert request.response_format["type"] == "json_schema"
    assert request.response_format["json_schema"]["schema"] == Answer.model_json_schema()
    assert h.system() == PROMPT.text  # no schema instructions needed in json_schema mode
    assert request.temperature == 0.0
    assert request.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}
    [rec] = h.recorder.records
    assert (rec.status, rec.structured_mode, rec.prompt_version) == (
        "ok",
        "json_schema",
        PROMPT.tag,
    )
    assert (rec.model, rec.role, rec.tokens_in, rec.tokens_out, rec.retries) == (
        "qwen3-14b",
        "reasoning",
        30,
        12,
        0,
    )


def test_json_schema_400_steps_down_to_json_object_and_is_remembered() -> None:
    h = harness([UNSUPPORTED, reply(GOOD), reply(GOOD)])
    first = h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert first.mode == "json_object"
    assert h.provider.requests[1].response_format == {"type": "json_object"}
    assert '"population_millions"' in h.system(1)  # schema instructions added

    second = h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert second.mode == "json_object"
    assert h.provider.calls == 3  # no second json_schema attempt
    assert [r.structured_mode for r in h.recorder.records] == ["json_object", "json_object"]


def test_json_object_400_steps_down_to_prompt_only() -> None:
    h = harness([UNSUPPORTED, reply(GOOD)])
    result = h.client.structured("triage", PROMPT, "hi", Answer, BIG_BUDGET)  # gemma: json_object
    assert result.mode == "prompt"
    assert h.provider.requests[0].response_format == {"type": "json_object"}
    assert h.provider.requests[1].response_format is None
    assert "JSON Schema" in h.system(1)


def test_full_chain_json_schema_to_json_object_to_prompt() -> None:
    h = harness([UNSUPPORTED, UNSUPPORTED, reply(GOOD)])
    result = h.client.structured("judge", PROMPT, "hi", Answer, BIG_BUDGET)
    assert result.mode == "prompt"
    formats = [r.response_format for r in h.provider.requests]
    assert formats[0] is not None
    assert formats[0]["type"] == "json_schema"
    assert formats[1] == {"type": "json_object"}
    assert formats[2] is None
    assert len(h.recorder.records) == 1


def test_context_length_error_does_not_step_down() -> None:
    err = ProviderError("context_length", "maximum context length exceeded", status=400)
    h = harness([err])
    with pytest.raises(ProviderError):
        h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert h.provider.calls == 1
    [rec] = h.recorder.records
    assert (rec.status, rec.error_kind) == ("error", "context_length")


# ---------------------------------------------------------------- structured: repairs


def test_one_repair_then_success() -> None:
    h = harness([reply("not json at all"), reply(GOOD)])
    result = h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert result.meta.repairs == 1
    assert "could not be used" in h.last_user()
    [rec] = h.recorder.records
    assert (rec.status, rec.retries, rec.tokens_in) == ("ok", 1, 40)


def test_two_repairs_then_success_with_validation_errors_in_prompt() -> None:
    wrong_type = json.dumps({"city": "Paris", "population_millions": "many"})
    h = harness([reply(wrong_type), reply('{"city": "Paris"}'), reply(GOOD)])
    result = h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert result.meta.repairs == 2
    assert "population_millions" in h.last_user(1)
    assert "population_millions" in h.last_user(2)


def test_fails_closed_after_two_repairs() -> None:
    h = harness([reply("nope"), reply("still nope"), reply('{"city": 1}')])
    with pytest.raises(LLMOutputInvalid):
        h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert h.provider.calls == 3
    [rec] = h.recorder.records
    assert (rec.status, rec.retries) == ("invalid_output", 2)


def test_think_blocks_are_stripped_and_never_echoed_back() -> None:
    h = harness([reply("<think>secret reasoning</think>oops"), reply(f"<think>x</think>{GOOD}")])
    result = h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert result.value.city == "Paris"
    echoed = json.dumps(h.provider.requests[1].messages)
    assert "secret reasoning" not in echoed


def test_code_fenced_json_is_accepted() -> None:
    h = harness([reply(f"Here you go:\n```json\n{GOOD}\n```")])
    assert h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET).value.city == "Paris"


# ---------------------------------------------------------------- thinking and determinism


def test_no_think_switch_appended_when_kwargs_unsupported() -> None:
    caps = {"qwen3-14b": QWEN.model_copy(update={"thinking_control": "no_think"})}
    h = harness([reply(GOOD)], caps=caps)
    h.client.structured("reasoning", PROMPT, "hello", Answer, BIG_BUDGET)
    assert h.last_user().endswith("/no_think")
    assert h.provider.last_request().extra_body is None


def test_reasoning_thinking_only_affects_the_reasoning_role() -> None:
    h = harness([reply(GOOD), reply(GOOD)], reasoning_thinking=True)
    h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    h.client.structured("judge", PROMPT, "hi", Answer, BIG_BUDGET)
    bodies = [r.extra_body for r in h.provider.requests]
    assert bodies[0] == {"chat_template_kwargs": {"enable_thinking": True}}
    assert bodies[1] == {"chat_template_kwargs": {"enable_thinking": False}}


def test_generator_uses_temperature_and_seed_only_when_supported() -> None:
    h = harness([reply(GOOD), reply(GOOD)])
    h.client.structured(
        "generator",
        PROMPT,
        "hi",
        Answer,
        BIG_BUDGET,
        model=ModelRef("bifrost", "qwen3-14b"),
        seed=7,
    )
    h.client.structured(
        "generator",
        PROMPT,
        "hi",
        Answer,
        BIG_BUDGET,
        model=ModelRef("bifrost", "gemma3-12b"),
        seed=7,
    )
    qwen, gemma = h.provider.requests
    assert (qwen.temperature, qwen.seed) == (0.8, 7)
    assert (gemma.temperature, gemma.seed) == (0.8, None)


def test_generator_role_alternates_models() -> None:
    h = harness([reply(GOOD)])
    roles = h.client.roles
    assert [roles.generator_for(i).model for i in range(4)] == [
        "qwen3-14b",
        "gemma3-12b",
        "qwen3-14b",
        "gemma3-12b",
    ]


def test_logprobs_requested_only_where_supported() -> None:
    h = harness([reply(GOOD), reply(GOOD)])
    h.client.structured(
        "reasoning", PROMPT, "hi", Answer, BIG_BUDGET, logprobs=True, top_logprobs=3
    )
    h.client.structured("triage", PROMPT, "hi", Answer, BIG_BUDGET, logprobs=True, top_logprobs=3)
    qwen, gemma = h.provider.requests
    assert (qwen.logprobs, qwen.top_logprobs) == (True, 3)
    assert (gemma.logprobs, gemma.top_logprobs) == (False, None)


def test_unknown_model_uses_conservative_modes() -> None:
    h = harness([reply(GOOD)], caps={})
    result = h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert result.mode == "prompt"
    assert h.provider.last_request().model == "qwen3-14b"
    assert h.provider.last_request().extra_body is None


def test_probe_and_smoke_roles_need_an_explicit_model() -> None:
    h = harness([])
    with pytest.raises(ValueError, match="explicit model"):
        h.client.structured("smoke", PROMPT, "hi", Answer, BIG_BUDGET)


# ---------------------------------------------------------------- budget and breaker


def test_budget_exceeded_makes_no_provider_call_and_alerts_once() -> None:
    h = harness([reply(GOOD, tokens_in=150, tokens_out=50)])
    scope = BudgetScope.batch("small", 300)
    h.client.structured("reasoning", PROMPT, "hi", Answer, scope, max_tokens=10)
    for _ in range(2):
        with pytest.raises(BudgetExceeded):
            h.client.structured("reasoning", PROMPT, "hi", Answer, scope, max_tokens=200)
    assert h.provider.calls == 1
    assert [r.status for r in h.recorder.records] == ["ok", "budget_exceeded", "budget_exceeded"]
    assert len(h.alerts) == 1
    assert h.alerts[0][0] == "budget:batch:small"


def test_daily_and_batch_budgets_are_separate_ledgers() -> None:
    h = harness([reply(GOOD, tokens_in=500, tokens_out=0), reply(GOOD)])
    daily = BudgetScope.live(600)
    batch = BudgetScope.batch("job-1", 100_000)
    h.client.structured("reasoning", PROMPT, "hi", Answer, daily, max_tokens=10)
    with pytest.raises(BudgetExceeded):
        h.client.structured("reasoning", PROMPT, "hi", Answer, daily, max_tokens=200)
    h.client.structured("reasoning", PROMPT, "hi", Answer, batch, max_tokens=200)  # unaffected
    assert h.recorder.used(daily.key) == 500
    assert h.provider.calls == 2


def test_repair_attempts_count_against_the_budget() -> None:
    h = harness([reply("bad", tokens_in=100, tokens_out=100), reply(GOOD)])
    with pytest.raises(BudgetExceeded):
        h.client.structured(
            "reasoning", PROMPT, "hi", Answer, BudgetScope.batch("tight", 300), max_tokens=50
        )
    assert h.provider.calls == 1


def test_circuit_open_skips_the_provider() -> None:
    h = harness([])
    assert h.breaker is not None
    for _ in range(5):
        h.breaker.record_failure()
    with pytest.raises(CircuitOpen):
        h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert h.provider.calls == 0
    assert h.recorder.records[0].status == "circuit_open"


# ---------------------------------------------------------------- tool steps

TOOLS = [ToolSpec("get_weather", "Weather for a city", WeatherArgs)]
MESSAGES = [{"role": "user", "content": "Weather in Paris?"}]


def test_native_tool_call() -> None:
    h = harness([reply(None, tool_calls=[("get_weather", '{"city": "Paris"}')])])
    decision = h.client.tool_step("reasoning", PROMPT, MESSAGES, TOOLS, BIG_BUDGET)
    assert (decision.action, decision.mode, decision.tool_call_id) == (
        "get_weather",
        "native",
        "call_0",
    )
    assert decision.args == WeatherArgs(city="Paris")
    request = h.provider.last_request()
    assert request.tool_choice == "auto"
    assert request.tools is not None
    assert request.tools[0]["function"]["parameters"] == WeatherArgs.model_json_schema()
    assert h.recorder.records[0].tool_mode == "native"


def test_native_text_reply_is_final() -> None:
    h = harness([reply("<think>hmm</think>It is sunny.")])
    decision = h.client.tool_step("reasoning", PROMPT, MESSAGES, TOOLS, BIG_BUDGET)
    assert decision.is_final
    assert decision.args == FinalAnswer(text="It is sunny.")


def test_native_tools_400_falls_back_to_json_actions_and_is_remembered() -> None:
    tool_error = ProviderError("bad_request", '"auto" tool choice requires flags', status=400)
    action = json.dumps({"action": "get_weather", "args": {"city": "Lyon"}})
    h = harness([tool_error, reply(action), reply(action)])
    first = h.client.tool_step("reasoning", PROMPT, MESSAGES, TOOLS, BIG_BUDGET)
    assert (first.action, first.mode) == ("get_weather", "json_actions")
    fallback = h.provider.requests[1]
    assert fallback.tools is None
    assert fallback.response_format == {"type": "json_object"}
    assert '"action"' in h.system(1)

    h.client.tool_step("reasoning", PROMPT, MESSAGES, TOOLS, BIG_BUDGET)
    assert h.provider.requests[2].tools is None  # remembered


def test_json_actions_final_answer() -> None:
    h = harness([reply(json.dumps({"action": "final", "args": {"text": "Done."}}))])
    decision = h.client.tool_step("triage", PROMPT, MESSAGES, TOOLS, BIG_BUDGET)  # gemma
    assert decision.is_final
    assert decision.args == FinalAnswer(text="Done.")
    assert decision.mode == "json_actions"


def test_json_actions_invalid_action_is_repaired() -> None:
    bad = json.dumps({"action": "delete_provider", "args": {}})
    good = json.dumps({"action": "get_weather", "args": {"city": "Nice"}})
    h = harness([reply(bad), reply(good)])
    decision = h.client.tool_step("triage", PROMPT, MESSAGES, TOOLS, BIG_BUDGET)
    assert decision.args == WeatherArgs(city="Nice")
    assert "unknown action" in h.last_user()


def test_json_actions_invalid_args_fail_closed() -> None:
    bad = json.dumps({"action": "get_weather", "args": {"town": "Nice"}})
    h = harness([reply(bad), reply(bad), reply(bad)])
    with pytest.raises(LLMOutputInvalid):
        h.client.tool_step("triage", PROMPT, MESSAGES, TOOLS, BIG_BUDGET)
    assert h.recorder.records[0].status == "invalid_output"


def test_native_bad_arguments_are_repaired() -> None:
    h = harness(
        [
            reply(None, tool_calls=[("get_weather", "{not json")]),
            reply(None, tool_calls=[("get_weather", '{"city": "Paris"}')]),
        ]
    )
    decision = h.client.tool_step("reasoning", PROMPT, MESSAGES, TOOLS, BIG_BUDGET)
    assert decision.meta.repairs == 1
    assert "not valid JSON" in h.last_user()


def test_json_actions_without_structured_support_uses_prompt_only() -> None:
    caps = {"gemma3-12b": GEMMA.model_copy(update={"structured_mode": "prompt"})}
    h = harness([reply(json.dumps({"action": "final", "args": {"text": "ok"}}))], caps=caps)
    h.client.tool_step("triage", PROMPT, MESSAGES, TOOLS, BIG_BUDGET)
    assert h.provider.last_request().response_format is None


def test_final_is_a_reserved_tool_name() -> None:
    h = harness([])
    with pytest.raises(ValueError, match="reserved"):
        h.client.tool_step(
            "reasoning", PROMPT, MESSAGES, [ToolSpec("final", "x", WeatherArgs)], BIG_BUDGET
        )
