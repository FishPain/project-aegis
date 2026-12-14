# ScopeCheck

Reject requests that fall outside the capabilities an A2A agent declares on its Agent Card.

## Description

`ScopeCheck` is a **detect-only** validator that runs under [`Guard`](../../guard.md). It grounds
an agent in the skills listed on its A2A `AgentCard` to prevent task drift and tool misuse: a
request that matches no declared skill, or matches several equally well, is rejected.

It has two modes:

- **LLM mode** (an `llm_client` is given): the model judges intent semantically, using the
  declared skills, any prior conversation, and optional operator guidance. This is what makes
  short replies such as "yes" or "do it" resolvable.
- **Keyword mode** (no `llm_client`): a deterministic matcher scores the request against each
  skill's tags, description and examples. Choose it by leaving `llm_client` out; it is never used
  as a substitute for a failed model call.

The two modes are never mixed. If the model call fails with a `ModelClientError` (a timeout, a rate
limit, an outage, a filtered or unusable reply, and so on), `ScopeCheck` fails with
`MODEL_UNAVAILABLE`. Falling back to keywords could give a different verdict from the model without
the caller knowing the model was skipped, and would hide the outage. The failure's
`details["reason"]` is the `ModelErrorReason`, so a caller can retry, alert or fail the request as
it sees fit.

The model, its credentials and sampling settings such as temperature belong to the client, not to
`ScopeCheck`: you choose them when you build the client, and `ScopeCheck` never sets or overrides
them. The application also owns the client's lifecycle. See [Model-backed clients](../../model-clients.md).

As a starting point, use a low temperature (for example `0.1`) where your client and model support
one, to keep verdicts consistent. That is a suggestion, not a benchmarked recommendation: we have not
yet compared models or settings for accuracy, latency or cost, so evaluate your own model against your
own skills. Not every client or model exposes a temperature setting; if yours does not, use its
defaults.

The request is `view.render()`, so the check applies across all parts of the message. An empty view
passes. An agent card with no skills always fails with `NO_SKILLS_DEFINED`.

Conversation history is read from `GuardMetadata.conversation_history` (oldest first). The history
and the request are sent to the model inside fenced blocks marked as data; see
[Prompt fences](#prompt-fences).

## Constructor Parameters

`agent_card` and `llm_client` can be passed positionally; every other parameter is keyword-only.

| Parameter | Mode | Type | Default | Description |
|---|---|---|---|---|
| `agent_card` | both | `AgentCard` | required | The A2A Agent Card; its `skills` (`id`, `name`, `description`, `tags`, `examples`, and optional `mcp_tools`) define the scope. |
| `llm_client` | selects the mode | `LLMClient \| None` | `None` | Model client for semantic evaluation. `None` selects keyword mode. |
| `llm_confidence_threshold` | LLM | `float` | `0.4` | Minimum model confidence (0.0-1.0) for a match to count. |
| `additional_context` | LLM | `str \| None` | `None` | Trusted operator guidance appended to the model prompt. Whitespace-only is treated as unset. |
| `keyword_match_threshold` | keyword | `float` | `0.25` | Minimum keyword score (0.0-1.0) for a match. |
| `keyword_ambiguity_threshold` | keyword | `float` | `0.15` | Score gap (0.0-1.0) below which the top keyword matches are ambiguous. |
| `normalize` | keyword | `bool` | `False` | Opt in to fold cosmetic changes before matching; see [Normalization](#normalization). |

The two modes are exclusive, so an option only means something in its own mode. Construction raises
`ValueError` if you pass an LLM option without an `llm_client`, or a keyword option with one, instead
of silently ignoring it (otherwise a stricter-looking `keyword_match_threshold` would do nothing while
the model decides). It also raises `ValueError` for a threshold outside 0.0-1.0, and `TypeError` if
`llm_client` has no `complete()` method (such as a leftover model name string) or a threshold is not a
number.

## Usage

```python
from aegis import Guard
from aegis.metadata import GuardMetadata
from aegis.model_clients import OpenAICompatibleLLMClient
from aegis.validators.detection import ScopeCheck

client = OpenAICompatibleLLMClient(base_url="https://api.example.com/v1", model="your-model", temperature=0.1)
try:
    guard = Guard("input").use(ScopeCheck(agent_card=agent_card, llm_client=client))
    result = await guard.validate(
        "yes, go ahead",
        metadata=GuardMetadata(conversation_history=[{"role": "assistant", "content": "Shall I analyze Q3 sales?"}]),
    )
    if result.has_failures:
        print(result.failures[0].error_code)  # OUT_OF_SCOPE
finally:
    await client.aclose()
```

## Error Codes

| Error Code | Condition |
|---|---|
| `OUT_OF_SCOPE` | No skill matches, or the best match is below the confidence / keyword threshold. |
| `AMBIGUOUS_REQUEST` | Several skills match equally well; the message asks the user to clarify. |
| `NO_SKILLS_DEFINED` | The agent card declares no skills. |
| `INVALID_SKILL_ID` | The model returned a skill id that is not on the card. |
| `MODEL_UNAVAILABLE` | The model call raised a `ModelClientError`. `details["reason"]` holds the `ModelErrorReason` value. |

## Result Details

| Result | `details` |
|---|---|
| Pass (LLM) | `matched_skill_id`, `matched_skill_name`, `confidence`, `reasoning`, `mcp_tools` |
| Pass (keyword) | `matched_skill_id`, `matched_skill_name`, `match_score`, `mcp_tools` |
| `OUT_OF_SCOPE` (LLM) | `reasoning`, `available_skills`, `confidence`, `threshold` |
| `OUT_OF_SCOPE` (keyword) | `available_skills`, `best_score`, `threshold` |
| `AMBIGUOUS_REQUEST` | `ambiguous_skills`, plus `reasoning` and `confidence` (LLM) or `scores` and `ambiguity_threshold` (keyword) |

`mcp_tools` lists the matched skill's tools so a caller can constrain what the agent may use.

`error_message` is fixed text built from the agent card, safe to show a caller. `details` can carry
the model's free-text `reasoning` (and its confidence), so log it or show it to operators, but do not
forward it to the end user who sent the request.

## Normalization

`normalize` applies to **keyword mode only**. It is **off by default** (opt in with `normalize=True`),
like the other text-based validators, so nothing is rewritten unless you ask. Turn it on when cosmetic
changes to a request should not change the verdict: full-width letters (`ｓａｌｅｓ`), zero-width or other
invisible characters (`sa\u200bles`, with U+200B hidden in the middle), and extra whitespace.

When enabled, the request and the skills' tags, description and examples are normalized the same way, so
both sides of every comparison fold alike. The steps are Unicode compatibility folding (NFKC), stripping
zero-width and other format characters, and collapsing whitespace. They are script-safe: letters in other
scripts are not rewritten, and look-alike characters are **not** mapped to ASCII (that stays an engine
option, `Guard(normalize=True)`). Case is left as written, because keyword matching already ignores case.
Your agent still receives the original request, and the result's `details` are unaffected.

In LLM mode `normalize=True` raises `ValueError`. The model always reads the request and the conversation
history exactly as written, so it judges the same text your agent receives. A model copes with
full-width and zero-width characters on its own, and stripping them first would hide from the judge
anything carried only by invisible characters.

`ScopeCheck` is a topical scope check, not a defense against obfuscated or smuggled instructions. Keyword
matching ignores invisible text with or without `normalize`, and an LLM judge may or may not read it.
For untrusted input, put a dedicated sanitizer or injection check in front of it.

## Prompt fences

In LLM mode the prompt mixes the validator's own instructions with two pieces of text it does not
control: the request and the conversation history. `ScopeCheck` is a gate, so a request that talks
the model into answering "matches: true" gets past it. To make that harder, each piece is wrapped in
a tag the prompt tells the model to treat as data:

```text
<conversation>
USER: ...                  <- history, one line per message
</conversation>

<user_request>
...                        <- the request
</user_request>
```

The tag names (`conversation`, `user_request`) are fixed in the prompt template and listed in
`FENCE_TAGS` in `_defaults.py`; nothing is generated per call. The fence only helps if the text
inside it cannot end it, so before the text is inserted, every opening or closing fence tag in it
has its `<` replaced with `&lt;`. The match is case-insensitive and tolerates whitespace (`</conversation>`,
`</CONVERSATION >` and `< /conversation>` are all escaped), and ignores other tags and
lookalikes such as `<conversation_id>`. Everything else in the text is passed through unchanged.

What this does not cover:

- It lowers the risk of prompt injection but cannot remove it: the model still reads the untrusted
  text, so treat an LLM pass as a strong signal, not a guarantee. Keep other validators in front of
  your agent's tools.
- Only the request and the history are escaped. The agent card's skills and `additional_context`
  come from you and are inserted as written.
- Only a fence tag written as plain `<conversation>`, `<user_request>` or their closing forms is
  escaped. A tag disguised with full-width or hidden characters reaches the model as written.
- Keyword mode has no prompt, so none of this applies there.

If you edit the prompt template, keep `FENCE_TAGS` in step with the tags it uses. A test fails if a
tag in the template is missing from the list.

## Tuning

The system prompt, the user prompt template, the structured-output schema, the keyword scoring
weights, the stop-word list and the error codes live in one module,
`src/aegis/validators/detection/scope_check/_defaults.py`, apart from the validator logic. The
prompt and the schema are one contract (the prompt says what to return, the schema is what the
client validates it against), so change them together.

## API Reference

::: aegis.validators.detection.ScopeCheck
