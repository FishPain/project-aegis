"""Unit tests for ``OpenAICompatibleLLMClient``, driven through an httpx MockTransport.

The MockTransport lets every test exercise the real request-building, response-reading,
error-mapping, and structured-output paths without a network or a live model.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from aegis.model_clients import ModelClientError, ModelErrorReason, OpenAICompatibleLLMClient

_MESSAGES = [{"role": "user", "content": "hello"}]
_OBJECT_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


def _chat_payload(content, finish_reason="stop"):
    return {"choices": [{"finish_reason": finish_reason, "message": {"role": "assistant", "content": content}}]}


def _make_client(handler, **kwargs):
    """Build a client wired to a MockTransport handler (the transport opens no sockets)."""
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatibleLLMClient(
        base_url="https://api.test/v1",
        model="test-model",
        http_client=http_client,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Construction validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_url": "", "model": "m"},
        {"base_url": "not-a-url", "model": "m"},
        {"base_url": "ftp://example.com", "model": "m"},
        {"base_url": "https://example.com/v1?key=secret", "model": "m"},
        {"base_url": "https://example.com/v1#frag", "model": "m"},
        {"base_url": "https://x", "model": ""},
        {"base_url": "https://x", "model": "m", "request_timeout_seconds": 0},
        {"base_url": "https://x", "model": "m", "request_timeout_seconds": -1},
        {"base_url": "https://x", "model": "m", "request_timeout_seconds": float("nan")},
    ],
)
def test_invalid_construction_rejected(kwargs):
    with pytest.raises(ValueError):
        OpenAICompatibleLLMClient(**kwargs)


def test_owned_client_disables_ambient_proxy_by_default():
    client = OpenAICompatibleLLMClient(base_url="https://api.test/v1", model="m")
    # trust_env=False keeps an ambient HTTP_PROXY / ALL_PROXY from silently rerouting a
    # request, which matters most for a local-only endpoint.
    assert client._http_client.trust_env is False  # noqa: SLF001


def test_owned_client_can_opt_into_ambient_proxy():
    client = OpenAICompatibleLLMClient(base_url="https://api.test/v1", model="m", trust_env=True)
    assert client._http_client.trust_env is True  # noqa: SLF001


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


async def test_text_completion_returns_content():
    client = _make_client(lambda request: httpx.Response(200, json=_chat_payload("the answer")))
    assert await client.complete(_MESSAGES) == "the answer"


async def test_schema_completion_returns_validated_dict():
    client = _make_client(lambda request: httpx.Response(200, json=_chat_payload('{"ok": true}')))
    assert await client.complete(_MESSAGES, schema=_OBJECT_SCHEMA) == {"ok": True}


async def test_schema_completion_tolerates_json_code_fence():
    client = _make_client(lambda request: httpx.Response(200, json=_chat_payload('```json\n{"ok": false}\n```')))
    assert await client.complete(_MESSAGES, schema=_OBJECT_SCHEMA) == {"ok": False}


async def test_request_body_and_auth_header():
    captured: dict = {}

    def handler(request):
        captured["authorization"] = request.headers.get("authorization")
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_chat_payload('{"ok": true}'))

    client = _make_client(handler, api_key="secret-key", temperature=0.2, max_output_tokens=64)
    await client.complete(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        schema=_OBJECT_SCHEMA,
    )

    assert captured["authorization"] == "Bearer secret-key"
    assert captured["url"] == "https://api.test/v1/chat/completions"
    body = captured["body"]
    assert body["model"] == "test-model"
    assert body["temperature"] == 0.2
    assert body["max_tokens"] == 64
    assert body["messages"] == [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == _OBJECT_SCHEMA
    # strict is opt-in: not sent unless strict_schema=True, since the strict profile adds
    # requirements a plain schema may not meet and the reply is validated locally anyway.
    assert "strict" not in body["response_format"]["json_schema"]


async def test_strict_schema_flag_is_sent_when_enabled():
    captured: dict = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_chat_payload('{"ok": true}'))

    client = _make_client(handler, strict_schema=True)
    await client.complete(_MESSAGES, schema=_OBJECT_SCHEMA)
    assert captured["body"]["response_format"]["json_schema"]["strict"] is True


async def test_invalid_schema_makes_no_http_call():
    calls = {"count": 0}

    def handler(request):
        calls["count"] += 1
        return httpx.Response(200, json=_chat_payload("x"))

    client = _make_client(handler)
    with pytest.raises(ValueError):
        await client.complete(_MESSAGES, schema={"type": "object", "properties": {"x": {"type": "nope"}}})
    assert calls["count"] == 0


# ---------------------------------------------------------------------------
# Caller-error validation (ValueError, never ModelClientError)
# ---------------------------------------------------------------------------


async def test_unsupported_role_raises_value_error():
    client = _make_client(lambda request: httpx.Response(200, json=_chat_payload("x")))
    with pytest.raises(ValueError):
        await client.complete([{"role": "robot", "content": "x"}])


async def test_non_object_schema_raises_value_error():
    client = _make_client(lambda request: httpx.Response(200, json=_chat_payload("x")))
    with pytest.raises(ValueError):
        await client.complete(_MESSAGES, schema={"type": "array"})


# ---------------------------------------------------------------------------
# Error mapping (fail closed)
# ---------------------------------------------------------------------------


async def test_httpx_timeout_maps_to_timeout():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    client = _make_client(handler)
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.TIMEOUT


async def test_deadline_exceeded_maps_to_timeout():
    async def slow_handler(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json=_chat_payload("late"))

    client = _make_client(slow_handler, request_timeout_seconds=0.01)
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.TIMEOUT


async def test_rate_limited_maps_to_rate_limit():
    client = _make_client(lambda request: httpx.Response(429, json={"error": "slow down"}))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.RATE_LIMIT


async def test_server_error_maps_to_unavailable():
    client = _make_client(lambda request: httpx.Response(503, text="unavailable"))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNAVAILABLE


@pytest.mark.parametrize("status", [401, 403])
async def test_access_denied_status_maps_to_access_denied(status):
    # A 401/403 is a credential or permission problem a retry will not fix, so it is
    # reported as ACCESS_DENIED rather than lumped in with a transient outage. The
    # response body is not echoed into the message.
    client = _make_client(lambda request: httpx.Response(status, text="forbidden detail"))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.ACCESS_DENIED
    assert "forbidden detail" not in info.value.message


async def test_transport_error_maps_to_unavailable():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    client = _make_client(handler)
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNAVAILABLE


def _client_with_raise_for_status_hook(status):
    """A client whose injected http_client raises for an error status in a response hook.

    This mirrors an application that wires ``raise_for_status`` as an httpx event hook, so
    an error status reaches the client as an httpx.HTTPStatusError before the body is read,
    rather than through _read_payload.
    """

    async def raise_for_status_hook(response):
        response.raise_for_status()

    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, text="detail")),
        event_hooks={"response": [raise_for_status_hook]},
    )
    return OpenAICompatibleLLMClient(base_url="https://api.test/v1", model="test-model", http_client=http_client)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, ModelErrorReason.ACCESS_DENIED),
        (403, ModelErrorReason.ACCESS_DENIED),
        (429, ModelErrorReason.RATE_LIMIT),
        (503, ModelErrorReason.UNAVAILABLE),
        # raise_for_status() also fires for an unfollowed 3xx, which the status mapping does
        # not special-case; it must fall back to UNAVAILABLE rather than crash on a None.
        (307, ModelErrorReason.UNAVAILABLE),
    ],
)
async def test_response_hook_status_error_uses_the_same_status_mapping(status, expected):
    # A status error raised by a response hook must map by status, not collapse into a
    # generic transport failure: a hook-raised 401/403 is still ACCESS_DENIED.
    client = _client_with_raise_for_status_hook(status)
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is expected


async def test_content_filter_maps_to_refused_or_filtered():
    client = _make_client(lambda request: httpx.Response(200, json=_chat_payload("", finish_reason="content_filter")))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.REFUSED_OR_FILTERED


async def test_explicit_refusal_maps_to_refused_or_filtered():
    payload = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "refusal": "I can't help."}}]}
    client = _make_client(lambda request: httpx.Response(200, json=payload))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.REFUSED_OR_FILTERED


async def test_tool_call_maps_to_unsupported_request():
    message = {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function"}]}
    payload = {"choices": [{"finish_reason": "tool_calls", "message": message}]}
    client = _make_client(lambda request: httpx.Response(200, json=payload))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNSUPPORTED_REQUEST


@pytest.mark.parametrize("empty_content", ["", "   ", "\n\t"])
async def test_empty_or_whitespace_content_maps_to_invalid_response(empty_content):
    client = _make_client(lambda request: httpx.Response(200, json=_chat_payload(empty_content)))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.INVALID_RESPONSE


async def test_truncated_response_maps_to_invalid_response():
    client = _make_client(lambda request: httpx.Response(200, json=_chat_payload("partial", finish_reason="length")))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.INVALID_RESPONSE


async def test_no_choices_maps_to_invalid_response():
    client = _make_client(lambda request: httpx.Response(200, json={"choices": []}))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.INVALID_RESPONSE


async def test_non_json_body_maps_to_invalid_response():
    client = _make_client(lambda request: httpx.Response(200, text="not json at all"))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.INVALID_RESPONSE


async def test_schema_mismatch_maps_to_invalid_response():
    # Valid JSON object, but it violates the schema (ok must be a boolean).
    client = _make_client(lambda request: httpx.Response(200, json=_chat_payload('{"ok": "yes"}')))
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES, schema=_OBJECT_SCHEMA)
    assert info.value.reason is ModelErrorReason.INVALID_RESPONSE


async def test_cancellation_is_not_swallowed():
    async def cancelling_handler(request):
        raise asyncio.CancelledError

    client = _make_client(cancelling_handler)
    with pytest.raises(asyncio.CancelledError):
        await client.complete(_MESSAGES)


# ---------------------------------------------------------------------------
# Client lifecycle / ownership
# ---------------------------------------------------------------------------


async def test_owned_http_client_is_closed_by_aclose():
    client = OpenAICompatibleLLMClient(base_url="https://api.test/v1", model="m")
    assert client._owns_http_client is True  # noqa: SLF001
    await client.aclose()
    assert client._http_client.is_closed is True  # noqa: SLF001


async def test_injected_http_client_is_left_open_by_aclose():
    injected = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    client = OpenAICompatibleLLMClient(base_url="https://api.test/v1", model="m", http_client=injected)
    await client.aclose()
    # The caller owns an injected client, so it stays usable afterward.
    assert injected.is_closed is False
    await injected.aclose()
