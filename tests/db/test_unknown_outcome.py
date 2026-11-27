"""Unknown side-effect outcomes (Phase G): a write that may have been applied is stored as
`unknown`, never `done`; the next attempt reconciles before re-running, and without a reconcile
function it refuses to re-run (no duplicate public comments)."""

from __future__ import annotations

import pytest
from sqlalchemy import Engine, select

from app.db.models import Action
from app.integrations.jsm.client import JSMError
from app.queue.actions import OutcomeUnknown, action_key, outcome_unknown, run_once


def _status(engine: Engine, key: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(select(Action.status).where(Action.idempotency_key == key)).scalar()
        )


def test_error_kinds_that_leave_the_outcome_unknown() -> None:
    assert outcome_unknown(JSMError("timeout", "x"))
    assert outcome_unknown(JSMError("server", "x", status=502))
    assert outcome_unknown(JSMError("connection_lost", "x"))
    assert not outcome_unknown(JSMError("connection", "refused"))  # never connected
    assert not outcome_unknown(JSMError("bad_request", "x", status=400))
    assert not outcome_unknown(JSMError("rate_limit", "x", status=429))
    assert not outcome_unknown(RuntimeError("boom"))


def test_timeout_is_unknown_and_reconcile_finds_the_comment(engine: Engine) -> None:
    key = action_key("CRED-9", "comment_public", "evt-1")
    posted: list[str] = []

    def post() -> str:
        posted.append("x")
        raise JSMError("timeout", "POST comment timed out")  # Jira did store it

    with pytest.raises(JSMError):
        run_once(engine, key, "comment_public", "CRED-9", post)
    assert _status(engine, key) == "unknown"

    result = run_once(engine, key, "comment_public", "CRED-9", post, reconcile=lambda: "c-77")
    assert posted == ["x"]  # not posted a second time
    assert (result.executed, result.reconciled, result.response_ref) == (False, True, "c-77")
    assert _status(engine, key) == "done"


def test_reconcile_that_finds_nothing_allows_one_rerun(engine: Engine) -> None:
    key = action_key("CRED-9", "comment_public", "evt-2")
    attempts: list[int] = []

    def post() -> str:
        attempts.append(1)
        if len(attempts) == 1:
            raise JSMError("server", "POST -> HTTP 502", status=502)
        return "c-88"

    with pytest.raises(JSMError):
        run_once(engine, key, "comment_public", "CRED-9", post)
    result = run_once(engine, key, "comment_public", "CRED-9", post, reconcile=lambda: None)
    assert len(attempts) == 2
    assert result.executed
    assert _status(engine, key) == "done"


def test_unknown_without_reconcile_is_never_rerun(engine: Engine) -> None:
    key = action_key("CRED-9", "create_request", "evt-3")
    calls: list[int] = []

    def create() -> str:
        calls.append(1)
        raise JSMError("connection_lost", "POST request: RemoteProtocolError")

    with pytest.raises(JSMError):
        run_once(engine, key, "create_request", "CRED-9", create)
    with pytest.raises(OutcomeUnknown):
        run_once(engine, key, "create_request", "CRED-9", create)
    assert len(calls) == 1
    assert _status(engine, key) == "unknown"


def test_definite_failure_stays_retryable(engine: Engine) -> None:
    key = action_key("CRED-9", "set_fields", "evt-4")

    def refused() -> str:
        raise JSMError("bad_request", "PUT -> HTTP 400", status=400)

    with pytest.raises(JSMError):
        run_once(engine, key, "set_fields", "CRED-9", refused)
    assert _status(engine, key) == "failed"
    assert run_once(engine, key, "set_fields", "CRED-9", lambda: None).executed


def test_reconcile_error_leaves_the_action_unknown(engine: Engine) -> None:
    key = action_key("CRED-9", "comment_public", "evt-5")

    def post() -> str:
        raise JSMError("timeout", "x")

    def broken() -> str | None:
        raise JSMError("timeout", "GET comments timed out")

    with pytest.raises(JSMError):
        run_once(engine, key, "comment_public", "CRED-9", post)
    with pytest.raises(JSMError):
        run_once(engine, key, "comment_public", "CRED-9", post, reconcile=broken)
    assert _status(engine, key) == "unknown"


def test_writer_reconciles_a_comment_instead_of_reposting(engine: Engine) -> None:
    from app.integrations.jsm.base import FakeJSMClient
    from app.integrations.jsm.writer import JSMWriter

    class TimesOutAfterPosting(FakeJSMClient):
        fail = True

        def add_comment(self, key: str, body: str, *, internal: bool) -> str:
            ref = super().add_comment(key, body, internal=internal)
            if self.fail:
                self.fail = False
                raise JSMError("timeout", "POST comment timed out")  # stored, answer lost
            return ref

    jsm = TimesOutAfterPosting()
    writer = JSMWriter(engine, jsm)
    args = {"internal": False, "action": "auto_reply", "source_event_id": "evt-9"}
    with pytest.raises(JSMError):
        writer.comment("CRED-5", "Your answer [1]", **args)  # type: ignore[arg-type]
    ref = writer.comment("CRED-5", "Your answer [1]", **args)  # type: ignore[arg-type]
    assert len(jsm.comments["CRED-5"]) == 1  # exactly one public comment
    assert ref == jsm.comments["CRED-5"][0]["id"]
