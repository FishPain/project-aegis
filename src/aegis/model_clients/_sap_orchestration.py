"""The SAP AI Core orchestration model client, backed by the gen_ai_hub SDK.

Backs :class:`~aegis.model_clients.LLMClient` through the SAP orchestration service.
The SDK ships in the optional ``sap-ai-core`` extra and is imported lazily, so
``import aegis.model_clients`` never requires it.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import importlib.util
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, overload

import httpx

from aegis.model_clients._common import (
    ensure_object_schema,
    parse_structured_response,
    validate_messages,
)
from aegis.model_clients._contracts import Message
from aegis.model_clients._errors import ModelClientError, ModelErrorReason

_MISSING_SDK_HINT = (
    "SAPAICoreOrchestrationLLMClient needs the 'sap-ai-core' extra. Install it with:\n"
    "    pip install 'sap-aegis[sap-ai-core]'"
)

# 401 Unauthorized and 403 Forbidden: a bad credential or insufficient permission. When
# the SDK surfaces one of these as an httpx status error, it is classified as
# ACCESS_DENIED rather than an outage, because a retry will not fix it.
_ACCESS_DENIED_STATUSES = frozenset({401, 403})


@dataclass(frozen=True)
class _OrchestrationSdk:
    """The gen_ai_hub symbols this client uses, bound once at construction.

    Grouping them in one typed record keeps the lazy import in a single place and gives
    a test one seam to swap the real SDK for fakes (patch ``_import_orchestration_sdk``).
    """

    OrchestrationService: Any
    OrchestrationConfig: Any
    ModuleConfig: Any
    LLMModelDetails: Any
    SystemMessage: Any
    UserMessage: Any
    AssistantMessage: Any
    Template: Any
    PromptTemplatingModuleConfig: Any
    ResponseFormatJsonSchema: Any
    JSONResponseSchema: Any
    # Exception types used to recognize an operational failure (see _operational_reason).
    OrchestrationError: type[Exception]
    OrchestrationErrorList: type[Exception]
    ValidationError: type[Exception]


def _has_access_denied_cause(error: BaseException) -> bool:
    """Return True if ``error`` is, or was caused by, an httpx 401/403 status error.

    SDK 7.5.0 wraps a structured error response in an ``OrchestrationError`` (or
    ``OrchestrationErrorList``) while preserving the underlying ``httpx.HTTPStatusError``
    as the cause, so for a wrapped error the status is only visible by walking the
    ``__cause__`` chain. A direct status error is found on the first step. The chain walk
    is guarded against cycles and is only ever run for an already-recognized operational
    exception (see ``_operational_reason``), so a programming error is never reclassified
    by what happens to be in its cause.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.HTTPStatusError) and current.response.status_code in _ACCESS_DENIED_STATUSES:
            return True
        current = current.__cause__
    return False


def _operational_reason(error: BaseException, sdk: _OrchestrationSdk) -> ModelErrorReason | None:
    """Classify an exception from an SDK call as an operational failure, or return None.

    The SDK reports operational problems (a bad credential or missing config, a provider
    error, a malformed response, a transport fault) through a mix of its own exception
    types, pydantic's ``ValidationError``, httpx errors, and plain ``ValueError`` /
    ``RuntimeError`` / ``KeyError``. Those are mapped to a provider-neutral reason.
    ``None`` means the exception is not a recognized operational failure (for example a
    ``TypeError`` or ``AttributeError`` signalling a programming defect), and the caller
    lets it propagate rather than disguising a bug as an outage.

    Order matters: ``pydantic.ValidationError`` subclasses ``ValueError``, so it is tested
    first to keep a malformed response classified as ``INVALID_RESPONSE``, not
    ``UNAVAILABLE``.
    """
    if isinstance(error, TimeoutError | httpx.TimeoutException):
        return ModelErrorReason.TIMEOUT
    if isinstance(error, sdk.ValidationError):
        return ModelErrorReason.INVALID_RESPONSE
    if isinstance(error, sdk.OrchestrationError | sdk.OrchestrationErrorList | httpx.HTTPError):
        # A 401/403 can arrive directly as a status error or wrapped in an SDK error with
        # the status error kept as the cause; either is a credential or permission problem
        # a retry will not fix, so it is ACCESS_DENIED. Any other provider or transport
        # failure is a (possibly recoverable) outage. The cause is inspected only here, for
        # recognized operational exceptions, so a programming error is never reclassified.
        if _has_access_denied_cause(error):
            return ModelErrorReason.ACCESS_DENIED
        return ModelErrorReason.UNAVAILABLE
    if isinstance(error, ValueError | RuntimeError | KeyError):
        # The SDK's credential, config, and token paths raise these plain builtins for
        # operational failures (confirmed in its proxy layer), so they are treated as an
        # outage rather than allowed to look like a successful call.
        return ModelErrorReason.UNAVAILABLE
    return None


def _call_failure_message(reason: ModelErrorReason, timeout_seconds: float) -> str:
    """Return a short, safe message for an operational failure on the completion call."""
    if reason is ModelErrorReason.TIMEOUT:
        return f"The model call exceeded {timeout_seconds}s."
    if reason is ModelErrorReason.ACCESS_DENIED:
        return "SAP AI Core denied access to the request."
    if reason is ModelErrorReason.INVALID_RESPONSE:
        return "The SAP AI Core orchestration response was malformed."
    return "The SAP AI Core orchestration call failed."


def _gen_ai_hub_is_installed() -> bool:
    """Report whether the ``gen_ai_hub`` package is importable at all.

    Used to tell "the optional extra is not installed" apart from "it is installed but
    an import failed" (a broken or incompatible install). Only the former should be
    turned into the install hint; the latter must keep its real diagnostic.
    """
    try:
        return importlib.util.find_spec("gen_ai_hub") is not None
    except ModuleNotFoundError:
        return False


def _import_orchestration_sdk() -> _OrchestrationSdk:
    """Import the gen_ai_hub orchestration symbols, or raise an actionable ImportError.

    The SDK is an optional extra, so it is imported here (at construction) and not at
    module import: ``import aegis.model_clients`` must not require it. If the package is
    genuinely absent the error is replaced with the install hint; if it is installed but
    an import still fails (a broken or incompatible SDK) the original ImportError is
    re-raised with its cause, so a real problem is not hidden behind a "please install"
    message.
    """
    # gen_ai_hub ships in the optional 'sap-ai-core' extra, so it is absent in a base
    # install and the type checker cannot resolve it there. The import is guarded below,
    # so a missing package is a handled runtime case, not a type error. These names are
    # the documented public surface of the orchestration V2 package.
    try:
        from gen_ai_hub.orchestration_v2 import (  # pyright: ignore[reportMissingImports]
            AssistantMessage,
            JSONResponseSchema,
            LLMModelDetails,
            ModuleConfig,
            OrchestrationConfig,
            OrchestrationError,
            OrchestrationErrorList,
            OrchestrationService,
            PromptTemplatingModuleConfig,
            ResponseFormatJsonSchema,
            SystemMessage,
            Template,
            UserMessage,
        )

        # pydantic ships with the SDK; a malformed orchestration response surfaces as its
        # ValidationError, which this client maps to INVALID_RESPONSE.
        from pydantic import ValidationError
    except ImportError as exc:
        if not _gen_ai_hub_is_installed():
            raise ImportError(_MISSING_SDK_HINT) from exc
        raise
    return _OrchestrationSdk(
        OrchestrationService=OrchestrationService,
        OrchestrationConfig=OrchestrationConfig,
        ModuleConfig=ModuleConfig,
        LLMModelDetails=LLMModelDetails,
        SystemMessage=SystemMessage,
        UserMessage=UserMessage,
        AssistantMessage=AssistantMessage,
        Template=Template,
        PromptTemplatingModuleConfig=PromptTemplatingModuleConfig,
        ResponseFormatJsonSchema=ResponseFormatJsonSchema,
        JSONResponseSchema=JSONResponseSchema,
        OrchestrationError=OrchestrationError,
        OrchestrationErrorList=OrchestrationErrorList,
        ValidationError=ValidationError,
    )


class SAPAICoreOrchestrationLLMClient:
    """An :class:`~aegis.model_clients.LLMClient` backed by SAP AI Core orchestration.

    Uses the ``gen_ai_hub`` orchestration SDK from the optional ``sap-ai-core`` extra.
    Model configuration lives on the client and is fixed at construction; :meth:`complete`
    carries only the chat messages and an optional schema.

    The SDK is imported at construction, so a missing extra fails fast with an install
    hint. The orchestration service, which performs the OAuth token fetch and deployment
    lookup, is created lazily on the first :meth:`complete` call and then reused for the
    life of this client. The application owns the client's lifecycle; call :meth:`aclose`
    to release the SDK's HTTP pools.

    Credential scope and isolation:
        By default the SDK resolves credentials from the environment (the ``AICORE_*``
        variables or another supported source) and reuses a process-wide cached proxy
        client across every client constructed without an explicit ``proxy_client``.
        Clients built that way therefore share one credential scope and are **not**
        isolated from each other. To give a client its own scope (for example a second
        tenant in the same process), pass a configured ``proxy_client`` and, where needed,
        a ``deployment_id``. An injected ``proxy_client`` is owned by the caller and is
        left open by :meth:`aclose`.

    Deadline:
        ``request_timeout_seconds`` is applied as the SDK call timeout and as an
        ``asyncio`` deadline around the awaited call. The service's first-call setup
        (credential resolution and deployment discovery) is synchronous in the SDK, so it
        is run in a worker thread to keep the event loop responsive, bounded by the SDK
        timeout. A token refresh the SDK performs mid-call still runs briefly on the loop
        and is bounded by the SDK timeout rather than interrupted by the asyncio deadline.

    Message text:
        Message content is passed to the orchestration template. The service interprets
        ``{{?name}}`` sequences in template text as placeholders; this client supplies no
        placeholder values, so avoid that literal syntax in message content until the
        behavior is qualified against a live deployment.

    Args:
        model: The SAP AI Core model name to request.
        name: A stable, human-readable client identifier, used only for telemetry. Not
            the model id.
        model_parameters: Default model parameters forwarded to the SDK, for example
            ``{"max_completion_tokens": 1000}``. Deep-copied at construction so later
            mutation of the caller's mapping cannot change this client's configuration.
        request_timeout_seconds: Deadline for one :meth:`complete` call. Must be positive.
        proxy_client: An explicitly configured ``GenAIHubProxyClient`` to use instead of
            the SDK's cached, environment-resolved default. Supply one to isolate
            credential scope. Owned by the caller; not closed by :meth:`aclose`.
        deployment_id: An explicit orchestration deployment id to target, when the default
            resolution is not what you want.

    Raises:
        ImportError: At construction, if the ``sap-ai-core`` extra is not installed.
        ValueError: If ``model`` is empty or ``request_timeout_seconds`` is not positive.
    """

    def __init__(
        self,
        *,
        model: str,
        name: str = "sap-orchestration",
        model_parameters: Mapping[str, Any] | None = None,
        request_timeout_seconds: float = 30.0,
        proxy_client: Any = None,
        deployment_id: str | None = None,
    ) -> None:
        if not model or not model.strip():
            raise ValueError("model must be a non-empty model identifier.")
        if not (request_timeout_seconds > 0):
            raise ValueError("request_timeout_seconds must be positive.")

        # Import at construction so a missing extra fails here, not on the first call.
        # This does no network I/O and loads no credentials.
        self._sdk = _import_orchestration_sdk()
        self._model = model
        self._name = name
        # Deep-copy so a later change to the caller's mapping (including a nested value
        # such as logit_bias) cannot silently alter this client's fixed configuration.
        self._model_parameters: dict[str, Any] = copy.deepcopy(dict(model_parameters or {}))
        self._request_timeout_seconds = request_timeout_seconds
        self._proxy_client = proxy_client
        self._deployment_id = deployment_id

        # The service is built on first use (see _get_service). The lock serializes a
        # concurrent first use, so validators running under asyncio.gather do not each
        # build one. It is created lazily because an asyncio.Lock binds to the running loop.
        self._service: Any = None
        self._service_lock: asyncio.Lock | None = None

    @property
    def name(self) -> str:
        return self._name

    @overload
    async def complete(self, messages: list[Message], *, schema: None = None) -> str: ...
    @overload
    async def complete(self, messages: list[Message], *, schema: dict[str, Any]) -> dict[str, Any]: ...
    async def complete(self, messages: list[Message], *, schema: dict[str, Any] | None = None) -> str | dict[str, Any]:
        """Run one orchestration completion and return its result.

        Returns the model's text (no ``schema``) or a locally validated ``dict`` (with a
        ``schema``). Raises ``ValueError`` for a malformed call and ``ModelClientError``
        for a recognized operational failure (timeout, transport error, or an
        ``OrchestrationError`` from the SDK). An unexpected error is allowed to propagate
        rather than be relabeled as an outage.
        """
        validate_messages(messages)
        if schema is not None:
            ensure_object_schema(schema)

        config = self._build_config(messages, schema)
        # One attempt, bounded by the asyncio deadline and the SDK call timeout together.
        try:
            async with asyncio.timeout(self._request_timeout_seconds):
                service = await self._get_service()
                response = await service.arun(config=config, timeout=self._request_timeout_seconds)
        except ModelClientError:
            # _get_service already mapped a service-initialization failure; pass it through.
            raise
        except Exception as exc:
            # Normalize a recognized operational failure (timeout, provider error, malformed
            # response, transport fault, or the SDK's plain-builtin credential/config errors)
            # into a ModelClientError. An unrecognized exception (a programming defect such as
            # a TypeError) returns None from _operational_reason and is re-raised, so a bug is
            # not disguised as an outage. asyncio.CancelledError is a BaseException and is never
            # caught here, so cancellation still propagates. The cause is chained for debugging.
            reason = _operational_reason(exc, self._sdk)
            if reason is None:
                raise
            raise ModelClientError(
                reason=reason, message=_call_failure_message(reason, self._request_timeout_seconds)
            ) from exc

        # Response interpretation runs after the call so a ModelClientError it raises (a
        # filtered or malformed reply) is never remapped to a transport failure above.
        return self._result_from_response(response, schema)

    # ------------------------------------------------------------------
    # Service lifecycle
    # ------------------------------------------------------------------

    async def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        if self._service_lock is None:
            self._service_lock = asyncio.Lock()
        async with self._service_lock:
            if self._service is None:  # re-check under the lock to guard against a race
                try:
                    # Build the service in a worker thread. Its synchronous OAuth and
                    # deployment discovery would otherwise run on the event loop and stall
                    # every other coroutine until they finished; the SDK ``timeout`` bounds
                    # the underlying HTTP so the thread cannot run unbounded.
                    self._service = await asyncio.to_thread(
                        functools.partial(
                            self._sdk.OrchestrationService,
                            proxy_client=self._proxy_client,
                            deployment_id=self._deployment_id,
                            timeout=self._request_timeout_seconds,
                        )
                    )
                except Exception as exc:
                    # Constructing the service reaches AI Core for a token and a deployment
                    # lookup, so a credential or connectivity problem surfaces here as an
                    # operational failure. An unrecognized exception propagates rather than
                    # being hidden as an outage.
                    reason = _operational_reason(exc, self._sdk)
                    if reason is None:
                        raise
                    if reason is ModelErrorReason.TIMEOUT:
                        message = f"The model call exceeded {self._request_timeout_seconds}s."
                    elif reason is ModelErrorReason.ACCESS_DENIED:
                        message = "SAP AI Core denied access during service initialization."
                    else:
                        message = "Could not initialize the SAP AI Core orchestration service."
                    raise ModelClientError(reason=reason, message=message) from exc
        return self._service

    async def aclose(self) -> None:
        """Release the SDK HTTP pools this client created, if any.

        Idempotent and safe to call before the first completion (when no service exists
        yet). An injected ``proxy_client`` is caller-owned and is left untouched; only the
        service this client created is closed.
        """
        service = self._service
        if service is None:
            return
        closer = getattr(service, "aclose_http_connection", None)
        if closer is not None:
            await closer()

    # ------------------------------------------------------------------
    # Request / response helpers
    # ------------------------------------------------------------------

    def _build_config(self, messages: list[Message], schema: dict[str, Any] | None) -> Any:
        sdk = self._sdk
        # One entry per role in `Role` (the single source of truth in _contracts). Each
        # role maps to a distinct SDK class, so this cannot be derived from `Role`; when a
        # role is added there, add it here too. A role with no entry raises a KeyError on
        # the next line, before any network call, rather than failing silently.
        message_class_by_role = {
            "system": sdk.SystemMessage,
            "user": sdk.UserMessage,
            "assistant": sdk.AssistantMessage,
        }
        sdk_messages = [message_class_by_role[message["role"]](content=message["content"]) for message in messages]
        # drop_unsupported_params=False so a parameter the model does not accept raises
        # rather than being silently dropped, keeping the "configured or rejected" promise.
        llm = sdk.LLMModelDetails(
            name=self._model,
            params=self._model_parameters or None,
            drop_unsupported_params=False,
        )
        if schema is not None:
            response_format = sdk.ResponseFormatJsonSchema(
                json_schema=sdk.JSONResponseSchema(name="response", schema=schema),
            )
            template = sdk.Template(template=sdk_messages, response_format=response_format)
        else:
            template = sdk.Template(template=sdk_messages)
        prompt_templating = sdk.PromptTemplatingModuleConfig(prompt=template, model=llm)
        module_config = sdk.ModuleConfig(prompt_templating=prompt_templating)
        return sdk.OrchestrationConfig(modules=module_config)

    def _result_from_response(self, response: Any, schema: dict[str, Any] | None) -> str | dict[str, Any]:
        try:
            choice = response.final_result.choices[0]
        except (AttributeError, IndexError, TypeError) as exc:
            raise ModelClientError(
                reason=ModelErrorReason.INVALID_RESPONSE,
                message="The orchestration response contained no choices.",
            ) from exc

        message = getattr(choice, "message", None)
        # Check the outcome before trusting any text, before structured parsing, so a
        # refusal or an incomplete response cannot be returned as a usable answer.
        if getattr(message, "refusal", None):
            raise ModelClientError(
                reason=ModelErrorReason.REFUSED_OR_FILTERED,
                message="The model refused the request.",
            )
        finish_reason = getattr(choice, "finish_reason", None)
        if finish_reason == "content_filter":
            raise ModelClientError(
                reason=ModelErrorReason.REFUSED_OR_FILTERED,
                message="The model filtered the response.",
            )
        if getattr(message, "tool_calls", None) or finish_reason == "tool_calls":
            raise ModelClientError(
                reason=ModelErrorReason.UNSUPPORTED_REQUEST,
                message="The model attempted a tool call, which this client does not support.",
            )
        if finish_reason == "length":
            raise ModelClientError(
                reason=ModelErrorReason.INVALID_RESPONSE,
                message="The model response was truncated before it finished.",
            )

        content = getattr(message, "content", None)
        if not isinstance(content, str) or not content.strip():
            raise ModelClientError(
                reason=ModelErrorReason.INVALID_RESPONSE,
                message="The orchestration response contained no text content.",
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
