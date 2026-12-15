"""Unit tests for the private shared matching core, ``aegis._matching``.

Each matcher reports spans, so these tests pin positions as well as presence: a detector only
needs presence, but a future redactor will rely on the exact spans.
"""

from __future__ import annotations

import itertools
import random
import re
import time

import pytest

from aegis._matching import (
    FuzzyMatch,
    FuzzyMatcher,
    LiteralMatcher,
    PatternMatcher,
    Span,
    Window,
    Word,
    bounded_levenshtein,
    comparison_text,
    distinct_windows,
    split_words,
)

# ---------------------------------------------------------------------------
# LiteralMatcher
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_spans"),
    [
        ("cat", [Span(0, 3)]),
        ("a cat sat", [Span(2, 5)]),
        ("cat, cat!", [Span(0, 3), Span(5, 8)]),
        ("category", []),  # Scunthorpe: no match inside a longer word
        ("bobcat", []),
        ("cat_food", []),  # "_" is a word character
        ("cat9", []),  # digits are word characters
    ],
)
def test_word_mode_matches_only_unflanked_occurrences(text, expected_spans):
    assert list(LiteralMatcher("cat", boundary="word").iter_spans(text)) == expected_spans


@pytest.mark.parametrize(("term", "text"), [("c++", "I like c++ a lot"), ("c++", "c++"), ("a.b", "see a.b here")])
def test_word_mode_handles_terms_with_non_word_edges(term, text):
    # A plain \b would fail after the final "+" of "c++"; the lookarounds do not.
    assert LiteralMatcher(term, boundary="word").find_first(text) is not None


def test_terms_are_literal_not_regex():
    assert LiteralMatcher("a.b", boundary="word").find_first("axb") is None
    assert LiteralMatcher("a.b", boundary="substring").find_first("axb") is None


def test_substring_mode_matches_anywhere_without_overlap():
    matcher = LiteralMatcher("aa", boundary="substring")
    assert list(matcher.iter_spans("aaaa")) == [Span(0, 2), Span(2, 4)]
    assert LiteralMatcher("cat", boundary="substring").find_first("category") == Span(0, 3)


def test_substring_mode_matches_scripts_without_spaces():
    assert LiteralMatcher("赌博", boundary="substring").find_first("这里有赌博内容") == Span(3, 5)
    assert LiteralMatcher("赌博", boundary="word").find_first("这里有赌博内容") is None


def test_find_first_returns_none_when_absent():
    assert LiteralMatcher("cat", boundary="word").find_first("dog") is None


@pytest.mark.parametrize(("term", "boundary"), [("", "word"), ("cat", "token")])
def test_literal_matcher_rejects_bad_arguments(term, boundary):
    with pytest.raises(ValueError):
        LiteralMatcher(term, boundary=boundary)


# ---------------------------------------------------------------------------
# PatternMatcher
# ---------------------------------------------------------------------------


def test_pattern_matcher_reports_non_empty_spans():
    matcher = PatternMatcher(re.compile(r"\d+"))
    assert list(matcher.iter_spans("a1 b22")) == [Span(1, 2), Span(4, 6)]


def test_pattern_matcher_skips_zero_length_matches():
    matcher = PatternMatcher(re.compile(r"x*"))
    assert list(matcher.iter_spans("abc")) == []
    assert list(matcher.iter_spans("axxb")) == [Span(1, 3)]


# ---------------------------------------------------------------------------
# Levenshtein and fuzzy matching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "target", "max_distance", "expected"),
    [
        ("same", "same", 0, 0),
        ("kitten", "sitting", 3, 3),
        ("kitten", "sitting", 2, None),  # one over the bound
        ("insider", "inside", 1, 1),
        ("abc", "abcdef", 2, None),  # length filter alone rules it out
        ("", "ab", 2, 2),
        ("embezzelment", "embezzlement", 2, 2),
    ],
)
def test_bounded_levenshtein(source, target, max_distance, expected):
    assert bounded_levenshtein(source, target, max_distance) == expected
    assert bounded_levenshtein(target, source, max_distance) == expected


def test_bounded_levenshtein_rejects_negative_bound():
    with pytest.raises(ValueError):
        bounded_levenshtein("a", "b", -1)


def _full_levenshtein(source: str, target: str) -> int:
    """An independent, unoptimized reference: the full dynamic-programming table."""
    previous_row = list(range(len(target) + 1))
    for source_index, source_char in enumerate(source, start=1):
        current_row = [source_index]
        for target_index, target_char in enumerate(target, start=1):
            current_row.append(
                min(
                    previous_row[target_index] + 1,
                    current_row[target_index - 1] + 1,
                    previous_row[target_index - 1] + (source_char != target_char),
                )
            )
        previous_row = current_row
    return previous_row[-1]


def _expected_bounded(source: str, target: str, max_distance: int) -> int | None:
    distance = _full_levenshtein(source, target)
    return distance if distance <= max_distance else None


def test_bounded_levenshtein_agrees_with_the_full_table_on_every_small_pair():
    strings = ["".join(chars) for length in range(5) for chars in itertools.product("ab", repeat=length)]
    for source, target in itertools.product(strings, repeat=2):
        for max_distance in range(4):
            assert bounded_levenshtein(source, target, max_distance) == _expected_bounded(source, target, max_distance)


def test_bounded_levenshtein_agrees_with_the_full_table_on_random_pairs():
    rng = random.Random(20261212)  # a fixed seed keeps the cases reproducible
    for _ in range(5_000):
        source = "".join(rng.choice("abc") for _ in range(rng.randint(0, 12)))
        target = "".join(rng.choice("abc") for _ in range(rng.randint(0, 12)))
        max_distance = rng.randint(0, 4)
        assert bounded_levenshtein(source, target, max_distance) == _expected_bounded(source, target, max_distance)


def test_bounded_levenshtein_work_grows_linearly_with_length():
    # Equal-length strings that differ only in their last character keep every row within the
    # bound until the end, the worst case for the early exit. The banded table keeps each
    # comparison linear in the length: about 10,000 cells here, not 4 million.
    source = "a" * 2047 + "x"
    target = "a" * 2047 + "y"
    started_at = time.perf_counter()
    assert bounded_levenshtein(source, target, 2) == 1
    assert time.perf_counter() - started_at < 0.1


def test_split_words_keeps_positions():
    assert split_words("hi, you_2!") == (Word("hi", Span(0, 2)), Word("you_2", Span(4, 9)))


def _closest(matcher: FuzzyMatcher, text: str) -> FuzzyMatch | None:
    return matcher.find_closest(distinct_windows(split_words(text), matcher.word_count))


def test_comparison_text_keeps_only_words_joined_by_single_spaces():
    assert comparison_text("anti-bribery") == "anti bribery"
    assert comparison_text("  hack!!  ") == "hack"
    assert comparison_text("!!!") == ""


def test_distinct_windows_keep_first_occurrences_in_order():
    windows = distinct_windows(split_words("a b a b c"), 2)
    assert windows == (Window("a b", Span(0, 3)), Window("b a", Span(2, 5)), Window("b c", Span(6, 9)))
    assert distinct_windows(split_words("a"), 2) == ()
    with pytest.raises(ValueError):
        distinct_windows(split_words("a"), 0)


def test_fuzzy_matcher_finds_single_word_within_budget():
    matcher = FuzzyMatcher("embezzlement", max_edits=2)
    assert _closest(matcher, "an embezzelment case") == FuzzyMatch(Span(3, 15), 2)


def test_fuzzy_matcher_compares_multi_word_windows():
    matcher = FuzzyMatcher("credit card", max_edits=1)
    assert matcher.word_count == 2
    assert _closest(matcher, "my credit cart was used") == FuzzyMatch(Span(3, 14), 1)


def test_fuzzy_matcher_prefers_closest_then_earliest():
    matcher = FuzzyMatcher("launder", max_edits=1)
    # "lander" (distance 1) comes first, then the exact "launder" (distance 0).
    assert _closest(matcher, "lander launder") == FuzzyMatch(Span(7, 14), 0)
    # Two words at the same distance: the earlier one wins.
    assert _closest(matcher, "lander launders") == FuzzyMatch(Span(0, 6), 1)


def test_fuzzy_matcher_returns_none_outside_budget_or_too_few_words():
    matcher = FuzzyMatcher("credit card", max_edits=1)
    assert _closest(matcher, "credit") is None
    assert _closest(matcher, "debit cord") is None


@pytest.mark.parametrize(("term", "max_edits"), [("!!!", 1), ("word", -1)])
def test_fuzzy_matcher_rejects_bad_arguments(term, max_edits):
    with pytest.raises(ValueError):
        FuzzyMatcher(term, max_edits=max_edits)
