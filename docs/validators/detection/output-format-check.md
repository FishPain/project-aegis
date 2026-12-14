# OutputFormatCheck

Reject agent output that is not valid JSON or does not conform to a JSON Schema.

## Description

`OutputFormatCheck` is a deterministic, text-only, **detect-only** validator. It runs under
[`Guard`](../../guard.md) as an **output guardrail** and checks that an agent's output has the
right *structure* — not the right *meaning*. When an agent is asked to return structured JSON, it
does not always comply: it may emit prose, truncated JSON, a wrong type, or a missing field. This
validator catches that, fast and without an LLM.

It applies up to two checks, in order:

1. **JSON parse** — the output must be syntactically valid JSON. This always runs; it is the
   baseline check, so a bare `OutputFormatCheck()` is a valid "JSON only" configuration.
2. **Schema conformance** — when a `json_schema` is set, the parsed value must also satisfy it:
   types, required properties, nesting, and every other [JSON Schema draft
   2020-12](https://json-schema.org/specification) keyword. Validation uses the
   [`jsonschema`](https://python-jsonschema.readthedocs.io/) library.

It is **not** a semantic judge. It does not call an LLM, score "quality", or reason about whether
the content is *correct* — only whether it is the right *shape*. Judging meaning against free-text
acceptance criteria is a separate concern (and would need an LLM); this validator stays fast,
deterministic, and dependency-light.

The `FailedResult` it returns is built to serve as a **retry observation for the agent**: it names
the failing JSON pointer path and the schema rule that was broken (for example
`age: expected type 'number'`) so a model can correct its next attempt. It **never** echoes the
offending instance *value*, so a secret or personal datum stored in a value is not re-leaked into
your logs, results, or the retry prompt. Object **keys** can appear in a path, though: under a
schema that accepts arbitrary keys (`additionalProperties` / `patternProperties`) the agent chooses
the key names, so a sensitive *key* — not value — may surface in the reported path. Keys are kept
deliberately; masking them would make the retry observation useless when many entries share one
schema, as the agent could not tell which entry to fix.

A malformed `json_schema` is a *developer* configuration error, not an *agent* output error, so it
is rejected with a `ValueError` at construction (validated once against its own meta-schema) rather
than surfacing later as a spurious output failure.

## Constructor Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `json_schema` | `dict` or `None` | `None` | A JSON Schema (draft 2020-12) the output must conform to, in addition to being valid JSON. `None` checks only that the output is valid JSON. The root may be any JSON type the schema allows — object, array, or scalar. Keyword-only. |

The output is **always** required to be valid JSON, so there is no separate flag for it and no
"nothing to check" state — a bare `OutputFormatCheck()` is the valid "JSON only" configuration.
Construction raises `ValueError` only when `json_schema` is given but is not a valid JSON Schema
(draft 2020-12).

## Usage

Construct with no schema to check only that the output is valid JSON, or pass a `json_schema` to
also require conformance to a shape. `json_schema` is keyword-only.

```python
from aegis import Guard
from aegis.validators.detection import OutputFormatCheck

schema = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "age": {"type": "number"}},
    "required": ["name", "age"],
}

guard = Guard("output").use(OutputFormatCheck(json_schema=schema))

result = await guard.validate('{"name": "Ada"}')
if result.has_failures:
    print(result.failures[0].error_code)  # SCHEMA_VIOLATION
    print(result.failures[0].details["violations"])
    # [{'path': '(root)', 'rule': 'required', 'expected': ['name', 'age']}]
```

To only enforce that the output is parseable JSON, with no schema:

```python
guard = Guard("output").use(OutputFormatCheck())

result = await guard.validate("this is prose, not json")
if result.has_failures:
    print(result.failures[0].error_code)  # INVALID_JSON
```

The checks run in order: JSON parse first, then schema conformance. If the output does not parse,
the result is `INVALID_JSON` and the schema is never consulted.

## Error Codes

| Error Code | Condition |
|---|---|
| `INVALID_JSON` | The output is not syntactically valid JSON (JSON required). |
| `SCHEMA_VIOLATION` | The output parses, but does not conform to the configured `json_schema`. |

## Failure Details

Fields populated on `FailedResult.details`. They are retry-safe: they name field paths and the
rules that were broken, but **never** the offending instance value. (Object keys can appear in a
path under an `additionalProperties` / `patternProperties` schema — see the note above.)

On `INVALID_JSON`:

| Field | Type | Description |
|---|---|---|
| `reason` | `str` | The JSON parser's description of the fault (e.g. `"Expecting value"`). |
| `line` | `int` | Line number of the parse error in the output. |
| `column` | `int` | Column number of the parse error in the output. |

On `SCHEMA_VIOLATION`:

| Field | Type | Description |
|---|---|---|
| `violations` | `list[dict]` | Up to the first five violations, each `{path, rule, expected}`: the JSON pointer path (`"(root)"` for a top-level fault), the broken schema keyword, and its expected value. Never includes the instance value. |
| `violation_count` | `int` | The total number of violations found, even when more than five. |

On a PASS, `details` carries `checks_performed` — the list of checks that ran (`"json_parse"`,
`"json_schema"`).

## API Reference

::: aegis.validators.detection.OutputFormatCheck
