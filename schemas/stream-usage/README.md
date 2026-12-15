# Stream usage (#389)

Every streamed call reports token usage: measured when the provider sends it,
estimated otherwise. Events say which with `usage_source` (`provider`,
`estimated`, or `counted` for an opt-in exact Claude input count, below);
OpenTelemetry spans with `ps.usage_source`.

- `include-usage.v1.json` — where the gateway (`gateway/src/middlewares/psStreamUsage.ts`)
  and the SDK (`prompt_shields/streaming.py`) ask for usage with
  `stream_options.include_usage`. Tests on both sides check their lists
  against it.
- `vectors/estimates.json` — shared vectors for the estimate below. Both
  `prompt_shields/usage_estimate.py` and `gateway/src/middlewares/psUsageEstimate.ts`
  must return `expected` exactly; `reference` is the count of the family's
  reference tokenizer (below) for the accuracy check.

## The estimate

It approximates a byte-pair tokenizer without shipping a vocabulary. All
arithmetic is in integer hundredths of a token; the result is
`floor((total + 50) / 100)`.

1. Classify each code point: whitespace (the fixed set in the code), ASCII
   digit, ASCII letter, other ASCII (punctuation), accented Latin
   (U+00C0–U+024F except × ÷), other alphabetic (U+0370–U+1FFF and anything
   not listed), symbol (U+2000–U+2BFF, U+FE00–U+FE0F, ≥ U+1F000), Hangul,
   CJK punctuation (U+3000–U+303F, U+FF01–U+FF0F, U+FF1A–U+FF20), CJK.
2. Group runs: consecutive letters of any of the three letter classes form one
   word; otherwise consecutive code points of the same class.
3. Cost each run with the family's parameters (`FAMILY_PARAMS`):
   - ASCII-only word: split at lower→upper case changes; each part of length
     k costs 100 if k ≤ `word_free`, else 100 + 100·⌈(k − word_free)/word_step⌉;
     a part of 4 or more letters ending in a lowercase `a`, `i` or `o` costs
     `vowel_end` more.
   - Word with other alphabetic letters: max(100, length·`alpha`); with
     accented Latin letters: max(100, length·`latin`).
   - Digits: 100·⌈n/`digit_run`⌉. Punctuation: a single mark directly before a
     word costs `glued` (100 if a whitespace run precedes it); otherwise
     100·⌈n/`punct_run`⌉.
   - CJK, Hangul, CJK punctuation, symbols: n times their per-character cost.
   - Whitespace: a final space (or tab before a word) joins the next run
     (before digits only when `digit_space` is 1); after punctuation,
     newlines join that punctuation; anything left costs 100, plus
     `nl_split` when it still holds a line break and ends in another
     whitespace character (a line break, then indentation).
4. Requests add 3 tokens per message and 3 for the reply; images and other
   media count 1,600 tokens.

## Families

| Family | Models | Reference tokenizer the parameters are fitted to |
|---|---|---|
| `o200k` | OpenAI's current models (`gpt-4o`, `gpt-4.1`, `gpt-5`, `o1`/`o3`/`o4`, `gpt-oss`) | OpenAI `o200k_base` |
| `claude` | Anthropic's models, also on Vertex AI and Bedrock (a model name containing `claude`, or vendor `anthropic`) | Anthropic's published tokenizer, npm `@anthropic-ai/tokenizer` 0.0.4 |
| `gemini` | `gemini-*`, `gemma-*`, and vendors `google`, `vertex-ai`, `gemini` (Claude on Vertex AI is `claude`) | the Gemma 3 tokenizer (npm `@lenml/tokenizer-gemma3` 3.7.2, the published `tokenizer.json`), which Google states Gemini 2.0 shares |
| `cl100k` | everything else | OpenAI `cl100k_base` |

`token_family(model, vendor)` / `tokenFamily(model, vendor)` pick it; the
gateway passes the served model and provider.

### Method

The fixtures are the 26 texts in the vectors (prose in six languages, CJK,
Korean, Russian, code in four languages, JSON, SQL, YAML, CSV, logs, URLs,
Markdown, emoji, maths). Each family's parameters were picked from integer
grids by coordinate descent with restarts, minimising first the number of
texts more than 10% off, then the sum of the per-text errors. `nl_split`,
`vowel_end` and `digit_space` were added for the new families, from what
their tokenizers do: Gemma keeps a line break apart from the indentation
after it and digits one per token; Anthropic's tokenizer joins a space with
the digits after it and splits Romance-language words more than English
ones. They are 0 for `o200k` and `cl100k`, whose parameters and vectors are
unchanged. As an overfitting check each family was also fitted on 20 texts
and scored on the other six (support reply, Go, Italian, YAML, Chinese
technical text, maths).

### Accuracy (estimate vs. the reference tokenizer, 26 texts)

| Family | Total | Median text | Texts within 10% | Worst texts |
|---|---|---|---|---|
| `o200k` | +2.9% | 4.9% | 20/26 | French +13.8%, Italian −12.9% |
| `cl100k` | +1.8% | 5.0% | 22/26 | Italian −27.0%, Chinese technical +17.7% |
| `claude` | −0.7% | 1.5% | 25/26 | Chinese technical +23.6%, Markdown −9.8% |
| `gemini` | −3.3% | 3.3% | 25/26 | JSON −14.1%, Japanese +8.9% |

On the six held-out texts (fitted on the other 20) the worst were `claude`
Chinese technical +24%, maths +17%, YAML +11%; `gemini` Italian −14%.

Limits, honestly: the estimate is a fit, not a tokenizer, and texts unlike
the fixtures can be further off. Anthropic says its published tokenizer is
not exact for Claude 3 and later models, whose tokenizer is not public;
exact Claude counts need Anthropic's token-counting API, which the estimate
does not call. The SDK and gateway can call it instead, opt-in
(`PS_ANTHROPIC_COUNT_TOKENS=true`): an estimated input count of a stream sent
to Anthropic is replaced by Anthropic's count after the stream ends, and the
event says `usage_source: "counted"` when every other count is the
provider's (fixture: `count-tokens/anthropic.json`). The same flag counts
Claude on Vertex AI (`count-tokens:rawPredict`) and Bedrock (`CountTokens`)
on the call's own host and region (fixture, built from documented shapes and
marked `recorded: false`: `count-tokens/claude-platforms.json`; its
`_meta.shape_check` says what each shape was checked against; the SDK's boto3 `bedrock-runtime` and `AnthropicBedrockMantle` stream counts: `count-tokens/bedrock-sdk-streams.json`, also `recorded: false`). Gemini's tokenizer is checked through Gemma 3, on Google's
statement that they share it; Gemini 1.x is not separately checked.
Estimates are only used when the provider sent no usage, and are marked
`usage_source: "estimated"`.

To refit: count the fixture texts with each reference tokenizer (offline,
from the npm packages above and `gpt-tokenizer` for OpenAI), search the
parameters, then regenerate `expected` and the `reference` counts.

Changing the algorithm or parameters means regenerating `expected` in the
vectors and keeping both implementations equal.
