"""Compose (SPEC §12): turns checked tool output and retrieved evidence into reply text.

- Data intents: a deterministic template over tool output; every sentence cites
  `[data:<field>]`. No LLM, so no value can be invented.
- KB intents: the shared RagService (hybrid retrieval, gate, citations, grounding).
- Unverified or ambiguous requesters: fixed safe-reply macros, worded identically whether or not
  the practitioner exists (no existence leak).
- Escalations: an internal 3-line summary.
"""

from __future__ import annotations

from typing import Any

from app.agent.state import CitationOut

# Approved macros from kb_internal/reply_macros.md, used word for word (the safe reply reads the
# same whether or not the practitioner, application or account exists).
AUTO_FOOTER = 'This reply was written by CredDesk AI. Reply "agent" at any time to reach a person.'
SAFE_REPLY_UNVERIFIED = (
    "Thanks for reaching out. To protect providers' information, we can only discuss an "
    "application with the practitioner or with an office administrator linked to their account. "
    "Please write to us from the email address registered for the practitioner, or ask a linked "
    "administrator to contact us and include the practitioner's NPI or application ID."
)
SAFE_REPLY_AMBIGUOUS = (
    "Thanks for your message. More than one practitioner linked to your account matches that "
    "name. Please reply with the practitioner's NPI or application ID so we can look at the right "
    "application."
)
HANDOFF_TEXT = (
    "Thanks for your message. A member of our support team will review it and follow up with you."
)

DATA_INTENTS = frozenset({"app_status", "missing_info", "payer_participation", "recredentialing"})
_PLAIN = {
    "missing_information": "waiting for missing information",
    "in_verification": "in verification",
    "committee_review": "in committee review",
}


# Customer-facing wording per status. The internal glossary (kb_internal/status_glossary.md) is
# never quoted verbatim (policy_check flags it); this is the plain-language rephrasing, with no
# outcome or timeline promises.
CUSTOMER_STATUS_TEXT: dict[str, str] = {
    "draft": "The application has been started but not sent in yet; only the practitioner can "
    "submit it.",
    "missing_information": "The review is paused until the missing items are provided.",
    "submitted": "We have received the application and it is waiting to start verification.",
    "in_verification": "Our team is checking details such as licenses and education with the "
    "original sources.",
    "committee_review": "Verification is complete and the application is with the credentialing "
    "committee for a decision.",
    "approved": "The committee approved the application; participation with each health plan "
    "is tracked separately.",
    "effective": "Participation is active for the plans shown as effective.",
    "denied": "The application was not approved. You can reply to ask about the reason and the "
    "options available.",
    "withdrawn": "The application was withdrawn and is no longer being processed.",
}


def plain_status(status: str) -> str:
    return _PLAIN.get(status, status.replace("_", " "))


def _cite(field_name: str) -> str:
    return f"[data:{field_name}]"


def compose_data_reply(
    intents: list[str],
    status: dict[str, Any] | None,
    chosen_app: dict[str, Any] | None,
    explanation: dict[str, Any] | None,
    missing: dict[str, Any] | None,
) -> tuple[str, list[CitationOut]]:
    """A reply built only from tool output. Returns ("", []) when there is nothing to say."""
    sentences: list[str] = []
    cites: list[CitationOut] = []

    def add(text: str, field_name: str) -> None:
        sentences.append(f"{text} {_cite(field_name)}")
        if not any(c.ref == field_name for c in cites):
            cites.append(CitationOut(kind="data", ref=field_name))

    apps = (status or {}).get("applications") or []
    if status is not None and not apps:
        add("We don't see an application on file for you yet.", "applications")
    if chosen_app is not None:
        app_id = chosen_app["application_id"]
        add(
            f"Your application {app_id} is currently {plain_status(chosen_app['status'])}.",
            "application.status",
        )
        for plan in chosen_app.get("plans") or []:
            line = f"With {plan['plan_name']}, its status is {plain_status(plan['status'])}"
            if plan.get("effective_date") and plan["status"] == "effective":
                line += f", effective {plan['effective_date']}"
            add(line + ".", "plan.status")
    if explanation is not None and explanation.get("status") in CUSTOMER_STATUS_TEXT:
        add(CUSTOMER_STATUS_TEXT[explanation["status"]], "status_glossary")
    if missing is not None:
        items = missing.get("items") or []
        if not items:
            add("There are no open missing items on this application right now.", "missing_items")
        for item in items:
            label = item["type"].replace("_", " ")
            text = f"Still needed: {label}"
            if item.get("description"):
                text += f" ({item['description']})"
            if item.get("kb_url"):
                text += f". How to provide it: {item['kb_url']}"
            add(text + ".", "missing_items")
    if not sentences:
        return "", []
    return " ".join(sentences), cites


def escalation_summary(
    summary: str, reasons: list[str], priority: str | None, computed: str | None
) -> str:
    why = ", ".join(r for r in reasons if not r.startswith("auto")) or "policy"
    level = f"{priority} (rules computed {computed})" if priority else "not computed"
    return "\n".join(
        [
            f"Summary: {summary or 'see ticket'}",
            f"Why CredDesk escalated: {why}",
            f"Priority: {level}. No reply was sent to the customer.",
        ]
    )


def kb_draft_hints(hits: list[dict[str, Any]], limit: int = 3) -> str:
    """Article suggestions for a human-reviewed draft when no checked KB answer exists."""
    lines = [f"- {h.get('title')} ({h.get('url')})" for h in hits[:limit]]
    return ("Suggested articles:\n" + "\n".join(lines)) if lines else ""
