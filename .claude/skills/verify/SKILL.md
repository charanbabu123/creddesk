---
name: verify
description: Run CredDesk's quality gate (lint, format check, types, tests, and fast evals when agent code, prompts or the schema changed) and report the results. Use before every commit and at the end of each build phase.
---

Run these steps in order. If a step fails, still run the remaining independent steps, then report.

1. `uv run ruff check .`
2. `uv run ruff format --check .`
3. `uv run mypy` (app, seeds, discovery, evals; see pyproject.toml)
4. `uv run pytest -q`
5. Only if files under `app/agent/`, `app/guardrails/`, `app/kb/`, `app/cache/`, `app/assist/`,
   `config/schema.yaml`, `config/jsm_fields.yaml` or any prompt file changed since the last commit:
   `uv run python -m evals.run --suite fast`
6. Only if files under `dashboard/` changed: `npm --prefix dashboard run build`

Report a table: step | pass/fail | key detail.
For eval runs, list every gated metric against its threshold and any regression against `evals/baseline.json`.

Rules:
- Never edit thresholds, the baseline, or tests to make a check pass. Fix the cause, or stop and explain.
- Skip steps whose tooling doesn't exist yet (early phases) and say so.
