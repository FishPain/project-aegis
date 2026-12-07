"""Unit tests for the shared private helpers in ``aegis.model_clients._common``."""

from __future__ import annotations

import pytest

from aegis.model_clients._common import (
    ensure_object_schema,
    parse_structured_response,
    validate_messages,
)


def test_validate_messages_accepts_well_formed_list():
    # A valid list of supported roles with string content does not raise.
    validate_messages([{"role": "system", "content": "s"}, {"role": "user", "content": "u"}])


@pytest.mark.parametrize(
    "bad_messages",
    [
        [],  # empty: a call with no messages is never meaningful
        "not a list",
        ["not a mapping"],
        [{"role": "user"}],  # missing content
        [{"content": "x"}],  # missing role
        [{"role": "banana", "content": "x"}],  # unsupported role
        [{"role": "user", "content": 123}],  # non-string content
    ],
)
def test_validate_messages_rejects_malformed(bad_messages):
    with pytest.raises(ValueError):
        validate_messages(bad_messages)


def test_ensure_object_schema_accepts_object_root():
    ensure_object_schema({"type": "object"})


@pytest.mark.parametrize("bad_schema", [{"type": "array"}, {"type": "string"}, {}, "nope", []])
def test_ensure_object_schema_rejects_non_object_root(bad_schema):
    with pytest.raises(ValueError):
        ensure_object_schema(bad_schema)


def test_ensure_object_schema_rejects_syntactically_invalid_schema():
    # A valid object root but an invalid sub-schema must be rejected at preflight, before
    # any network call, rather than failing later during local validation.
    with pytest.raises(ValueError):
        ensure_object_schema({"type": "object", "properties": {"x": {"type": "not-a-json-type"}}})


def test_ensure_object_schema_rejects_unsupported_dialect():
    # A schema declaring a dialect we do not recognize must be rejected, not silently
    # validated under the default dialect's rules.
    with pytest.raises(ValueError):
        ensure_object_schema({"$schema": "https://example.com/unknown", "type": "object"})


def test_ensure_object_schema_accepts_declared_draft7():
    ensure_object_schema(
        {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "properties": {"n": {"type": "integer"}},
        }
    )


def test_declared_dialect_constraints_are_enforced():
    # A Draft 7 schema is validated under Draft 7, so a value violating it is rejected.
    draft7 = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "required": ["n"],
    }
    assert parse_structured_response('{"n": 5}', draft7) == {"n": 5}
    with pytest.raises(ValueError):
        parse_structured_response('{"n": "not-an-int"}', draft7)


def test_parse_structured_response_plain_object():
    assert parse_structured_response('{"a": 1}', {"type": "object"}) == {"a": 1}


def test_parse_structured_response_strips_json_fence():
    assert parse_structured_response('```json\n{"a": 1}\n```', {"type": "object"}) == {"a": 1}


def test_parse_structured_response_strips_bare_fence():
    assert parse_structured_response('```\n{"a": 1}\n```', {"type": "object"}) == {"a": 1}


def test_parse_structured_response_rejects_non_json():
    with pytest.raises(ValueError):
        parse_structured_response("this is not json", {"type": "object"})


def test_parse_structured_response_rejects_non_object_json():
    # Valid JSON, but an array is not the object the caller asked for.
    with pytest.raises(ValueError):
        parse_structured_response("[1, 2, 3]", {"type": "object"})


def test_parse_structured_response_rejects_schema_mismatch():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    # `a` is an int where the schema requires a string. The value must be rejected,
    # never coerced into shape.
    with pytest.raises(ValueError):
        parse_structured_response('{"a": 1}', schema)


@pytest.mark.parametrize(
    "payload", ['{"ratio": NaN}', '{"ratio": Infinity}', '{"ratio": -Infinity}', '{"ratio": 1e999}']
)
def test_parse_structured_response_rejects_non_finite_numbers(payload):
    # json.loads accepts NaN/Infinity and overflows large literals to inf by default. A
    # NaN in particular slips past numeric range checks, so these are rejected at parse.
    schema = {"type": "object", "properties": {"ratio": {"type": "number"}}}
    with pytest.raises(ValueError):
        parse_structured_response(payload, schema)


def test_parse_structured_response_rejects_deeply_nested_json():
    # Deeply nested JSON exhausts the parser's recursion; it must surface as the same
    # caller failure, not a raw RecursionError escaping the error contract.
    with pytest.raises(ValueError):
        parse_structured_response("[" * 200_000, {"type": "object"})


def test_parse_structured_response_does_not_fetch_remote_refs(monkeypatch):
    # A remote $ref must be rejected offline, never fetched. Make any urllib retrieval
    # fail loudly; the explicit non-fetching registry means it is never reached, so the
    # failure is our ValueError, not the network sentinel.
    import urllib.request

    def _forbid_network(*args, **kwargs):
        raise AssertionError("schema validation attempted a network fetch")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)
    schema = {"type": "object", "properties": {"a": {"$ref": "https://schema.invalid/x"}}}
    with pytest.raises(ValueError):
        parse_structured_response('{"a": 1}', schema)
