"""Tests for the deterministic stage of ComplianceCheck: literal, fuzzy, and pattern rules.

Tests drive the public ``validate()`` rather than the private stage, so each one checks the
behavior a caller sees. The edge-heavy parts (boundaries, normalization, folding, the fuzzy
budget) are covered case by case.

All terms are invented, generic placeholder words.
"""

from __future__ import annotations

import time

import pytest

from aegis import ContentView, FailedResult
from aegis.validators.detection import ComplianceCheck
from aegis.validators.detection.compliance_check import LiteralRule, PatternRule
from aegis.validators.detection.compliance_check._deterministic import fuzzy_edit_budget

MATCHED = ComplianceCheck.COMPLIANCE_RULE_MATCHED
SUSPECTED = ComplianceCheck.COMPLIANCE_RULE_SUSPECTED


async def _check(text: str | ContentView, *rules, **options):
    view = text if isinstance(text, ContentView) else ContentView.from_text(text)
    return await ComplianceCheck(rules=list(rules), **options).validate(view)


async def _code(text, *rules, **options) -> str | None:
    result = await _check(text, *rules, **options)
    return result.error_code if isinstance(result, FailedResult) else None


def _literal(*terms: str, **options) -> LiteralRule:
    return LiteralRule(id="lit", terms=list(terms), **options)


def _pattern(*patterns: str) -> PatternRule:
    return PatternRule(id="pat", patterns=list(patterns))


# ---------------------------------------------------------------------------
# Literal rules: boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_code"),
    [
        ("bribe", MATCHED),  # the whole text
        ("bribe at the start", MATCHED),
        ("at the end: bribe", MATCHED),
        ("a bribe, then more", MATCHED),  # punctuation is a boundary
        ("(bribe)", MATCHED),
        ("bribery", None),  # no match inside a longer word
        ("abribe", None),
        ("bribe_list", None),  # "_" is a word character
        ("bribe2", None),  # digits are word characters
    ],
)
async def test_word_boundary_literal_matching(text, expected_code):
    assert await _code(text, _literal("bribe")) == expected_code


@pytest.mark.parametrize(("term", "text"), [("C++", "We write C++ daily"), ("a.b", "see a.b here")])
async def test_literals_with_non_word_edges_match(term, text):
    assert await _code(text, _literal(term)) == MATCHED


async def test_literal_metacharacters_have_no_regex_meaning():
    assert await _code("see axb here", _literal("a.b")) is None


async def test_substring_boundary_matches_inside_words_and_unspaced_scripts():
    assert await _code("bribery", _literal("bribe", boundary="substring")) == MATCHED
    assert await _code("这里有赌博内容", _literal("赌博", boundary="substring")) == MATCHED
    assert await _code("这里有赌博内容", _literal("赌博")) is None


async def test_multi_word_phrase_matches_across_extra_whitespace():
    assert await _code("pay by credit \t  card", _literal("credit card"), normalize=True) == MATCHED


async def test_literal_matches_regardless_of_quotation_or_negation():
    # A literal rule has no notion of context: exemptions belong in topic rules.
    assert await _code('I would never say "bribe".', _literal("bribe")) == MATCHED


async def test_match_count_counts_distinct_rules_not_occurrences():
    rules = [
        LiteralRule(id="first", terms=["bribe", "kickback"]),
        LiteralRule(id="second", terms=["cartel"]),
        LiteralRule(id="third", terms=["unused"]),
    ]
    result = await _check("bribe bribe kickback cartel", *rules)
    assert result.details["match_count"] == 2
    assert result.details["rule_ids"] == ["first", "second"]


# ---------------------------------------------------------------------------
# Normalization and case
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "BRIBE",  # case
        "ｂｒｉｂｅ",  # full-width (NFKC)
        "bri\u200bbe",  # zero-width space is stripped
        "bri\u00adbe",  # soft hyphen is stripped
    ],
)
async def test_normalization_folds_cosmetic_variants(text):
    assert await _code(text, _literal("bribe"), normalize=True) == MATCHED


@pytest.mark.parametrize(
    ("text", "term"),
    [("ｂｒｉｂｅ", "bribe"), ("bri\u200bbe", "bribe"), ("bri\u00adbe", "bribe"), ("credit  card", "credit card")],
)
async def test_normalization_is_off_by_default(text, term):
    # Matching is literal unless the operator opts in with normalize=True.
    assert await _code(text, _literal(term)) is None


async def test_casefold_treats_sharp_s_and_ss_alike():
    assert await _code("STRASSE", _literal("straße")) == MATCHED
    assert await _code("straße", _literal("STRASSE")) == MATCHED


async def test_combining_marks_compose_before_matching():
    # "e" + U+0301 composes to "é" under NFKC, so it matches the precomposed term.
    assert await _code("cafe\u0301", _literal("caf\u00e9"), normalize=True) == MATCHED


async def test_normalize_false_keeps_case_insensitive_matching():
    assert await _code("BRIBE", _literal("bribe"), normalize=False) == MATCHED
    # Without normalization a zero-width character is not stripped, so the term is split.
    assert await _code("bri\u200bbe", _literal("bribe"), normalize=False) is None


async def test_case_sensitive_applies_to_literal_and_pattern_rules():
    assert await _code("BRIBE", _literal("bribe"), case_sensitive=True) is None
    assert await _code("bribe", _literal("bribe"), case_sensitive=True) == MATCHED
    assert await _code("tkt-1", _pattern(r"TKT-\d"), case_sensitive=True) is None
    assert await _code("TKT-1", _pattern(r"TKT-\d"), case_sensitive=True) == MATCHED


async def test_homoglyphs_are_a_documented_miss():
    # Cyrillic "е" (U+0435) in place of Latin "e". Homoglyph folding is engine-level only.
    assert await _code("bribе", _literal("bribe")) is None


async def test_term_empty_after_normalization_is_rejected():
    with pytest.raises(ValueError, match="empty after normalization"):
        ComplianceCheck(rules=[_literal("\u200b\u200b")], normalize=True)


# ---------------------------------------------------------------------------
# Obfuscation folding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "term"),
    [
        ("br1b3", "bribe"),
        ("k1ckb@ck", "kickback"),
        ("b.r.i.b.e", "bribe"),
        ("i n s i d e r", "insider"),
        ("l4und3r", "launder"),
        ("1aunder", "launder"),
        ("h4ck", "hack"),
        ("$pam", "spam"),
        ("0utlaw", "outlaw"),
        ("7ax", "tax"),
        ("5cam", "scam"),
    ],
)
async def test_obfuscation_folding_catches_lookalike_spellings(text, term):
    assert await _code(text, _literal(term), fold_obfuscation=True) == MATCHED
    assert await _code(text, _literal(term)) is None  # folding is off by default


@pytest.mark.parametrize(("text", "term"), [("hack!", "hack"), ("bribe|", "bribe"), ("fraud+", "fraud")])
async def test_obfuscation_folding_keeps_trailing_punctuation_matches(text, term):
    assert await _code(text, _literal(term), fold_obfuscation=True) == MATCHED


@pytest.mark.parametrize(
    ("text", "term"),
    [("error 505 today", "sos"), ("order 1515 shipped", "isis"), ("part 5311", "sell"), ("room 7357", "test")],
)
async def test_obfuscation_folding_leaves_numbers_alone(text, term):
    # A number holds no letter, so it is never folded into a word that could match a term.
    assert await _code(text, _literal(term), fold_obfuscation=True) is None


async def test_a_one_letter_word_before_a_spaced_out_term_is_a_documented_miss():
    # The text alone cannot tell "a" + "bribe" from "abribe": the article joins the run, and the
    # folded "abribe" fails the word boundary. A different separator keeps the article apart.
    assert await _code("offer him a b r i b e now", _literal("bribe"), fold_obfuscation=True) is None
    assert await _code("offer him a b.r.i.b.e now", _literal("bribe"), fold_obfuscation=True) == MATCHED


async def test_two_letter_separator_runs_are_not_collapsed():
    assert await _code("h.a", _literal("ha"), fold_obfuscation=True) is None
    assert await _code("h.a.x", _literal("hax"), fold_obfuscation=True) == MATCHED


async def test_obfuscation_folding_never_applies_to_patterns():
    # With folding, "1" would become "i". Patterns must keep \d meaning a digit.
    rules = [_pattern(r"\bcode-\d{3}\b")]
    assert await _code("code-123", *rules, fold_obfuscation=True) == MATCHED


async def test_obfuscation_folding_rejects_case_sensitive_matching():
    with pytest.raises(ValueError, match="fold_obfuscation"):
        ComplianceCheck(rules=[_literal("bribe")], fold_obfuscation=True, case_sensitive=True)


# ---------------------------------------------------------------------------
# Fuzzy matching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("term_length", "budget"), [(5, 0), (6, 1), (9, 1), (10, 2), (20, 2)])
def test_fuzzy_edit_budget_by_term_length(term_length, budget):
    assert fuzzy_edit_budget(term_length) == budget


@pytest.mark.parametrize(
    ("term", "text", "expected_code"),
    [
        ("abcdef", "abcdeX", SUSPECTED),  # 6 characters, 1 edit: within budget
        ("abcdef", "abcdXY", None),  # 6 characters, 2 edits: one over
        ("abcdefghi", "abcdefghX", SUSPECTED),  # 9 characters, 1 edit
        ("abcdefghi", "abcdefgXY", None),
        ("abcdefghij", "abcdefghXY", SUSPECTED),  # 10 characters, 2 edits
        ("abcdefghij", "abcdefgXYZ", None),
        ("embezzlement", "embezzelment", SUSPECTED),
    ],
)
async def test_fuzzy_budget_at_and_one_over_the_edit_limit(term, text, expected_code):
    rule = LiteralRule(id="fz", terms=[term, "short"], fuzzy=True)
    assert await _code(text, rule) == expected_code


async def test_short_terms_in_a_fuzzy_rule_still_match_exactly_only():
    rule = LiteralRule(id="fz", terms=["embezzlement", "bribe"], fuzzy=True)
    assert await _code("a bride", rule) is None
    assert await _code("a bribe", rule) == MATCHED


@pytest.mark.parametrize(("term", "benign_word"), [("hack", "back"), ("spam", "scam"), ("bribe", "bride")])
async def test_measured_short_neighbors_do_not_match(term, benign_word):
    # These terms are under 6 characters, so fuzzy cannot be enabled for them on their own.
    rule = LiteralRule(id="fz", terms=[term, "embezzlement"], fuzzy=True)
    assert await _code(f"the {benign_word} door", rule) is None


async def test_documented_false_positive_insider_matches_inside():
    rule = LiteralRule(id="fz", terms=["insider"], fuzzy=True)
    result = await _check("step inside the room", rule)
    assert result.error_code == SUSPECTED
    assert result.details["edit_distance"] == 1


async def test_fuzzy_matches_multi_word_windows():
    rule = LiteralRule(id="fz", terms=["credit card"], fuzzy=True)
    assert await _code("my credit cart number", rule) == SUSPECTED


@pytest.mark.parametrize(
    "terms",
    [["hack", "spam"], ["hack!!", "spam!!!!!!", "c+++++"], ["a" * 65], ["one two three four five"]],
    ids=["too-short", "short-after-punctuation", "too-long", "too-many-words"],
)
async def test_fuzzy_requires_an_eligible_term(terms):
    with pytest.raises(ValueError, match="none of its terms is eligible for fuzzy matching"):
        ComplianceCheck(rules=[LiteralRule(id="fz", terms=terms, fuzzy=True)])


@pytest.mark.parametrize(
    ("term", "text"),
    [("hack!!", "back"), ("!!hack", "back"), ("ha--ck", "ba ck"), ("spam!!!!!!", "swim"), ("c+++++", "a")],
)
async def test_punctuation_never_makes_a_short_term_fuzzy(term, text):
    # Eligibility and the edit budget are measured on the compared form, where punctuation
    # drops out, so "hack!!" is compared as "hack" and stays exact-only. A long term in the same
    # rule keeps the rule constructible.
    rule = LiteralRule(id="fz", terms=["embezzlement", term], fuzzy=True)
    assert await _code(text, rule) is None


@pytest.mark.parametrize(
    ("term", "text", "expected_code"),
    [
        ("abcde!", "abcdX", None),  # 5 compared characters: exact only
        ("abcdef!", "abcdeX", SUSPECTED),  # 6 compared characters: 1 edit
        ("abcdefghi!!", "abcdefgXY", None),  # 9 compared characters: still 1 edit
        ("abcdefghij!", "abcdefghXY", SUSPECTED),  # 10 compared characters: 2 edits
    ],
)
async def test_length_boundaries_count_compared_characters(term, text, expected_code):
    rule = LiteralRule(id="fz", terms=["embezzlement", term], fuzzy=True)
    assert await _code(text, rule) == expected_code


@pytest.mark.parametrize(
    ("long_term", "near_miss"),
    [("x" * 65, "x" * 64 + "y"), ("alpha bravo charlie delta echo", "alpha bravo charlie delta ech")],
    ids=["over-64-characters", "over-4-words"],
)
async def test_over_the_size_limits_a_term_matches_exactly_only(long_term, near_miss):
    rule = LiteralRule(id="fz", terms=["embezzlement", long_term], fuzzy=True)
    assert await _code(long_term, rule) == MATCHED
    assert await _code(near_miss, rule) is None


async def test_terms_at_the_size_limits_are_still_fuzzy():
    rule = LiteralRule(id="fz", terms=["x" * 64, "alpha bravo charlie delta"], fuzzy=True)
    assert await _code("x" * 63 + "y", rule) == SUSPECTED
    assert await _code("alpha bravo charlie dalta", rule) == SUSPECTED


async def test_exact_match_takes_precedence_over_fuzzy():
    rules = [
        LiteralRule(id="fuzzy-rule", terms=["embezzlement"], fuzzy=True),
        LiteralRule(id="exact-rule", terms=["bribe"]),
    ]
    result = await _check("an embezzelment and a bribe", *rules)
    assert result.error_code == MATCHED
    assert result.details["rule_ids"] == ["exact-rule"]  # the fuzzy-only rule is not listed


async def test_suspected_details():
    rule = LiteralRule(id="fz", terms=["embezzlement"], fuzzy=True)
    result = await _check("an embezzelment case", rule)
    assert result.details["decision"] == "violation"
    assert result.details["match_types"] == ["fuzzy"]
    assert result.details["edit_distance"] == 2


async def test_fuzzy_distance_zero_means_the_same_words_with_different_punctuation():
    # Fuzzy matching compares words joined by single spaces, while the exact match keeps the
    # term's punctuation. So the same words with other punctuation are suspected at distance 0.
    rule = LiteralRule(id="fz", terms=["anti-bribery"], fuzzy=True)
    result = await _check("an anti bribery memo", rule)
    assert result.error_code == SUSPECTED
    assert result.details["edit_distance"] == 0


async def _elapsed_seconds(text: str, rule: LiteralRule) -> float:
    check = ComplianceCheck(rules=[rule])
    started_at = time.perf_counter()
    await check.validate(ContentView.from_text(text))
    return time.perf_counter() - started_at


# The bounds below are loose so slow CI machines do not flake. A regression to an unbanded
# distance or to per-term windows takes over 15 seconds here, so it still fails these bounds.


async def test_fuzzy_stays_fast_with_long_terms_and_long_near_matches():
    # 64 terms at the 64-character limit (the term cap), against words three edits away: one at
    # the start, one in the middle, one at the end. No shared prefix or suffix can be dropped,
    # and every row stays within the bound until the last character, so each comparison
    # computes the whole band.
    terms = ["a" * 61 + f"{index:03d}" for index in range(64)]
    text = " ".join("x" + "a" * 29 + "x" + "a" * 30 + f"{index:03d}"[:2] + "x" for index in range(500))
    assert await _elapsed_seconds(text, LiteralRule(id="fz", terms=terms, fuzzy=True)) < 5.0


async def test_fuzzy_stays_fast_with_repeated_multi_word_windows():
    # 64 four-word terms, against a text near the input cap whose windows all repeat. Each
    # window is built once and shared, not rebuilt for every term.
    terms = [f"alpha bravo charlie d{index:02d}" for index in range(64)]
    text = " ".join(["alpha", "bravo", "charlie", "dxx"] * 2_000)[:32_000]
    assert await _elapsed_seconds(text, LiteralRule(id="fz", terms=terms, fuzzy=True)) < 5.0


async def test_long_phrases_over_the_word_limit_skip_fuzzy_work():
    # Phrases over the word limit match exactly only, so a long phrase cannot make every
    # window of a long text into a comparison. The long term keeps the rule constructible.
    terms = ["embezzlement", *("a " * 1022 + f"t{index:02d}" for index in range(63))]
    text = " ".join(["b"] * 16_000)
    assert await _elapsed_seconds(text, LiteralRule(id="fz", terms=terms, fuzzy=True)) < 5.0


# ---------------------------------------------------------------------------
# Pattern rules
# ---------------------------------------------------------------------------


async def test_pattern_copy_keeps_line_structure():
    # Whitespace is not collapsed for patterns, so a line anchor still works.
    rule = PatternRule(id="pat", patterns=[r"(?m)^SECRET:"])
    assert await _code("intro\nSECRET: x", rule) == MATCHED
    assert await _code("intro SECRET: x", rule) is None


async def test_pattern_copy_is_not_case_folded():
    # Case-folding the text would turn "ß" into "ss" and break a pattern that names "ß".
    assert await _code("Straße", _pattern("ß")) == MATCHED


async def test_pattern_ignorecase_and_inline_override():
    assert await _code("tkt-123", _pattern(r"TKT-\d+")) == MATCHED
    assert await _code("pii", _pattern(r"(?-i:PII)")) is None
    assert await _code("PII", _pattern(r"(?-i:PII)")) == MATCHED


async def test_pattern_search_semantics_and_anchors():
    assert await _code("before TKT-1 after", _pattern(r"TKT-\d")) == MATCHED
    assert await _code("before TKT-1 after", _pattern(r"^TKT-\d$")) is None


async def test_pattern_word_boundary_is_unicode_aware():
    assert await _code("naïve", _pattern(r"\bnaïve\b")) == MATCHED
    assert await _code("naïveté", _pattern(r"\bnaïve\b")) is None


async def test_zero_length_matches_are_ignored():
    # "(?=x)" never matches the empty string, so it is accepted, but its matches are empty.
    assert await _code("xxx", _pattern(r"(?=x)")) is None


async def test_pattern_copy_strips_format_characters_under_normalize():
    assert await _code("TKT\u200b-1", _pattern(r"TKT-\d"), normalize=True) == MATCHED
    assert await _code("TKT\u200b-1", _pattern(r"TKT-\d"), normalize=False) is None


async def test_literal_and_pattern_hits_are_reported_together():
    rules = [LiteralRule(id="lit", terms=["bribe"]), PatternRule(id="pat", patterns=[r"TKT-\d"])]
    result = await _check("bribe TKT-1", *rules)
    assert result.details["match_types"] == ["literal", "pattern"]
    assert result.details["rule_ids"] == ["lit", "pat"]


@pytest.mark.parametrize(
    "pattern",
    [r"\bTKT-\d{6}\b", r"(?>[a-z]+)-internal\b", r"\b[A-Z]{2}\d++\b"],
)
async def test_patterns_in_the_recommended_style_stay_fast_on_pathological_input(pattern):
    # Patterns written the way the doc page recommends (bounded repetition, atomic groups,
    # possessive quantifiers). Each must finish quickly on input built to make a backtracking
    # engine work hard: long runs of near-matches at the input cap.
    pathological_text = ("a" * 64 + "!") * 500
    started_at = time.perf_counter()
    await _check(pathological_text[:32_000], _pattern(pattern))
    assert time.perf_counter() - started_at < 1.0
