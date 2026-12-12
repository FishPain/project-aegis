"""Regular-expression matching that ignores zero-length matches."""

from __future__ import annotations

import re
from collections.abc import Iterator

from aegis._matching._span import Span


class PatternMatcher:
    """Find the non-empty matches of one compiled regular expression.

    Zero-length matches are skipped. A pattern such as ``x*`` matches the empty string at every
    position, and counting those would make the pattern match every text, the same class of bug
    as an empty literal term.

    The matcher adds no timeout. Python ``re`` backtracks, so a badly written pattern can take
    exponential time on crafted input (ReDoS). Patterns must come from trusted configuration, and
    the caller must bound the input size.

    Example:
        >>> PatternMatcher(re.compile(r"\\d+")).find_first("order 42")
        Span(start=6, end=8)
    """

    def __init__(self, pattern: re.Pattern[str]) -> None:
        """Wrap one compiled pattern.

        Args:
            pattern: A pattern compiled on ``str``, so classes such as ``\\w`` are Unicode-aware.
        """
        self._pattern = pattern

    def iter_spans(self, text: str) -> Iterator[Span]:
        """Yield every non-empty match, from left to right, as ``re.finditer`` finds them."""
        for match in self._pattern.finditer(text):
            if match.end() > match.start():
                yield Span(match.start(), match.end())

    def find_first(self, text: str) -> Span | None:
        """Return the earliest non-empty match, or ``None`` when there is none."""
        return next(self.iter_spans(text), None)
