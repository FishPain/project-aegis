"""Contract tests that run against the real gen_ai_hub SDK, not the fakes.

The rest of the SAP suite replaces the SDK through the ``_import_orchestration_sdk``
seam so it can run with no SDK installed. Those tests prove this client's own logic, but
a fake cannot drift when the real SDK does, so they would stay green if a new SDK version
renamed a field, changed an exception type, or dropped an argument. These tests close that
gap: they exercise the real SDK's classes, request serialization, exception types, and
response model shape, with no network involved.

They are skipped automatically when the optional ``sap-ai-core`` extra is not installed
(for example in the base-install CI leg), and run in the leg that installs it. See
``pytest.importorskip`` below.
"""

from __future__ import annotations

import dataclasses
import inspect

import httpx
import pytest

pytest.importorskip("gen_ai_hub", reason="requires the optional 'sap-ai-core' extra")

import pydantic  # noqa: E402  (only importable once the SDK extra is present)

from aegis.model_clients import SAPAICoreOrchestrationLLMClient  # noqa: E402
from aegis.model_clients import _sap_orchestration as sap_module  # noqa: E402
from aegis.model_clients._errors import ModelErrorReason  # noqa: E402

_MESSAGES = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]


def test_import_surface_binds_every_symbol():
    # If the SDK moves or renames any of the names this client imports, the import fails
    # here rather than at a user's first call. Every field must resolve to a real object.
    #
    # Note: importing the real gen_ai_hub here surfaces a PydanticDeprecatedSince212 warning
    # from inside the SDK (an @model_validator(mode="after") classmethod). It originates in
    # the SDK, not in aegis, and is harmless; it is left visible as a prompt to upgrade the
    # SDK once SAP ships a release clean against modern Pydantic.
    sdk = sap_module._import_orchestration_sdk()  # noqa: SLF001
    for field in dataclasses.fields(sdk):
        assert getattr(sdk, field.name) is not None, field.name
    for exception_field in ("OrchestrationError", "OrchestrationErrorList"):
        exc_type = getattr(sdk, exception_field)
        assert isinstance(exc_type, type) and issubclass(exc_type, BaseException)
    # The malformed-response path depends on this being pydantic's own ValidationError.
    assert sdk.ValidationError is pydantic.ValidationError


def test_build_config_uses_real_models_and_sets_drop_unsupported_params_false():
    # Building the config exercises every real request-side constructor (LLMModelDetails,
    # Template, PromptTemplatingModuleConfig, ModuleConfig, OrchestrationConfig), so a
    # changed signature fails here. The serialized request must also carry
    # drop_unsupported_params=False, the setting that keeps an unsupported parameter from
    # being silently dropped.
    client = SAPAICoreOrchestrationLLMClient(model="gpt-5-nano", model_parameters={"temperature": 0.1})
    config = client._build_config(_MESSAGES, schema=None)  # noqa: SLF001
    model_config = config.model_dump()["modules"]["prompt_templating"]["model"]
    assert model_config["drop_unsupported_params"] is False


def test_build_config_with_schema_uses_real_response_format():
    # The structured-output path builds real ResponseFormatJsonSchema / JSONResponseSchema
    # objects; a signature change there fails here rather than at request time.
    client = SAPAICoreOrchestrationLLMClient(model="gpt-5-nano")
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    config = client._build_config(_MESSAGES, schema=schema)  # noqa: SLF001
    assert config.model_dump()  # serializes without error


def test_service_and_arun_call_signatures_are_still_compatible():
    # The rest of the suite swaps the SDK for a fake whose OrchestrationService and arun
    # hardcode the kwargs this client passes, so a signature drift there would stay green.
    # These two call sites are only ever reached at runtime against the real SDK, so pin
    # them here with no network or credentials: bind_partial raises TypeError if a kwarg
    # the client passes has been renamed or removed. See SAPAICoreOrchestrationLLMClient._get_service
    # (service construction) and .complete (the awaited arun call).
    service_class = sap_module._import_orchestration_sdk().OrchestrationService  # noqa: SLF001

    # _get_service builds the service with exactly these keyword arguments.
    inspect.signature(service_class.__init__).bind_partial(
        object(), proxy_client=None, deployment_id=None, timeout=30.0
    )
    # complete() awaits service.arun(config=..., timeout=...).
    inspect.signature(service_class.arun).bind_partial(object(), config=None, timeout=30.0)
    # The client awaits arun, so it must be a coroutine function, not a plain one.
    assert inspect.iscoroutinefunction(service_class.arun)


def test_real_orchestration_errors_classify_as_unavailable():
    sdk = sap_module._import_orchestration_sdk()  # noqa: SLF001
    # __new__ gives a real instance of the real class without satisfying its constructor,
    # which is all the isinstance-based classifier needs.
    for exc_type in (sdk.OrchestrationError, sdk.OrchestrationErrorList):
        instance = exc_type.__new__(exc_type)
        assert sap_module._operational_reason(instance, sdk) is ModelErrorReason.UNAVAILABLE  # noqa: SLF001


@pytest.mark.parametrize("status", [401, 403])
def test_real_orchestration_error_wrapping_401_403_classifies_as_access_denied(status):
    # SDK 7.5.0 wraps a structured error response in a real OrchestrationError while keeping
    # the httpx status error as the cause. Build that shape against the real exception type
    # (no network) and confirm the classifier reads the status through the cause chain, so a
    # wrapped 401/403 is ACCESS_DENIED rather than a generic UNAVAILABLE.
    sdk = sap_module._import_orchestration_sdk()  # noqa: SLF001
    request = httpx.Request("POST", "https://aicore.test/v2/inference")
    response = httpx.Response(status, request=request)
    wrapped = sdk.OrchestrationError.__new__(sdk.OrchestrationError)
    wrapped.__cause__ = httpx.HTTPStatusError("denied", request=request, response=response)
    assert sap_module._operational_reason(wrapped, sdk) is ModelErrorReason.ACCESS_DENIED  # noqa: SLF001


def test_real_validation_error_classifies_as_invalid_response():
    sdk = sap_module._import_orchestration_sdk()  # noqa: SLF001
    error = pydantic.ValidationError.from_exception_data("Test", [])
    assert sap_module._operational_reason(error, sdk) is ModelErrorReason.INVALID_RESPONSE  # noqa: SLF001


def test_response_model_attribute_contract():
    # The response reader walks final_result.choices[0].message.{content,refusal,tool_calls}
    # and .finish_reason. Assert those fields exist on the real models, so a rename that
    # would make the reader silently see None (and wrongly report INVALID_RESPONSE) is
    # caught here instead.
    from gen_ai_hub.orchestration_v2.models.response import (  # noqa: PLC0415
        CompletionPostResponse,
        LLMChoice,
        LLMModuleResult,
        ResponseChatMessage,
    )

    assert "final_result" in CompletionPostResponse.model_fields
    assert "choices" in LLMModuleResult.model_fields
    assert {"finish_reason", "message"} <= set(LLMChoice.model_fields)
    assert {"content", "refusal", "tool_calls"} <= set(ResponseChatMessage.model_fields)
