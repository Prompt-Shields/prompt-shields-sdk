import fs from 'fs';
import http from 'http';
import os from 'os';
import path from 'path';
import { spawnSync } from 'child_process';
import { AddressInfo } from 'net';
import {
  DNS_CACHE_TTL_MS,
  DNS_TIMEOUT_MS,
  EgressRefusedError,
  isEgressRefused,
  isRefusedAddress,
  checkedLookup,
  resolveChecked,
  resolveCached,
  resetEgressDispatchersForTests,
  setEgressResolverForTests,
  withEgressGuard,
} from './egressGuard';

// Link-local, cloud metadata, never-unicast, and IPv6 forms embedding them.
const METADATA = [
  '169.254.169.254',
  '169.254.0.1',
  '169.254.170.2', // ECS task metadata
  '100.100.100.200', // Alibaba Cloud metadata
  '192.0.0.192', // Oracle Cloud metadata alias
  '::ffff:c000:c0', // ::ffff:192.0.0.192
  '0.0.0.0',
  '0.1.2.3',
  '255.255.255.255',
  '224.0.0.1',
  '240.0.0.1',
  'fe80::1',
  'fd00:ec2::254',
  '::',
  'ff02::1',
  '::ffff:169.254.169.254',
  '::ffff:a9fe:a9fe',
  '::a9fe:a9fe', // IPv4-compatible
  '::ffff:0:a9fe:a9fe', // SIIT
  '64:ff9b::a9fe:a9fe', // NAT64
  '64:ff9b:1::a9fe:a9fe', // local-use NAT64
  '64:ff9b:1:ffff::7f00:1',
  '2002:a9fe:a9fe::1', // 6to4
  '2001:0:4136:e378:8000:63bf:5601:5601', // Teredo, client 169.254.169.254
  'not-an-ip',
];
const LOOPBACK = [
  '127.0.0.1',
  '127.1.2.3',
  '::1',
  '::ffff:127.0.0.1',
  '64:ff9b::7f00:1',
];
const ALLOWED = [
  '8.8.8.8',
  '10.0.0.7',
  '172.16.0.1',
  '192.168.1.10',
  '100.64.0.1',
  'fd12:3456::1',
  '2606:4700::1111',
  '::ffff:10.0.0.7',
  '64:ff9b::808:808',
];

// Private and shared ranges, and IPv6 forms embedding them: refused only
// under `public` (caller-chosen token URLs without an allowlist, #377).
const PRIVATE = [
  '10.0.0.5', // what 10-0-0-5.nip.io resolves to
  '10.255.255.255',
  '172.16.0.1',
  '172.31.255.254',
  '192.168.1.10',
  '100.64.0.1', // shared address space (CGNAT)
  '100.127.255.254',
  '198.18.0.1', // benchmarking
  '198.19.255.254',
  '192.0.0.1', // IETF protocol assignments 192.0.0.0/24
  '192.0.0.255',
  '::ffff:ac10:1', // ::ffff:172.16.0.1
  '64:ff9b::ac1f:fffe', // NAT64 172.31.255.254
  '::ffff:6440:1', // ::ffff:100.64.0.1
  '64:ff9b::6440:1', // NAT64 100.64.0.1
  '2002:6440:1::1', // 6to4 100.64.0.1
  '::ffff:c612:1', // ::ffff:198.18.0.1
  '64:ff9b::c612:1', // NAT64 198.18.0.1
  '2002:c613:fffe::1', // 6to4 198.19.255.254
  '::ffff:c000:1', // ::ffff:192.0.0.1
  'fd12:3456::1', // unique local
  'fc00::1',
  'fec0::1', // site-local (deprecated)
  '::ffff:10.0.0.7',
  '::ffff:c0a8:10a', // ::ffff:192.168.1.10
  '::a00:5', // IPv4-compatible 10.0.0.5
  '::ffff:0:a00:5', // SIIT
  '64:ff9b::a00:5', // NAT64
  '2002:a00:5::1', // 6to4
  '2001:0:4136:e378:8000:63bf:f5ff:fffa', // Teredo, client 10.0.0.5
];
const PUBLIC = [
  '8.8.8.8',
  '1.1.1.1',
  '172.15.255.255', // just outside 172.16.0.0/12
  '172.32.0.1',
  '100.63.255.255', // just outside 100.64.0.0/10
  '100.128.0.1',
  '198.17.255.255',
  '198.20.0.1',
  '192.0.1.1', // just outside 192.0.0.0/24
  '191.255.255.255',
  '11.0.0.1',
  '2606:4700::1111',
  '64:ff9b::808:808',
  '2002:808:808::1',
];

describe('isRefusedAddress', () => {
  test.each(METADATA)('refuses %s under every policy', (ip) => {
    expect(isRefusedAddress(ip, 'metadata')).toBe(true);
    expect(isRefusedAddress(ip, 'local')).toBe(true);
    expect(isRefusedAddress(ip, 'public')).toBe(true);
  });
  test.each(LOOPBACK)('refuses loopback %s under local and public', (ip) => {
    expect(isRefusedAddress(ip, 'metadata')).toBe(false);
    expect(isRefusedAddress(ip, 'local')).toBe(true);
    expect(isRefusedAddress(ip, 'public')).toBe(true);
  });
  test.each(ALLOWED)('admits public and private %s', (ip) => {
    expect(isRefusedAddress(ip, 'metadata')).toBe(false);
    expect(isRefusedAddress(ip, 'local')).toBe(false);
  });
  test.each(PRIVATE)('refuses private %s only under public', (ip) => {
    expect(isRefusedAddress(ip, 'metadata')).toBe(false);
    expect(isRefusedAddress(ip, 'local')).toBe(false);
    expect(isRefusedAddress(ip, 'public')).toBe(true);
  });
  test.each(PUBLIC)('admits public %s under every policy', (ip) => {
    expect(isRefusedAddress(ip, 'metadata')).toBe(false);
    expect(isRefusedAddress(ip, 'local')).toBe(false);
    expect(isRefusedAddress(ip, 'public')).toBe(false);
  });
});

describe('resolveCached', () => {
  afterEach(() => {
    setEgressResolverForTests(null);
    jest.useRealTimers();
  });

  test('caches a lookup for the TTL', async () => {
    const calls: string[] = [];
    setEgressResolverForTests(async (host) => {
      calls.push(host);
      return [{ address: '8.8.8.8', family: 4 }];
    });
    const now = jest.spyOn(Date, 'now').mockReturnValue(1_000_000);
    await resolveCached('a.example.com');
    await resolveCached('A.example.com');
    expect(calls).toEqual(['a.example.com']);
    now.mockReturnValue(1_000_000 + DNS_CACHE_TTL_MS + 1);
    await resolveCached('a.example.com');
    expect(calls).toHaveLength(2);
    now.mockRestore();
  });

  test('does not cache a failed lookup', async () => {
    let n = 0;
    setEgressResolverForTests(async () => {
      if (n++ === 0) throw Object.assign(new Error('x'), { code: 'EAI_AGAIN' });
      return [{ address: '8.8.8.8', family: 4 }];
    });
    await expect(resolveCached('b.example.com')).rejects.toThrow();
    await expect(resolveCached('b.example.com')).resolves.toHaveLength(1);
  });

  test('bounds a slow lookup', async () => {
    jest.useFakeTimers();
    setEgressResolverForTests(() => new Promise(() => {}));
    const p = resolveCached('slow.example.com');
    jest.advanceTimersByTime(DNS_TIMEOUT_MS + 1);
    await expect(p).rejects.toMatchObject({ code: 'ETIMEOUT' });
  });
});

const resolveTo =
  (...addresses: string[]) =>
  async () =>
    addresses.map((address) => ({
      address,
      family: address.includes(':') ? 6 : 4,
    }));

describe('checkedLookup (the connection uses only checked addresses)', () => {
  let server: http.Server;
  let port: number;
  const seen: string[] = [];

  beforeAll(async () => {
    server = http.createServer((req, res) => {
      seen.push(String(req.headers.host));
      res.end('ok');
    });
    await new Promise<void>((r) => server.listen(0, '127.0.0.1', r));
    port = (server.address() as AddressInfo).port;
  });
  afterAll(async () => {
    await new Promise((r) => server.close(r));
  });
  beforeEach(() => {
    seen.length = 0;
  });
  afterEach(() => setEgressResolverForTests(null));

  const get = (host: string, policy: 'metadata' | 'local' | 'public') =>
    new Promise<string>((resolve, reject) => {
      http
        .get(
          { host, port, path: '/', lookup: checkedLookup(policy) as any },
          (res) => {
            let body = '';
            res.on('data', (d) => (body += d));
            res.on('end', () => resolve(body));
          }
        )
        .on('error', reject);
    });

  test('connects to the checked address, keeping the host name', async () => {
    // The name does not exist: the request can only arrive through the
    // checked lookup.
    setEgressResolverForTests(resolveTo('127.0.0.1'));
    expect(await get('pinned.invalid', 'metadata')).toBe('ok');
    expect(seen).toEqual([`pinned.invalid:${port}`]);
  });

  test.each([
    ['169.254.169.254'],
    ['fd00:ec2::254'],
    ['::ffff:169.254.169.254'],
    ['127.0.0.1', '169.254.169.254'],
  ])('refuses a name resolving to %s', async (...addresses) => {
    setEgressResolverForTests(resolveTo(...addresses));
    const err = await get('meta.invalid', 'metadata').catch((e) => e);
    expect(isEgressRefused(err)).toBe(true);
    expect(seen).toEqual([]);
  });

  test('local policy refuses loopback', async () => {
    setEgressResolverForTests(resolveTo('127.0.0.1'));
    const err = await get('loop.invalid', 'local').catch((e) => e);
    expect(isEgressRefused(err)).toBe(true);
    expect(seen).toEqual([]);
  });

  test('public policy refuses a private address on the pinned path', async () => {
    setEgressResolverForTests(resolveTo('10.0.0.5'));
    const err = await get('10-0-0-5.nip.io', 'public').catch((e) => e);
    expect(isEgressRefused(err)).toBe(true);
    expect(seen).toEqual([]);
  });

  test('a failed lookup fails the pinned connection', async () => {
    setEgressResolverForTests(async () => {
      throw Object.assign(new Error('nx'), { code: 'ENOTFOUND' });
    });
    const err = await get('nx.invalid', 'local').catch((e) => e);
    expect(err).toMatchObject({ code: 'ENOTFOUND' });
    expect(seen).toEqual([]);
  });
});

describe('withEgressGuard', () => {
  afterEach(() => setEgressResolverForTests(null));

  test('refuses a metadata IP literal up front', async () => {
    await expect(
      withEgressGuard('http://169.254.169.254/latest', {}, 'metadata')
    ).rejects.toBeInstanceOf(EgressRefusedError);
    await expect(
      withEgressGuard('http://[::ffff:a9fe:a9fe]/', {}, 'metadata')
    ).rejects.toBeInstanceOf(EgressRefusedError);
    await expect(
      withEgressGuard('http://10.0.0.7/', {}, 'local')
    ).resolves.toEqual({});
  });

  test('refuses a name resolving to a metadata address', async () => {
    // Under jest fetch's dispatcher lives in another realm, so this is the
    // check-before-fetch path; the pinned path runs in the child below.
    setEgressResolverForTests(resolveTo('169.254.169.254'));
    await expect(
      withEgressGuard('https://meta.invalid/', {}, 'metadata')
    ).rejects.toBeInstanceOf(EgressRefusedError);
    await expect(resolveChecked('meta.invalid', 'metadata')).rejects.toThrow(
      EgressRefusedError
    );
  });

  test('a failed lookup is left to fetch', async () => {
    setEgressResolverForTests(async () => {
      throw Object.assign(new Error('nx'), { code: 'ENOTFOUND' });
    });
    await expect(
      withEgressGuard('https://nx.invalid/', { method: 'GET' }, 'metadata')
    ).resolves.toEqual({ method: 'GET' });
  });

  test('refuseUnresolved: a failed or slow lookup is thrown, not left to fetch', async () => {
    // The unpinned path (behind a proxy the proxy would resolve the name,
    // possibly to an internal address, #377).
    setEgressResolverForTests(async () => {
      throw Object.assign(new Error('nx'), { code: 'ENOTFOUND' });
    });
    const err = await withEgressGuard('https://nx.invalid/', {}, 'public', {
      refuseUnresolved: true,
    }).catch((e) => e);
    expect(err).toMatchObject({ code: 'ENOTFOUND' });
    expect(isEgressRefused(err)).toBe(false);
    // An empty answer is a refusal under any option.
    setEgressResolverForTests(async () => []);
    await expect(
      withEgressGuard('https://empty.invalid/', {}, 'public', {
        refuseUnresolved: true,
      })
    ).rejects.toBeInstanceOf(EgressRefusedError);
  });

  test('public policy refuses a name resolving to a private address', async () => {
    setEgressResolverForTests(resolveTo('203.0.113.9', '10.0.0.5'));
    await expect(
      withEgressGuard('https://10-0-0-5.nip.io/', {}, 'public')
    ).rejects.toBeInstanceOf(EgressRefusedError);
    await expect(
      withEgressGuard('https://10-0-0-5.nip.io/', {}, 'local')
    ).resolves.toEqual({});
    await expect(
      withEgressGuard('https://10.0.0.5/', {}, 'public')
    ).rejects.toBeInstanceOf(EgressRefusedError);
  });

  describe("fetch's default dispatcher", () => {
    const SYM = Symbol.for('undici.globalDispatcher.1');
    let saved: unknown;
    let warn: jest.SpyInstance;
    beforeEach(() => {
      saved = (globalThis as any)[SYM];
      resetEgressDispatchersForTests();
      warn = jest.spyOn(console, 'warn').mockImplementation(() => {});
    });
    afterEach(() => {
      (globalThis as any)[SYM] = saved;
      resetEgressDispatchersForTests();
      warn.mockRestore();
    });

    test('a plain Agent gets a pinning dispatcher of the same class', async () => {
      class Agent {
        constructor(readonly opts?: any) {}
      }
      (globalThis as any)[SYM] = new Agent();
      setEgressResolverForTests(resolveTo('169.254.169.254'));
      const init: any = await withEgressGuard(
        'https://meta.invalid/',
        { method: 'GET' },
        'metadata'
      );
      expect(init.method).toBe('GET');
      expect(init.dispatcher).toBeInstanceOf(Agent);
      // The refusal then happens in the connection's lookup.
      const err = await new Promise((resolve) =>
        init.dispatcher.opts.connect.lookup('meta.invalid', {}, resolve)
      );
      expect(isEgressRefused(err)).toBe(true);
      expect(warn).not.toHaveBeenCalled();
    });

    test('absent or proxy dispatcher: checked, not pinned, warned once', async () => {
      class ProxyAgent {}
      for (const global of [undefined, new ProxyAgent()]) {
        (globalThis as any)[SYM] = global;
        setEgressResolverForTests(resolveTo('203.0.113.9'));
        for (let i = 0; i < 2; i++) {
          await expect(
            withEgressGuard('https://ok.invalid/', {}, 'metadata')
          ).resolves.toEqual({});
        }
        setEgressResolverForTests(resolveTo('169.254.169.254'));
        await expect(
          withEgressGuard('https://meta.invalid/', {}, 'metadata')
        ).rejects.toBeInstanceOf(EgressRefusedError);
        expect(warn).toHaveBeenCalledTimes(1);
        resetEgressDispatchersForTests();
        warn.mockClear();
      }
    });

    test('a proxy dispatcher installed later is respected', async () => {
      class Agent {}
      class ProxyAgent {}
      (globalThis as any)[SYM] = new Agent();
      setEgressResolverForTests(resolveTo('203.0.113.9'));
      const first: any = await withEgressGuard(
        'https://a.invalid/',
        {},
        'local'
      );
      expect(first.dispatcher).toBeInstanceOf(Agent);
      (globalThis as any)[SYM] = new ProxyAgent();
      const second: any = await withEgressGuard(
        'https://a.invalid/',
        {},
        'local'
      );
      expect(second.dispatcher).toBeUndefined();
    });
  });

  test('pins Node fetch to the checked address (real runtime)', () => {
    const run = spawnSync(
      process.execPath,
      ['--import', 'tsx', path.join(__dirname, 'egressGuard.pin.fixture.ts')],
      {
        cwd: path.join(__dirname, '..', '..'),
        encoding: 'utf8',
        timeout: 60000,
      }
    );
    expect(run.stderr).toBe('');
    expect(JSON.parse(run.stdout.trim().split('\n').pop()!)).toEqual({
      pinned: 'ok pinned.invalid',
      metadata: 'refused',
      loopbackLocal: 'refused',
      literal: 'refused',
    });
  });

  test('the pinned path keeps SNI and verifies the certificate for the host name (real runtime)', () => {
    // A throwaway self-signed certificate for pinned.example, trusted only
    // by the child process (NODE_EXTRA_CA_CERTS).
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'egress-tls-'));
    const cert = path.join(dir, 'cert.pem');
    const key = path.join(dir, 'key.pem');
    try {
      const gen = spawnSync(
        'openssl',
        [
          'req',
          '-x509',
          '-newkey',
          'rsa:2048',
          '-nodes',
          '-days',
          '1',
          '-subj',
          '/CN=pinned.example',
          '-addext',
          'subjectAltName=DNS:pinned.example',
          '-keyout',
          key,
          '-out',
          cert,
        ],
        { encoding: 'utf8' }
      );
      expect(gen.status).toBe(0);
      const run = spawnSync(
        process.execPath,
        ['--import', 'tsx', path.join(__dirname, 'egressGuard.tls.fixture.ts')],
        {
          cwd: path.join(__dirname, '..', '..'),
          encoding: 'utf8',
          timeout: 60000,
          env: {
            ...process.env,
            NODE_EXTRA_CA_CERTS: cert,
            PS_TLS_FIXTURE_CERT: cert,
            PS_TLS_FIXTURE_KEY: key,
          },
        }
      );
      expect(run.stderr).toBe('');
      expect(JSON.parse(run.stdout.trim().split('\n').pop()!)).toEqual({
        fetchPinned: 'ok sni=pinned.example',
        fetchWrongName: 'ERR_TLS_CERT_ALTNAME_INVALID',
        wsPinned: 'ok sni=pinned.example',
        wsWrongName: 'ERR_TLS_CERT_ALTNAME_INVALID',
      });
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
