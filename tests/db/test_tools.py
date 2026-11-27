"""Read-only tools: verification rules (SPEC §14), authorization by grant, no existence leak,
weak vs strong identity, the per-run call budget and argument validation."""

from __future__ import annotations

import pytest
from sqlalchemy import Engine

from app.tools.context import ToolContext
from app.tools.registry import TOOLS, call_tool
from tests.db.agent_fixtures import ANA, OFFICE, STRANGER, seed_world


@pytest.fixture
def world(engine: Engine) -> Engine:
    seed_world(engine)
    return engine


def ctx(engine: Engine, email: str | None, *, strong: bool = False) -> ToolContext:
    return ToolContext(
        engine=engine, requester_email=email, channel="email", session_authenticated=strong
    )


@pytest.mark.parametrize(
    ("email", "args", "status", "pid", "via"),
    [
        (ANA, {}, "verified", 1, "email_match"),
        (ANA, {"npi": "1111111111"}, "verified", 1, "email_match"),
        (ANA, {"npi": "1222222222"}, "unverified", None, None),  # someone else's NPI
        (ANA, {"application_id": "APP-1002"}, "unverified", None, None),
        (OFFICE, {"npi": "1222222222"}, "verified", 2, "admin_link_npi"),
        (OFFICE, {"application_id": "APP-1001"}, "verified", 1, "admin_link_application"),
        (OFFICE, {"name": "Dr. Ben Carter"}, "verified", 2, "admin_link_name"),
        (OFFICE, {"npi": "1333333333"}, "unverified", None, None),  # not linked
        (OFFICE, {}, "ambiguous", None, None),  # linked to two practitioners
        (STRANGER, {"npi": "1111111111"}, "unverified", None, None),
        (None, {"npi": "1111111111"}, "unverified", None, None),
    ],
)
def test_verification_rules(
    world: Engine,
    email: str | None,
    args: dict[str, str],
    status: str,
    pid: int | None,
    via: str | None,
) -> None:
    call = call_tool(ctx(world, email), "verify_requester", args)
    assert call.ok
    assert call.result is not None
    assert call.result["status"] == status
    assert call.result["practitioner_id"] == pid
    assert call.result["via"] == via


def test_no_grant_means_no_data_and_no_existence_leak(world: Engine) -> None:
    c = ctx(world, STRANGER)
    existing = call_tool(c, "get_application_status", {"practitioner_id": 1})
    missing = call_tool(c, "get_application_status", {"practitioner_id": 999})
    assert (existing.ok, existing.error) == (missing.ok, missing.error) == (False, "not_authorized")
    other_app = call_tool(c, "list_missing_items", {"application_id": "APP-1002"})
    unknown_app = call_tool(c, "list_missing_items", {"application_id": "APP-9999"})
    assert other_app.error == unknown_app.error == "not_authorized"


def test_grant_is_per_practitioner(world: Engine) -> None:
    c = ctx(world, ANA)
    assert call_tool(c, "verify_requester", {}).ok
    own = call_tool(c, "get_application_status", {"practitioner_id": 1})
    assert own.ok
    assert own.result is not None
    plans = {p["plan_name"]: p["status"] for p in own.result["applications"][0]["plans"]}
    assert plans == {"Contoso Health": "effective", "Tailspin Commercial": "pending"}
    other = call_tool(c, "get_application_status", {"practitioner_id": 2})
    assert other.error == "not_authorized"


@pytest.mark.parametrize(("strong", "has_description"), [(False, False), (True, True)])
def test_item_descriptions_need_strong_identity(
    world: Engine, strong: bool, has_description: bool
) -> None:
    c = ctx(world, "ben.carter@example.com", strong=strong)
    call_tool(c, "verify_requester", {})
    items = call_tool(c, "list_missing_items", {"application_id": "APP-1002"})
    assert items.ok
    assert items.result is not None
    item = items.result["items"][0]
    assert item["type"] == "malpractice_certificate"
    assert (item["description"] is not None) is has_description


def test_tool_budget_and_validation(world: Engine) -> None:
    c = ctx(world, ANA)
    bad = call_tool(c, "explain_status", {"status": "hacked"})
    assert bad.error is not None
    assert bad.error.startswith("invalid_args")
    assert call_tool(c, "drop_tables", {}).error == "unknown_tool"
    for _ in range(5):
        assert call_tool(c, "explain_status", {"status": "submitted"}).ok
    assert call_tool(c, "explain_status", {"status": "draft"}).error == "tool_budget_exceeded"


def test_model_args_cannot_choose_the_requester(world: Engine) -> None:
    """Email is never a model argument: extra fields are ignored and the context email is used."""
    c = ctx(world, STRANGER)
    call = call_tool(c, "verify_requester", {"email": ANA, "npi": "1111111111"})
    assert call.result is not None
    assert call.result["status"] == "unverified"


def test_customer_context_from_crm(world: Engine) -> None:
    result = call_tool(ctx(world, "ops@bigclient.example.com"), "get_customer_context", {})
    assert result.result is not None
    assert result.result["tier"] == "enterprise"
    assert call_tool(ctx(world, ANA), "get_customer_context", {}).result == {
        "found": False,
        "org": None,
        "tier": "provider_self_serve",
        "sla_hours": None,
        "account_owner": None,
    }


def test_every_tool_is_read_only_by_name() -> None:
    assert set(TOOLS) == {
        "verify_requester",
        "get_application_status",
        "list_missing_items",
        "explain_status",
        "search_kb",
        "get_customer_context",
    }
