import { CONFIG_CREDENTIAL_PLACEHOLDER, virtualKeyConfig } from './config';

describe('virtualKeyConfig (#343)', () => {
  test('collects the providers and puts placeholders on provider leaves', () => {
    const r = virtualKeyConfig(
      JSON.stringify({
        strategy: { mode: 'fallback', on_status_codes: [429] },
        retry: { attempts: 2 },
        cache: { mode: 'simple' },
        request_timeout: 30000,
        targets: [
          {
            provider: 'OpenAI',
            weight: 1,
            override_params: { model: 'gpt-4o-mini' },
            forward_headers: ['x-request-id'],
          },
          {
            strategy: { mode: 'loadbalance' },
            targets: [
              {
                provider: 'azure-openai',
                resource_name: 'my-resource',
                deployment_id: 'gpt-4o',
                api_version: '2024-10-21',
              },
              { provider: 'anthropic', strict_open_ai_compliance: false },
            ],
          },
        ],
      })
    );
    expect(r.ok).toBe(true);
    if (!r.ok) return;
    expect(r.providers).toEqual(['openai', 'azure-openai', 'anthropic']);
    const t = r.config.targets as any[];
    expect(r.config.api_key).toBeUndefined();
    expect(t[0].api_key).toBe(CONFIG_CREDENTIAL_PLACEHOLDER);
    expect(t[1].api_key).toBeUndefined();
    expect(t[1].targets[0].api_key).toBe(CONFIG_CREDENTIAL_PLACEHOLDER);
    expect(t[1].targets[1].api_key).toBe(CONFIG_CREDENTIAL_PLACEHOLDER);
  });

  test('a config without a provider names none and gets no placeholder', () => {
    const r = virtualKeyConfig(JSON.stringify({ cache: { mode: 'simple' } }));
    expect(r).toEqual({
      ok: true,
      config: { cache: { mode: 'simple' } },
      providers: [],
    });
  });

  test.each([
    [{ provider: 'openai', customHost: 'x' }, 'custom host'],
    [{ provider: 'openai', huggingfaceBaseUrl: 'x' }, 'custom host'],
    [{ provider: 'openai', azure_endpoint_name: 'x' }, 'custom host'],
    [{ provider: 'openai', apiKey: 'sk' }, 'credentials'],
    [{ provider: 'openai', anthropic_api_key: 'sk' }, 'credentials'],
    [{ provider: 'openai', input_guardrails: ['g'] }, 'hooks'],
    [{ provider: 'openai', default_output_guardrails: [] }, 'hooks'],
    [{ provider: 'open/ai' }, 'provider name'],
    [{ provider: 'openai', forward_headers: ['a b'] }, 'header names'],
    [{ provider: 'openai', aws_region: 'us-east-1#' }, 'plain names'],
    [{ provider: 'openai', extra: { a: 1 } }, 'plain names'],
    [{ targets: { provider: 'openai' } }, 'must be an array'],
    [{ targets: ['openai'] }, 'must be an object'],
  ])('refuses %j', (config, reason) => {
    const r = virtualKeyConfig(JSON.stringify(config));
    expect(r.ok).toBe(false);
    if (!r.ok) expect(r.reason).toContain(reason);
  });

  test('refuses configs nested too deeply', () => {
    let node: any = { provider: 'openai' };
    for (let i = 0; i < 12; i++)
      node = { strategy: { mode: 'single' }, targets: [node] };
    const r = virtualKeyConfig(JSON.stringify(node));
    expect(r.ok).toBe(false);
  });
});
