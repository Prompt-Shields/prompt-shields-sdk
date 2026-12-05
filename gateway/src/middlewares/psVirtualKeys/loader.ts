/**
 * PS fork (#343): Node startup for virtual keys (kept out of ./index.ts so
 * edge bundles never import ioredis). With PS_VIRTUAL_KEYS_ENABLED and a
 * Redis the gateway already uses (PS_VIRTUAL_KEYS_REDIS_URL, else
 * PS_RATELIMIT_REDIS_URL, else PS_BUDGET_REDIS_URL, else
 * REDIS_CONNECTION_STRING), pool credential health is shared between
 * replicas (./sharedHealth.ts); otherwise each replica keeps its own.
 */
import { poolState, PoolState } from './pool';
import { RedisPoolHealth } from './sharedHealth';

const isTrue = (v?: string) =>
  ['true', '1', 'yes'].includes((v ?? '').trim().toLowerCase());

export function sharedHealthRedisUrl(
  env: Record<string, string | undefined>
): string | undefined {
  return (
    env.PS_VIRTUAL_KEYS_REDIS_URL ||
    env.PS_RATELIMIT_REDIS_URL ||
    env.PS_BUDGET_REDIS_URL ||
    env.REDIS_CONNECTION_STRING ||
    undefined
  );
}

export async function loadVirtualKeysFromEnv(
  env: Record<string, string | undefined> = process.env,
  state: PoolState = poolState
): Promise<{ poolHealth: 'redis' | 'memory' } | undefined> {
  if (!isTrue(env.PS_VIRTUAL_KEYS_ENABLED)) return undefined;
  const url = sharedHealthRedisUrl(env);
  if (!url) {
    state.setShared(undefined);
    return { poolHealth: 'memory' };
  }
  const { default: Redis } = await import('ioredis');
  const timeout = Number(env.PS_VIRTUAL_KEYS_REDIS_TIMEOUT_MS) || 250;
  const client = new Redis(url, {
    // Fail fast: health is advisory; a slow Redis must not hold the call.
    commandTimeout: timeout,
    connectTimeout: Math.max(timeout, 1000),
    maxRetriesPerRequest: 1,
    enableOfflineQueue: true,
  });
  client.on('error', (err) =>
    console.warn('[PS virtual keys] Redis error:', err?.message)
  );
  state.setShared(new RedisPoolHealth(client as any));
  return { poolHealth: 'redis' };
}
