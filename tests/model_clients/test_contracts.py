"""Unit tests for the public model-client contract types."""

from __future__ import annotations

from aegis.model_clients import LLMClient, Message, OpenAICompatibleLLMClient


def test_openai_client_satisfies_llmclient_protocol():
    client = OpenAICompatibleLLMClient(base_url="https://api.test/v1", model="test-model")
    assert isinstance(client, LLMClient)


def test_message_shape():
    message: Message = {"role": "user", "content": "hello"}
    assert message["role"] == "user"
    assert message["content"] == "hello"
