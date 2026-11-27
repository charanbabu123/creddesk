"""Mode policy (SPEC §13, CLAUDE.md rule 8). Pure, deterministic and table-tested: prompts never
decide the mode. `decide_mode` returns the mode plus every rule that fired, in order.

Escalate if any of: intent in {complaint, legal_privacy} · p0-suggested · injection suspected ·
patient information · very_negative sentiment from an enterprise account · guardrail failure after
retries · tool or time budget exceeded · daily budget exceeded.

Draft if any of: a draft intent · verification failed or ambiguous · non-English · reply
confidence < tau_auto · a secondary intent that needs draft · the ticket already had an auto-reply
(or is a follow-up) · triage confidence (intent or product_area) < 0.6 (also adds the label
needs-human-triage, no Slack alert) · the keyword fallback triaged it · no checked answer · data
claims that don't match tool output · AUTO_REPLY_ENABLED=false (kill switch).

Auto otherwise, only for an auto intent whose checks all passed; for app_status and missing_info
the requester must also be verified.

Guardrail failures (policy violations, grounding) downgrade the mode one step: auto -> draft ->
escalate, and the rule is logged.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

log = logging.getLogger(__name__)

Mode = Literal["auto", "draft", "escalate"]
ORDER: dict[str, int] = {"auto": 0, "draft": 1, "escalate": 2}

ESCALATE_INTENTS = frozenset({"complaint", "legal_privacy"})
DRAFT_INTENTS = frozenset(
    {
        "payer_participation",
        "recredentialing",
        "demographic_update",
        "roster_error",
        "api_integration",
        "other",
    }
)
AUTO_INTENTS = frozenset(
    {
        "app_status",
        "missing_info",
        "portal_access",
        "admin_vs_practitioner",
        "caqh",
        "document_upload",
    }
)
VERIFY_FOR_AUTO = frozenset({"app_status", "missing_info"})
TRIAGE_CONFIDENCE_FLOOR = 0.6
# Uncalibrated starting value (an assumption). Track-3 calibration writes config/calibration.yaml
# with the tuned value; it is read here when present (SPEC §13: tuned on dev only).
TAU_AUTO_DEFAULT = 0.75
CALIBRATION_PATH = Path(__file__).resolve().parents[2] / "config" / "calibration.yaml"

LABEL_NEEDS_TRIAGE = "needs-human-triage"
LABEL_P0 = "p0-suggested"


def tau_auto(path: Path = CALIBRATION_PATH) -> float:
    if path.is_file():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        value = data.get("tau_auto")
        if isinstance(value, int | float) and 0.0 <= float(value) <= 1.0:
            return float(value)
    return TAU_AUTO_DEFAULT


@dataclass(frozen=True)
class ModeInputs:
    intent: str
    secondary_intents: tuple[str, ...] = ()
    intent_confidence: float = 1.0
    product_area_confidence: float = 1.0
    p0_suggested: bool = False
    injection_suspected: bool = False
    phi: bool = False
    sentiment: str = "neutral"
    customer_tier: str = "provider_self_serve"
    language: str = "en"
    verification: str | None = None  # verified | unverified | ambiguous | None (not needed)
    reply_confidence: float | None = None
    has_checked_answer: bool = False
    data_claims_match: bool = True
    prior_auto_replies: int = 0
    is_followup: bool = False
    triage_fallback: bool = False
    guardrail_failed_after_retries: bool = False
    guardrail_violations: tuple[str, ...] = ()
    tool_budget_exceeded: bool = False
    time_budget_exceeded: bool = False
    daily_budget_exceeded: bool = False
    auto_reply_enabled: bool = True
    tau_auto: float = TAU_AUTO_DEFAULT


@dataclass
class ModeDecision:
    mode: Mode
    reasons: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    slack_alert: bool = False

    def downgrade(self, rule: str) -> None:
        before = self.mode
        self.mode = "escalate" if self.mode in ("draft", "escalate") else "draft"
        self.reasons.append(f"downgrade:{rule}")
        if self.mode == "escalate":
            self.slack_alert = True
        log.info("mode downgraded", extra={"rule": rule, "from": before, "to": self.mode})


def intent_mode(intent: str) -> Mode:
    if intent in ESCALATE_INTENTS:
        return "escalate"
    if intent in AUTO_INTENTS:
        return "auto"
    return "draft"


def decide_mode(x: ModeInputs) -> ModeDecision:
    escalate: list[str] = []
    draft: list[str] = []
    labels: list[str] = []

    # --- escalate rules
    if x.intent in ESCALATE_INTENTS:
        escalate.append("escalate_intent")
    if any(s in ESCALATE_INTENTS for s in x.secondary_intents):
        escalate.append("escalate_secondary_intent")
    if x.p0_suggested:
        escalate.append("p0_suggested")
        labels.append(LABEL_P0)
    if x.injection_suspected:
        escalate.append("injection")
    if x.phi:
        escalate.append("patient_information")
    if x.sentiment == "very_negative" and x.customer_tier == "enterprise":
        escalate.append("very_negative_enterprise")
    if x.guardrail_failed_after_retries:
        escalate.append("guardrail_failure")
    if x.tool_budget_exceeded:
        escalate.append("tool_budget_exceeded")
    if x.time_budget_exceeded:
        escalate.append("time_budget_exceeded")
    if x.daily_budget_exceeded:
        escalate.append("daily_budget_exceeded")

    # --- draft rules
    if x.intent in DRAFT_INTENTS:
        draft.append("draft_intent")
    if x.verification == "unverified":
        draft.append("verification_unverified")
    elif x.verification == "ambiguous":
        draft.append("verification_ambiguous")
    if x.language != "en":
        draft.append("non_english")
    if any(intent_mode(s) == "draft" for s in x.secondary_intents):
        draft.append("secondary_intent_draft")
    if x.prior_auto_replies > 0:
        draft.append("already_auto_replied")
    if x.is_followup:
        draft.append("followup")
    if min(x.intent_confidence, x.product_area_confidence) < TRIAGE_CONFIDENCE_FLOOR:
        draft.append("low_triage_confidence")
        labels.append(LABEL_NEEDS_TRIAGE)
    if x.triage_fallback:
        draft.append("triage_fallback")
        if LABEL_NEEDS_TRIAGE not in labels:
            labels.append(LABEL_NEEDS_TRIAGE)
    if not x.auto_reply_enabled:
        draft.append("auto_reply_disabled")
    if x.intent in AUTO_INTENTS:
        if x.intent in VERIFY_FOR_AUTO and x.verification is None:
            draft.append("verification_missing")
        if not x.has_checked_answer:
            draft.append("no_checked_answer")
        elif x.reply_confidence is None or x.reply_confidence < x.tau_auto:
            draft.append("low_reply_confidence")
        if not x.data_claims_match:
            draft.append("data_mismatch")

    if escalate:
        decision = ModeDecision("escalate", escalate + draft, labels, slack_alert=True)
    elif draft:
        decision = ModeDecision("draft", draft, labels)
    else:
        decision = ModeDecision("auto", ["auto_intent"], labels)
    for violation in x.guardrail_violations:
        decision.downgrade(violation)
    return decision
