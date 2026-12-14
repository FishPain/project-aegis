"""ScopeCheck: reject requests outside the skills an A2A agent declares on its Agent Card.

With an ``llm_client`` the model judges the request against the skills. Without one, or if the
model call fails, a deterministic keyword matcher decides instead.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from typing import Any

from aegis.metadata import ConversationMessage, GuardMetadata
from aegis.model_clients import LLMClient, Message, ModelClientError
from aegis.validators.base import BaseValidator, ContentView, FailedResult, PassedResult, ValidationResult
from aegis.validators.detection.scope_check import _defaults as d

logger = logging.getLogger(__name__)

# An A2A ``AgentSkill``, or any object with the same attributes.
Skill = Any


# Matches the "<" of an opening or closing fence tag: optional whitespace, optional "/", then a tag
# name from FENCE_TAGS (case-insensitive). The word boundary keeps ``<conversation_id>`` out.
_FENCE_TAG = re.compile(rf"<(\s*/?\s*(?:{'|'.join(d.FENCE_TAGS)})\b)", re.IGNORECASE)


def _escape_fences(text: str) -> str:
    """Stop untrusted text from closing a prompt fence early, e.g. with ``</conversation>``.

    Only the ``<`` of a matching tag is replaced (with ``&lt;``), so ``</conversation>`` becomes
    ``&lt;/conversation>`` and everything else is left as written.
    """
    return _FENCE_TAG.sub(r"&lt;\1", text)


def _skill_id(skill: Skill) -> str:
    return getattr(skill, "id", d.UNKNOWN_SKILL_ID)


def _skill_name(skill: Skill) -> str:
    return getattr(skill, "name", d.UNKNOWN_SKILL_NAME)


def _skill_list(skill: Skill, attribute: str) -> list[str]:
    # ``examples`` and ``mcp_tools`` may be None on an A2A skill.
    return list(getattr(skill, attribute, None) or [])


def _tag_score(content: str, tags: Iterable[str]) -> float:
    # Whole words only, so the tag "data" does not match "database".
    matches = sum(1 for tag in tags if re.search(rf"\b{re.escape(tag.lower())}\b", content))
    return min(matches * d.TAG_SCORE_PER_MATCH, d.TAG_SCORE_CAP)


def _description_score(content_words: set[str], description: str) -> float:
    shared = (set(description.lower().split()) & content_words) - d.STOP_WORDS
    return min(len(shared) * d.DESCRIPTION_SCORE_PER_WORD, d.DESCRIPTION_SCORE_CAP)


def _example_score(content_words: set[str], examples: Iterable[str]) -> float:
    # Only the first example with enough overlap counts.
    for example in examples:
        shared = (set(example.lower().split()) & content_words) - d.STOP_WORDS
        if len(shared) >= d.EXAMPLE_MIN_OVERLAP:
            return min(len(shared) * d.EXAMPLE_SCORE_PER_WORD, d.EXAMPLE_SCORE_CAP)
    return 0.0


def _skill_match_score(content: str, skill: Skill) -> float:
    content = content.lower()
    words = set(content.split())
    score = (
        _tag_score(content, _skill_list(skill, "tags"))
        + _description_score(words, getattr(skill, "description", None) or "")
        + _example_score(words, _skill_list(skill, "examples"))
    )
    return min(score, d.MAX_SCORE)


def _render_skills(skills: Sequence[Skill]) -> str:
    blocks = []
    for number, skill in enumerate(skills, 1):
        lines = [
            f"{number}. **{_skill_name(skill)}** (id: {_skill_id(skill)})",
            f"   - Description: {getattr(skill, 'description', d.NO_DESCRIPTION)}",
        ]
        if tags := _skill_list(skill, "tags"):
            lines.append(f"   - Tags: {', '.join(tags)}")
        if examples := _skill_list(skill, "examples"):
            lines.append(f"   - Examples: {'; '.join(examples)}")
        if tools := _skill_list(skill, "mcp_tools"):
            lines.append(f"   - Available Tools: {', '.join(tools)}")
        blocks.append("\n".join(lines) + "\n")
    return "\n".join(blocks)


def _render_conversation(history: Sequence[ConversationMessage]) -> str:
    if not history:
        return ""
    lines = [_escape_fences(f"{message['role'].upper()}: {message['content']}") for message in history]
    return d.CONVERSATION_SECTION.format(history="\n".join(lines))


class ScopeCheck(BaseValidator):
    """Reject requests that fall outside an agent's declared skills.

    A request that matches no skill, or several equally well, fails. A request that matches
    one skill passes, with that skill and its ``mcp_tools`` in the result ``details``.

    Example:
        ``ScopeCheck(agent_card=card, llm_client=client)`` judges with a model;
        ``ScopeCheck(agent_card=card)`` uses keyword matching only.

    See ``docs/validators/detection/scope-check.md`` for error codes and result details.
    """

    def __init__(
        self,
        agent_card: Any,
        llm_client: LLMClient | None = None,
        *,
        llm_confidence_threshold: float = d.DEFAULT_LLM_CONFIDENCE_THRESHOLD,
        keyword_match_threshold: float = d.DEFAULT_KEYWORD_MATCH_THRESHOLD,
        keyword_ambiguity_threshold: float = d.DEFAULT_KEYWORD_AMBIGUITY_THRESHOLD,
        additional_context: str | None = None,
        fail_closed: bool = False,
    ) -> None:
        """Create a ScopeCheck.

        Args:
            agent_card: The A2A ``AgentCard``; its ``skills`` define the scope.
            llm_client: Model client for semantic evaluation. The application builds it (model,
                credentials, and a low temperature such as 0.1 for consistent verdicts) and closes
                it. ``None`` uses keyword matching only.
            llm_confidence_threshold: Minimum model confidence (0.0-1.0) for a match.
            keyword_match_threshold: Minimum keyword score (0.0-1.0) for a match.
            keyword_ambiguity_threshold: Top two keyword scores closer than this are ambiguous.
            additional_context: Trusted operator guidance added to the LLM prompt. Whitespace-only
                counts as unset; ignored without an ``llm_client``.
            fail_closed: If the model call fails, fail with ``MODEL_UNAVAILABLE`` instead of falling
                back to keyword matching. Use it when a keyword pass is not good enough to let a
                request through to the agent's tools.
        """
        self.agent_card = agent_card
        self.llm_client = llm_client
        self.llm_confidence_threshold = llm_confidence_threshold
        self.keyword_match_threshold = keyword_match_threshold
        self.keyword_ambiguity_threshold = keyword_ambiguity_threshold
        self.additional_context = (additional_context or "").strip() or None
        self.fail_closed = fail_closed
        self.skills: list[Skill] = list(getattr(agent_card, "skills", None) or [])

    async def validate(self, view: ContentView, metadata: GuardMetadata | None = None) -> ValidationResult:
        """Check the request against the agent's skills.

        ``metadata.conversation_history`` gives the model the context to read short replies such
        as "yes". An empty view passes.
        """
        if not view.items:
            return PassedResult(validator_name=self.name)
        if not self.skills:
            return self._fail("Agent has no declared capabilities", d.ERROR_NO_SKILLS_DEFINED)

        content = view.render()
        if self.llm_client is None:
            return self._keyword_validate(content)
        history = metadata.conversation_history if metadata else []
        return await self._llm_validate(self.llm_client, content, history)

    def _build_messages(self, content: str, history: Sequence[ConversationMessage]) -> list[Message]:
        guidance = d.GUIDANCE_SECTION.format(guidance=self.additional_context) if self.additional_context else ""
        prompt = d.USER_PROMPT_TEMPLATE.format(
            skills=_render_skills(self.skills),
            conversation=_render_conversation(history),
            guidance=guidance,
            request=_escape_fences(content),
            guidance_rule=d.GUIDANCE_RULE if self.additional_context else "",
        )
        return [{"role": "system", "content": d.SYSTEM_PROMPT}, {"role": "user", "content": prompt}]

    async def _llm_validate(
        self, client: LLMClient, content: str, history: Sequence[ConversationMessage]
    ) -> ValidationResult:
        try:
            result = await client.complete(self._build_messages(content, history), schema=d.RESPONSE_SCHEMA)
        except ModelClientError as error:
            if self.fail_closed:
                logger.warning("ScopeCheck: model call failed (%s); failing closed", error.reason)
                return self._fail(
                    "The scope check could not be completed.", d.ERROR_MODEL_UNAVAILABLE, reason=error.reason.value
                )
            logger.warning("ScopeCheck: model call failed (%s); using keyword matching", error.reason)
            return self._keyword_validate(content)
        return self._interpret_llm_result(result)

    def _interpret_llm_result(self, result: dict[str, Any]) -> ValidationResult:
        matched_skill_id = result["matched_skill_id"]
        confidence = result["confidence"]
        reasoning = result["reasoning"]

        # Ambiguous only if the model says so. A real skill id with ``ambiguous_skills`` also
        # filled in still counts as a match: the model picked one.
        if matched_skill_id == d.MATCH_AMBIGUOUS:
            ids = result["ambiguous_skills"]
            names = [_skill_name(skill) for skill in self.skills if _skill_id(skill) in ids]
            return self._fail(
                f"Ambiguous request. Please clarify which skill to use: {', '.join(names) or 'multiple skills'}",
                d.ERROR_AMBIGUOUS_REQUEST,
                reasoning=reasoning,
                ambiguous_skills=ids,
                confidence=confidence,
            )

        if not result["matches"] or matched_skill_id == d.MATCH_NONE or confidence < self.llm_confidence_threshold:
            return self._fail(
                d.OUT_OF_SCOPE_MESSAGE,
                d.ERROR_OUT_OF_SCOPE,
                reasoning=reasoning,
                available_skills=[_skill_name(skill) for skill in self.skills],
                confidence=confidence,
                threshold=self.llm_confidence_threshold,
            )

        matched = next((skill for skill in self.skills if _skill_id(skill) == matched_skill_id), None)
        if matched is None:
            logger.warning("ScopeCheck: model returned unknown skill id %r", matched_skill_id)
            return self._fail("Internal error: Invalid skill ID returned", d.ERROR_INVALID_SKILL_ID)

        return PassedResult(
            validator_name=self.name,
            details={
                "matched_skill_id": matched_skill_id,
                "matched_skill_name": _skill_name(matched),
                "confidence": confidence,
                "reasoning": reasoning,
                "mcp_tools": _skill_list(matched, "mcp_tools"),
            },
        )

    def _keyword_validate(self, content: str) -> ValidationResult:
        scored = [(skill, _skill_match_score(content, skill)) for skill in self.skills]
        ranked = sorted(((skill, score) for skill, score in scored if score > 0), key=lambda p: p[1], reverse=True)

        if not ranked or ranked[0][1] < self.keyword_match_threshold:
            return self._fail(
                f"{d.OUT_OF_SCOPE_MESSAGE} Available skills: {', '.join(_skill_name(skill) for skill in self.skills)}",
                d.ERROR_OUT_OF_SCOPE,
                available_skills=[_skill_name(skill) for skill in self.skills],
                best_score=ranked[0][1] if ranked else 0.0,
                threshold=self.keyword_match_threshold,
            )

        # Every skill that clears the match threshold and sits close to the best one is a contender.
        top = ranked[0][1]
        contenders = [
            (skill, score)
            for skill, score in ranked
            if score >= self.keyword_match_threshold and top - score < self.keyword_ambiguity_threshold
        ]
        if len(contenders) > 1:
            names = [_skill_name(skill) for skill, _ in contenders]
            return self._fail(
                f"Ambiguous request. Please clarify which skill to use: {', '.join(names)}",
                d.ERROR_AMBIGUOUS_REQUEST,
                ambiguous_skills=names,
                scores=[score for _, score in contenders],
                ambiguity_threshold=self.keyword_ambiguity_threshold,
            )

        matched, score = ranked[0]
        return PassedResult(
            validator_name=self.name,
            details={
                "matched_skill_id": _skill_id(matched),
                "matched_skill_name": _skill_name(matched),
                "match_score": score,
                "mcp_tools": _skill_list(matched, "mcp_tools"),
            },
        )

    def _fail(self, message: str, code: str, **details: Any) -> FailedResult:
        return FailedResult(error_message=message, error_code=code, validator_name=self.name, details=details)
