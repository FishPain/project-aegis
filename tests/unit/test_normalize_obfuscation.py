"""Unit tests for the opt-in obfuscation-folding strategy of ``aegis._normalize``.

The cases mirror the fold's two steps: the collapse of spaced-out letters, then the look-alike
map inside tokens that hold a letter (with symbols mapped only before a letter or digit).
Ordinary text that must stay unchanged, numbers above all, is pinned too, because over-folding
is the strategy's main risk.
"""

from __future__ import annotations

import pytest

from aegis._normalize import NormalizationConfig, normalize
from aegis._normalize._obfuscation import fold_obfuscation


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("x0", "xo"),
        ("x1", "xi"),
        ("l", "i"),
        ("x3", "xe"),
        ("x4", "xa"),
        ("x5", "xs"),
        ("x7", "xt"),
        ("br1b3", "bribe"),
        ("l4und3r", "iaunder"),
        ("1aunder", "iaunder"),
        ("launder", "iaunder"),  # both sides fold, so the plain term folds the same way
        ("h4ck", "hack"),
        ("fr@ud", "fraud"),
        ("$pam", "spam"),
        ("!nsider", "insider"),
        ("|nsider", "insider"),
        ("+ax", "tax"),
    ],
)
def test_lookalikes_map_to_canonical_letters(text, expected):
    assert fold_obfuscation(text) == expected


@pytest.mark.parametrize("text", ["hack!", "bribe|", "fraud+", "c++", "$", "a @ b", "wow!!"])
def test_symbols_not_followed_by_a_letter_or_digit_are_kept(text):
    # Mapping trailing punctuation would turn "hack!" into "hacki" and break word matches.
    assert fold_obfuscation(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("b.r.i.b.e", "bribe"),
        ("i n s i d e r", "insider"),
        ("b-r-i-b-e", "bribe"),
        ("b_r_i_b_e", "bribe"),
        ("b*r*i*b*e", "bribe"),
        ("a.b.c", "abc"),  # three letters: the shortest run that collapses
        ("pay a b.r.i.b.e now", "pay a bribe now"),  # a mixed separator ends the run
        ("x y.z.w", "x yzw"),
        ("b r 1 b 3", "bribe"),  # runs collapse first, so the joined token then folds
    ],
)
def test_runs_of_three_or_more_spaced_letters_collapse(text, expected):
    assert fold_obfuscation(text) == expected


@pytest.mark.parametrize("text", ["a b", "a.b", "i am ok", "b..r..i", "e.g. this", "word by word"])
def test_ordinary_text_and_short_runs_are_unchanged(text):
    assert fold_obfuscation(text) == text


@pytest.mark.parametrize(
    "text",
    ["error 505 today", "order 1515", "room 7357", "$500", "+1 415", "@2024", "0.75", "2024-01-05"],
)
def test_tokens_without_a_letter_are_unchanged(text):
    # A disguised word such as "br1b3" mixes look-alikes with real letters. A number has none, so
    # folding it would only let "505" match the term "sos".
    assert fold_obfuscation(text) == text


def test_spaced_out_digits_collapse_into_a_number_that_stays_a_number():
    assert fold_obfuscation("call 5 5 5 1 2 3") == "caii 555123"


def test_fold_is_off_in_every_preset():
    assert NormalizationConfig().fold_obfuscation is False
    assert NormalizationConfig.for_engine().fold_obfuscation is False
    assert NormalizationConfig.for_validators().fold_obfuscation is False


def test_fold_runs_after_casefold_so_uppercase_lookalikes_fold():
    config = NormalizationConfig(unicode_form=None, casefold=True, fold_obfuscation=True)
    assert normalize("LAUNDER", config) == "iaunder"
    assert normalize("BR1B3", config) == "bribe"


def test_fold_combines_with_the_validator_preset():
    config = NormalizationConfig(
        unicode_form="NFKC",
        strip_format_chars=True,
        collapse_whitespace=True,
        casefold=True,
        fold_obfuscation=True,
    )
    # Full-width digits fold to ASCII under NFKC first, then to letters.
    assert normalize("ＢＲ１Ｂ３", config) == "bribe"
