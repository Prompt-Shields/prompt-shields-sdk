/**
 * The shared golden usage vectors (#71): raw provider responses, and the
 * usage and cost the gateway's telemetry must derive from them. The SDK
 * runs the same file through its provider adapters
 * (packages/sdk/tests/test_usage_vectors.py), so passing both shows the
 * gateway and the SDK compute the same cost for the same usage object.
 * Each vector is also replayed as a stream (chat chunk, Responses
 * `response.completed`, Anthropic message_start + message_delta).
 */
import { readFileSync } from 'fs';
import { join } from 'path';
import {
  usageDetailFields,
  usageDetails,
  usageTokens,
  withCost,
} from './ps-telemetry';
import { SSEUsageTracker } from './psStreamObserver';

const PRICING_DIR = join(__dirname, '../../../schemas/pricing');
const DOC = JSON.parse(
  readFileSync(join(PRICING_DIR, 'usage-vectors.v1.json'), 'utf8')
);
const VECTORS: any[] = DOC.vectors;
const TOLERANCE = 1e-9;
const USAGE_FIELDS = [
  'tokens_in',
  'tokens_out',
  'tokens_cached',
  'tokens_cache_write',
  'tokens_cache_write_1h',
  'tokens_reasoning',
  'tokens_audio_in',
  'tokens_audio_out',
  'web_search_requests',
  'service_tier',
  'provider_cost',
];

/** The event's usage fields; `details` (before usageDetailFields turns a
 * reported cost into `cost`) supplies `provider_cost`. */
function usageOf(event: any, details: any): Record<string, unknown> {
  const all = { ...event, ...details };
  const out: Record<string, unknown> = {};
  for (const k of USAGE_FIELDS) if (all[k] !== undefined) out[k] = all[k];
  return out;
}

function expectCost(event: any, vector: any) {
  if (vector.expected_cost === null) {
    expect(event.cost).toBeUndefined();
    return;
  }
  expect(event.cost).toBeDefined();
  expect(Math.abs(event.cost - vector.expected_cost)).toBeLessThan(TOLERANCE);
  if (vector.expected_cost_source)
    expect(event.cost_source).toBe(vector.expected_cost_source);
}

/** The vector's body as the SSE stream the provider would have sent. */
function sse(vector: any): string {
  const body = vector.body;
  const data = (o: unknown) => `data: ${JSON.stringify(o)}\n\n`;
  if (vector.api === 'chat_completions') {
    return (
      data({
        object: 'chat.completion.chunk',
        model: body.model,
        service_tier: body.service_tier,
        choices: [{ index: 0, delta: {}, finish_reason: 'stop' }],
        usage: body.usage,
      }) + 'data: [DONE]\n\n'
    );
  }
  if (vector.api === 'responses') {
    return (
      'event: response.completed\n' +
      data({ type: 'response.completed', response: body })
    );
  }
  // Anthropic: counts, tier and speed on message_start; the final output
  // count and server tool requests on message_delta, which repeats the
  // tier without the speed.
  const { output_tokens, server_tool_use, ...start } = body.usage;
  const delta: any = { output_tokens };
  if (server_tool_use) delta.server_tool_use = server_tool_use;
  if (start.service_tier) delta.service_tier = start.service_tier;
  return (
    'event: message_start\n' +
    data({
      type: 'message_start',
      message: { model: body.model, usage: { ...start, output_tokens: 1 } },
    }) +
    'event: message_delta\n' +
    data({ type: 'message_delta', delta: {}, usage: delta }) +
    'event: message_stop\n' +
    data({ type: 'message_stop' })
  );
}

describe('shared usage vectors', () => {
  test.each(VECTORS.map((v) => [v.id, v]))(
    '%s (response body)',
    (_id, vector: any) => {
      const raw = usageDetails(vector.body);
      const event: any = withCost(
        {
          vendor: vector.vendor,
          model: vector.model,
          source: 'gateway',
          ...usageTokens(vector.body),
          ...usageDetailFields(raw),
        },
        vector.body.model
      );
      expect(usageOf(event, raw)).toEqual(vector.expected_usage);
      expectCost(event, vector);
    }
  );

  test.each(VECTORS.map((v) => [v.id, v]))(
    '%s (stream)',
    (_id, vector: any) => {
      const tracker = new SSEUsageTracker();
      tracker.push(sse(vector));
      const summary = tracker.end();
      const event: any = withCost(
        {
          vendor: vector.vendor,
          model: vector.model,
          source: 'gateway',
          tokens_in: summary.tokens_in,
          tokens_out: summary.tokens_out,
          ...usageDetailFields(summary.details),
        },
        summary.model
      );
      expect(usageOf(event, summary.details)).toEqual(vector.expected_usage);
      expectCost(event, vector);
    }
  );
});
