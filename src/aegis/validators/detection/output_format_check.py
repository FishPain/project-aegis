"""Validate that agent output is well-formed JSON and conforms to a JSON Schema.

This module is the living specification for :class:`OutputFormatCheck`. The short version:

An LLM agent asked to return structured output (JSON matching a shape) does not always comply —
it may emit prose, truncated JSON, a wrong type, or a missing field. This validator inspects the
agent's output *deterministically* and rejects anything that is not parseable JSON or does not
conform to a configured JSON Schema (draft 2020-12). It is the structural counterpart to a
semantic judge: it checks *shape*, not *meaning*.

What it deliberately is **not**: a semantic or acceptance-criteria judge. It does not call an LLM,
score "quality", or reason about whether the content is *correct* — only whether it is the right
*structure*. Judging meaning against free-text criteria is a separate concern (and would need an
LLM); this validator stays fast, deterministic, and dependency-light.

The ``FailedResult`` it returns is designed to be fed back to the agent as an **observation to
retry against**: it names the failing field path and the schema rule that was broken (for example
``age: expected type 'number'``) so a model can correct its next attempt — but it never echoes the
offending instance *value*, so a secret or personal datum stored in a value is not re-leaked into
logs, results, or the retry prompt. Object **keys**, however, can appear in a path: under a schema
that accepts arbitrary keys (``additionalProperties`` / ``patternProperties``) the agent chooses the
key names, so a sensitive key — not value — may surface in the reported path. Keeping the key is a
deliberate trade-off: masking it would make the retry observation useless when every entry shares a
schema, as the agent could not tell which entry to fix.
"""

from __future__ import annotations

import json
from typing import Any, Final

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from aegis.metadata import GuardMetadata
from aegis.validators.base import (
    BaseValidator,
    ContentView,
    FailedResult,
    PassedResult,
    ValidationResult,
)


def _reject_non_finite(constant: str) -> Any:
    """``json.loads(parse_constant=...)`` hook: reject the non-finite JSON constants.

    json's parser calls this for the bare tokens ``NaN``, ``Infinity`` and ``-Infinity`` — none of
    which are valid JSON. Raising here turns them into an ``INVALID_JSON`` failure instead of
    silently parsing to a Python ``float``.
    """
    raise ValueError(f"non-finite number {constant!r} is not allowed")


class OutputFormatCheck(BaseValidator):
    """Rejects agent output that is not valid JSON or does not conform to a JSON Schema.

    A deterministic, text-only, **detect-only** output validator. It runs under ``Guard`` and
    performs structural checks on an agent's candidate output, in this order:

    1. **JSON parse** — the output must be syntactically valid JSON. Enabled whenever a
       ``json_schema`` is set (you cannot schema-check non-JSON) or ``require_valid_json=True``.
    2. **Schema conformance** — when ``json_schema`` is set, the parsed value must satisfy it
       (types, required properties, nesting, and every other JSON Schema draft 2020-12 keyword).

    It is **not** a semantic judge: it does not call an LLM, score quality, or reason about whether
    the content is *correct* — only whether it has the right *structure*. Acceptance-criteria and
    "does this answer the question" checks are a separate, LLM-backed concern and are out of scope
    here by design.

    On a violation it returns a ``FailedResult`` whose ``error_message`` and ``details`` are built
    to serve as a **retry observation for the agent**: they name the failing JSON pointer path and
    the schema rule that was broken (e.g. ``age: expected type 'number'``) so a model can fix its
    next attempt. They never include the offending instance *value*, so a secret or personal datum
    stored in a value is not re-leaked into logs, results, or the retry prompt. Object *keys* can
    appear in a path, though: under an ``additionalProperties`` / ``patternProperties`` schema the
    agent chooses the key names, so a sensitive key may surface in the reported path (keys are kept
    deliberately — masking them would leave the agent unable to tell which entry to fix).

    Example:
        ```python
        from aegis import Guard

        schema = {
            "type": "object",
            "properties": {"name": {"type": "string"}, "age": {"type": "number"}},
            "required": ["name", "age"],
        }
        guard = Guard("output").use(OutputFormatCheck(json_schema=schema))
        result = await guard.validate('{"name": "Ada"}')
        result.failures[0].error_code  # "SCHEMA_VIOLATION"
        ```
    """

    # Error codes are a released contract: defined once here as the single source of truth shared
    # by validate(), the tests, and the doc page, and never renamed or repurposed.
    INVALID_JSON: Final = "INVALID_JSON"
    SCHEMA_VIOLATION: Final = "SCHEMA_VIOLATION"

    # How many individual schema violations to name in the failure. A single bad output can produce
    # dozens of errors; a handful is enough for an agent to course-correct without an unbounded
    # observation. The total count is always reported in details["violation_count"].
    _MAX_REPORTED_VIOLATIONS: Final = 5

    def __init__(
        self,
        json_schema: dict[str, Any] | None = None,
        require_valid_json: bool = False,
    ) -> None:
        """Configure the structural checks.

        At least one check must be enabled — pass a ``json_schema`` or set
        ``require_valid_json=True``. With neither, the validator would accept every output, which is
        a false sense of security, so construction fails closed rather than becoming a silent no-op.

        A ``json_schema`` is validated once here against its own meta-schema. A malformed schema is a
        *developer* configuration error, not an *agent* output error, so it is rejected at
        construction with a clear ``ValueError`` instead of surfacing later as a spurious output
        failure.

        Args:
            json_schema: A JSON Schema (draft 2020-12) the output must conform to. When set, the
                output is also required to be valid JSON (you cannot schema-check non-JSON). The
                root may be any JSON type the schema allows — object, array, or scalar.
            require_valid_json: When ``True``, require the output to be syntactically valid JSON even
                when no ``json_schema`` is given. Redundant when a schema is set (a schema already
                implies this), so it only matters on its own.

        Raises:
            ValueError: If neither ``json_schema`` nor ``require_valid_json`` is set, or if
                ``json_schema`` is not a valid JSON Schema (draft 2020-12).
        """
        # Fail closed: with no check enabled this validator would pass everything, hiding the fact
        # that nothing is actually being verified.
        if json_schema is None and not require_valid_json:
            raise ValueError(
                "OutputFormatCheck requires at least one check: pass a json_schema or set require_valid_json=True."
            )

        if json_schema is not None:
            try:
                Draft202012Validator.check_schema(json_schema)
            except SchemaError as err:
                raise ValueError(f"json_schema is not a valid JSON Schema (draft 2020-12): {err.message}") from err

        self._json_schema = json_schema
        self._require_valid_json = require_valid_json
        # A schema always requires valid JSON first: the parse must succeed before conformance can
        # be checked. Precompute the combined flag so validate() reads one field.
        self._require_json = require_valid_json or json_schema is not None
        # Build the schema validator once; it is reused across every validate() call.
        self._validator = Draft202012Validator(json_schema) if json_schema is not None else None

    async def validate(
        self,
        view: ContentView,
        metadata: GuardMetadata | None = None,
    ) -> ValidationResult:
        """Inspect the candidate output and report whether it is structurally well-formed.

        Scans ``view.render()`` — the whole candidate joined into one string — then applies the
        configured checks in order: JSON parse first, then schema conformance. Empty or
        whitespace-only output cannot be valid JSON, so it fails the parse check like any other
        malformed input (there is no implicit "empty passes" exemption when JSON is required).

        Args:
            view: The candidate output as a :class:`ContentView`. Never ``None``; may be empty.
            metadata: Surrounding agent context. Unused — this validator inspects only the output.

        Returns:
            ``PassedResult`` with ``details = {"checks_performed": [...]}`` when every configured
            check passed, or a ``FailedResult`` carrying a stable ``error_code`` and a retry-safe
            ``details`` mapping (field paths and violated rules, never the offending values).
        """
        raw_output = view.render()

        parsed: Any = None
        if self._require_json:
            try:
                # parse_constant rejects NaN/Infinity/-Infinity: json.loads accepts them by default,
                # but they are not valid JSON (RFC 8259) and a strict downstream parser would reject
                # them — so INVALID_JSON must too. Without this, Infinity even satisfies a
                # {"type": "number"} schema.
                parsed = json.loads(raw_output, parse_constant=_reject_non_finite)
            except json.JSONDecodeError as err:
                # Report the parse position (line/column), never the raw output — the position is a
                # safe, actionable observation for a retry; the content may be sensitive.
                return FailedResult(
                    error_code=self.INVALID_JSON,
                    error_message=f"Output is not valid JSON: {err.msg} (line {err.lineno}, column {err.colno}).",
                    details={"reason": err.msg, "line": err.lineno, "column": err.colno},
                )
            except ValueError as err:
                # Two positionless ValueErrors (neither a JSONDecodeError) land here: the
                # parse_constant hook's raise on a non-finite constant, and CPython's own int
                # string-conversion limit on a huge integer literal (>4300 digits, a DoS guard).
                # Both are invalid/unsafe JSON — report with the same INVALID_JSON shape.
                return FailedResult(
                    error_code=self.INVALID_JSON,
                    error_message=f"Output is not valid JSON: {err}.",
                    details={"reason": str(err)},
                )
            except RecursionError:
                # Deeply nested output (e.g. "[" * 100000) overflows json.loads's recursive parser.
                # Guard runs validators through asyncio.gather without catching, so an uncaught
                # RecursionError would crash the whole validate() call — agent output is untrusted,
                # so turn it into a clean rejection instead.
                return FailedResult(
                    error_code=self.INVALID_JSON,
                    error_message="Output is not valid JSON: nesting too deep.",
                    details={"reason": "nesting too deep"},
                )

        if self._validator is not None:
            violation = self._check_schema(parsed)
            if violation is not None:
                return violation

        checks_performed = []
        if self._require_json:
            checks_performed.append("json_parse")
        if self._validator is not None:
            checks_performed.append("json_schema")
        return PassedResult(details={"checks_performed": checks_performed})

    def _check_schema(self, parsed: Any) -> FailedResult | None:
        """Return a ``FailedResult`` describing the schema violations, or ``None`` when conformant.

        Each reported violation names the failing JSON pointer path and the broken schema rule
        (``validator`` keyword and its expected ``value``) — enough for an agent to correct its next
        attempt — but deliberately omits the offending instance value (``jsonschema``'s own
        ``error.message`` embeds that value, so it is never used). Only the first
        ``_MAX_REPORTED_VIOLATIONS`` are listed; the full count is in ``violation_count``.
        """
        if self._validator is None:
            raise AssertionError("_check_schema called with no schema configured")

        # Sort by the string form of each path segment: absolute_path mixes str (object keys) and
        # int (array indices), which are not orderable against each other, so a raw tuple sort can
        # raise TypeError. Stringifying gives a stable, crash-free ordering for a readable message.
        errors = sorted(self._validator.iter_errors(parsed), key=lambda e: [str(p) for p in e.absolute_path])
        if not errors:
            return None

        violations = []
        for error in errors[: self._MAX_REPORTED_VIOLATIONS]:
            # A JSON Pointer-style path to the offending node; "(root)" when the whole value is at
            # fault (e.g. a top-level type mismatch or a missing required property).
            path = "/".join(str(part) for part in error.absolute_path) or "(root)"
            violation: dict[str, Any] = {
                "path": path,
                "rule": error.validator,
                "expected": error.validator_value,
            }
            if error.validator == "required":
                # Name exactly which required properties are missing, so the retry observation is
                # actionable instead of just "something required is absent". The names come from the
                # schema's required list, not from instance values, so surfacing them leaks nothing
                # the schema author did not already write. (A valid 'required' always applies to an
                # object; guard isinstance so a malformed schema can't blow up here.)
                instance = error.instance
                if isinstance(instance, dict) and isinstance(error.validator_value, list):
                    violation["missing"] = [key for key in error.validator_value if key not in instance]
            violations.append(violation)

        summary = "; ".join(self._describe(v) for v in violations)
        return FailedResult(
            error_code=self.SCHEMA_VIOLATION,
            error_message=f"Output does not conform to the schema: {summary}.",
            details={"violations": violations, "violation_count": len(errors)},
        )

    @staticmethod
    def _describe(violation: dict[str, Any]) -> str:
        """Render one violation as a short, value-free phrase for the error message.

        Keeps the two most common rules (``type`` and ``required``) readable, and falls back to a
        generic ``path: failed <rule>`` for every other keyword so the message never leaks the
        instance value and never crashes on an unfamiliar rule.
        """
        path, rule, expected = violation["path"], violation["rule"], violation["expected"]
        if rule == "type":
            return f"{path}: expected type {expected!r}"
        if rule == "required":
            # Name the missing properties when known (see _check_schema); fall back to the generic
            # phrase if they could not be computed.
            missing = violation.get("missing")
            if missing:
                names = ", ".join(repr(name) for name in missing)
                return f"{path}: missing required property {names}"
            return f"{path}: missing required property"
        return f"{path}: failed {rule!r} constraint"
