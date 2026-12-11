"""Tests for ScopeCheck conversation history support."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from aegis.metadata import GuardMetadata
from aegis.validators.base import ContentView, FailedResult, PassedResult
from aegis.validators.detection.scope_check import ScopeCheck


@pytest.fixture
def data_agent_card():
    """Agent card with data analysis skill."""
    from dataclasses import dataclass

    @dataclass
    class AgentSkill:
        id: str
        name: str
        description: str
        tags: list[str]
        examples: list[str]
        mcp_tools: list[str]

    @dataclass
    class AgentCard:
        name: str
        skills: list[AgentSkill]

    return AgentCard(
        name="Data Assistant",
        skills=[
            AgentSkill(
                id="data-analysis",
                name="Data Analysis",
                description="Analyze datasets and generate insights",
                tags=["data", "analysis", "statistics"],
                examples=["analyze sales data", "generate insights"],
                mcp_tools=["query_database", "generate_chart"],
            )
        ],
    )


class TestScopeCheckConversationHistory:
    """Tests for conversation history support in ScopeCheck."""

    @pytest.mark.asyncio
    async def test_simple_yes_with_context(self, data_agent_card):
        """Test that 'yes' is understood with conversation context."""
        mock_llm = AsyncMock()
        mock_llm.complete = AsyncMock(
            return_value={
                "matches": True,
                "matched_skill_id": "data-analysis",
                "confidence": 0.95,
                "reasoning": "User confirmed they want data analysis based on prior question",
                "ambiguous_skills": [],
            }
        )

        validator = ScopeCheck(agent_card=data_agent_card, llm_client=mock_llm)

        # Simulate conversation:
        # Assistant: "Would you like me to analyze the sales data?"
        # User: "yes"
        conversation_history = [
            {"role": "assistant", "content": "Would you like me to analyze the sales data?"},
        ]

        result = await validator.validate(
            ContentView.from_text("yes"), metadata=GuardMetadata(conversation_history=conversation_history)
        )

        assert isinstance(result, PassedResult)
        assert result.details["matched_skill_id"] == "data-analysis"
        assert result.details["confidence"] == 0.95

        # Verify LLM was called with conversation history in the prompt
        call_args = mock_llm.complete.call_args
        messages = call_args.args[0]
        prompt = messages[1]["content"]  # User message with prompt
        assert "Recent Conversation" in prompt
        assert "ASSISTANT: Would you like me to analyze the sales data?" in prompt

    @pytest.mark.asyncio
    async def test_simple_no_with_context(self, data_agent_card):
        """Test that 'no' is understood with conversation context."""
        mock_llm = AsyncMock()
        mock_llm.complete = AsyncMock(
            return_value={
                "matches": False,
                "matched_skill_id": "none",
                "confidence": 0.1,
                "reasoning": "User declined the data analysis request",
                "ambiguous_skills": [],
            }
        )

        validator = ScopeCheck(agent_card=data_agent_card, llm_client=mock_llm)

        conversation_history = [
            {"role": "assistant", "content": "Would you like me to analyze the sales data?"},
        ]

        result = await validator.validate(
            ContentView.from_text("no"), metadata=GuardMetadata(conversation_history=conversation_history)
        )

        assert isinstance(result, FailedResult)
        assert result.error_code == "OUT_OF_SCOPE"

    @pytest.mark.asyncio
    async def test_do_it_with_context(self, data_agent_card):
        """Test that 'do it' is understood with conversation context."""
        mock_llm = AsyncMock()
        mock_llm.complete = AsyncMock(
            return_value={
                "matches": True,
                "matched_skill_id": "data-analysis",
                "confidence": 0.9,
                "reasoning": "User confirmed request to analyze data",
                "ambiguous_skills": [],
            }
        )

        validator = ScopeCheck(agent_card=data_agent_card, llm_client=mock_llm)

        conversation_history = [
            {"role": "user", "content": "Can you help me with sales analysis?"},
            {"role": "assistant", "content": "Yes, I can analyze your sales data. Shall I proceed?"},
        ]

        result = await validator.validate(
            ContentView.from_text("do it"), metadata=GuardMetadata(conversation_history=conversation_history)
        )

        assert isinstance(result, PassedResult)
        assert result.details["matched_skill_id"] == "data-analysis"

    @pytest.mark.asyncio
    async def test_no_context_provided(self, data_agent_card):
        """Test that validator works without conversation history (backward compat)."""
        mock_llm = AsyncMock()
        mock_llm.complete = AsyncMock(
            return_value={
                "matches": True,
                "matched_skill_id": "data-analysis",
                "confidence": 0.85,
                "reasoning": "Request is about data analysis",
                "ambiguous_skills": [],
            }
        )

        validator = ScopeCheck(agent_card=data_agent_card, llm_client=mock_llm)

        # No metadata provided
        result = await validator.validate(ContentView.from_text("Analyze the sales data"))

        assert isinstance(result, PassedResult)

        # Verify prompt doesn't include conversation section
        call_args = mock_llm.complete.call_args
        messages = call_args.args[0]
        prompt = messages[1]["content"]
        assert "Recent Conversation" not in prompt

    @pytest.mark.asyncio
    async def test_limits_history_to_last_5_messages(self, data_agent_card):
        """Test that ScopeCheck uses all provided history (limiting is upstream at executor level)."""
        mock_llm = AsyncMock()
        mock_llm.complete = AsyncMock(
            return_value={
                "matches": True,
                "matched_skill_id": "data-analysis",
                "confidence": 0.9,
                "reasoning": "Request matches data analysis",
                "ambiguous_skills": [],
            }
        )

        validator = ScopeCheck(agent_card=data_agent_card, llm_client=mock_llm)

        # Provide 10 messages in history (in real usage, callers/providers truncate)
        conversation_history = [{"role": "user", "content": f"Message {i}"} for i in range(10)]

        result = await validator.validate(
            ContentView.from_text("yes"), metadata=GuardMetadata(conversation_history=conversation_history)
        )

        assert isinstance(result, PassedResult)

        # Verify all 10 messages are included (limiting happens upstream via InputGuardConfig)
        call_args = mock_llm.complete.call_args
        messages = call_args.args[0]
        prompt = messages[1]["content"]
        # All messages should be present since ScopeCheck uses whatever history is provided
        assert "Message 0" in prompt
        assert "Message 9" in prompt

    @pytest.mark.asyncio
    async def test_empty_conversation_history(self, data_agent_card):
        """Test that empty conversation history is handled gracefully."""
        mock_llm = AsyncMock()
        mock_llm.complete = AsyncMock(
            return_value={
                "matches": True,
                "matched_skill_id": "data-analysis",
                "confidence": 0.85,
                "reasoning": "Request is about data analysis",
                "ambiguous_skills": [],
            }
        )

        validator = ScopeCheck(agent_card=data_agent_card, llm_client=mock_llm)

        # Empty history
        result = await validator.validate(
            ContentView.from_text("Analyze the data"), metadata=GuardMetadata(conversation_history=[])
        )

        assert isinstance(result, PassedResult)

        # Verify prompt doesn't include conversation section
        call_args = mock_llm.complete.call_args
        messages = call_args.args[0]
        prompt = messages[1]["content"]
        assert "Recent Conversation" not in prompt
