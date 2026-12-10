/**
 * Regression tests (#377): the Node realtime handler's upstream WebSocket
 * resolves its host and connects only to checked addresses. A name that
 * resolves to a loopback, link-local or cloud metadata address is refused
 * before any connection; the connection is pinned to the checked address
 * (no second lookup); hosts listed in TRUSTED_CUSTOM_HOSTS are not guarded.
 */
jest.mock('jose', () => ({}));

import { resetHarness } from './harness';
import { AddressInfo } from 'net';
import WebSocket, { WebSocketServer } from 'ws';
import { realTimeHandlerNode } from '../../handlers/realtimeHandlerNode';
import { realtimeEgressLookup } from '../../handlers/websocketUtils';
import {
  egressLookupFor,
  EgressRefusedError,
  isEgressRefused,
  setEgressResolverForTests,
} from '../../utils/egressGuard';
import { Environment } from '../../utils/env';

const env = Environment() as Record<string, any>;
const originalTrusted = env.TRUSTED_CUSTOM_HOSTS;

const resolveTo = (address: string) =>
  jest.fn(async (_host: string) => [
    { address, family: address.includes(':') ? 6 : 4 },
  ]);

beforeEach(() => resetHarness());
afterEach(() => {
  setEgressResolverForTests(null);
  env.TRUSTED_CUSTOM_HOSTS = originalTrusted;
});

/** The outcome of one client connection: the server's view or the error. */
function connect(
  url: string,
  lookup: ReturnType<typeof egressLookupFor>
): Promise<{ opened: boolean; error?: unknown }> {
  return new Promise((resolve) => {
    const ws = new WebSocket(url, {
      followRedirects: false,
      ...(lookup ? { lookup: lookup as any } : {}),
    });
    ws.on('open', () => {
      ws.close();
      resolve({ opened: true });
    });
    ws.on('error', (error) => resolve({ opened: false, error }));
  });
}

describe('the upstream WebSocket connection', () => {
  let server: WebSocketServer;
  let port: number;
  const hosts: string[] = [];

  beforeAll(async () => {
    server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
    server.on('connection', (_ws, req) => hosts.push(String(req.headers.host)));
    await new Promise<void>((r) => server.on('listening', () => r()));
    port = (server.address() as AddressInfo).port;
  });
  afterAll(() => new Promise<void>((r) => server.close(() => r())));
  beforeEach(() => {
    hosts.length = 0;
  });

  test.each(['169.254.169.254', '127.0.0.1', '::1', 'fd00:ec2::254'])(
    'a name resolving to %s is refused before any connection',
    async (address) => {
      const resolver = resolveTo(address);
      setEgressResolverForTests(resolver);
      const url = `ws://rt.example.com:${port}/v1/realtime`;
      const result = await connect(url, realtimeEgressLookup(url));
      expect(result.opened).toBe(false);
      expect(isEgressRefused(result.error)).toBe(true);
      expect(resolver).toHaveBeenCalledWith('rt.example.com');
      expect(hosts).toEqual([]);
    }
  );

  test.each(['ENOTFOUND', 'EAI_AGAIN', 'ETIMEOUT'])(
    'a name whose lookup fails (%s) is refused, never connected another way',
    async (code) => {
      // The ws client connects directly (no proxy agent), so a failed
      // lookup fails the connection instead of passing through (#377).
      const resolver = jest.fn(async () => {
        throw Object.assign(new Error('lookup failed'), { code });
      });
      setEgressResolverForTests(resolver);
      const url = `ws://rt.example.com:${port}/v1/realtime`;
      const result = await connect(url, realtimeEgressLookup(url));
      expect(result.opened).toBe(false);
      expect(result.error).toMatchObject({ code });
      expect(resolver).toHaveBeenCalledWith('rt.example.com');
      expect(hosts).toEqual([]);
    }
  );

  test('the connection is pinned to the checked address', async () => {
    // `.invalid` never resolves for real: only the checked lookup can reach
    // the server. (Policy `metadata` admits loopback, so a local server can
    // stand in for the upstream; `local` differs only by refusing loopback.)
    setEgressResolverForTests(resolveTo('127.0.0.1'));
    const url = `ws://pinned.invalid:${port}/v1/realtime`;
    const result = await connect(url, egressLookupFor(url, 'metadata'));
    expect(result).toEqual({ opened: true });
    expect(hosts).toEqual([`pinned.invalid:${port}`]);
  });

  test('a refused IP literal throws before a socket is made', () => {
    expect(() =>
      realtimeEgressLookup('wss://169.254.169.254/v1/realtime')
    ).toThrow(EgressRefusedError);
    expect(realtimeEgressLookup('wss://10.0.0.7/v1/realtime')).toBeUndefined();
  });

  test('a host listed in TRUSTED_CUSTOM_HOSTS is not guarded', async () => {
    env.TRUSTED_CUSTOM_HOSTS = 'rt.example.com';
    const resolver = resolveTo('169.254.169.254');
    setEgressResolverForTests(resolver);
    expect(
      realtimeEgressLookup(`ws://rt.example.com:${port}/v1/realtime`)
    ).toBeUndefined();
    expect(resolver).not.toHaveBeenCalled();
  });
});

test('realTimeHandlerNode resolves the provider host and refuses metadata', async () => {
  jest.spyOn(console, 'error').mockImplementation(() => {});
  const resolver = resolveTo('169.254.169.254');
  setEgressResolverForTests(resolver);
  const url = 'http://localhost:8787/v1/realtime?model=gpt-realtime';
  const raw = new Request(url, {
    headers: {
      'x-portkey-provider': 'openai',
      authorization: 'Bearer sk-test',
    },
  });
  const vars: Record<string, unknown> = {};
  const c: any = {
    req: { raw, url },
    env: {},
    set: (k: string, v: unknown) => {
      vars[k] = v;
    },
    get: (k: string) => vars[k],
  };
  const events = await realTimeHandlerNode(c);
  expect(vars.websocketError).toBe(true);
  expect(typeof events.onMessage).toBe('function');
  expect(resolver).toHaveBeenCalledWith('api.openai.com');
});
