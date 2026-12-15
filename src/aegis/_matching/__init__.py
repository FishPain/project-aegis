"""Private, shared text-matching core for the detection validators.

Several validators need the same building blocks: find a literal term on word boundaries or as a
substring, find the non-empty matches of a regular expression, and find words that are within a
small edit distance of a term. Each matcher lives here once so the validators cannot drift apart.

Every matcher reports :class:`Span` positions (start and end offsets in the text it was given)
rather than a plain yes or no. A detector only needs to know that a span exists, but a future
redactor needs the positions to replace the match, and it can reuse these matchers unchanged.
The spans index the exact string passed in, which is usually a normalized matching copy, not
the caller's original text.

Nothing here is public API.
"""

from aegis._matching._fuzzy import (
    FuzzyMatch,
    FuzzyMatcher,
    Window,
    Word,
    bounded_levenshtein,
    comparison_text,
    distinct_windows,
    split_words,
)
from aegis._matching._literal import Boundary, LiteralMatcher
from aegis._matching._pattern import PatternMatcher
from aegis._matching._span import Span

__all__ = [
    "Boundary",
    "FuzzyMatch",
    "FuzzyMatcher",
    "LiteralMatcher",
    "PatternMatcher",
    "Span",
    "Window",
    "Word",
    "bounded_levenshtein",
    "comparison_text",
    "distinct_windows",
    "split_words",
]
