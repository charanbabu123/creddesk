"""Per-model capabilities from `config/model_capabilities.yaml`, written by the probe.

A missing file or model falls back to the most conservative modes (prompt-only structured output,
JSON actions, no thinking control, no seed or logprobs) and logs a warning once.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict

log = logging.getLogger(__name__)

CAPABILITIES_PATH = Path(__file__).resolve().parents[3] / "config" / "model_capabilities.yaml"

StructuredMode = Literal["json_schema", "json_object", "prompt"]
ToolMode = Literal["native", "json_actions"]
ThinkingControl = Literal["chat_template_kwargs", "no_think", "none"]

STRUCTURED_ORDER: tuple[StructuredMode, ...] = ("json_schema", "json_object", "prompt")


class ModelCapabilities(BaseModel):
    model_config = ConfigDict(extra="ignore")

    gateway_name: str
    structured_mode: StructuredMode = "prompt"
    tool_mode: ToolMode = "json_actions"
    thinking_control: ThinkingControl = "none"
    thinks_by_default: bool = False
    supports_seed: bool = False
    supports_logprobs: bool = False
    supports_streaming: bool = False
    # False means output length is bounded only by the request timeout (budget pre-checks
    # under-estimate such calls; the ledger still records real usage).
    max_tokens_enforced: bool = False
    max_context: int | None = None
    max_context_override: int | None = None
    probed: bool = False

    @property
    def effective_max_context(self) -> int | None:
        return self.max_context_override or self.max_context


class CapabilityRegistry:
    def __init__(self, models: dict[str, ModelCapabilities] | None = None) -> None:
        self._models = dict(models or {})
        self._warned: set[str] = set()
        self._lock = threading.Lock()

    @classmethod
    def load(cls, path: Path = CAPABILITIES_PATH) -> CapabilityRegistry:
        if not path.is_file():
            log.warning("model capabilities file missing; using conservative modes")
            return cls()
        data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        models = {
            name: ModelCapabilities.model_validate(entry)
            for name, entry in (data.get("models") or {}).items()
        }
        return cls(models)

    def get(self, model: str) -> ModelCapabilities:
        caps = self._models.get(model)
        if caps is not None:
            return caps
        with self._lock:
            if model not in self._warned:
                self._warned.add(model)
                log.warning(
                    "no probed capabilities for model; using conservative modes",
                    extra={"model": model},
                )
        return ModelCapabilities(gateway_name=model)

    def set(self, model: str, caps: ModelCapabilities) -> None:
        self._models[model] = caps

    def models(self) -> dict[str, ModelCapabilities]:
        return dict(self._models)
