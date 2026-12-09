"""The public contract a validator depends on to reach a general-purpose LLM.

A validator depends only on the :class:`LLMClient` protocol, never on a provider
SDK, an API key, or a wire format. The application builds a concrete client and
injects it. This is a structural ``Protocol`` with no base class, matching the
:class:`~aegis.Validator` contract the engine already uses.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, TypedDict, overload, runtime_checkable

# The single source of truth for the chat roles. The runtime check in
# ``_common.validate_messages`` derives its allowed set from this with ``get_args`` rather
# than restating the strings, so the type and the validation can never drift apart. One
# other place lists the roles out of necessity: the SAP client maps each role to a distinct
# SDK message class (``_sap_orchestration._build_config``); that map must gain an entry when
# a role is added here, and a missing one fails fast with a KeyError before any network call.
Role = Literal["system", "user", "assistant"]


class Message(TypedDict):
    """One chat message handed to an :class:`LLMClient`.

    The role set is fixed and text-only. Untrusted text belongs in its own ``user``
    message rather than concatenated into a ``system`` message, so a client can keep
    whatever instruction boundary its provider offers.

    Attributes:
        role: One of ``"system"``, ``"user"``, or ``"assistant"``.
        content: The message text.
    """

    role: Role
    content: str


@runtime_checkable
class LLMClient(Protocol):
    """What a validator may ask of a general-purpose LLM: prompt in, text out.

    The application builds the concrete client, fixing the model, credentials,
    temperature, token limits, and the request deadline on it at construction, then
    injects it. There is deliberately no per-call tuning and no ``**kwargs``:
    :meth:`complete` carries only semantic content, so a caller writes the same call
    shape whichever client is wired in, and credentials and tuning never leak into caller
    code. This is portability of the *call*, not of model behavior: different models and
    endpoints still answer differently, and each client documents its own supported wire
    profile and failure guarantees.

    Being ``runtime_checkable`` lets a caller confirm an object has the right shape
    with ``isinstance``. That checks only that ``name`` and ``complete`` are present,
    not that ``complete`` is async or has the right signature; static typing is what
    proves real compatibility.
    """

    @property
    def name(self) -> str:
        """A stable, human-readable identifier for this client (not the model id)."""
        ...

    @overload
    async def complete(self, messages: list[Message], *, schema: None = None) -> str: ...
    @overload
    async def complete(self, messages: list[Message], *, schema: dict[str, Any]) -> dict[str, Any]: ...
    async def complete(self, messages: list[Message], *, schema: dict[str, Any] | None = None) -> str | dict[str, Any]:
        """Run one completion and return its result.

        Args:
            messages: The chat messages, in order. Must be non-empty, and each must
                carry a supported role and string content.
            schema: When omitted, the result is the model's text as a ``str``. When a
                JSON-Schema object is given, the model is asked for JSON matching it
                and the result is a ``dict`` the client has validated locally against
                that schema. Only object-root schemas are supported.

        Returns:
            The completion text (no ``schema``) or the validated object (with a ``schema``).

        Raises:
            ValueError: If ``messages`` or ``schema`` is malformed (a caller error).
            ModelClientError: If the model does not return a usable answer: a timeout,
                a rate limit, a provider outage, a filtered response, or output that is
                missing, truncated, or invalid for the schema.
        """
        ...
