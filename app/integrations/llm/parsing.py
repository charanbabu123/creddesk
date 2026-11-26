"""Output parsing: strip `<think>` blocks (never stored) and extract JSON from model text."""

from __future__ import annotations

import json
import re
from typing import Any

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"```(?:json|JSON)?\s*\n?(.*?)```", re.DOTALL)


class JSONExtractError(ValueError):
    pass


def strip_think(text: str | None) -> str:
    """Remove `<think>...</think>` blocks, a leading unterminated `<think>` (truncated reasoning),
    and a stray leading `</think>` (when the chat template opened the block in the prompt)."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK.sub("", text)
    lowered = cleaned.lower()
    open_at = lowered.find("<think>")
    if open_at != -1:
        # Unterminated block: everything after it is reasoning.
        cleaned = cleaned[:open_at]
        lowered = cleaned.lower()
    close_at = lowered.find("</think>")
    if close_at != -1:
        cleaned = cleaned[close_at + len("</think>") :]
    return cleaned.strip()


def extract_json(text: str) -> Any:
    """Parse JSON from model output: the whole text, then fenced blocks, then the first object."""
    candidate = text.strip()
    if not candidate:
        raise JSONExtractError("empty output")
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass
    for match in _FENCE.finditer(candidate):
        try:
            return json.loads(match.group(1).strip())
        except json.JSONDecodeError:
            continue
    decoder = json.JSONDecoder()
    for index, char in enumerate(candidate):
        if char in "{[":
            try:
                value, _ = decoder.raw_decode(candidate, index)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
    raise JSONExtractError("no JSON object found in output")
