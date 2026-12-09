"""Unit tests for the model-client error contract."""

from __future__ import annotations

import pytest

from aegis.model_clients import ModelClientError, ModelErrorReason


def test_reason_string_is_normalized_to_enum():
    error = ModelClientError(reason="timeout", message="took too long")
    assert error.reason is ModelErrorReason.TIMEOUT
    assert str(error) == "took too long"


def test_reason_enum_is_accepted_directly():
    error = ModelClientError(reason=ModelErrorReason.RATE_LIMIT, message="slow down")
    assert error.reason is ModelErrorReason.RATE_LIMIT


def test_access_denied_reason_round_trips():
    # ACCESS_DENIED is part of the frozen reason set: a client raises it for a credential
    # or permission failure, and its string value normalizes back to the member.
    error = ModelClientError(reason="access_denied", message="denied")
    assert error.reason is ModelErrorReason.ACCESS_DENIED


def test_unknown_reason_is_rejected():
    # An unknown reason fails loudly at construction rather than flowing through as a typo.
    with pytest.raises(ValueError):
        ModelClientError(reason="not_a_reason", message="x")


def test_cause_is_preserved_without_leaking_into_the_message():
    try:
        try:
            raise RuntimeError("raw provider detail with a secret")
        except RuntimeError as provider_error:
            raise ModelClientError(
                reason=ModelErrorReason.UNAVAILABLE,
                message="The model endpoint could not be reached.",
            ) from provider_error
    except ModelClientError as error:
        # The cause is chained for debugging, but the raw provider text stays out of
        # the public, safe-to-show message.
        assert isinstance(error.__cause__, RuntimeError)
        assert "secret" not in error.message
