/**
 * Custom models per virtual key (#343, middlewares/psVirtualKeys/
 * customModels.ts) through the real gateway app, on a Bedrock pool
 * credential: a model that is not a string (an array the Bedrock provider
 * would coerce back to a victim's ARN) is refused in the body, in a
 * config's override_params, on /v1/messages and /v1/embeddings; bare
 * provisioned / imported ids, application inference profiles and a
 * disagreeing foundationModel are refused unless owned; base models pass.
 */
jest.mock('jose', () => ({}));

import {
  json,
  objectOwners,
  post,
  resetHarness,
  upstream,
  upstreamCalls,
  virtualKeyCollector,
} from './harness';
import app from '../../index';
import { defaultResolver } from '../../middlewares/psVirtualKeys/resolver';
import { poolState } from '../../middlewares/psVirtualKeys/pool';
import { defaultObjectStore } from '../../middlewares/psVirtualKeys/objectStore';

const KEY = 'ps-vk-custom-0123456789abcdefghijklmnopqrstuvwxyz0';
const VICTIM =
  'arn:aws:bedrock:us-east-1:123456789012:provisioned-model/victim12345a';
const BASE = 'anthropic.claude-3-haiku-20240307-v1:0';
const BEDROCK = /bedrock-runtime\.us-east-1\.amazonaws\.com\/model\/.+/;

const resolution = () => ({
  active: true,
  cache_ttl_seconds: 30,
  virtual_key: {
    id: 'vk-a',
    name: 'a',
    team_id: null,
    project_id: null,
    principal_id: null,
    user_id: null,
    allowed_models: null,
    strategy: 'round_robin',
    expires_at: null,
    object_scope: 'key',
  },
  credentials: [
    {
      id: '01900000-0000-7000-8000-0000000000d1',
      provider: 'bedrock',
      label: 'bedrock',
      key_fingerprint: '0123456789abcdef',
      api_key: 'bedrock-api-key-0001',
    },
  ],
  unavailable_credentials: [],
});

const HEADERS = {
  authorization: `Bearer ${KEY}`,
  'x-portkey-provider': 'bedrock',
  'x-portkey-aws-region': 'us-east-1',
  'x-portkey-aws-auth-type': 'apiKey',
};

const converseOk = () =>
  json({
    output: { message: { role: 'assistant', content: [{ text: 'hi' }] } },
    stopReason: 'end_turn',
    usage: { inputTokens: 3, outputTokens: 1, totalTokens: 4 },
  });

const chat = (model: unknown, extra: Record<string, unknown> = {}) =>
  post(
    app,
    '/v1/chat/completions',
    { model, messages: [{ role: 'user', content: 'hello' }], ...extra },
    HEADERS
  );

const code = async (res: Response) => ((await res.json()) as any).error?.code;

beforeEach(() => {
  resetHarness();
  defaultResolver.clear();
  defaultObjectStore.clear();
  poolState.reset();
  process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
  process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
  virtualKeyCollector(() => json(resolution()));
  upstream(BEDROCK, converseOk);
});

afterAll(() => {
  delete process.env.PS_VIRTUAL_KEYS_ENABLED;
  delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
});

describe('a model that is not a string (H1)', () => {
  test('in the chat body, with a foundationModel to keep the provider going', async () => {
    const res = await chat([VICTIM], { foundationModel: BASE });
    expect(res.status).toBe(400);
    expect(await code(res)).toBe('virtual_key_object_refs_unverified');
    expect(upstreamCalls).toHaveLength(0);
  });

  test("in a config's override_params", async () => {
    const res = await post(
      app,
      '/v1/chat/completions',
      { model: BASE, messages: [{ role: 'user', content: 'hello' }] },
      {
        authorization: `Bearer ${KEY}`,
        'x-portkey-aws-auth-type': 'apiKey',
        'x-portkey-config': JSON.stringify({
          provider: 'bedrock',
          aws_region: 'us-east-1',
          override_params: { model: [VICTIM] },
        }),
      }
    );
    // The virtual-key config check takes a string model only; tryPost
    // refuses one too (targetRefsDenied, customModels.test.ts).
    expect(res.status).toBe(400);
    expect(await code(res)).toBe('virtual_key_config_not_allowed');
    expect(upstreamCalls).toHaveLength(0);
  });

  test('on /v1/messages and /v1/embeddings', async () => {
    const messages = await post(
      app,
      '/v1/messages',
      {
        model: [VICTIM],
        foundationModel: BASE,
        max_tokens: 5,
        messages: [{ role: 'user', content: 'hello' }],
      },
      HEADERS
    );
    expect(messages.status).toBe(400);
    const embeddings = await post(
      app,
      '/v1/embeddings',
      {
        model: [VICTIM],
        foundationModel: 'amazon.titan-embed-text-v2:0',
        input: 'hello',
      },
      HEADERS
    );
    expect(embeddings.status).toBe(400);
    expect(upstreamCalls).toHaveLength(0);
  });
});

describe('Bedrock models a key must own (M1, L1)', () => {
  test('a base model passes', async () => {
    const res = await chat(BASE);
    expect(res.status).toBe(200);
    expect(upstreamCalls).toHaveLength(1);
  });

  test('a bare provisioned id answers 404 until owned', async () => {
    const res = await chat('victim12345a');
    expect(res.status).toBe(404);
    expect(await code(res)).toBe('virtual_key_object_not_found');
    expect(upstreamCalls).toHaveLength(0);
    objectOwners.set('victim12345a', 'vk-a');
    defaultObjectStore.clear(); // the unknown id was cached
    expect((await chat('victim12345a', { foundationModel: BASE })).status).toBe(
      200
    );
    expect(upstreamCalls).toHaveLength(1);
  });

  test("another key's provisioned ARN, and an application inference profile, answer 404", async () => {
    objectOwners.set(VICTIM, 'vk-b');
    for (const model of [
      VICTIM,
      encodeURIComponent(VICTIM),
      'arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc123',
    ]) {
      const res = await chat(model, { foundationModel: BASE });
      expect(res.status).toBe(404);
    }
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a bare id through the pass-through proxy path answers 404', async () => {
    const res = await post(
      app,
      '/v1/proxy/model/victim12345a/invoke',
      { prompt: 'hello' },
      HEADERS
    );
    expect(res.status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
  });

  test("a config's foundation_model must agree with the model", async () => {
    const viaConfig = (model: string, foundation_model: string) =>
      post(
        app,
        '/v1/chat/completions',
        { model, messages: [{ role: 'user', content: 'hello' }] },
        {
          authorization: `Bearer ${KEY}`,
          'x-portkey-aws-auth-type': 'apiKey',
          'x-portkey-config': JSON.stringify({
            provider: 'bedrock',
            aws_region: 'us-east-1',
            foundation_model,
          }),
        }
      );
    const TITAN = 'amazon.titan-text-express-v1';
    const res = await viaConfig(TITAN, 'amazon.nova-pro-v1');
    expect(res.status).toBe(400);
    expect(await code(res)).toBe('virtual_key_object_refs_unverified');
    expect(upstreamCalls).toHaveLength(0);
    // The same model (with or without a region prefix) passes.
    expect((await viaConfig(`us.${TITAN}`, TITAN)).status).toBe(200);
    expect(upstreamCalls).toHaveLength(1);
  });

  test('a foundationModel that disagrees with the model is refused', async () => {
    const res = await chat('amazon.nova-pro-v1:0', { foundationModel: BASE });
    expect(res.status).toBe(400);
    expect(await code(res)).toBe('virtual_key_object_refs_unverified');
    expect(upstreamCalls).toHaveLength(0);
  });
});
