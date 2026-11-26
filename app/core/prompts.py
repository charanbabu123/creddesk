"""Prompt registry (CLAUDE.md rule 9): every LLM call uses a versioned prompt file.

Files live in `app/agent/prompts/<id>.md` with YAML front matter:

    ---
    id: llm.repair
    version: 1
    ---
    prompt text, with {{placeholders}}

`prompts.lock.json` records id -> version + content hash. Changing a prompt's content without
bumping its version fails a test. Update the lock with `python -m app.core.prompts --update-lock`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import yaml

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "agent" / "prompts"
LOCK_PATH = PROMPTS_DIR / "prompts.lock.json"
_PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")


class PromptError(ValueError):
    pass


@dataclass(frozen=True)
class Prompt:
    id: str
    version: int
    text: str

    def __iter__(self) -> Iterator[Any]:
        """Unpackable as `(text, version)`."""
        yield self.text
        yield self.version

    @property
    def tag(self) -> str:
        """What `llm_calls.prompt_version` stores, e.g. `smoke.extract@1`."""
        return f"{self.id}@{self.version}"

    @property
    def content_hash(self) -> str:
        return content_hash(self.text)

    def render(self, **values: str) -> str:
        """Fill `{{name}}` placeholders. Unknown or missing names raise, so typos fail loudly."""
        missing = {m.group(1) for m in _PLACEHOLDER.finditer(self.text)} - values.keys()
        if missing:
            raise PromptError(f"prompt {self.id} is missing values for {sorted(missing)}")

        def _sub(match: re.Match[str]) -> str:
            return values[match.group(1)]

        return _PLACEHOLDER.sub(_sub, self.text)


def content_hash(text: str) -> str:
    normalized = text.replace("\r\n", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def parse_prompt_file(path: Path) -> Prompt:
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    if not raw.startswith("---\n"):
        raise PromptError(f"{path.name}: missing YAML front matter")
    end = raw.find("\n---\n", 4)
    if end == -1:
        raise PromptError(f"{path.name}: unterminated front matter")
    meta = yaml.safe_load(raw[4:end]) or {}
    body = raw[end + len("\n---\n") :].strip() + "\n"
    prompt_id = meta.get("id")
    version = meta.get("version")
    if not isinstance(prompt_id, str) or not prompt_id:
        raise PromptError(f"{path.name}: front matter needs a string `id`")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise PromptError(f"{path.name}: front matter needs an integer `version` >= 1")
    if path.stem != prompt_id:
        raise PromptError(f"{path.name}: file name must be `{prompt_id}.md`")
    return Prompt(id=prompt_id, version=version, text=body)


def discover(prompts_dir: Path = PROMPTS_DIR) -> dict[str, Prompt]:
    prompts: dict[str, Prompt] = {}
    for path in sorted(prompts_dir.glob("*.md")):
        prompt = parse_prompt_file(path)
        prompts[prompt.id] = prompt
    return prompts


@cache
def load_prompt(prompt_id: str) -> Prompt:
    path = PROMPTS_DIR / f"{prompt_id}.md"
    if not path.is_file():
        raise PromptError(f"unknown prompt {prompt_id!r}")
    return parse_prompt_file(path)


def read_lock(lock_path: Path = LOCK_PATH) -> dict[str, dict[str, Any]]:
    if not lock_path.is_file():
        return {}
    data: dict[str, dict[str, Any]] = json.loads(lock_path.read_text(encoding="utf-8"))
    return data


def lock_problems(prompts: dict[str, Prompt], lock: dict[str, dict[str, Any]]) -> list[str]:
    """Everything that makes the lock stale or a prompt change unversioned."""
    problems: list[str] = []
    for prompt_id, prompt in prompts.items():
        entry = lock.get(prompt_id)
        if entry is None:
            problems.append(f"{prompt_id}: not in prompts.lock.json (run --update-lock)")
            continue
        same_hash = entry.get("sha256") == prompt.content_hash
        same_version = entry.get("version") == prompt.version
        if not same_hash and same_version:
            problems.append(
                f"{prompt_id}: content changed without a version bump (still v{prompt.version})"
            )
        elif not same_hash or not same_version:
            problems.append(f"{prompt_id}: lock is stale (run --update-lock)")
    for prompt_id in lock.keys() - prompts.keys():
        problems.append(f"{prompt_id}: in prompts.lock.json but the file is gone")
    return problems


def update_lock(prompts_dir: Path = PROMPTS_DIR, lock_path: Path = LOCK_PATH) -> list[str]:
    """Rewrite the lock. Refuses when a prompt changed without a version bump."""
    prompts = discover(prompts_dir)
    lock = read_lock(lock_path)
    unversioned = [p for p in lock_problems(prompts, lock) if "without a version bump" in p]
    if unversioned:
        return unversioned
    new_lock = {
        pid: {"version": p.version, "sha256": p.content_hash} for pid, p in sorted(prompts.items())
    }
    lock_path.write_text(json.dumps(new_lock, indent=2) + "\n", encoding="utf-8", newline="\n")
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prompt registry checks")
    parser.add_argument("--update-lock", action="store_true")
    args = parser.parse_args(argv)
    problems = update_lock() if args.update_lock else lock_problems(discover(), read_lock())
    for problem in problems:
        print(problem)
    if not problems:
        print("prompts.lock.json is current" if not args.update_lock else "lock updated")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
