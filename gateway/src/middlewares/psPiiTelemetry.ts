/**
 * PS fork (#351): the opt-in extended PII detector (router/piiExtended.ts)
 * as a telemetry signal. Off by default; PS_TELEMETRY_PII_EXTENDED=true
 * turns it on (with telemetry, PS_API_KEY).
 *
 * psPiiTelemetry, mounted before psGuardrails and psPseudonymise, keeps the
 * request text as the caller sent it (the strings guardrails scan, see
 * router/pii.ts mapRequestText), so redaction and pseudonymisation further
 * down do not hide what the prompt held. ps-telemetry runs the detector on
 * it after the response has gone to the client and reports
 * `detected_pii_extended`: {category: number of request text parts the
 * category was found in}. Category names and counts only: matched text is
 * never returned, logged or stored, and the kept text is dropped with the
 * request.
 *
 * A signal only: nothing here blocks, routes, redacts or changes the call.
 * These categories must not be used to block traffic until security signs
 * off their thresholds (#35).
 */
import { detectPiiCategoriesExtended } from './router/piiExtended';
import { mapRequestText } from './router/pii';
import { isMcpProxyPath } from '../mcp/paths';
import { FEEDBACK_PATH } from './psFeedback';

/** Context key of the kept request text parts. */
export const PII_EXTENDED_TEXT_KEY = 'psPiiExtendedText';

/**
 * At most this many characters of request text are scanned (the first
 * ones, in request order). The detector is linear in its input and runs on
 * the event loop after the response: measured p50 about 2-3 ms at this
 * size, p95 about 10 ms (100 000 characters: p50 about 10 ms). A typical
 * 2 000-character prompt: p50 0.15 ms, p95 0.3 ms.
 */
export const PII_EXTENDED_MAX_CHARS = 32_000;

const TRUE = new Set(['true', '1', 'yes']);

/** PS_TELEMETRY_PII_EXTENDED: off unless set to true / 1 / yes. */
export function piiExtendedEnabled(
  env: Record<string, string | undefined> = process.env
): boolean {
  return TRUE.has((env.PS_TELEMETRY_PII_EXTENDED ?? '').trim().toLowerCase());
}

/**
 * The request text parts of a JSON body (the strings mapRequestText visits,
 * unchanged), cut to `maxChars` characters in all.
 */
export function requestTextParts(
  body: unknown,
  maxChars = PII_EXTENDED_MAX_CHARS
): string[] {
  const parts: string[] = [];
  let left = maxChars;
  mapRequestText(body, (text) => {
    if (left > 0 && text) {
      parts.push(text.length > left ? text.slice(0, left) : text);
      left -= text.length;
    }
    return text;
  });
  return parts;
}

/**
 * {category: number of parts it was found in}, or undefined when the
 * detector found nothing. Categories only, never the text.
 */
export function piiExtendedCounts(
  parts: readonly string[]
): Record<string, number> | undefined {
  const counts: Record<string, number> = {};
  for (const part of parts)
    for (const category of detectPiiCategoriesExtended(part))
      counts[category] = (counts[category] ?? 0) + 1;
  return Object.keys(counts).length ? counts : undefined;
}

/**
 * Keeps the request text of a JSON POST for ps-telemetry. Never fails the
 * call: a body that is not JSON is left to the handler, unscanned.
 */
export function psPiiTelemetry() {
  return async (c: any, next: any) => {
    if (
      c.req.method === 'POST' &&
      !isMcpProxyPath(c.req.path) &&
      c.req.path !== FEEDBACK_PATH &&
      (c.req.header('content-type') || '')
        .toLowerCase()
        .includes('application/json')
    ) {
      try {
        const parts = requestTextParts(await c.req.json());
        if (parts.length) c.set(PII_EXTENDED_TEXT_KEY, parts);
      } catch {
        /* not JSON: the handler rejects it */
      }
    }
    return next();
  };
}

/**
 * The call's `detected_pii_extended`, computed on a later macrotask so the
 * detector never runs before the response is returned. Undefined when
 * psPiiTelemetry kept no text or nothing was found; never rejects.
 */
export function piiExtendedLater(
  c: any
): Promise<Record<string, number> | undefined> {
  const parts = c.get(PII_EXTENDED_TEXT_KEY) as string[] | undefined;
  if (!Array.isArray(parts) || !parts.length) return Promise.resolve(undefined);
  return new Promise((resolve) => {
    setTimeout(() => {
      try {
        resolve(piiExtendedCounts(parts));
      } catch {
        resolve(undefined);
      }
    }, 0);
  });
}
