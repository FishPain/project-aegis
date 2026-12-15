"""Typo-tolerant matching: find words within a small edit distance of a term.

The work is split so a caller can share it across many terms:

1. :func:`split_words` splits the text once.
2. :func:`distinct_windows` builds each distinct window of N consecutive words once, for every
   term with N words.
3. Each :class:`FuzzyMatcher` compares its term only with those distinct windows.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from aegis._matching._span import Span

# The same word-character definition the literal matcher's boundaries use, so a fuzzy window
# and a word-boundary match agree on where a word starts and ends.
_WORD = re.compile(r"\w+")


@dataclass(frozen=True)
class Word:
    """One word of a text, with its position.

    Attributes:
        text: The word's characters.
        span: Where the word sits in the text it was split from.
    """

    text: str
    span: Span


@dataclass(frozen=True)
class Window:
    """A run of consecutive words, joined by single spaces, with its position.

    Attributes:
        text: The window's words, joined by single spaces.
        span: From the start of the first word to the end of the last word.
    """

    text: str
    span: Span


@dataclass(frozen=True)
class FuzzyMatch:
    """The closest word or word window found for a fuzzy term.

    Attributes:
        span: From the start of the first word to the end of the last word of the window.
        distance: The Levenshtein distance between the window and the term.
    """

    span: Span
    distance: int


def split_words(text: str) -> tuple[Word, ...]:
    """Split ``text`` into its runs of word characters (``\\w+``), in order."""
    return tuple(Word(match.group(), Span(match.start(), match.end())) for match in _WORD.finditer(text))


def comparison_text(term: str) -> str:
    """Return the form of ``term`` a :class:`FuzzyMatcher` compares: its words joined by spaces.

    Punctuation and extra spacing drop out, so ``anti-bribery`` and ``hack!!`` are compared as
    ``anti bribery`` and ``hack``. A caller that sets an edit budget by term length should
    measure this form, because it is the one the budget applies to.

    Example:
        >>> comparison_text("hack!!")
        'hack'
    """
    return " ".join(_WORD.findall(term))


def distinct_windows(words: Sequence[Word], word_count: int) -> tuple[Window, ...]:
    """Return each distinct window of ``word_count`` consecutive words, in order of first occurrence.

    A repeated window keeps only its first occurrence, which is the one that wins a tie. Build
    the windows once per word count and share them across every matcher with that word count,
    so a long text is never joined into windows once per term.

    Args:
        words: The text's words, from :func:`split_words`.
        word_count: How many consecutive words each window holds. Must be at least 1.

    Example:
        >>> [window.text for window in distinct_windows(split_words("a b a b"), 2)]
        ['a b', 'b a']
    """
    if word_count < 1:
        raise ValueError(f"word_count must be at least 1, got {word_count}.")
    windows: list[Window] = []
    seen_texts: set[str] = set()
    for start_index in range(len(words) - word_count + 1):
        window_words = words[start_index : start_index + word_count]
        text = " ".join(word.text for word in window_words)
        if text in seen_texts:
            continue
        seen_texts.add(text)
        windows.append(Window(text, Span(window_words[0].span.start, window_words[-1].span.end)))
    return tuple(windows)


def bounded_levenshtein(source: str, target: str, max_distance: int) -> int | None:
    """Return the Levenshtein distance between two strings, or ``None`` if it exceeds a bound.

    Levenshtein distance counts the single-character insertions, deletions, and substitutions
    needed to turn one string into the other. Four shortcuts bound the work:

    1. A length filter: when the lengths differ by more than ``max_distance``, the distance must
       exceed it too, so no table is computed.
    2. Common ends: a shared prefix and suffix never change the distance, so they are dropped
       first, using C-speed slice comparisons. A near match usually differs in only a few places.
    3. A diagonal band: a cell more than ``max_distance`` columns off the diagonal already holds a
       distance over the bound, so each row computes only the ``2 * max_distance + 1`` cells
       around the diagonal. The work grows with the string length times the bound, never with
       the square of the length.
    4. An early exit: the smallest cell of a row is a lower bound for the final distance, so the
       scan stops as soon as every cell of a row is over the bound.

    Args:
        source: The first string.
        target: The second string.
        max_distance: The largest distance worth reporting. Must not be negative.

    Returns:
        The distance when it is at most ``max_distance``, otherwise ``None``.

    Example:
        >>> bounded_levenshtein("embezzelment", "embezzlement", 2)
        2
    """
    if max_distance < 0:
        raise ValueError(f"max_distance must not be negative, got {max_distance}.")
    if abs(len(source) - len(target)) > max_distance:
        return None
    if source == target:
        return 0
    prefix_length = _common_prefix_length(source, target)
    source, target = source[prefix_length:], target[prefix_length:]
    suffix_length = _common_suffix_length(source, target)
    source, target = source[: len(source) - suffix_length], target[: len(target) - suffix_length]

    # Band cell ``offset`` of row ``i`` holds the distance between source[:i] and target[:j],
    # where j = i + offset - max_distance. Any value over the bound is stored as ``over``, so the
    # numbers stay small and an off-band cell reads as "too far".
    over = max_distance + 1
    band_width = 2 * max_distance + 1
    previous_band = [offset - max_distance if offset >= max_distance else over for offset in range(band_width)]
    for source_index in range(1, len(source) + 1):
        source_char = source[source_index - 1]
        current_band = [over] * band_width
        for offset in range(band_width):
            target_index = source_index + offset - max_distance
            if target_index < 0 or target_index > len(target):
                continue
            if target_index == 0:
                current_band[offset] = min(source_index, over)
                continue
            substitution_cost = 0 if source_char == target[target_index - 1] else 1
            # The three neighbors: diagonal (same offset in the previous row), above (one offset
            # further right in the previous row), and left (one offset back in this row).
            distance = previous_band[offset] + substitution_cost
            if offset + 1 < band_width:
                distance = min(distance, previous_band[offset + 1] + 1)
            if offset > 0:
                distance = min(distance, current_band[offset - 1] + 1)
            current_band[offset] = min(distance, over)
        if min(current_band) > max_distance:
            return None
        previous_band = current_band

    distance = previous_band[len(target) - len(source) + max_distance]
    return distance if distance <= max_distance else None


def _common_prefix_length(first: str, second: str) -> int:
    # A binary search over slice comparisons: O(log n) Python steps, each a C-speed comparison.
    low, high = 0, min(len(first), len(second))
    while low < high:
        middle = (low + high + 1) // 2
        if first[:middle] == second[:middle]:
            low = middle
        else:
            high = middle - 1
    return low


def _common_suffix_length(first: str, second: str) -> int:
    # The same binary search as _common_prefix_length, over the ends of the strings.
    low, high = 0, min(len(first), len(second))
    while low < high:
        middle = (low + high + 1) // 2
        if first[len(first) - middle :] == second[len(second) - middle :]:
            low = middle
        else:
            high = middle - 1
    return low


class FuzzyMatcher:
    """Find the word, or window of consecutive words, closest to one term.

    A one-word term is compared with each distinct word of the text. A multi-word term is
    compared with each window of the same number of consecutive words, joined by single spaces,
    so ``credit card`` is compared with ``credit cards`` and ``credit crad``.

    The caller chooses the edit budget and any limit on term size. This matcher only applies
    them; deciding how many edits a term may tolerate, and which terms are worth fuzzy matching,
    is policy, and it belongs to the validator.

    Example:
        >>> matcher = FuzzyMatcher("embezzlement", max_edits=2)
        >>> windows = distinct_windows(split_words("an embezzelment case"), matcher.word_count)
        >>> matcher.find_closest(windows)
        FuzzyMatch(span=Span(start=3, end=15), distance=2)
    """

    def __init__(self, term: str, *, max_edits: int) -> None:
        """Prepare the matcher for one term.

        Args:
            term: The term, already normalized the same way as the text it will be matched in.
                It is compared in its :func:`comparison_text` form.
            max_edits: The largest edit distance that still counts as a match. ``0`` means an
                exact word match only.

        Raises:
            ValueError: If ``term`` contains no word characters, or ``max_edits`` is negative.
        """
        target = comparison_text(term)
        if not target:
            raise ValueError("A fuzzy term must contain at least one word character.")
        if max_edits < 0:
            raise ValueError(f"max_edits must not be negative, got {max_edits}.")
        self._target = target
        self._word_count = target.count(" ") + 1
        self._max_edits = max_edits

    @property
    def word_count(self) -> int:
        """Return how many words the term has, which is the window size it is compared with."""
        return self._word_count

    def find_closest(self, windows: Sequence[Window]) -> FuzzyMatch | None:
        """Return the closest window within the edit budget, or ``None`` if there is none.

        Ties go to the earliest window.

        Args:
            windows: The text's distinct windows of :attr:`word_count` words, from
                :func:`distinct_windows`, in order of first occurrence.
        """
        closest: FuzzyMatch | None = None
        for window in windows:
            distance = bounded_levenshtein(window.text, self._target, self._max_edits)
            if distance is not None and (closest is None or distance < closest.distance):
                closest = FuzzyMatch(window.span, distance)
                if distance == 0:
                    break
        return closest
