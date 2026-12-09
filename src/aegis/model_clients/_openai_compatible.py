"""The OpenAI-chat-compatible model client, built directly on httpx.

Backs :class:`~aegis.model_clients.LLMClient` for any endpoint that implements the
OpenAI ``POST /chat/completions`` shape. It owns its request and response handling
directly (no provider SDK) so the error, deadline, and structured-output behavior
match the model-client contract exactly.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any, overload
from urllib.parse import urlsplit

import httpx

from aegis.model_clients._common import (
    ensure_object_schema,
    parse_structured_response,
    validate_messages,
)
from aegis.model_clients._contracts import Message
from aegis.model_clients._errors import ModelClientError, ModelErrorReason

_CHAT_COMPLETIONS_PATH = "/chat/completions"
_RATE_LIMITED_STATUS = 429
# 401 Unauthorized and 403 Forbidden: a bad credential or insufficient permission. These
# are reported as ACCESS_DENIED rather than UNAVAILABLE, because a retry will not fix them.
_ACCESS_DENIED_STATUSES = frozenset({401, 403})


def _build_completions_url(base_url: str) -> str:
    """Validate ``base_url`` and return the absolute chat-completions URL, or raise ValueError.

    The completions path is appended to ``base_url``, so a query or fragment on it would
    end up in the wrong place (the path would land inside the query string). Require a
    plain ``http(s)`` URL with a host and no query or fragment, and reject anything else
    at construction rather than send a malformed request later.
    """
    if not base_url or not base_url.strip():
        raise ValueError("base_url must be a non-empty URL.")
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("base_url must be an http(s) URL with a host, for example https://api.example.com/v1.")
    if parts.query or parts.fragment:
        raise ValueError("base_url must not contain a query string or fragment.")
    return base_url.rstrip("/") + _CHAT_COMPLETIONS_PATH


def _model_error_for_status(status_code: int) -> ModelClientError | None:
    """Map an HTTP error status to a ModelClientError, or None for a success status.

    Shared by the normal response path (``_read_payload``) and the error path in
    ``complete`` where an injected client's response hook calls ``raise_for_status`` and
    an ``httpx.HTTPStatusError`` reaches us before the body is read. Both must classify a
    401/403 as ACCESS_DENIED, a 429 as RATE_LIMIT, and any other 4xx/5xx as an outage, so
    the mapping lives in one place. The status code is the only provider detail in the
    message; the response body is never echoed.
    """
    if status_code == _RATE_LIMITED_STATUS:
        return ModelClientError(
            reason=ModelErrorReason.RATE_LIMIT,
            message="The model endpoint rate-limited the request.",
        )
    if status_code in _ACCESS_DENIED_STATUSES:
        return ModelClientError(
            reason=ModelErrorReason.ACCESS_DENIED,
            message=f"The model endpoint denied access (HTTP {status_code}).",
        )
    if status_code >= 400:
        return ModelClientError(
            reason=ModelErrorReason.UNAVAILABLE,
            message=f"The model endpoint returned HTTP {status_code}.",
        )
    return None


class OpenAICompatibleLLMClient:
    """An :class:`~aegis.model_clients.LLMClient` for an OpenAI-chat-compatible HTTP endpoint.

    Works against any endpoint that implements the OpenAI ``POST /chat/completions``
    shape, optionally with the ``response_format`` JSON-schema structured-output
    profile. "OpenAI-compatible" names a tested wire profile, not a certification: an
    endpoint that diverges from that profile may not work, so each deployment should be
    tested against the model it will use.

    All model configuration lives on the client and is fixed at construction. The
    application chooses the endpoint, model, and parameters; :meth:`complete` then
    carries only the chat messages and an optional schema.

    Args:
        base_url: Root URL of the API (for example ``https://api.example.com/v1``);
            ``/chat/completions`` is appended to it.
        model: The model identifier to request.
        api_key: Sent as an ``Authorization: Bearer`` header when set. Omit it for an
            endpoint that needs no key, such as a trusted local server.
        name: A stable, human-readable client identifier, used only for telemetry. Not
            the model id.
        temperature: Sampling temperature forwarded to the model when set.
        max_output_tokens: Upper bound on generated tokens, sent as ``max_tokens`` when set.
        request_timeout_seconds: Total deadline for one :meth:`complete` call, covering
            the request, the response read, and local parsing. Must be positive.
        default_headers: Extra headers merged into every request, for example a gateway
            tenant header.
        strict_schema: When ``True`` and a schema is given, send OpenAI's
            ``response_format.strict`` flag. Off by default because the strict profile
            adds requirements (every property in ``required``, ``additionalProperties:
            false``) that a plain schema may not meet, and the reply is validated locally
            regardless. Turn it on only for a schema written to the strict profile.
        trust_env: Passed to the owned ``httpx.AsyncClient``. Off by default so an ambient
            ``HTTP_PROXY`` / ``ALL_PROXY`` (or a ``NETRC``) never silently reroutes a
            request, which matters most for a local-only model endpoint where the messages
            must not leave the host. Set it ``True`` to honor proxy environment variables,
            or inject your own ``http_client`` to control routing. Ignored when
            ``http_client`` is injected (the caller owns that client's routing and TLS).
        http_client: An existing ``httpx.AsyncClient`` to reuse. When given, the caller
            owns its lifecycle and routing, and :meth:`aclose` leaves it open. When
            omitted, this client creates and owns one; creating it opens no connection, so
            construction stays free of network I/O.

    Raises:
        ValueError: If ``base_url`` is empty or is not an ``http(s)`` URL (a query or
            fragment is rejected, since the completions path is appended to it), if
            ``model`` is empty, or if ``request_timeout_seconds`` is not positive.
    """

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        name: str = "openai-compatible",
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        request_timeout_seconds: float = 30.0,
        default_headers: Mapping[str, str] | None = None,
        strict_schema: bool = False,
        trust_env: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._completions_url = _build_completions_url(base_url)
        if not model or not model.strip():
            raise ValueError("model must be a non-empty model identifier.")
        # "not (x > 0)" rather than "x <= 0" so a NaN deadline is rejected too.
        if not (request_timeout_seconds > 0):
            raise ValueError("request_timeout_seconds must be positive.")

        self._name = name
        self._model = model
        self._temperature = temperature
        self._max_output_tokens = max_output_tokens
        self._request_timeout_seconds = request_timeout_seconds
        self._strict_schema = strict_schema

        self._request_headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            self._request_headers["Authorization"] = f"Bearer {api_key}"
        if default_headers:
            self._request_headers.update(default_headers)

        # Reuse an injected client (caller-owned) or create our own (self-owned).
        # _owns_http_client records which, so aclose() closes only what we created and a
        # borrowed client stays usable to its owner afterward. The owned client sets
        # trust_env (default False) so ambient proxy environment variables do not reroute
        # a request without the caller asking for it.
        if http_client is not None:
            self._http_client = http_client
            self._owns_http_client = False
        else:
            self._http_client = httpx.AsyncClient(timeout=request_timeout_seconds, trust_env=trust_env)
            self._owns_http_client = True

    @property
    def name(self) -> str:
        return self._name

    @overload
    async def complete(self, messages: list[Message], *, schema: None = None) -> str: ...
    @overload
    async def complete(self, messages: list[Message], *, schema: dict[str, Any]) -> dict[str, Any]: ...
    async def complete(self, messages: list[Message], *, schema: dict[str, Any] | None = None) -> str | dict[str, Any]:
        """Run one chat-completions call and return its result.

        Returns the model's text (no ``schema``) or a locally validated ``dict`` (with a
        ``schema``). Raises ``ValueError`` for a malformed call (bad messages or schema) and
        ``ModelClientError`` for an operational failure: a timeout, a rate limit (HTTP 429),
        an unreachable endpoint, a refusal or filter, an attempted tool call, or output that
        is empty, truncated, or invalid for the schema.
        """
        validate_messages(messages)
        if schema is not None:
            ensure_object_schema(schema)

        body = self._build_request_body(messages, schema)
        # One attempt, bounded by a single total-call deadline covering the request, the
        # response read, and parsing. There is no retry in this version: a retry owner and
        # backoff would be added deliberately, bounded by this same deadline, not per call.
        try:
            async with asyncio.timeout(self._request_timeout_seconds):
                response = await self._http_client.post(
                    self._completions_url,
                    json=body,
                    headers=self._request_headers,
                )
                payload = self._read_payload(response)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ModelClientError(
                reason=ModelErrorReason.TIMEOUT,
                message=f"The model call exceeded {self._request_timeout_seconds}s.",
            ) from exc
        except httpx.HTTPStatusError as exc:
            # An injected client's response hook may call raise_for_status(), so an error
            # status can reach us as an exception before _read_payload runs. Classify it
            # through the same status mapping (a hook-raised 401/403 is still ACCESS_DENIED,
            # not a generic transport failure). raise_for_status() fires for any non-success
            # status, including an unfollowed 3xx that the mapping does not special-case, so
            # fall back to UNAVAILABLE when the mapping returns None.
            raise (
                _model_error_for_status(exc.response.status_code)
                or ModelClientError(
                    reason=ModelErrorReason.UNAVAILABLE,
                    message="The model endpoint could not be reached.",
                )
            ) from exc
        except httpx.HTTPError as exc:
            # A connection refused, a DNS failure, a read error, and the like: the
            # provider was not reachable or the transport broke. str(exc) can include the
            # URL, so it is kept out of the public message.
            raise ModelClientError(
                reason=ModelErrorReason.UNAVAILABLE,
                message="The model endpoint could not be reached.",
            ) from exc

        # Response interpretation runs after the call so a ModelClientError it raises (a
        # filtered or malformed reply) is never mistaken for a transport failure above.
        return self._result_from_payload(payload, schema)

    # ------------------------------------------------------------------
    # Request / response helpers
    # ------------------------------------------------------------------

    def _build_request_body(self, messages: list[Message], schema: dict[str, Any] | None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self._model,
            "messages": [{"role": message["role"], "content": message["content"]} for message in messages],
        }
        if self._temperature is not None:
            body["temperature"] = self._temperature
        if self._max_output_tokens is not None:
            body["max_tokens"] = self._max_output_tokens
        if schema is not None:
            json_schema: dict[str, Any] = {"name": "response", "schema": schema}
            if self._strict_schema:
                json_schema["strict"] = True
            body["response_format"] = {"type": "json_schema", "json_schema": json_schema}
        return body

    def _read_payload(self, response: httpx.Response) -> dict[str, Any]:
        """Return the parsed JSON body, mapping an error status to a ModelClientError.

        A 429 is a rate-limit signal; a 401 or 403 is an access-denied signal (a bad
        credential or insufficient permission, which a retry will not fix); any other
        non-success status (a 4xx or a 5xx) is reported as an outage. The provider's
        response body is kept out of the error message, since it can carry sensitive
        content.
        """
        status_error = _model_error_for_status(response.status_code)
        if status_error is not None:
            raise status_error
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise ModelClientError(
                reason=ModelErrorReason.INVALID_RESPONSE,
                message="The model endpoint returned a non-JSON response.",
            ) from exc
        if not isinstance(payload, dict):
            raise ModelClientError(
                reason=ModelErrorReason.INVALID_RESPONSE,
                message="The model endpoint returned an unexpected response shape.",
            )
        return payload

    def _result_from_payload(self, payload: dict[str, Any], schema: dict[str, Any] | None) -> str | dict[str, Any]:
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelClientError(
                reason=ModelErrorReason.INVALID_RESPONSE,
                message="The model response contained no choices.",
            )
        choice = choices[0]
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict):
            raise ModelClientError(
                reason=ModelErrorReason.INVALID_RESPONSE,
                message="The model response contained no message.",
            )

        # Check the outcome before trusting any text. A refusal or a filter is not a
        # usable answer, and a tool call is not something this text-only client can honor.
        # These run before structured parsing so valid-looking JSON cannot hide an
        # unsuccessful completion.
        if message.get("refusal"):
            raise ModelClientError(
                reason=ModelErrorReason.REFUSED_OR_FILTERED,
                message="The model refused the request.",
            )
        finish_reason = choice.get("finish_reason")
        if finish_reason == "content_filter":
            raise ModelClientError(
                reason=ModelErrorReason.REFUSED_OR_FILTERED,
                message="The model filtered the response.",
            )
        if message.get("tool_calls") or finish_reason == "tool_calls":
            # This client returns text; a tool call means the model wanted to act, which
            # this contract does not support. Report it rather than return the stray text.
            raise ModelClientError(
                reason=ModelErrorReason.UNSUPPORTED_REQUEST,
                message="The model attempted a tool call, which this client does not support.",
            )
        if finish_reason == "length":
            # A truncated completion is incomplete output, not a usable answer; in schema
            # mode the JSON would be cut off. Fail closed rather than return a partial result.
            raise ModelClientError(
                reason=ModelErrorReason.INVALID_RESPONSE,
                message="The model response was truncated before it finished.",
            )

        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            # Empty or whitespace-only content is not a usable answer even when the finish
            # reason looks successful.
            raise ModelClientError(
                reason=ModelErrorReason.INVALID_RESPONSE,
                message="The model response contained no text content.",
            )

        if schema is None:
            return content
        try:
            return parse_structured_response(content, schema)
        except ValueError as exc:
            raise ModelClientError(
                reason=ModelErrorReason.INVALID_RESPONSE,
                message="The model response did not match the requested schema.",
            ) from exc

    async def aclose(self) -> None:
        """Close the underlying HTTP client if this client created it.

        A client that was injected is owned by the caller and is left open, so it stays
        usable to its owner after this client is done with it.
        """
        if self._owns_http_client:
            await self._http_client.aclose()
