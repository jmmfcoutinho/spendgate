# ADR-0049: The hold is sized on the body that is sent

**Status:** Accepted (amends [ADR-0025](0025-hold-and-usage-hardening.md)); amended by [ADR-0055](0055-json-body-cap-and-gate-charge.md) (the gate charges a JSON byte at least the peak its memory table asserts)
**Date:** 2026-11-30

## Context

The hold was sized on the client's body, and the adapter built the provider's body after the hold.
Where the two differ, the hold covered something that was never sent:

- Gemini and Bedrock take tool arguments, tool results and schemas as JSON, so the adapter parses
  and writes them again: `9e15` (4 bytes) is sent as `9000000000000000.0` (18).
- Gemini wants the function's name in every tool result; the adapter copied it from the call,
  whatever its length. 0.2 MB became 300 MB in memory.
- Bedrock takes an output schema as a string; writing it with ASCII escapes made one byte six.
- JSON bodies (ElevenLabs' aside) were ASCII-escaped on the wire, up to six bytes for one.
- The estimate itself built an indented copy of tool definitions and schemas to size its byte bound.
  Indentation costs two bytes per level and element: at depth 900, 900 times the body.

## Decision

- **Render before the hold (M-42).** The port gains `render(req) -> Sent`: the whole upstream body
  but for the model name, which only the routed deployment knows. It is pure and runs after
  `validate` and the count of the client's body, before limits and hold. `translate` sends exactly
  those bytes and adds the model name, URL and credentials. The byte bound is never below them (image
  payloads aside, which are held as image tokens).
- **Hold the larger of the two bodies.** The walk of the client's body stays as it was. A converted
  body (Gemini, Bedrock) is counted beside it, and the larger is held, separately for the structured
  fields (tools, tool choice, output format) and for the rest, and for images, so what is sent can
  raise a hold and never lower it. Where the provider may render JSON (tool definitions, output
  formats, tool calls and Gemini's tool results) the sent value is counted whole, names,
  descriptions, framing and escapes included: Anthropic's documentation gives "the functions
  available in JSONSchema format" as the prompt, and nobody documents Gemini's. An adapter that keeps
  the client's shape shares its values; anything it changes or adds is counted on top.
- **The bound counts each group at its widest rendering** (indented, ASCII-escaped): the structured
  values together and the plain ones together, the larger of the two bodies for each. It is never
  below the sent bytes.
- **A last check before the send.** If `translate` returns more than was rendered plus 8 KiB (model
  name, multipart headers) and the uploaded file, the call is `internal_error`, nothing is sent and
  the hold is released.
- **A growth limit (M-43).** The rendered body is at most 6 times the client's body plus 8 KiB, else
  `request_too_large` with nothing held. No accepted request reaches it: the worst accepted unit is
  a Gemini tool result carrying a 128-character name (about 4 to 5.5 times); numbers reach 4.5.
- **Field limits that make the factor hold.** Gemini function names match `[A-Za-z0-9_:.-]{1,128}`
  ("Must be a-z, A-Z, 0-9, or contain underscores, colons, dots, and dashes, with a maximum length of
  128", Gemini API reference, `FunctionDeclaration.name`, read 2026-11-30; Vertex AI documents 64 and
  refuses more itself). Bedrock tool names match `[a-zA-Z0-9_-]{1,64}` and tool use ids
  `[a-zA-Z0-9_.:-]{1,64}` (Converse API reference, `ToolSpecification`, `ToolUseBlock`,
  `ToolResultBlock`, read 2026-11-30). A Gemini tool message must name its call. Counts (tools,
  messages, stop sequences) need no limit: each costs the client as much as it costs us.
- **JSON depth is at most 100** in tools, schemas, output formats and converted tool arguments (the
  limit other fields already had), a conservative number: OpenAI's Structured Outputs guide allows 10
  levels; we found no documented limit for the others. The client's own levels count, an
  empty innermost one included, and what an adapter wraps around a value does not use the limit up.
  With the levels the request shape itself takes, that leaves lists nested inside the value: 96 in a
  chat tool's parameters, 97 in an output format's schema, 97 in Anthropic and Responses tools, and
  99 in an object of Gemini or Bedrock tool arguments or of an Anthropic `tool_use` input.
- **One encoder.** Bodies are compact UTF-8, written a window at a time from ASCII: one wide string
  of the whole body would take four bytes per character for a single emoji.
- **A lone surrogate is sent as its JSON escape** (`\ud83d`), in text, tool results and arguments,
  as releases up to 0.6.1 sent it on every adapter but ElevenLabs, where it failed with a 500 and is
  now served. UTF-8 cannot carry one, and half an emoji, what cutting a string leaves, stays in the
  history: refusing it would refuse every later turn. It counts as the six bytes of the escape in
  the hold and in the bound.
- **`NaN`, `Infinity` and numbers that overflow** are not JSON and are `invalid_request`. A Gemini
  tool result is the exception: text that is a JSON object but cannot be written again (such a
  number, or too deep) is sent as the text it is, for the same reason.
- **Repeats are counted once, and cheap things in runs.** What an adapter adds is a repeat (a copied
  name) or a number that prints long. Whole numbers, symbols and scripts counted at their bytes are
  counted by length; a word or text is remembered, up to 4,096 of each and in bytes a start of 32 KiB
  plus one per character seen. No count changes.
- **An image is a type, not a label.** In a rendered body only a `core.media.ImageData` string is an
  image; client JSON cannot contain one, so text cannot be labelled as pixels.

## Consequences

- A request the provider's adapter cannot carry is refused before limits, budget and session steps
  are touched; it used to be held and released.
- No hold is lower than before, with one exception: an emoji written as two three-byte halves (not
  valid UTF-8, which Python's JSON reads) in tools or an output format is held as the emoji it is
  sent as. Releases up to 0.6.1 counted the halves apart. It is not below what is sent. Holds for
  Gemini and Bedrock are a little higher (longer key names, framing of tool calls), and grow where
  the sent body grows. The long-context tier is reached slightly earlier, as the framing and escapes
  of the sent body count as bytes.
- **Memory is measured, not bounded by a rule.** Peak memory before the send was compared with
  0.6.0's on 1,935 bodies of 256 KiB, each shape also with one emoji and one CJK character. There it
  was above 0.6.0's by at most 181 KB: small windows, and what is remembered of repeats, which grows
  with the text up to a few MiB a request. That holds for those bodies and no others. A body that is
  one long word took at most 6.5 times its size from 256 KiB to 4 MiB, against 4.3 to 28 on 0.6.0.
  No ceiling is proven, so size the container with headroom above the gate's memory. The shapes
  the tests name peak at up to about 50 times their size (52 is asserted), and the gate charges a
  JSON byte 56 times so that it covers them ([ADR-0055](0055-json-body-cap-and-gate-charge.md)).
- What is found is counted and not kept, and the sent bytes are built after the body was counted, so
  the two do not need their working memory at once.
- A Gemini or Bedrock conversation whose history already holds tool arguments deeper than that is
  refused at every later turn: start a new one, or drop the call from the history. A deeper Gemini
  tool result is sent as text, and arguments on OpenAI and Azure OpenAI are a string and untouched.
- Refused now, accepted before: the names, ids, depth and numbers above, and, for Gemini, a
  non-text tool description, non-numeric `temperature`/`top_p` and `stop` that is not text.
- The upstream bytes differ (UTF-8 instead of escapes, key order). The JSON value differs in three
  places: Bedrock's output schema, a string, is compact and UTF-8 (a provider that caches compiled
  schemas by text may compile each once more); a Gemini tool result that cannot be written again is
  text; a null Gemini `temperature` or `top_p` is left out.
- A hold still rests on the heuristic for tokens (M-14), not on bytes.

## Rejected

- **Patch each field** (cap names, count floats apart): the next adapter field reopens the hole.
- **Check after `translate` only:** the hold's price basis is a token estimate, so a size check
  cannot say whether it covers the body, and refusing late holds and releases for nothing.
- **Hold one token per byte sent:** safe, and two to four times too large for ordinary text.
- **Move all of `translate` before the hold:** it needs a routed deployment and its credentials,
  and no provider credential should be readied for a call the budget refuses.
- **Keep the client's number spelling:** Python's parser does not, and a custom one would be slower
  than counting what is sent.
