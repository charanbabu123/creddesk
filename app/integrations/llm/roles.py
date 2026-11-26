"""Role -> model mapping from env (SPEC §30).

A value may carry a known provider prefix (`bifrost:qwen3-14b`). Only known prefixes are parsed, so
gateway model names that contain their own prefix (`vllm/qwen3-14b`, even `vllm:qwen3`) pass through
unchanged (ADR-000 R26).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.core.settings import Settings

KNOWN_PROVIDERS: frozenset[str] = frozenset({"bifrost"})

ConfiguredRole = Literal["triage", "reasoning", "judge", "generator"]
Role = Literal["triage", "reasoning", "judge", "generator", "probe", "smoke"]


@dataclass(frozen=True)
class ModelRef:
    provider: str
    model: str

    def __str__(self) -> str:
        return f"{self.provider}:{self.model}"


def parse_model_ref(value: str, default_provider: str) -> ModelRef:
    value = value.strip()
    prefix, sep, rest = value.partition(":")
    if sep and prefix.lower() in KNOWN_PROVIDERS and rest:
        return ModelRef(provider=prefix.lower(), model=rest)
    return ModelRef(provider=default_provider, model=value)


class RoleMap:
    def __init__(self, settings: Settings) -> None:
        provider = settings.llm_provider
        self._single: dict[str, ModelRef] = {
            "triage": parse_model_ref(settings.model_triage, provider),
            "reasoning": parse_model_ref(settings.model_reasoning, provider),
            "judge": parse_model_ref(settings.model_judge, provider),
        }
        self._generators = [parse_model_ref(m, provider) for m in settings.model_generator]
        self._tco = [parse_model_ref(m, provider) for m in settings.tco_models]

    def ref(self, role: ConfiguredRole, index: int = 0) -> ModelRef:
        if role == "generator":
            return self.generator_for(index)
        return self._single[role]

    def generator_for(self, index: int) -> ModelRef:
        """Deterministic alternation over MODEL_GENERATOR (one model per ticket index)."""
        return self._generators[index % len(self._generators)]

    @property
    def generators(self) -> list[ModelRef]:
        return list(self._generators)

    @property
    def tco_models(self) -> list[ModelRef]:
        return list(self._tco)

    def all_models(self) -> list[ModelRef]:
        """Distinct configured models across every role and TCO_MODELS, in a stable order."""
        seen: dict[tuple[str, str], ModelRef] = {}
        for ref in [*self._single.values(), *self._generators, *self._tco]:
            seen.setdefault((ref.provider, ref.model), ref)
        return list(seen.values())
