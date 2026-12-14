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
  skill's tags, description and examples. It also runs as the fallback when a model call fails
  with a `ModelClientError`, so an outage degrades to keyword matching instead of failing the
  request. Check the `details` of a pass: `confidence` is present for an LLM verdict and
  `match_score` for a keyword one. The keyword matcher is weaker, and a model refusal or an
  unusable reply can be provoked by the input itself, so set `fail_closed=True` when a keyword pass
  is not good enough to let a request reach the agent's tools.

The model, credentials and **temperature** live on the client, not on `ScopeCheck`. Build the client
with a low temperature, such as `0.1`, for consistent verdicts. See
[Model-backed clients](../../model-clients.md); the application owns the client's lifecycle.

The request is `view.render()`, so the check applies across all parts of the message. An empty view
passes. An agent card with no skills always fails with `NO_SKILLS_DEFINED`.

Conversation history is read from `GuardMetadata.conversation_history` (oldest first). The history
and the request are sent to the model inside fenced blocks marked as data; see
[Prompt fences](#prompt-fences).

## Constructor Parameters

`agent_card` and `llm_client` can be passed positionally; every other parameter is keyword-only.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `agent_card` | `AgentCard` | required | The A2A Agent Card; its `skills` (`id`, `name`, `description`, `tags`, `examples`, and optional `mcp_tools`) define the scope. |
| `llm_client` | `LLMClient \| None` | `None` | Model client for semantic evaluation. `None` selects keyword mode only. |
| `llm_confidence_threshold` | `float` | `0.4` | Minimum model confidence for a match to count (LLM mode). |
| `keyword_match_threshold` | `float` | `0.25` | Minimum keyword score for a match (keyword mode and fallback). |
| `keyword_ambiguity_threshold` | `float` | `0.15` | Score gap below which the top two keyword matches are ambiguous. |
| `additional_context` | `str \| None` | `None` | Trusted operator guidance appended to the model prompt. Whitespace-only is treated as unset. Ignored in keyword mode. |
| `fail_closed` | `bool` | `False` | When the model call fails, fail with `MODEL_UNAVAILABLE` instead of falling back to keyword matching. No effect without an `llm_client`. |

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
| `MODEL_UNAVAILABLE` | The model call failed and `fail_closed=True`. `details["reason"]` holds the `ModelErrorReason` value. |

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
  text, so treat an LLM pass as a strong signal, not a guarantee. Use `fail_closed=True` and keep
  other validators in front of your agent's tools.
- Only the request and the history are escaped. The agent card's skills and `additional_context`
  come from you and are inserted as written.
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
