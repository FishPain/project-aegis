"""Literal term matching, on word boundaries or as a plain substring."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Literal

from aegis._matching._span import Span

Boundary = Literal["word", "substring"]
"""How a literal term must sit in the text to count as a match.

- ``"word"``: the term must not be flanked by a word character (``\\w``) on either side.
- ``"substring"``: any occurrence counts, for scripts written without spaces (Chinese, Thai).
"""


class LiteralMatcher:
    """Find the occurrences of one literal term in a text.

    The term is literal text, never a regular expression: ``C++`` and ``a.b`` match those exact
    characters.

    Word mode uses the lookarounds ``(?<!\\w)`` and ``(?!\\w)`` instead of ``\\b``. ``\\b`` is
    defined relative to the term's own edge characters, so it never matches after the final
    ``+`` of ``C++`` when a space follows. The lookarounds mean "not flanked by a word character"
    for every term, which is the boundary we want. They are an approximation of Unicode UAX #29
    word segmentation, not linguistic segmentation.

    Example:
        >>> LiteralMatcher("cat", boundary="word").find_first("category, cat")
        Span(start=10, end=13)
    """

    def __init__(self, term: str, *, boundary: Boundary) -> None:
        """Prepare the matcher for one term.

        Args:
            term: The literal text to find. It is matched exactly as given, so normalize it the
                same way as the text first when both should be folded.
            boundary: ``"word"`` or ``"substring"`` (see :data:`Boundary`).

        Raises:
            ValueError: If ``term`` is empty (an empty needle occurs in every text), or if
                ``boundary`` is not a supported value.
        """
        if not term:
            raise ValueError("A literal term must not be empty.")
        if boundary not in ("word", "substring"):
            raise ValueError(f"boundary must be 'word' or 'substring', got {boundary!r}.")
        self._term = term
        self._word_pattern = re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)") if boundary == "word" else None

    def iter_spans(self, text: str) -> Iterator[Span]:
        """Yield every non-overlapping occurrence of the term, from left to right."""
        if self._word_pattern is not None:
            for match in self._word_pattern.finditer(text):
                yield Span(match.start(), match.end())
            return

        start = text.find(self._term)
        while start != -1:
            end = start + len(self._term)
            yield Span(start, end)
            start = text.find(self._term, end)

    def find_first(self, text: str) -> Span | None:
        """Return the earliest occurrence of the term, or ``None`` when it does not occur."""
        return next(self.iter_spans(text), None)
