"""Settings: env loading, lists, URL normalization, `.env.example` <-> Settings <-> SPEC §28."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.settings import Settings, normalize_base_url
from tests.conftest import make_settings

REPO = Path(__file__).resolve().parents[2]


def example_keys() -> set[str]:
    keys = set()
    for line in (REPO / ".env.example").read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Z][A-Z0-9_]*)=", line.strip())
        if match:
            keys.add(match.group(1))
    return keys


def spec_keys() -> set[str]:
    spec = (REPO / "docs" / "SPEC.md").read_text(encoding="utf-8")
    section = spec.split("## §28", 1)[1].split("\n## ", 1)[0]
    body = section.split("\n", 1)[1]  # skip the heading, which has its own backticks
    block = body.split("`", 1)[1].split("`", 1)[0]
    return {key.strip().split(" ")[0] for key in block.replace("\n", " ").split(",") if key.strip()}


def settings_keys() -> set[str]:
    return {name.upper() for name in Settings.model_fields}


def test_env_example_matches_settings_both_ways() -> None:
    assert example_keys() == settings_keys()


def test_settings_match_spec_section_28() -> None:
    assert spec_keys() == settings_keys()


def test_env_loading_and_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_GENERATOR", " qwen3-14b , gemma3-12b ,")
    monkeypatch.setenv("DEMO_EMAILS", "a@example.com,b@example.com")
    monkeypatch.setenv("BIFROST_MAX_CONCURRENCY", "3")
    monkeypatch.setenv("AUTO_REPLY_ENABLED", "false")
    s = make_settings()
    assert s.model_generator == ["qwen3-14b", "gemma3-12b"]
    assert s.demo_emails == ["a@example.com", "b@example.com"]
    assert s.bifrost_max_concurrency == 3
    assert s.auto_reply_enabled is False


def test_empty_values_fall_back_to_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLA_WARN_MINUTES", "")
    monkeypatch.setenv("DEMO_EMAILS", "")
    s = make_settings()
    assert s.sla_warn_minutes == 30
    assert s.demo_emails == []


def test_env_file_is_read(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("MODEL_TRIAGE=bifrost:gemma3-12b\nDAILY_TOKEN_BUDGET=123\n", encoding="utf-8")
    s = Settings(_env_file=env)  # type: ignore[call-arg]
    assert (s.model_triage, s.daily_token_budget) == ("bifrost:gemma3-12b", 123)


@pytest.mark.parametrize(
    "raw",
    [
        "https://gw.example.test",
        "https://gw.example.test/",
        "https://gw.example.test/v1",
        "https://gw.example.test/v1/",
        " https://gw.example.test/V1 ",
    ],
)
def test_gateway_url_normalization(raw: str) -> None:
    s = make_settings(bifrost_base_url=raw)
    assert s.bifrost_base_url == "https://gw.example.test"
    assert s.gateway_api_base == "https://gw.example.test/v1"
    assert s.gateway_host == "gw.example.test"


def test_path_prefix_is_kept() -> None:
    assert (
        normalize_base_url("https://gw.example.test/openai/v1") == "https://gw.example.test/openai"
    )


def test_secrets_are_hidden_and_listed() -> None:
    s = make_settings(bifrost_api_key="sk-abcdef123456", jsm_api_token="tok-987654321")
    assert "sk-abcdef123456" not in repr(s)
    assert set(s.secret_values()) == {"sk-abcdef123456", "tok-987654321"}


def test_invalid_values_are_rejected() -> None:
    with pytest.raises(ValidationError):
        make_settings(llm_provider="openai")
    with pytest.raises(ValidationError):
        make_settings(model_generator="")
    with pytest.raises(ValidationError):
        make_settings(bifrost_max_concurrency=0)
