"""Tests for the ComplianceCheck validator as a whole: contract, configuration, preflight, staging,
reporting, and behavior under ``Guard``.

The rule-kind specifics live in ``test_deterministic.py`` and ``test_judge.py``. This file pins
the parts that cut across stages: which check runs first, which code wins, what every result's
details hold, and that nothing confidential leaks into results or logs.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
import subprocess
import sys
from collections.abc import Callable, Mapping
from typing import Any

import pytest

from _compliance_fakes import ScriptedClient, allow_all, decision, reply_of
from aegis import ContentItem, ContentType, ContentView, FailedResult, Guard, OnFailAction, PassedResult, Validator
from aegis.model_clients import ModelClientError
from aegis.types import ValidationError
from aegis.validators.detection import ComplianceCheck, LengthValidator
from aegis.validators.detection.compliance_check import LiteralRule, PatternRule, Severity, TopicRule

CANARY = "zq-canary-term"
TEXT_CANARY = "zq-text-canary"
PATTERN_CANARY = "zq-pattern-canary"
DEFINITION_CANARY = "zq-definition-canary"
EXAMPLE_CANARY = "zq-example-canary"
# Every configured text of the shared policy carries a canary, so a test can prove that none of
# them reaches a result or a log record.
POLICY_CANARIES = (CANARY, PATTERN_CANARY, DEFINITION_CANARY, EXAMPLE_CANARY)

BRIBERY_RULE = LiteralRule(id="no-bribery", terms=["bribe", CANARY], severity=Severity.HIGH, source="Policy 4.2")
FUZZY_RULE = LiteralRule(id="no-embezzlement", terms=["embezzlement"], fuzzy=True)
TICKET_RULE = PatternRule(id="no-ticket-ids", patterns=[r"\bTKT-\d{6}\b", PATTERN_CANARY])
TOPIC_RULE = TopicRule(
    id="no-advice",
    definition=f"Recommendations to buy specific securities ({DEFINITION_CANARY}).",
    violating_examples=[f"Buy this stock now ({EXAMPLE_CANARY})."],
    allowed_examples=[f"What is a stock? ({EXAMPLE_CANARY})"],
)


def _view(*values) -> ContentView:
    return ContentView(
        items=tuple(
            ContentItem(id=f"p{index}", type=ContentType.TEXT, value=value) for index, value in enumerate(values)
        )
    )


def _hybrid(client: ScriptedClient | None = None, **options) -> ComplianceCheck:
    return ComplianceCheck(
        rules=[BRIBERY_RULE, FUZZY_RULE, TICKET_RULE, TOPIC_RULE],
        llm_client=client or ScriptedClient(allow_all(1)),
        direction="input",
        **options,
    )


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


def test_validate_signature_matches_the_contract():
    parameters = inspect.signature(ComplianceCheck.validate).parameters
    assert list(parameters) == ["self", "view", "metadata"]
    assert parameters["metadata"].default is None
    assert inspect.iscoroutinefunction(ComplianceCheck.validate)


def test_satisfies_the_validator_protocol():
    check = ComplianceCheck(rules=[BRIBERY_RULE])
    assert isinstance(check, Validator)
    assert check.name == "ComplianceCheck"
    assert not hasattr(check, "mutate")


async def test_benign_text_passes_with_common_details():
    check = ComplianceCheck(rules=[BRIBERY_RULE, TICKET_RULE])
    result = await check.validate(_view("A friendly note about gardening."))
    assert isinstance(result, PassedResult)
    assert result.details == {
        "decision": "pass",
        "mode": "deterministic",
        "model_called": False,
        "rules_total": 2,
        "rules_evaluated": 2,
        "empty": False,
    }


async def test_input_view_is_unchanged():
    view = _view("Offer a bribe.", "Second part.")
    snapshot = dataclasses.replace(view)
    await _hybrid().validate(view, None)
    assert view == snapshot


@pytest.mark.parametrize("view", [ContentView(items=()), _view(""), _view("   \n\t "), _view(" ", "\n")])
async def test_empty_or_whitespace_text_passes_without_a_model_call(view):
    client = ScriptedClient(allow_all(1))
    result = await _hybrid(client).validate(view)
    assert isinstance(result, PassedResult)
    assert result.details["empty"] is True
    assert result.details["rules_evaluated"] == 0
    assert client.calls == []


async def test_zero_width_only_text_is_still_judged():
    client = ScriptedClient(allow_all(1))
    result = await _hybrid(client).validate(_view("\u200b\u200b"))
    assert result.details["empty"] is False
    assert len(client.calls) == 1


async def test_concurrent_calls_are_independent():
    client = ScriptedClient(
        lambda messages, schema: reply_of(decision(0, "deny" if "advice" in messages[1]["content"] else "allow"))
    )
    check = _hybrid(client)
    texts = ["a bribe", "clean text", "some advice", "TKT-123456", "an embezzelment"] * 8
    sequential = [await check.validate(_view(text)) for text in texts]
    concurrent = await asyncio.gather(*(check.validate(_view(text)) for text in texts))
    assert list(concurrent) == sequential


class _GatedClient:
    """A fake client that holds each judge call until the test releases it.

    It lets two calls be in flight at once, so a test can finish them in any order.
    """

    name = "gated-client"

    def __init__(self, candidates: list[str]) -> None:
        self.started = {candidate: asyncio.Event() for candidate in candidates}
        self.release = {candidate: asyncio.Event() for candidate in candidates}

    async def complete(self, messages, *, schema=None):
        candidate = json.loads(messages[1]["content"])["candidate"]
        self.started[candidate].set()
        await self.release[candidate].wait()
        return reply_of(decision(0, "deny" if "advice" in candidate else "allow"))


async def test_overlapping_judge_calls_keep_their_own_results():
    client = _GatedClient(["some advice", "clean text"])
    check = _hybrid(client)
    advice_task = asyncio.create_task(check.validate(_view("some advice")))
    clean_task = asyncio.create_task(check.validate(_view("clean text")))
    await asyncio.wait_for(asyncio.gather(*(event.wait() for event in client.started.values())), 1)

    # Release in reverse order of start: the later call finishes while the earlier one waits.
    client.release["clean text"].set()
    clean_result = await asyncio.wait_for(clean_task, 1)
    assert not advice_task.done()
    client.release["some advice"].set()
    advice_result = await asyncio.wait_for(advice_task, 1)

    assert isinstance(clean_result, PassedResult)
    assert isinstance(advice_result, FailedResult)
    assert advice_result.error_code == ComplianceCheck.COMPLIANCE_TOPIC_BLOCKED


async def test_deterministic_mode_is_reproducible():
    check = ComplianceCheck(rules=[BRIBERY_RULE, FUZZY_RULE, TICKET_RULE], fold_obfuscation=True)
    first = await check.validate(_view("br1b3 and TKT-123456"))
    second = await check.validate(_view("br1b3 and TKT-123456"))
    assert first == second


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rules",
    [[], "no-bribery", (rule for rule in [BRIBERY_RULE]), [BRIBERY_RULE, "not a rule"], [BRIBERY_RULE, BRIBERY_RULE]],
    ids=["empty", "bare-string", "generator", "non-rule", "duplicate-id"],
)
def test_malformed_policies_are_rejected(rules):
    with pytest.raises(ValueError):
        ComplianceCheck(rules=rules)


def test_duplicate_id_message_names_the_id_but_not_the_terms():
    with pytest.raises(ValueError) as excinfo:
        ComplianceCheck(rules=[BRIBERY_RULE, LiteralRule(id="no-bribery", terms=[CANARY])])
    assert "no-bribery" in str(excinfo.value)
    assert CANARY not in str(excinfo.value)


def _many_rules(count: int) -> list[LiteralRule]:
    return [LiteralRule(id=f"r{index}", terms=[f"term{index}"]) for index in range(count)]


def _many_terms(count: int, **options) -> list[LiteralRule]:
    return [LiteralRule(id="r", terms=[f"term{index:04d}" for index in range(count)], **options)]


def _many_patterns(count: int) -> list[PatternRule]:
    return [PatternRule(id="p", patterns=[f"x{index}" for index in range(count)])]


def _many_topics(count: int) -> list[TopicRule]:
    return [TopicRule(id=f"t{index}", definition="A subject.") for index in range(count)]


@pytest.mark.parametrize(
    ("build_rules", "limit", "needs_client"),
    [
        (_many_rules, 256, False),
        (_many_terms, 1024, False),
        (lambda count: _many_terms(count, fuzzy=True), 64, False),
        (_many_patterns, 64, False),
        (_many_topics, 16, True),
    ],
    ids=["rules", "literal-terms", "fuzzy-terms", "patterns", "topic-rules"],
)
def test_each_cap_at_its_limit_and_one_over(build_rules, limit, needs_client):
    options = {"llm_client": ScriptedClient(), "direction": "input"} if needs_client else {}
    ComplianceCheck(rules=build_rules(limit), **options)
    with pytest.raises(ValueError, match="cap"):
        ComplianceCheck(rules=build_rules(limit + 1), **options)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"rules": [TOPIC_RULE], "direction": "input"}, "llm_client is required"),
        ({"rules": [TOPIC_RULE], "llm_client": ScriptedClient()}, "direction"),
        ({"rules": [BRIBERY_RULE], "llm_client": ScriptedClient()}, "no topic rules"),
        ({"rules": [BRIBERY_RULE], "direction": "input"}, "direction is set, but the policy has no topic rules"),
        ({"rules": [TOPIC_RULE], "llm_client": object(), "direction": "input"}, "LLMClient protocol"),
        ({"rules": [TOPIC_RULE], "llm_client": ScriptedClient(), "direction": "inbound"}, "direction"),
    ],
)
def test_judge_options_must_match_the_policy(options, message):
    with pytest.raises(ValueError, match=message):
        ComplianceCheck(**options)


@pytest.mark.parametrize(
    ("option", "valid_value", "invalid_values"),
    [
        ("max_input_chars", 1, [0, -1, True, 1.5, "10"]),
        ("normalize", False, [1, None, "yes"]),
        ("case_sensitive", True, [0]),
        ("fold_obfuscation", True, [1]),
    ],
)
def test_scalar_options_are_checked(option, valid_value, invalid_values):
    ComplianceCheck(rules=[BRIBERY_RULE], **{option: valid_value})
    for invalid_value in invalid_values:
        with pytest.raises(ValueError, match=option):
            ComplianceCheck(rules=[BRIBERY_RULE], **{option: invalid_value})


async def test_policy_is_frozen_against_caller_changes():
    rules = [BRIBERY_RULE]
    check = ComplianceCheck(rules=rules)
    rules.append(TICKET_RULE)
    assert isinstance(await check.validate(_view("Ticket TKT-123456 is open.")), PassedResult)


# Importing aegis.model_clients loads httpx and jsonschema, which a deterministic-only user must
# not pay for. The tests watch aegis.model_clients and httpx, not jsonschema, because other
# detection validators (such as OutputFormatCheck) import jsonschema for their own work.
_MODEL_CLIENT_MODULES = ("aegis.model_clients", "httpx")


def _model_client_modules_loaded_by(code: str) -> list[str]:
    """Run ``code`` in a fresh interpreter and return the model-client modules it loaded.

    A fresh interpreter is needed because this test process has already imported everything.
    """
    report = f"\nimport sys\nprint(','.join(m for m in {_MODEL_CLIENT_MODULES!r} if m in sys.modules))\n"
    completed = subprocess.run([sys.executable, "-c", code + report], capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr
    return [name for name in completed.stdout.strip().split(",") if name]


def test_deterministic_use_loads_no_model_client_stack():
    code = (
        "import asyncio\n"
        "from aegis import ContentView\n"
        "from aegis.validators.detection import ComplianceCheck\n"
        "from aegis.validators.detection.compliance_check import LiteralRule\n"
        "check = ComplianceCheck(rules=[LiteralRule(id='r', terms=['bribe'])])\n"
        "asyncio.run(check.validate(ContentView.from_text('a bribe')))\n"
    )
    assert _model_client_modules_loaded_by(code) == []


def test_a_topic_rule_loads_the_model_client_stack():
    # The control for the test above. It proves the watched names still detect the stack, so the
    # test above cannot pass only because a module was renamed.
    code = (
        "from aegis.validators.detection import ComplianceCheck\n"
        "from aegis.validators.detection.compliance_check import TopicRule\n"
        "class Client:\n"
        "    name = 'fake'\n"
        "    async def complete(self, messages, *, schema=None): ...\n"
        "ComplianceCheck(rules=[TopicRule(id='t', definition='Advice.')], llm_client=Client(), direction='output')\n"
    )
    assert _model_client_modules_loaded_by(code) == list(_MODEL_CLIENT_MODULES)


# ---------------------------------------------------------------------------
# Preflight and sizes
# ---------------------------------------------------------------------------


async def test_non_text_items_are_unsupported_and_take_precedence():
    view = ContentView(
        items=(
            ContentItem(id="p0", type="image", value=b"bytes"),  # type: ignore[arg-type]
            ContentItem(id="p1", type=ContentType.TEXT, value=b"bytes"),  # type: ignore[arg-type]
        )
    )
    result = await _hybrid().validate(view)
    assert result.error_code == ComplianceCheck.COMPLIANCE_UNSUPPORTED_CONTENT
    assert result.details["unsupported_items"] == 1


async def test_non_str_values_are_invalid():
    view = ContentView(items=(ContentItem(id="p0", type=ContentType.TEXT, value=42),))  # type: ignore[arg-type]
    result = await _hybrid().validate(view)
    assert result.error_code == ComplianceCheck.COMPLIANCE_INPUT_INVALID
    assert result.details["reason"] == "value_type"


async def test_lone_surrogates_are_invalid_and_never_reach_the_client():
    client = ScriptedClient(allow_all(1))
    result = await _hybrid(client).validate(_view("text \ud800 here"))
    assert result.error_code == ComplianceCheck.COMPLIANCE_INPUT_INVALID
    assert result.details["reason"] == "unicode_scalar"
    assert client.calls == []


@pytest.mark.parametrize(
    ("values", "expected_length"),
    [(("x" * 9,), 9), (("x" * 10,), 10), (("x" * 4, "x" * 5), 10), (("x" * 11,), 11), (("x" * 5, "x" * 5), 11)],
)
async def test_input_budget_one_below_at_and_one_above_counting_separators(values, expected_length):
    result = await ComplianceCheck(rules=[BRIBERY_RULE], max_input_chars=10).validate(_view(*values))
    if expected_length <= 10:
        assert isinstance(result, PassedResult)
    else:
        assert result.error_code == ComplianceCheck.COMPLIANCE_INPUT_TOO_LARGE
        assert result.details | {"unit": "chars", "length": expected_length, "limit": 10} == result.details


async def test_oversized_input_is_rejected_not_truncated():
    # The term sits past the limit. A truncated scan would pass this text.
    result = await ComplianceCheck(rules=[BRIBERY_RULE], max_input_chars=20).validate(_view("x" * 20 + " bribe"))
    assert result.error_code == ComplianceCheck.COMPLIANCE_INPUT_TOO_LARGE


async def test_oversized_input_is_rejected_before_joining():
    class _NoRenderView(ContentView):
        def render(self) -> str:
            raise AssertionError("render() must not run for an oversized view")

    view = _NoRenderView(items=_view("x" * 6, "x" * 6).items)
    result = await ComplianceCheck(rules=[BRIBERY_RULE], max_input_chars=10).validate(view)
    assert result.error_code == ComplianceCheck.COMPLIANCE_INPUT_TOO_LARGE


async def test_normalization_expansion_past_four_times_the_limit_is_rejected():
    # NFKC expands U+FDFA into 18 characters.
    result = await ComplianceCheck(rules=[BRIBERY_RULE], normalize=True, max_input_chars=100).validate(_view("ﷺ" * 100))
    assert result.error_code == ComplianceCheck.COMPLIANCE_INPUT_TOO_LARGE
    assert result.details["unit"] == "normalized_chars"
    assert result.details["limit"] == 400
    assert result.details["length"] > 400


# ---------------------------------------------------------------------------
# Multiple parts
# ---------------------------------------------------------------------------


async def test_phrase_across_whitespace_separated_parts_matches():
    check = ComplianceCheck(rules=[LiteralRule(id="phrase", terms=["credit card"])], normalize=True)
    assert (
        await check.validate(_view("pay by credit", "card please"))
    ).error_code == ComplianceCheck.COMPLIANCE_RULE_MATCHED


async def test_mid_token_split_is_a_documented_miss():
    check = ComplianceCheck(rules=[LiteralRule(id="word", terms=["gambling"])])
    assert isinstance(await check.validate(_view("gam", "bling")), PassedResult)


async def test_violation_in_a_later_part_is_found():
    result = await ComplianceCheck(rules=[BRIBERY_RULE]).validate(_view("clean", "still clean", "a bribe"))
    assert result.error_code == ComplianceCheck.COMPLIANCE_RULE_MATCHED


# ---------------------------------------------------------------------------
# Staging
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["a bribe", "TKT-123456", "an embezzelment"], ids=["literal", "pattern", "fuzzy"])
async def test_a_deterministic_hit_makes_no_model_call(text):
    client = ScriptedClient(reply_of(decision(0, "deny")))
    result = await _hybrid(client).validate(_view(text))
    assert result.error_code in (ComplianceCheck.COMPLIANCE_RULE_MATCHED, ComplianceCheck.COMPLIANCE_RULE_SUSPECTED)
    assert result.details["model_called"] is False
    assert result.details["rules_evaluated"] == 3  # the deterministic rules only
    assert client.calls == []


async def test_a_clean_deterministic_stage_sends_every_topic_rule_in_one_call():
    topics = [TopicRule(id=f"t{index}", definition=f"Subject {index}.") for index in range(3)]
    client = ScriptedClient(allow_all(3))
    check = ComplianceCheck(rules=[BRIBERY_RULE, *topics], llm_client=client, direction="output")
    result = await check.validate(_view("a clean answer"))
    assert isinstance(result, PassedResult)
    assert result.details["mode"] == "hybrid"
    assert result.details["rules_evaluated"] == 4
    assert len(client.calls) == 1
    assert client.calls[0][1]["properties"]["decisions"]["maxItems"] == 3


async def test_llm_mode_runs_only_the_judge():
    client = ScriptedClient(allow_all(1))
    check = ComplianceCheck(rules=[TOPIC_RULE], llm_client=client, direction="output")
    result = await check.validate(_view("a bribe"))
    assert result.details["mode"] == "llm"
    assert len(client.calls) == 1


# ---------------------------------------------------------------------------
# Every code: decision and exact details keys
# ---------------------------------------------------------------------------

_COMMON_KEYS = {"decision", "mode", "model_called", "rules_total", "rules_evaluated", "direction"}
_JUDGE_KEYS = {"prompt_revision", "client"}
_VIOLATION_KEYS = frozenset({"rule_id", "rule_ids", "match_count"})


def _model_error(reason: str) -> ScriptedClient:
    return ScriptedClient(error=ModelClientError(reason=reason, message="x"))


def _unknown_reason_client() -> ScriptedClient:
    error = ModelClientError(reason="unavailable", message="x")
    error.reason = "from-a-later-release"  # type: ignore[assignment]
    return ScriptedClient(error=error)


@dataclasses.dataclass(frozen=True)
class _CodeCase:
    """One row of the error-code contract: how to trigger a code and what its result must hold."""

    code: str
    view: ContentView
    decision: str
    specific_keys: frozenset[str] = frozenset()
    make_client: Callable[[], ScriptedClient] | None = None
    options: Mapping[str, Any] = dataclasses.field(default_factory=dict)

    @property
    def judge_called(self) -> bool:
        return self.make_client is not None


def _replying(*decisions) -> Callable[[], ScriptedClient]:
    return lambda: ScriptedClient(reply_of(*decisions))


_TEXT = _view(TEXT_CANARY)
_CODE_CASES = [
    _CodeCase(
        "COMPLIANCE_UNSUPPORTED_CONTENT",
        ContentView(items=(ContentItem("p0", "image", "x"),)),  # type: ignore[arg-type]
        "indeterminate",
        frozenset({"unsupported_items"}),
    ),
    _CodeCase(
        "COMPLIANCE_INPUT_INVALID",
        ContentView(items=(ContentItem("p0", ContentType.TEXT, 1),)),  # type: ignore[arg-type]
        "indeterminate",
        frozenset({"reason"}),
    ),
    _CodeCase(
        "COMPLIANCE_INPUT_TOO_LARGE",
        _view("x" * 51),
        "indeterminate",
        frozenset({"unit", "length", "limit"}),
        options={"max_input_chars": 50},
    ),
    _CodeCase(
        "COMPLIANCE_RULE_MATCHED",
        _view(f"{TEXT_CANARY} {CANARY}"),
        "violation",
        _VIOLATION_KEYS | {"match_types", "severity", "rule_source"},
    ),
    _CodeCase(
        "COMPLIANCE_RULE_SUSPECTED",
        _view(f"{TEXT_CANARY} embezzelment"),
        "violation",
        _VIOLATION_KEYS | {"match_types", "edit_distance"},
    ),
    _CodeCase(
        "COMPLIANCE_MODEL_REQUEST_TOO_LARGE",
        # Each control character becomes a six-character JSON escape, so this fits the input cap
        # but not the judge's request limit.
        _view("\x01" * 12_000),
        "indeterminate",
        frozenset({"length", "limit"}),
    ),
    _CodeCase(
        "COMPLIANCE_MODEL_TIMEOUT",
        _TEXT,
        "indeterminate",
        frozenset({"source"}),
        lambda: _model_error("timeout"),
    ),
    _CodeCase("COMPLIANCE_MODEL_RATE_LIMIT", _TEXT, "indeterminate", make_client=lambda: _model_error("rate_limit")),
    _CodeCase("COMPLIANCE_MODEL_UNAVAILABLE", _TEXT, "indeterminate", make_client=lambda: _model_error("unavailable")),
    _CodeCase(
        "COMPLIANCE_MODEL_ACCESS_DENIED", _TEXT, "indeterminate", make_client=lambda: _model_error("access_denied")
    ),
    _CodeCase(
        "COMPLIANCE_MODEL_REFUSED", _TEXT, "indeterminate", make_client=lambda: _model_error("refused_or_filtered")
    ),
    _CodeCase(
        "COMPLIANCE_MODEL_INVALID_RESPONSE",
        _TEXT,
        "indeterminate",
        frozenset({"defect"}),
        lambda: ScriptedClient({"unexpected": 1}),
    ),
    _CodeCase(
        "COMPLIANCE_MODEL_UNSUPPORTED_REQUEST",
        _TEXT,
        "indeterminate",
        make_client=lambda: _model_error("unsupported_request"),
    ),
    _CodeCase("COMPLIANCE_MODEL_FAILURE", _TEXT, "indeterminate", frozenset({"reason"}), _unknown_reason_client),
    _CodeCase("COMPLIANCE_TOPIC_BLOCKED", _TEXT, "violation", _VIOLATION_KEYS, _replying(decision(0, "deny"))),
    _CodeCase(
        "COMPLIANCE_LANGUAGE_UNSUPPORTED",
        _TEXT,
        "indeterminate",
        frozenset({"rule_ids"}),
        _replying(decision(0, "uncertain", "unsupported_language")),
    ),
    _CodeCase(
        "COMPLIANCE_INDETERMINATE",
        _TEXT,
        "indeterminate",
        frozenset({"rule_ids"}),
        _replying(decision(0, "uncertain", "insufficient_context")),
    ),
]


def test_the_case_table_covers_every_error_code():
    declared_codes = {name for name in vars(ComplianceCheck) if name.startswith("COMPLIANCE_")}
    assert {case.code for case in _CODE_CASES} == declared_codes
    assert len(declared_codes) == 17


@pytest.mark.parametrize("case", _CODE_CASES, ids=[case.code for case in _CODE_CASES])
async def test_every_code_reports_its_decision_and_exact_details_keys(case: _CodeCase):
    client = case.make_client() if case.make_client is not None else None
    result = await _hybrid(client, **case.options).validate(case.view)

    assert isinstance(result, FailedResult)
    assert result.error_code == getattr(ComplianceCheck, case.code) == case.code
    assert result.details["decision"] == case.decision
    assert result.details["model_called"] is case.judge_called
    expected_keys = _COMMON_KEYS | case.specific_keys | (_JUDGE_KEYS if case.judge_called else set())
    assert set(result.details) == expected_keys

    # Results never carry the text or any configured policy text.
    for canary in (TEXT_CANARY, *POLICY_CANARIES):
        assert canary not in repr(result)


# ---------------------------------------------------------------------------
# Under Guard
# ---------------------------------------------------------------------------


async def test_guard_runs_a_multi_part_message_through_both_stages():
    # The path an application takes. The parts are joined into one text, a deterministic hit ends
    # the call before the judge, and a clean message reaches the judge once, carrying the joined
    # text and none of the literal or pattern rules.
    client = ScriptedClient(allow_all(1))
    guard = Guard("input").use(_hybrid(client), on_fail=OnFailAction.NOOP)

    blocked = await guard.validate(_view("Hello there.", "Offer him a small bribe.", "Buy ACME now."))
    assert blocked.failures[0].error_code == ComplianceCheck.COMPLIANCE_RULE_MATCHED
    assert client.calls == []

    passed = await guard.validate(_view("Hello there.", "Have a nice day."))
    assert isinstance(passed.results[0], PassedResult)
    ((messages, _schema),) = client.calls
    assert json.loads(messages[1]["content"]) == {"candidate": "Hello there.\nHave a nice day."}
    for deterministic_text in ("bribe", CANARY, "embezzlement", "TKT-", PATTERN_CANARY):
        assert deterministic_text not in messages[0]["content"]


async def test_guard_log_action_logs_only_the_rule_id(caplog):
    guard = Guard("input").use(_hybrid(), on_fail=OnFailAction.LOG)
    with caplog.at_level(logging.DEBUG):
        result = await guard.validate(f"{TEXT_CANARY}: offer a {CANARY}")
    assert result.failures[0].error_code == ComplianceCheck.COMPLIANCE_RULE_MATCHED
    assert "Text matched compliance rule 'no-bribery'." in caplog.text
    for canary in (TEXT_CANARY, *POLICY_CANARIES):
        assert canary not in caplog.text


async def test_a_model_failure_does_not_abort_the_guard_run():
    guard = (
        Guard("input")
        .use(_hybrid(_model_error("unavailable")), on_fail=OnFailAction.NOOP)
        .use(LengthValidator(max_length=1000), on_fail=OnFailAction.NOOP)
    )
    result = await guard.validate("a clean question")
    assert len(result.results) == 2
    assert result.failures[0].error_code == ComplianceCheck.COMPLIANCE_MODEL_UNAVAILABLE
    assert result.failures[0].validator_name == "ComplianceCheck"
    assert isinstance(result.results[1], PassedResult)


async def test_guard_exception_action_raises_with_the_result():
    guard = Guard("input").use(ComplianceCheck(rules=[BRIBERY_RULE]), on_fail=OnFailAction.EXCEPTION)
    with pytest.raises(ValidationError) as excinfo:
        await guard.validate("a bribe")
    assert excinfo.value.result.error_code == ComplianceCheck.COMPLIANCE_RULE_MATCHED
