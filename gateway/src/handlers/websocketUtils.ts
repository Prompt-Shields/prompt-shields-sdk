import { Context } from 'hono';
import { ProviderAPIConfig } from '../providers/types';
import { Options } from '../types/requestBody';
import { RealtimeLlmEventParser } from '../services/realtimeLlmEventParser';
import { GatewayError } from '../errors/GatewayError';
import {
  isSafeUpstreamURL,
  isTrustedUpstreamHost,
} from '../middlewares/requestValidator';
import { egressLookupFor } from '../utils/egressGuard';
import { UPSTREAM_REDIRECT_MODE } from '../utils/fetch';
import { stripPSInternalHeaders } from '../utils/psInternalHeaders';
import { assertProxyURLOrigin } from './services/providerContext';

export const addListeners = (
  outgoingWebSocket: WebSocket,
  eventParser: RealtimeLlmEventParser,
  server: WebSocket,
  c: Context,
  sessionOptions: any
) => {
  outgoingWebSocket.addEventListener('message', (event) => {
    server?.send(event.data as string);
    try {
      const parsedData = JSON.parse(event.data as string);
      eventParser.handleEvent(c, parsedData, sessionOptions);
    } catch (err) {
      console.error('outgoingWebSocket message parse error: ', event);
    }
  });

  const errorListener = (event: ErrorEvent) => {
    console.error('outgoingWebSocket error: ', event);
    server?.close();
  };

  outgoingWebSocket.addEventListener('close', (event) => {
    // 1005 is a normal close event.
    server.removeEventListener('error', errorListener);
    if (event.code === 1005) {
      server?.close();
      return;
    }
    server?.close(event.code, event.reason);
  });

  outgoingWebSocket.addEventListener('error', (event) => {
    console.error('outgoingWebSocket error: ', event);
    server?.close();
  });

  server.addEventListener('message', (event) => {
    outgoingWebSocket?.send(event.data as string);
  });

  server.addEventListener('close', () => {
    outgoingWebSocket?.close();
  });

  server.addEventListener('error', errorListener);
};

export const getOptionsForOutgoingConnection = async (
  apiConfig: ProviderAPIConfig,
  providerOptions: Options,
  url: string,
  c: Context
) => {
  const headers = await apiConfig.headers({
    c,
    providerOptions,
    fn: 'realtime',
    transformedRequestUrl: url,
    transformedRequestBody: {},
  });
  headers['Upgrade'] = 'websocket';
  headers['Connection'] = 'Keep-Alive';
  headers['Keep-Alive'] = 'timeout=600';
  return {
    // PS fork (privacy): X-PS-* business metadata never reaches the provider.
    headers: stripPSInternalHeaders(headers),
    method: 'GET',
    // PS fork (security): never follow an upstream redirect.
    redirect: UPSTREAM_REDIRECT_MODE,
  };
};

/**
 * PS fork (security): the upstream realtime URL gets the same checks as an
 * HTTP upstream call. Provider base URLs interpolate request fields (Azure
 * resource name, Foundry URL) and endpoints carry the model or deployment, so
 * the URL must pass isSafeUpstreamURL and keep the configured base's origin.
 * Returns the https/http URL; see toWebSocketURL for the ws form.
 */
export const getURLForOutgoingConnection = async (
  apiConfig: ProviderAPIConfig,
  providerOptions: Options,
  gatewayRequestURL: string,
  c: Context
): Promise<string> => {
  const baseUrl = await apiConfig.getBaseURL({
    providerOptions,
    c,
    gatewayRequestURL,
  });
  const endpoint = apiConfig.getEndpoint({
    c,
    providerOptions,
    fn: 'realtime',
    gatewayRequestBodyJSON: {},
    gatewayRequestURL: gatewayRequestURL,
  });
  const url = `${baseUrl}${endpoint}`;
  if (!baseUrl || !isSafeUpstreamURL(url, c)) {
    throw new GatewayError('Invalid upstream URL', 400);
  }
  assertProxyURLOrigin(url, baseUrl, 'Invalid upstream URL');
  return url;
};

/** `https:` -> `wss:` and `http:` -> `ws:`; any other scheme is refused. */
export const toWebSocketURL = (url: string): string => {
  const parsed = new URL(url);
  if (parsed.protocol === 'https:') parsed.protocol = 'wss:';
  else if (parsed.protocol === 'http:') parsed.protocol = 'ws:';
  else throw new GatewayError('Invalid upstream URL', 400);
  return parsed.toString();
};

/**
 * PS fork (security, #377): the `lookup` the Node `ws` client connects with
 * for a realtime upstream: the host is resolved, refused when any address is
 * loopback, link-local or cloud metadata (policy `local`, matching the name
 * checks above), and the socket only reaches the checked addresses, so DNS
 * rebinding between the check and the connection cannot redirect it. TLS
 * verifies the certificate for the host name. Hosts listed in
 * TRUSTED_CUSTOM_HOSTS are not guarded (unchanged). Throws
 * EgressRefusedError for a refused IP literal; undefined when no lookup is
 * needed (trusted host, allowed IP literal, not Node).
 *
 * The `ws` client always connects directly (it passes its own
 * createConnection, so neither NODE_USE_ENV_PROXY nor a global dispatcher
 * applies): the connection is always pinned, and a host that does not
 * resolve fails the connection instead of being left to a proxy.
 *
 * Workers (`realTimeHandler`) has no resolver and no lookup hook, so there
 * only the URL checks in getURLForOutgoingConnection apply (isSafeUpstreamURL
 * refuses metadata and loopback names, private and reserved IPv4 literals
 * and every IPv6 literal). Workers subrequests leave from Cloudflare's
 * network, not the operator's, so a name resolving to an internal address
 * does not reach the operator's private network or cloud metadata service;
 * anything exposed to Cloudflare (e.g. through a tunnel) must be protected
 * at that layer.
 */
export const realtimeEgressLookup = (url: string, c?: Context) => {
  if (isTrustedUpstreamHost(url, c)) return undefined;
  return egressLookupFor(url, 'local');
};
