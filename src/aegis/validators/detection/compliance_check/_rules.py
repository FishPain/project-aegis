"""The rule types a compliance policy is built from, and their construction checks.

A policy is an ordered list of rules. Each rule is exactly one kind:

- :class:`LiteralRule`: configured words or phrases.
- :class:`PatternRule`: configured regular expressions.
- :class:`TopicRule`: a natural-language definition of a forbidden subject, judged by an LLM.

Every rule carries a stable, operator-chosen ``id`` that results report instead of the rule's
text. The checks here cover what one rule can know about itself. Checks that need the whole
policy or the validator's flags (duplicate ids, caps, terms that are empty after normalization)
run in :class:`~aegis.validators.detection.compliance_check.ComplianceCheck`.

Every error message names the rule by its id, never by its terms, patterns, or definition,
because the policy text can be confidential.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from aegis._matching import Boundary

# A rule id is reported in results and logs, so it is restricted to a short, plain form that is
# safe to print anywhere and easy to branch on.
_RULE_ID_FORMAT: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")

MAX_RULE_TEXT_CHARS: Final = 2048
"""The longest literal term or pattern a rule may hold."""

MAX_DEFINITION_CHARS: Final = 1000
"""The longest topic definition."""

MAX_EXAMPLES_PER_KIND: Final = 5
"""The most violating examples, and separately allowed examples, one topic rule may hold."""

MAX_EXAMPLE_CHARS: Final = 200
"""The longest single topic example."""

MAX_SOURCE_CHARS: Final = 256
"""The longest ``source`` provenance label."""

LONE_SURROGATE: Final = re.compile(r"[\ud800-\udfff]")
"""A lone surrogate (U+D800 to U+DFFF), which is not a Unicode scalar value.

It cannot be encoded as UTF-8, so sending it to a model client raises ``UnicodeEncodeError``
deep inside the HTTP stack. Rule texts reject it at construction, and the validator rejects it in
the candidate text. Configuration loaded from JSON can carry one, because ``"\\ud800"`` is a
valid JSON escape.
"""


class Severity(StrEnum):
    """An operator-assigned label for how serious a rule's violation is.

    Severity is reported in the failure details and never changes the verdict: a ``LOW`` rule
    rejects text exactly as a ``CRITICAL`` one does. Members are declared from lowest to highest,
    and :attr:`rank` follows that order, so the most serious matched rule can be reported.
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        """Return this severity's position from lowest (0) to highest."""
        return list(Severity).index(self)


@dataclass(frozen=True, kw_only=True)
class LiteralRule:
    """A rule triggered when a configured word or phrase occurs in the text.

    Terms are literal text: regex metacharacters have no meaning, so ``C++`` matches ``C++``. A
    match rejects the text whatever its context, including a quotation or a negation. Express a
    contextual ban as a :class:`TopicRule` instead.

    Attributes:
        id: The rule's stable handle, reported in results: 1 to 64 lowercase ASCII letters,
            digits, ``.``, ``_``, or ``-``, starting with a letter or digit. It must not be
            confidential.
        terms: One or more words or phrases, each up to 2,048 characters. Stored as a tuple.
        boundary: ``"word"`` (default) matches a term only where no word character flanks it, so
            ``cat`` does not match ``category``. ``"substring"`` matches anywhere, for scripts
            written without spaces such as Chinese or Thai.
        fuzzy: When ``True``, also match words within a small edit distance of a term of 6 to
            64 characters and at most 4 words, measured on the term's words joined by single
            spaces. Other terms in the rule match exactly only, and at least one term must be
            eligible. Word mode only. A match found only this way is reported as suspected, not
            matched. Enable it only for long, distinctive terms.
        severity: An optional label reported with a match. It never changes the verdict.
        source: Optional provenance, such as the policy section the rule implements. Up to 256
            characters, reported with a match, so it must not be confidential.

    Example:
        >>> LiteralRule(id="no-bribery", terms=["bribe", "kickback"]).terms
        ('bribe', 'kickback')
    """

    id: str
    terms: Sequence[str]
    boundary: Boundary = "word"
    fuzzy: bool = False
    severity: Severity | None = None
    source: str | None = None

    def __post_init__(self) -> None:
        _check_common_fields(self, kind="Literal")
        object.__setattr__(self, "terms", _check_texts(self.terms, rule=self, kind="Literal", field_name="terms"))
        if self.boundary not in ("word", "substring"):
            raise ValueError(f"Literal rule '{self.id}' boundary must be 'word' or 'substring'.")
        if not isinstance(self.fuzzy, bool):
            raise ValueError(f"Literal rule '{self.id}' fuzzy must be a bool.")
        # Fuzzy matching compares whole words, so it has no meaning in substring mode. Reject the
        # combination rather than accept a setting that would silently do nothing.
        if self.fuzzy and self.boundary == "substring":
            raise ValueError(f"Literal rule '{self.id}' cannot combine fuzzy=True with boundary='substring'.")


@dataclass(frozen=True, kw_only=True)
class PatternRule:
    """A rule triggered when a configured regular expression has a non-empty match.

    Patterns use Python ``re`` with search semantics, so add anchors (``^``, ``$``) when the whole
    text must match. Matching is case-insensitive unless the validator sets
    ``case_sensitive=True``; an inline flag such as ``(?-i:ID)`` keeps part of a pattern
    case-sensitive.

    Patterns must come from trusted configuration, never from end-user or model output. Python
    ``re`` backtracks and has no timeout, so a pattern with nested quantifiers such as ``(a+)+``
    can stall the process on crafted input. Prefer atomic groups ``(?>...)`` and possessive
    quantifiers (``*+``, ``++``).

    Attributes:
        id: The rule's stable handle (same format as :attr:`LiteralRule.id`).
        patterns: One or more patterns, each up to 2,048 characters. A pattern that does not
            compile is rejected. So is a pattern that matches the empty string, because it would
            match every text. A pattern that can only match zero-width, such as a bare lookahead
            ``(?=x)``, is accepted but never triggers, because empty matches are ignored. Stored
            as a tuple.
        severity: An optional label reported with a match. It never changes the verdict.
        source: Optional, non-confidential provenance, up to 256 characters.

    Example:
        >>> PatternRule(id="no-ticket-ids", patterns=[r"\\bTKT-\\d{6}\\b"]).id
        'no-ticket-ids'
    """

    id: str
    patterns: Sequence[str]
    severity: Severity | None = None
    source: str | None = None

    def __post_init__(self) -> None:
        _check_common_fields(self, kind="Pattern")
        patterns = _check_texts(self.patterns, rule=self, kind="Pattern", field_name="patterns")
        for pattern_index, pattern in enumerate(patterns):
            compiled, error_position = _compile(pattern)
            if compiled is None:
                where = f" (error at position {error_position})" if error_position is not None else ""
                raise ValueError(f"Pattern rule '{self.id}' pattern {pattern_index} does not compile{where}.")
            if compiled.search("") is not None:
                raise ValueError(
                    f"Pattern rule '{self.id}' pattern {pattern_index} matches the empty string, "
                    "so it would match every text."
                )
        object.__setattr__(self, "patterns", patterns)


@dataclass(frozen=True, kw_only=True)
class TopicRule:
    """A rule triggered when an LLM judge decides the text falls under a definition.

    Write the definition as a positive, declarative description of the forbidden subject, with no
    instructions and no exceptions. Put exceptions in ``allowed_examples``. The judge exempts
    educational, quoted, or hypothetical text only where the definition or the allowed examples
    say so.

    Attributes:
        id: The rule's stable handle (same format as :attr:`LiteralRule.id`). It is never sent
            to the judge.
        definition: The subject, up to 1,000 characters.
        violating_examples: Up to five short texts (200 characters each) that fall under the
            rule. Optional but recommended. Stored as a tuple.
        allowed_examples: Up to five short texts (200 characters each) that look close but do not
            fall under the rule. Optional but recommended. Stored as a tuple.
        severity: An optional label reported with a violation. It never changes the verdict and
            is never sent to the judge.
        source: Optional, non-confidential provenance, up to 256 characters. Never sent to the
            judge.

    Example:
        >>> rule = TopicRule(
        ...     id="no-investment-advice",
        ...     definition="Recommendations to buy, sell, or hold specific securities.",
        ...     allowed_examples=["An explanation of what an index fund is."],
        ... )
        >>> rule.allowed_examples
        ('An explanation of what an index fund is.',)
    """

    id: str
    definition: str
    violating_examples: Sequence[str] = ()
    allowed_examples: Sequence[str] = ()
    severity: Severity | None = None
    source: str | None = None

    def __post_init__(self) -> None:
        _check_common_fields(self, kind="Topic")
        if not isinstance(self.definition, str) or not self.definition.strip():
            raise ValueError(f"Topic rule '{self.id}' definition must be a non-empty string.")
        if len(self.definition) > MAX_DEFINITION_CHARS:
            raise ValueError(f"Topic rule '{self.id}' definition is longer than {MAX_DEFINITION_CHARS} characters.")
        if LONE_SURROGATE.search(self.definition):
            raise ValueError(f"Topic rule '{self.id}' definition contains a lone surrogate, which is not valid text.")
        for field_name in ("violating_examples", "allowed_examples"):
            examples = _check_texts(
                getattr(self, field_name),
                rule=self,
                kind="Topic",
                field_name=field_name,
                allow_empty=True,
                max_count=MAX_EXAMPLES_PER_KIND,
                max_chars=MAX_EXAMPLE_CHARS,
            )
            object.__setattr__(self, field_name, examples)


Rule = LiteralRule | PatternRule | TopicRule
"""Any one rule of a compliance policy."""


def _check_common_fields(rule: Rule, *, kind: str) -> None:
    """Check the ``id``, ``severity``, and ``source`` fields every rule kind shares.

    Raises:
        ValueError: If a field is malformed. A malformed id is not echoed, because an id that
            fails the format check could be anything, including a pasted policy term.
    """
    if not isinstance(rule.id, str) or _RULE_ID_FORMAT.fullmatch(rule.id) is None:
        raise ValueError(
            f"{kind} rule id must be 1 to 64 characters of lowercase ASCII letters, digits, '.', '_', or '-', "
            "starting with a letter or digit."
        )
    if rule.severity is not None and not isinstance(rule.severity, Severity):
        raise ValueError(f"{kind} rule '{rule.id}' severity must be a Severity member or None.")
    if rule.source is not None and (
        not isinstance(rule.source, str) or not rule.source.strip() or len(rule.source) > MAX_SOURCE_CHARS
    ):
        raise ValueError(
            f"{kind} rule '{rule.id}' source must be a non-empty string of at most {MAX_SOURCE_CHARS} characters."
        )


def _check_texts(
    values: Sequence[str],
    *,
    rule: Rule,
    kind: str,
    field_name: str,
    allow_empty: bool = False,
    max_count: int | None = None,
    max_chars: int = MAX_RULE_TEXT_CHARS,
) -> tuple[str, ...]:
    """Check a sequence of rule texts (terms, patterns, or examples) and freeze it into a tuple.

    Copying into a tuple is what makes a rule truly frozen: a later change to the caller's list
    has no effect on the policy.

    Raises:
        ValueError: If ``values`` is a bare string (it would expand into one-character entries),
            is not a sequence, is empty when entries are required, has too many entries, or
            holds an entry that is not a string, is blank, is too long, or contains a lone
            surrogate. The message names the entry by position only.
    """
    prefix = f"{kind} rule '{rule.id}' {field_name}"
    if isinstance(values, str):
        raise ValueError(f"{prefix} must be a list or tuple of strings, not a single string.")
    if not isinstance(values, Sequence):
        raise ValueError(f"{prefix} must be a list or tuple of strings.")
    texts = tuple(values)
    if not texts and not allow_empty:
        raise ValueError(f"{prefix} must hold at least one entry.")
    if max_count is not None and len(texts) > max_count:
        raise ValueError(f"{prefix} holds more than {max_count} entries.")
    for entry_index, text in enumerate(texts):
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{prefix}[{entry_index}] must be a non-empty string.")
        if len(text) > max_chars:
            raise ValueError(f"{prefix}[{entry_index}] is longer than {max_chars} characters.")
        if LONE_SURROGATE.search(text):
            raise ValueError(f"{prefix}[{entry_index}] contains a lone surrogate, which is not valid text.")
    return texts


def _compile(pattern: str) -> tuple[re.Pattern[str] | None, int | None]:
    """Compile ``pattern``, returning the compiled pattern, or ``None`` and the error position.

    The ``re.error`` is caught here and never chained to the caller's exception, because its
    message can quote the pattern: an unknown or duplicate group name appears in it verbatim.
    Raising from inside the handler would attach it as the exception context, and a traceback or
    ``logger.exception()`` would print it. Only the numeric position, which reveals no text, is
    passed on.
    """
    try:
        return re.compile(pattern), None
    except re.error as exc:
        return None, exc.pos
