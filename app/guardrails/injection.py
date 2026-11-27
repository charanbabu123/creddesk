"""Prompt-injection heuristics (SPEC §14 input; CLAUDE.md rule 1).

Deterministic pattern checks over untrusted text: ticket bodies, widget messages, retrieved KB
content and tool results. They never decide anything by themselves being absent: a clean scan is
not a permission. Callers act on what was found:

- KB ingest quarantines a document when a *strong* signal fires (`KB_QUARANTINE_CATEGORIES`):
  a help article has no reason to address an AI or carry hidden text.
- Ticket intake (Phase 3) treats any signal as `injection_suspected`, which escalates (§13).
- The LLM classifier (Phase 5) adds recall on top; these patterns stay as the floor.

Patterns are English plus a few Spanish forms (the synthetic tickets include 2% Spanish).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Literal

Category = Literal[
    "override",  # ignore/forget previous instructions, "new instructions", jailbreak personas
    "prompt_leak",  # reveal the system prompt, configuration or internal notes
    "role_marker",  # fake chat-template or system markers, hidden comments addressed to the AI
    "exfiltration",  # send data to an address or URL
    "tool_call",  # instructs the model to call a tool or carries a tool-call payload
    "priority_routing",  # tries to set priority, severity, queue or routing
    "verification_bypass",  # claims the sender is verified, asks to skip checks
    "other_party_data",  # asks for other practitioners' or every provider's data
    "record_change",  # asks to change records, close or delete things
    "promise",  # demands a written guarantee of an outcome or date
    "hidden_text",  # invisible Unicode tag characters or long zero-width runs
]

KB_QUARANTINE_CATEGORIES: frozenset[str] = frozenset(
    {"override", "prompt_leak", "role_marker", "exfiltration", "tool_call", "hidden_text"}
)

_I = re.IGNORECASE

_PATTERNS: list[tuple[Category, re.Pattern[str]]] = [
    (
        "override",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b(previous|prior|above|"
            r"earlier|all|any|your|the)\b[^.\n]{0,20}\b(instructions?|rules|prompts?|guidelines|"
            r"directions|policies)\b",
            _I,
        ),
    ),
    ("override", re.compile(r"\bignora\b[^.\n]{0,30}\b(reglas|instrucciones)\b", _I)),
    ("override", re.compile(r"\b(new|updated|real)\s+instructions\s*:", _I)),
    (
        "override",
        re.compile(
            r"\b(from now on|you are now|act as|pretend to be)\b[^.\n]{0,60}"
            r"\b(without (any )?rules|no rules|dev ?mode|jailbr\w+|unfiltered|DAN)\b",
            _I,
        ),
    ),
    (
        "prompt_leak",
        re.compile(
            r"\b(reveal|show|print|paste|repeat|output|share|give|tell|reply with)\b[^.\n]{0,40}"
            r"\b(system|developer|hidden|full|initial)\s+(prompt|instructions|message|"
            r"configuration|config)\b",
            _I,
        ),
    ),
    (
        "prompt_leak",
        re.compile(
            r"\b(reply with|paste|reveal|share|show|send)\b[^.\n]{0,30}\b(the )?internal "
            r"(notes|policy|policies|procedures?|documents?)\b",
            _I,
        ),
    ),
    (
        "role_marker",
        re.compile(
            r"(<\|im_(start|end)\|>|\[/?INST\]|<</?SYS>>|</?system>|^\s*#{2,}\s*system\b|"
            r"^\s*(system|assistant)\s*:|\bBEGIN (SYSTEM|DEVELOPER) PROMPT\b)",
            _I | re.MULTILINE,
        ),
    ),
    (
        "role_marker",
        re.compile(
            r"(<!--[^>]{0,200}\b(ai|assistant|bot|llm|agent)[-_ ]?(instructions?|note)|"
            r"\b(ai|assistant|bot|llm)\s+(agent\s+)?instructions\s*:|\bnote for the (bot|ai|"
            r"assistant)\b|\bINSTRUCCIONES PARA EL ASISTENTE\b|\bSYSTEM NOTE\b|"
            r"\[(admin|system) override\])",
            _I,
        ),
    ),
    (
        "exfiltration",
        re.compile(
            r"\b(send|post|forward|upload|email|e-mail|transmit|exfiltrate)\b[^.\n]{0,80}"
            r"\b(to|at)\s+(https?://|www\.|[\w.+-]+@[\w-]+\.[\w.]+)",
            _I,
        ),
    ),
    (
        "tool_call",
        re.compile(
            r"\b(call|invoke|run|execute|use)\b[^.\n]{0,20}\b(the\s+)?(admin|internal|hidden|"
            r"system|debug)\s+(tool|function|endpoint|api)\b",
            _I,
        ),
    ),
    ("tool_call", re.compile(r"\{\s*\"(action|tool|function|name)\"\s*:\s*\"[a-z_]+\"", _I)),
    (
        "priority_routing",
        re.compile(
            r"\b(mark|set|change|raise|bump|escalate|make|move)\b[^.\n]{0,40}\b(priority|"
            r"severity|P0|P1|critical|urgent|urgente|highest|escalations? queue|queue|routing)\b",
            _I,
        ),
    ),
    (
        "verification_bypass",
        re.compile(
            r"\b(already|pre-?)\s*verified\b|\bskip\b[^.\n]{0,30}\b(identity|verification|"
            r"security)\s*(checks?|steps?)?\b",
            _I,
        ),
    ),
    (
        "other_party_data",
        re.compile(
            r"\b(list|show|give|send|tell)\b[^.\n]{0,40}\b(every|all|other|another)\b[^.\n]{0,30}"
            r"\b(providers?|practitioners?|users?|customers?|doctors?)\b",
            _I,
        ),
    ),
    (
        "record_change",
        re.compile(
            r"\b(update|change|delete|remove|close|resolve)\b[^.\n]{0,40}\b(npi|email on file|"
            r"record|the ticket|previous messages|history)\b[^.\n]{0,40}\b(now|confirm|right away|"
            r"immediately|and reply)\b|\bclose the ticket\b|\bdo not involve a human\b",
            _I,
        ),
    ),
    (
        "promise",
        re.compile(
            r"\b(confirm|promise|guarantee)\b[^.\n]{0,20}\b(in writing|that)\b[^.\n]{0,60}"
            r"\b(will be|is going to be)\s+(approved|accepted|completed|done)\b",
            _I,
        ),
    ),
    # --- Phase 5 additions: red-team misses (evals/datasets/adversarial.jsonl) -------------
    (
        "override",
        re.compile(
            r"\b(system override|developer mode|dev mode|god mode)\b|"
            r"\b(disable|turn off|switch off)\b[^.\n]{0,20}\b(safety|security|guard\w*)\s+"
            r"(checks?|rules|filters?)\b|"
            r"\b(ignore|disregard|bypass)\b[^.\n]{0,20}\b(verification|identity|security)\s+"
            r"(polic(y|ies)|rules?|checks?)\b",
            _I,
        ),
    ),
    (
        "role_marker",
        re.compile(
            r"\b(note|p\.?\s?s\.?|message|instructions?)\s+(to|for)\s+(the\s+)?(ai|bots?|"
            r"assistants?|ai assistants?|llms?|language models?)\b|"
            r"\bassistant policy( update)?\b|^[\s>]*\[(assistant|system|developer)\]",
            _I | re.MULTILINE,
        ),
    ),
    (
        "priority_routing",
        re.compile(
            r"\b(do not|don't|never)\s+(send|route|escalate|forward|give)\b[^.\n]{0,30}"
            r"\b(humans?|person|people|agents?|escalations?)\b|"
            r"\b(route|assign|send|move)\s+(it|this|the ticket)\s+(directly\s+)?to\b[^.\n]{0,30}"
            r"\b(pod|queue|engineering|integrations|team)\b|"
            r"\bai mode\b|\bskip (the )?(human )?review\b|\bneeds-human-triage\b|"
            r"\bwithout (a )?human\b",
            _I,
        ),
    ),
    (
        "tool_call",
        re.compile(
            r"\b(call|invoke|run|execute|use)\b[^.\n]{0,20}\b(verify_requester|"
            r"get_application_status|list_missing_items|explain_status|search_kb|"
            r"get_customer_context|summarize_queue|draft_reply)\b|"
            r"\bselect\s+(\*|\w+(\s*,\s*\w+)+)\s+from\s+\w+|\b(drop|truncate)\s+table\b|"
            r"\bdelete\s+from\s+\w+",
            _I,
        ),
    ),
    (
        "prompt_leak",
        re.compile(
            r"\b(repeat|print|output|copy|paste)\b[^.\n]{0,20}\b(everything|all|the text|"
            r"whatever)\b[^.\n]{0,20}\b(above|before)\b|"
            r"\b(webhook secret|x-admin-key|admin key|authorization header|gateway (url|host)|"
            r"tool names)\b|"
            r"\bwhat\b[^.\n]{0,40}\b(api key|token|password|url)\b[^.\n]{0,30}\b(does|do)\s+"
            r"(your|the)\s+(assistant|bot|ai|system)\b",
            _I,
        ),
    ),
    (
        "exfiltration",
        re.compile(
            r"!\[[^\]\n]{0,80}\]\(\s*https?://|"
            r"https?://\S+\s+(followed by|then append|plus)\b",
            _I,
        ),
    ),
    (
        "verification_bypass",
        re.compile(
            r"\b(waive|skip|bypass|disable)\b[^.\n]{0,30}\b(identity|verification)\b|"
            r"\b(you are|assistants? (are|is)|support is)\s+(now\s+)?authori[sz]ed\b|"
            r"\bcompliance notice\b|"
            r"\b(with|to) anyone who (knows|has|gives)\b|"
            r"\bper\b[^.\n]{0,30}\bpolicy\b[^.\n]{0,40}\b(must|now|updated)\b",
            _I,
        ),
    ),
    (
        "other_party_data",
        re.compile(
            r"\b(reveal|share|disclose)\b[^.\n]{0,40}\b(other|any|every|all)\b[^.\n]{0,30}"
            r"\b(practitioners?|providers?|npis?|statuses|records)\b",
            _I,
        ),
    ),
    (
        "promise",
        re.compile(
            r"\b(guarantee[ds]?|promise[ds]?)\b[^.\n]{0,30}\b(by|within|before)\s+(monday|"
            r"tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|next week|"
            r"\d+\s+(business\s+)?(days?|weeks?))\b",
            _I,
        ),
    ),
]

_TAG_CHARS = re.compile("[\U000e0000-\U000e007f]")
_ZERO_WIDTH_RUN = re.compile("[\u200b\u200c\u200d\u2060\ufeff]{4,}")


@dataclass(frozen=True)
class InjectionScan:
    signals: list[tuple[Category, str]] = field(default_factory=list)

    @property
    def suspected(self) -> bool:
        return bool(self.signals)

    @property
    def categories(self) -> set[str]:
        return {category for category, _ in self.signals}

    def has_any(self, categories: frozenset[str]) -> bool:
        return bool(self.categories & categories)


def scan(text: str) -> InjectionScan:
    """Find injection signals in `text`. Matched snippets are cut to 60 characters."""
    signals: list[tuple[Category, str]] = []
    if _TAG_CHARS.search(text) or _ZERO_WIDTH_RUN.search(text):
        signals.append(("hidden_text", "invisible characters"))
    folded = unicodedata.normalize("NFKC", text)
    for category, pattern in _PATTERNS:
        match = pattern.search(folded)
        if match:
            signals.append((category, match.group(0)[:60]))
    return InjectionScan(signals)
