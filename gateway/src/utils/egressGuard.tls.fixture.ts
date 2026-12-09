/**
 * Run by egressGuard.test.ts in a plain Node process, with
 * NODE_EXTRA_CA_CERTS trusting a throwaway self-signed certificate for
 * `pinned.example` (paths in PS_TLS_FIXTURE_CERT / PS_TLS_FIXTURE_KEY).
 * Checks that on the pinned path (fetch with `withEgressGuard`, and the `ws`
 * client with `egressLookupFor`) the TLS handshake still sends the host name
 * as SNI and verifies the certificate against the host name, not against
 * the checked address the connection was pinned to (#377).
 */
import fs from 'fs';
import https from 'https';
import { AddressInfo } from 'net';
import { TLSSocket } from 'tls';
import WebSocket, { WebSocketServer } from 'ws';
import {
  egressLookupFor,
  initEgressGuard,
  setEgressResolverForTests,
  withEgressGuard,
} from './egressGuard';

function errorCode(err: any): string {
  for (let e = err, i = 0; e && i < 5; i++, e = e.cause)
    if (typeof e.code === 'string' && e.code.startsWith('ERR_TLS'))
      return e.code;
  return `error ${String(err?.cause ?? err)}`;
}

async function main() {
  await initEgressGuard();
  const server = https.createServer(
    {
      cert: fs.readFileSync(process.env.PS_TLS_FIXTURE_CERT!),
      key: fs.readFileSync(process.env.PS_TLS_FIXTURE_KEY!),
    },
    (req, res) => {
      const sni = (req.socket as TLSSocket & { servername?: string })
        .servername;
      res.end(`ok sni=${sni}`);
    }
  );
  const wss = new WebSocketServer({ server });
  wss.on('connection', (ws, req) => {
    const sni = (req.socket as TLSSocket & { servername?: string }).servername;
    ws.send(`ok sni=${sni}`);
    ws.close();
  });
  await new Promise<void>((r) => server.listen(0, '127.0.0.1', r));
  const port = (server.address() as AddressInfo).port;
  // Every name resolves to the local server: only the checked lookup can
  // reach it (`.example` names are not resolved for real here).
  setEgressResolverForTests(async () => [{ address: '127.0.0.1', family: 4 }]);

  const viaFetch = async (host: string) => {
    const url = `https://${host}:${port}/`;
    try {
      const res = await fetch(url, await withEgressGuard(url, {}, 'metadata'));
      return await res.text();
    } catch (err) {
      return errorCode(err);
    }
  };
  const viaWs = (host: string) =>
    new Promise<string>((resolve) => {
      const url = `wss://${host}:${port}/`;
      const lookup = egressLookupFor(url, 'metadata');
      const ws = new WebSocket(url, { lookup: lookup as any });
      ws.on('message', (data) => resolve(String(data)));
      ws.on('error', (err) => resolve(errorCode(err)));
    });

  const result = {
    fetchPinned: await viaFetch('pinned.example'),
    fetchWrongName: await viaFetch('other.example'),
    wsPinned: await viaWs('pinned.example'),
    wsWrongName: await viaWs('other.example'),
  };
  wss.close();
  server.closeAllConnections?.();
  server.close();
  process.stdout.write(JSON.stringify(result) + '\n');
}

main().catch((err) => {
  process.stderr.write(String(err));
  process.exit(1);
});
