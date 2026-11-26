"""Prompt registry: front matter, rendering, and the lock that forces version bumps."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.prompts import (
    PromptError,
    discover,
    load_prompt,
    lock_problems,
    parse_prompt_file,
    read_lock,
    update_lock,
)


def write_prompt(directory: Path, prompt_id: str, version: int, body: str) -> None:
    (directory / f"{prompt_id}.md").write_text(
        f"---\nid: {prompt_id}\nversion: {version}\n---\n{body}\n", encoding="utf-8", newline="\n"
    )


def test_every_prompt_file_parses_and_the_lock_is_current() -> None:
    prompts = discover()
    assert {"llm.repair", "llm.schema_instructions", "llm.json_actions", "smoke.extract"} <= set(
        prompts
    )
    assert lock_problems(prompts, read_lock()) == []


def test_prompt_unpacks_as_text_and_version() -> None:
    text, version = load_prompt("llm.repair")
    assert version >= 1
    assert "{{errors}}" in text
    assert load_prompt("llm.repair").tag == f"llm.repair@{version}"


def test_render_fills_placeholders_and_rejects_missing_ones() -> None:
    prompt = load_prompt("llm.repair")
    assert "- bad field" in prompt.render(errors="- bad field")
    with pytest.raises(PromptError):
        prompt.render()


def test_content_change_without_version_bump_is_caught(tmp_path: Path) -> None:
    lock = tmp_path / "prompts.lock.json"
    write_prompt(tmp_path, "demo.prompt", 1, "original")
    assert update_lock(tmp_path, lock) == []
    write_prompt(tmp_path, "demo.prompt", 1, "edited")
    problems = lock_problems(discover(tmp_path), read_lock(lock))
    assert problems
    assert "without a version bump" in problems[0]
    assert update_lock(tmp_path, lock)  # refuses


def test_version_bump_requires_a_lock_update(tmp_path: Path) -> None:
    lock = tmp_path / "prompts.lock.json"
    write_prompt(tmp_path, "demo.prompt", 1, "original")
    update_lock(tmp_path, lock)
    write_prompt(tmp_path, "demo.prompt", 2, "edited")
    assert "stale" in lock_problems(discover(tmp_path), read_lock(lock))[0]
    assert update_lock(tmp_path, lock) == []
    assert lock_problems(discover(tmp_path), read_lock(lock)) == []


def test_crlf_does_not_change_the_hash(tmp_path: Path) -> None:
    lock = tmp_path / "prompts.lock.json"
    write_prompt(tmp_path, "demo.prompt", 1, "line one\nline two")
    update_lock(tmp_path, lock)
    path = tmp_path / "demo.prompt.md"
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert lock_problems(discover(tmp_path), read_lock(lock)) == []


@pytest.mark.parametrize(
    "content",
    [
        "no front matter",
        "---\nid: x.y\n---\nbody",
        "---\nid: other.name\nversion: 1\n---\nbody",
        "---\nid: x.y\nversion: zero\n---\nbody",
    ],
)
def test_invalid_prompt_files(tmp_path: Path, content: str) -> None:
    path = tmp_path / "x.y.md"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(PromptError):
        parse_prompt_file(path)
