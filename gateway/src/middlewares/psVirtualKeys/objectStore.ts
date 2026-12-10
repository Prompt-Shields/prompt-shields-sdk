/**
 * PS fork (#343): the collector client for provider object ownership
 * (see ./objects.ts for what is enforced).
 *
 * Owners live in the collector (`virtual_key_objects`, migration 081), not
 * in Redis: an owner record must outlive the object (files are kept until
 * deleted), must be the same for every replica, and losing one locks the
 * owner out (fail closed), so it needs durable storage. Pool health
 * (./sharedHealth.ts) is advisory and can live in Redis; ownership cannot.
 *
 *   POST ${PS_COLLECTOR_URL}/api/v1/virtual-keys/objects
 *        {virtual_key_id, objects: [{object_id, object_type, provider?,
 *        credential_id?}]} -> {owners: {object_id: key id}}
 *   POST ${PS_COLLECTOR_URL}/api/v1/virtual-keys/objects/lookup
 *        {object_ids: [...]} -> {owners: {...}}  (unknown ids left out)
 *
 * Both with the resolution ingest key (PS_VIRTUAL_KEYS_API_KEY, else
 * PS_API_KEY; scope `virtual-keys:resolve`), on the same URL rules as the
 * resolution (./resolver.ts). The collector derives the tenant from that key.
 *
 * Cache (per replica): a known owner for OWNER_TTL_MS (an owner only
 * changes by an admin reassignment or the key's deletion, so another
 * replica may keep the old owner that long); an unknown id for
 * UNKNOWN_TTL_MS (a lookup storm on made-up ids does not reach the
 * collector every time; a record made on this replica clears it at once).
 * A failed lookup throws: the caller fails closed (503).
 */
import { upstreamFetch } from '../../utils/fetch';
import type { VirtualKeySettings } from './resolver';

export const OWNER_TTL_MS = 60_000;
export const UNKNOWN_TTL_MS = 5_000;
export const MAX_IDS_PER_CALL = 500;
export const MAX_CACHE_ENTRIES = 50_000;
export const REQUEST_TIMEOUT_MS = 5_000;
/** Same rule as the collector (collector/virtual_keys.py OBJECT_ID_RE). */
export const OBJECT_ID = /^[\x21-\x7e]{1,512}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export interface ObjectRecord {
  object_id: string;
  object_type: string;
  provider?: string;
  credential_id?: string;
}

export class OwnershipUnavailable extends Error {}

type Fetch = (url: string, init: RequestInit) => Promise<Response>;

export function objectsUrl(settings: VirtualKeySettings): string {
  return (settings.url ?? '').replace(/\/resolve$/, '/objects');
}

export class ObjectOwnerStore {
  private cache = new Map<string, { until: number; owner: string | null }>();

  constructor(
    private readonly fetchFn: Fetch = upstreamFetch,
    private readonly now: () => number = Date.now
  ) {}

  /**
   * The owner (virtual key id) of each id the collector knows; unknown ids
   * are left out. Throws OwnershipUnavailable when the collector cannot
   * answer.
   */
  async owners(
    settings: VirtualKeySettings,
    ids: string[]
  ): Promise<Map<string, string>> {
    const base = objectsUrl(settings);
    const out = new Map<string, string>();
    const missing: string[] = [];
    const now = this.now();
    for (const id of new Set(ids)) {
      if (!OBJECT_ID.test(id)) continue; // never recorded: unknown
      const hit = this.cache.get(`${base}\n${id}`);
      if (hit && hit.until > now) {
        if (hit.owner) out.set(id, hit.owner);
        continue;
      }
      missing.push(id);
    }
    for (let i = 0; i < missing.length; i += MAX_IDS_PER_CALL) {
      const chunk = missing.slice(i, i + MAX_IDS_PER_CALL);
      const found = await this.post(`${base}/lookup`, settings, {
        object_ids: chunk,
      });
      for (const id of chunk) {
        const owner = found[id] ?? null;
        this.remember(base, id, owner);
        if (owner) out.set(id, owner);
      }
    }
    return out;
  }

  /**
   * Records `keyId` as the owner of objects that have none. Returns every
   * object's owner after the write (another key's when it already owned
   * one). Retries `attempts` times; throws OwnershipUnavailable after.
   */
  async record(
    settings: VirtualKeySettings,
    keyId: string,
    objects: ObjectRecord[],
    attempts = 3
  ): Promise<Map<string, string>> {
    const base = objectsUrl(settings);
    const valid = objects
      .filter((o) => OBJECT_ID.test(o.object_id))
      .map((o) => ({
        object_id: o.object_id,
        object_type: o.object_type,
        ...(o.provider ? { provider: o.provider.toLowerCase() } : {}),
        ...(o.credential_id && UUID.test(o.credential_id)
          ? { credential_id: o.credential_id }
          : {}),
      }));
    const out = new Map<string, string>();
    for (let i = 0; i < valid.length; i += MAX_IDS_PER_CALL) {
      const chunk = valid.slice(i, i + MAX_IDS_PER_CALL);
      let found: Record<string, string> | undefined;
      for (let attempt = 1; ; attempt++) {
        try {
          found = await this.post(base, settings, {
            virtual_key_id: keyId,
            objects: chunk,
          });
          break;
        } catch (e) {
          if (attempt >= attempts) throw e;
          await new Promise((r) => setTimeout(r, 100 * 2 ** attempt));
        }
      }
      for (const o of chunk) {
        const owner = found[o.object_id] ?? null;
        this.remember(base, o.object_id, owner);
        if (owner) out.set(o.object_id, owner);
      }
    }
    return out;
  }

  private remember(base: string, id: string, owner: string | null): void {
    const key = `${base}\n${id}`;
    this.cache.delete(key);
    this.cache.set(key, {
      until: this.now() + (owner ? OWNER_TTL_MS : UNKNOWN_TTL_MS),
      owner,
    });
    if (this.cache.size > MAX_CACHE_ENTRIES) {
      const oldest = this.cache.keys().next().value;
      if (oldest !== undefined) this.cache.delete(oldest);
    }
  }

  private async post(
    url: string,
    settings: VirtualKeySettings,
    body: unknown
  ): Promise<Record<string, string>> {
    let resp: Response;
    try {
      resp = await this.fetchFn(url, {
        method: 'POST',
        headers: {
          authorization: `Bearer ${settings.apiKey}`,
          'content-type': 'application/json',
          accept: 'application/json',
        },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      });
    } catch (e: any) {
      throw new OwnershipUnavailable(
        e?.name === 'TimeoutError' || e?.name === 'AbortError'
          ? 'timeout'
          : 'unreachable'
      );
    }
    if (!resp.ok) {
      await resp.body?.cancel().catch(() => undefined);
      throw new OwnershipUnavailable(`collector answered ${resp.status}`);
    }
    let parsed: any;
    try {
      parsed = await resp.json();
    } catch {
      throw new OwnershipUnavailable('malformed answer');
    }
    const owners = parsed?.owners;
    if (!owners || typeof owners !== 'object' || Array.isArray(owners))
      throw new OwnershipUnavailable('malformed answer');
    const out: Record<string, string> = {};
    for (const [id, owner] of Object.entries(owners))
      if (typeof owner === 'string' && owner) out[id] = owner;
    return out;
  }

  clear(): void {
    this.cache.clear();
  }
}

export const defaultObjectStore = new ObjectOwnerStore();
