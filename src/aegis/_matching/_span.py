"""The position of one match inside the text a matcher was given."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, order=True)
class Span:
    """A half-open ``[start, end)`` range of character offsets, as in ``text[start:end]``.

    Ordered by ``start`` and then ``end``, so ``min(spans)`` is the earliest match.

    Attributes:
        start: Offset of the first matched character.
        end: Offset one past the last matched character.
    """

    start: int
    end: int
