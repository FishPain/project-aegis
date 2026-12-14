"""Unit tests for ``OutputFormatCheck`` — driven through a real ``Guard``."""

from __future__ import annotations

import pytest

from aegis import Guard
from aegis.validators.detection import OutputFormatCheck

_SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "age": {"type": "number"}},
    "required": ["name", "age"],
}


def _guard(**kwargs) -> Guard:
    return Guard("output").use(OutputFormatCheck(**kwargs))


async def test_valid_json_against_schema_passes():
    result = await _guard(json_schema=_SCHEMA).validate('{"name": "Ada", "age": 36}')
    assert not result.has_failures
    assert result.results[0].details["checks_performed"] == ["json_parse", "json_schema"]


async def test_non_json_fails_parse():
    result = await _guard(json_schema=_SCHEMA).validate("here you go: not json")
    failure = result.failures[0]
    assert failure.error_code == OutputFormatCheck.INVALID_JSON
    assert set(failure.details) == {"reason", "line", "column"}


async def test_empty_output_fails_parse():
    # No "empty passes" exemption: empty string is not valid JSON.
    result = await _guard().validate("")
    assert result.failures[0].error_code == OutputFormatCheck.INVALID_JSON


async def test_json_only_accepts_any_json_type():
    # With no schema, the validator checks only that the output is valid JSON; any JSON type passes.
    for payload in ("42", "true", '"a string"', "[1, 2, 3]", "{}"):
        assert not (await _guard().validate(payload)).has_failures


async def test_bare_construction_is_json_only_and_passes_valid_json():
    # OutputFormatCheck() with no schema is a valid "JSON only" config (no fail-closed error).
    result = await _guard().validate('{"anything": 1}')
    assert not result.has_failures
    assert result.results[0].details["checks_performed"] == ["json_parse"]


async def test_missing_required_property_fails_schema():
    result = await _guard(json_schema=_SCHEMA).validate('{"name": "Ada"}')
    failure = result.failures[0]
    assert failure.error_code == OutputFormatCheck.SCHEMA_VIOLATION
    assert failure.details["violation_count"] == 1
    assert failure.details["violations"][0]["rule"] == "required"


async def test_wrong_type_fails_schema_and_names_path():
    result = await _guard(json_schema=_SCHEMA).validate('{"name": "Ada", "age": "old"}')
    failure = result.failures[0]
    assert failure.error_code == OutputFormatCheck.SCHEMA_VIOLATION
    violation = failure.details["violations"][0]
    assert violation == {"path": "age", "rule": "type", "expected": "number"}


async def test_failure_never_echoes_the_offending_value():
    # The offending value is a secret-shaped string; it must not appear anywhere in the failure.
    secret = "sk-DO-NOT-LEAK-0123456789"
    result = await _guard(json_schema=_SCHEMA).validate(f'{{"name": "Ada", "age": "{secret}"}}')
    failure = result.failures[0]
    assert secret not in failure.error_message
    assert secret not in repr(failure.details)


async def test_nested_mixed_path_does_not_crash_sort():
    # absolute_path mixes str keys and int indices; a raw tuple sort would raise TypeError.
    # A root-level miss plus an array-index miss forces the two kinds together.
    schema = {
        "type": "object",
        "properties": {"items": {"type": "array", "items": {"type": "number"}}},
        "required": ["name"],
    }
    result = await _guard(json_schema=schema).validate('{"items": [1, "two"]}')
    failure = result.failures[0]
    assert failure.error_code == OutputFormatCheck.SCHEMA_VIOLATION
    paths = {v["path"] for v in failure.details["violations"]}
    assert paths == {"(root)", "items/1"}


async def test_violations_are_capped_but_count_is_total():
    # Six required properties all missing -> 6 errors, but only _MAX_REPORTED_VIOLATIONS listed.
    keys = [f"k{i}" for i in range(6)]
    schema = {"type": "object", "required": keys}
    result = await _guard(json_schema=schema).validate("{}")
    failure = result.failures[0]
    assert failure.details["violation_count"] == 6
    assert len(failure.details["violations"]) == OutputFormatCheck._MAX_REPORTED_VIOLATIONS


def test_malformed_schema_rejected_at_construction():
    # "type": 123 is not a valid draft 2020-12 schema; reject at construction, not per-call.
    with pytest.raises(ValueError):
        OutputFormatCheck(json_schema={"type": 123})


async def test_required_failure_names_the_missing_property():
    # Only 'age' is missing; the message and details must name it, not just the full required list.
    result = await _guard(json_schema=_SCHEMA).validate('{"name": "Ada"}')
    failure = result.failures[0]
    assert "'age'" in failure.error_message
    assert failure.details["violations"][0]["missing"] == ["age"]


async def test_object_key_appears_in_path_under_additional_properties():
    # Documented behavior: under additionalProperties the agent chooses keys, so a key can surface
    # in the path. The offending *value* ("x") must still never appear.
    schema = {"type": "object", "additionalProperties": {"type": "number"}}
    result = await _guard(json_schema=schema).validate('{"some-key": "x"}')
    failure = result.failures[0]
    assert "some-key" in failure.error_message
    assert "x" not in failure.details["violations"][0].get("expected", "")


@pytest.mark.parametrize("payload", ["NaN", "Infinity", "-Infinity", '{"a": NaN}'])
async def test_non_finite_numbers_are_invalid_json(payload):
    # json.loads accepts these by default, but they are not valid JSON (RFC 8259).
    result = await _guard().validate(payload)
    assert result.failures[0].error_code == OutputFormatCheck.INVALID_JSON


async def test_infinity_does_not_satisfy_a_number_schema():
    # Regression: Infinity must not sneak past a {"type": "number"} schema as a valid number.
    result = await _guard(json_schema={"type": "number"}).validate("Infinity")
    assert result.failures[0].error_code == OutputFormatCheck.INVALID_JSON


async def test_deeply_nested_output_is_rejected_not_crashed():
    # A pathological nesting depth overflows json.loads's recursive parser; it must become a clean
    # INVALID_JSON rejection, not a RecursionError escaping Guard.validate.
    payload = "[" * 100_000 + "]" * 100_000
    result = await _guard().validate(payload)
    assert result.failures[0].error_code == OutputFormatCheck.INVALID_JSON


async def test_huge_integer_literal_is_rejected_not_crashed():
    # CPython caps int<->str conversion at 4300 digits (a DoS guard); json.loads re-raises it as a
    # bare ValueError, which must surface as INVALID_JSON rather than escaping.
    result = await _guard().validate("9" * 5000)
    assert result.failures[0].error_code == OutputFormatCheck.INVALID_JSON
