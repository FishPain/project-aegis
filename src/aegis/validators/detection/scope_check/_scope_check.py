"""ScopeCheck: reject requests outside the skills an A2A agent declares on its Agent Card.

With an ``llm_client`` the model judges the request against the skills. Without one, a
deterministic keyword matcher decides. The two are never mixed: if the model call fails, the check
fails with ``MODEL_UNAVAILABLE`` rather than quietly switching to the keyword matcher.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from aegis._normalize import NormalizationConfig
from aegis._normalize import normalize as apply_normalization
from aegis.metadata import ConversationMessage, GuardMetadata
from aegis.validators.base import BaseValidator, ContentView, FailedResult, PassedResult, ValidationResult
from aegis.validators.detection.scope_check import _defaults as d

if TYPE_CHECKING:
    from aegis.model_clients import LLMClient, Message

logger = logging.getLogger(__name__)

# An A2A ``AgentSkill``, or any object with the same attributes.
Skill = Any


@dataclass(frozen=True)
class _ScoredSkill:
    """A skill and how well the keyword matcher thinks the request fits it."""

    skill: Skill
    score: float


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


@dataclass(frozen=True)
class _KeywordProfile:
    """What the keyword matcher compares a request against, prepared once from a skill."""

    skill: Skill
    tag_patterns: tuple[re.Pattern[str], ...]
    description_words: frozenset[str]
    example_words: tuple[frozenset[str], ...]

    @classmethod
    def build(cls, skill: Skill, normalize: Callable[[str], str]) -> _KeywordProfile:
        """Fold the skill's text with ``normalize`` so it is compared the same way as the request."""

        def words(text: str) -> frozenset[str]:
            return frozenset(normalize(text).lower().split()) - d.STOP_WORDS

        # Whole words only, so the tag "data" does not match "database".
        tags = (normalize(tag).lower() for tag in _skill_list(skill, "tags"))
        return cls(
            skill=skill,
            tag_patterns=tuple(re.compile(rf"\b{re.escape(tag)}\b") for tag in tags),
            description_words=words(getattr(skill, "description", None) or ""),
            example_words=tuple(words(example) for example in _skill_list(skill, "examples")),
        )

    def score(self, content: str) -> float:
        """Score ``content``, already lowercased, against the skill."""
        content_words = set(content.split())
        tag_matches = sum(1 for pattern in self.tag_patterns if pattern.search(content))
        score = min(tag_matches * d.TAG_SCORE_PER_MATCH, d.TAG_SCORE_CAP)
        score += min(
            len(self.description_words & content_words) * d.DESCRIPTION_SCORE_PER_WORD, d.DESCRIPTION_SCORE_CAP
        )
        # Only the first example with enough overlap counts.
        for example in self.example_words:
            shared = len(example & content_words)
            if shared >= d.EXAMPLE_MIN_OVERLAP:
                score += min(shared * d.EXAMPLE_SCORE_PER_WORD, d.EXAMPLE_SCORE_CAP)
                break
        return min(score, d.MAX_SCORE)


def _unit_interval(name: str, value: float | None, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{name} must be a number between 0.0 and 1.0, got {value!r}.")
    if not 0.0 <= value <= 1.0:  # also false for NaN
        raise ValueError(f"{name} must be between 0.0 and 1.0, got {value!r}.")
    return value


def _reject_options(explanation: str, **options: object) -> None:
    """Raise if any of ``options`` was set; they belong to the mode this ScopeCheck is not using."""
    given = [name for name, value in options.items() if value is not None]
    if given:
        raise ValueError(f"Cannot use {', '.join(given)}: {explanation}")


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
        ``ScopeCheck(agent_card=card)`` uses keyword matching only. The two modes are exclusive, so
        each has its own options (see ``__init__``).

    See ``docs/validators/detection/scope-check.md`` for error codes and result details.
    """

    def __init__(
        self,
        agent_card: Any,
        llm_client: LLMClient | None = None,
        *,
        llm_confidence_threshold: float | None = None,
        keyword_match_threshold: float | None = None,
        keyword_ambiguity_threshold: float | None = None,
        additional_context: str | None = None,
        normalize: bool = False,
    ) -> None:
        """Create a ScopeCheck.

        Args:
            agent_card: The A2A ``AgentCard``; its ``skills`` define the scope.
            llm_client: Model client for semantic evaluation, or ``None`` for keyword matching only.
                The application builds and closes it. The model, credentials and settings such as
                temperature belong to the client, not to ``ScopeCheck``. If the model call fails, the
                check fails with ``MODEL_UNAVAILABLE``; it never falls back to keywords.
            llm_confidence_threshold: LLM mode only. Minimum model confidence (0.0-1.0). Default 0.4.
            additional_context: LLM mode only. Trusted operator guidance added to the prompt.
                Whitespace-only counts as unset.
            keyword_match_threshold: Keyword mode only. Minimum keyword score (0.0-1.0). Default 0.25.
            keyword_ambiguity_threshold: Keyword mode only. Top keyword scores closer than this are
                ambiguous (0.0-1.0). Default 0.15.
            normalize: Keyword mode only. Fold cosmetic changes in the request and in the skills' tags,
                description and examples before matching: Unicode compatibility folding, zero-width and
                other format characters stripped, whitespace collapsed. Off by default, like the other
                text validators. Not available with an ``llm_client``: the model always reads the
                request as written, so it sees the same text your agent receives.

        Raises:
            TypeError: ``llm_client`` is not an ``LLMClient`` (for example a model name string), or a
                threshold is not a number.
            ValueError: An option for the other mode is set, or a threshold is outside 0.0-1.0. The
                modes never run together, so an option for the unused one would be silently ignored.
        """
        # Catches a leftover model name (``ScopeCheck(card, "gpt-4o")``) at construction, not on first use.
        if llm_client is not None and not callable(getattr(llm_client, "complete", None)):
            raise TypeError(
                f"llm_client must be an LLMClient with a complete() method, got {type(llm_client).__name__}."
            )

        additional_context = (additional_context or "").strip() or None
        if llm_client is None:
            _reject_options(
                "these are LLM-mode options but no llm_client was given, so keyword matching would ignore them.",
                llm_confidence_threshold=llm_confidence_threshold,
                additional_context=additional_context,
            )
        else:
            _reject_options(
                "these are keyword-mode options but an llm_client was given, so they would be ignored.",
                keyword_match_threshold=keyword_match_threshold,
                keyword_ambiguity_threshold=keyword_ambiguity_threshold,
                normalize=normalize or None,
            )

        self.agent_card = agent_card
        self.llm_client = llm_client
        self.llm_confidence_threshold = _unit_interval(
            "llm_confidence_threshold", llm_confidence_threshold, d.DEFAULT_LLM_CONFIDENCE_THRESHOLD
        )
        self.keyword_match_threshold = _unit_interval(
            "keyword_match_threshold", keyword_match_threshold, d.DEFAULT_KEYWORD_MATCH_THRESHOLD
        )
        self.keyword_ambiguity_threshold = _unit_interval(
            "keyword_ambiguity_threshold", keyword_ambiguity_threshold, d.DEFAULT_KEYWORD_AMBIGUITY_THRESHOLD
        )
        self.additional_context = additional_context
        # Case is not folded because the keyword matcher lowercases by itself. The other folds (NFKC,
        # format characters, whitespace) are script-safe.
        self._norm_config = NormalizationConfig.for_validators(case_sensitive=True) if normalize else None
        self.skills: list[Skill] = list(getattr(agent_card, "skills", None) or [])
        self._keyword_profiles = (
            [_KeywordProfile.build(skill, self._normalize_text) for skill in self.skills] if llm_client is None else []
        )

    async def validate(self, view: ContentView, metadata: GuardMetadata | None = None) -> ValidationResult:
        """Check the request against the agent's skills.

        ``metadata.conversation_history`` gives the model the context to read short replies such
        as "yes". An empty view passes.
        """
        if not view.items:
            return PassedResult(validator_name=self.name)
        if not self.skills:
            return self._fail("Agent has no declared capabilities", d.ERROR_NO_SKILLS_DEFINED)

        if self.llm_client is None:
            return self._keyword_validate(self._normalize_text(view.render()))
        history = metadata.conversation_history if metadata else []
        return await self._llm_validate(self.llm_client, view.render(), history)

    def _normalize_text(self, text: str) -> str:
        """Fold ``text`` for keyword matching, or return it unchanged when ``normalize`` is off."""
        return text if self._norm_config is None else apply_normalization(text, self._norm_config)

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
        # Deferred: aegis.model_clients loads httpx and jsonschema, which keyword mode never needs.
        from aegis.model_clients import ModelClientError

        try:
            result = await client.complete(self._build_messages(content, history), schema=d.RESPONSE_SCHEMA)
        except ModelClientError as error:
            # Never fall back to keywords: the two can disagree, and the caller must see the outage.
            logger.warning("ScopeCheck: model call failed (%s): %s", error.reason, error.message)
            return self._fail(
                "The scope check could not be completed.", d.ERROR_MODEL_UNAVAILABLE, reason=error.reason.value
            )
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
        content = content.lower()
        scored = (_ScoredSkill(profile.skill, profile.score(content)) for profile in self._keyword_profiles)
        ranked = sorted((entry for entry in scored if entry.score > 0), key=lambda entry: entry.score, reverse=True)
        best_score = ranked[0].score if ranked else 0.0

        if best_score < self.keyword_match_threshold or not ranked:
            available = [_skill_name(skill) for skill in self.skills]
            return self._fail(
                f"{d.OUT_OF_SCOPE_MESSAGE} Available skills: {', '.join(available)}",
                d.ERROR_OUT_OF_SCOPE,
                available_skills=available,
                best_score=best_score,
                threshold=self.keyword_match_threshold,
            )

        # Every skill that clears the match threshold and sits close to the best one is a contender.
        contenders = [
            entry
            for entry in ranked
            if entry.score >= self.keyword_match_threshold
            and best_score - entry.score < self.keyword_ambiguity_threshold
        ]
        if len(contenders) > 1:
            names = [_skill_name(entry.skill) for entry in contenders]
            return self._fail(
                f"Ambiguous request. Please clarify which skill to use: {', '.join(names)}",
                d.ERROR_AMBIGUOUS_REQUEST,
                ambiguous_skills=names,
                scores=[entry.score for entry in contenders],
                ambiguity_threshold=self.keyword_ambiguity_threshold,
            )

        best = ranked[0]
        return PassedResult(
            validator_name=self.name,
            details={
                "matched_skill_id": _skill_id(best.skill),
                "matched_skill_name": _skill_name(best.skill),
                "match_score": best.score,
                "mcp_tools": _skill_list(best.skill, "mcp_tools"),
            },
        )

    def _fail(self, message: str, code: str, **details: Any) -> FailedResult:
        return FailedResult(error_message=message, error_code=code, validator_name=self.name, details=details)
