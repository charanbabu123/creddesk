"""Parsing, role mapping and the capabilities registry."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.integrations.llm.capabilities import CapabilityRegistry
from app.integrations.llm.parsing import JSONExtractError, extract_json, strip_think
from app.integrations.llm.roles import ModelRef, RoleMap, parse_model_ref
from tests.conftest import make_settings


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<think>plan</think>answer", "answer"),
        ("<THINK>\n\n</THINK>\n\nanswer", "answer"),
        ("<think>a</think>x<think>b</think>y", "xy"),
        ("<think>truncated reasoning that never ends", ""),
        ("stray close</think>answer", "answer"),
        ("plain answer", "plain answer"),
        (None, ""),
    ],
)
def test_strip_think(raw: str | None, expected: str) -> None:
    assert strip_think(raw) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1}', {"a": 1}),
        ('```json\n{"a": 1}\n```', {"a": 1}),
        ('Sure! {"a": {"b": [1, 2]}} hope that helps', {"a": {"b": [1, 2]}}),
        ('noise {bad} then {"a": 2}', {"a": 2}),
    ],
)
def test_extract_json(text: str, expected: object) -> None:
    assert extract_json(text) == expected


@pytest.mark.parametrize("text", ["", "no json here", "{unclosed"])
def test_extract_json_failures(text: str) -> None:
    with pytest.raises(JSONExtractError):
        extract_json(text)


def test_known_prefix_is_parsed_unknown_prefixes_pass_through() -> None:
    assert parse_model_ref("bifrost:qwen3-14b", "bifrost") == ModelRef("bifrost", "qwen3-14b")
    assert parse_model_ref("BIFROST:qwen3-14b", "bifrost") == ModelRef("bifrost", "qwen3-14b")
    assert parse_model_ref("vllm/qwen3-14b", "bifrost") == ModelRef("bifrost", "vllm/qwen3-14b")
    assert parse_model_ref("vllm:qwen3", "bifrost") == ModelRef("bifrost", "vllm:qwen3")
    assert parse_model_ref(" gemma3-12b ", "bifrost") == ModelRef("bifrost", "gemma3-12b")


def test_role_map_from_settings() -> None:
    roles = RoleMap(
        make_settings(
            model_triage="bifrost:gemma3-12b",
            model_generator="qwen3-14b, gemma3-12b",
            tco_models="bifrost:gemma3-12b,bifrost:qwen3-14b",
        )
    )
    assert roles.ref("triage") == ModelRef("bifrost", "gemma3-12b")
    assert roles.ref("judge").model == "qwen3-14b"
    assert [roles.generator_for(i).model for i in range(3)] == [
        "qwen3-14b",
        "gemma3-12b",
        "qwen3-14b",
    ]
    assert [m.model for m in roles.all_models()] == ["gemma3-12b", "qwen3-14b"]


def test_capabilities_load_and_conservative_defaults(tmp_path: Path) -> None:
    path = tmp_path / "caps.yaml"
    path.write_text(
        "models:\n"
        "  qwen3-14b:\n"
        "    gateway_name: vllm/qwen3-14b\n"
        "    structured_mode: json_schema\n"
        "    tool_mode: native\n"
        "    max_context: 32768\n"
        "    max_context_override: 16000\n",
        encoding="utf-8",
    )
    registry = CapabilityRegistry.load(path)
    qwen = registry.get("qwen3-14b")
    assert (qwen.structured_mode, qwen.tool_mode, qwen.effective_max_context) == (
        "json_schema",
        "native",
        16000,
    )
    unknown = registry.get("mystery")
    assert (unknown.structured_mode, unknown.tool_mode, unknown.thinking_control) == (
        "prompt",
        "json_actions",
        "none",
    )
    assert not unknown.supports_seed
    assert not unknown.supports_logprobs


def test_missing_capabilities_file_is_conservative(tmp_path: Path) -> None:
    registry = CapabilityRegistry.load(tmp_path / "missing.yaml")
    assert registry.get("qwen3-14b").structured_mode == "prompt"
