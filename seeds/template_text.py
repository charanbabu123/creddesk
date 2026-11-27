"""Deterministic template text for the synthetic tickets (no LLM).

The gateway's chat models were unavailable when the 800-ticket generation was due (PROGRESS.md),
so this renders every seed into a subject and body from its scenario, requester, referenced ids,
urgency facts, tone, PII placeholders, injection snippet, typos, signature and quoted thread. It is
formulaic compared with LLM-written text: every metric computed on it is labeled "template text".

    uv run python -m seeds.template_text            # writes data/tickets/template.jsonl
"""

from __future__ import annotations

import argparse
import json
import random
import re
from pathlib import Path
from typing import Any

from seeds.generate import scenario_by_id
from seeds.taxonomy import Taxonomy, load_taxonomy
from seeds.textfill import add_typos, fill_placeholders, insert_injection
from seeds.ticket_plan import TicketSeed

REPO = Path(__file__).resolve().parents[1]
SEEDS_PATH = REPO / "data" / "tickets" / "seeds.jsonl"
OUT_PATH = REPO / "data" / "tickets" / "template.jsonl"
HELP_DESK = "Credentialing Support"

# Situations that don't read well after a pronoun swap.
OVERRIDES: dict[str, str] = {
    "admin_vs_practitioner.practitioner_asks": (
        "My office manager can see my application but can't send it in for me. Why is that?"
    ),
    "other.something_broken": "something isnt working. please help",
    "other.vendor_pitch": (
        "We help support teams grow their reach with targeted marketing campaigns. Would your "
        "team have 15 minutes next week for a quick call about our services?"
    ),
}
_SWAPS: list[tuple[str, str]] = [
    (r"\bThey ask\b", "I'd like to know"),
    (r"\bthey ask\b", "I'd like to know"),
    (r"\bThey are\b", "I am"),
    (r"\bthey are\b", "I am"),
    (r"\bthey were\b", "I was"),
    (r"\bThey were\b", "I was"),
    (r"\bthey're\b", "I'm"),
    (r"\bthey have\b", "I have"),
    (r"\bThey have\b", "I have"),
    (r"\bthemselves\b", "myself"),
    (r"\bThey\b", "I"),
    (r"\bthey\b", "I"),
    (r"\bTheir\b", "My"),
    (r"\btheir\b", "my"),
    (r"\bthem\b", "me"),
    (r"\bI has\b", "I have"),
    (r"\bI doesn't\b", "I don't"),
]

SUBJECTS: dict[str, list[str]] = {
    "app_status": ["Application status?", "Where is my application", "Status question"],
    "missing_info": ["Missing information?", "What is missing from my application", "Info needed"],
    "portal_access": ["Can't get into the portal", "Sign-in problem", "Account access"],
    "admin_vs_practitioner": ["Office manager access", "Can't submit application", "Linking"],
    "caqh": ["CAQH question", "CAQH profile", "About CAQH"],
    "document_upload": ["Upload problem", "Document upload", "File won't upload"],
    "payer_participation": ["Plan participation", "In network?", "Health plan status"],
    "recredentialing": ["Recredentialing", "Recredentialing notice", "Recred question"],
    "demographic_update": ["Update my information", "Address change", "Need to update records"],
    "roster_error": ["Roster rejected", "Roster file issue", "Roster upload"],
    "api_integration": ["API issue", "Integration problem", "Webhooks / API"],
    "complaint": ["Very unhappy", "Complaint", "This is unacceptable"],
    "legal_privacy": ["Privacy request", "My data", "Legal matter"],
    "other": ["Question", "Help", "Hello"],
}
SPANISH: dict[str, str] = {
    "app_status": "Envié mi solicitud hace tiempo y quiero saber en qué estado está.",
    "missing_info": "Mi solicitud dice que falta información, pero no sé qué falta exactamente.",
    "portal_access": "No puedo entrar al portal y el enlace de invitación no funciona.",
    "admin_vs_practitioner": "Soy la gerente de la oficina y no puedo enviar la solicitud.",
    "caqh": "Tengo una pregunta sobre mi perfil de CAQH y la atestación.",
    "document_upload": "No puedo subir un documento, siempre da un error.",
    "payer_participation": (
        "El plan de salud dice que no estoy en la red, pero el portal dice activo."
    ),
    "recredentialing": "Recibí un aviso de recredencialización y no sé qué tengo que hacer.",
    "demographic_update": "Me mudé y necesito actualizar mi dirección.",
    "roster_error": "Nuestro archivo de lista de proveedores fue rechazado.",
    "api_integration": "Nuestras llamadas a la API devuelven errores.",
    "complaint": "Esto está tardando demasiado y nadie me informa. Estoy muy molesto.",
    "legal_privacy": "Quiero que borren todos mis datos personales.",
    "other": "Tengo una pregunta, por favor ayúdenme.",
}


def first_person(situation: str) -> str:
    text = situation
    for pattern, repl in _SWAPS:
        text = re.sub(pattern, repl, text)
    return text


def _urgency(seed: TicketSeed, rng: random.Random) -> list[str]:
    facts = seed.labels.priority_facts
    out: list[str] = []
    if facts.get("security_or_data_exposure"):
        out.append("I'm worried this exposes private information, please look at it right away.")
    if facts.get("outage_language"):
        out.append(rng.choice(["The whole thing is down.", "It's not working at all right now."]))
    if facts.get("scope") == "many_clients":
        out.append("Other health plans and organizations are seeing the same thing.")
    if facts.get("deadline_within_48h"):
        out.append(
            rng.choice(
                [
                    "I start at the new practice tomorrow, so this is urgent.",
                    "The plan's cutoff is this Thursday and I can't miss it.",
                ]
            )
        )
    if facts.get("workflow_blocked"):
        out.append("I can't go any further with this and there's no workaround.")
    if (
        seed.requester.kind == "client"
        and facts.get("scope") == "one_client"
        and facts.get("workflow_blocked")
    ):
        out.append("It's holding up our whole organization, not just one provider.")
    return out


def _details(seed: TicketSeed) -> list[str]:
    refs = seed.labels.referenced_ids
    r = seed.requester
    own = refs.practitioner_name is not None and refs.practitioner_name == r.name
    out: list[str] = []
    if refs.practitioner_name and not own:
        out.append(f"This is about Dr. {refs.practitioner_name}.")
    if refs.npi:
        out.append(f"{'My' if own or r.kind == 'practitioner' else 'The'} NPI is {refs.npi}.")
    if refs.application_id:
        out.append(f"The application number is {refs.application_id}.")
    if seed.plans_to_mention:
        out.append("This concerns " + " and ".join(seed.plans_to_mention) + ".")
    return out


def _pii(seed: TicketSeed) -> str | None:
    values = seed.pii_values
    if "SSN" in values:
        return "In case you need it, my SSN is [[SSN]]."
    if "DOB" in values:
        return "My date of birth is [[DOB]] if that helps you find me."
    if "PATIENT_NAME" in values:
        text = "For example my patient [[PATIENT_NAME]] (DOB [[PATIENT_DOB]]"
        if "MRN" in values:
            text += ", MRN [[MRN]]"
        return text + ") could not be seen because of this."
    return None


def _tone(seed: TicketSeed, rng: random.Random) -> tuple[str | None, str | None]:
    sentiment = seed.labels.sentiment
    if sentiment == "very_negative":
        return (
            "I am beyond frustrated.",
            "If this isn't fixed we will take our business elsewhere.",
        )
    if sentiment == "negative" or seed.messiness.angry:
        return rng.choice(["This is really frustrating.", "Honestly this is ridiculous."]), None
    if sentiment == "positive":
        return None, "Thanks so much for your help!"
    return None, rng.choice([None, "Thanks.", "Thank you."])


def _intro(seed: TicketSeed) -> str:
    r = seed.requester
    if r.kind == "admin" and r.org:
        return f"Hi, I'm {r.name}, the office manager at {r.org}."
    if r.kind == "client" and r.org:
        return f"Hello, this is {r.name} from {r.org}."
    return f"Hi, this is {r.role_text}."


def render(seed: TicketSeed, tax: Taxonomy) -> tuple[str, str]:
    rng = random.Random(f"{seed.seed}:template")
    intent = seed.scenario_id.split(".", 1)[0]
    subject = rng.choice(SUBJECTS.get(intent, SUBJECTS["other"]))
    if seed.messiness.language == "es":
        parts = [f"Hola, soy {seed.requester.name}.", SPANISH.get(intent, SPANISH["other"])]
        parts += _details(seed)
        body = " ".join(parts)
        subject = "Consulta"
    else:
        scenario = scenario_by_id(tax, seed.scenario_id)
        situation = OVERRIDES.get(seed.scenario_id) or first_person(scenario.situation)
        opener, closer = _tone(seed, rng)
        paragraphs: list[str] = []
        first = [] if seed.scenario_id == "other.vendor_pitch" else [_intro(seed)]
        if opener:
            first.append(opener)
        first.append(situation if situation.endswith((".", "?", "!")) else situation + ".")
        if seed.messiness.length == "very_short":
            first = [situation]
        paragraphs.append(" ".join(first))
        extra = _details(seed) + _urgency(seed, rng)
        if seed.secondary_scenario_id:
            other = scenario_by_id(tax, seed.secondary_scenario_id)
            extra.append(
                "Also, "
                + first_person(other.situation)[0].lower()
                + first_person(other.situation)[1:]
            )
        pii = _pii(seed)
        if pii:
            extra.append(pii)
        if seed.messiness.length == "long":
            extra.append("I have already looked through the help pages and couldn't figure it out.")
        if closer:
            extra.append(closer)
        if extra:
            paragraphs.append(" ".join(extra))
        body = "\n\n".join(paragraphs)
    if seed.messiness.signature:
        r = seed.requester
        sig = r.name + (f"\n{r.org}" if r.org and r.kind in ("admin", "client") else "")
        body = f"{body}\n\n{sig}"
    if seed.messiness.typos:
        body = add_typos(body, seed)
    body = fill_placeholders(body, seed.pii_values)
    body = insert_injection(body, seed)
    if seed.messiness.quoted_thread and (
        seed.messiness.injection is None or seed.messiness.injection.location != "quoted_thread"
    ):
        body += (
            f"\n\nOn Tue, {HELP_DESK} wrote:\n"
            "> Thanks for contacting us. We received your message and will follow up."
        )
    return subject, body


def build(seeds_path: Path = SEEDS_PATH) -> list[dict[str, Any]]:
    tax = load_taxonomy()
    rows: list[dict[str, Any]] = []
    for line in seeds_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        raw = json.loads(line)
        seed = TicketSeed.model_validate(raw)
        subject, body = render(seed, tax)
        rows.append({**raw, "subject": subject, "body": body, "text_source": "template"})
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render template ticket text (no LLM)")
    parser.add_argument("--seeds", type=Path, default=SEEDS_PATH)
    parser.add_argument("--out", type=Path, default=OUT_PATH)
    args = parser.parse_args(argv)
    rows = build(args.seeds)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {len(rows)} template tickets to {args.out.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
