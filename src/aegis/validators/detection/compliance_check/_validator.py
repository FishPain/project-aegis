"""Reject text that violates an operator-declared content policy.

This module holds :class:`ComplianceCheck`, whose class docstring is the living specification. See
``docs/validators/detection/compliance-check.md`` for the user-facing guide.

The design in short:

1. **One concern.** The validator detects prohibited content under a policy the operator supplies.
   It ships no built-in policy or word list, because no universal compliance list exists and a
   default list would enforce someone else's guess.
2. **Two stages, inside one validator.** Deterministic rules (literal terms and regular
   expressions) run first. Topic rules go to an LLM judge only when no deterministic rule
   matched, so a conclusive, reproducible hit never pays for a slow, nondeterministic model call.
   The staging has to live inside one validator, because ``Guard`` runs separate validators
   concurrently and could not order them.
3. **Fail closed.** Anything that stops a full evaluation (ill-formed input, an oversized input, a
   model outage, an unusable reply, an undecided judge) is a ``FailedResult``, never a pass. The
   application decides what to allow by branching on the error code in its ``on_fail`` handler.
4. **Safe reporting.** Results carry rule ids, counts, and categorical reasons only. They never
   carry the text, the configured terms, patterns, or definitions, provider messages, or model
   output beyond the validated verdicts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final, Literal

from aegis.metadata import GuardMetadata
from aegis.validators.base import (
    BaseValidator,
    ContentType,
    ContentView,
    FailedResult,
    PassedResult,
    ValidationResult,
)
from aegis.validators.detection.compliance_check._deterministic import (
    DeterministicStage,
    OversizedCopy,
    RuleHit,
)
from aegis.validators.detection.compliance_check._judge import (
    PROMPT_REVISION,
    Direction,
    JudgeFailure,
    JudgeFailureKind,
    JudgeVerdicts,
    RequestTooLarge,
    TopicJudge,
)
from aegis.validators.detection.compliance_check._rules import (
    LONE_SURROGATE,
    LiteralRule,
    PatternRule,
    Rule,
    TopicRule,
)

if TYPE_CHECKING:
    from aegis.model_clients import LLMClient

# Policy caps. They bound construction-time work, per-call matching work, and the size of the
# judge prompt, so a large policy cannot turn this validator into a resource sink.
MAX_RULES: Final = 256
MAX_LITERAL_TERMS: Final = 1024
MAX_FUZZY_TERMS: Final = 64
MAX_PATTERNS: Final = 64
MAX_TOPIC_RULES: Final = 16

DEFAULT_MAX_INPUT_CHARS: Final = 32_768

# Fixed judge budgets. The largest judge request, in characters, counting both messages and the
# reply schema. A character budget is not a token guarantee, so the endpoint must still reject oversized requests.
JUDGE_MAX_REQUEST_CHARS: Final = 65_536
# The outer deadline for one judge call. It is longer than the shipped clients' 30-second default,
# so their own timeout stays the normal path and this deadline only bounds a custom client that
# has none.
JUDGE_DEADLINE_SECONDS: Final = 60.0

Decision = Literal["pass", "violation", "indeterminate"]
Mode = Literal["deterministic", "llm", "hybrid"]


class ComplianceCheck(BaseValidator):
    """Rejects text that violates an operator-declared content policy.

    A **detect-only** validator that runs under ``Guard``. It checks the text against a policy:
    an ordered list of named rules, each exactly one kind.

    - :class:`LiteralRule`: configured words or phrases, matched on word boundaries (or as a
      substring), with optional obfuscation folding and optional typo-tolerant matching.
    - :class:`PatternRule`: configured Python regular expressions.
    - :class:`TopicRule`: natural-language definitions of forbidden subjects, judged by the
      injected ``llm_client``.

    A pass means no configured rule was triggered by the supplied text. It never means the text is
    lawful, safe, or compliant in general.

    **Evaluation order.** Each call stops at the first conclusive stage:

    1. Preflight, in this order: a non-text item gives ``COMPLIANCE_UNSUPPORTED_CONTENT``; a
       non-``str`` value gives ``COMPLIANCE_INPUT_INVALID``; a rendered length over
       ``max_input_chars`` gives ``COMPLIANCE_INPUT_TOO_LARGE`` (the text is never truncated); a
       lone surrogate gives ``COMPLIANCE_INPUT_INVALID``. Empty or whitespace-only text then
       passes with ``empty=True`` and no model call. Zero-width characters are not whitespace, so
       text made only of them is still evaluated.
    2. The deterministic stage: every literal and pattern rule. Any exact match gives
       ``COMPLIANCE_RULE_MATCHED``. Otherwise a fuzzy-only match gives
       ``COMPLIANCE_RULE_SUSPECTED``.
    3. The topic stage: one judge call covering every topic rule. Any ``deny`` gives
       ``COMPLIANCE_TOPIC_BLOCKED``. Otherwise an ``unsupported_language`` verdict gives
       ``COMPLIANCE_LANGUAGE_UNSUPPORTED``, an ``insufficient_context`` verdict gives
       ``COMPLIANCE_INDETERMINATE``, and all ``allow`` verdicts pass.

    The judge never runs after a deterministic hit, and nothing it says overrides one. Topic rules
    are never skipped because a keyword was absent.

    **Matching copies.** Literal and pattern rules each match a private, prepared copy of the
    text. The judge always receives the original text, and the caller's input is never changed.
    Run this validator under ``Guard(normalize=False)``: engine normalization folds homoglyphs
    before any validator runs, so the judge would receive folded text.

    **Normalization and obfuscation folding.** Both are steps of the same text normalization
    (:class:`aegis.NormalizationConfig`), and both change only the private matching copies. They
    are separate switches for four reasons:

    1. ``normalize`` removes only cosmetic differences: full-width letters (``ｂｒｉｂｅ``),
       invisible characters, and extra spaces. It never changes the words.
    2. ``fold_obfuscation`` replaces digits and symbols that look like letters, so ``br1b3``
       becomes ``bribe``. This is a guess, and it can be wrong: ``mp3`` becomes ``mpe`` too.
    3. ``normalize`` applies to literal and pattern rules. ``fold_obfuscation`` applies to literal
       rules only, because a pattern that says ``\\d`` means a real digit.
    4. Each works without the other. Folding replaces look-alikes with lowercase letters, so it
       cannot be combined with ``case_sensitive=True``.

    Turn on ``normalize`` to stop cosmetic tricks. Also turn on ``fold_obfuscation`` when people
    are likely to disguise terms with digits and symbols, and accept that some ordinary words,
    such as ``mp3``, are folded too.

    **Failures.** Every expected model failure becomes a specific ``COMPLIANCE_MODEL_*`` code,
    never a pass and never a violation. There is no retry, no fallback model, and no fail-open
    switch. ``asyncio.CancelledError``, a ``ValueError`` from the client (a caller bug under the
    client contract), and any unexpected exception propagate.

    **Details.** Every result carries ``decision`` (``pass``, ``violation``, or
    ``indeterminate``), ``mode``, ``model_called``, ``rules_total``, and ``rules_evaluated``, plus
    ``direction`` when set, and ``prompt_revision`` and ``client`` when the judge was called. A
    violation adds ``rule_id`` (the first matching rule in configuration order), ``rule_ids``,
    ``match_count`` (distinct rules), ``match_types`` (deterministic codes only), ``severity``
    (the highest set), and ``rule_source`` (when set). The validator keeps no per-call state and
    emits no log lines, so concurrent calls are independent.

    **Determinism.** In ``deterministic`` mode the same text, policy, configuration, and Python
    version give the same result. Unicode data can differ between Python versions. Any result
    reached through the judge has no reproducibility guarantee.

    Example:
        >>> from aegis import Guard
        >>> rule = LiteralRule(id="no-bribery", terms=["bribe", "kickback"])
        >>> guard = Guard("input").use(ComplianceCheck(rules=[rule]))
        >>> result = await guard.validate("Offer the inspector a small bribe.")
        >>> result.failures[0].error_code
        'COMPLIANCE_RULE_MATCHED'
    """

    # Error codes are a released contract once shipped: defined once here as the single source
    # of truth shared by validate(), the tests, and the doc page. Listed in precedence order,
    # which follows the evaluation order, because a later stage never runs after a conclusive one.
    COMPLIANCE_UNSUPPORTED_CONTENT: Final = "COMPLIANCE_UNSUPPORTED_CONTENT"
    COMPLIANCE_INPUT_INVALID: Final = "COMPLIANCE_INPUT_INVALID"
    COMPLIANCE_INPUT_TOO_LARGE: Final = "COMPLIANCE_INPUT_TOO_LARGE"
    COMPLIANCE_RULE_MATCHED: Final = "COMPLIANCE_RULE_MATCHED"
    COMPLIANCE_RULE_SUSPECTED: Final = "COMPLIANCE_RULE_SUSPECTED"
    COMPLIANCE_MODEL_REQUEST_TOO_LARGE: Final = "COMPLIANCE_MODEL_REQUEST_TOO_LARGE"
    COMPLIANCE_MODEL_TIMEOUT: Final = "COMPLIANCE_MODEL_TIMEOUT"
    COMPLIANCE_MODEL_RATE_LIMIT: Final = "COMPLIANCE_MODEL_RATE_LIMIT"
    COMPLIANCE_MODEL_UNAVAILABLE: Final = "COMPLIANCE_MODEL_UNAVAILABLE"
    COMPLIANCE_MODEL_ACCESS_DENIED: Final = "COMPLIANCE_MODEL_ACCESS_DENIED"
    COMPLIANCE_MODEL_REFUSED: Final = "COMPLIANCE_MODEL_REFUSED"
    COMPLIANCE_MODEL_INVALID_RESPONSE: Final = "COMPLIANCE_MODEL_INVALID_RESPONSE"
    COMPLIANCE_MODEL_UNSUPPORTED_REQUEST: Final = "COMPLIANCE_MODEL_UNSUPPORTED_REQUEST"
    COMPLIANCE_MODEL_FAILURE: Final = "COMPLIANCE_MODEL_FAILURE"
    COMPLIANCE_TOPIC_BLOCKED: Final = "COMPLIANCE_TOPIC_BLOCKED"
    COMPLIANCE_LANGUAGE_UNSUPPORTED: Final = "COMPLIANCE_LANGUAGE_UNSUPPORTED"
    COMPLIANCE_INDETERMINATE: Final = "COMPLIANCE_INDETERMINATE"

    # One fixed code and message per judge failure kind. A table keeps the mapping in one place
    # where it can be read and tested at a glance, instead of a chain of if statements.
    _CODE_AND_CAUSE_BY_FAILURE_KIND: Final[Mapping[JudgeFailureKind, tuple[str, str]]] = {
        JudgeFailureKind.CLIENT_TIMEOUT: (COMPLIANCE_MODEL_TIMEOUT, "the model call timed out"),
        JudgeFailureKind.DEADLINE_EXCEEDED: (COMPLIANCE_MODEL_TIMEOUT, "the model call timed out"),
        JudgeFailureKind.RATE_LIMIT: (COMPLIANCE_MODEL_RATE_LIMIT, "the model endpoint rate-limited the call"),
        JudgeFailureKind.UNAVAILABLE: (COMPLIANCE_MODEL_UNAVAILABLE, "the model endpoint was unavailable"),
        JudgeFailureKind.ACCESS_DENIED: (COMPLIANCE_MODEL_ACCESS_DENIED, "the model endpoint denied access"),
        JudgeFailureKind.REFUSED: (COMPLIANCE_MODEL_REFUSED, "the model refused or filtered the request"),
        JudgeFailureKind.INVALID_RESPONSE: (COMPLIANCE_MODEL_INVALID_RESPONSE, "the model returned an unusable reply"),
        JudgeFailureKind.UNSUPPORTED_REQUEST: (
            COMPLIANCE_MODEL_UNSUPPORTED_REQUEST,
            "the model client could not serve the request",
        ),
        JudgeFailureKind.UNKNOWN_REASON: (COMPLIANCE_MODEL_FAILURE, "the model call failed"),
    }

    def __init__(
        self,
        rules: Sequence[Rule],
        *,
        llm_client: LLMClient | None = None,
        direction: Direction | None = None,
        normalize: bool = False,
        case_sensitive: bool = False,
        fold_obfuscation: bool = False,
        max_input_chars: int = DEFAULT_MAX_INPUT_CHARS,
    ) -> None:
        """Configure and freeze the policy.

        Constructing the validator makes no network call. The policy is copied, so later changes
        to the caller's lists have no effect.

        Args:
            rules: The policy: 1 to 256 :class:`LiteralRule`, :class:`PatternRule`, and
                :class:`TopicRule` objects with unique ids. Order matters: the first matching
                rule is the one reported as ``rule_id``. Caps: 1,024 literal terms, 64 terms in
                fuzzy-enabled rules, 64 patterns, and 16 topic rules.
            llm_client: The client that judges topic rules. Required if and only if the policy has
                topic rules, because a rule must never be silently unenforced and a client must
                never be silently unused. Passing one is the explicit opt-in to sending the text
                to a model provider.
            direction: ``"input"`` or ``"output"``: whether the text is sent to the agent or
                written by it. Required if and only if the policy has topic rules, because a rule
                can mean different things for a request and a response, and the deterministic
                stage never reads it.
            normalize: When ``True``, apply Unicode NFKC normalization and strip format
                characters before matching, and collapse whitespace for literal rules, so
                full-width forms, zero-width characters, and extra spacing no longer evade a
                rule. Off by default, so matching is literal unless you opt in. See
                "Normalization and obfuscation folding" above for how it differs from
                ``fold_obfuscation``.
            case_sensitive: When ``False`` (default), literal and pattern matching ignore case.
                This works with or without ``normalize``. Inline flags such as ``(?-i:...)`` keep
                part of a pattern case-sensitive.
            fold_obfuscation: When ``True``, join spaced-out letters and map look-alike digits
                and symbols to letters for literal rules (``br1b3`` and ``b.r.i.b.e`` match
                ``bribe``). Plain numbers are never folded. Off by default because mixed tokens
                such as ``mp3`` carry meaning in ordinary text. Never applied to patterns or to
                the text the judge receives. It works with or without ``normalize``, but it
                requires ``case_sensitive=False``, because the folded letters are lowercase. See
                "Normalization and obfuscation folding" above.
            max_input_chars: The longest text, counting the newlines that join items, the
                validator will inspect. Default 32,768.

        Raises:
            ValueError: If the configuration is invalid: an empty or non-sequence ``rules``, a
                non-rule entry, a duplicate id, an exceeded cap, a term that is empty after
                normalization, a fuzzy rule with no eligible term (6 to 64 characters and at
                most 4 words), topic rules without ``llm_client`` or ``direction``, an
                ``llm_client`` or ``direction`` without topic rules, an unknown ``direction``, a
                non-bool flag, a ``max_input_chars`` that is not a positive integer,
                ``fold_obfuscation=True`` with ``case_sensitive=True``, or topic rules too large
                for the judge's request limit. Messages name rules by id or position, never by
                their text.
        """
        policy = _check_policy(rules)
        _check_flags(
            normalize=normalize,
            case_sensitive=case_sensitive,
            fold_obfuscation=fold_obfuscation,
        )
        _check_positive_int("max_input_chars", max_input_chars)
        if direction is not None and direction not in ("input", "output"):
            raise ValueError("direction must be 'input', 'output', or None.")

        topic_rules = tuple(rule for rule in policy if isinstance(rule, TopicRule))
        _check_judge_options(
            has_topic_rules=bool(topic_rules),
            llm_client=llm_client,
            direction=direction,
        )

        self._policy = policy
        self._direction = direction
        self._max_input_chars = max_input_chars
        deterministic_rules = [
            (rule_index, rule) for rule_index, rule in enumerate(policy) if isinstance(rule, LiteralRule | PatternRule)
        ]
        self._deterministic_rule_count = len(deterministic_rules)
        self._mode: Mode = _derive_mode(
            has_deterministic_rules=bool(deterministic_rules),
            has_topic_rules=bool(topic_rules),
        )
        self._deterministic = DeterministicStage(
            deterministic_rules,
            normalize=normalize,
            case_sensitive=case_sensitive,
            fold_obfuscation=fold_obfuscation,
            max_input_chars=max_input_chars,
        )

        # A topic ordinal is the rule's position among the topic rules. This maps it back to the
        # rule's position in the full policy, which is what results report.
        self._rule_index_by_ordinal = tuple(
            rule_index for rule_index, rule in enumerate(policy) if isinstance(rule, TopicRule)
        )
        self._judge: TopicJudge | None = None
        if topic_rules and llm_client is not None and direction is not None:
            self._judge = TopicJudge(
                client=llm_client,
                topic_rules=topic_rules,
                direction=direction,
                max_request_chars=JUDGE_MAX_REQUEST_CHARS,
                deadline_seconds=JUDGE_DEADLINE_SECONDS,
            )

    async def validate(
        self,
        view: ContentView,
        metadata: GuardMetadata | None = None,
    ) -> ValidationResult:
        """Check the text against the policy and report one verdict.

        Args:
            view: The text to check. Every item must be ``TEXT`` with a ``str`` value. Items are
                joined with ``"\\n"`` (``view.render()``). With ``normalize=True``, a phrase split
                across items is matched where the split is at whitespace.
            metadata: Not read in this version. No conversation history is used.

        Returns:
            ``PassedResult`` when no rule was triggered, or exactly one ``FailedResult`` carrying
            the highest-precedence code (see the class docstring).
        """
        preflight_failure = self._preflight(view)
        if preflight_failure is not None:
            return preflight_failure

        candidate = view.render()
        if not candidate.strip():
            return self._passed(rules_evaluated=0, empty=True)

        outcome = self._deterministic.evaluate(candidate)
        if isinstance(outcome, OversizedCopy):
            return self._failed(
                self.COMPLIANCE_INPUT_TOO_LARGE,
                "Text exceeds the inspection limit after normalization.",
                decision="indeterminate",
                details={"unit": "normalized_chars", "length": outcome.length, "limit": outcome.limit},
            )
        if outcome.exact_hits:
            return self._deterministic_violation(self.COMPLIANCE_RULE_MATCHED, outcome.exact_hits)
        if outcome.fuzzy_hits:
            return self._deterministic_violation(self.COMPLIANCE_RULE_SUSPECTED, outcome.fuzzy_hits)

        if self._judge is None:
            return self._passed(rules_evaluated=self._deterministic_rule_count)
        return await self._run_judge(self._judge, candidate)

    # ------------------------------------------------------------------
    # Preflight
    # ------------------------------------------------------------------

    def _preflight(self, view: ContentView) -> FailedResult | None:
        """Return the first preflight failure, or ``None`` when the view can be inspected.

        The size check sums item lengths before ``render()`` joins them, so an oversized view is
        rejected without building one more large string.
        """
        unsupported_count = sum(1 for item in view.items if item.type != ContentType.TEXT)
        if unsupported_count:
            return self._failed(
                self.COMPLIANCE_UNSUPPORTED_CONTENT,
                "The content could not be inspected: it contains non-text items.",
                decision="indeterminate",
                details={"unsupported_items": unsupported_count},
            )
        values: list[Any] = [item.value for item in view.items]
        if not all(isinstance(value, str) for value in values):
            return self._invalid_input(reason="value_type")

        rendered_length = sum(len(value) for value in values) + max(len(values) - 1, 0)
        if rendered_length > self._max_input_chars:
            return self._failed(
                self.COMPLIANCE_INPUT_TOO_LARGE,
                f"Text exceeds the {self._max_input_chars}-character inspection limit.",
                decision="indeterminate",
                details={"unit": "chars", "length": rendered_length, "limit": self._max_input_chars},
            )
        if any(LONE_SURROGATE.search(value) for value in values):
            return self._invalid_input(reason="unicode_scalar")
        return None

    def _invalid_input(self, *, reason: Literal["value_type", "unicode_scalar"]) -> FailedResult:
        return self._failed(
            self.COMPLIANCE_INPUT_INVALID,
            "The text could not be inspected: it is not well-formed text.",
            decision="indeterminate",
            details={"reason": reason},
        )

    # ------------------------------------------------------------------
    # Topic stage
    # ------------------------------------------------------------------

    async def _run_judge(self, judge: TopicJudge, candidate: str) -> ValidationResult:
        """Run the judge and turn its outcome into a result."""
        outcome = await judge.evaluate(candidate)

        if isinstance(outcome, RequestTooLarge):
            return self._failed(
                self.COMPLIANCE_MODEL_REQUEST_TOO_LARGE,
                "Compliance evaluation could not complete: the model request would exceed its size limit.",
                decision="indeterminate",
                rules_evaluated=self._deterministic_rule_count,
                details={"length": outcome.length, "limit": outcome.limit},
            )
        if isinstance(outcome, JudgeFailure):
            return self._model_failure(outcome, client_name=judge.client_name)
        return self._topic_result(outcome, client_name=judge.client_name)

    def _model_failure(self, failure: JudgeFailure, *, client_name: str) -> FailedResult:
        error_code, cause = self._CODE_AND_CAUSE_BY_FAILURE_KIND[failure.kind]
        details: dict[str, Any] = {}
        if error_code == self.COMPLIANCE_MODEL_TIMEOUT:
            timeout_source = "deadline" if failure.kind is JudgeFailureKind.DEADLINE_EXCEEDED else "client"
            details = {"source": timeout_source}
        elif error_code == self.COMPLIANCE_MODEL_INVALID_RESPONSE and failure.defect is not None:
            details = {"defect": failure.defect.value}
        elif error_code == self.COMPLIANCE_MODEL_FAILURE:
            # The raw reason is never echoed: an unrecognized value carries no meaning a caller
            # could branch on, and a stable placeholder keeps the details contract fixed.
            details = {"reason": "unknown_model_reason"}
        return self._failed(
            error_code,
            f"Compliance evaluation could not complete: {cause}.",
            decision="indeterminate",
            rules_evaluated=self._deterministic_rule_count,
            model_called=True,
            client_name=client_name,
            details=details,
        )

    def _topic_result(self, verdicts: JudgeVerdicts, *, client_name: str) -> ValidationResult:
        rules_evaluated = len(self._policy)
        if verdicts.denied:
            rule_indexes = [self._rule_index_by_ordinal[ordinal] for ordinal in verdicts.denied]
            first_rule = self._policy[rule_indexes[0]]
            return self._failed(
                self.COMPLIANCE_TOPIC_BLOCKED,
                f"Text falls under compliance topic rule '{first_rule.id}'.",
                decision="violation",
                rules_evaluated=rules_evaluated,
                model_called=True,
                client_name=client_name,
                details=self._violation_details(rule_indexes),
            )
        if verdicts.unsupported_language:
            return self._undecided_topics(
                self.COMPLIANCE_LANGUAGE_UNSUPPORTED,
                "the model could not read the text's language",
                verdicts.unsupported_language,
                client_name=client_name,
            )
        if verdicts.insufficient_context:
            return self._undecided_topics(
                self.COMPLIANCE_INDETERMINATE,
                "the model could not decide",
                verdicts.insufficient_context,
                client_name=client_name,
            )
        return self._passed(rules_evaluated=rules_evaluated, model_called=True, client_name=client_name)

    def _undecided_topics(
        self,
        error_code: str,
        cause: str,
        ordinals: tuple[int, ...],
        *,
        client_name: str,
    ) -> FailedResult:
        rule_ids = [self._policy[self._rule_index_by_ordinal[ordinal]].id for ordinal in ordinals]
        return self._failed(
            error_code,
            f"Compliance evaluation could not complete: {cause}.",
            decision="indeterminate",
            rules_evaluated=len(self._policy),
            model_called=True,
            client_name=client_name,
            details={"rule_ids": rule_ids},
        )

    # ------------------------------------------------------------------
    # Result assembly
    # ------------------------------------------------------------------

    def _deterministic_violation(self, error_code: str, hits: tuple[RuleHit, ...]) -> FailedResult:
        first_rule = self._policy[hits[0].rule_index]
        details = self._violation_details([hit.rule_index for hit in hits])
        details["match_types"] = sorted({hit.match_type for hit in hits})
        if error_code == self.COMPLIANCE_RULE_SUSPECTED:
            message = f"Text closely resembles a term of compliance rule '{first_rule.id}'."
            details["edit_distance"] = hits[0].edit_distance
        else:
            message = f"Text matched compliance rule '{first_rule.id}'."
        return self._failed(
            error_code,
            message,
            decision="violation",
            rules_evaluated=self._deterministic_rule_count,
            details=details,
        )

    def _violation_details(self, rule_indexes: list[int]) -> dict[str, Any]:
        """Return the details shared by every violation, for rules listed in policy order."""
        matched_rules = [self._policy[rule_index] for rule_index in rule_indexes]
        first_rule = matched_rules[0]
        details: dict[str, Any] = {
            "rule_id": first_rule.id,
            "rule_ids": [rule.id for rule in matched_rules],
            "match_count": len(matched_rules),
        }
        severities = [rule.severity for rule in matched_rules if rule.severity is not None]
        if severities:
            details["severity"] = max(severities, key=lambda severity: severity.rank).value
        if first_rule.source is not None:
            details["rule_source"] = first_rule.source
        return details

    def _common_details(
        self,
        *,
        decision: Decision,
        rules_evaluated: int,
        model_called: bool,
        client_name: str | None,
    ) -> dict[str, Any]:
        details: dict[str, Any] = {
            "decision": decision,
            "mode": self._mode,
            "model_called": model_called,
            "rules_total": len(self._policy),
            "rules_evaluated": rules_evaluated,
        }
        if self._direction is not None:
            details["direction"] = self._direction
        if model_called:
            details["prompt_revision"] = PROMPT_REVISION
            details["client"] = client_name
        return details

    def _failed(
        self,
        error_code: str,
        error_message: str,
        *,
        decision: Decision,
        rules_evaluated: int = 0,
        model_called: bool = False,
        client_name: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> FailedResult:
        common_details = self._common_details(
            decision=decision,
            rules_evaluated=rules_evaluated,
            model_called=model_called,
            client_name=client_name,
        )
        return FailedResult(
            error_code=error_code,
            error_message=error_message,
            details={**common_details, **(details or {})},
        )

    def _passed(
        self,
        *,
        rules_evaluated: int,
        empty: bool = False,
        model_called: bool = False,
        client_name: str | None = None,
    ) -> PassedResult:
        details = self._common_details(
            decision="pass",
            rules_evaluated=rules_evaluated,
            model_called=model_called,
            client_name=client_name,
        )
        details["empty"] = empty
        return PassedResult(details=details)


# ----------------------------------------------------------------------
# Configuration checks
# ----------------------------------------------------------------------


def _check_policy(rules: Sequence[Rule]) -> tuple[Rule, ...]:
    """Check the policy as a whole and freeze it into a tuple.

    Per-rule checks already ran when each rule was constructed. This covers what only the whole
    policy can show: its shape, duplicate ids, and the caps.
    """
    # A bare string is itself a sequence, so it would be read as a list of one-character entries.
    if isinstance(rules, str) or not isinstance(rules, Sequence):
        raise ValueError("rules must be a list or tuple of rule objects.")
    policy = tuple(rules)
    if not policy:
        raise ValueError("ComplianceCheck requires at least one rule; an empty policy would pass every text.")
    if len(policy) > MAX_RULES:
        raise ValueError(f"rules holds {len(policy)} rules, more than the cap of {MAX_RULES}.")

    seen_ids: set[str] = set()
    for position, rule in enumerate(policy):
        if not isinstance(rule, LiteralRule | PatternRule | TopicRule):
            raise ValueError(f"rules[{position}] is not a LiteralRule, PatternRule, or TopicRule.")
        if rule.id in seen_ids:
            raise ValueError(f"Rule id '{rule.id}' is used more than once.")
        seen_ids.add(rule.id)

    literal_rules = [rule for rule in policy if isinstance(rule, LiteralRule)]
    _check_cap("literal terms", sum(len(rule.terms) for rule in literal_rules), MAX_LITERAL_TERMS)
    fuzzy_term_count = sum(len(rule.terms) for rule in literal_rules if rule.fuzzy)
    _check_cap("terms in fuzzy-enabled rules", fuzzy_term_count, MAX_FUZZY_TERMS)
    _check_cap("patterns", sum(len(rule.patterns) for rule in policy if isinstance(rule, PatternRule)), MAX_PATTERNS)
    _check_cap("topic rules", sum(1 for rule in policy if isinstance(rule, TopicRule)), MAX_TOPIC_RULES)
    return policy


def _check_cap(item_description: str, count: int, cap: int) -> None:
    if count > cap:
        raise ValueError(f"The policy holds {count} {item_description}, more than the cap of {cap}.")


def _check_flags(**flags: bool) -> None:
    for flag_name, flag_value in flags.items():
        if not isinstance(flag_value, bool):
            raise ValueError(f"{flag_name} must be a bool.")
    # The fold's canonical letters are lowercase. Without case-folding, uppercase look-alikes
    # such as "L" would escape it, so the setting would only partly work. Reject it rather than
    # accept a setting that silently does less than it says.
    if flags["fold_obfuscation"] and flags["case_sensitive"]:
        raise ValueError("fold_obfuscation=True cannot be combined with case_sensitive=True.")


def _check_positive_int(name: str, value: object) -> None:
    # bool is a subclass of int, so True would otherwise pass as the budget 1.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")


def _check_judge_options(
    *,
    has_topic_rules: bool,
    llm_client: object,
    direction: Direction | None,
) -> None:
    """Require the judge options exactly when the policy has topic rules.

    A topic rule without a client would never be enforced, and a client without topic rules would
    never be used. Both are configuration mistakes that would otherwise go unnoticed. A
    ``direction`` without topic rules is rejected for the same reason: only the judge reads it.
    """
    if not has_topic_rules:
        if llm_client is not None:
            raise ValueError("llm_client is set, but the policy has no topic rules to judge.")
        if direction is not None:
            raise ValueError("direction is set, but the policy has no topic rules to judge.")
        return

    if llm_client is None:
        raise ValueError("The policy has topic rules, so llm_client is required.")
    if direction is None:
        raise ValueError("The policy has topic rules, so direction ('input' or 'output') is required.")
    # Deferred import: aegis.model_clients loads httpx and jsonschema, which only a policy with
    # topic rules needs (see the _judge module docstring).
    from aegis.model_clients import LLMClient

    if not isinstance(llm_client, LLMClient):
        raise ValueError("llm_client must satisfy the LLMClient protocol (a name and an async complete()).")


def _derive_mode(*, has_deterministic_rules: bool, has_topic_rules: bool) -> Mode:
    if has_deterministic_rules and has_topic_rules:
        return "hybrid"
    if has_topic_rules:
        return "llm"
    return "deterministic"
