/**
 * Portkey AI Gateway
 *
 * @module index
 */

import { Context, Hono } from 'hono';
import { prettyJSON } from 'hono/pretty-json';
import { HTTPException } from 'hono/http-exception';
import { compress } from 'hono/compress';
import { env, getRuntimeKey } from 'hono/adapter';
// import { env } from 'hono/adapter' // Have to set this up for multi-environment deployment

// Middlewares
import { requestValidator } from './middlewares/requestValidator';
import { hooks } from './middlewares/hooks';
import { memoryCache } from './middlewares/cache';
import { psRouter } from './middlewares/router/hono';
import { defaultPolicy } from './middlewares/router/policy';
import { routePolicyForCall } from './middlewares/policyPull/credentialScope';
import { psBudget } from './middlewares/psBudget';
import { budgetsRequested } from './middlewares/psBudget/config';
import { psRateLimit, rateLimitHealth } from './middlewares/psRateLimit';
import { psTelemetry } from './middlewares/ps-telemetry';
import { psPseudonymise } from './middlewares/psPseudonymise';
import { psFeedbackHandler } from './middlewares/psFeedback';
import { otelConfig, psOtel } from './middlewares/psOtel';
import { psTraceContext } from './middlewares/psTraceContext';
import {
  psPayloadLogging,
  psPayloadLoggingStream,
} from './middlewares/psPayloadLogging';

// Handlers
import { proxyHandler } from './handlers/proxyHandler';
import { chatCompletionsHandler } from './handlers/chatCompletionsHandler';
import { completionsHandler } from './handlers/completionsHandler';
import { embeddingsHandler } from './handlers/embeddingsHandler';
import { rerankHandler } from './handlers/rerankHandler';
import { logHandler } from './middlewares/log';
import { metricsHandler, psMetrics } from './middlewares/psMetrics';
import { psSecurityEvents } from './middlewares/psSecurityEvents';
import { psOidc } from './middlewares/psOidc';
import { psVirtualKeys } from './middlewares/psVirtualKeys';
import { psVirtualKeyObjects } from './middlewares/psVirtualKeys/objects';
import { psGuardrails } from './middlewares/psGuardrails';
import {
  piiExtendedEnabled,
  psPiiTelemetry,
} from './middlewares/psPiiTelemetry';
import { version } from '../package.json';
import { payloadSizeValidatorMiddleware } from './middlewares/payloadSizeValidator';
import { redactSecrets, redactString } from './utils/redact';
import { imageGenerationsHandler } from './handlers/imageGenerationsHandler';
import { createSpeechHandler } from './handlers/createSpeechHandler';
import { createTranscriptionHandler } from './handlers/createTranscriptionHandler';
import { createTranslationHandler } from './handlers/createTranslationHandler';
import { ocrHandler } from './handlers/ocrHandler';
import {
  unifiedModelHandler,
  unifiedModelsHandler,
  catalogModelsGate,
} from './handlers/unifiedModelsHandler';
import { realTimeHandler } from './handlers/realtimeHandler';
import filesHandler from './handlers/filesHandler';
import batchesHandler from './handlers/batchesHandler';
import finetuneHandler from './handlers/finetuneHandler';
import { messagesHandler } from './handlers/messagesHandler';
import { imageEditsHandler } from './handlers/imageEditsHandler';
import { messagesCountTokensHandler } from './handlers/messagesCountTokensHandler';
import modelResponsesHandler from './handlers/modelResponsesHandler';
import { mcpHandler } from './mcp/handler';

// utils
import { logger } from './apm';
import { createCacheBackendsRedis } from './shared/services/cache';

// Create a new Hono server instance
const app = new Hono();
const runtime = getRuntimeKey();

if (runtime === 'node' && process.env.REDIS_CONNECTION_STRING) {
  createCacheBackendsRedis(process.env.REDIS_CONNECTION_STRING);
}
/**
 * Middleware that conditionally applies compression middleware based on the runtime.
 * Compression is automatically handled for lagon and workerd runtimes
 * This check if its not any of the 2 and then applies the compress middleware to avoid double compression.
 */
app.use('*', (c, next) => {
  const runtimesThatDontNeedCompression = ['lagon', 'workerd', 'node'];
  if (runtimesThatDontNeedCompression.includes(runtime)) {
    return next();
  }
  return compress()(c, next);
});

if (runtime === 'node') {
  app.use('*', async (c: Context, next) => {
    if (!c.req.url.includes('/realtime')) {
      return next();
    }

    await next();

    if (
      c.req.url.includes('/realtime') &&
      c.req.header('upgrade') === 'websocket' &&
      (c.res.status >= 400 || c.get('websocketError') === true)
    ) {
      const finalStatus = c.get('websocketError') === true ? 500 : c.res.status;
      const socket = c.env.incoming.socket;
      if (socket) {
        socket.write(`HTTP/1.1 ${finalStatus} ${c.res.statusText}\r\n\r\n`);
        socket.destroy();
      }
    }
  });
}

// W3C trace context (#385): one gateway span id per request, joined to the
// caller's inbound traceparent; `traceparent` on every response. Upstream
// propagation only with PS_OTEL_PROPAGATE_UPSTREAM=true.
app.use('*', psTraceContext());

// Payload logging (#352): `x-ps-logging: full` on every response while the
// call's full payload logging is on (its virtual key's project's setting,
// else the tenant's), and a metadata-only row for calls refused before they
// ran (guardrails, budgets, rate limits). A no-op unless the central policy
// (pull) carries a payload logging setting.
app.use('*', psPayloadLogging());

/**
 * GET route for the root path.
 * Returns a greeting message.
 */
app.get('/', (c) => c.text('AI Gateway says hey!'));

/**
 * Liveness/readiness endpoint (ported from Portkey 2.0.0, #61). No auth, no
 * upstream calls: it only proves the process is serving.
 */
app.get('/v1/health', (c) =>
  c.json({
    status: 'success',
    message: 'Server is healthy',
    version,
    // PS fork (#344): where rate limits come from and whether replicas
    // share them; absent without rules.
    ...rateLimitHealth(env(c)),
  })
);

// Security events (schema v1): 429s here; guardrail verdicts in the hooks
// manager; auth failures and payload rejections where they are refused.
// JSON lines only with PS_SECURITY_EVENTS_LOG; metrics with PS_METRICS_ENABLED.
app.use('*', psSecurityEvents());

// Prometheus metrics (#61). Opt-in via PS_METRICS_ENABLED=true; set
// PS_METRICS_TOKEN to require a bearer token on GET /metrics.
app.get('/metrics', metricsHandler);
app.use('*', psMetrics());

// OIDC/JWT authentication and IdP-group policy on /v1/* (except /v1/health).
// Opt-in via PS_OIDC_ENABLED; read per request, so Workers bindings work.
// Mounted before anything reads the body, and it removes the IdP token from
// the request so it can never be forwarded to a provider.
app.use('*', psOidc());

// Virtual keys (#343, opt-in via PS_VIRTUAL_KEYS_ENABLED): a `ps-vk-...` key
// is resolved with the collector (cached 30 s) and replaced, in memory only,
// by a credential from its pool; its team/project binding replaces the
// caller-declared X-PS-Team / X-PS-Project. After psOidc (with OIDC on the
// key comes in X-PS-Virtual-Key), before the router, rate limits, budgets,
// guardrails and telemetry, which then see the key's attribution. Calls
// without a virtual key pass through untouched.
app.use('*', psVirtualKeys());

// Provider objects per virtual key (#343): files, batches, stored responses,
// fine-tuning jobs, vector stores, ... created with a key are recorded as
// its own in the collector; other keys on the same pool credential cannot
// reach or list them (unless the key's object_scope is `pool`). Right after
// psVirtualKeys, so the answer it filters is the one the caller gets.
// PS_VIRTUAL_KEYS_OBJECT_ISOLATION=false turns it off.
app.use('*', psVirtualKeyObjects());

// Payload logging (#352): before the call runs, with the key's project
// known, asks the stream observer for the text of a streamed answer
// ps-telemetry will post. A no-op while payload logging is off.
app.use('*', psPayloadLoggingStream());

// Reject oversized JSON bodies before anything parses them (opt-in via
// MAX_JSON_PAYLOAD_SIZE_IN_MB). Ported from Portkey 2.0.0.
app.post('*', payloadSizeValidatorMiddleware());

// Use prettyJSON middleware for all routes
app.use('*', prettyJSON());

// Use logger middleware for all routes
if (getRuntimeKey() === 'node') {
  app.use(logHandler());
}

// PS fork (#351): the extended PII detector as a telemetry signal, off by
// default (PS_TELEMETRY_PII_EXTENDED, with PS_API_KEY). Before guardrails
// and pseudonymisation so it keeps the prompt as sent; ps-telemetry reports
// category counts only, after the response. Never blocks or changes a call.
if (process.env.PS_API_KEY && piiExtendedEnabled(process.env)) {
  app.use('*', psPiiTelemetry());
}

// PS fork (#349): guardrails from the central policy's `guardrails` section
// (PS_POLICY_PULL_ENABLED), enforced whatever guardrails the caller sends.
// Before the router, budgets, telemetry, OTel, hooks and cache, so they and
// the provider only see redacted input; on the way out it is the last of
// them, so the client receives redacted output (they see the provider's).
// A no-op without guardrails.
app.use('*', psGuardrails());

// Explicit feedback on one call by its X-PS-Call-Id (#43): checked,
// rate-limited per user and forwarded to the collector. Mounted before the
// router, telemetry, hooks and cache: it is not an LLM call.
app.post('/v1/feedback', psFeedbackHandler);

// Prompt Shields cost-aware routing (opt-in). Runs before hooks and cache so
// the resolved model flows into cache-key computation and downstream handlers.
// Fail-open: non-JSON / unhinted requests pass through untouched.
// PS_ROUTE_POLICY_FILE (#336) mounts it with the operator's route-policy.v1
// document (loaded and validated by start-server.ts before serving, so its
// data policy gate applies to every model call); otherwise PS_ROUTER_ENABLED
// mounts it with the built-in policy.
// PS_POLICY_PULL_ENABLED (#340): a central `route` section from the collector
// replaces either while it is active; with neither and no central route
// policy, calls pass through untouched (as without the router).
// A virtual-key call gets its key's team or project `route` section
// (sensitivity and data-policy stages, #349): policyPull/credentialScope.ts.
if (process.env.PS_ROUTE_POLICY_FILE) {
  app.use('*', psRouter(routePolicyForCall));
} else if (
  ['true', '1', 'yes'].includes(
    (process.env.PS_POLICY_PULL_ENABLED ?? '').trim().toLowerCase()
  )
) {
  const routerEnabled = process.env.PS_ROUTER_ENABLED === 'true';
  const router = psRouter(
    (c) => routePolicyForCall(c) ?? (routerEnabled ? defaultPolicy : undefined)
  );
  app.use('*', (c, next) =>
    routePolicyForCall(c) || routerEnabled ? router(c, next) : next()
  );
} else if (process.env.PS_ROUTER_ENABLED === 'true') {
  app.use('*', psRouter());
}

// Request and token rate limits (#344): the central policy's `rate_limits`
// section, else PS_RATE_LIMITS / PS_RATE_LIMITS_FILE. After psOidc (user
// scope) and the router (the routed model), before budgets (a refused call
// reserves no spend). Without rules it passes every call through untouched.
app.use('*', psRateLimit());

// Spend budgets (#28, opt-in via PS_BUDGETS / PS_BUDGETS_FILE). After the
// router (it reserves the routed model's estimate and downgrades within the
// same policy) and before telemetry (a refused call is not an LLM call).
if (budgetsRequested(process.env)) {
  app.use('*', psBudget());
}

// Reversible pseudonymisation (#350), off by default (central policy
// `pseudonymisation` section or PS_PSEUDONYMISE). After the router and
// budgets, which classify and price the original prompt; before telemetry,
// OTel, hooks and cache, which then see placeholders only (as does the
// provider). Disabled, it only calls next().
app.use('*', psPseudonymise());

// Prompt Shields discovery telemetry (opt-in). Mounted after psRouter so it can
// fold the routing decision (c.get('psRoute')) into requested_model/served_model.
if (process.env.PS_API_KEY) {
  app.use('*', psTelemetry());
}

// OpenTelemetry GenAI spans (semconv 1.40, OTLP/HTTP JSON). Opt-in via
// PS_OTEL_ENDPOINT; prompt/completion content only with PS_OTEL_CAPTURE_CONTENT.
const psOtelConfig = otelConfig();
if (psOtelConfig) {
  if (
    process.env.PS_API_KEY &&
    psOtelConfig.endpoint.includes('/ingest/otel/')
  ) {
    console.warn(
      '[PS OTel] PS_API_KEY telemetry and PS_OTEL_ENDPOINT both send to the ' +
        'Prompt Shields collector: every LLM call is ingested twice. Use one.'
    );
  }
  app.use('*', psOtel(psOtelConfig));
}

// Use hooks middleware for all routes
app.use('*', hooks);

// Cache mounts unconditionally; per-request X-PS-Cache / PS_CACHE_DEFAULT decides HIT vs DISABLED.
app.use('*', memoryCache());

/**
 * Default route when no other route matches.
 * Returns a JSON response with a message and status code 404.
 */
app.notFound((c) => c.json({ message: 'Not Found', ok: false }, 404));

/**
 * Global error handler.
 * If error is instance of HTTPException, returns the custom response.
 * Otherwise, logs the error and returns a JSON response with status code 500.
 */
app.onError((err, c) => {
  logger.error(
    'Global Error Handler: ',
    redactString(err.message),
    redactSecrets(err.cause),
    redactString(err.stack ?? '')
  );
  if (err instanceof HTTPException) {
    return err.getResponse();
  }
  c.status(500);
  return c.json({ status: 'failure', message: err.message });
});

/**
 * POST route for '/v1/messages' in anthropic format
 */
app.post('/v1/messages', requestValidator, messagesHandler);

app.post(
  '/v1/messages/count_tokens',
  requestValidator,
  messagesCountTokensHandler
);

/**
 * POST route for '/v1/chat/completions'.
 * Handles requests by passing them to the chatCompletionsHandler.
 */
app.post('/v1/chat/completions', requestValidator, chatCompletionsHandler);

/**
 * POST route for '/v1/completions'.
 * Handles requests by passing them to the completionsHandler.
 */
app.post('/v1/completions', requestValidator, completionsHandler);

/**
 * POST route for '/v1/embeddings'.
 * Handles requests by passing them to the embeddingsHandler.
 */
app.post('/v1/embeddings', requestValidator, embeddingsHandler);

/**
 * POST route for '/v1/rerank' (Cohere-style request body; ported from
 * Portkey 2.0.0). Supported providers: Cohere, Jina, Voyage, Bedrock.
 */
app.post('/v1/rerank', requestValidator, rerankHandler);

/**
 * POST route for '/v1/images/generations'.
 * Handles requests by passing them to the imageGenerations handler.
 */
app.post('/v1/images/generations', requestValidator, imageGenerationsHandler);

/**
 * POST route for '/v1/images/edits'.
 * Handles requests by passing them to the imageGenerations handler.
 */
app.post('/v1/images/edits', requestValidator, imageEditsHandler);

/**
 * POST route for '/v1/audio/speech'.
 * Handles requests by passing them to the createSpeechHandler.
 */
app.post('/v1/audio/speech', requestValidator, createSpeechHandler);

/**
 * POST route for '/v1/audio/transcriptions'.
 * Handles requests by passing them to the createTranscriptionHandler.
 */
app.post(
  '/v1/audio/transcriptions',
  requestValidator,
  createTranscriptionHandler
);

/**
 * POST route for '/v1/audio/translations'.
 * Handles requests by passing them to the createTranslationHandler.
 */
app.post('/v1/audio/translations', requestValidator, createTranslationHandler);

/**
 * POST route for '/v1/ocr'.
 * Handles requests by passing them to the ocrHandler.
 */
app.post('/v1/ocr', requestValidator, ocrHandler);

// files
app.get('/v1/files', requestValidator, filesHandler('listFiles', 'GET'));
app.get('/v1/files/:id', requestValidator, filesHandler('retrieveFile', 'GET'));
app.get(
  '/v1/files/:id/content',
  requestValidator,
  filesHandler('retrieveFileContent', 'GET')
);
app.post('/v1/files', requestValidator, filesHandler('uploadFile', 'POST'));
app.delete(
  '/v1/files/:id',
  requestValidator,
  filesHandler('deleteFile', 'DELETE')
);

// batches
app.post(
  '/v1/batches',
  requestValidator,
  batchesHandler('createBatch', 'POST')
);
// PS fork (#343): the trailing-slash form creates a batch too (counted and
// checked as one), instead of falling through to the pass-through proxy.
app.post('/v1/batches/', requestValidator, async (c) => {
  // Upstream, as /v1/batches (providers build the path from the URL).
  const url = new URL(c.req.url);
  url.pathname = '/v1/batches';
  const body = await c.req.arrayBuffer();
  c.req.raw = new Request(url.toString(), {
    method: 'POST',
    headers: c.req.raw.headers,
    body,
  });
  return batchesHandler('createBatch', 'POST')(c);
});
app.get(
  '/v1/batches/:id',
  requestValidator,
  batchesHandler('retrieveBatch', 'GET')
);
app.get(
  '/v1/batches/*/output',
  requestValidator,
  batchesHandler('getBatchOutput', 'GET')
);
app.post(
  '/v1/batches/:id/cancel',
  requestValidator,
  batchesHandler('cancelBatch', 'POST')
);
app.get('/v1/batches', requestValidator, batchesHandler('listBatches', 'GET'));

// responses
app.post(
  '/v1/responses',
  requestValidator,
  modelResponsesHandler('createModelResponse', 'POST')
);
// PS fork (#73): cancel and input-token counting (enterprise 2.25.1).
app.post(
  '/v1/responses/input_tokens',
  requestValidator,
  modelResponsesHandler('countResponseInputTokens', 'POST')
);
app.post(
  '/v1/responses/:id/cancel',
  requestValidator,
  modelResponsesHandler('cancelModelResponse', 'POST')
);
app.get(
  '/v1/responses/:id',
  requestValidator,
  modelResponsesHandler('getModelResponse', 'GET')
);
app.delete(
  '/v1/responses/:id',
  requestValidator,
  modelResponsesHandler('deleteModelResponse', 'DELETE')
);
app.get(
  '/v1/responses/:id/input_items',
  requestValidator,
  modelResponsesHandler('listResponseInputItems', 'GET')
);

app.all(
  '/v1/fine_tuning/jobs/:jobId?/:cancel?',
  requestValidator,
  finetuneHandler
);

/**
 * POST route for '/v1/prompts/:id/completions'.
 * Handles portkey prompt completions route
 */
app.post('/v1/prompts/*', requestValidator, (c) => {
  if (c.req.url.endsWith('/v1/chat/completions')) {
    return chatCompletionsHandler(c);
  } else if (c.req.url.endsWith('/v1/completions')) {
    return completionsHandler(c);
  }
  c.status(500);
  return c.json({
    status: 'failure',
    message: 'prompt completions error: Something went wrong',
  });
});

// PS fork (#63): enforcing MCP proxy (Streamable HTTP) to the servers in
// `mcp_servers` (gateway/docs/mcp-proxy.md). Mounted before the /v1 proxy
// catch-alls; GET and DELETE are the 2025-11-25 stream and session end.
app.post('/v1/mcp/:server', mcpHandler);
app.get('/v1/mcp/:server', mcpHandler);
app.delete('/v1/mcp/:server', mcpHandler);

// WebSocket route
if (runtime === 'workerd') {
  app.get('/v1/realtime', realTimeHandler);
}

/**
 * @deprecated
 * Support the /v1 proxy endpoint
 */
app.post('/v1/proxy/*', proxyHandler);

// Support the /v1 proxy endpoint after all defined endpoints so this does not interfere.
app.post('/v1/*', requestValidator, proxyHandler);

// Provider-backed /v1/models, Anthropic-shaped for anthropic-version callers (#79).
// catalogModelsGate answers from the model catalog when no provider is named.
app.get(
  '/v1/models',
  catalogModelsGate,
  requestValidator,
  unifiedModelsHandler
);
// One model, same shape rules. Ids can contain slashes.
app.get(
  '/v1/models/:id{.+}',
  catalogModelsGate,
  requestValidator,
  unifiedModelHandler
);

// Support the /v1 proxy endpoint after all defined endpoints so this does not interfere.
app.get('/v1/:path{(?!realtime).*}', requestValidator, proxyHandler);

app.delete('/v1/*', requestValidator, proxyHandler);

// Export the app
export default app;
