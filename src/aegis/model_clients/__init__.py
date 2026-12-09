"""Model-backed clients: the seam between a validator and an external model.

A validator depends only on the :class:`LLMClient` protocol; the application builds a
concrete client (choosing the model, credentials, and parameters) and injects it. This
keeps provider SDKs, API keys, and wire formats out of validator and engine code.

Import the public names from this package, not the underscore-prefixed modules::

    from aegis.model_clients import LLMClient, OpenAICompatibleLLMClient

Two clients ship today, one per supported framework:

- :class:`OpenAICompatibleLLMClient` for any OpenAI-chat-compatible endpoint (built on
  httpx, in core).
- :class:`SAPAICoreOrchestrationLLMClient` for SAP AI Core orchestration (needs the optional
  ``sap-ai-core`` extra).
"""

from aegis.model_clients._contracts import LLMClient, Message
from aegis.model_clients._errors import ModelClientError, ModelErrorReason
from aegis.model_clients._openai_compatible import OpenAICompatibleLLMClient
from aegis.model_clients._sap_orchestration import SAPAICoreOrchestrationLLMClient

__all__ = [
    "LLMClient",
    "Message",
    "ModelClientError",
    "ModelErrorReason",
    "OpenAICompatibleLLMClient",
    "SAPAICoreOrchestrationLLMClient",
]
