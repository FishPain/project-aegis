"""The error one model client raises when a call does not yield a usable answer.

This module is the single source of truth for the model-client error contract:
one exception type with a provider-neutral reason. A client translates its own
transport and provider failures into a :class:`ModelClientError`, so a caller
never has to catch a provider SDK's exception types or parse an error message.
"""

from __future__ import annotations

from enum import StrEnum


class ModelErrorReason(StrEnum):
    """Why a model call could not produce a usable answer.

    Provider-neutral on purpose: every client maps its own transport and provider
    failures onto one of these reasons, so a caller branches on a stable category
    instead of a provider-specific exception. A multi-state value is an enum here,
    consistent with ``ContentType`` in the engine. The set is deliberately small and
    stable: adding a member would silently break an exhaustive handler, so it is a
    considered change, not a casual one.
    """

    TIMEOUT = "timeout"
    """The call did not finish within the client's deadline."""

    UNAVAILABLE = "unavailable"
    """A transport error, an auth failure, or a 5xx: the provider was not reachable."""

    RATE_LIMIT = "rate_limit"
    """The provider refused the call with a rate-limit signal (HTTP 429)."""

    REFUSED_OR_FILTERED = "refused_or_filtered"
    """The provider filtered or declined to answer. Not proof of a policy violation."""

    INVALID_RESPONSE = "invalid_response"
    """A reply arrived but was missing, truncated, or not valid for the schema."""

    UNSUPPORTED_REQUEST = "unsupported_request"
    """The client cannot serve the request as asked."""


class ModelClientError(Exception):
    """Raised by a model client when a call does not yield a usable answer.

    Carries a provider-neutral :class:`ModelErrorReason` so a caller can decide what
    to do (retry, fail closed, surface an outage) without parsing the message or
    importing a provider SDK's exception types.

    Keep two things separate when raising it:

    1. The original cause is chained with ``raise ... from exc`` at the call site, so
       a debugger can still see the underlying provider error.
    2. The public ``message`` stays free of raw provider payloads (response bodies,
       URLs with query strings, secrets), which can carry sensitive content.

    Attributes:
        reason: The provider-neutral category of the failure.
        message: A short, safe, human-readable explanation.
    """

    def __init__(self, *, reason: ModelErrorReason | str, message: str) -> None:
        # Accept a plain string for ergonomics but normalize to the enum, so an
        # unknown reason fails loudly here (ModelErrorReason(...) raises ValueError)
        # rather than flowing through as a silent typo.
        self.reason = ModelErrorReason(reason)
        self.message = message
        super().__init__(message)
