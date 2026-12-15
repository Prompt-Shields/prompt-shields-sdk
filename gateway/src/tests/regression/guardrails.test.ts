/**
 * Central-policy guardrails (#349) through the whole gateway app, offline:
 * a team policy redacts e-mail on its calls whatever guardrails the
 * caller sends, card numbers are redacted in streamed and JSON output,
 * deny refuses with 446, findings are security events carrying the
 * policy version, and without guardrails calls are untouched.
 */
jest.mock('jose', () => ({}));

import { readFileSync } from 'fs';
import { join } from 'path';
import {
  json,
  post,
  resetHarness,
  sse,
  telemetryEvent,
  upstream,
  upstreamCalls,
  virtualKeyCollector,
} from './harness';
import { defaultResolver } from '../../middlewares/psVirtualKeys/resolver';
import { poolState } from '../../middlewares/psVirtualKeys/pool';
import app from '../../index';
import {
  _resetSecurityEventsForTests,
  flushSecurityEvents,
} from '../../middlewares/psSecurityEvents';
import {
  parsePolicyBundle,
  setCentralPolicy,
} from '../../middlewares/policyPull/state';

const CHAT_URL = /api\.openai\.com\/v1\/chat\/completions$/;
const openai = (extra: Record<string, any> = {}) => ({
  'x-portkey-config': JSON.stringify({
    provider: 'openai',
    api_key: 'sk-regression',
    ...extra,
  }),
});
const chatBody = (text: string, stream = false) => ({
  model: 'gpt-4o-mini',
  messages: [{ role: 'user', content: text }],
  ...(stream ? { stream: true } : {}),
});
const chatOk = (text: string) =>
  json({
    id: 'chatcmpl-g',
    object: 'chat.completion',
    model: 'gpt-4o-mini',
    choices: [
      {
        index: 0,
        message: { role: 'assistant', content: text },
        finish_reason: 'stop',
      },
    ],
    usage: { prompt_tokens: 3, completion_tokens: 1, total_tokens: 4 },
  });

const bundle = {
  schema: 'ps-policy-bundle.v1',
  tenant: {
    version: 'default@3',
    sections: {
      guardrails: {
        version: 1,
        rules: [
          {
            id: 'no-keys',
            check: 'secrets',
            stages: ['input'],
            action: 'deny',
          },
          {
            id: 'cards-out',
            check: 'pii',
            categories: ['credit_card'],
            stages: ['output'],
            action: 'redact',
          },
        ],
      },
    },
  },
  teams: {
    'team-1': {
      name: 'payments',
      version: 'default@3+payments@2',
      sections: {
        guardrails: {
          version: 1,
          rules: [
            {
              id: 'redact-email',
              check: 'pii',
              categories: ['email'],
              action: 'redact',
            },
          ],
        },
      },
    },
  },
  projects: {},
};
// A team whose rule pseudonymises e-mail instead of redacting it.
(bundle.teams as any)['team-2'] = {
  name: 'support',
  version: 'default@3+support@1',
  sections: {
    guardrails: {
      version: 1,
      rules: [
        ...bundle.tenant.sections.guardrails.rules,
        {
          id: 'pseudo-email',
          check: 'pii',
          categories: ['email'],
          action: 'pseudonymise',
        },
      ],
    },
  },
};

// A team that redacts PII except e-mail, and tries to allow API keys.
(bundle.teams as any)['team-3'] = {
  name: 'research',
  version: 'default@3+research@1',
  sections: {
    guardrails: {
      version: 1,
      rules: [
        { id: 'redact-pii', check: 'pii', action: 'redact' },
        {
          id: 'ok-email',
          check: 'pii',
          categories: ['email'],
          action: 'allow',
        },
        { id: 'ok-keys', check: 'secrets', action: 'allow' },
      ],
    },
  },
};

const VK = 'ps-vk-payments-0123456789abcdefghijklmnopqrstuvwxyz';
const vkResolution = (team: string | null) => ({
  active: true,
  cache_ttl_seconds: 30,
  virtual_key: {
    id: 'vk-1',
    name: 'payments',
    team_id: team,
    project_id: null,
    principal_id: null,
    user_id: null,
    allowed_models: null,
    strategy: 'round_robin',
    expires_at: null,
  },
  credentials: [
    {
      id: 'c1',
      provider: 'openai',
      label: 'c1',
      key_fingerprint: '0123456789abcdef',
      api_key: 'sk-proj-pool-0001',
    },
  ],
  unavailable_credentials: [],
});

const SCHEMA = JSON.parse(
  readFileSync(
    join(__dirname, '../../../../docs/security-events.schema.json'),
    'utf8'
  )
);
let written: string[] = [];
let writeSpy: jest.SpyInstance;

beforeEach(() => {
  resetHarness();
  _resetSecurityEventsForTests();
  written = [];
  writeSpy = jest
    .spyOn(process.stdout, 'write')
    .mockImplementation((chunk: any) => {
      written.push(String(chunk));
      return true;
    });
  process.env.PS_SECURITY_EVENTS_LOG = 'true';
  setCentralPolicy(parsePolicyBundle(bundle, '"etag"'));
});

afterEach(() => {
  writeSpy.mockRestore();
  delete process.env.PS_SECURITY_EVENTS_LOG;
  delete process.env.PS_VIRTUAL_KEYS_ENABLED;
  delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
  setCentralPolicy(undefined);
});

async function securityEvents(): Promise<any[]> {
  await new Promise((r) => setImmediate(r));
  flushSecurityEvents();
  return written
    .join('')
    .split('\n')
    .filter((l) => l.includes('"ps.security"'))
    .map((l) => JSON.parse(l))
    .map((e) => {
      const def = SCHEMA.$defs[String(e['event.name']).replace('.', '_')];
      for (const key of Object.keys(e))
        if (!def.properties[key])
          throw new Error(`${key} is not in the schema`);
      for (const key of def.required) expect(e).toHaveProperty([key]);
      return e;
    });
}

describe('central-policy guardrails', () => {
  it("redacts e-mail on the team's calls, whatever guardrails the caller sends", async () => {
    upstream(CHAT_URL, () => chatOk('done'));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('mail jane.doe@example.com now'),
      {
        ...openai({
          // A caller's own guardrail config cannot switch the policy off.
          input_guardrails: [],
          output_guardrails: [],
        }),
        'x-ps-team': 'payments',
      }
    );
    expect(res.status).toBe(200);
    expect(upstreamCalls).toHaveLength(1);
    expect(upstreamCalls[0].body.messages[0].content).toBe('mail [EMAIL] now');
    const events = (await securityEvents()).filter(
      (e) => e['ps.guardrail.hook_id'] === 'ps.policy'
    );
    const verdict = events.find((e) => e['event.name'] === 'guardrail.verdict');
    expect(verdict).toMatchObject({
      'ps.guardrail.rule_id': 'redact-email',
      'ps.guardrail.action': 'redact',
      'ps.guardrail.stage': 'input',
      'ps.guardrail.category': 'email',
      'ps.guardrail.count': 1,
      'ps.policy_version': 'default@3+payments@2',
      action: 'allowed',
    });
    expect(events.some((e) => e['event.name'] === 'pii.detected')).toBe(true);
    expect(JSON.stringify(events)).not.toContain('jane.doe');
    const event = await telemetryEvent();
    expect(event.detected_pii_types).toEqual(['email']);
  });

  it('keeps the tenant rules for calls naming another team or none', async () => {
    upstream(CHAT_URL, () => chatOk('done'));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('use key sk-' + 'a'.repeat(32) + ' for jane@example.com'),
      { ...openai(), 'x-ps-team': 'someone-else' }
    );
    expect(res.status).toBe(446);
    expect(((await res.json()) as any).error.code).toBe('ps_guardrail_denied');
    expect(upstreamCalls).toHaveLength(0);
    const [denied] = (await securityEvents()).filter(
      (e) => e['event.name'] === 'guardrail.verdict'
    );
    expect(denied).toMatchObject({
      'ps.guardrail.rule_id': 'no-keys',
      'ps.guardrail.deny': true,
      'ps.policy_version': 'default@3',
      action: 'blocked',
    });
    // Without the team, e-mail is not redacted (only the team asks for it).
    upstream(CHAT_URL, () => chatOk('done'));
    await post(
      app,
      '/v1/chat/completions',
      chatBody('jane@example.com'),
      openai()
    );
    expect(upstreamCalls[0].body.messages[0].content).toBe('jane@example.com');
  });

  it('redacts a card number in a JSON response', async () => {
    upstream(CHAT_URL, () => chatOk('card 4111 1111 1111 1111 ok'));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('hi'),
      openai()
    );
    expect(res.status).toBe(200);
    const body: any = await res.json();
    expect(body.choices[0].message.content).toBe('card [CREDIT_CARD] ok');
  });

  it('redacts a card number in a streamed response', async () => {
    const chunk = (content: string) =>
      `data: ${JSON.stringify({
        id: 'c',
        object: 'chat.completion.chunk',
        model: 'gpt-4o-mini',
        choices: [{ index: 0, delta: { content }, finish_reason: null }],
      })}\n\n`;
    upstream(CHAT_URL, () =>
      sse(
        ['Card: 4111 1111', ' 1111 1111', ' — keep it safe.']
          .map(chunk)
          .join('') + 'data: [DONE]\n\n'
      )
    );
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('hi', true),
      openai()
    );
    expect(res.status).toBe(200);
    const text = await res.text();
    const content = text
      .split('\n')
      .filter((l) => l.startsWith('data: {'))
      .map((l) => JSON.parse(l.slice(6)).choices?.[0]?.delta?.content ?? '')
      .join('');
    expect(content).toBe('Card: [CREDIT_CARD] — keep it safe.');
    expect(text).not.toContain('1111');
    const verdict = (await securityEvents()).find(
      (e) => e['ps.guardrail.rule_id'] === 'cards-out'
    );
    expect(verdict).toMatchObject({
      'ps.guardrail.stage': 'output',
      'ps.guardrail.count': 1,
    });
  });

  it.each([
    ['no Content-Type', undefined],
    ['an audio Content-Type', 'audio/wav'],
  ])(
    'denies input sent with %s (the handler parses it as JSON anyway)',
    async (_name, type) => {
      upstream(CHAT_URL, () => chatOk('done'));
      const headers: Record<string, string> = { ...openai() };
      if (type) headers['content-type'] = type;
      const res = await app.request('/v1/chat/completions', {
        method: 'POST',
        headers,
        // Bytes, so the Request does not add a text/plain Content-Type.
        body: new TextEncoder().encode(
          JSON.stringify(chatBody('key sk-' + 'a'.repeat(32)))
        ),
      });
      expect(res.status).toBe(446);
      expect(upstreamCalls).toHaveLength(0);
    }
  );

  it('redacts input in an Anthropic plain-text document', async () => {
    upstream(/api\.anthropic\.com\/v1\/messages$/, () =>
      json({
        id: 'msg_1',
        type: 'message',
        role: 'assistant',
        model: 'claude-sonnet-4-5',
        content: [{ type: 'text', text: 'ok' }],
        stop_reason: 'end_turn',
        usage: { input_tokens: 1, output_tokens: 1 },
      })
    );
    const res = await post(
      app,
      '/v1/messages',
      {
        model: 'claude-sonnet-4-5',
        max_tokens: 10,
        messages: [
          {
            role: 'user',
            content: [
              {
                type: 'document',
                source: {
                  type: 'text',
                  media_type: 'text/plain',
                  data: 'write to jane.doe@example.com',
                },
              },
            ],
          },
        ],
      },
      {
        'x-portkey-provider': 'anthropic',
        'x-portkey-api-key': 'sk-ant-regression',
        'x-ps-team': 'payments',
      }
    );
    expect(res.status).toBe(200);
    expect(JSON.stringify(upstreamCalls[0].body)).not.toContain('jane.doe');
    expect(upstreamCalls[0].body.messages[0].content[0].source.data).toBe(
      'write to [EMAIL]'
    );
  });

  it('redacts output read back later (GET of a stored Responses object)', async () => {
    upstream(/api\.openai\.com\/v1\/responses\/resp_1$/, () =>
      json({
        id: 'resp_1',
        object: 'response',
        status: 'completed',
        output: [
          {
            type: 'message',
            role: 'assistant',
            content: [
              { type: 'output_text', text: 'card 4111 1111 1111 1111 ok' },
            ],
          },
        ],
      })
    );
    const res = await app.request('/v1/responses/resp_1', {
      method: 'GET',
      headers: openai(),
    });
    expect(res.status).toBe(200);
    const body: any = await res.json();
    expect(body.output[0].content[0].text).toBe('card [CREDIT_CARD] ok');
  });

  it('redacts output in a list of stored chat completions', async () => {
    upstream(/api\.openai\.com\/v1\/chat\/completions\?limit=1$/, () =>
      json({
        object: 'list',
        data: [
          {
            id: 'chatcmpl-1',
            object: 'chat.completion',
            choices: [
              {
                index: 0,
                message: { role: 'assistant', content: '4111 1111 1111 1111' },
              },
            ],
          },
        ],
      })
    );
    const res = await app.request('/v1/chat/completions?limit=1', {
      method: 'GET',
      headers: openai(),
    });
    expect(res.status).toBe(200);
    expect(await res.text()).not.toContain('1111');
  });

  it('caches the redacted response, not the provider original', async () => {
    const cached = openai({ cache: { mode: 'simple' } });
    upstream(CHAT_URL, () => chatOk('card 4111 1111 1111 1111 ok'));
    const miss = await post(
      app,
      '/v1/chat/completions',
      chatBody('c1'),
      cached
    );
    expect(miss.headers.get('x-portkey-cache-status')).toBe('MISS');
    // Without the policy a hit returns what the cache holds, as stored.
    setCentralPolicy(undefined);
    const hit = await post(app, '/v1/chat/completions', chatBody('c1'), cached);
    expect(hit.headers.get('x-portkey-cache-status')).toBe('HIT');
    const body: any = await hit.json();
    expect(body.choices[0].message.content).toBe('card [CREDIT_CARD] ok');
  });

  it('leaves calls untouched without guardrails in the policy', async () => {
    setCentralPolicy(undefined);
    upstream(CHAT_URL, () => chatOk('card 4111 1111 1111 1111'));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('sk-' + 'a'.repeat(32) + ' jane@example.com'),
      { ...openai(), 'x-ps-team': 'payments' }
    );
    expect(res.status).toBe(200);
    expect(upstreamCalls[0].body.messages[0].content).toContain(
      'jane@example.com'
    );
    expect(((await res.json()) as any).choices[0].message.content).toBe(
      'card 4111 1111 1111 1111'
    );
    expect(
      (await securityEvents()).filter(
        (e) => e['ps.guardrail.hook_id'] === 'ps.policy'
      )
    ).toEqual([]);
  });
});

describe('the team from the credential', () => {
  beforeEach(() => {
    defaultResolver.clear();
    poolState.reset();
    process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
    process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
  });

  it.each([
    ['names no team', {}],
    ['names another team', { 'x-ps-team': 'someone-else' }],
  ])(
    "applies the virtual key's team rules when the caller %s",
    async (_name, extra) => {
      virtualKeyCollector(() => json(vkResolution('team-1')));
      upstream(CHAT_URL, () => chatOk('done'));
      const res = await post(
        app,
        '/v1/chat/completions',
        chatBody('mail jane.doe@example.com now'),
        {
          authorization: `Bearer ${VK}`,
          'x-portkey-provider': 'openai',
          ...extra,
        }
      );
      expect(res.status).toBe(200);
      expect(upstreamCalls[0].body.messages[0].content).toBe(
        'mail [EMAIL] now'
      );
      const verdict = (await securityEvents()).find(
        (e) => e['ps.guardrail.rule_id'] === 'redact-email'
      );
      expect(verdict['ps.policy_version']).toBe('default@3+payments@2');
    }
  );

  it("ignores a caller's team header when the key binds none", async () => {
    virtualKeyCollector(() => json(vkResolution(null)));
    upstream(CHAT_URL, () => chatOk('done'));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('mail jane.doe@example.com now'),
      {
        authorization: `Bearer ${VK}`,
        'x-portkey-provider': 'openai',
        'x-ps-team': 'payments',
      }
    );
    expect(res.status).toBe(200);
    // Only the tenant rules: the key, not the header, decides the team.
    expect(upstreamCalls[0].body.messages[0].content).toBe(
      'mail jane.doe@example.com now'
    );
  });
});

describe('the allow action', () => {
  it("lets a finding through its own level's rules only", async () => {
    upstream(CHAT_URL, () => chatOk('done'));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('mail jane@example.com or call +46 70 123 45 67'),
      { ...openai(), 'x-ps-team': 'research' }
    );
    expect(res.status).toBe(200);
    // E-mail is allowed by the team's exception; the phone number is
    // redacted by the team's rule.
    expect(upstreamCalls[0].body.messages[0].content).toBe(
      'mail jane@example.com or call [PHONE]'
    );
    const verdicts = (await securityEvents()).filter(
      (e) => e['event.name'] === 'guardrail.verdict'
    );
    expect(verdicts.map((e) => e['ps.guardrail.category'])).toEqual(['phone']);
    const event = await telemetryEvent();
    expect(event.detected_pii_types).toEqual(['phone']);
  });

  it("cannot lift the tenant's rules", async () => {
    upstream(CHAT_URL, () => chatOk('done'));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('use key sk-' + 'a'.repeat(32)),
      { ...openai(), 'x-ps-team': 'research' }
    );
    expect(res.status).toBe(446);
    expect(upstreamCalls).toHaveLength(0);
  });
});

describe('output PII types in telemetry', () => {
  it('reports the categories found in a JSON response', async () => {
    upstream(CHAT_URL, () => chatOk('card 4111 1111 1111 1111 ok'));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('mail jane.doe@example.com'),
      { ...openai(), 'x-ps-team': 'payments' }
    );
    expect(res.status).toBe(200);
    await res.text();
    const event = await telemetryEvent();
    expect(event.detected_pii_types).toEqual(['email']);
    expect(event.detected_output_pii_types).toEqual(['credit_card']);
    expect(JSON.stringify(event)).not.toMatch(/4111[ -]?1111/);
  });

  it('reports the categories found in a streamed response', async () => {
    const chunk = (content: string) =>
      `data: ${JSON.stringify({
        id: 'c',
        object: 'chat.completion.chunk',
        model: 'gpt-4o-mini',
        choices: [{ index: 0, delta: { content }, finish_reason: null }],
      })}\n\n`;
    upstream(CHAT_URL, () =>
      sse(
        ['Card: 4111 1111', ' 1111 1111', ' ok.'].map(chunk).join('') +
          'data: [DONE]\n\n'
      )
    );
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('hi', true),
      openai()
    );
    expect(await res.text()).not.toContain('1111');
    const event = await telemetryEvent();
    expect(event.detected_output_pii_types).toEqual(['credit_card']);
    expect(event.detected_pii_types).toBeUndefined();
  });

  it('sends no field when the output is clean', async () => {
    upstream(CHAT_URL, () => chatOk('nothing here'));
    await (
      await post(app, '/v1/chat/completions', chatBody('hi'), openai())
    ).text();
    const event = await telemetryEvent();
    expect(event).not.toHaveProperty('detected_output_pii_types');
  });
});

describe('the pseudonymise action', () => {
  it('sends a placeholder upstream and gives the caller the value back', async () => {
    upstream(CHAT_URL, (call: any) =>
      chatOk(`Reply sent to ${call.body.messages[0].content.split(' ')[1]}`)
    );
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('mail jane.doe@example.com now'),
      { ...openai(), 'x-ps-team': 'support' }
    );
    expect(res.status).toBe(200);
    const sent = upstreamCalls[0].body.messages[0].content;
    expect(sent).not.toContain('jane.doe');
    expect(sent).toMatch(/^mail \u27e6EMAIL_1\u27e7 now$/);
    const body: any = await res.json();
    expect(body.choices[0].message.content).toBe(
      'Reply sent to jane.doe@example.com'
    );
    const events = await securityEvents();
    expect(
      events.find((e) => e['ps.guardrail.rule_id'] === 'pseudo-email')
    ).toMatchObject({
      'ps.guardrail.action': 'pseudonymise',
      'ps.guardrail.category': 'email',
      'ps.guardrail.stage': 'input',
    });
    expect(events.some((e) => e['event.name'] === 'pii.pseudonymised')).toBe(
      true
    );
    expect(JSON.stringify(events)).not.toContain('jane.doe');
    const event = await telemetryEvent();
    expect(event.pseudonymised_entities).toBe(1);
  });

  it('redacts instead where the request cannot be pseudonymised', async () => {
    upstream(CHAT_URL, () => chatOk('done'));
    // Prompt fields set by override_params would reach the provider
    // unreplaced, so the pseudonymiser would refuse this call.
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('mail jane.doe@example.com now'),
      {
        ...openai({ override_params: { instructions: 'be brief' } }),
        'x-ps-team': 'support',
      }
    );
    expect(res.status).toBe(200);
    expect(upstreamCalls[0].body.messages[0].content).toBe('mail [EMAIL] now');
    const verdict = (await securityEvents()).find(
      (e) => e['ps.guardrail.rule_id'] === 'pseudo-email'
    );
    expect(verdict['ps.guardrail.action']).toBe('redact');
  });

  it.each([
    ['a file part', { type: 'file', file: { file_id: 'file-abc' } }],
    ['provider-side tools', null],
  ])(
    'redacts instead where the call carries %s (unseen by the pseudonymiser)',
    async (_what, part) => {
      upstream(CHAT_URL, () => chatOk('done'));
      const body: any = chatBody('mail jane.doe@example.com now');
      if (part) body.messages.push({ role: 'user', content: [part as any] });
      else body.web_search_options = {};
      const res = await post(app, '/v1/chat/completions', body, {
        ...openai(),
        'x-ps-team': 'support',
      });
      expect(res.status).toBe(200);
      expect(upstreamCalls[0].body.messages[0].content).toBe(
        'mail [EMAIL] now'
      );
      const verdict = (await securityEvents()).find(
        (e) => e['ps.guardrail.rule_id'] === 'pseudo-email'
      );
      expect(verdict['ps.guardrail.action']).toBe('redact');
    }
  );

  it('redacts instead where override_Params (camelCased by the handler) sets a prompt field', async () => {
    upstream(CHAT_URL, () => chatOk('done'));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatBody('mail jane.doe@example.com now'),
      {
        ...openai({ override_Params: { instructions: 'be brief' } }),
        'x-ps-team': 'support',
      }
    );
    expect(res.status).toBe(200);
    expect(upstreamCalls[0].body.messages[0].content).toBe('mail [EMAIL] now');
  });

  it('leaves a call without the value alone', async () => {
    upstream(CHAT_URL, () => chatOk('done'));
    const res = await post(app, '/v1/chat/completions', chatBody('hello'), {
      ...openai(),
      'x-ps-team': 'support',
    });
    expect(res.status).toBe(200);
    expect(res.headers.get('x-ps-pseudonymised')).toBeNull();
    expect(upstreamCalls[0].body.messages[0].content).toBe('hello');
  });
});
