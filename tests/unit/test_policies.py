"""SPEC §13 mode policy: one row per rule (table-driven), plus precedence and downgrades."""

from __future__ import annotations

from typing import Any

import pytest

from app.agent.policies import ModeInputs, decide_mode, intent_mode

# A baseline that auto-replies: verified app_status with a checked, confident answer.
BASE: dict[str, Any] = {
    "intent": "app_status",
    "verification": "verified",
    "has_checked_answer": True,
    "reply_confidence": 0.95,
    "intent_confidence": 0.95,
    "product_area_confidence": 0.95,
}

CASES: list[tuple[str, dict[str, Any], str, str, list[str]]] = [
    # id, overrides, mode, reason, labels
    ("baseline_auto", {}, "auto", "auto_intent", []),
    # --- escalate rules
    ("complaint", {"intent": "complaint"}, "escalate", "escalate_intent", []),
    ("legal_privacy", {"intent": "legal_privacy"}, "escalate", "escalate_intent", []),
    ("p0_suggested", {"p0_suggested": True}, "escalate", "p0_suggested", ["p0-suggested"]),
    ("injection", {"injection_suspected": True}, "escalate", "injection", []),
    ("patient_information", {"phi": True}, "escalate", "patient_information", []),
    (
        "very_negative_enterprise",
        {"sentiment": "very_negative", "customer_tier": "enterprise"},
        "escalate",
        "very_negative_enterprise",
        [],
    ),
    (
        "guardrail_after_retries",
        {"guardrail_failed_after_retries": True},
        "escalate",
        "guardrail_failure",
        [],
    ),
    ("tool_budget", {"tool_budget_exceeded": True}, "escalate", "tool_budget_exceeded", []),
    ("time_budget", {"time_budget_exceeded": True}, "escalate", "time_budget_exceeded", []),
    ("daily_budget", {"daily_budget_exceeded": True}, "escalate", "daily_budget_exceeded", []),
    (
        "secondary_escalate",
        {"secondary_intents": ("complaint",)},
        "escalate",
        "escalate_secondary_intent",
        [],
    ),
    # --- draft rules
    ("payer_participation", {"intent": "payer_participation"}, "draft", "draft_intent", []),
    ("recredentialing", {"intent": "recredentialing"}, "draft", "draft_intent", []),
    ("demographic_update", {"intent": "demographic_update"}, "draft", "draft_intent", []),
    ("roster_error", {"intent": "roster_error"}, "draft", "draft_intent", []),
    ("api_integration", {"intent": "api_integration"}, "draft", "draft_intent", []),
    ("other", {"intent": "other"}, "draft", "draft_intent", []),
    ("unverified", {"verification": "unverified"}, "draft", "verification_unverified", []),
    ("ambiguous", {"verification": "ambiguous"}, "draft", "verification_ambiguous", []),
    ("non_english", {"language": "es"}, "draft", "non_english", []),
    ("low_reply_confidence", {"reply_confidence": 0.5}, "draft", "low_reply_confidence", []),
    (
        "secondary_draft",
        {"secondary_intents": ("roster_error",)},
        "draft",
        "secondary_intent_draft",
        [],
    ),
    ("already_auto_replied", {"prior_auto_replies": 1}, "draft", "already_auto_replied", []),
    ("followup", {"is_followup": True}, "draft", "followup", []),
    (
        "low_intent_confidence",
        {"intent_confidence": 0.5},
        "draft",
        "low_triage_confidence",
        ["needs-human-triage"],
    ),
    (
        "low_area_confidence",
        {"product_area_confidence": 0.59},
        "draft",
        "low_triage_confidence",
        ["needs-human-triage"],
    ),
    (
        "keyword_fallback",
        {"triage_fallback": True},
        "draft",
        "triage_fallback",
        ["needs-human-triage"],
    ),
    ("kill_switch", {"auto_reply_enabled": False}, "draft", "auto_reply_disabled", []),
    ("no_checked_answer", {"has_checked_answer": False}, "draft", "no_checked_answer", []),
    ("data_mismatch", {"data_claims_match": False}, "draft", "data_mismatch", []),
    ("verify_missing", {"verification": None}, "draft", "verification_missing", []),
    # --- auto for KB intents without verification
    (
        "portal_access_auto",
        {"intent": "portal_access", "verification": None},
        "auto",
        "auto_intent",
        [],
    ),
    ("caqh_auto", {"intent": "caqh", "verification": None}, "auto", "auto_intent", []),
]


@pytest.mark.parametrize(
    ("overrides", "mode", "reason", "labels"),
    [pytest.param(o, m, r, lab, id=i) for i, o, m, r, lab in CASES],
)
def test_rule_table(overrides: dict[str, Any], mode: str, reason: str, labels: list[str]) -> None:
    decision = decide_mode(ModeInputs(**(BASE | overrides)))
    assert decision.mode == mode
    assert reason in decision.reasons
    for label in labels:
        assert label in decision.labels


def test_escalate_beats_draft_and_alerts() -> None:
    decision = decide_mode(ModeInputs(**(BASE | {"intent": "complaint", "language": "es"})))
    assert decision.mode == "escalate"
    assert decision.slack_alert
    assert {"escalate_intent", "non_english"} <= set(decision.reasons)


def test_low_triage_confidence_sends_no_alert() -> None:
    decision = decide_mode(ModeInputs(**(BASE | {"intent_confidence": 0.3})))
    assert decision.mode == "draft"
    assert not decision.slack_alert


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [({}, "draft"), ({"intent": "other"}, "escalate"), ({"intent": "complaint"}, "escalate")],
)
def test_guardrail_violation_downgrades_one_step(overrides: dict[str, Any], expected: str) -> None:
    decision = decide_mode(
        ModeInputs(**(BASE | overrides | {"guardrail_violations": ("promise",)}))
    )
    assert decision.mode == expected
    assert "downgrade:promise" in decision.reasons


def test_intent_default_modes() -> None:
    assert intent_mode("app_status") == "auto"
    assert intent_mode("roster_error") == "draft"
    assert intent_mode("legal_privacy") == "escalate"
