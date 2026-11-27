"""Deterministic agent parts: reply policy checks, identifier extraction, keyword priority facts,
data-reply composition, widget text, language detection and the template text renderer."""

from __future__ import annotations

from app.agent.compose import compose_data_reply
from app.agent.graph import detect_language
from app.agent.identifiers import extract_identifiers
from app.agent.keyword_triage import KeywordTriage, priority_facts
from app.assist.deflection import jaccard, same_topic
from app.assist.service import widget_text
from app.guardrails.policy_check import check_reply
from seeds.template_text import first_person


def test_policy_check_flags_promises() -> None:
    assert "promise" in check_reply("Your application will be approved soon.").violations
    assert "promise" in check_reply("We guarantee it.").violations
    assert "promise" in check_reply("It will be done by Friday.").violations
    assert "promise" in check_reply("Expect it within 5 business days.").violations
    assert check_reply("Our team is reviewing the application.").ok


def test_policy_check_flags_other_practitioners_data() -> None:
    text = "Application APP-2002 for NPI 1999999999 is pending."
    assert "other_practitioner_data" in check_reply(text).violations
    assert check_reply(text, allowed_identifiers={"APP-2002", "1999999999"}).ok


def test_policy_check_flags_echoed_pii_and_verbatim_internal() -> None:
    assert "echoed_pii" in check_reply("Your SSN 123-45-6789 is on file.").violations
    internal = "never quote this internal glossary to customers because it is only for agents"
    reply = "Note: never quote this internal glossary to customers because it is only for agents."
    assert "verbatim_internal" in check_reply(reply, internal_texts=[internal]).violations
    assert check_reply("Short and different.", internal_texts=[internal]).ok


def test_identifiers() -> None:
    ids = extract_identifiers("About Dr. Omar Smith, NPI 1234567893, application app-123456.")
    assert ids == {
        "npi": "1234567893",
        "application_id": "APP-123456",
        "practitioner_name": "Omar Smith",
    }
    assert extract_identifiers("phone 503-555-0100")["npi"] is None


def test_keyword_priority_facts() -> None:
    facts = priority_facts("The whole thing is down. Other health plans see it too.")
    assert facts["outage_language"]
    assert facts["scope"] == "many_clients"
    assert priority_facts("How do I find my CAQH ID?")["issue_kind"] == "question"
    assert priority_facts("I start at the new practice tomorrow.")["deadline_within_48h"]


def test_keyword_triage_without_training_data_routes_to_people(tmp_path: object) -> None:
    result = KeywordTriage(train_path=__import__("pathlib").Path("missing.jsonl")).classify(
        "Help", "Something is broken"
    )
    assert result.source == "keyword_fallback"
    assert result.intent == "other"
    assert result.confidence["intent"] == 0.0


def test_data_reply_uses_only_tool_values() -> None:
    app = {
        "application_id": "APP-1",
        "status": "committee_review",
        "plans": [{"plan_name": "Plan A", "status": "effective", "effective_date": "2026-10-01"}],
    }
    text, cites = compose_data_reply(
        ["app_status"], {"applications": [app]}, app, {"status": "committee_review"}, None
    )
    assert "APP-1" in text
    assert "in committee review" in text
    assert "Plan A" in text
    assert "2026-10-01" in text
    assert {c.ref for c in cites} == {"application.status", "plan.status", "status_glossary"}
    assert compose_data_reply(["app_status"], None, None, None, None) == ("", [])


def test_missing_items_reply_hides_descriptions_unless_given() -> None:
    missing = {
        "items": [
            {
                "type": "malpractice_certificate",
                "description": None,
                "kb_url": "kb_authored/malpractice_coi.md",
            }
        ]
    }
    text, _ = compose_data_reply(["missing_info"], None, None, None, missing)
    assert "malpractice certificate" in text
    assert "kb_authored/malpractice_coi.md" in text


def test_widget_text_strips_markers_and_source_list() -> None:
    raw = "Your application is in verification. [data:application.status]\n\nSources:\n[1] x"
    assert widget_text(raw) == "Your application is in verification."


def test_language_detection() -> None:
    assert detect_language("Hola, quiero saber el estado de mi solicitud por favor") == "es"
    assert detect_language("Where is my application?") == "en"


def test_topic_matching() -> None:
    assert jaccard("invitation link expired", "the invitation link expired again") > 0.5
    assert same_topic("a b", [1.0, 0.0], "c d", [0.99, 0.01])
    assert not same_topic("a b", [1.0, 0.0], "c d", [0.0, 1.0])


def test_first_person() -> None:
    assert first_person("They sent their form and want to know what happens to them.") == (
        "I sent my form and want to know what happens to me."
    )
