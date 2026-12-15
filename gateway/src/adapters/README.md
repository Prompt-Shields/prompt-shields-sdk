# API Adapters

Adapters enable **universal API compatibility** by translating between different API formats at the handler level. This allows any provider to support multiple API formats without per-provider modifications.

## Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│                         Incoming Request                            │
│                    (Responses API / Messages API)                   │
└───────────────────────────────┬─────────────────────────────────────┘
                                │
                                ▼
┌─────────────────────────────────────────────────────────────────────┐
│                           Adapter Layer                             │
│                                                                     │
│   ┌─────────────────┐              ┌─────────────────┐              │
│   │ responses/      │              │ messages/       │              │
│   │                 │              │                 │              │
│   │ Responses API   │              │ Anthropic       │              │
│   │ → Chat Complete │              │ Messages API    │              │
│   │                 │              │ → Chat Complete │              │
│   └─────────────────┘              └─────────────────┘              │
└───────────────────────────────┬─────────────────────────────────────┘
                                │
                                ▼
┌─────────────────────────────────────────────────────────────────────┐
│                    Chat Completions (Unified Format)                │
└───────────────────────────────┬─────────────────────────────────────┘
                                │
                                ▼
┌─────────────────────────────────────────────────────────────────────┐
│                        Provider Layer                               │
│     (Transforms Chat Completions → Provider-specific format)        │
│                                                                     │
│  ┌─────────┐ ┌─────────┐ ┌─────────┐ ┌─────────┐ ┌─────────┐       │
│  │ OpenAI  │ │Anthropic│ │ Groq    │ │ Gemini  │ │ 70+more │       │
│  └─────────┘ └─────────┘ └─────────┘ └─────────┘ └─────────┘       │
└─────────────────────────────────────────────────────────────────────┘
```

## How Adapters Work

### Request Flow

1. **Incoming**: Request arrives in a specific API format (e.g., Responses API)
2. **Adapter Transform**: Converts to Chat Completions (unified format)
3. **Provider Transform**: Existing provider logic converts to provider-specific format
4. **Provider Call**: Request sent to the actual provider

### Response Flow

1. **Provider Response**: Response received in provider-specific format
2. **Provider Transform**: Existing provider logic converts to Chat Completions
3. **Adapter Transform**: Converts back to the original API format
4. **Return**: Response sent to client in expected format

## Available Adapters

### `responses/` - OpenAI Responses API Adapter

Enables all 70+ providers to support OpenAI's newer Responses API.

**Files:**

- `requestTransform.ts` - Responses API → Chat Completions
- `responseTransform.ts` - Chat Completions → Responses API
- `streamTransform.ts` - Real-time SSE chunk transformation
- `index.ts` - Exports and native provider detection

**Native Providers** (bypass adapter): `openai`, `azure-openai`

**Signed thinking round-trip (PS fork, #73).** Anthropic, Bedrock and
Vertex AI sign thinking blocks and, with extended thinking and tools, need
the signed blocks of a tool-use turn back on the next request. Reasoning
items from these providers carry the blocks in `encrypted_content` as
`ps-thk1:<provider>:<base64 JSON>` (`thinkingCarry.ts`); when a client sends
such an item back, it becomes the leading `content_blocks` of the next
assistant message, for the issuing provider only. Native Responses targets
never receive these items (`stripIssuedThinking` in `tryPost`).

### `messages/` - Anthropic Messages API Adapter

Enables all providers to accept Anthropic's Messages API format.

**Files:**

- `requestTransform.ts` - Messages API → Chat Completions
- `responseTransform.ts` - Chat Completions → Messages API
- `streamTransform.ts` - Real-time SSE chunk transformation
- `index.ts` - Exports and native provider detection

**Native Providers** (bypass adapter): `anthropic`, `bedrock`

**Claude Code traffic (PS fork, #73).** Images and documents in a
`tool_result` follow the `tool` messages in a user message (a Chat
Completions tool message carries text only). `document` blocks: text and
content sources become text; a base64 PDF is a `file` part for `openai` /
`azure-openai` and an `image_url` data-URL part otherwise. Server tools and
Anthropic-defined tools (`type` other than `custom`) are dropped; a
`tool_choice` naming one is a 400. `src/tests/regression/claudeCodeSession.test.ts`
replays a recorded Claude Code session against OpenAI, Gemini and a codex
model (via Responses) with guardrails, pseudonymisation and telemetry on.

### `messagesViaResponses/` - Messages API via the Responses API (PS fork, #73)

OpenAI and Azure OpenAI models that only the Responses API serves (codex,
`-pro` reasoning models, deep research) cannot go through Chat Completions.
For them a Messages request is translated straight to a Responses request,
sent to the provider's native `/responses`, and the Responses JSON or SSE is
translated back to Messages. `routesMessagesViaResponses` decides per target.

Routing is decided per target: by model name, unless the target sets
`messages_via_responses` (boolean, in the config) or the request sends
`x-portkey-messages-via-responses: true|false`. `true` forces the route,
e.g. for an Azure deployment named `prod-coder` that serves a codex model;
`false` keeps a target on the Chat Completions adapter. The config key wins
over the header; only `openai` and `azure-openai` targets are ever routed.

| Messages                                           | Responses                                                                                           |
| -------------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| `thinking` enabled                                 | `reasoning.summary: auto` + `include: ["reasoning.encrypted_content"]`                              |
| `thinking` / `redacted_thinking` from this adapter | `reasoning` item (`encrypted_content`), same provider only                                          |
| `thinking` signed by Anthropic                     | dropped (never sent to OpenAI)                                                                      |
| `web_search_*` tool                                | `web_search` tool (`allowed_domains`, `user_location`; `max_uses` dropped; `blocked_domains` → 400) |
| other server tools, Anthropic-defined client tools | dropped; `tool_choice` naming one → 400                                                             |
| `tool_result` with images / PDFs                   | `function_call_output` with `input_text` / `input_image` / `input_file` parts                       |

**Thinking round-trip.** With `store: false` the provider keeps no
reasoning between turns, so the encrypted reasoning travels in the thinking
block: `signature` (or `redacted_thinking.data` when there is no summary) is
`ps-rsn1:<provider>:<encrypted_content>`. Messages clients return it
verbatim, and the next request turns it back into a `reasoning` item. The
prefix contains `:`, which a base64 Anthropic signature never does, so an
Anthropic signature is never sent to OpenAI. The provider tag keeps OpenAI
reasoning away from Azure and back (neither can decrypt the other's), e.g.
in a fallback config; that reasoning is dropped instead. Two OpenAI targets
in different organisations share the tag, so a load balance across them can
still get a decryption error; keep such conversations on one organisation.
These signatures mean nothing to Anthropic, so the gateway drops such
thinking blocks before sending a conversation to a native Messages target
(Anthropic, Bedrock, Vertex, ...), e.g. on a fallback from this route. The
`x-portkey-messages-via-responses: true` header is ignored for a target with
guardrails or mutators, which do not run on the Responses route; the config
key still applies.

**Web search.** Results carry the source URLs the provider returned
(`include: ["web_search_call.action.sources"]`), with the URL as the title
and an empty `encrypted_content`. `url_citation` annotations on the answer
become `web_search_result_location` citations (empty `encrypted_index`):
the text is split at the cited spans in a JSON answer, and each annotation
is a `citations_delta` on its text block in a stream. Citations on past
assistant text go back as `url_citation` annotations. Past
`server_tool_use` / `web_search_tool_result` blocks in the history are not
sent back (their findings are in the assistant text).

**Documents, files and citations.** Base64 PDFs go as `input_file` data, URL
PDFs as `input_file.file_url`, and the provider's own Files API ids as
`file_id` (documents and images). An Anthropic Files API id (`file_011…`)
only Anthropic can resolve, so it is a 400. Document citations
(`char_location`, `page_location`, `content_block_location`) have no
Responses equivalent: `citations.enabled` is not honoured and past document
citations are dropped (their text is kept). The Chat Completions route
refuses the same Anthropic ids, image file ids, and URL PDFs for OpenAI /
Azure OpenAI (whose Chat Completions API takes PDFs only as data); on Gemini
3 and later, a tool result's images and documents go inside the
`functionResponse` (`parts`) rather than a user message after it.

**Citations on the Chat Completions route.** For a Messages client on a
Chat Completions target, `url_citation` annotations on the answer (OpenAI
search models, OpenRouter `:online` and its web plugin, any
OpenAI-compatible provider that returns them) become
`web_search_result_location` citations, as on the Responses route: the text
is split at the cited spans in JSON, and in a stream each citation is a
`citations_delta` on its text block, sent just before the block closes.
Gemini Google Search grounding (`groundingMetadata`) maps the same way, as
it does on `/v1/responses`; in a stream it arrives with the last chunk and
is mapped once when the turn finishes, so it cites the last text block.
The other way, a Chat Completions client on an Anthropic target (also Vertex AI, Azure AI Inference and Claude Platform on
AWS Claude models) gets web search citations as `message.annotations`
(`{ type: "url_citation", url_citation: { start_index, end_index, url,
title } }`, offsets in code points of `content`), and in a stream as a
`delta.annotations` chunk right after the cited text block. Annotations
carry only the URL and title, and a Messages client gets an empty
`encrypted_index`. Without strict OpenAI compliance a Chat Completions
client also gets the raw Anthropic blocks in `content_blocks`, including
`encrypted_index`, as before; with strict compliance it never sees them.
Citations from a provider are bounded, since the answer is untrusted: only
`http:` / `https:` URLs, at most 256 per message and 1 MiB of cited text and
titles in total, cited text and titles cut to 2,048 characters, and a cut
never falls inside a pseudonymisation placeholder. Output guardrails scan `cited_text` and titles, and
pseudonymisation replaces them in the history sent upstream. Not mapped:

- Perplexity's top-level `citations` (a URL list with no spans): the `[n]`
  markers stay in the text.
- Citations on past assistant turns, both ways: OpenAI takes no annotations
  on input messages, and Anthropic needs the `encrypted_index` it issued.
  The text is kept.
- Document citations (`char_location`, `page_location`,
  `content_block_location`): no Chat Completions equivalent.
- In a Messages stream, an annotation that arrives after its text block has
  closed (e.g. after a tool call started).
- With pseudonymisation on, annotation offsets follow the restored text,
  in JSON and streams (chat `delta.annotations`, Responses
  `annotation.added`), for every annotation with offsets (`url_citation`,
  `container_file_citation`, `file_citation` / `file_path` `index`). One
  with an offset inside a placeholder is removed (an `annotation.added`
  event for it is not sent). Past 256 annotations on one text, or 100,000
  restored placeholders in one response or stream, annotations with offsets
  over restored text are removed rather than left pointing at the wrong
  text.

Output guardrail redaction moves annotation offsets too, after the
restore, so both count the same (restored) text: JSON and streams (chat
`message.annotations` / `delta.annotations`, Responses `output_text`
annotations, `response.output_text.annotation.added`, and the annotations
of `*.done` and `response.completed` events). A citation whose whole span
was redacted is dropped, and one that starts or ends inside a redaction is
widened to the placeholder. In a stream only texts that can carry
annotations are tracked, at most 100,000 redactions per stream; past that,
the citations of texts still being redacted are dropped. A dropped
`annotation.added` event leaves a gap in `sequence_number`. Citation `url`
values are not scanned by output guardrails.

With pseudonymisation on, annotation titles in Chat Completions and
Responses history are pseudonymised and their offsets follow the
pseudonymised text (an annotation over a replaced value is dropped);
titles in answers are restored. Annotation `url` and `filename` values are
neither pseudonymised upstream nor restored. Not moved: native Gemini
`groundingMetadata` byte offsets on a Gemini pass-through.

Annotation offsets count Unicode code points on both routes.

**Opt-in citation mappings** (`src/adapters/citationsExtended.ts`). The
operator decides: `PS_CITATIONS_EXTENDED=true` turns them on for every call
(`x-ps-citations: default` turns them off for one call),
`PS_CITATIONS_EXTENDED=allow_header` lets a call turn them on with
`x-ps-citations: extended`, and anything else (the default) keeps them off
and ignores the header. The mode is never read from a config (a
`psCitations` field is removed where the config is parsed). Encrypted
indices need `PS_CITATIONS_SECRET` (at least 32 characters); without it no
index leaves the gateway and no history citation goes upstream. With the
mode on, the gateway also maps:

- Perplexity `search_results` (else `citations`): each `[n]` marker cites
  source n over the clause that ends at the marker (from the last sentence
  end, line break or marker run before it; `[1][2]` share one clause), as
  `message.annotations` (on the finishing chunk in a stream). A Messages
  client gets them as `web_search_result_location` citations, as any other
  annotation. Markers are found by pattern, so a `[2]` that is not a
  citation (an array index in code) can be cited too.
- Anthropic web search citations carry their `encrypted_index` on the Chat
  Completions annotation, signed by the gateway
  (`url_citation.encrypted_index` = `ps1.<mac>.<index>`, HMAC-SHA256 under
  a key derived from `PS_CITATIONS_SECRET` over the caller, the cited URL
  and Anthropic's index; the caller is the virtual key, else the OIDC
  subject, else a digest of the provider credential and host plus the
  caller's `x-ps-team` / `x-ps-project`, which are unauthenticated and only
  keep apart callers that share a credential and name themselves). An index
  that is not a base64 token of at most 4,096 characters is dropped. A URL
  any part of which (path included) reads as personal data is cited
  without an index: it would be pseudonymised on the way back and the
  citation dropped.
- History to Anthropic: an assistant message's `url_citation` annotations
  whose signed index verifies (same secret, same caller, same URL) go back
  as `web_search_result_location` text block citations with Anthropic's
  index, the text split at the cited spans. Unsigned, forged, another
  caller's or another URL's indices are dropped and the text goes as
  before, so a client cannot make the gateway send arbitrary data upstream
  in a citation. The cited text is the annotated span of the message
  (Anthropic's own cited text, a page excerpt, is not in a Chat Completions
  message), the title is `null`, and the URL goes without its query and
  fragment. With pseudonymisation on, psPseudonymise moves the offsets to
  the pseudonymised text first (`utils/annotationOffsets.ts`, as for the
  default mapping); a span is never cut inside a placeholder. A history
  message whose text an input guardrail redacted sends no citations (no
  edit map there, so its offsets are dropped).
- Every string in request annotations and Anthropic text block
  `citations` (`title`, `url`, `encrypted_index`, `cited_text` and any
  other field, at any depth, on every one; message-level and content-part)
  is scanned by input guardrails and
  pseudonymised like message text (`src/utils/annotationText.ts`; offsets
  are kept), for every provider and whatever the mode: OpenAI-compatible
  targets get annotations as given. Objects nested more than 32 levels
  inside an annotation are replaced with null. A changed URL or index no
  longer verifies, so that citation is dropped.
- Cited URLs (all of the above) are parsed and re-serialised: http(s), at
  most 2,048 characters, no whitespace or control characters, no user
  info; a URL whose decoded query or fragment holds personal data is not
  cited.
- With a pseudonymised prompt, extended annotations (JSON and stream)
  follow the restored text and titles as in the default mapping; one
  inside a restored placeholder is dropped.
- Document citations: a `file` part with `citations: { enabled: true }` asks
  Anthropic for them. `char_location`, `page_location` and
  `content_block_location` citations of a document given by `file_url`
  (http(s)) become `url_citation` annotations to that URL (title: the
  document title), over the cited text block's span. The page, character
  or block range is not kept: an annotation has no field for it. Citations
  of base64, text or file-id documents are dropped: a Chat Completions
  annotation cites a URL, and making one up (a `data:` URL, a file id)
  would not be faithful and would copy the document into the answer. The
  `file_url` is echoed as given (it may be a presigned URL with a token in
  its query): it ends up in the answer, so in cached answers and response
  logs, as it already is in request logs.
- Gemini grounding for a Messages client: each `webSearchQueries` entry (at
  most 16) as a `server_tool_use` (`web_search`, `input.query`) and a
  `web_search_tool_result` block. Gemini does not say which query found
  which page, so all web sources (URL and title, no encrypted content) go
  on the first result. In JSON the blocks come before the text; in a
  stream, grounding arrives with the last chunk, so they follow the text.
  `usage.server_tool_use` is not set (the searches are billed by Google,
  not as Anthropic web searches).

Still not mapped: citations in a Messages client's history sent to a Chat
Completions target. OpenAI's Chat Completions API takes no `annotations`
on input messages (it rejects unknown message fields), and no
OpenAI-compatible target documents them, so the text is kept as before.
Cached answers of the two modes are kept apart (the mode is part of the
cache scope).

## Adding a New Adapter

1. Create a folder: `src/adapters/{api-name}/`
2. Implement transforms:
   - `requestTransform.ts` - Convert incoming format → Chat Completions
   - `responseTransform.ts` - Convert Chat Completions → outgoing format
   - `streamTransform.ts` (if streaming differs)
3. Export from `index.ts`
4. Integrate in the relevant handler

## Design Principles

- **Handler-level integration**: Adapters are applied once at the handler, not per-provider
- **Chat Completions as pivot**: All adapters translate to/from Chat Completions
- **Minimal overhead**: Optimized for low latency and memory usage
- **Native passthrough**: Providers with native support bypass the adapter entirely

## Key Design Decisions

### Reasoning/Thinking Support

**For Chat Completions**: Reasoning data requires `strictOpenAiCompliance: false` because
it's a non-standard Portkey extension (via `content_blocks`).

**For Responses API**: The `reasoning` output item is **part of the standard spec**, not
an extension. Therefore, we:

1. **Force** `strictOpenAiCompliance: false` for the underlying chatComplete call
2. **Always** include reasoning output items if thinking data is present

This means users calling the Responses API automatically get reasoning/thinking data
from any provider that supports it (Anthropic, Google, etc.) without setting any flags.

## Supported Features

### ✅ Fully Supported

- Text input/output
- Multi-turn conversations
- Function tool calls
- Token usage tracking
- Reasoning/thinking output (automatically included when provider returns it)
- Streaming responses (SSE events transformed to Responses API format):
  output items open in the order their content arrives (`reasoning` with
  `reasoning_summary_*` events, `message`, one `function_call` per call),
  so there is no empty message item when the model only calls tools; a
  provider error mid-stream ends with `response.failed`; every snapshot
  (`response.created`, `response.in_progress`, the terminal event) echoes
  the request fields (`tools`, `instructions`, sampling, `text`,
  `reasoning`, `metadata`, ...) exactly as the JSON response does
- Messages streams never interleave blocks: parallel tool calls whose
  arguments arrive interleaved are sent as complete `tool_use` blocks, in
  order, when the model finishes

### Conformance suite

`src/tests/regression/adapterConformance.test.ts` drives `/v1/messages` and
`/v1/responses` through the whole app against stub OpenAI-compatible,
Anthropic and Gemini upstreams (text, tool calls, parallel tool calls,
thinking, `max_tokens`; JSON and SSE; multi-turn tool round trips). Every
adapted stream is replayed through the client contracts in
`src/tests/regression/conformance/clientContracts.ts`, which mirror the
Anthropic SDK accumulator (used by Claude Code) and the `openai` SDK
`ResponseStream` accumulator plus the `.done` events Codex reads;
provenance is documented in that file.

### ❌ Not Supported (Responses API-only features)

- `previous_response_id` state management
- Built-in tools (web_search, file_search, computer_use)
- `input_file` content type

## Provider-Specific Parameters

### Reasoning/Thinking

Different providers have different mechanisms to enable reasoning. The gateway maps
`reasoning.effort` to each provider's native format automatically.

| Provider              | Parameter          | Mapping                                                                     |
| --------------------- | ------------------ | --------------------------------------------------------------------------- |
| OpenAI (o-series)     | `reasoning.effort` | Passthrough as `reasoning_effort`                                           |
| Anthropic (Opus 4.5+) | `reasoning.effort` | Mapped to `output_config.effort`                                            |
| Anthropic             | `thinking`         | Direct passthrough (supports `type: 'enabled'`, `'adaptive'`, `'disabled'`) |
| Google / Vertex AI    | `reasoning.effort` | Mapped to `thinking_config` / `thinkingConfig`                              |

**Note:** For Anthropic, you can use either `reasoning.effort` (mapped to `output_config.effort`)
or the native `thinking` parameter directly. For Claude 4.6+, adaptive thinking
(`thinking: { type: "adaptive" }`) combined with `reasoning.effort` is the recommended approach.
