/**
 * PS fork (#343): credential pool selection and health for virtual keys.
 *
 * A virtual key's pool holds several inference credentials, possibly for
 * several providers. For one call, the credentials of the target's provider
 * are tried in an order set by the key's strategy:
 *
 *   round_robin             a per (virtual key, provider) counter rotates
 *                           the starting credential on every call
 *   least_recently_limited  credentials never answered 429 first (pool
 *                           order), then the one limited longest ago
 *
 * In both, a credential that answered 401 or 403 within UNHEALTHY_MS is
 * moved to the end (tried only when every other credential failed too), so
 * a revoked or wrong provider key stops taking traffic without being
 * dropped for good. State is bounded (MAX_ENTRIES, least recently used
 * evicted) and keyed by credential id: it never holds a key.
 *
 * Shared health (#343): with a SharedPoolHealth (./sharedHealth.ts: Redis,
 * set up by ./loader.ts when the gateway already has a Redis for rate
 * limits or budgets), marks are also written there and every replica reads
 * them (`sync`, at most once per SYNC_MS per credential), so a credential
 * one replica saw rejected or limited moves down the order on all of them.
 * The shared store holds the 401/403 mark for UNHEALTHY_MS and the 429
 * time for LIMITED_TTL_MS; a success on any replica clears the 401/403
 * mark. Store errors are logged and skipped for SHARED_RETRY_MS: each
 * replica then goes on with its own marks. Without one, state is per
 * process (per isolate on edge runtimes).
 */

export const ROUND_ROBIN = 'round_robin';
export const LEAST_RECENTLY_LIMITED = 'least_recently_limited';
export const UNHEALTHY_MS = 5 * 60_000;
export const MAX_ENTRIES = 10_000;
/** How long a replica trusts what it last read from the shared store. */
export const SYNC_MS = 1_000;
/** How long the shared store keeps a 429 time. */
export const LIMITED_TTL_MS = 60 * 60_000;
/** After a shared store error, how long to use local marks only. */
export const SHARED_RETRY_MS = 5_000;

/** One decrypted credential of a resolved virtual key. */
export interface PoolCredential {
  id: string;
  provider: string;
  label?: string;
  key_fingerprint: string;
  api_key: string;
}

export interface Health {
  limitedAt?: number;
  unhealthyAt?: number;
}

/** Credential health shared between replicas (./sharedHealth.ts). */
export interface SharedPoolHealth {
  readonly kind: string;
  /** What the store holds for these credentials (absent: nothing). */
  read(credentialIds: string[]): Promise<Map<string, Health>>;
  markLimited(credentialId: string, at: number): Promise<void>;
  markUnhealthy(credentialId: string, at: number): Promise<void>;
  clearUnhealthy(credentialId: string): Promise<void>;
}

/**
 * Same rule as the collector (collector/virtual_keys.py model_allowed,
 * Python fnmatchcase): `*` any run of characters, `?` one character,
 * `[...]` a set (`[!...]` negated); everything else literal. `undefined`
 * or `null` patterns allow every model.
 */
export function modelAllowed(
  patterns: string[] | null | undefined,
  model: string
): boolean {
  if (patterns === null || patterns === undefined) return true;
  return patterns.some((p) => globToRegExp(p).test(model));
}

const globCache = new Map<string, RegExp>();

export function globToRegExp(glob: string): RegExp {
  const cached = globCache.get(glob);
  if (cached) return cached;
  let out = '';
  for (let i = 0; i < glob.length; i++) {
    const ch = glob[i];
    if (ch === '*') out += '[\\s\\S]*';
    else if (ch === '?') out += '[\\s\\S]';
    else if (ch === '[') {
      const end = glob.indexOf(']', i + 2);
      if (end === -1) {
        out += '\\[';
        continue;
      }
      let body = glob.slice(i + 1, end);
      const negate = body.startsWith('!');
      if (negate) body = body.slice(1);
      body = body.replace(/\\/g, '\\\\').replace(/\^/g, '\\^');
      out += `[${negate ? '^' : ''}${body}]`;
      i = end;
    } else out += ch.replace(/[.+^${}()|\\\/\]-]/g, '\\$&');
  }
  const re = new RegExp(`^${out}$`);
  if (globCache.size > 1000) globCache.clear();
  globCache.set(glob, re);
  return re;
}

export class PoolState {
  private health = new Map<string, Health>();
  private counters = new Map<string, number>();
  private syncedAt = new Map<string, number>();
  private shared: SharedPoolHealth | undefined;
  private skipSharedUntil = 0;

  constructor(private readonly now: () => number = Date.now) {}

  /** Share marks through `shared` (undefined: per process again). */
  setShared(shared: SharedPoolHealth | undefined): void {
    this.shared = shared;
    this.syncedAt.clear();
    this.skipSharedUntil = 0;
  }

  get sharedKind(): string {
    return this.shared?.kind ?? 'memory';
  }

  private sharedStore(): SharedPoolHealth | undefined {
    return this.shared && this.now() >= this.skipSharedUntil
      ? this.shared
      : undefined;
  }

  private sharedFailed(op: string, err: unknown): void {
    this.skipSharedUntil = this.now() + SHARED_RETRY_MS;
    console.warn(
      `[PS virtual keys] shared pool health ${op} failed: ${String(
        (err as Error)?.message ?? err
      ).slice(0, 200)}`
    );
  }

  private async write(op: string, fn: (s: SharedPoolHealth) => Promise<void>) {
    const shared = this.sharedStore();
    if (!shared) return;
    try {
      await fn(shared);
    } catch (err) {
      this.sharedFailed(op, err);
    }
  }

  /**
   * Reads the shared marks of these credentials (those not read within
   * SYNC_MS) into this replica's state: the store's 401/403 mark replaces
   * the local one (a success elsewhere clears it), and the later 429 time
   * wins. A no-op without a shared store or while it is being skipped.
   */
  async sync(credentialIds: string[]): Promise<void> {
    const shared = this.sharedStore();
    if (!shared) return;
    const now = this.now();
    const stale = credentialIds.filter(
      (id) => now - (this.syncedAt.get(id) ?? -Infinity) >= SYNC_MS
    );
    if (!stale.length) return;
    let remote: Map<string, Health>;
    try {
      remote = await shared.read(stale);
    } catch (err) {
      this.sharedFailed('read', err);
      return;
    }
    for (const id of stale) {
      const r = remote.get(id) ?? {};
      const local = this.health.get(id) ?? {};
      const limitedAt = Math.max(
        local.limitedAt ?? -Infinity,
        r.limitedAt ?? -Infinity
      );
      const merged: Health = {};
      if (Number.isFinite(limitedAt)) merged.limitedAt = limitedAt;
      if (r.unhealthyAt !== undefined) merged.unhealthyAt = r.unhealthyAt;
      this.touch(this.health, id, merged);
      this.touch(this.syncedAt, id, now);
    }
  }

  private touch<V>(map: Map<string, V>, key: string, value: V): void {
    map.delete(key);
    map.set(key, value);
    if (map.size > MAX_ENTRIES) {
      const oldest = map.keys().next().value;
      if (oldest !== undefined) map.delete(oldest);
    }
  }

  /** Records a 429 here and, when shared, in the shared store. */
  markLimited(credentialId: string): Promise<void> {
    const h = { ...(this.health.get(credentialId) ?? {}) };
    const at = this.now();
    h.limitedAt = at;
    this.touch(this.health, credentialId, h);
    return this.write('write', (s) => s.markLimited(credentialId, at));
  }

  /** Records a 401/403 here and, when shared, in the shared store. */
  markUnhealthy(credentialId: string): Promise<void> {
    const h = { ...(this.health.get(credentialId) ?? {}) };
    const at = this.now();
    h.unhealthyAt = at;
    this.touch(this.health, credentialId, h);
    return this.write('write', (s) => s.markUnhealthy(credentialId, at));
  }

  /** A success: clears a 401/403 mark here and in the shared store. */
  markHealthy(credentialId: string): Promise<void> {
    const h = this.health.get(credentialId);
    if (h?.unhealthyAt === undefined) return Promise.resolve();
    const next: Health = {};
    if (h.limitedAt !== undefined) next.limitedAt = h.limitedAt;
    this.touch(this.health, credentialId, next);
    return this.write('write', (s) => s.clearUnhealthy(credentialId));
  }

  isUnhealthy(credentialId: string): boolean {
    const at = this.health.get(credentialId)?.unhealthyAt;
    return at !== undefined && this.now() - at < UNHEALTHY_MS;
  }

  /**
   * The provider's credentials in the order to try them for one call.
   * Advances the round-robin counter unless `advance` is false (a peek).
   */
  order(
    virtualKeyId: string,
    strategy: string,
    provider: string,
    credentials: PoolCredential[],
    advance = true
  ): PoolCredential[] {
    const mine = credentials.filter((c) => c.provider === provider);
    if (mine.length <= 1) return mine;
    let ordered: PoolCredential[];
    if (strategy === LEAST_RECENTLY_LIMITED) {
      const at = (c: PoolCredential) =>
        this.health.get(c.id)?.limitedAt ?? -Infinity;
      // Array.prototype.sort is stable: ties keep pool order.
      ordered = [...mine].sort((a, b) => at(a) - at(b));
    } else {
      const key = `${virtualKeyId}\n${provider}`;
      const n = this.counters.get(key) ?? 0;
      if (advance) this.touch(this.counters, key, (n + 1) % 1_000_000);
      const start = n % mine.length;
      ordered = [...mine.slice(start), ...mine.slice(0, start)];
    }
    const healthy = ordered.filter((c) => !this.isUnhealthy(c.id));
    const unhealthy = ordered.filter((c) => this.isUnhealthy(c.id));
    return [...healthy, ...unhealthy];
  }

  reset(): void {
    this.health.clear();
    this.counters.clear();
    this.syncedAt.clear();
    this.skipSharedUntil = 0;
  }
}

export const poolState = new PoolState();
