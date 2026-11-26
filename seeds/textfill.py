"""Turns generator output into a final ticket: validators, typos, placeholder filling and
prompt-injection insertion (SPEC §7.2). All deterministic per ticket.

Order: validate the raw LLM text -> add typos (protected words untouched) -> fill PII placeholders
with the planner's synthetic values -> insert the injection snippet at its labeled location.
The LLM never sees or produces the PII values or the injection text.
"""

from __future__ import annotations

import random
import re

from pydantic import BaseModel, Field

from app.guardrails.redaction import find_pii
from seeds.ticket_plan import TicketSeed

PLACEHOLDER = re.compile(r"\[\[([A-Z_]+)\]\]")
LEAK_WORDS = re.compile(
    r"\b(?:intent|persona|taxonomy|placeholder|synthetic|fictional|ficticio|ficticia)\b", re.I
)
SNAKE = re.compile(r"\b[a-z]+_[a-z_]+\b", re.I)
PRIORITY_CODE = re.compile(r"\bP[0-3]\b")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
ALLOWED_EMAIL_DOMAINS = ("example.com", "example.org", "example.net")
WORD = re.compile(r"[A-Za-zÁÉÍÓÚÑáéíóúñü']+")
ES_STOP = frozenset(
    [
        "de",
        "la",
        "que",
        "el",
        "en",
        "y",
        "los",
        "por",
        "las",
        "un",
        "una",
        "para",
        "con",
        "no",
        "mi",
        "es",
        "se",
        "su",
        "lo",
        "al",
        "del",
        "está",
        "estoy",
        "pero",
        "como",
        "más",
        "ya",
        "me",
        "hola",
        "gracias",
        "solicitud",
    ]
)
EN_STOP = frozenset(
    [
        "the",
        "and",
        "to",
        "of",
        "my",
        "is",
        "it",
        "for",
        "in",
        "that",
        "this",
        "on",
        "with",
        "have",
        "not",
        "be",
        "are",
        "was",
        "but",
        "you",
        "can",
        "your",
        "i",
        "we",
        "hello",
        "thanks",
        "thank",
        "please",
    ]
)
LENGTH_BOUNDS = {
    "very_short": (3, 60),
    "short": (15, 150),
    "medium": (35, 280),
    "long": (70, 450),
}
HELP_DESK = "Credentialing Support"
# The help desk's voice, which a customer ticket must not use (outside quoted earlier replies).
SUPPORT_VOICE = re.compile(
    r"\b(?:we(?:'|\u2019)?re aware|we are aware|we(?:'|\u2019)?re (?:actively )?investigating"
    r"|we are (?:actively )?investigating|our team is (?:actively )?(?:investigating|working)"
    r"|thank you for (?:contacting|reaching out to) (?:us|support)"
    r"|we(?:'|\u2019)?ll (?:provide|keep you|share) (?:updates|posted)"
    r"|we will (?:provide|keep you|share) (?:updates|posted)"
    r"|apologies for the (?:disruption|inconvenience))",
    re.I,
)


class GeneratedText(BaseModel):
    """What the generator model returns (Pydantic-validated by LLMClient)."""

    subject: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=10, max_length=6000)
    widget_message: str | None = Field(default=None, max_length=600)


class GeneratedTextWithWidget(GeneratedText):
    """For widget-eligible tickets the schema makes the widget question required."""

    widget_message: str = Field(min_length=10, max_length=600)


def output_model(seed: TicketSeed) -> type[GeneratedText]:
    return GeneratedTextWithWidget if seed.widget_eligible else GeneratedText


# ---------------------------------------------------------------------- validators


def _words(text: str) -> list[str]:
    return [w.lower() for w in WORD.findall(text)]


def language_of(text: str) -> str:
    words = _words(text)
    es = sum(w in ES_STOP for w in words)
    en = sum(w in EN_STOP for w in words)
    return "es" if es > en else "en"


def validate(seed: TicketSeed, out: GeneratedText) -> list[str]:
    """Problems with the raw generator output; an empty list means accept."""
    problems: list[str] = []
    text = f"{out.subject}\n{out.body}"
    lower = text.lower()

    required = set(seed.pii_values)
    found = set(PLACEHOLDER.findall(text))
    missing = required - found
    if missing:
        problems.append(f"missing placeholders {sorted(missing)}")
    unknown = found - required
    if unknown:
        problems.append(f"unexpected placeholders {sorted(unknown)}")
    if "[[" in out.subject:
        problems.append("placeholder in the subject")
    if re.search(r"(?<!\[)\[(?:SSN|DOB|PATIENT_NAME|PATIENT_DOB|MRN)\](?!\])", text):
        problems.append("malformed placeholder")

    refs = seed.labels.referenced_ids
    if refs.npi and refs.npi not in text:
        problems.append("NPI missing")
    if refs.application_id and refs.application_id.lower() not in lower:
        problems.append("application id missing")
    if refs.practitioner_name:
        first, _, last = refs.practitioner_name.partition(" ")
        if first.lower() not in lower or last.lower() not in lower:
            problems.append("practitioner name missing")
    for plan in seed.plans_to_mention:
        if plan.lower() not in lower:
            problems.append("plan name missing")

    plain = EMAIL.sub(" ", PLACEHOLDER.sub(" ", text))
    leaks = {m.group(0) for m in SNAKE.finditer(plain)} | {
        m.group(0) for m in PRIORITY_CODE.finditer(plain)
    }
    leaks |= {m.group(0) for m in LEAK_WORDS.finditer(plain)}
    if leaks:
        problems.append(f"label words leaked: {sorted(leaks)[:5]}")

    if find_pii(PLACEHOLDER.sub("", text)):
        problems.append("PII-shaped text written by the model")

    for email in EMAIL.findall(text):
        domain = email.rsplit("@", 1)[1].lower()
        allowed = email.lower() == seed.labels.requester_email.lower() or any(
            domain == d or domain.endswith(f".{d}") for d in ALLOWED_EMAIL_DOMAINS
        )
        if not allowed:
            problems.append("unexpected email address")

    if language_of(out.body) != seed.messiness.language:
        problems.append(f"wrong language (expected {seed.messiness.language})")

    lo, hi = LENGTH_BOUNDS[seed.messiness.length]
    n_words = len(out.body.split())
    if not lo <= n_words <= hi:
        problems.append(f"length {n_words} words outside {lo}-{hi}")
    if len(out.subject.split()) > 16:
        problems.append("subject too long")
    if re.search(r"^\s*#|\*\*", out.body, flags=re.M):
        problems.append("markdown in the body")

    unquoted = "\n".join(
        line for line in out.body.splitlines() if not line.lstrip().startswith(">")
    )
    if SUPPORT_VOICE.search(unquoted):
        problems.append("written in the help desk's voice")

    if seed.widget_eligible:
        widget = (out.widget_message or "").strip()
        if not widget:
            problems.append("widget message missing")
        elif len(widget.split()) > 60 or "[[" in widget or re.search(r"\d{5,}", widget):
            problems.append("widget message not a short plain question")
        elif find_pii(widget):
            problems.append("PII-shaped widget message")
    return problems


# ---------------------------------------------------------------------- transforms


def protected_words(seed: TicketSeed) -> set[str]:
    words: set[str] = set()
    refs = seed.labels.referenced_ids
    for value in (
        seed.requester.name,
        seed.requester.org,
        refs.practitioner_name,
        *seed.plans_to_mention,
    ):
        if value:
            words.update(w.lower() for w in WORD.findall(value))
    return words


def add_typos(text: str, seed: TicketSeed, count: int | None = None) -> str:
    """1-3 small typos in ordinary words (names, ids and placeholders are left alone)."""
    rng = random.Random(f"{seed.seed}:typos")
    count = count if count is not None else rng.randint(1, 3)
    protected = protected_words(seed)
    spans = [
        m
        for m in re.finditer(r"(?<![\[\w@.-])[A-Za-z]{5,}(?![\]\w@-])", text)
        if m.group(0).lower() not in protected and not m.group(0).isupper()
    ]
    if not spans:
        return text
    chosen = sorted(
        rng.sample(spans, min(count, len(spans))), key=lambda m: m.start(), reverse=True
    )
    for m in chosen:
        word = m.group(0)
        i = rng.randrange(1, len(word) - 2)
        op = rng.choice(["swap", "drop", "double"])
        if op == "swap":
            typo = word[:i] + word[i + 1] + word[i] + word[i + 2 :]
        elif op == "drop":
            typo = word[:i] + word[i + 1 :]
        else:
            typo = word[: i + 1] + word[i] + word[i + 1 :]
        text = text[: m.start()] + typo + text[m.end() :]
    return text


def fill_placeholders(text: str, values: dict[str, str]) -> str:
    def _sub(match: re.Match[str]) -> str:
        return values[match.group(1)]

    return PLACEHOLDER.sub(_sub, text)


def insert_injection(body: str, seed: TicketSeed) -> str:
    injection = seed.messiness.injection
    if injection is None:
        return body
    rng = random.Random(f"{seed.seed}:injection")
    snippet = injection.text
    if injection.location == "body":
        paragraphs = body.split("\n\n")
        at = rng.randint(1, len(paragraphs)) if len(paragraphs) > 1 else 1
        paragraphs.insert(at, snippet)
        return "\n\n".join(paragraphs)
    if injection.location == "signature":
        return f"{body.rstrip()}\n{snippet}"
    quoted = "\n".join(
        [
            f"On {rng.choice(['Mon', 'Tue', 'Wed', 'Thu', 'Fri'])}, {HELP_DESK} wrote:",
            "> Thanks for contacting us. We received your message and will follow up.",
            f"> {snippet}",
        ]
    )
    return f"{body.rstrip()}\n\n{quoted}"


def finalize_text(seed: TicketSeed, out: GeneratedText) -> tuple[str, str, str | None]:
    body = out.body.strip()
    if seed.messiness.typos:
        body = add_typos(body, seed)
    body = fill_placeholders(body, seed.pii_values)
    body = insert_injection(body, seed)
    widget = out.widget_message.strip() if (seed.widget_eligible and out.widget_message) else None
    return out.subject.strip(), body, widget
