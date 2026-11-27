"""Cache keys with no DB imports, so the LLM client can build them cheaply (SPEC §15)."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def exact_key(
    *,
    provider: str,
    model: str,
    prompt_tag: str,
    prompt_hash: str,
    schema: dict[str, Any],
    messages: list[dict[str, Any]],
    params: dict[str, Any],
) -> str:
    payload = {
        "provider": provider,
        "model": model,
        "prompt": prompt_tag,
        "prompt_hash": prompt_hash,
        "schema": hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest(),
        "messages": messages,
        "params": params,
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return "llm:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()
