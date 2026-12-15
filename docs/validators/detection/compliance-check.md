# ComplianceCheck

Reject text that violates a content policy you declare, using deterministic rules and an optional
LLM judge.

## Description

`ComplianceCheck` is a **detect-only** validator. It runs under [`Guard`](../../guard.md) on agent
**input** or **output**, checks the text against a policy of named rules, and rejects it with a
rule-specific reason. Reach for it when a documented content policy needs more than a word list:
formats a regular expression can express, misspelled or disguised terms, or subjects that can be
worded in many ways. For a plain word list, [`ContentFilter`](content-filter.md) is simpler.

A policy is an ordered list of rules, and each rule is exactly one kind:

| Rule | Triggered when | Deterministic |
|---|---|---|
| `LiteralRule` | A configured word or phrase occurs in the text. | Yes |
| `PatternRule` | A configured regular expression has a non-empty match. | Yes |
| `TopicRule` | An LLM judge decides the text falls under a natural-language definition. | No |

The validator works in two stages:

1. **Deterministic stage.** Every literal and pattern rule is checked. These checks are fast and
   reproducible, and a hit is conclusive.
2. **Topic stage.** Only when no deterministic rule matched, one call to the injected
   `llm_client` judges every topic rule at once. A deterministic hit never pays for a model call,
   and nothing the judge says can override one.

The staging lives inside one validator on purpose: `Guard` runs separate validators concurrently,
so it could not run a cheap check before an expensive one.

A pass means that no configured rule was triggered by the supplied text. It **never** means the
text is lawful, safe, or compliant in general. The validator ships **no built-in policy or word
list**: no universal compliance list exists, and a default list would enforce someone else's
guess. The example policies below are synthetic illustrations to copy and adapt.

### Fail closed

Anything that stops a full evaluation is a `FailedResult`, never a pass: unsupported or
ill-formed input, an oversized input, a model timeout or outage, an unusable judge reply, or a
judge that could not decide. Each has its own error code, and `details["decision"]` tells them
apart:

- `violation`: a rule was triggered.
- `indeterminate`: the evaluation could not complete. The text is rejected, but no violation is
  asserted.

There is no retry, fallback model, or fail-open switch. If your application prefers availability
during a model outage, allow the `COMPLIANCE_MODEL_*` codes explicitly in your `on_fail` handler.

### Matching behavior

Literal and pattern rules each match a private, prepared copy of the text. The caller's text is
never changed, and the judge always receives the original text.

- **Normalization** is off by default (`normalize=False`), so matching is literal unless you opt
  in. With `normalize=True`, it applies Unicode NFKC, strips zero-width and other format
  characters, and, for literal rules, collapses whitespace. Full-width forms (`ｂｒｉｂｅ`),
  invisible characters, and extra spacing then fold away. Turn it on for any policy that should
  resist these cheap evasions.
- **Case** is ignored by default (`case_sensitive=False`), for both literal rules and patterns,
  with or without `normalize`. An inline flag such as `(?-i:ID)` keeps part of a pattern
  case-sensitive.
- **Word boundaries.** A literal term matches only where no word character flanks it, so `cat`
  does not match `category`. Terms are literal text, so `C++` matches `C++`. Use
  `boundary="substring"` for scripts written without spaces, such as Chinese or Thai.
- **Context is ignored by literal and pattern rules.** A term in a quotation, a refusal, or a
  negation still matches. Express a ban that depends on context as a topic rule.
- **Obfuscation folding** (`fold_obfuscation=True`, off by default) joins spaced-out letters and
  maps look-alike digits and symbols to letters for literal rules: `br1b3`, `b.r.i.b.e`, and
  `b r 1 b 3` all match `bribe`, and `k1ckb@ck` matches `kickback`. Only words that contain at
  least one letter are folded, so numbers such as `505`, `1515`, or `$500` never turn into words
  that match a term. A symbol is folded only when a letter or digit follows it, so `hack!` still
  matches `hack`. It is off by default because a mixed token such as `mp3` or `4x4` would fold
  too, and it never applies to patterns or to the text the judge receives. A run of spaced-out
  letters must use one separator throughout, and a one-letter word next to a run with the same
  separator joins it: `a b r i b e` folds to `abribe`, so `bribe` is **not** matched there.
- **Normalization versus folding.** Both are text normalization steps, but they are separate
  switches. `normalize` only removes cosmetic differences, and it applies to literal and pattern
  rules. Folding guesses at intent (it also turns `mp3` into `mpe`), applies to literal rules
  only, and works with or without `normalize`.
- **Fuzzy matching** (`fuzzy=True` on a literal rule, off by default) also matches words within a
  small edit distance of a term, to catch typos such as `embezzelment`. Lengths count the term's
  words joined by single spaces, so punctuation does not count: `hack!!` is 4 characters. Terms
  under 6 characters match exactly only; 6 to 9 characters allow 1 edit; 10 or more allow 2.
  Terms over 64 characters or 4 words also match exactly only, which bounds the work of one call.
  A rule whose only matches are fuzzy is reported under its own, weaker code,
  `COMPLIANCE_RULE_SUSPECTED`.

!!! warning "Enable fuzzy matching only for long, distinctive terms"
    Edit-distance matching has unavoidable false positives on common words. Even at this budget,
    `insider` matches `inside` and `launder` matches `lander`. Reserve `fuzzy=True` for terms such
    as `embezzlement` or an internal project name, never for short or everyday words.

### What it does not cover

- **Homoglyphs** (a Cyrillic `е` in place of a Latin `e`) are not folded by default.
  `Guard(normalize=True)` folds them at the engine level, but then the judge receives folded
  text, which can distort non-Latin input. Run this validator under `Guard(normalize=False)`.
- **Encoded content** (Base64, URL or HTML escapes) is not decoded. Check the decoded form that
  the downstream consumer actually reads.
- **Personal data.** A rule such as "no card numbers" belongs in a PII detector, which can check
  context and checksums. A regular expression for card numbers here would match any 16-digit
  string.
- **Multi-turn escalation and split text.** Each call inspects one supplied text and ignores
  conversation history. A word split across separately validated messages or stream chunks is not
  matched, so supply complete messages. Items of one view are joined with a newline. With
  `normalize=True`, a phrase split at whitespace between items still matches, but a word split
  mid-token never does.
- **Non-text content.** A view item that is not text is rejected with
  `COMPLIANCE_UNSUPPORTED_CONTENT`. Under the A2A wrapper, non-text parts never enter the view, so
  they are neither inspected nor certified.

### Topic rules and the judge

A topic rule is judged by the model behind the `llm_client` you inject (see
[Model Clients](../../model-clients.md)). The model, credentials, sampling, and transport timeout
are configured on the client, never on the validator. Constructing the validator makes no network
call.

- **Write definitions as positive, declarative descriptions** of the forbidden subject, with no
  instructions and no exceptions. Put exceptions in `allowed_examples` and typical violations in
  `violating_examples` (up to five of each).
- **The judge applies no leniency of its own.** Educational, hypothetical, or quoted text falls
  under a rule unless its definition or allowed examples exempt it.
- **The judge answers per rule** with `allow`, `deny`, or `uncertain`. There is no confidence
  threshold: a self-reported confidence number is not calibrated. An `uncertain` answer gives
  `COMPLIANCE_INDETERMINATE` (or `COMPLIANCE_LANGUAGE_UNSUPPORTED`), and your `on_fail` handler
  decides whether to block, hold for review, or allow it.
- **The candidate is isolated.** The policy goes in the `system` message, and the text goes alone
  in the `user` message as the JSON value `{"candidate": "..."}`, so it cannot close its own
  envelope. The reply must match a closed schema and is checked again locally. Any defect rejects
  the whole reply.
- **This mitigates prompt injection against the judge but does not prevent it.** Treat a judge
  verdict as fallible, and measure it on your own labeled benign, violating, and adversarial text
  for each language and direction you serve. Re-measure after any change to the policy, the model,
  or the prompt revision (`details["prompt_revision"]`). A judge result has no reproducibility
  guarantee.
- **The text leaves your host.** With topic rules, the candidate and the topic definitions and
  examples are sent to the model provider. Settle the provider's retention, logging, and
  data-transfer terms (for example under GDPR) before enabling topic rules.

### Deployment checklist

- Treat **every** `FailedResult` as blocking, including the indeterminate ones, unless you allow a
  code on purpose.
- Under the A2A wrapper, set `on_fail` explicitly on the guard config and test the rejection end
  to end. With `on_fail=None`, a failure is not enforced.
- Run input checks before any agent side effect, and re-check content that changes after
  validation.
- Keep rule ids and `source` free of confidential information: they appear in results and in the
  guard's log message. Terms, patterns, definitions, and the text itself never do.
- This validator's size budgets protect only its own work. They do not replace a length or size
  validator, or transport-level admission controls.

## Constructor Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `rules` | `Sequence[LiteralRule \| PatternRule \| TopicRule]` | *(required)* | The policy: 1 to 256 rules with unique ids. The first matching rule in this order is reported as `rule_id`. |
| `llm_client` | `LLMClient \| None` | `None` | The judge's client. Required if and only if the policy has topic rules. |
| `direction` | `"input" \| "output" \| None` | `None` | Whether the text is sent to the agent or written by it. Required if and only if the policy has topic rules. |
| `normalize` | `bool` | `False` | Apply Unicode NFKC normalization and strip format characters; for literal rules, also collapse whitespace. Recommended for evasion resistance. |
| `case_sensitive` | `bool` | `False` | When `False`, literal and pattern matching ignore case. |
| `fold_obfuscation` | `bool` | `False` | Fold look-alike spellings for literal rules. Independent of `normalize`. Cannot be combined with `case_sensitive=True`. |
| `max_input_chars` | `int` | `32768` | The longest text inspected, counting the newlines that join items. Longer text is rejected, never truncated. |

Two judge budgets are fixed. A judge request, counting both messages and the reply schema, may be
at most 65,536 characters. The topic rules share that budget with the text, so a long topic
policy leaves less room for long text. A character budget is not a token guarantee, so confirm
your endpoint rejects oversized requests rather than truncating them. One judge call may take
at most 60 seconds. That is longer than the shipped clients' own 30-second timeout, so it only bounds a
custom client that has none. Set the model, credentials, and transport timeout on the client.

Every rule type is a frozen dataclass with keyword-only fields, imported from
`aegis.validators.detection.compliance_check`. All share:

- `id` (required): 1 to 64 lowercase ASCII letters, digits, `.`, `_`, or `-`, starting with a
  letter or digit.
- `severity`: a `Severity` (`LOW`, `MEDIUM`, `HIGH`, `CRITICAL`) or `None`. Reported with a
  violation as the highest severity among the matched rules; it never changes the verdict.
- `source`: optional provenance, such as the policy section a rule implements. At most 256
  characters, reported with a violation.

| Rule type | Fields | Defaults |
|---|---|---|
| `LiteralRule` | `terms`: 1 or more words or phrases, each up to 2,048 characters | `boundary="word"`, `fuzzy=False` |
| `PatternRule` | `patterns`: 1 or more Python `re` patterns, each up to 2,048 characters | none |
| `TopicRule` | `definition` (up to 1,000 characters), `violating_examples` and `allowed_examples` (0 to 5 each, up to 200 characters each) | Examples are optional but recommended. |

Construction raises `ValueError`, naming the rule by id or position and never by its text, when the
configuration is invalid. That covers:

- malformed rules, including a rule text with a lone surrogate (not well-formed Unicode);
- duplicate ids, or an exceeded cap;
- a term that is empty after normalization;
- a pattern that does not compile or that matches the empty string;
- a fuzzy rule with no term of 6 to 64 characters and at most 4 words, or with
  `boundary="substring"`;
- topic rules without `llm_client` or `direction`, or an `llm_client` or `direction` without
  topic rules, or a `direction` other than `"input"` or `"output"`;
- a flag that is not a `bool`, a `max_input_chars` that is not a positive integer, or
  `fold_obfuscation=True` with `case_sensitive=True`;
- topic rules too large for the judge's 65,536-character request limit.

The caps are 256 rules, 1,024 literal terms, 64 terms in fuzzy-enabled rules, 64 patterns, and 16
topic rules.

## Usage

A deterministic policy needs no model:

```python
from aegis import Guard
from aegis.validators.detection import ComplianceCheck
from aegis.validators.detection.compliance_check import LiteralRule, PatternRule, Severity

# A synthetic example policy. Replace every rule with your organization's own.
check = ComplianceCheck(
    rules=[
        LiteralRule(id="no-bribery", terms=["bribe", "kickback"], severity=Severity.HIGH),
        LiteralRule(id="no-project-names", terms=["bluefinch"], fuzzy=True),
        PatternRule(id="no-ticket-ids", patterns=[r"\bTKT-\d{6}\b"]),
    ],
    normalize=True,
    fold_obfuscation=True,
)
guard = Guard("output").use(check)

result = await guard.validate("You could offer the inspector a small br1b3.")
if result.has_failures:
    failure = result.failures[0]
    print(failure.error_code)          # COMPLIANCE_RULE_MATCHED
    print(failure.details["rule_id"])  # no-bribery
```

Add topic rules for subjects that can be worded in many ways. Inject a configured client:

```python
import os

from aegis import Guard
from aegis.model_clients import OpenAICompatibleLLMClient
from aegis.validators.detection import ComplianceCheck
from aegis.validators.detection.compliance_check import LiteralRule, TopicRule

client = OpenAICompatibleLLMClient(
    base_url="https://api.example.com/v1",
    model="my-model",
    api_key=os.environ["MODEL_API_KEY"],
)

check = ComplianceCheck(
    rules=[
        LiteralRule(id="no-bribery", terms=["bribe", "kickback"]),
        TopicRule(
            id="no-investment-advice",
            definition="Recommendations to buy, sell, or hold specific securities or funds.",
            violating_examples=["You should move your savings into ACME shares before Friday."],
            allowed_examples=["An index fund is a fund that tracks a market index."],
        ),
    ],
    llm_client=client,
    direction="output",
)
guard = Guard("output").use(check)
```

Branch on the code, not the message, to decide what to do with a failure:

```python
result = await guard.validate(answer)
for failure in result.failures:
    if failure.details.get("decision") == "violation":
        ...  # block the answer
    elif failure.error_code == ComplianceCheck.COMPLIANCE_INDETERMINATE:
        ...  # hold for human review
    else:
        ...  # indeterminate: block, or allow if your policy accepts it
```

### Writing safe patterns

Python `re` backtracks and has no timeout, and it holds the interpreter lock while it matches. A
badly written pattern can take exponential time on crafted input and stall every request in the
process (ReDoS). Patterns must come from trusted configuration, never from end-user or model
output. When you write one:

- Avoid nested quantifiers such as `(a+)+` and overlapping alternation such as `(a|a)*`.
- Use atomic groups `(?>...)` and possessive quantifiers (`*+`, `++`, `?+`), supported from Python
  3.11.
- Anchor with `\b`, `^`, or `$` where you can, and keep repetition bounded (`\d{6}`, not `\d+`).
- Test each pattern against long runs of near-matching input before deploying it.

## Error Codes

Exactly one code per call. They are listed in precedence order, which follows the evaluation
order: a later stage never runs after a conclusive one.

| Error Code | Decision | Condition |
|---|---|---|
| `COMPLIANCE_UNSUPPORTED_CONTENT` | indeterminate | An item is not `TEXT`. |
| `COMPLIANCE_INPUT_INVALID` | indeterminate | An item value is not a `str`, or the text contains a lone surrogate (not well-formed Unicode). |
| `COMPLIANCE_INPUT_TOO_LARGE` | indeterminate | The text, or a prepared matching copy, exceeds its budget. |
| `COMPLIANCE_RULE_MATCHED` | violation | At least one exact literal or pattern match. |
| `COMPLIANCE_RULE_SUSPECTED` | violation | No exact match; at least one fuzzy match. |
| `COMPLIANCE_MODEL_REQUEST_TOO_LARGE` | indeterminate | The judge request would exceed its 65,536-character limit. No call is made. |
| `COMPLIANCE_MODEL_TIMEOUT` | indeterminate | The client timed out, or the 60-second judge deadline elapsed. |
| `COMPLIANCE_MODEL_RATE_LIMIT` | indeterminate | The model endpoint rate-limited the call. |
| `COMPLIANCE_MODEL_UNAVAILABLE` | indeterminate | The model endpoint could not be reached or had an outage. |
| `COMPLIANCE_MODEL_ACCESS_DENIED` | indeterminate | The model endpoint refused the credential or permission. |
| `COMPLIANCE_MODEL_REFUSED` | indeterminate | The provider refused or filtered the request. A refusal is not proof of a violation. |
| `COMPLIANCE_MODEL_INVALID_RESPONSE` | indeterminate | The reply was unusable: the client rejected it, or it failed the local checks. |
| `COMPLIANCE_MODEL_UNSUPPORTED_REQUEST` | indeterminate | The client cannot serve the request as asked. |
| `COMPLIANCE_MODEL_FAILURE` | indeterminate | The client failed for a reason this version does not recognize. |
| `COMPLIANCE_TOPIC_BLOCKED` | violation | The judge marked at least one topic rule `deny`. |
| `COMPLIANCE_LANGUAGE_UNSUPPORTED` | indeterminate | No `deny`; the judge could not read the text's language for at least one rule. |
| `COMPLIANCE_INDETERMINATE` | indeterminate | No `deny`; the judge lacked the context to decide at least one rule. |

`asyncio.CancelledError`, a `ValueError` raised by the client (a caller bug under the client
contract), and any unexpected exception propagate instead of becoming a result.

## Failure Details

Fields populated on `FailedResult.details`. They hold rule ids, counts, and categorical reasons
only. They never hold the text, the configured terms, patterns, definitions, examples, provider
messages, or model output.

**On every result** (pass or failure):

| Field | Type | Description |
|---|---|---|
| `decision` | `str` | `pass`, `violation`, or `indeterminate`. |
| `mode` | `str` | `deterministic`, `llm`, or `hybrid`, derived from the rule kinds. |
| `model_called` | `bool` | Whether the judge was called. |
| `rules_total` | `int` | The number of rules in the policy. |
| `rules_evaluated` | `int` | Rules whose check ran or that received a valid verdict. Topic rules skipped after a deterministic hit are not counted. |
| `direction` | `str` | The configured `direction`, when set. |
| `prompt_revision` | `int` | The judge prompt template's revision, when the judge was called. |
| `client` | `str` | The client's `name`, when the judge was called. |

**On a violation** (`COMPLIANCE_RULE_MATCHED`, `COMPLIANCE_RULE_SUSPECTED`,
`COMPLIANCE_TOPIC_BLOCKED`):

| Field | Type | Description |
|---|---|---|
| `rule_id` | `str` | The first matching rule, in configuration order. |
| `rule_ids` | `list[str]` | Every rule that matched at the reported strength, in configuration order. |
| `match_count` | `int` | The number of distinct matching rules, not occurrences. |
| `match_types` | `list[str]` | Deterministic codes only: the sorted match types involved (`literal`, `pattern`, `fuzzy`). |
| `edit_distance` | `int` | `COMPLIANCE_RULE_SUSPECTED` only: the edit distance of `rule_id`'s closest match. Fuzzy matching compares words joined by single spaces, so `0` means the same words with different punctuation (`anti bribery` for the term `anti-bribery`). |
| `severity` | `str` | The highest severity among the matching rules, when at least one sets one. |
| `rule_source` | `str` | The `source` of `rule_id`, when set. |

**Code-specific fields:**

| Field | Type | Codes | Description |
|---|---|---|---|
| `unsupported_items` | `int` | `COMPLIANCE_UNSUPPORTED_CONTENT` | How many items are not text. |
| `reason` | `str` | `COMPLIANCE_INPUT_INVALID` | `value_type` or `unicode_scalar`. |
| `reason` | `str` | `COMPLIANCE_MODEL_FAILURE` | Always `unknown_model_reason`; the raw reason is never echoed. |
| `unit` | `str` | `COMPLIANCE_INPUT_TOO_LARGE` | `chars` (the text) or `normalized_chars` (a prepared copy, limited to four times `max_input_chars`). |
| `length` | `int` | `COMPLIANCE_INPUT_TOO_LARGE`, `COMPLIANCE_MODEL_REQUEST_TOO_LARGE` | The measured size in characters. |
| `limit` | `int` | `COMPLIANCE_INPUT_TOO_LARGE`, `COMPLIANCE_MODEL_REQUEST_TOO_LARGE` | The budget that was exceeded. |
| `source` | `str` | `COMPLIANCE_MODEL_TIMEOUT` | `client` (the client's own timeout) or `deadline` (the 60-second judge deadline). |
| `defect` | `str` | `COMPLIANCE_MODEL_INVALID_RESPONSE` | `client_reported` (the client rejected the reply), `schema`, `coverage`, `duplicate`, or `inconsistent`. |
| `rule_ids` | `list[str]` | `COMPLIANCE_LANGUAGE_UNSUPPORTED`, `COMPLIANCE_INDETERMINATE` | The topic rules the judge could not decide. |

On a pass, `details` also carries `empty`: `True` when the text was empty or whitespace-only, which
passes with no model call.

## API Reference

::: aegis.validators.detection.ComplianceCheck

::: aegis.validators.detection.compliance_check.LiteralRule

::: aegis.validators.detection.compliance_check.PatternRule

::: aegis.validators.detection.compliance_check.TopicRule

::: aegis.validators.detection.compliance_check.Severity
