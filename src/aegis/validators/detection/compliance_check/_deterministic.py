"""The deterministic stage: literal and pattern rules, checked against prepared matching copies.

Each rule kind matches its own private copy of the candidate text, because the two kinds need
different preparation:

- The **literal copy** is NFKC-normalized, stripped of format characters, and
  whitespace-collapsed (with ``normalize``), case-folded (unless ``case_sensitive``), and
  optionally obfuscation-folded. Every literal term is prepared the same way at construction,
  so a term and the text always compare in the same form.
- The **pattern copy** gets the first two steps only (with ``normalize``). Collapsing
  whitespace would break patterns that rely on line structure, and case-folding would break
  patterns that contain uppercase letters. Case-insensitivity comes from ``re.IGNORECASE``.

Neither copy ever leaves this module, and the caller's text is never changed.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal

from aegis._matching import (
    FuzzyMatcher,
    LiteralMatcher,
    PatternMatcher,
    Window,
    comparison_text,
    distinct_windows,
    split_words,
)
from aegis._normalize import NormalizationConfig
from aegis._normalize import normalize as apply_normalization
from aegis.validators.detection.compliance_check._rules import LiteralRule, PatternRule

FUZZY_MIN_TERM_CHARS: Final = 6
"""The shortest term, in comparison characters, that fuzzy matching applies to."""

FUZZY_MAX_TERM_CHARS: Final = 64
"""The longest term, in comparison characters, that fuzzy matching applies to.

Fuzzy matching is meant for distinctive words and short phrases. The cap, with
:data:`FUZZY_MAX_TERM_WORDS`, bounds the work of one call: each comparison computes at most the
term length times the band width, which is 5 cells at the 2-edit budget, and each distinct
window is at most four words long.
"""

FUZZY_MAX_TERM_WORDS: Final = 4
"""The most words a term may have for fuzzy matching to apply to it."""

MAX_COPY_EXPANSION: Final = 4
"""How many times longer than the input limit a prepared copy may grow before it is rejected.

Normalization can lengthen text: NFKC expands U+FDFA into 18 characters, and case-folding turns
``ß`` into ``ss``. The cap bounds the matching work without ever scanning a truncated copy.
"""

MatchType = Literal["literal", "pattern", "fuzzy"]


def fuzzy_edit_budget(term_length: int) -> int:
    """Return how many edits a term of ``term_length`` comparison characters may tolerate.

    The length is measured on the term's comparison form (its words joined by single spaces), the
    form the budget is applied to. Punctuation therefore cannot lengthen a short term into a
    longer budget: ``hack!!`` is compared as ``hack``, which matches exactly only.

    The budget is deliberately stricter than common search defaults. Measured against an English
    word list, allowing one edit on short words matched many benign neighbors (``hack`` and
    ``back``, ``spam`` and ``scam``, ``bribe`` and ``bride``), so:

    1. Terms under 6 characters match exactly only.
    2. Terms of 6 to 9 characters tolerate 1 edit.
    3. Terms of 10 or more characters tolerate 2 edits.

    Some benign neighbors remain at this budget (``insider`` matches ``inside``), which is why
    fuzzy matching is opt-in per rule and reported under its own, weaker code.
    """
    if term_length < FUZZY_MIN_TERM_CHARS:
        return 0
    if term_length < 10:
        return 1
    return 2


@dataclass(frozen=True)
class RuleHit:
    """One deterministic rule that matched, identified by its position in the policy.

    Attributes:
        rule_index: The rule's position in the validator's ``rules``, used to report the rule id
            in configuration order.
        match_type: How the rule matched: ``"literal"``, ``"pattern"``, or ``"fuzzy"``.
        edit_distance: For a fuzzy hit, the distance of the rule's closest match. ``None`` for an
            exact hit.
    """

    rule_index: int
    match_type: MatchType
    edit_distance: int | None = None


@dataclass(frozen=True)
class OversizedCopy:
    """A prepared copy grew past its limit, so the text was not scanned.

    Attributes:
        length: The prepared copy's length in characters.
        limit: The largest allowed length.
    """

    length: int
    limit: int


@dataclass(frozen=True)
class DeterministicFindings:
    """What the deterministic stage found in one candidate.

    At most one of the two tuples is non-empty. Fuzzy matching runs only when no rule matched
    exactly, because an exact hit is already conclusive and a fuzzy-only rule is not reported
    alongside it.

    Attributes:
        exact_hits: Rules with at least one exact literal or pattern match, in policy order.
        fuzzy_hits: Fuzzy-enabled rules whose only matches were fuzzy, in policy order.
    """

    exact_hits: tuple[RuleHit, ...] = ()
    fuzzy_hits: tuple[RuleHit, ...] = ()


@dataclass(frozen=True)
class _PreparedLiteralRule:
    """A literal rule's matchers. ``fuzzy_matchers`` is empty unless the rule sets ``fuzzy``."""

    rule_index: int
    exact_matchers: tuple[LiteralMatcher, ...]
    fuzzy_matchers: tuple[FuzzyMatcher, ...]


@dataclass(frozen=True)
class _PreparedPatternRule:
    rule_index: int
    matchers: tuple[PatternMatcher, ...]


class DeterministicStage:
    """Prepare the literal and pattern rules once, then check candidate texts against them.

    The stage keeps no state between calls, so one instance can serve concurrent validations.
    """

    def __init__(
        self,
        indexed_rules: Sequence[tuple[int, LiteralRule | PatternRule]],
        *,
        normalize: bool,
        case_sensitive: bool,
        fold_obfuscation: bool,
        max_input_chars: int,
    ) -> None:
        """Prepare every term and pattern for matching.

        Args:
            indexed_rules: The literal and pattern rules, each paired with its position in the
                full policy.
            normalize: Apply Unicode NFKC normalization and strip format characters (and, for
                the literal copy, collapse whitespace).
            case_sensitive: When ``False``, case-fold the literal copy and compile patterns with
                ``re.IGNORECASE``.
            fold_obfuscation: Obfuscation-fold the literal copy and every term.
            max_input_chars: The validator's input limit. A prepared copy may be at most
                :data:`MAX_COPY_EXPANSION` times longer.

        Raises:
            ValueError: If a term is empty after preparation (it would match every text), or a
                fuzzy-enabled rule has no eligible term (6 to 64 comparison characters and at
                most 4 words), so the setting would silently do nothing.
        """
        self._literal_config = _literal_copy_config(
            normalize=normalize,
            case_sensitive=case_sensitive,
            fold_obfuscation=fold_obfuscation,
        )
        self._pattern_config = _pattern_copy_config(normalize=normalize)
        self._max_copy_chars = max_input_chars * MAX_COPY_EXPANSION
        pattern_flags = 0 if case_sensitive else re.IGNORECASE

        literal_rules: list[_PreparedLiteralRule] = []
        pattern_rules: list[_PreparedPatternRule] = []
        for rule_index, rule in indexed_rules:
            if isinstance(rule, LiteralRule):
                literal_rules.append(self._prepare_literal_rule(rule_index, rule))
            else:
                matchers = tuple(PatternMatcher(re.compile(pattern, pattern_flags)) for pattern in rule.patterns)
                pattern_rules.append(_PreparedPatternRule(rule_index, matchers))
        self._literal_rules = tuple(literal_rules)
        self._pattern_rules = tuple(pattern_rules)
        self._has_fuzzy_rules = any(rule.fuzzy_matchers for rule in self._literal_rules)

    def evaluate(self, candidate: str) -> OversizedCopy | DeterministicFindings:
        """Check one candidate against every deterministic rule.

        Every literal and pattern rule is evaluated, with no precedence between the two kinds.

        Args:
            candidate: The text to check, already through the validator's preflight checks.

        Returns:
            :class:`OversizedCopy` if a prepared copy exceeds its limit, otherwise the
            :class:`DeterministicFindings`.
        """
        literal_copy = ""
        if self._literal_rules:
            literal_copy = apply_normalization(candidate, self._literal_config)
            if len(literal_copy) > self._max_copy_chars:
                return OversizedCopy(length=len(literal_copy), limit=self._max_copy_chars)

        pattern_copy = candidate
        if self._pattern_rules and self._pattern_config is not None:
            pattern_copy = apply_normalization(candidate, self._pattern_config)
            if len(pattern_copy) > self._max_copy_chars:
                return OversizedCopy(length=len(pattern_copy), limit=self._max_copy_chars)

        exact_hits = [
            RuleHit(rule.rule_index, "literal")
            for rule in self._literal_rules
            if any(matcher.find_first(literal_copy) is not None for matcher in rule.exact_matchers)
        ]
        exact_hits += [
            RuleHit(rule.rule_index, "pattern")
            for rule in self._pattern_rules
            if any(matcher.find_first(pattern_copy) is not None for matcher in rule.matchers)
        ]
        if exact_hits:
            return DeterministicFindings(exact_hits=tuple(sorted(exact_hits, key=lambda hit: hit.rule_index)))

        if not self._has_fuzzy_rules:
            return DeterministicFindings()
        return DeterministicFindings(fuzzy_hits=self._find_fuzzy_hits(literal_copy))

    def _prepare_literal_rule(self, rule_index: int, rule: LiteralRule) -> _PreparedLiteralRule:
        prepared_terms: list[str] = []
        for term_index, term in enumerate(rule.terms):
            prepared_term = apply_normalization(term, self._literal_config)
            if not prepared_term:
                raise ValueError(f"Literal rule '{rule.id}' terms[{term_index}] is empty after normalization.")
            prepared_terms.append(prepared_term)

        exact_matchers = tuple(LiteralMatcher(term, boundary=rule.boundary) for term in prepared_terms)
        fuzzy_matchers: tuple[FuzzyMatcher, ...] = ()
        if rule.fuzzy:
            # A term outside the size limits still matches exactly through exact_matchers; it
            # only gets no fuzzy matcher.
            fuzzy_matchers = tuple(
                FuzzyMatcher(target, max_edits=fuzzy_edit_budget(len(target)))
                for term in prepared_terms
                if _is_fuzzy_eligible(target := comparison_text(term))
            )
            if not fuzzy_matchers:
                raise ValueError(
                    f"Literal rule '{rule.id}' sets fuzzy=True, but none of its terms is eligible for fuzzy "
                    f"matching: {FUZZY_MIN_TERM_CHARS} to {FUZZY_MAX_TERM_CHARS} characters and at most "
                    f"{FUZZY_MAX_TERM_WORDS} words, counting letters, digits, and one space between words."
                )
        return _PreparedLiteralRule(rule_index, exact_matchers, fuzzy_matchers)

    def _find_fuzzy_hits(self, literal_copy: str) -> tuple[RuleHit, ...]:
        """Return one hit per fuzzy rule with a close window, carrying its smallest distance."""
        # Split the text once, and build the distinct windows once per word count, so every
        # fuzzy matcher with that word count shares them.
        words = split_words(literal_copy)
        windows_by_word_count: dict[int, tuple[Window, ...]] = {}

        def windows_for(matcher: FuzzyMatcher) -> tuple[Window, ...]:
            if matcher.word_count not in windows_by_word_count:
                windows_by_word_count[matcher.word_count] = distinct_windows(words, matcher.word_count)
            return windows_by_word_count[matcher.word_count]

        fuzzy_hits: list[RuleHit] = []
        for rule in self._literal_rules:
            distances = [
                closest.distance
                for matcher in rule.fuzzy_matchers
                if (closest := matcher.find_closest(windows_for(matcher))) is not None
            ]
            if distances:
                fuzzy_hits.append(RuleHit(rule.rule_index, "fuzzy", edit_distance=min(distances)))
        return tuple(fuzzy_hits)


def _is_fuzzy_eligible(target: str) -> bool:
    """Return whether a term, in comparison form, is within the fuzzy size limits."""
    word_count = target.count(" ") + 1
    return FUZZY_MIN_TERM_CHARS <= len(target) <= FUZZY_MAX_TERM_CHARS and word_count <= FUZZY_MAX_TERM_WORDS


def _literal_copy_config(
    *,
    normalize: bool,
    case_sensitive: bool,
    fold_obfuscation: bool,
) -> NormalizationConfig:
    """Return the normalization config for the literal copy and the literal terms.

    Case-folding follows ``case_sensitive`` even when ``normalize`` is off, so
    ``normalize=False, case_sensitive=False`` still matches case-insensitively. Case sensitivity
    is a policy choice, independent of whether Unicode normalization is wanted, and it already
    applies to patterns without normalization (through ``re.IGNORECASE``). This differs on
    purpose from ``ContentFilter``, where ``case_sensitive`` has no effect without ``normalize``.
    """
    if normalize:
        base_config = NormalizationConfig.for_validators(case_sensitive=case_sensitive)
    else:
        base_config = NormalizationConfig(unicode_form=None, casefold=not case_sensitive)
    return replace(base_config, fold_obfuscation=fold_obfuscation)


def _pattern_copy_config(*, normalize: bool) -> NormalizationConfig | None:
    """Return the normalization config for the pattern copy, or ``None`` to match the raw text."""
    if not normalize:
        return None
    return NormalizationConfig(unicode_form="NFKC", strip_format_chars=True)
