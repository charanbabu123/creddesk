"""The schema sent for guided decoding requires every top-level key, so a model can't silently omit
a field whose default changes the meaning (seen live: RAG answers omitted `answer` and read as
abstentions). Nested objects keep Pydantic's `required` (forcing them made gemma loop).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.integrations.llm.client import decoding_schema
from app.kb.answer import RagAnswer, _strip_inline_ids


class Inner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    tags: list[str] = Field(default_factory=list)


class Outer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[Inner] = Field(default_factory=list)
    flag: bool = False
    note: str | None = None
    properties: dict[str, str] = Field(default_factory=dict)  # a field literally named so


def test_root_requires_all_its_properties() -> None:
    schema = decoding_schema(Outer)
    assert set(schema["required"]) == set(schema["properties"])


def test_nested_objects_keep_pydantics_required() -> None:
    # forcing nested keys made gemma3-12b loop on whitespace until max_tokens
    inner = decoding_schema(Outer)["$defs"]["Inner"]
    assert inner["required"] == ["text"]


def test_defaults_still_apply_when_validating() -> None:
    assert Outer.model_validate({}).flag is False  # pydantic keeps its own defaults


def test_nullable_fields_stay_nullable() -> None:
    note = decoding_schema(Outer)["properties"]["note"]
    assert {"type": "null"} in note["anyOf"]


def test_rag_answer_schema_requires_answer() -> None:
    assert "answer" in decoding_schema(RagAnswer)["required"]
    assert "answer" not in RagAnswer.model_json_schema().get("required", [])  # why the fix exists


def test_original_model_schema_is_not_mutated() -> None:
    decoding_schema(Outer)
    assert "required" not in Outer.model_json_schema()


def test_inline_citation_ids_are_removed_from_text() -> None:
    assert _strip_inline_ids("Links last 60 minutes (kb:b022c202d396).") == "Links last 60 minutes."
    assert _strip_inline_ids("Save it [kb:b022c202d396, kb:6498a58933ba].") == "Save it."
    # a bare id used as a word keeps the sentence readable
    assert _strip_inline_ids("kb:b022c202d396 says files must be 10 MB.") == (
        "Our help article says files must be 10 MB."
    )
    assert _strip_inline_ids("Per kb:b022c202d396, save it.") == "Per our help article, save it."
    assert _strip_inline_ids("Code kb:XYZ stays") == "Code kb:XYZ stays"
