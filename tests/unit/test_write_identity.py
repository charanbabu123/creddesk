"""CredDesk writes to JSM and Jira only through its own Atlassian account (CLAUDE.md rule 5).

With JSM_BOT_ACCOUNT_ID unset, or a token that belongs to someone else (e.g. the owner's personal
account), every write is refused before any write request is sent; reads keep working.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
import respx

from app.integrations.jira.base import NewIssue
from app.integrations.jira.client import HttpJiraClient
from app.integrations.jsm.client import (
    HttpJSMClient,
    JSMIdentityError,
    check_write_identity,
)

BASE = "https://jsm.example.test"


def _jsm(bot: str) -> HttpJSMClient:
    return HttpJSMClient(BASE, "x@example.test", "t", project_key="CRED", bot_account_id=bot,
                         sleep=lambda _s: None)  # fmt: skip


def _myself(account: str) -> None:
    respx.get(f"{BASE}/rest/api/3/myself").mock(
        return_value=httpx.Response(200, json={"accountId": account})
    )


def test_check_write_identity() -> None:
    check_write_identity("bot-1", "bot-1")
    with pytest.raises(JSMIdentityError, match="not set"):
        check_write_identity("", "bot-1")
    with pytest.raises(JSMIdentityError, match="does not belong"):
        check_write_identity("bot-1", "owner-9")


WRITES: list[tuple[str, Callable[[HttpJSMClient], object]]] = [
    ("comment", lambda c: c.add_comment("CRED-1", "hi", internal=True)),
    ("labels", lambda c: c.add_labels("CRED-1", ["p0-suggested"])),
    ("transition", lambda c: c.transition("CRED-1", "Escalate")),
    ("create", lambda c: c.create_request("1", "2", "s", "d")),
]


@respx.mock
@pytest.mark.parametrize(("name", "write"), WRITES)
@pytest.mark.parametrize("bot", ["", "bot-1"])
def test_jsm_writes_refused_for_a_foreign_or_unset_identity(
    name: str, write: Callable[[HttpJSMClient], object], bot: str
) -> None:
    _myself("owner-9")  # the token is a person's account
    sent = respx.route(method__in=["POST", "PUT"]).mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(JSMIdentityError):
        write(_jsm(bot))
    assert not sent.called  # nothing was written


@respx.mock
def test_jsm_reads_work_with_any_token() -> None:
    respx.get(f"{BASE}/rest/api/3/issue/CRED-1").mock(
        return_value=httpx.Response(200, json={"key": "CRED-1", "fields": {"summary": "s"}})
    )
    assert _jsm("").get_issue("CRED-1").summary == "s"


@respx.mock
def test_jsm_write_allowed_for_the_bot_account() -> None:
    _myself("bot-1")
    route = respx.post(f"{BASE}/rest/servicedeskapi/request/CRED-1/comment").mock(
        return_value=httpx.Response(201, json={"id": "10"})
    )
    assert _jsm("bot-1").add_comment("CRED-1", "hi", internal=True) == "10"
    assert route.called


@respx.mock
def test_jira_issue_creation_refused_for_a_foreign_identity() -> None:
    _myself("owner-9")
    create = respx.post(f"{BASE}/rest/api/3/issue").mock(
        return_value=httpx.Response(201, json={"key": "ENG-1"})
    )
    client = HttpJiraClient(BASE, "x@example.test", "t", allowed_projects=frozenset({"ENG"}),
                            sleep=lambda _s: None, bot_account_id="bot-1")  # fmt: skip
    with pytest.raises(JSMIdentityError):
        client.create_issue(NewIssue(project_key="ENG", summary="s", description="d"))
    assert not create.called


def test_bot_account_id_setting_rejects_odd_characters() -> None:
    from tests.conftest import make_settings

    assert make_settings(jsm_bot_account_id="712020:abc-DEF_1").jsm_bot_account_id
    with pytest.raises(ValueError, match="jsm_bot_account_id"):
        make_settings(jsm_bot_account_id="x y")
