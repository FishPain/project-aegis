"""Unit tests for ``SAPAICoreOrchestrationLLMClient``.

These tests never touch a real SDK, network, or credentials. Most replace the SDK
through the single ``_import_orchestration_sdk`` seam with lightweight fakes; the
missing-SDK test simulates the import failing via ``sys.modules`` so it holds whether
or not the optional ``sap-ai-core`` extra happens to be installed in the environment.
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from unittest.mock import MagicMock

import httpx
import pytest

from aegis.model_clients import ModelClientError, ModelErrorReason, SAPAICoreOrchestrationLLMClient
from aegis.model_clients import _sap_orchestration as sap_module

_MESSAGES = [{"role": "user", "content": "hello"}]
_OBJECT_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


class _FakeOrchestrationError(Exception):
    """Stand-in for the SDK's OrchestrationError, used to test operational-failure mapping."""


class _FakeOrchestrationErrorList(Exception):
    """Stand-in for the SDK's grouped OrchestrationErrorList."""


class _FakeValidationError(ValueError):
    """Stand-in for pydantic's ValidationError (which subclasses ValueError)."""


def _make_response(content, *, finish_reason="stop", refusal=None, tool_calls=None):
    message = types.SimpleNamespace(content=content, refusal=refusal, tool_calls=tool_calls)
    choice = types.SimpleNamespace(finish_reason=finish_reason, message=message)
    return types.SimpleNamespace(final_result=types.SimpleNamespace(choices=[choice]))


class _FakeService:
    """Stand-in for gen_ai_hub OrchestrationService, driven by a shared holder."""

    construction_count = 0
    last_construction_kwargs: dict = {}
    holder: dict = {}

    @classmethod
    def reset(cls, holder: dict) -> None:
        cls.construction_count = 0
        cls.last_construction_kwargs = {}
        cls.holder = holder

    def __init__(self, **kwargs) -> None:
        _FakeService.construction_count += 1
        _FakeService.last_construction_kwargs = kwargs
        self.closed = False
        if _FakeService.holder.get("service_error") is not None:
            raise _FakeService.holder["service_error"]

    async def arun(self, *, config, timeout=None):
        _FakeService.holder["last_config"] = config
        _FakeService.holder["last_timeout"] = timeout
        if _FakeService.holder.get("call_error") is not None:
            raise _FakeService.holder["call_error"]
        return _FakeService.holder["response"]

    async def aclose_http_connection(self) -> None:
        self.closed = True


@pytest.fixture
def sap(monkeypatch):
    """Patch the SDK import seam with fakes and return the response/error holder."""
    holder: dict = {"response": _make_response("default"), "service_error": None, "call_error": None}
    _FakeService.reset(holder)

    def fake_import():
        return sap_module._OrchestrationSdk(  # noqa: SLF001
            OrchestrationService=_FakeService,
            OrchestrationConfig=MagicMock(),
            ModuleConfig=MagicMock(),
            LLMModelDetails=MagicMock(),
            SystemMessage=MagicMock(),
            UserMessage=MagicMock(),
            AssistantMessage=MagicMock(),
            Template=MagicMock(),
            PromptTemplatingModuleConfig=MagicMock(),
            ResponseFormatJsonSchema=MagicMock(),
            JSONResponseSchema=MagicMock(),
            OrchestrationError=_FakeOrchestrationError,
            OrchestrationErrorList=_FakeOrchestrationErrorList,
            ValidationError=_FakeValidationError,
        )

    monkeypatch.setattr(sap_module, "_import_orchestration_sdk", fake_import)
    return holder


# ---------------------------------------------------------------------------
# Construction (no SDK, no network)
# ---------------------------------------------------------------------------


def test_missing_sdk_raises_actionable_import_error(monkeypatch):
    # Simulate gen_ai_hub being absent, deterministically, so the test does not depend on
    # whether the optional extra is installed. Setting the modules to None in sys.modules
    # makes the guarded `from gen_ai_hub.orchestration_v2 import ...` raise ImportError, and
    # find_spec still reports the package as absent, so the install hint is produced.
    monkeypatch.setitem(sys.modules, "gen_ai_hub", None)
    monkeypatch.setitem(sys.modules, "gen_ai_hub.orchestration_v2", None)
    monkeypatch.setattr(sap_module.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(ImportError, match=r"sap-aegis\[sap-ai-core\]"):
        SAPAICoreOrchestrationLLMClient(model="some-model")


@pytest.mark.parametrize("kwargs", [{"model": ""}, {"model": "m", "request_timeout_seconds": 0}])
def test_invalid_construction_rejected_before_sdk_import(kwargs):
    # Config is validated before the SDK import, so these fail with ValueError even
    # though the SDK may not be installed.
    with pytest.raises(ValueError):
        SAPAICoreOrchestrationLLMClient(**kwargs)


def test_no_service_built_at_construction(sap):
    SAPAICoreOrchestrationLLMClient(model="m")
    assert _FakeService.construction_count == 0


def test_client_satisfies_llmclient_protocol(sap):
    from aegis.model_clients import LLMClient

    assert isinstance(SAPAICoreOrchestrationLLMClient(model="m"), LLMClient)


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


async def test_text_completion_returns_content(sap):
    sap["response"] = _make_response("the answer")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    assert await client.complete(_MESSAGES) == "the answer"


async def test_schema_completion_returns_validated_dict(sap):
    sap["response"] = _make_response(json.dumps({"ok": True}))
    client = SAPAICoreOrchestrationLLMClient(model="m")
    assert await client.complete(_MESSAGES, schema=_OBJECT_SCHEMA) == {"ok": True}


async def test_drop_unsupported_params_is_disabled(sap):
    client = SAPAICoreOrchestrationLLMClient(model="m", model_parameters={"temperature": 0.1})
    await client.complete(_MESSAGES)
    # Unsupported params must error rather than be silently dropped, so the "configured or
    # rejected" promise holds.
    assert client._sdk.LLMModelDetails.call_args.kwargs["drop_unsupported_params"] is False  # noqa: SLF001


async def test_model_parameters_are_deep_copied(sap):
    params = {"logit_bias": {"50256": 2}}
    client = SAPAICoreOrchestrationLLMClient(model="m", model_parameters=params)
    params["logit_bias"]["50256"] = 99  # mutate the caller's mapping after construction
    await client.complete(_MESSAGES)
    sent = client._sdk.LLMModelDetails.call_args.kwargs["params"]  # noqa: SLF001
    assert sent["logit_bias"]["50256"] == 2


# ---------------------------------------------------------------------------
# Credential scope and lifecycle
# ---------------------------------------------------------------------------


async def test_proxy_client_and_deployment_are_passed_to_service(sap):
    proxy = object()
    client = SAPAICoreOrchestrationLLMClient(model="m", proxy_client=proxy, deployment_id="dep-1")
    await client.complete(_MESSAGES)
    assert _FakeService.last_construction_kwargs["proxy_client"] is proxy
    assert _FakeService.last_construction_kwargs["deployment_id"] == "dep-1"


async def test_service_built_once_across_calls(sap):
    client = SAPAICoreOrchestrationLLMClient(model="m")
    await client.complete(_MESSAGES)
    await client.complete(_MESSAGES)
    assert _FakeService.construction_count == 1


async def test_service_built_once_under_concurrent_first_use(sap):
    client = SAPAICoreOrchestrationLLMClient(model="m")
    await asyncio.gather(client.complete(_MESSAGES), client.complete(_MESSAGES))
    assert _FakeService.construction_count == 1


async def test_aclose_closes_the_created_service(sap):
    client = SAPAICoreOrchestrationLLMClient(model="m")
    await client.complete(_MESSAGES)
    service = client._service  # noqa: SLF001
    await client.aclose()
    assert service.closed is True


async def test_aclose_before_first_use_is_a_noop(sap):
    client = SAPAICoreOrchestrationLLMClient(model="m")
    await client.aclose()  # no service built yet; must not raise
    assert client._service is None  # noqa: SLF001


# ---------------------------------------------------------------------------
# Error mapping (fail closed), and programming errors that must propagate
# ---------------------------------------------------------------------------


async def test_call_timeout_maps_to_timeout(sap):
    sap["call_error"] = TimeoutError("slow")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.TIMEOUT


async def test_http_timeout_maps_to_timeout(sap):
    sap["call_error"] = httpx.ReadTimeout("slow")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.TIMEOUT


async def test_orchestration_error_maps_to_unavailable(sap):
    sap["call_error"] = _FakeOrchestrationError("boom")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNAVAILABLE


async def test_grouped_orchestration_error_maps_to_unavailable(sap):
    sap["call_error"] = _FakeOrchestrationErrorList("several problems")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNAVAILABLE


async def test_malformed_response_maps_to_invalid_response(sap):
    # The SDK raises pydantic's ValidationError (a ValueError subclass) for a malformed
    # response; it must be classified as INVALID_RESPONSE, not UNAVAILABLE.
    sap["call_error"] = _FakeValidationError("bad response shape")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.INVALID_RESPONSE


@pytest.mark.parametrize(
    "sdk_error", [ValueError("bad credentials"), RuntimeError("token refresh failed"), KeyError("AICORE_CLIENT_ID")]
)
async def test_sdk_builtin_failures_map_to_unavailable(sap, sdk_error):
    # The SDK surfaces credential / config / token failures as plain builtins; these are
    # operational outages, not a usable answer.
    sap["call_error"] = sdk_error
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNAVAILABLE


async def test_transport_error_maps_to_unavailable(sap):
    sap["call_error"] = httpx.ConnectError("refused")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNAVAILABLE


@pytest.mark.parametrize("status", [401, 403])
async def test_http_status_401_403_maps_to_access_denied(sap, status):
    # When the SDK surfaces a credential/permission failure as an httpx status error, it
    # is ACCESS_DENIED (a retry will not fix it), not a transient outage.
    request = httpx.Request("POST", "https://aicore.test/v2/inference")
    response = httpx.Response(status, request=request)
    sap["call_error"] = httpx.HTTPStatusError("denied", request=request, response=response)
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.ACCESS_DENIED


async def test_http_status_500_still_maps_to_unavailable(sap):
    # A non-auth status error must stay UNAVAILABLE, so the access-denied check did not
    # over-broaden to every status error.
    request = httpx.Request("POST", "https://aicore.test/v2/inference")
    response = httpx.Response(500, request=request)
    sap["call_error"] = httpx.HTTPStatusError("boom", request=request, response=response)
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNAVAILABLE


def _wrap_with_http_cause(wrapper_factory, status):
    """Build an SDK-style error whose __cause__ is an httpx 401/403 status error."""
    request = httpx.Request("POST", "https://aicore.test/v2/inference")
    response = httpx.Response(status, request=request)
    http_error = httpx.HTTPStatusError("denied", request=request, response=response)
    wrapped = wrapper_factory("structured error response")
    wrapped.__cause__ = http_error
    return wrapped


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("wrapper", [_FakeOrchestrationError, _FakeOrchestrationErrorList])
async def test_sdk_wrapped_401_403_maps_to_access_denied(sap, wrapper, status):
    # SDK 7.5.0 wraps a structured error response in an OrchestrationError(List) with the
    # httpx status error preserved as the cause; the 401/403 must still be ACCESS_DENIED,
    # not collapse to UNAVAILABLE because the wrapper hid the status.
    sap["call_error"] = _wrap_with_http_cause(wrapper, status)
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.ACCESS_DENIED


async def test_sdk_wrapped_500_stays_unavailable(sap):
    # A wrapped non-auth status error stays UNAVAILABLE: the cause walk only promotes 401/403.
    sap["call_error"] = _wrap_with_http_cause(_FakeOrchestrationError, 500)
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNAVAILABLE


async def test_access_denied_during_service_initialization(sap):
    # A credential failure can surface while the service is being built on first use.
    request = httpx.Request("POST", "https://aicore.test/oauth/token")
    response = httpx.Response(401, request=request)
    sap["service_error"] = httpx.HTTPStatusError("bad key", request=request, response=response)
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.ACCESS_DENIED


async def test_programming_error_propagates(sap):
    # A TypeError is a programming defect, not an outage; it must surface rather than be
    # relabeled, so a bug is not hidden behind a retryable-looking error.
    sap["call_error"] = TypeError("adapter bug")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(TypeError):
        await client.complete(_MESSAGES)


async def test_service_init_failure_maps_to_unavailable(sap):
    sap["service_error"] = ValueError("missing AICORE credentials")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNAVAILABLE


async def test_service_init_programming_error_propagates(sap):
    sap["service_error"] = TypeError("adapter bug")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(TypeError):
        await client.complete(_MESSAGES)


async def test_content_filter_maps_to_refused_or_filtered(sap):
    sap["response"] = _make_response("", finish_reason="content_filter")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.REFUSED_OR_FILTERED


async def test_explicit_refusal_maps_to_refused_or_filtered(sap):
    sap["response"] = _make_response("some text", refusal="I can't help with that.")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.REFUSED_OR_FILTERED


async def test_tool_call_maps_to_unsupported_request(sap):
    sap["response"] = _make_response("", finish_reason="tool_calls", tool_calls=[{"id": "1"}])
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.UNSUPPORTED_REQUEST


async def test_truncated_response_maps_to_invalid_response(sap):
    sap["response"] = _make_response("partial", finish_reason="length")
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.INVALID_RESPONSE


@pytest.mark.parametrize("empty_content", [None, "", "   "])
async def test_missing_or_empty_content_maps_to_invalid_response(sap, empty_content):
    sap["response"] = _make_response(empty_content)
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES)
    assert info.value.reason is ModelErrorReason.INVALID_RESPONSE


async def test_schema_mismatch_maps_to_invalid_response(sap):
    sap["response"] = _make_response(json.dumps({"ok": "yes"}))  # ok must be a boolean
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(ModelClientError) as info:
        await client.complete(_MESSAGES, schema=_OBJECT_SCHEMA)
    assert info.value.reason is ModelErrorReason.INVALID_RESPONSE


async def test_cancellation_is_not_swallowed(sap):
    sap["call_error"] = asyncio.CancelledError()
    client = SAPAICoreOrchestrationLLMClient(model="m")
    with pytest.raises(asyncio.CancelledError):
        await client.complete(_MESSAGES)
