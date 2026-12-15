"""A scripted, offline stand-in for an ``LLMClient``, shared by the ComplianceCheck tests.

Every judge test runs against this fake, so the suite is deterministic and needs no network. The
fake records each call, so a test can assert both the verdict and exactly what the validator
sent.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from typing import Any

Reply = dict[str, Any] | Callable[[list[dict[str, str]], dict[str, Any] | None], dict[str, Any]]


class ScriptedClient:
    """A fake model client that returns a scripted reply or raises a scripted error.

    Attributes:
        calls: One ``(messages, schema)`` pair per ``complete`` call, deep-copied at call time so
            later mutation by the validator cannot hide what was sent.
    """

    def __init__(
        self,
        reply: Reply | None = None,
        *,
        error: BaseException | None = None,
        delay_seconds: float = 0.0,
        name: str = "scripted-client",
    ) -> None:
        self._reply = reply
        self._error = error
        self._delay_seconds = delay_seconds
        self._name = name
        self.calls: list[tuple[list[dict[str, str]], dict[str, Any] | None]] = []

    @property
    def name(self) -> str:
        return self._name

    async def complete(self, messages, *, schema=None):
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(schema)))
        if self._delay_seconds:
            await asyncio.sleep(self._delay_seconds)
        if self._error is not None:
            raise self._error
        if callable(self._reply):
            return self._reply(messages, schema)
        return copy.deepcopy(self._reply)


def decision(rule: int, verdict: str = "allow", reason: str | None = None) -> dict[str, Any]:
    """Build one judge decision, defaulting the reason to the one that agrees with the verdict."""
    default_reason = {
        "allow": "predicate_not_matched",
        "deny": "predicate_matched",
        "uncertain": "insufficient_context",
    }
    return {"rule": rule, "verdict": verdict, "reason": reason or default_reason[verdict]}


def reply_of(*decisions: dict[str, Any]) -> dict[str, Any]:
    """Wrap decisions in the reply envelope the schema requires."""
    return {"decisions": list(decisions)}


def allow_all(topic_count: int) -> dict[str, Any]:
    """Return a valid reply that allows every topic rule."""
    return reply_of(*(decision(ordinal) for ordinal in range(topic_count)))
