"""Smoke test: `uv run python -m app.integrations.llm.smoke`.

One `LLMClient.structured` call per configured gateway model with a small Pydantic schema and a
synthetic message; prints the validated object, the mode used, tokens and latency.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.core.logging import configure_logging
from app.core.prompts import load_prompt
from app.core.scrub import build_scrubber_from_settings, configure_scrubber
from app.core.settings import get_settings
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.errors import LLMError
from app.integrations.llm.factory import build_llm_stack
from app.integrations.llm.roles import RoleMap

SMOKE_TOKEN_CAP = 20_000

# Synthetic message: the NPI is a made-up, checksum-valid test number.
SAMPLE_MESSAGE = (
    "Hello, this is Dr. Maria Lopez, NPI 1234567893. Could you tell me where my credentialing "
    "application stands? My hospital start date is next Monday, so this is urgent. Thanks!"
)


class SmokeExtract(BaseModel):
    practitioner_name: str | None = Field(description="Name of the practitioner, if stated")
    npi: str | None = Field(description="10-digit NPI, if stated")
    request_type: Literal["status_check", "missing_document", "other"]
    urgent: bool = Field(description="True if the sender says it is urgent or time-critical")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One structured call per gateway model")
    parser.parse_args(argv)
    settings = get_settings()
    scrubber = build_scrubber_from_settings(settings)
    configure_scrubber(scrubber)
    configure_logging("WARNING", scrubber)
    if not settings.bifrost_base_url:
        print("BIFROST_BASE_URL is not set in .env", file=sys.stderr)
        return 2

    stack = build_llm_stack(settings)
    scope = BudgetScope.batch(
        f"smoke-{datetime.now(UTC):%Y%m%dT%H%M%S}",
        min(SMOKE_TOKEN_CAP, settings.batch_token_budget),
    )
    prompt = load_prompt("smoke.extract")
    failures = 0
    for ref in RoleMap(settings).all_models():
        try:
            result = stack.client.structured(
                "smoke", prompt, SAMPLE_MESSAGE, SmokeExtract, scope, model=ref, max_tokens=300
            )
        except LLMError as err:
            failures += 1
            print(scrubber.scrub(f"{ref.model}: FAILED ({type(err).__name__}: {err})"))
            continue
        meta = result.meta
        print(
            scrubber.scrub(
                f"{ref.model}: mode={result.mode} tokens={meta.tokens_in}+{meta.tokens_out} "
                f"latency={meta.latency_ms}ms retries={meta.retries} repairs={meta.repairs}\n"
                f"  {json.dumps(result.value.model_dump())}"
            )
        )
    print(f"budget {scope.key}; {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
