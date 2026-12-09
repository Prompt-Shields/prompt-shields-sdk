import { Context } from 'hono';
import { constructConfigFromRequestHeaders } from './handlerUtils';
import WebSocket from 'ws';
import { ProviderAPIConfig } from '../providers/types';
import Providers from '../providers';
import { Options } from '../types/requestBody';
import { RealtimeLlmEventParser } from '../services/realtimeLlmEventParser';
import { WSContext, WSEvents } from 'hono/ws';
import {
  getURLForOutgoingConnection,
  realtimeEgressLookup,
  toWebSocketURL,
} from './websocketUtils';
import { stripPSInternalHeaders } from '../utils/psInternalHeaders';

export async function realTimeHandlerNode(
  c: Context
): Promise<WSEvents<unknown>> {
  try {
    let incomingWebsocket: WSContext<unknown> | null = null;
    const requestHeaders = Object.fromEntries(c.req.raw.headers);
    const camelCaseConfig = constructConfigFromRequestHeaders(requestHeaders);

    const provider = camelCaseConfig?.provider ?? '';
    const apiConfig: ProviderAPIConfig = Providers[provider].api;
    const providerOptions = camelCaseConfig as Options;
    // PS fork (security): getBaseURL may be async, and the URL now passes
    // isSafeUpstreamURL and the base-origin check before any connection.
    const url = toWebSocketURL(
      await getURLForOutgoingConnection(
        apiConfig,
        providerOptions,
        c.req.url,
        c
      )
    );
    const headers = await apiConfig.headers({
      c,
      providerOptions,
      fn: 'realtime',
      transformedRequestUrl: url,
      transformedRequestBody: {},
    });

    const sessionOptions = {
      id: crypto.randomUUID(),
      providerOptions: {
        ...providerOptions,
        requestURL: url,
        rubeusURL: 'realtime',
      },
      requestHeaders,
      requestParams: {},
    };

    // PS fork (security, #377): resolve the upstream host, refuse loopback,
    // link-local and metadata addresses, and connect only to the checked
    // addresses (throws for a refused IP literal).
    const lookup = realtimeEgressLookup(url, c);

    const outgoingWebSocket = new WebSocket(url, {
      // PS fork (privacy): X-PS-* business metadata never reaches the provider.
      headers: stripPSInternalHeaders(headers),
      // PS fork (security): ws's default, stated: never follow a redirect.
      followRedirects: false,
      ...(lookup ? { lookup: lookup as any } : {}),
    });
    const eventParser = new RealtimeLlmEventParser();

    outgoingWebSocket.addEventListener('message', (event) => {
      incomingWebsocket?.send(event.data as string);
      try {
        const parsedData = JSON.parse(event.data as string);
        eventParser.handleEvent(c, parsedData, sessionOptions);
      } catch (err: any) {
        console.error(`eventParser.handleEvent error: ${err.message}`);
      }
    });

    outgoingWebSocket.addEventListener('close', (event) => {
      incomingWebsocket?.close(event.code, event.reason);
    });

    outgoingWebSocket.addEventListener('error', (event) => {
      console.error(`outgoingWebSocket error: ${event.message}`);
      incomingWebsocket?.close();
    });

    // wait for the upstream websocket to be open
    // PS fork (#208): also settle when the upstream fails before opening
    // (DNS, TLS, a refused handshake). Otherwise this never resolves and the
    // client's upgrade request hangs until the client gives up.
    const checkWebSocketOpen = new Promise((resolve, reject) => {
      outgoingWebSocket.addEventListener('open', () => {
        resolve(true);
      });
      outgoingWebSocket.addEventListener('error', () => {
        reject(new Error('upstream websocket failed before open'));
      });
      outgoingWebSocket.addEventListener('close', () => {
        reject(new Error('upstream websocket closed before open'));
      });
    });

    await checkWebSocketOpen;

    return {
      onOpen(evt, ws) {
        incomingWebsocket = ws;
      },
      onMessage(event) {
        outgoingWebSocket?.send(event.data as string);
      },
      onError(evt) {
        console.error(`incomingWebsocket error: ${evt.type}`);
        outgoingWebSocket?.close();
      },
      onClose() {
        outgoingWebSocket?.close();
      },
    };
  } catch (err) {
    c.set('websocketError', true);
    return {
      onOpen() {},
      onMessage() {},
      onError() {},
      onClose() {},
    };
  }
}
