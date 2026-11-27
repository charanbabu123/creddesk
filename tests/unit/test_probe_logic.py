"""Probe output logic (no gateway): thinking detection, name matching, private prefixes, YAML."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.core.scrub import Scrubber
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.fake import reply
from app.integrations.llm.probe import (
    Bench,
    Check,
    ModelReport,
    Prober,
    detect_thinking,
    findings_for,
    hide_prefix,
    private_prefixes,
    render_markdown,
    render_yaml,
    write_checked,
)


@pytest.mark.parametrize(
    ("content", "reasoning", "expected"),
    [
        ("42", None, False),
        ("42", "Okay, let's add.", True),
        ("42", "  \n", False),
        ("<think>\n\n</think>\n\n42", None, False),
        ("<think>add them</think>42", None, True),
        ("<think>still going", None, True),
        ("adding 17 and 25</think>42", None, True),
    ],
)
def test_detect_thinking(content: str, reasoning: str | None, expected: bool) -> None:
    assert detect_thinking(reply(content, reasoning=reasoning)) is expected


def test_match_model_prefers_exact_then_unique_prefix() -> None:
    listed = {"vllm/gemma3-12b": {}, "team-a/qwen3-14b": {}, "qwen3-8b": {}}
    assert Prober.match_model("qwen3-8b", listed) == ("qwen3-8b", True, "listed as configured")
    assert Prober.match_model("gemma3-12b", listed)[0] == "vllm/gemma3-12b"
    assert Prober.match_model("mystery", listed) == (
        "mystery",
        False,
        "not in /v1/models; using the configured name",
    )
    two = {"a/qwen3-14b": {}, "b/qwen3-14b": {}}
    name, listed_ok, note = Prober.match_model("qwen3-14b", two)
    assert (name, listed_ok) == ("a/qwen3-14b", True)
    assert "a/" not in note


def test_hide_prefix() -> None:
    assert hide_prefix("ops-box-7/qwen3-14b") == "<provider>/qwen3-14b"
    assert hide_prefix("qwen3-14b") == "qwen3-14b"


def report(**overrides: object) -> ModelReport:
    base = ModelReport(
        configured="qwen3-14b",
        gateway_name="qwen3-14b",
        listed=True,
        listed_name="ops-box-7/qwen3-14b",
        resolved_model="ops-box-7/qwen3-14b",
        basic=Check("ok"),
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def test_private_prefixes_never_reach_written_files(tmp_path: Path) -> None:
    reports = [report()]
    private = private_prefixes(reports)
    assert private == ["ops-box-7"]
    out = tmp_path / "doc.md"
    write_checked(
        out, render_markdown(reports, "now", BudgetScope.batch("p", 10)), Scrubber(), private
    )
    text = out.read_text(encoding="utf-8")
    assert "ops-box-7" not in text
    assert "<provider>/qwen3-14b" in text


def test_write_checked_refuses_leftover_gateway_host(tmp_path: Path) -> None:
    scrubber = Scrubber(hosts=["gw.example.test"])
    write_checked(tmp_path / "ok.md", "host gw.example.test", scrubber)  # scrubbed, so fine
    assert "[gateway]" in (tmp_path / "ok.md").read_text(encoding="utf-8")


def test_findings_cover_thinking_caps_context_and_concurrency() -> None:
    r = report(
        thinks_by_default=True,
        thinking_control="none",
        structured_reasoning=False,
        structured_tokens_out=25,
        max_tokens=Check("ignored", "asked for 16, got 400 output tokens"),
        benches=[Bench(1, aggregate_tok_s=55.0), Bench(2, aggregate_tok_s=31.0)],
    )
    text = "\n".join(findings_for([r]))
    assert "chat_template_kwargs" in text
    assert "skips reasoning" in text
    assert "ignores `max_tokens`" in text
    assert "max context is not exposed" in text
    assert "no throughput gain" in text


def test_hidden_reasoning_under_structured_output_is_reported() -> None:
    r = report(
        thinks_by_default=True,
        thinking_control="none",
        structured_reasoning=True,
        structured_reasoning_est=400,
        structured_tokens_out=20,
    )
    text = "\n".join(findings_for([r]))
    assert "still reasons under `response_format`" in text
    assert "reported only 20" in text
    assert "skips reasoning" not in text


def gemma_report(**overrides: object) -> ModelReport:
    return report(
        configured="gemma3-12b",
        gateway_name="gemma3-12b",
        listed_name=None,
        resolved_model=None,
        **overrides,
    )


def test_markdown_flags_reasoning_ttft_and_unequal_benchmark_output() -> None:
    gemma = gemma_report(
        ttft_ms=1406,
        benches=[
            Bench(1, mean_tokens_out=180, per_request_tok_s=59.5),
            Bench(2, mean_tokens_out=184),
        ],
    )
    qwen = report(
        thinks_by_default=True,
        thinking_control="none",
        ttft_ms=1264,
        benches=[
            Bench(1, mean_tokens_out=516, per_request_tok_s=56.1),
            Bench(2, mean_tokens_out=518),
        ],
    )
    text = render_markdown([gemma, qwen], "now", BudgetScope.batch("p", 10))
    assert "| TTFT, streaming (first token, reasoning included) | 1406 ms |" in text
    assert "1264 ms (first reasoning token)" in text
    assert "For `qwen3-14b` that is the first reasoning token, not the first visible" in text
    assert "| 180 / 184 | 516 / 518 (cap ignored) |" in text
    assert "don't compare like with like" in text
    assert "(`qwen3-14b` ignored the 200-token cap)" in text
    assert "and it was comparable: 59.5 tok/s for `gemma3-12b` and 56.1 tok/s" in text
    assert "mean output per request: 516 tokens at concurrency 1, 518 at concurrency 2." in text
    assert text.count("The model ignored the 200-token cap.") == 1
    assert "Where none works (`qwen3-14b`), the model still reasons on every call" in text
    assert "up to 200 output tokens each" not in text


def test_markdown_has_no_comparison_caveats_when_models_are_comparable() -> None:
    a = gemma_report(ttft_ms=900, benches=[Bench(1, mean_tokens_out=180, per_request_tok_s=59.0)])
    b = report(ttft_ms=950, benches=[Bench(1, mean_tokens_out=190, per_request_tok_s=57.0)])
    text = render_markdown([a, b], "now", BudgetScope.batch("p", 10))
    assert "Reading the table" not in text
    assert "first reasoning token" not in text
    assert "cap ignored" not in text


def test_render_yaml_keeps_manual_context_override() -> None:
    previous = {"models": {"qwen3-14b": {"gateway_name": "x", "max_context_override": 32768}}}
    out = yaml.safe_load(render_yaml([report()], previous, "now", ["probe.basic@1"]))
    entry = out["models"]["qwen3-14b"]
    assert entry["max_context_override"] == 32768
    assert entry["gateway_name"] == "qwen3-14b"
    assert entry["max_tokens_enforced"] is False
