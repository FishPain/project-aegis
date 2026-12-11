# Model-backed clients

This page is for wiring an `aegis` validator to an external model. It explains the
`LLMClient` seam, the two clients that ship today, and how model failures are reported.

Most built-in validators are deterministic: plain Python, no network. A validator may instead
want a model's judgement (for example `ScopeCheck`, or a future compliance check).
Rather than let each such validator reach a provider directly, `aegis` puts a small seam in
between: the validator depends only on the `LLMClient` protocol, and your application builds
a concrete client and injects it. Provider SDKs, API keys, and wire formats stay out of
validator and engine code.

## The `LLMClient` seam

`LLMClient` is a structural protocol with two members: a `name` and an `async complete`.

```python
from aegis.model_clients import LLMClient, Message

async def summarise(client: LLMClient) -> str:
    messages: list[Message] = [
        {"role": "system", "content": "You are concise."},
        {"role": "user", "content": "Summarise the quarter in one sentence."},
    ]
    return await client.complete(messages)
```

Two rules shape the contract:

1. **Configuration lives on the client, fixed at construction.** The model, credentials,
   temperature, token limits, and the request deadline are all set when you build the client.
2. **`complete` carries only semantic content.** It takes the chat `messages` and an optional
   `schema`, and nothing else. There is no per-call tuning and no `**kwargs`, so the same call
   behaves the same whichever client is wired in.

### Structured output

Pass a JSON-Schema object as `schema` to ask for a structured reply. The client asks the model
for JSON, parses it, and validates it against the schema locally before returning a `dict`. Only
object-root schemas are supported.

```python
schema = {
    "type": "object",
    "properties": {"on_topic": {"type": "boolean"}},
    "required": ["on_topic"],
}
verdict = await client.complete(messages, schema=schema)  # -> dict, validated locally
```

A reply that merely parses as JSON is not accepted on its own: it is validated against the schema
and rejected if it does not satisfy it, never coerced into shape. Parsing also rejects non-finite
numbers (`NaN`, `Infinity`), over-deep nesting, and remote `$ref` resolution (references resolve
against an in-memory registry only, never over the network). The schema itself is checked for
validity at the call boundary, before any request is sent. A schema may declare its dialect with
`$schema` (Draft 4, 6, 7, 2019-09, or 2020-12) and is validated under that dialect; one with no
`$schema` uses Draft 2020-12, and one declaring an unsupported dialect is rejected.

The OpenAI-compatible client sends OpenAI's `response_format.strict` flag only when you pass
`strict_schema=True`. It is off by default because the strict profile adds requirements (every
property in `required`, `additionalProperties: false`) that a plain schema may not meet, and the
reply is validated locally either way. Turn it on only for a schema written to that profile.

## The two clients

| Client | Reaches | Dependency |
|---|---|---|
| `OpenAICompatibleLLMClient` | Any endpoint speaking the OpenAI `POST /chat/completions` shape | `httpx` (in core) |
| `SAPAICoreOrchestrationLLMClient` | SAP AI Core orchestration | the `sap-ai-core` extra |

### `OpenAICompatibleLLMClient`

```python
from aegis.model_clients import OpenAICompatibleLLMClient

client = OpenAICompatibleLLMClient(
    base_url="https://api.example.com/v1",
    model="your-model",
    api_key="...",            # omit for an endpoint that needs no key
    temperature=0.0,
    request_timeout_seconds=30.0,
)
try:
    answer = await client.complete(messages)
finally:
    await client.aclose()     # closes the HTTP client this client created
```

"OpenAI-compatible" names a tested wire profile (chat-completions, plus the `response_format`
JSON-schema structured-output profile), not a certification. Test each endpoint against the model
it will use. You may inject your own `httpx.AsyncClient` with `http_client=...`; when you do, you
own its lifecycle and routing, and `aclose()` leaves it open.

The client it creates for itself sets `trust_env=False`, so an ambient `HTTP_PROXY` / `ALL_PROXY`
does not silently reroute a request. This matters most for a local-only endpoint, where the
messages must not leave the host. To honor proxy environment variables, pass `trust_env=True`, or
inject your own `http_client` configured as you need.

### `SAPAICoreOrchestrationLLMClient`

```python
from aegis.model_clients import SAPAICoreOrchestrationLLMClient

client = SAPAICoreOrchestrationLLMClient(model="your-ai-core-model")
try:
    answer = await client.complete(messages)
finally:
    await client.aclose()     # releases the SDK HTTP pools
```

Install the extra first:

```bash
pip install 'sap-aegis[sap-ai-core]'
```

Credentials are resolved by the underlying SDK from the environment (the `AICORE_*` variables)
or another supported SDK credential source, so the client never reads or holds a key. The SDK is
imported when you construct the client, so a missing extra fails immediately with an install hint.
The orchestration service itself (its token fetch and deployment lookup) is created on the first
`complete` call and then reused for the life of the client.

By default the SDK resolves credentials from the environment and reuses one cached proxy client
across every `SAPAICoreOrchestrationLLMClient` built without an explicit `proxy_client`, so those clients
share a single credential scope. To give a client its own scope (for example a second tenant in the
same process), pass a configured `proxy_client`, and a `deployment_id` where you need to target a
specific deployment. An injected `proxy_client` is owned by the caller and is left open by
`aclose()`.

## Closing the client

A client holds an HTTP connection pool, so you must close it with `await client.aclose()` when
you are done. There is no `async with` support and no automatic cleanup: Python does not
reliably release async resources on garbage collection, so if you never call `aclose()` the
connections leak. The design is that the
application owns the client's lifecycle, so build it once, inject it into your validators, and
close it once when the application stops, not per request.

```python
client = OpenAICompatibleLLMClient(base_url="https://api.example.com/v1", model="your-model", api_key="...")
try:
    # ... use the client for the life of the application ...
    answer = await client.complete(messages)
finally:
    await client.aclose()
```

In a long-running service, build the client in your startup hook and call `await client.aclose()`
in the shutdown hook instead of wrapping a single call. `aclose()` is idempotent and safe to call
before the first completion. It closes only what the client created: an `http_client` or
`proxy_client` you injected is yours to close.

## How failures are reported

A model call is network I/O, so it can time out, be rate-limited, or return something unusable.
When a call does not yield a usable answer, `complete` raises `ModelClientError` with a
provider-neutral `reason`:

| `ModelErrorReason` | When |
|---|---|
| `TIMEOUT` | The call exceeded the client's deadline |
| `RATE_LIMIT` | The provider returned a rate-limit signal (HTTP 429) |
| `UNAVAILABLE` | A transport error or a 5xx: the provider could not be reached or had an outage |
| `ACCESS_DENIED` | A credential or permission failure (for example HTTP 401 or 403), which a retry will not fix |
| `REFUSED_OR_FILTERED` | The provider filtered or declined to answer (not proof of a policy violation) |
| `INVALID_RESPONSE` | The reply was missing, truncated, or did not satisfy the schema |
| `UNSUPPORTED_REQUEST` | The client cannot serve the request as asked |

When you branch on `reason`, keep a default (or re-raise) for any reason you do not handle, rather
than matching every member, so a reason added in a later release does not slip past your handler.

```python
from aegis.model_clients import ModelClientError, ModelErrorReason

try:
    verdict = await client.complete(messages, schema=schema)
except ModelClientError as error:
    if error.reason is ModelErrorReason.RATE_LIMIT:
        ...  # back off and retry at the application layer
    elif error.reason is ModelErrorReason.ACCESS_DENIED:
        ...  # a human must fix the credential; retrying will not help
    raise
```

A malformed call (empty `messages`, an unsupported role, a non-object schema) is a caller error
and raises `ValueError` instead, keeping a programming bug distinct from a model outage. The
original provider error is always chained as the cause for debugging, while the exception message
stays free of raw provider payloads, which can carry sensitive content.
