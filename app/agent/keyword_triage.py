"""Keyword fallback triage: TF-IDF + logistic regression per field, trained on the DEV split of
the template tickets only, plus regex rules for the priority facts. Used when the LLM is
unavailable, its circuit is open, or its output stays invalid. Tickets it triages never get an
auto-reply (policies.py: `triage_fallback` -> draft + needs-human-triage).

Without the training file (a clean checkout), it degrades to rules: intent "other" with zero
confidence, which also routes to people.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Any

from app.agent.identifiers import extract_identifiers
from app.agent.state import TriageResult

log = logging.getLogger(__name__)

TRAIN_PATH = Path(__file__).resolve().parents[2] / "data" / "tickets" / "template.jsonl"
FIELDS = ("intent", "product_area", "persona", "component", "request_type", "sentiment")

_OUTAGE = re.compile(
    r"\b(down|not working at all|outage|unavailable|failing with server errors)\b", re.I
)
_SECURITY = re.compile(
    r"\b(breach|someone (else )?signed in|without (my )?permission|another provider's|"
    r"exposes? private|emailed to another|leak(ed)?|compromis)",
    re.I,
)
_MANY = re.compile(r"\b(other (health plans|organizations|clients)|everyone|all (of )?our)\b", re.I)
_DEADLINE = re.compile(
    r"\b(tomorrow|by (monday|tuesday|wednesday|thursday|friday)|this "
    r"(monday|tuesday|wednesday|thursday|friday)|cutoff|within 48)",
    re.I,
)
_BLOCKED = re.compile(
    r"\b(can't go any further|no workaround|greyed out|blocked|can't (sign|log) "
    r"in|rejected|keeps sending me back)",
    re.I,
)
_ONE_CLIENT = re.compile(r"\b(our whole organization|our organization|roster|our members)\b", re.I)
_PROBLEM = re.compile(
    r"\b(error|fail|rejected|denied|stuck|wrong|can't|cannot|isn't|doesn't|"
    r"never received|missing|expired|broken|not working|stopped)\b",
    re.I,
)


def priority_facts(text: str) -> dict[str, Any]:
    many = bool(_MANY.search(text))
    blocked = bool(_BLOCKED.search(text))
    scope = "many_clients" if many else "one_client" if _ONE_CLIENT.search(text) else "one_provider"
    return {
        "issue_kind": "problem" if (_PROBLEM.search(text) or blocked) else "question",
        "workflow_blocked": blocked,
        "scope": scope,
        "deadline_within_48h": bool(_DEADLINE.search(text)),
        "security_or_data_exposure": bool(_SECURITY.search(text)),
        "outage_language": bool(_OUTAGE.search(text)),
    }


class KeywordTriage:
    def __init__(self, train_path: Path = TRAIN_PATH) -> None:
        self.train_path = train_path
        self._models: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self.trained_on = 0

    def _fit(self) -> dict[str, Any]:
        with self._lock:
            if self._models is not None:
                return self._models
            models: dict[str, Any] = {}
            if self.train_path.is_file():
                from sklearn.feature_extraction.text import TfidfVectorizer
                from sklearn.linear_model import LogisticRegression
                from sklearn.pipeline import make_pipeline

                rows = [
                    json.loads(line)
                    for line in self.train_path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                dev = [r for r in rows if r.get("split") == "dev"]
                texts = [f"{r['subject']}\n{r['body']}" for r in dev]
                for name in FIELDS:
                    labels = [str(r["labels"][name]) for r in dev]
                    if len(set(labels)) < 2:
                        continue
                    pipe = make_pipeline(
                        TfidfVectorizer(ngram_range=(1, 2), min_df=1, sublinear_tf=True),
                        LogisticRegression(max_iter=2000, C=4.0),
                    )
                    pipe.fit(texts, labels)
                    models[name] = pipe
                self.trained_on = len(dev)
                log.info("keyword triage trained", extra={"rows": len(dev)})
            self._models = models
            return models

    def classify(self, subject: str, body: str) -> TriageResult:
        text = f"{subject}\n{body}"
        models = self._fit()
        values: dict[str, str] = {}
        confidence: dict[str, float] = {}
        defaults = {
            "intent": "other",
            "product_area": "portal",
            "persona": "unknown",
            "component": "other",
            "request_type": "other",
            "sentiment": "neutral",
        }
        for name in FIELDS:
            model = models.get(name)
            if model is None:
                values[name], confidence[name] = defaults[name], 0.0
                continue
            proba = model.predict_proba([text])[0]
            best = int(proba.argmax())
            values[name] = str(model.classes_[best])
            confidence[name] = round(float(proba[best]), 4)
        return TriageResult(
            intent=values["intent"],
            secondary_intents=[],
            product_area=values["product_area"],
            persona=values["persona"],
            component=values["component"],
            request_type=values["request_type"],
            sentiment=values["sentiment"],
            priority_facts=priority_facts(text),
            referenced_ids=extract_identifiers(text),
            summary="",
            confidence=confidence,
            source="keyword_fallback",
        )


_DEFAULT: KeywordTriage | None = None


def default_keyword_triage() -> KeywordTriage:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = KeywordTriage()
    return _DEFAULT
