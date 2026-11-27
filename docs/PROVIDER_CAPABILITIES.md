# Provider capabilities

Measured by the capability probe (`uv run python -m app.integrations.llm.probe`) on 2026-11-27 07:40 UTC against a self-hosted OpenAI-compatible gateway (vLLM). The gateway is shared with production, so latency and throughput vary with its load. These are measurements, not assumptions. The probe is the source of truth where it disagrees with vendor docs.

## Summary

| | `gemma3-12b` | `qwen3-14b` |
|---|---|---|
| Model name sent | `gemma3-12b` | `qwen3-14b` |
| Resolved model (response headers) | `gemma3-12b` | `qwen3-14b` |
| Structured output mode | **json_schema** | **json_schema** |
| Tool-calling mode | **json_actions** | **native** |
| Thinking control | **none** | **none** |
| Thinks by default | no | yes |
| Reasoning in structured output | no (25 output tokens) | yes (~437 reasoning tokens est.; usage reported 20) |
| `max_tokens` enforced | enforced | ignored |
| Streaming | ok | ok |
| TTFT, streaming (first token, reasoning included) | 2250 ms | 1485 ms (first reasoning token) |
| Max context | **not exposed — ask the owner** | **not exposed — ask the owner** |
| Seed | accepted (repeatable at temperature 0.8) | accepted (repeatable at temperature 0.8) |
| Logprobs | passed through | passed through |
| Mean output tokens per benchmark request, concurrency 1 / 2 (`max_tokens` 200) | 180 / 181 | 516 / 518 (cap ignored) |
| p50 / p95 latency, concurrency 1 | 3093 ms / 3109 ms | 9195 ms / 9407 ms |
| Throughput, concurrency 1 (per request / aggregate) | 58.2 / 57.7 tok/s | 56.3 / 55.8 tok/s |
| p50 / p95 latency, concurrency 2 | 3117 ms / 3773 ms | 17288 ms / 17651 ms |
| Throughput, concurrency 2 (per request / aggregate) | 57.6 / 106.9 tok/s | 30.0 / 59.4 tok/s |

**Reading the table**

- TTFT is the time to the first streamed token of any kind. For `qwen3-14b` that is the first reasoning token, not the first visible answer text, which starts only after the reasoning ends.
- The latency rows don't compare like with like. Mean output per benchmark request at concurrency 1 was 180 tokens for `gemma3-12b` and 516 tokens for `qwen3-14b` (`qwen3-14b` ignored the 200-token cap). Per-token throughput is the fairer comparison, and it was comparable: 58.2 tok/s for `gemma3-12b` and 56.3 tok/s for `qwen3-14b` per request at concurrency 1, so most of the latency gap comes from answer length.

## Details per model

### `gemma3-12b`

- Listing: listed with a provider prefix.
- Basic chat: ok (replied 'pong'; 2 output tokens).
- Thinking: not needed (no reasoning by default; chat_template_kwargs accepted).
- `max_tokens`: enforced (asked for 16, got 16 output tokens (finish_reason=length)).
- JSON schema (`response_format.json_schema`): enforced (prose prompt still returned valid JSON).
- JSON mode (`response_format.json_object`): enforced (prose prompt still returned valid JSON).
- Native tools (`tools`, `tool_choice=auto`): rejected (bad_request: "auto" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set).
- Streaming: ok (3 chunks; TTFT 2250 ms; usage in final chunk: yes).
- Seed: accepted (repeatable at temperature 0.8).
- Logprobs: passed through (2 tokens; top_logprobs yes).
- Upstream-latency header: present.
- Response header names seen: `x-bifrost-original-model`, `x-bifrost-provider`, `x-bifrost-request-id`, `x-bifrost-request-type`, `x-bifrost-resolved-model`, `x-bifrost-routing-info-key`, `x-bifrost-routing-info-model`, `x-bifrost-routing-info-requested-model`, `x-bifrost-trace-id`, `x-bifrost-upstream-latency-ms`, `x-content-type-options`, `x-frame-options`, `x-request-id`.
- Benchmark: 8 requests at each concurrency with `max_tokens` 200; mean output per request: 180 tokens at concurrency 1, 181 at concurrency 2.
- Probe usage: 3589 tokens in 26 calls.

### `qwen3-14b`

- Listing: listed with a provider prefix.
- Basic chat: ok (replied 'pong'; 123 output tokens; thinks by default).
- Thinking: none (could not turn thinking off; <think> stripping only).
- `max_tokens`: ignored (asked for 16, got 503 output tokens (finish_reason=stop)).
- JSON schema (`response_format.json_schema`): enforced (prose prompt still returned valid JSON).
- JSON mode (`response_format.json_object`): enforced (prose prompt still returned valid JSON).
- Native tools (`tools`, `tool_choice=auto`): native (structured tool_calls returned).
- Streaming: ok (119 chunks; TTFT 1485 ms; usage in final chunk: yes).
- Seed: accepted (repeatable at temperature 0.8).
- Logprobs: passed through (116 tokens; top_logprobs yes).
- Upstream-latency header: present.
- Response header names seen: `x-bifrost-original-model`, `x-bifrost-provider`, `x-bifrost-request-id`, `x-bifrost-request-type`, `x-bifrost-resolved-model`, `x-bifrost-routing-info-alias-model-id`, `x-bifrost-routing-info-key`, `x-bifrost-routing-info-model`, `x-bifrost-routing-info-requested-model`, `x-bifrost-trace-id`, `x-bifrost-upstream-latency-ms`, `x-content-type-options`, `x-frame-options`, `x-request-id`.
- Benchmark: 8 requests at each concurrency with `max_tokens` 200; mean output per request: 516 tokens at concurrency 1, 518 at concurrency 2. The model ignored the 200-token cap.
- Probe usage: 15958 tokens in 27 calls.

## Findings and open items for the gateway owner

- `gemma3-12b`: max context is not exposed by `/v1/models`; set `max_context_override` in `config/model_capabilities.yaml` from the owner's answer.
- `qwen3-14b` reasons before every answer: the request carried `chat_template_kwargs.enable_thinking=false` and, separately, `/no_think`, and neither changed the output. Ask the owner whether that provider forwards `chat_template_kwargs` to vLLM.
- `qwen3-14b` still reasons under `response_format` constraints (~437 reasoning tokens, estimated from the text), but `usage.completion_tokens` reported only 20. CredDesk's budget ledger charges the larger of reported usage and a text-length estimate (chars / 3.5) whenever reasoning comes back, so budgets stay honest; these calls are slower than their reported usage suggests.
- `qwen3-14b` ignores `max_tokens` (asked for 16, got 503 output tokens (finish_reason=stop)); output length is bounded only by the request timeout, and budget pre-checks under-estimate these calls (the ledger still charges real usage). Ask the owner whether the cap is forwarded.
- `qwen3-14b`: max context is not exposed by `/v1/models`; set `max_context_override` in `config/model_capabilities.yaml` from the owner's answer.
- `qwen3-14b`: concurrency 2 gave no throughput gain (55.8 -> 59.4 tok/s aggregate); the upstream appears to serialize requests or was busy with production traffic during the run.

## What CredDesk does with this

- `LLMClient` starts at the structured mode above and steps down (json_schema -> json_object -> prompt) on a 400; outputs are always Pydantic-validated with at most 2 repair retries.
- Tool steps use native tool calls only where the probe found them working, otherwise the JSON action protocol.
- Thinking is switched off with whichever control the probe found working. Where none works (`qwen3-14b`), the model still reasons on every call: the reasoning arrives in a separate field or `<think>` block, is stripped, is never stored or logged, and its tokens count toward the budget. `REASONING_THINKING=true` turns thinking on for the reasoning role only.
- `seed` and `logprobs` are sent only to models where they passed through.
- Model names are sent bare when the gateway resolves them, so operator-specific provider prefixes stay out of committed files.
- Probe budget key: `batch:probe-20261127T074015` (cap 30,000 tokens).
