/**
 * psPseudonymise (#350): the per-policy switch. A team's or project's
 * central `pseudonymisation` section adds to the tenant's (or the local
 * settings): it can turn pseudonymisation on or widen it for calls that
 * name the team or project, never turn it off or narrow it.
 */
import { readFileSync } from 'fs';
import { join } from 'path';
import { Hono } from 'hono';
import {
  combinePseudonymisation,
  parsePseudonymisationSection,
  PseudonymisationSettings,
} from './config';
import { CLOSE, OPEN } from './core';
import { psPseudonymise } from './index';
import {
  centralPseudonymisationFor,
  parsePolicyBundle,
  PolicyBundleError,
  setCentralPolicy,
} from '../policyPull/state';

const EMAIL = 'kari@example.no';
const PHONE = '555-123-4567';
const E1 = `${OPEN}EMAIL_1${CLOSE}`;
const P1 = `${OPEN}PHONE_1${CLOSE}`;

const section = (extra: Record<string, unknown> = {}) => ({
  version: 1,
  enabled: true,
  ...extra,
});

function bundle(
  tenant: Record<string, unknown> | undefined,
  team?: Record<string, unknown>,
  project?: Record<string, unknown>
) {
  const sections = (s?: Record<string, unknown>) =>
    s ? { pseudonymisation: s } : {};
  const required = (s?: Record<string, unknown>, scoped = false) =>
    s?.enabled
      ? {
          required: scoped
            ? ['pseudonymisation', 'pseudonymisation_scoped']
            : ['pseudonymisation'],
        }
      : {};
  return {
    schema: 'ps-policy-bundle.v1',
    tenant: {
      version: 'default@1',
      sections: sections(tenant),
      ...required(tenant),
    },
    teams: team
      ? {
          't-1': {
            name: 'eng',
            version: 'default@1+eng@1',
            sections: sections(team),
            ...required(team, true),
          },
        }
      : {},
    projects: project
      ? {
          'p-1': {
            name: 'app',
            team_id: 't-1',
            version: 'default@1+eng@1+app@1',
            sections: sections(project),
            ...required(project, true),
          },
        }
      : {},
  };
}

afterEach(() => setCentralPolicy(undefined));

const appWith = (env: Record<string, string> = {}) => {
  const seen: { raw?: string } = {};
  const app = new Hono();
  app.use('*', psPseudonymise(undefined, env));
  app.use('*', async (c, next) => {
    seen.raw = await c.req.text();
    await next();
  });
  app.post('*', (c) =>
    c.json({ choices: [{ message: { content: `ok ${E1} ${P1}` } }] })
  );
  return { app, seen };
};

const body = {
  model: 'm',
  messages: [{ role: 'user', content: `Mail ${EMAIL}, call ${PHONE}` }],
};
const call = (app: Hono, headers: Record<string, string> = {}) =>
  app.request('/v1/chat/completions', {
    method: 'POST',
    headers: { 'content-type': 'application/json', ...headers },
    body: JSON.stringify(body),
  });

describe('combinePseudonymisation', () => {
  const on = (
    categories?: string[],
    onUnsupported: 'refuse' | 'passthrough' = 'refuse'
  ): PseudonymisationSettings => ({ enabled: true, categories, onUnsupported });
  const off: PseudonymisationSettings = {
    enabled: false,
    categories: ['email'],
    onUnsupported: 'passthrough',
  };

  test('on when any level is on; off levels add nothing', () => {
    expect(combinePseudonymisation([])).toBeUndefined();
    expect(combinePseudonymisation([undefined, undefined])).toBeUndefined();
    // Nothing on: the first level decides (the opt-in header reads it).
    expect(combinePseudonymisation([off, undefined])).toBe(off);
    expect(combinePseudonymisation([off, on(['phone'])])).toEqual(
      on(['phone'])
    );
    expect(combinePseudonymisation([on(['email']), off])).toEqual(
      on(['email'])
    );
  });

  test('categories add up; all wins; refuse unless all say passthrough', () => {
    expect(
      combinePseudonymisation([
        on(['email'], 'passthrough'),
        on(['phone', 'email']),
      ])
    ).toEqual(on(['email', 'phone'], 'refuse'));
    expect(
      combinePseudonymisation([on(['email']), on(undefined, 'passthrough')])
    ).toEqual(on(undefined, 'refuse'));
    expect(
      combinePseudonymisation([
        on(['email'], 'passthrough'),
        on(['ssn'], 'passthrough'),
      ])
    ).toEqual(on(['email', 'ssn'], 'passthrough'));
  });
});

// The collector runs the same vectors (policy_doc.compile_effective).
const MERGE = JSON.parse(
  readFileSync(
    join(__dirname, '../../../../schemas/pseudonymisation/merge.v1.json'),
    'utf8'
  )
).vectors as { name: string; levels: any[]; effective: any }[];

test.each(MERGE.map((v) => [v.name, v] as const))(
  'shared merge vector: %s',
  (_name, v) => {
    const parse = (s: any) =>
      s === null ? undefined : parsePseudonymisationSection(s);
    const got = combinePseudonymisation(v.levels.map(parse));
    const want = parse(v.effective);
    expect(got && { ...got, categories: got.categories }).toEqual(want);
  }
);

describe('team and project sections in the bundle', () => {
  test('are applied by id or name, and only add to the tenant', () => {
    setCentralPolicy(
      parsePolicyBundle(
        bundle(
          section({ categories: ['email'], on_unsupported: 'passthrough' }),
          section({ categories: ['phone'] }),
          section({ categories: ['ssn'], on_unsupported: 'passthrough' })
        )
      )
    );
    const tenant: PseudonymisationSettings = {
      enabled: true,
      categories: ['email'],
      onUnsupported: 'passthrough',
    };
    expect(centralPseudonymisationFor(tenant)).toBe(tenant);
    expect(centralPseudonymisationFor(tenant, 'nope', 'nope')).toEqual(tenant);
    for (const team of ['t-1', 'eng'])
      expect(centralPseudonymisationFor(tenant, team)).toEqual({
        enabled: true,
        categories: ['email', 'phone'],
        onUnsupported: 'refuse',
      });
    expect(centralPseudonymisationFor(tenant, undefined, 'app')).toEqual({
      enabled: true,
      categories: ['email', 'ssn'],
      onUnsupported: 'passthrough',
    });
    expect(centralPseudonymisationFor(tenant, 'eng', 'p-1')).toEqual({
      enabled: true,
      categories: ['email', 'phone', 'ssn'],
      onUnsupported: 'refuse',
    });
  });

  test('pseudonymisation_scoped is a required name this gateway accepts', () => {
    expect(() => parsePolicyBundle(bundle(undefined, section()))).not.toThrow();
    const b: any = bundle(undefined, section());
    b.teams['t-1'].required.push('pseudonymisation_later');
    expect(() => parsePolicyBundle(b)).toThrow(PolicyBundleError);
  });

  test('a malformed team section refuses the bundle', () => {
    expect(() =>
      parsePolicyBundle(bundle(undefined, section({ categories: ['name'] })))
    ).toThrow(PolicyBundleError);
  });
});

describe('psPseudonymise with team and project sections', () => {
  test('a team section turns it on for calls naming the team only', async () => {
    setCentralPolicy(
      parsePolicyBundle(bundle(undefined, section({ categories: ['email'] })))
    );
    const { app, seen } = appWith();
    // Not naming the team: untouched (byte-identical body).
    await call(app);
    expect(seen.raw).toBe(JSON.stringify(body));
    for (const team of ['t-1', 'eng']) {
      const res = await call(app, { 'x-ps-team': team });
      expect(seen.raw).not.toContain(EMAIL);
      expect(seen.raw).toContain(E1);
      expect(seen.raw).toContain(PHONE); // not the team's category
      expect(((await res.json()) as any).choices[0].message.content).toBe(
        `ok ${EMAIL} ${P1}`
      );
    }
  });

  test("a project section widens the tenant's categories", async () => {
    setCentralPolicy(
      parsePolicyBundle(
        bundle(section({ categories: ['email'] }), undefined, {
          version: 1,
          enabled: true,
          categories: ['phone'],
        })
      )
    );
    const { app, seen } = appWith();
    await call(app);
    expect(seen.raw).toContain(PHONE);
    expect(seen.raw).not.toContain(EMAIL);
    await call(app, { 'x-ps-project': 'app' });
    expect(seen.raw).not.toContain(PHONE);
    expect(seen.raw).not.toContain(EMAIL);
  });

  test('add to the local settings when the tenant has no section', async () => {
    setCentralPolicy(
      parsePolicyBundle(bundle(undefined, section({ categories: ['phone'] })))
    );
    const { app, seen } = appWith({
      PS_PSEUDONYMISE: 'true',
      PS_PSEUDONYMISE_CATEGORIES: 'email',
    });
    await call(app);
    expect(seen.raw).toContain(PHONE);
    expect(seen.raw).not.toContain(EMAIL);
    await call(app, { 'x-ps-team': 'eng' });
    expect(seen.raw).not.toContain(PHONE);
    expect(seen.raw).not.toContain(EMAIL);
  });

  test("a team's passthrough never relaxes the tenant's refuse", async () => {
    setCentralPolicy(
      parsePolicyBundle(
        bundle(section(), section({ on_unsupported: 'passthrough' }))
      )
    );
    const { app } = appWith();
    const res = await app.request('/v1/images/generations', {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-ps-team': 'eng' },
      body: JSON.stringify({ prompt: `draw ${EMAIL}` }),
    });
    expect(res.status).toBe(400);
  });
});

describe('the opt-in header with team sections', () => {
  test('naming a team never narrows the caller opt-in', async () => {
    // Tenant off with categories (the opt-in uses them), team on for phone.
    setCentralPolicy(
      parsePolicyBundle(
        bundle(
          { version: 1, enabled: false, categories: ['email'] },
          section({ categories: ['phone'] })
        )
      )
    );
    const { app, seen } = appWith();
    // Opted in, no team: the tenant's categories.
    await call(app, { 'x-ps-pseudonymise': 'true' });
    expect(seen.raw).not.toContain(EMAIL);
    expect(seen.raw).toContain(PHONE);
    // Team only: the team's.
    await call(app, { 'x-ps-team': 'eng' });
    expect(seen.raw).toContain(EMAIL);
    expect(seen.raw).not.toContain(PHONE);
    // Both: the union, never the team's alone.
    await call(app, { 'x-ps-team': 'eng', 'x-ps-pseudonymise': 'true' });
    expect(seen.raw).not.toContain(EMAIL);
    expect(seen.raw).not.toContain(PHONE);
  });

  test("a team's passthrough does not relax the opt-in's refuse", async () => {
    setCentralPolicy(
      parsePolicyBundle(
        bundle(undefined, section({ on_unsupported: 'passthrough' }))
      )
    );
    const { app } = appWith();
    const res = await app.request('/v1/images/generations', {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'x-ps-team': 'eng',
        'x-ps-pseudonymise': 'true',
      },
      body: JSON.stringify({ prompt: `draw ${EMAIL}` }),
    });
    expect(res.status).toBe(400);
  });
});

describe('cache scope', () => {
  test('pseudonymised calls get their own scope, by categories', async () => {
    const { PSEUDONYMISATION_CACHE_SCOPE_KEY } = await import('./contextKeys');
    const scopes: unknown[] = [];
    const app = new Hono();
    app.use('*', psPseudonymise(undefined, {}));
    app.post('*', (c) => {
      scopes.push(c.get(PSEUDONYMISATION_CACHE_SCOPE_KEY as any));
      return c.json({ choices: [] });
    });
    setCentralPolicy(
      parsePolicyBundle(
        bundle(section({ categories: ['phone', 'email'] }), section())
      )
    );
    await call(app);
    await call(app, { 'x-ps-team': 'eng' });
    setCentralPolicy(undefined);
    await call(app);
    expect(scopes).toEqual(['email,phone', '*', undefined]);
  });
});
