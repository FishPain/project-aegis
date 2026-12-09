"""Shared, private helpers both model clients use for request and response handling.

Kept in one place so the two clients do not reimplement message validation, schema
checking, and structured-output parsing. Nothing here is part of the public API.

A deliberate split runs through these helpers: a malformed request (bad messages, a
non-object schema) is a caller error and raises ``ValueError``, while a bad model
reply is an operational failure the client maps to
:class:`~aegis.model_clients.ModelErrorReason.INVALID_RESPONSE`. Separating the two
keeps a programmer bug from looking like a model outage.
"""

from __future__ import annotations

import json
import math
from typing import Any, get_args

import jsonschema
import referencing
import referencing.exceptions

from aegis.model_clients._contracts import Message, Role

# Derived from the Role type so the runtime check and the type share one definition and
# cannot drift. Adding a role to Role (in _contracts) updates this set automatically.
_VALID_ROLES = frozenset(get_args(Role))

# The JSON Schema dialects this client supports, by the ``$schema`` URI that declares
# them (trailing ``#`` stripped for lookup). A schema that declares one of these is
# validated under that dialect's validator, so its constraints are honored rather than
# reinterpreted under a different dialect's rules. A schema declaring anything else is
# rejected (see _validator_class_for), never silently validated under the wrong rules.
_VALIDATOR_BY_DIALECT: dict[str, Any] = {
    "http://json-schema.org/draft-04/schema": jsonschema.Draft4Validator,
    "http://json-schema.org/draft-06/schema": jsonschema.Draft6Validator,
    "http://json-schema.org/draft-07/schema": jsonschema.Draft7Validator,
    "https://json-schema.org/draft/2019-09/schema": jsonschema.Draft201909Validator,
    "https://json-schema.org/draft/2020-12/schema": jsonschema.Draft202012Validator,
}

# The dialect used when a schema declares no ``$schema``.
_DEFAULT_VALIDATOR: Any = jsonschema.Draft202012Validator

# An empty registry with no retrieve callable. Passing it to a validator means an
# unresolved remote ``$ref`` raises instead of being fetched over the network, which
# would bypass the client's own transport, proxy, and deadline.
_NON_FETCHING_REGISTRY: referencing.Registry = referencing.Registry()


def _validator_class_for(schema: dict[str, Any]) -> Any:
    """Return the validator class for ``schema``'s declared dialect, or raise ValueError.

    A schema with no ``$schema`` uses the default dialect. A schema that declares a
    supported dialect (for example Draft 7) is validated against that one, so its
    constraints are honored rather than reinterpreted. A schema that declares a dialect we
    do not support is rejected, rather than silently validated under the wrong rules.
    """
    declared = schema.get("$schema")
    if declared is None:
        return _DEFAULT_VALIDATOR
    if not isinstance(declared, str):
        raise ValueError("schema $schema must be a string dialect URI.")
    validator_class = _VALIDATOR_BY_DIALECT.get(declared.rstrip("#"))
    if validator_class is None:
        raise ValueError(f"schema declares an unsupported JSON Schema dialect: {declared}")
    return validator_class


def validate_messages(messages: list[Message]) -> None:
    """Confirm ``messages`` is a well-formed chat message list, or raise ValueError.

    Rejects an empty list (a model call with no messages is never meaningful) and any
    message with an unsupported role or non-string content. This guards a caller
    error, so it raises ``ValueError`` rather than a ``ModelClientError``: a malformed
    message is a bug in the calling code, not a model failure.
    """
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list of chat messages.")
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise ValueError(f"messages[{index}] must be a mapping with 'role' and 'content'.")
        role = message.get("role")
        content = message.get("content")
        if role not in _VALID_ROLES:
            raise ValueError(
                f"messages[{index}] has an unsupported role {role!r}; expected one of {sorted(_VALID_ROLES)}."
            )
        if not isinstance(content, str):
            raise ValueError(f"messages[{index}] content must be a string.")


def ensure_object_schema(schema: dict[str, Any]) -> None:
    """Require a valid JSON Schema whose root type is ``object``, or raise ValueError.

    Three checks run here, all before any network call, so a bad schema is a caller error
    caught at the boundary rather than an inference cost or a confusing failure later:

    1. The root must declare ``type: object``. Structured output is supported only for
       object roots for now: that is the shape a validator needs (a small record of named
       fields) and the shape providers honor most reliably.
    2. The declared dialect (``$schema``) must be one we recognize, so the schema's
       constraints are validated under the rules it was written for and an unsupported
       dialect is rejected rather than silently reinterpreted.
    3. The schema itself must be syntactically valid for that dialect. Without this, a
       schema such as ``{"type": "object", "properties": {"x": {"type": "nope"}}}`` would
       be sent to the provider and only fail later during local validation.
    """
    if not isinstance(schema, dict):
        raise ValueError("schema must be a JSON-Schema object (a dict).")
    if schema.get("type") != "object":
        raise ValueError('schema must declare a root "type" of "object".')
    validator_class = _validator_class_for(schema)
    try:
        validator_class.check_schema(schema)
    except jsonschema.SchemaError as exc:
        raise ValueError(f"schema is not a valid JSON Schema: {exc.message}") from exc


def _strip_json_code_fence(text: str) -> str:
    """Return ``text`` with one surrounding Markdown code fence removed, if present.

    Some models wrap JSON in a ```` ```json ... ``` ```` fence even when asked for raw
    JSON. Remove a single leading fence (with or without a language tag) and trailing
    fence so the content parses. Text without a fence is returned unchanged.
    """
    candidate = text.strip()
    if not candidate.startswith("```"):
        return candidate
    candidate = candidate[3:]
    if candidate[:4].lower() == "json":
        candidate = candidate[4:]
    if candidate.endswith("```"):
        candidate = candidate[:-3]
    return candidate.strip()


def _reject_non_finite_constant(token: str) -> float:
    # json.loads accepts the non-standard tokens NaN, Infinity, and -Infinity by
    # default. They are not valid JSON and a NaN slips past numeric range checks (all
    # its comparisons are false), so a "validated" object could still carry one. Reject
    # them at the parse boundary.
    raise ValueError(f"model output contained a non-finite JSON value: {token}")


def _reject_non_finite_number(raw: str) -> float:
    # A finite-looking literal can still overflow to infinity (for example 1e999).
    # Reject any number that is not finite, for the same reason as the constants above.
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"model output contained a non-finite JSON number: {raw}")
    return value


def parse_structured_response(content: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Parse ``content`` as JSON and confirm it satisfies ``schema``, returning the object.

    A reply that merely parses as JSON is not proof it is the object the caller asked
    for, so it is validated against the schema. Any problem (not valid JSON, a non-finite
    number, too deeply nested, not a JSON object, or not matching the schema) raises
    ``ValueError``; the calling client maps that one failure to ``INVALID_RESPONSE``. The
    value is never coerced or clamped into shape, which would hide a bad response.
    """
    try:
        parsed = json.loads(
            _strip_json_code_fence(content),
            parse_constant=_reject_non_finite_constant,
            parse_float=_reject_non_finite_number,
        )
    except json.JSONDecodeError as exc:
        raise ValueError(f"model output was not valid JSON: {exc}") from exc
    except RecursionError as exc:
        # Deeply nested JSON exhausts the parser's recursion. Map it to the same caller
        # failure instead of letting a raw RecursionError escape the error contract.
        raise ValueError("model output was too deeply nested to parse.") from exc
    if not isinstance(parsed, dict):
        raise ValueError("model output was valid JSON but not an object.")
    validator_class = _validator_class_for(schema)
    try:
        # The explicit non-fetching registry guarantees an unresolved remote $ref raises
        # here instead of being fetched over the network.
        validator_class(schema, registry=_NON_FETCHING_REGISTRY).validate(parsed)
    except jsonschema.ValidationError as exc:
        raise ValueError(f"model output did not satisfy the schema: {exc.message}") from exc
    except referencing.exceptions.Unresolvable as exc:
        raise ValueError(f"schema reference could not be resolved offline: {exc}") from exc
    return parsed
