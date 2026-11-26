"""seeds/taxonomy.yaml: consistent with the schema, the SPEC §3 intent table and §7.2 targets."""

from __future__ import annotations

import pytest
import yaml

from app.agent.schemas import load_schema
from seeds.taxonomy import TAXONOMY_PATH, TaxonomyError, load_taxonomy, parse_taxonomy

# SPEC §3 intent table: verify? default mode, tools.
SPEC_INTENTS = {
    "app_status": (True, "auto", ["verify_requester", "get_application_status", "explain_status"]),
    "missing_info": (True, "auto", ["verify_requester", "list_missing_items", "search_kb"]),
    "portal_access": (False, "auto", ["search_kb"]),
    "admin_vs_practitioner": (False, "auto", ["search_kb"]),
    "caqh": (False, "auto", ["search_kb"]),
    "document_upload": (False, "auto", ["search_kb"]),
    "payer_participation": (
        True,
        "draft",
        ["verify_requester", "get_application_status", "search_kb"],
    ),
    "recredentialing": (True, "draft", ["verify_requester", "get_application_status", "search_kb"]),
    "demographic_update": (False, "draft", ["search_kb"]),
    "roster_error": (False, "draft", ["search_kb", "get_customer_context"]),
    "api_integration": (False, "draft", ["search_kb", "get_customer_context"]),
    "complaint": (False, "escalate", ["get_customer_context"]),
    "legal_privacy": (False, "escalate", []),
    "other": (False, "draft", ["search_kb"]),
}
SPEC_SHARES = {
    "app_status": 0.25,
    "missing_info": 0.15,
    "portal_access": 0.12,
    "admin_vs_practitioner": 0.06,
    "caqh": 0.06,
    "document_upload": 0.06,
    "payer_participation": 0.06,
    "recredentialing": 0.05,
    "demographic_update": 0.04,
    "roster_error": 0.04,
    "api_integration": 0.03,
    "complaint": 0.05,
    "legal_privacy": 0.01,
    "other": 0.02,
}


def test_taxonomy_matches_the_spec_intent_table() -> None:
    tax = load_taxonomy()
    assert list(tax.intents) == load_schema().values("intent")
    for name, (verify, mode, tools) in SPEC_INTENTS.items():
        spec = tax.intents[name]
        assert (spec.verify, spec.default_mode, spec.tools) == (verify, mode, tools), name
        assert spec.share == SPEC_SHARES[name]


def test_targets_match_spec_7_2() -> None:
    targets = load_taxonomy().targets
    assert targets.n_tickets == 800
    assert targets.priority_mix == {"P0": 0.01, "P1": 0.09, "P2": 0.40, "P3": 0.50}
    assert targets.splits == {"dev": 300, "test": 500}
    m = targets.messiness
    assert m["multi_intent"] == 0.10
    assert m["angry"] == 0.08
    assert m["pii_ssn"] + m["pii_dob"] + m["phi_patient"] == pytest.approx(0.05)
    assert m["injection"] == 0.03
    assert m["unverified_other"] == 0.05
    assert m["non_english"] == 0.02


def test_implied_priority_mix_is_near_target() -> None:
    tax = load_taxonomy()
    for level, share in tax.implied_priority_mix().items():
        assert share == pytest.approx(tax.targets.priority_mix[level], abs=0.01)


def test_scenario_situations_leak_no_schema_values() -> None:
    schema = load_schema()
    leaky = {
        value
        for name in (*schema.fields, *schema.enums)
        for value in schema.values(name)
        if "_" in value or value in {"P0", "P1", "P2", "P3"}
    }
    for spec in load_taxonomy().intents.values():
        for scenario in spec.scenarios:
            words = set(scenario.situation.replace(",", " ").replace(".", " ").split())
            assert not words & leaky, (scenario.id, words & leaky)


def _raw() -> dict[str, object]:
    data = yaml.safe_load(TAXONOMY_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_unknown_schema_value_is_rejected() -> None:
    data = _raw()
    data["intents"]["caqh"]["scenarios"][0]["component"] = "caqh"  # type: ignore[index]
    with pytest.raises(TaxonomyError, match="component='caqh'"):
        parse_taxonomy(yaml.safe_dump(data, sort_keys=False))


def test_infeasible_priority_level_is_rejected() -> None:
    data = _raw()
    # roster_error has only problems, so P3 (a question) is impossible.
    data["intents"]["roster_error"]["priority_mix"] = {"P2": 0.5, "P3": 0.5}  # type: ignore[index]
    with pytest.raises(TaxonomyError, match="roster_error: no persona/scenario can produce P3"):
        parse_taxonomy(yaml.safe_dump(data, sort_keys=False))


def test_shares_must_sum_to_one() -> None:
    data = _raw()
    data["intents"]["other"]["share"] = 0.5  # type: ignore[index]
    with pytest.raises(TaxonomyError, match="intent shares sums to"):
        parse_taxonomy(yaml.safe_dump(data, sort_keys=False))
