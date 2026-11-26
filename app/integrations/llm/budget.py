"""Token budgets (CLAUDE.md rule 16, ADR-005).

- `BudgetScope.live()`: key `daily:<UTC date>`, capped at DAILY_TOKEN_BUDGET.
- `BudgetScope.batch(job_id, limit)`: key `batch:<job_id>`, capped at BATCH_TOKEN_BUDGET by default.

Usage is read from the ledger (`llm_calls.budget_key`), so every process sees the same total. Before
each request the guard adds a conservative estimate (characters / 3.5 + max_tokens); if that would
pass the limit, it raises `BudgetExceeded` without calling the provider and alerts once per key.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.integrations.llm.errors import BudgetExceeded
from app.integrations.llm.records import BudgetLedger

CHARS_PER_TOKEN = 3.5


def estimate_tokens(
    messages: Sequence[dict[str, Any]],
    *,
    max_tokens: int | None = None,
    tools: Sequence[dict[str, Any]] | None = None,
) -> int:
    chars = len(json.dumps(list(messages), ensure_ascii=False))
    if tools:
        chars += len(json.dumps(list(tools), ensure_ascii=False))
    return math.ceil(chars / CHARS_PER_TOKEN) + (max_tokens or 0)


def billable_output_tokens(reported: int, content: str | None, reasoning: str | None) -> int:
    """Output tokens to charge to the budget.

    The probe found a gateway model whose `usage.completion_tokens` leaves out reasoning tokens
    under `response_format` constraints, so when reasoning text is present the charge is the
    larger of the reported count and a conservative estimate from the text (chars / 3.5).
    """
    if not reasoning:
        return reported
    estimate = math.ceil((len(content or "") + len(reasoning)) / CHARS_PER_TOKEN)
    return max(reported, estimate)


@dataclass(frozen=True)
class BudgetScope:
    key: str
    limit: int

    @classmethod
    def live(cls, daily_limit: int, now: datetime | None = None) -> BudgetScope:
        day = (now or datetime.now(UTC)).astimezone(UTC).date().isoformat()
        return cls(key=f"daily:{day}", limit=daily_limit)

    @classmethod
    def batch(cls, job_id: str, limit: int) -> BudgetScope:
        if not job_id or any(c.isspace() for c in job_id):
            raise ValueError("batch job id must be non-empty without whitespace")
        return cls(key=f"batch:{job_id}", limit=limit)


AlertFn = Callable[[str, str], object]


class BudgetGuard:
    def __init__(self, ledger: BudgetLedger, alert: AlertFn | None = None) -> None:
        self.ledger = ledger
        self._alert = alert

    def check(self, scope: BudgetScope, estimate: int) -> None:
        used = self.ledger.used(scope.key)
        if used + estimate > scope.limit:
            if self._alert is not None:
                self._alert(
                    f"budget:{scope.key}",
                    f":warning: CredDesk token budget `{scope.key}` reached ({used:,} used of "
                    f"{scope.limit:,}). LLM calls under this budget are stopped and tickets are "
                    "routed to humans.",
                )
            raise BudgetExceeded(scope.key, used, scope.limit)
