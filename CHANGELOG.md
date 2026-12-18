# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- **`opentelemetry-api` and `opentelemetry-sdk` requirement relaxed to `~=1.44`.** The `>=1.45.2`
  floor introduced in 1.1.0 made `sap-aegis` impossible to install alongside packages that cap
  OpenTelemetry below 1.45, such as `sap-cloud-sdk`. Aegis only creates spans and never parses
  `traceparent` or `tracestate` headers, so the advisories that motivated the floor do not apply to
  it. The lockfile still pins patched versions for development and CI.

## [1.1.0] - 2026-12-15

### Added

- **`ScopeCheck`** detection validator. Rejects requests outside the skills declared on an A2A
  Agent Card. An injected `aegis.model_clients.LLMClient` judges intent semantically (the model,
  credentials and temperature live on the client); with no client, a deterministic keyword matcher
  decides. A failed model call (`ModelClientError`) fails the check with `MODEL_UNAVAILABLE`; it
  never falls back to keywords. Options belong to one mode and are rejected in the other, and
  thresholds are range-checked at construction. `normalize=True` (keyword mode only, off by default)
  folds cosmetic changes such as full-width or zero-width characters before matching; in LLM mode
  the model reads the request as written. Conversation history comes
  from `GuardMetadata.conversation_history`, and the request and history are fenced in the prompt
  with fence tags escaped in the text. Fails with `OUT_OF_SCOPE`, `AMBIGUOUS_REQUEST`, `NO_SKILLS_DEFINED`,
  `INVALID_SKILL_ID`, or `MODEL_UNAVAILABLE`; the model's reasoning stays in `details`, not in
  `error_message`.

- **Model-backed clients (`aegis.model_clients`)**: the seam a future model-backed
  validator will depend on. A validator declares an `LLMClient` and the application injects a
  configured client, keeping provider SDKs, API keys, and wire formats out of validator and
  engine code.
  - **`LLMClient`** protocol (`name` + `async complete(messages, *, schema=None)`), with
    `Message`. Model, credentials, and parameters are fixed on the client at construction;
    `complete` carries only the messages and an optional object-root JSON schema, whose result
    is parsed and validated locally into a `dict`. The schema is validated under its declared
    `$schema` dialect (Draft 4 through 2020-12; unsupported dialects are rejected), and parsing
    rejects non-finite numbers, over-deep nesting, and remote `$ref` resolution.
  - **`OpenAICompatibleLLMClient`** for any OpenAI-chat-compatible endpoint, built on `httpx`
    (now a core dependency). Disables ambient proxy routing by default (`trust_env=False`),
    makes OpenAI strict schemas opt-in (`strict_schema`), supports an injected
    `httpx.AsyncClient`, and owns and closes the one it creates.
  - **`SAPAICoreOrchestrationLLMClient`** for SAP AI Core orchestration, via the new optional
    `sap-ai-core` extra (`sap-ai-sdk-gen>=7.5.0`, the tested floor). The SDK is imported lazily
    at construction (a missing extra fails fast with an install hint); the orchestration service
    is built on first use, on a worker thread so its synchronous auth and deployment discovery do
    not block the event loop, and reused; and `proxy_client` / `deployment_id` can be injected to
    isolate credential scope. Recognized operational failures (provider errors, transport faults,
    malformed responses, and the SDK's credential/config errors) become `ModelClientError`, while
    an unexpected programming error propagates. Provides `aclose()` to release the SDK HTTP pools.
  - **`ModelClientError`** with a provider-neutral `ModelErrorReason` (`TIMEOUT`, `RATE_LIMIT`,
    `UNAVAILABLE`, `ACCESS_DENIED`, `REFUSED_OR_FILTERED`, `INVALID_RESPONSE`,
    `UNSUPPORTED_REQUEST`). `ACCESS_DENIED` marks a credential or permission failure (for
    example HTTP 401 or 403) that a retry will not fix, kept distinct from a recoverable
    `UNAVAILABLE` outage. A client
    reports an unavailable, filtered, or malformed outcome as a raised `ModelClientError` rather
    than returning it as text; a malformed call raises `ValueError`. (How a future validator
    turns that into a validation failure, and how the application enforces it, is defined when
    those validators ship.)
- **`OutputFormatCheck`** — deterministic, detect-only output validator that rejects agent
  output which is not valid JSON or does not conform to a configured JSON Schema (draft 2020-12).
  No LLM: it checks structure, not meaning. On failure it reports which field failed and which
  schema rule it broke (e.g. `age: expected type 'number'`) so the agent can be re-prompted to
  fix it, without ever including the field's actual value. Returns `INVALID_JSON` or
  `SCHEMA_VIOLATION`.

- **`ComplianceCheck` detection validator** (`aegis.validators.detection`): rejects text that
  violates an operator-declared content policy. A policy is an ordered list of rules, each with a
  stable id: `LiteralRule` (words or phrases), `PatternRule` (Python regular expressions), and
  `TopicRule` (natural-language definitions judged by an injected `LLMClient`). Rule types and
  `Severity` are imported from `aegis.validators.detection.compliance_check`.
  - Deterministic rules run first; topic rules go to the judge in one call only when no
    deterministic rule matched, and nothing the judge says overrides a deterministic hit.
  - Opt-in normalization (`normalize=True`), opt-in obfuscation folding (`br1b3` and
    `b.r.i.b.e` match `bribe`), and opt-in, per-rule fuzzy matching with a conservative edit
    budget for terms of 6 to 64 characters and up to 4 words, reported under its own
    `COMPLIANCE_RULE_SUSPECTED` code.
  - Fails closed: unsupported or ill-formed input, oversized input, model failures, unusable
    replies, and undecided verdicts each have their own `COMPLIANCE_*` code. Results carry rule
    ids, counts, and categorical reasons only, never the text or the policy text.
  - No built-in policy or word list, and no new dependency. Importing it loads no model-client
    stack until a topic rule is configured.
- **`NormalizationConfig.fold_obfuscation`**: a new opt-in normalization strategy (off in every
  preset) that joins spaced-out letters and maps look-alike digits and symbols to letters in
  tokens that hold a letter, so plain numbers stay unchanged. It is meant for matching configured
  terms; enabling it on `Guard(normalize=...)` would rewrite tokens such as `mp3` for every
  validator in that guard.

### Changed

- **`ContentFilter` now shares its matching code with `ComplianceCheck`.** Its behavior, error
  codes, and details are unchanged.
- **`httpx` is now a core dependency** (it was previously only transitive via `a2a-sdk`), so the
  OpenAI-compatible client works with a plain `pip install sap-aegis`.
- **`jsonschema` floor raised to `>=4.18`** for the `referencing`-based registry, so
  structured-output validation resolves references in memory and never fetches a remote `$ref`.
- **`opentelemetry-api` and `opentelemetry-sdk` floors raised to `>=1.45.2`**, the first release that
  fixes the `traceparent` and `tracestate` parsing advisories. Installs that pin an older
  OpenTelemetry will need to upgrade it.

## [1.0.0] - 2026-10-27

First public release. `aegis` is a deterministic guardrail engine for AI systems: a
`Guard` / `MutationGuard` core with a fluent `.use()` API, an A2A wrapper layer, optional
Unicode normalization, OpenTelemetry tracing, eight stdlib-only detection validators,
and one `nh3`-powered mutation validator.

### Core

- **`Guard` / `MutationGuard`** — view-based validation engine. `Guard.validate` /
  `MutationGuard.validate` take a `value: str | ContentView` (a string becomes a single
  text item). Validators implement `validate(view: ContentView, metadata=None)` — call
  `view.render()` for the flattened text or iterate `view.items`. A `MutationValidator` is a
  superset of `Validator` and can run detect-only under `Guard`.
- **Result types** — `PassedResult` and `FailedResult`, each carrying a `details` mapping.
  Failure `details` carry only safe summaries, never the raw input.
- **Mutation path** — `MutationValidator` adds
  `mutate(view, metadata=None, validation_failure=None) -> list[ItemEdit]`. `MutationGuard`
  applies the edits and rebuilds the view, so item cardinality and order are guaranteed by
  the engine. `MutationGuardResult` carries a single `output` that mirrors the input type
  (`str` or `ContentView`). Public
  types: `ContentView`, `ContentItem`, `ContentType`, `ItemEdit`, `MutationError`.
- **`GuardMetadata` dataclass** with fields `system`, `tools`, and `conversation_history`.
- **Empty guard raises** — `Guard.validate` / `MutationGuard.validate` raise `RuntimeError`
  when no validators are registered; register at least one via `.use()`.
- **Flexible `on_fail` handling** — `LOG`, `EXCEPTION`, `NOOP`, or a custom callable.
- **Shared text normalization (`aegis.NormalizationConfig`)** — one `normalize()` function
  plus a `NormalizationConfig` dataclass of per-strategy toggles (Unicode form, strip
  variation selectors, strip format characters, collapse whitespace, map homoglyphs,
  case-fold), used by both the engine and the detection validators. `Guard(normalize=...)`
  accepts a `bool` or an explicit `NormalizationConfig`. Pure-ASCII input skips the
  non-ASCII passes for speed.
- **OpenTelemetry tracing** — integrated, and a no-op when no exporter is configured.

### A2A wrapper

- **`GuardedAgentExecutor` / `GuardedEventQueue`** — stage `build_view` → `validate` →
  `apply_view` on input and output. A2A parts ↔ view conversion lives in
  `aegis.a2a._utils`. Non-text parts (`DataPart`, `FilePart`) are preserved in place; a
  partless message is a no-op. The engine itself is A2A-agnostic.

### Detection validators (stdlib-only, detect-only)

- **`PromptLeakageCheck`** — rejects output reproducing the system prompt, configured
  sensitive fragments, or canary tokens (OWASP `LLM07:2025`). Exact and opt-in normalized
  substring matching, optional `difflib` fuzzy matching, optional `GuardMetadata.system`
  protection, and a `max_input_chars` valve.
- **`ContentFilter`** — rejects text containing any configured blocked term or phrase.
  Word-boundary matching by default (avoids the Scunthorpe problem) with an opt-in substring
  mode; optional normalization; opaque term-index reporting by default.
- **`XssDetector`** — flags known XSS vectors (CWE-79): HTML tags, dangerous URI schemes,
  legacy CSS `expression()`, and DOM write-sinks. Scans `view.render()`; decodes obfuscation
  to a fixed point. Toggleable `strip_invisible_chars` / `decode_obfuscation` and a
  `max_input_chars` valve.
- **`SqlInjectionDetector`** — flags known SQL-injection constructs (CWE-89): `UNION SELECT`,
  stacked queries, equal-operand tautologies, SQL comments, and time-based blind probes.
  High-signal, linear (no ReDoS surface). Scans `view.render()`; decodes obfuscation.
- **`FormulaInjectionDetector`** — flags input that would begin a spreadsheet formula on CSV
  import (CWE-1236). Scans each `ContentItem` as one cell candidate; skips leading padding and
  one structural quote; names high-impact DDE/HYPERLINK shapes via `formula_shape`.
- **`XxeDetector`** — flags XML External Entity constructs (CWE-611): external entities,
  external/inline DTDs, parameter/general-entity declarations, and XInclude. DTD handling is
  capability-based (`flag_bare_doctype` for reject-all). Scans `view.render()`; masks inert
  comment/CDATA/PI regions; decodes obfuscation.
- **`LengthValidator`** — min/max text length validation.
- **`SizeValidator`** — byte-size validation against a configurable limit.

### Mutation validators

- **`HtmlSanitizer`** — detect-and-fix sanitizer reducing HTML to a safe, allowlisted subset
  (XSS / mutation-XSS defense), powered by `nh3` (Rust `ammonia`/`html5ever`), so it resists
  syntactic obfuscation. `validate` flags parts differing from their sanitized form with
  `DISALLOWED_HTML`; `mutate` returns the sanitized form per changed part. Safe defaults
  (HTML-only, URL schemes tightened to `{http, https, mailto}`, inline CSS disabled) with
  widening knobs. Runs under `MutationGuard`, or `Guard` for detect-only.
