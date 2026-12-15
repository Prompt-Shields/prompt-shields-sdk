/**
 * PS fork (#343): security events for virtual-key object isolation
 * refusals (./objects.ts, ./buckets.ts). Each refusal is reported as a
 * `policy.denied` event (reason `virtual_key_isolation`, see
 * ../psSecurityEvents reportVirtualKeyIsolation) with the refusal's reason,
 * the virtual key id and, when one object was refused and
 * PS_USER_HASH_SALT is set, an HMAC of the object id. Never the object id,
 * a storage URI, a bucket name or a body.
 *
 * These refusals run before psRateLimit, so the key's own rate limits do
 * not bound them: reportVirtualKeyIsolation limits each key to
 * ISOLATION_EVENTS_PER_WINDOW events per ISOLATION_WINDOW_MS and drops
 * repeats of one (key, reason, status, object) within ISOLATION_DEDUPE_MS
 * (bounded maps; drops counted), so a flood cannot push other security
 * events out of the writer queue.
 */
import type { Context } from 'hono';
import { reportVirtualKeyIsolation } from '../psSecurityEvents';
import type { VirtualKeyIsolationReason } from '../psSecurityEvents/schema';
import { virtualKeyOfContext } from './index';

/** The error codes the isolation answers with, and their event reason. */
export const ISOLATION_CODE_REASONS: Record<string, VirtualKeyIsolationReason> =
  {
    virtual_key_object_not_found: 'object_not_found',
    virtual_key_object_prefix_not_allowed: 'prefix_not_allowed',
    virtual_key_object_route_not_allowed: 'route_not_allowed',
    virtual_key_object_path_invalid: 'path_invalid',
    virtual_key_object_name_not_allowed: 'name_not_allowed',
    virtual_key_object_content_type_not_allowed: 'content_type_not_allowed',
    virtual_key_storage_bucket_not_allowed: 'bucket_not_allowed',
  };

/**
 * Reports one refusal by its error code (codes not in
 * ISOLATION_CODE_REASONS are ignored). Fire and forget: never throws.
 */
export function isolationRefused(
  c: Context,
  code: string,
  status: 400 | 403 | 404,
  objectId?: string
): void {
  const reason = ISOLATION_CODE_REASONS[code];
  if (!reason) return;
  try {
    void reportVirtualKeyIsolation(c, reason, status, {
      virtualKeyId: virtualKeyOfContext(c)?.virtualKey.id,
      objectId,
    });
  } catch {
    /* best-effort */
  }
}
