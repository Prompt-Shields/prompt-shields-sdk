/**
 * PS fork (#343): pool credential health shared between gateway replicas
 * through Redis (see ./pool.ts, "Shared health").
 *
 * Two keys per credential, both under one Redis Cluster hash tag so a read
 * is one MGET:
 *
 *   ps:vk:health:v1:{ps-vk-health}:<credential id>:u   401/403 time (ms),
 *                                                      expires after
 *                                                      UNHEALTHY_MS
 *   ps:vk:health:v1:{ps-vk-health}:<credential id>:l   429 time (ms),
 *                                                      expires after
 *                                                      LIMITED_TTL_MS
 *
 * Credential ids only (UUIDs from the collector's vault): never a key, a
 * fingerprint or a tenant name.
 */
import { Health, LIMITED_TTL_MS, SharedPoolHealth, UNHEALTHY_MS } from './pool';

export const HEALTH_KEY_PREFIX = 'ps:vk:health:v1:{ps-vk-health}';

/** The ioredis calls this store makes. */
export interface HealthRedisClient {
  mget(...keys: string[]): Promise<(string | null)[]>;
  set(key: string, value: string, mode: 'PX', ms: number): Promise<unknown>;
  del(...keys: string[]): Promise<unknown>;
}

const CREDENTIAL_ID = /^[A-Za-z0-9_.:-]{1,128}$/;

export const healthKey = (credentialId: string, kind: 'u' | 'l') =>
  `${HEALTH_KEY_PREFIX}:${credentialId}:${kind}`;

const time = (v: string | null | undefined): number | undefined => {
  if (v === null || v === undefined) return undefined;
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : undefined;
};

export class RedisPoolHealth implements SharedPoolHealth {
  readonly kind = 'redis';

  constructor(private readonly client: HealthRedisClient) {}

  async read(credentialIds: string[]): Promise<Map<string, Health>> {
    const ids = credentialIds.filter((id) => CREDENTIAL_ID.test(id));
    const out = new Map<string, Health>();
    if (!ids.length) return out;
    const values = await this.client.mget(
      ...ids.flatMap((id) => [healthKey(id, 'u'), healthKey(id, 'l')])
    );
    ids.forEach((id, i) => {
      const h: Health = {};
      const unhealthyAt = time(values[2 * i]);
      const limitedAt = time(values[2 * i + 1]);
      if (unhealthyAt !== undefined) h.unhealthyAt = unhealthyAt;
      if (limitedAt !== undefined) h.limitedAt = limitedAt;
      out.set(id, h);
    });
    return out;
  }

  async markLimited(credentialId: string, at: number): Promise<void> {
    if (!CREDENTIAL_ID.test(credentialId)) return;
    await this.client.set(
      healthKey(credentialId, 'l'),
      String(at),
      'PX',
      LIMITED_TTL_MS
    );
  }

  async markUnhealthy(credentialId: string, at: number): Promise<void> {
    if (!CREDENTIAL_ID.test(credentialId)) return;
    await this.client.set(
      healthKey(credentialId, 'u'),
      String(at),
      'PX',
      UNHEALTHY_MS
    );
  }

  async clearUnhealthy(credentialId: string): Promise<void> {
    if (!CREDENTIAL_ID.test(credentialId)) return;
    await this.client.del(healthKey(credentialId, 'u'));
  }
}
