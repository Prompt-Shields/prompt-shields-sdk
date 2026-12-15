#!/usr/bin/env node

import { serve, upgradeWebSocket } from '@hono/node-server';
import { WebSocketServer } from 'ws';

import app from './index';
import { streamSSE } from 'hono/streaming';
import { Context } from 'hono';
import { realTimeHandlerNode } from './handlers/realtimeHandlerNode';
import { requestValidator } from './middlewares/requestValidator';
import {
  ADMIN_TOKEN_ENV,
  adminAuthLoginHandler,
  adminAuthMiddleware,
  adminAuthSessionStatusHandler,
  readAdminToken,
} from './middlewares/adminAuth';
import { psTelemetrySender } from './middlewares/ps-telemetry';
import {
  flushSecurityEvents,
  settleSecurityEvents,
} from './middlewares/psSecurityEvents';
import { flushSecurityLogsExporter } from './middlewares/psSecurityEvents/otlp';
import { createDrain, shutdownTimeoutMs } from './psShutdown';
import { loadMcpServersFromEnv } from './mcp/loadConfig';
import { loadBaselineFromEnv } from './middlewares/router/baselineLoader';
import { loadBudgetsFromEnv } from './middlewares/psBudget/loader';
import { loadRateLimitsFromEnv } from './middlewares/psRateLimit/loader';
import { loadVirtualKeysFromEnv } from './middlewares/psVirtualKeys/loader';
import { loadRoutePolicyFromEnv } from './middlewares/router/policyFileLoader';
import {
  policyPullConfig,
  startPolicyPull,
} from './middlewares/policyPull/puller';
import { psMcpTelemetrySender } from './mcp/telemetry';
import { payloadSender } from './middlewares/psPayloadLogging';
import { initEgressGuard } from './utils/egressGuard';

// Extract the port number from the command line arguments
const defaultPort = 8787;
const args = process.argv.slice(2);
const portArg = args.find((arg) => arg.startsWith('--port='));
const port = portArg ? parseInt(portArg.split('=')[1]) : defaultPort;

const isHeadless = args.includes('--headless');

// PS fork (#377): create fetch's default dispatcher now, so the first
// guarded egress request is already pinned to its checked address.
await initEgressGuard();

// PS fork (#63): MCP proxy servers. An invalid file stops the gateway rather
// than running with part of its MCP policy.
try {
  const mcpServers = await loadMcpServersFromEnv();
  if (mcpServers) console.log(`MCP proxy: ${mcpServers} server(s) configured`);
} catch (err) {
  console.error(`MCP proxy configuration error: ${(err as Error).message}`);
  process.exit(1);
}
// PS fork (#24): the frozen savings baseline. An invalid file stops the
// gateway rather than reporting savings against the wrong baseline.
try {
  const baseline = await loadBaselineFromEnv();
  if (baseline) console.log(`Savings baseline: ${baseline.baselineId}`);
} catch (err) {
  console.error(`Savings baseline error: ${(err as Error).message}`);
  process.exit(1);
}
// PS fork (#28): spend budgets. An invalid config stops the gateway rather
// than serving calls without the budgets the operator set.
try {
  const budgets = await loadBudgetsFromEnv();
  if (budgets)
    console.log(
      `Budgets: ${budgets.config.budgets.length} configured, ${budgets.store.kind} store`
    );
} catch (err) {
  console.error(`Budget configuration error: ${(err as Error).message}`);
  process.exit(1);
}
// PS fork (#344): local rate limits (PS_RATE_LIMITS / PS_RATE_LIMITS_FILE)
// and the shared Redis store. An invalid document stops the gateway rather
// than serving without the limits the operator set.
try {
  const rateLimits = await loadRateLimitsFromEnv();
  if (rateLimits.config)
    console.log(
      `Rate limits: ${rateLimits.config.rules.length} rule(s), ` +
        (rateLimits.store === 'redis'
          ? 'shared through Redis'
          : 'counted per replica (no PS_RATELIMIT_REDIS_URL or REDIS_CONNECTION_STRING)')
    );
} catch (err) {
  console.error(`Rate limit configuration error: ${(err as Error).message}`);
  process.exit(1);
}
// PS fork (#343): virtual keys' pool credential health, shared between
// replicas through the Redis the gateway already uses, if any.
const virtualKeys = await loadVirtualKeysFromEnv();
if (virtualKeys)
  console.log(
    `Virtual keys: pool credential health ${
      virtualKeys.poolHealth === 'redis'
        ? 'shared through Redis'
        : 'kept per replica (no Redis URL)'
    }`
  );
// PS fork (#336): the route policy file. An invalid file stops the gateway
// rather than routing without the operator's data policy; a bad reload
// (SIGHUP, PS_ROUTE_POLICY_RELOAD_SECONDS) keeps the last good policy.
try {
  const routePolicy = await loadRoutePolicyFromEnv();
  if (routePolicy)
    console.log(
      `Route policy: ${process.env.PS_ROUTE_POLICY_FILE}` +
        (routePolicy.policy.policyVersion
          ? ` (policy_version ${routePolicy.policy.policyVersion})`
          : '') +
        (routePolicy.policy.dataPolicy ? ', data policy enforced' : '')
    );
} catch (err) {
  console.error(`Route policy error: ${(err as Error).message}`);
  process.exit(1);
}
// PS fork (#340): the central policy from the collector. A bad setting stops
// the gateway; an unreachable collector or a malformed policy does not (the
// local policy settings apply until a valid central policy arrives, and the
// last good one stays active after that).
try {
  const pullConfig = policyPullConfig();
  if (pullConfig) {
    console.log(
      `Central policy: polling ${pullConfig.url} every ${pullConfig.intervalMs / 1000}s`
    );
    await startPolicyPull(pullConfig, {
      oidcEnabled: ['true', '1', 'yes'].includes(
        (process.env.PS_OIDC_ENABLED ?? '').trim().toLowerCase()
      ),
    });
  }
} catch (err) {
  console.error(`Central policy error: ${(err as Error).message}`);
  process.exit(1);
}
const hasAdminToken = Boolean(readAdminToken());

// Setup static file serving only if not in headless mode
if (
  !isHeadless &&
  !(
    process.env.NODE_ENV === 'production' ||
    process.env.ENVIRONMENT === 'production'
  )
) {
  const setupStaticServing = async () => {
    const { join, dirname } = await import('path');
    const { fileURLToPath } = await import('url');
    const { readFileSync } = await import('fs');

    const scriptDir = dirname(fileURLToPath(import.meta.url));

    // Serve the index.html content directly for both routes
    const indexPath = join(scriptDir, 'public/index.html');
    const indexContent = readFileSync(indexPath, 'utf-8');

    const serveIndex = (c: Context) => {
      if (!hasAdminToken) {
        return c.html(
          `Admin token is required to access the local gateway UI. Set ${ADMIN_TOKEN_ENV} (at least 16 characters) and restart the gateway.`
        );
      }
      return c.html(indexContent);
    };

    // Set up routes
    app.post('/public/auth', adminAuthLoginHandler);
    app.get('/public/auth/session', adminAuthSessionStatusHandler);
    app.get('/public/logs', serveIndex);
    app.get('/public/', serveIndex);

    // Redirect `/public` to `/public/`
    app.get('/public', (c: Context) => {
      return c.redirect('/public/');
    });
  };

  // Initialize static file serving
  await setupStaticServing();

  /**
   * A helper function to enforce a timeout on SSE sends.
   * @param fn A function that returns a Promise (e.g. stream.writeSSE())
   * @param timeoutMs The timeout in milliseconds (default: 2000)
   */
  async function sendWithTimeout(fn: () => Promise<void>, timeoutMs = 200) {
    const timeoutPromise = new Promise<void>((_, reject) => {
      const id = setTimeout(() => {
        clearTimeout(id);
        reject(new Error('Write timeout'));
      }, timeoutMs);
    });

    return Promise.race([fn(), timeoutPromise]);
  }

  app.get('/log/stream', adminAuthMiddleware, (c: Context) => {
    const clientId = Date.now().toString();

    // Set headers to prevent caching
    c.header('Cache-Control', 'no-cache');
    c.header('X-Accel-Buffering', 'no');

    return streamSSE(c, async (stream) => {
      const addLogClient: any = c.get('addLogClient');
      const removeLogClient: any = c.get('removeLogClient');

      const client = {
        sendLog: (message: any) =>
          sendWithTimeout(() => stream.writeSSE(message)),
      };
      // Add this client to the set of log clients
      addLogClient(clientId, client);

      // If the client disconnects (closes the tab, etc.), this signal will be aborted
      const onAbort = () => {
        removeLogClient(clientId);
      };
      c.req.raw.signal.addEventListener('abort', onAbort);

      try {
        // Send an initial connection event
        await sendWithTimeout(() =>
          stream.writeSSE({ event: 'connected', data: clientId })
        );

        // Use an interval instead of a while loop
        const heartbeatInterval = setInterval(async () => {
          if (c.req.raw.signal.aborted) {
            clearInterval(heartbeatInterval);
            return;
          }

          try {
            await sendWithTimeout(() =>
              stream.writeSSE({ event: 'heartbeat', data: 'pulse' })
            );
          } catch (error) {
            // console.error(`Heartbeat failed for client ${clientId}:`, error);
            clearInterval(heartbeatInterval);
            removeLogClient(clientId);
          }
        }, 10000);

        // Wait for abort signal
        await new Promise((resolve) => {
          c.req.raw.signal.addEventListener('abort', () => {
            clearInterval(heartbeatInterval);
            resolve(undefined);
          });
        });
      } catch (error) {
        // console.error(`Error in log stream for client ${clientId}:`, error);
      } finally {
        // Remove this client when the connection is closed
        removeLogClient(clientId);
        c.req.raw.signal.removeEventListener('abort', onAbort);
      }
    });
  });
}

app.get(
  '/v1/realtime',
  requestValidator,
  upgradeWebSocket(realTimeHandlerNode)
);

// Prompt Shields: 503 + Connection: close for requests that arrive while
// draining on SIGTERM (see psShutdown.ts).
const drain = createDrain();

// PS fork (#208): @hono/node-server 2.x handles WebSocket upgrades itself
// (replacing @hono/node-ws). Upgrade requests go through the same wrapped
// fetch, so they also get 503 while draining.
const server = serve({
  fetch: drain.wrapFetch(app.fetch),
  port: port,
  websocket: { server: new WebSocketServer({ noServer: true }) },
});

const url = `http://localhost:${port}`;

// Prompt Shields: on SIGTERM/SIGINT, stop accepting connections and wait for
// in-flight requests, streams included (bounded by PS_SHUTDOWN_TIMEOUT_MS,
// default 25000; connections still open then are closed), then flush pending
// ps-telemetry (bounded by PS_TELEMETRY_SHUTDOWN_TIMEOUT_MS; what is left is
// counted as `shutdown`) and exit. A second signal exits at once.
// Installed as soon as the server listens: as PID 1 in a container, a
// SIGTERM that arrives before a handler exists is ignored.
let shuttingDown = false;
for (const signal of ['SIGTERM', 'SIGINT'] as const) {
  process.on(signal, () => {
    if (shuttingDown) process.exit(1);
    shuttingDown = true;
    const timeoutMs = shutdownTimeoutMs();
    console.log(`${signal}: draining (up to ${timeoutMs} ms)`);
    drain
      .drain(server, timeoutMs)
      .then((result) => {
        if (result === 'timeout')
          console.warn('Shutdown deadline reached; open connections closed');
      })
      .then(() =>
        Promise.all([
          psTelemetrySender.shutdown(),
          psMcpTelemetrySender.shutdown(),
          payloadSender.shutdown(),
        ])
      )
      // Isolation events still hashing an object id (bounded).
      .then(() => settleSecurityEvents())
      .then(() => flushSecurityLogsExporter())
      .finally(() => {
        flushSecurityEvents(true);
        process.exit(0);
      });
  });
}

// Loading animation function
async function showLoadingAnimation() {
  const frames = ['⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏'];
  let i = 0;

  return new Promise((resolve) => {
    const interval = setInterval(() => {
      process.stdout.write(`\r${frames[i]} Starting AI Gateway...`);
      i = (i + 1) % frames.length;
    }, 80);

    // Stop after 1 second
    setTimeout(() => {
      clearInterval(interval);
      process.stdout.write('\r');
      resolve(undefined);
    }, 1000);
  });
}

// Clear the console and show animation before main output
console.clear();
await showLoadingAnimation();

// Main server information with minimal spacing
console.log('\x1b[1m%s\x1b[0m', '🚀 Your AI Gateway is running at:');
console.log('   ' + '\x1b[1;4;32m%s\x1b[0m', `${url}`);

// Secondary information on single lines
if (!isHeadless) {
  console.log('\n\x1b[90m📱 UI:\x1b[0m \x1b[36m%s\x1b[0m', `${url}/public/`);
}
// console.log('\x1b[90m📚 Docs:\x1b[0m \x1b[36m%s\x1b[0m', 'https://portkey.ai/docs');

// Single-line ready message
console.log('\n\x1b[32m✨ Ready for connections!\x1b[0m');

process.on('uncaughtException', (err) => {
  console.error('Unhandled exception', err);
});

process.on('unhandledRejection', (err) => {
  console.error('Unhandled rejection', err);
});
