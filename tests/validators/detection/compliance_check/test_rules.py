"""Tests for the ComplianceCheck rule types: construction, freezing, and per-rule checks.

Every rejected configuration must name the rule by id or position, never by its text, because
policy text can be confidential. A synthetic canary string stands in for that text and is
asserted absent from every error message.
"""

from __future__ import annotations

import dataclasses
import logging
import traceback

import pytest

from aegis.validators.detection.compliance_check import LiteralRule, PatternRule, Severity, TopicRule

CANARY = "zq-secret-canary-term"


def _error_message(callable_, /, **kwargs) -> str:
    with pytest.raises(ValueError) as excinfo:
        callable_(**kwargs)
    return str(excinfo.value)


# ---------------------------------------------------------------------------
# Valid construction and freezing
# ---------------------------------------------------------------------------


def test_each_rule_kind_constructs_with_defaults():
    literal = LiteralRule(id="no-bribery", terms=["bribe"])
    pattern = PatternRule(id="ticket-ids", patterns=[r"TKT-\d+"])
    topic = TopicRule(id="no-advice", definition="Recommendations to buy specific securities.")
    assert (literal.boundary, literal.fuzzy, literal.severity, literal.source) == ("word", False, None, None)
    assert pattern.patterns == (r"TKT-\d+",)
    assert (topic.violating_examples, topic.allowed_examples) == ((), ())


def test_rule_sequences_are_copied_into_tuples():
    terms = ["bribe"]
    rule = LiteralRule(id="no-bribery", terms=terms)
    terms.append("kickback")
    assert rule.terms == ("bribe",)


def test_rules_are_frozen():
    rule = LiteralRule(id="no-bribery", terms=["bribe"])
    with pytest.raises(dataclasses.FrozenInstanceError):
        rule.id = "other"  # type: ignore[misc]


def test_rule_fields_are_keyword_only():
    with pytest.raises(TypeError):
        LiteralRule("no-bribery", ["bribe"])  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Rule ids
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rule_id", ["a", "0", "no-bribery", "policy.4_2", "x" * 64])
def test_valid_rule_ids_are_accepted(rule_id):
    assert LiteralRule(id=rule_id, terms=["bribe"]).id == rule_id


@pytest.mark.parametrize("rule_id", ["", "No-Bribery", "-leading", ".leading", "has space", "x" * 65, "ü", 7, None])
def test_malformed_rule_ids_are_rejected_without_echo(rule_id):
    message = _error_message(LiteralRule, id=rule_id, terms=["bribe"])
    assert "rule id must be" in message
    if isinstance(rule_id, str) and rule_id:
        assert rule_id not in message


# ---------------------------------------------------------------------------
# Literal rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "terms",
    [CANARY, [], [""], ["   "], [CANARY, 3], ["x" * 2049], [CANARY, "x" * 2049]],
    ids=["bare-string", "empty", "empty-term", "blank-term", "non-str", "too-long", "too-long-second"],
)
def test_bad_literal_terms_are_rejected_without_echo(terms):
    message = _error_message(LiteralRule, id="r1", terms=terms)
    assert "Literal rule 'r1' terms" in message  # every message names the rule kind and field
    assert CANARY not in message


def test_a_non_sequence_is_not_called_a_single_string():
    message = _error_message(LiteralRule, id="r1", terms={"bribe"})
    assert message == "Literal rule 'r1' terms must be a list or tuple of strings."


_SURROGATE_TEXT = f"{CANARY} \ud800"


@pytest.mark.parametrize(
    ("rule_type", "fields", "field_name"),
    [
        (LiteralRule, {"terms": [_SURROGATE_TEXT]}, "terms[0]"),
        (PatternRule, {"patterns": ["ok", _SURROGATE_TEXT]}, "patterns[1]"),
        (TopicRule, {"definition": _SURROGATE_TEXT}, "definition"),
        (TopicRule, {"definition": "A subject.", "violating_examples": [_SURROGATE_TEXT]}, "violating_examples[0]"),
        (TopicRule, {"definition": "A subject.", "allowed_examples": [_SURROGATE_TEXT]}, "allowed_examples[0]"),
    ],
    ids=["term", "pattern", "definition", "violating-example", "allowed-example"],
)
def test_lone_surrogates_in_rule_texts_are_rejected_at_construction(rule_type, fields, field_name):
    # A lone surrogate cannot be encoded as UTF-8. In a topic rule it would crash every judge
    # call, so every rule text rejects it up front, naming the field and position only.
    message = _error_message(rule_type, id="r1", **fields)
    assert field_name in message
    assert "lone surrogate" in message
    assert CANARY not in message


def test_literal_term_at_length_limit_is_accepted():
    assert LiteralRule(id="r1", terms=["x" * 2048]).terms == ("x" * 2048,)


def test_literal_rule_rejects_unknown_boundary():
    assert "boundary" in _error_message(LiteralRule, id="r1", terms=["bribe"], boundary="token")


def test_literal_rule_rejects_fuzzy_with_substring_boundary():
    assert "fuzzy" in _error_message(LiteralRule, id="r1", terms=["embezzlement"], fuzzy=True, boundary="substring")


def test_literal_rule_rejects_non_bool_fuzzy():
    assert "fuzzy" in _error_message(LiteralRule, id="r1", terms=["embezzlement"], fuzzy="yes")


# ---------------------------------------------------------------------------
# Pattern rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pattern",
    [f"(?P={CANARY.replace('-', '_')})", f"(?P<{CANARY.replace('-', '_')}>a)(?P<{CANARY.replace('-', '_')}>b)"],
    ids=["unknown-group-name", "duplicate-group-name"],
)
def test_compile_errors_never_reach_tracebacks_or_logs(pattern, caplog):
    # Python's regex errors quote group names. The rule's error must carry no exception chain,
    # so neither a formatted traceback nor logger.exception() can print the pattern's text.
    group_name = CANARY.replace("-", "_")
    with pytest.raises(ValueError) as excinfo:
        PatternRule(id="r1", patterns=[pattern])
    error = excinfo.value
    assert error.__cause__ is None
    assert error.__context__ is None
    assert "position" in str(error)
    assert group_name not in "".join(traceback.format_exception(error))

    with caplog.at_level(logging.ERROR):
        try:
            PatternRule(id="r1", patterns=[pattern])
        except ValueError:
            logging.getLogger("test").exception("Configuration failed.")
    assert "Configuration failed." in caplog.text
    assert group_name not in caplog.text


@pytest.mark.parametrize("pattern", ["(unclosed", "[a-", "*leading"])
def test_patterns_that_do_not_compile_are_rejected_without_echo(pattern):
    message = _error_message(PatternRule, id="r1", patterns=[r"ok\d", pattern])
    assert "pattern 1 does not compile" in message
    assert pattern not in message


@pytest.mark.parametrize("pattern", ["a*", "^", "$", "(?:)", "x?", "\\s*"])
def test_patterns_that_match_the_empty_string_are_rejected(pattern):
    assert "matches the empty string" in _error_message(PatternRule, id="r1", patterns=[pattern])


def test_pattern_length_is_bounded():
    assert PatternRule(id="r1", patterns=["x" * 2048]).patterns == ("x" * 2048,)
    assert "longer than" in _error_message(PatternRule, id="r1", patterns=["x" * 2049])


def test_patterns_must_be_a_list_not_a_string():
    assert "single string" in _error_message(PatternRule, id="r1", patterns=r"\d+")


# ---------------------------------------------------------------------------
# Topic rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("definition", ["", "   ", None, "x" * 1001])
def test_bad_topic_definitions_are_rejected(definition):
    assert "definition" in _error_message(TopicRule, id="r1", definition=definition)


def test_topic_limits_accept_values_at_the_limit():
    rule = TopicRule(
        id="r1",
        definition="x" * 1000,
        violating_examples=["v" * 200] * 5,
        allowed_examples=["a" * 200] * 5,
    )
    assert len(rule.violating_examples) == len(rule.allowed_examples) == 5


@pytest.mark.parametrize("field_name", ["violating_examples", "allowed_examples"])
@pytest.mark.parametrize(
    "examples",
    [["e"] * 6, ["e" * 201], [""], CANARY],
    ids=["too-many", "too-long", "blank", "bare-string"],
)
def test_bad_topic_examples_are_rejected_without_echo(field_name, examples):
    message = _error_message(TopicRule, id="r1", definition="A subject.", **{field_name: examples})
    assert field_name in message
    assert CANARY not in message


# ---------------------------------------------------------------------------
# Shared fields: severity and source
# ---------------------------------------------------------------------------


def test_severity_must_be_a_member_not_a_string():
    assert "severity" in _error_message(LiteralRule, id="r1", terms=["bribe"], severity="high")


def test_severity_rank_follows_declaration_order():
    assert [severity.rank for severity in Severity] == [0, 1, 2, 3]
    assert max(Severity, key=lambda severity: severity.rank) is Severity.CRITICAL


@pytest.mark.parametrize("source", ["", "  ", "s" * 257, 5])
def test_bad_sources_are_rejected(source):
    assert "source" in _error_message(TopicRule, id="r1", definition="A subject.", source=source)


def test_source_at_length_limit_is_accepted():
    assert PatternRule(id="r1", patterns=["x"], source="s" * 256).source == "s" * 256
