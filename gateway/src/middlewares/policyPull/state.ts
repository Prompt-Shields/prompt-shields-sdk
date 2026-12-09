/**
 * PS fork (#340): the central policy pulled from the collector.
 *
 * The collector compiles a tenant's governance policies into one
 * `ps-policy-bundle.v1` document (packages/collector/collector/policy_doc.py,
 * docs/guides/central-policy.mdx). The Node puller (./puller.ts) fetches it,
 * parses it here and makes it active; request handlers read it through the
 * accessors below, so edge bundles never import the puller.
 *
 * Parsing is all or nothing: a bundle with any section this gateway
 * enforces that does not validate (a bad route-policy.v1 document, a bad
 * access section, an unknown version of a known section) is refused as a
 * whole, and the puller keeps the last good policy. Sections this gateway
 * does not enforce (added for other components) are ignored.
 *
 * Enforced sections, from the bundle's tenant-wide effective policy:
 *   - `route` v1: the router's route policy; replaces PS_ROUTE_POLICY_FILE.
 *   - `access` v1: the OIDC group policy; replaces PS_OIDC_POLICY (needs
 *     PS_OIDC_ENABLED).
 *   - `pseudonymisation` v1 (#350): reversible pseudonymisation of model
 *     calls; replaces PS_PSEUDONYMISE* (psPseudonymise/config.ts).
 *   - `budgets` v1: spend budgets (budget.v1 budgets, #29); replace the
 *     budgets and on_store_error of PS_BUDGETS / PS_BUDGETS_FILE (the
 *     namespace and store stay the gateway's, ../psBudget/runtime.ts).
 *   - `prices` v1 (#348): negotiated model prices (./prices.ts), applied to
 *     telemetry cost and ps_gateway_cost_usd_total.
 *   - `rate_limits` v1 (#344): request and token rate limits; replaces
 *     PS_RATE_LIMITS / PS_RATE_LIMITS_FILE (../psRateLimit).
 *   - `guardrails` v1 (#349): checks the gateway runs on every model call
 *     (../psGuardrails).
 * Also, outside the sections, the bundle's top-level `payload_logging`
 * (#352): the tenant's payload logging setting, present only while it is
 * not off (../psPayloadLogging), and `payload_logging_projects`: projects'
 * own settings, applied to calls whose credential binds them to the project
 * (centralPayloadLoggingFor). Malformed, either refuses the bundle like a
 * bad section.
 * A section the central policy does not have falls back to the local
 * setting. Team and project entries are validated (so a bad one never
 * becomes active later). Their `rate_limits`, `guardrails` and `budgets`
 * sections are applied, to calls that name the team or project in
 * X-PS-Team / X-PS-Project (set from the key's binding on a virtual-key
 * call, #343), and only on top of the tenant's (a header can add limits,
 * guardrails or budgets, never remove one). Their `route` and `access`
 * sections are not: each replaces the tenant's whole, so a caller-declared
 * header could pick a laxer one. Their `pseudonymisation` sections (#350)
 * add to the tenant's (combinePseudonymisation: they can turn it on or widen
 * it, never off), for calls that name the team or project the same way
 * (centralPseudonymisationFor). `prices` is tenant-only (the collector
 * refuses it in team and project policies).
 * Telemetry's `policy_version` is the effective version of the most
 * specific team or project the call names (centralPolicyVersionFor).
 */
import { parsePolicy, OidcPolicy } from '../psOidc/config';
import { CentralBudgets, parseBudgetsSection } from '../psBudget/config';
import { loadedRoutePolicy, parseRoutePolicyDoc } from '../router/policyDoc';
import { RoutePolicy } from '../router/types';
import {
  combinePseudonymisation,
  parsePseudonymisationSection,
  PseudonymisationSettings,
} from '../psPseudonymise/config';
import {
  atLevel,
  combineSections,
  GuardrailsSection,
  parseGuardrailsSection,
} from '../psGuardrails/config';
import { PriceBook, parsePricesSection } from './prices';
import { parseRateLimitSection, RateLimitConfig } from '../psRateLimit/config';
import {
  parsePayloadLoggingSetting,
  parseProjectPayloadLogging,
  PayloadLoggingSetting,
} from '../psPayloadLogging/config';

export const BUNDLE_SCHEMA = 'ps-policy-bundle.v1';

/** Section name -> versions this gateway can enforce. */
export const ENFORCED_SECTIONS: Record<string, number[]> = {
  route: [1],
  access: [1],
  pseudonymisation: [1],
  budgets: [1],
  guardrails: [1],
  prices: [1],
  rate_limits: [1],
};

/**
 * Names the collector may list in an effective policy's `required` that are
 * not section names: `pseudonymisation_scoped` (#350), a team's or project's
 * own `pseudonymisation` section, which this gateway applies
 * (centralPseudonymisationFor). Older gateways refuse such a bundle.
 */
export const REQUIRED_CAPABILITIES = new Set(['pseudonymisation_scoped']);

export class PolicyBundleError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'PolicyBundleError';
  }
}

/** A `rate_limits` section with its canonical JSON (to tell inherited ones apart). */
export interface RateLimitLayer {
  config: RateLimitConfig;
  canon: string;
}

export interface CentralRateLimits {
  tenant?: RateLimitLayer;
  /** Team id -> its name and effective `rate_limits` section. */
  teams: Record<string, { name?: string; layer?: RateLimitLayer }>;
  /** Project id -> its name, team and effective `rate_limits` section. */
  projects: Record<
    string,
    { name?: string; teamId?: string; layer?: RateLimitLayer }
  >;
}

/** A `budgets` section with its canonical JSON (to tell inherited ones apart). */
export interface BudgetsLayer {
  section: CentralBudgets;
  canon: string;
}

/** A team's or project's entry in the bundle. */
export interface PolicyEntry {
  name?: string;
  /** A project's team. */
  teamId?: string;
  /** Its effective version (`default@3+team-eu@2`). */
  version?: string;
  /** Its effective `budgets` section, if any. */
  budgets?: BudgetsLayer;
  /**
   * Its effective `route` section (sensitivity, data policy), if any:
   * applied only to calls whose team or project comes from the caller's
   * credential (a virtual key's binding), never from a header (#349).
   */
  route?: RoutePolicy;
}

export interface CentralPolicy {
  /** The tenant-wide effective policy's version (`default@3`), if any. */
  version?: string;
  /** The bundle's ETag, sent back as If-None-Match. */
  etag?: string;
  route?: RoutePolicy;
  access?: OidcPolicy;
  pseudonymisation?: PseudonymisationSettings;
  budgets?: CentralBudgets;
  /** The tenant-wide guardrails (#349). */
  guardrails?: GuardrailsSection;
  /** Team guardrails (the tenant's included) by team id and by team name. */
  teamGuardrails?: Map<string, GuardrailsSection>;
  /** Project guardrails (its team's included) by project id and name. */
  projectGuardrails?: Map<string, GuardrailsSection>;
  /** Team `pseudonymisation` sections (effective) by team id and name. */
  teamPseudonymisation?: Map<string, PseudonymisationSettings>;
  /** Project `pseudonymisation` sections (effective) by project id and name. */
  projectPseudonymisation?: Map<string, PseudonymisationSettings>;
  prices?: PriceBook;
  /** `rate_limits` of the tenant, its teams and projects. */
  rateLimits?: CentralRateLimits;
  /** The tenant's payload logging setting (#352), absent while off. */
  payloadLogging?: PayloadLoggingSetting;
  /**
   * Projects' own payload logging settings (#352), by project id; null for
   * a project that logs nothing. Applied only to credential-bound projects.
   */
  projectPayloadLogging?: Record<string, PayloadLoggingSetting | null>;
  /** Team id -> its entry (name, effective version, budgets). */
  teamEntries?: Record<string, PolicyEntry>;
  /** Project id -> its entry (name, team, effective version, budgets). */
  projectEntries?: Record<string, PolicyEntry>;
  /** The tenant's `budgets` section with its canonical JSON. */
  tenantBudgets?: BudgetsLayer;
  /** Sections present but not enforced by this gateway. */
  ignored: string[];
  teams: number;
  projects: number;
}

const isObject = (v: unknown): v is Record<string, any> =>
  !!v && typeof v === 'object' && !Array.isArray(v);

interface ParsedSections {
  route?: RoutePolicy;
  access?: OidcPolicy;
  pseudonymisation?: PseudonymisationSettings;
  budgets?: BudgetsLayer;
  guardrails?: GuardrailsSection;
  prices?: PriceBook;
  rateLimits?: RateLimitLayer;
  ignored: string[];
}

/** Key-sorted JSON, so equal sections compare equal. */
function canonical(v: unknown): string {
  if (Array.isArray(v)) return `[${v.map(canonical).join(',')}]`;
  if (isObject(v))
    return `{${Object.keys(v)
      .sort()
      .map((k) => `${JSON.stringify(k)}:${canonical(v[k])}`)
      .join(',')}}`;
  return JSON.stringify(v);
}

function parseEffective(at: string, raw: unknown): ParsedSections {
  if (!isObject(raw)) throw new PolicyBundleError(`${at} must be an object`);
  const version = raw.version;
  if (version !== null && version !== undefined && typeof version !== 'string')
    throw new PolicyBundleError(`${at}.version must be a string or null`);
  if (!isObject(raw.sections))
    throw new PolicyBundleError(`${at}.sections must be an object`);
  // Sections the collector marks as required (#350): ones that must not be
  // silently ignored, such as an enabled `pseudonymisation`. A gateway that
  // does not enforce one refuses the whole bundle (the last good policy
  // stays) instead of forwarding what the section was meant to protect.
  if (raw.required !== undefined) {
    if (
      !Array.isArray(raw.required) ||
      raw.required.some((r: unknown) => typeof r !== 'string')
    )
      throw new PolicyBundleError(`${at}.required must be an array of names`);
    const unknown = (raw.required as string[]).filter(
      (r) => !ENFORCED_SECTIONS[r] && !REQUIRED_CAPABILITIES.has(r)
    );
    if (unknown.length)
      throw new PolicyBundleError(
        `${at}.required: this gateway does not enforce ${JSON.stringify(unknown)}; upgrade it`
      );
  }
  const out: ParsedSections = { ignored: [] };
  for (const [name, body] of Object.entries(raw.sections)) {
    const where = `${at}.sections.${name}`;
    const versions = ENFORCED_SECTIONS[name];
    if (!versions) {
      out.ignored.push(name);
      continue;
    }
    if (!isObject(body) || !versions.includes(body.version))
      throw new PolicyBundleError(
        `${where}: version ${JSON.stringify(isObject(body) ? body.version : body)} is not supported (supported: ${versions.join(', ')})`
      );
    try {
      if (name === 'route') {
        const route = parseRoutePolicyDoc(body.policy);
        // Every central change gets a new cache key and telemetry version.
        if (version) route.policyVersion = version;
        out.route = route;
      } else if (name === 'access') {
        const { version: _v, ...rest } = body;
        out.access = parsePolicy(rest);
      } else if (name === 'pseudonymisation') {
        out.pseudonymisation = parsePseudonymisationSection(body);
      } else if (name === 'budgets') {
        out.budgets = {
          section: parseBudgetsSection(body),
          canon: canonical(body),
        };
      } else if (name === 'guardrails') {
        out.guardrails = parseGuardrailsSection(body, version ?? undefined);
      } else if (name === 'prices') {
        out.prices = parsePricesSection(body);
      } else if (name === 'rate_limits') {
        out.rateLimits = {
          config: parseRateLimitSection(body),
          canon: canonical(body),
        };
      }
    } catch (err) {
      throw new PolicyBundleError(`${where}: ${(err as Error).message}`);
    }
  }
  return out;
}

/** A CentralPolicy from a parsed bundle. Throws PolicyBundleError. */
export function parsePolicyBundle(raw: unknown, etag?: string): CentralPolicy {
  if (!isObject(raw) || raw.schema !== BUNDLE_SCHEMA)
    throw new PolicyBundleError(`the bundle's schema must be ${BUNDLE_SCHEMA}`);
  const tenant = parseEffective('$.tenant', raw.tenant);
  let teams = 0;
  let projects = 0;
  const teamGuardrails = new Map<string, GuardrailsSection>();
  const projectGuardrails = new Map<string, GuardrailsSection>();
  const teamPseudonymisation = new Map<string, PseudonymisationSettings>();
  const projectPseudonymisation = new Map<string, PseudonymisationSettings>();
  const rateLimits: CentralRateLimits = {
    ...(tenant.rateLimits ? { tenant: tenant.rateLimits } : {}),
    teams: {},
    projects: {},
  };
  const str = (v: unknown) => (typeof v === 'string' && v ? v : undefined);
  const teamEntries: Record<string, PolicyEntry> = {};
  const projectEntries: Record<string, PolicyEntry> = {};
  for (const [key, label] of [
    ['teams', 'team'],
    ['projects', 'project'],
  ] as const) {
    const entries = raw[key] ?? {};
    if (!isObject(entries))
      throw new PolicyBundleError(`$.${key} must be an object`);
    for (const [id, eff] of Object.entries(entries)) {
      const parsed = parseEffective(`$.${key}.${id}`, eff);
      const layer = parsed.rateLimits ? { layer: parsed.rateLimits } : {};
      const entry: PolicyEntry = {
        name: str((eff as any).name),
        version: str((eff as any).version),
        ...(parsed.budgets ? { budgets: parsed.budgets } : {}),
        ...(parsed.route ? { route: parsed.route } : {}),
      };
      if (label === 'team') teamEntries[id] = entry;
      else projectEntries[id] = { ...entry, teamId: str((eff as any).team_id) };
      if (label === 'team') {
        teams++;
        rateLimits.teams[id] = { name: str((eff as any).name), ...layer };
      } else {
        projects++;
        rateLimits.projects[id] = {
          name: str((eff as any).name),
          teamId: str((eff as any).team_id),
          ...layer,
        };
      }
      if (parsed.pseudonymisation) {
        const index =
          label === 'team' ? teamPseudonymisation : projectPseudonymisation;
        const name = (eff as any).name;
        for (const ref of typeof name === 'string' && name ? [id, name] : [id])
          index.set(
            ref,
            combinePseudonymisation([
              index.get(ref),
              parsed.pseudonymisation,
            ]) as PseudonymisationSettings
          );
      }
      if (parsed.guardrails) {
        const index = label === 'team' ? teamGuardrails : projectGuardrails;
        // `allow` exceptions apply within their own level (config.ts).
        const own = atLevel(parsed.guardrails, `${label}:${id}`);
        const name = (eff as any).name;
        for (const ref of typeof name === 'string' && name ? [id, name] : [id])
          index.set(
            ref,
            combineSections([index.get(ref), own]) as GuardrailsSection
          );
      }
    }
  }
  let payloadLogging: PayloadLoggingSetting | undefined;
  if (raw.payload_logging !== undefined && raw.payload_logging !== null) {
    try {
      payloadLogging = parsePayloadLoggingSetting(raw.payload_logging);
    } catch (err) {
      throw new PolicyBundleError(
        `$.payload_logging: ${(err as Error).message}`
      );
    }
  }
  let projectPayloadLogging:
    | Record<string, PayloadLoggingSetting | null>
    | undefined;
  if (
    raw.payload_logging_projects !== undefined &&
    raw.payload_logging_projects !== null
  ) {
    try {
      projectPayloadLogging = parseProjectPayloadLogging(
        raw.payload_logging_projects
      );
    } catch (err) {
      throw new PolicyBundleError(
        `$.payload_logging_projects: ${(err as Error).message}`
      );
    }
  }
  return {
    version: raw.tenant.version ?? undefined,
    etag,
    route: tenant.route,
    access: tenant.access,
    pseudonymisation: tenant.pseudonymisation,
    ...(tenant.budgets
      ? { budgets: tenant.budgets.section, tenantBudgets: tenant.budgets }
      : {}),
    prices: tenant.prices,
    rateLimits,
    teamEntries,
    projectEntries,
    guardrails: tenant.guardrails
      ? atLevel(tenant.guardrails, 'tenant')
      : undefined,
    teamGuardrails: teamGuardrails.size ? teamGuardrails : undefined,
    projectGuardrails: projectGuardrails.size ? projectGuardrails : undefined,
    teamPseudonymisation: teamPseudonymisation.size
      ? teamPseudonymisation
      : undefined,
    projectPseudonymisation: projectPseudonymisation.size
      ? projectPseudonymisation
      : undefined,
    ...(payloadLogging ? { payloadLogging } : {}),
    ...(projectPayloadLogging && Object.keys(projectPayloadLogging).length
      ? { projectPayloadLogging }
      : {}),
    ignored: tenant.ignored,
    teams,
    projects,
  };
}

let active: CentralPolicy | undefined;

/** Set (or, with undefined, clear) the active central policy. */
export function setCentralPolicy(policy: CentralPolicy | undefined): void {
  active = policy;
}

export function centralPolicy(): CentralPolicy | undefined {
  return active;
}

/** The central `budgets` section, if the active policy has one. */
export function centralBudgets(): CentralBudgets | undefined {
  return active?.budgets;
}

/** The entry named by `value`: by id, else by exact name. */
export function entryByIdOrName<T extends { name?: string }>(
  entries: Record<string, T> | undefined,
  value: string | undefined
): [string, T] | undefined {
  if (!entries || !value) return undefined;
  if (Object.prototype.hasOwnProperty.call(entries, value))
    return [value, entries[value]];
  return Object.entries(entries).find(([, e]) => e.name === value);
}

/** A team's or project's own budgets, applied on top of the tenant's. */
export interface BudgetsLayerFor {
  /** `team:<id>` or `project:<id>`: each layer has its own counters. */
  origin: string;
  section: CentralBudgets;
}

/**
 * The `budgets` sections of the team and project a call names (by id or
 * exact name, as X-PS-Team / X-PS-Project), where they differ from what
 * they would inherit (a project's team's, else the tenant's): they apply
 * on top of the tenant's budgets (centralBudgets, else the local
 * document), never instead of them. A project also brings its team's.
 */
export function centralBudgetLayers(
  team?: string,
  project?: string
): BudgetsLayerFor[] {
  if (!active) return [];
  const teams = active.teamEntries;
  const tenant = active.tenantBudgets;
  const out: BudgetsLayerFor[] = [];
  const seen = new Set<string>();
  const add = (origin: string, layer: BudgetsLayer | undefined) => {
    if (!layer || seen.has(origin)) return;
    seen.add(origin);
    out.push({ origin, section: layer.section });
  };
  const teamOwn = (id: string | undefined) => {
    const layer = id ? teams?.[id]?.budgets : undefined;
    return layer && layer.canon !== tenant?.canon ? layer : undefined;
  };
  const t = entryByIdOrName(teams, team);
  if (t) add(`team:${t[0]}`, teamOwn(t[0]));
  const p = entryByIdOrName(active.projectEntries, project);
  if (p) {
    const [id, entry] = p;
    add(`team:${entry.teamId}`, teamOwn(entry.teamId));
    const inherited =
      (entry.teamId && teams?.[entry.teamId]?.budgets) || tenant;
    if (entry.budgets && entry.budgets.canon !== inherited?.canon)
      add(`project:${id}`, entry.budgets);
  }
  return out;
}

/** The OIDC group policy from the central `access` section, if any. */
export function centralAccessPolicy(): OidcPolicy | undefined {
  return active?.access;
}

/** The negotiated prices from the central `prices` section, if any. */
export function centralPriceBook(): PriceBook | undefined {
  return active?.prices;
}

/** Pseudonymisation settings from the central `pseudonymisation` section. */
export function centralPseudonymisation():
  | PseudonymisationSettings
  | undefined {
  return active?.pseudonymisation;
}

/**
 * The pseudonymisation settings for a call (#350): `base` (the tenant's
 * section, else the local settings), plus the effective sections of the
 * team and project it names (by id or exact name, X-PS-Team / X-PS-Project,
 * set from the key's binding on a virtual-key call), added up
 * (combinePseudonymisation): naming a team can only turn pseudonymisation
 * on or widen it, and naming none never drops the tenant's.
 */
export function centralPseudonymisationFor(
  base: PseudonymisationSettings | undefined,
  team?: string,
  project?: string
): PseudonymisationSettings | undefined {
  if (
    !active ||
    (!active.teamPseudonymisation && !active.projectPseudonymisation)
  )
    return base;
  return combinePseudonymisation([
    base,
    team ? active.teamPseudonymisation?.get(team) : undefined,
    project ? active.projectPseudonymisation?.get(project) : undefined,
  ]);
}

/**
 * The guardrails for a call (#349): the tenant's, plus those of the team
 * and project it names (by id or exact name), added up. Undefined when
 * none apply.
 */
export function centralGuardrails(
  team?: string,
  project?: string
): GuardrailsSection | undefined {
  if (!active) return undefined;
  return combineSections([
    active.guardrails,
    team ? active.teamGuardrails?.get(team) : undefined,
    project ? active.projectGuardrails?.get(project) : undefined,
  ]);
}

/** Whether the active central policy has guardrails at any level. */
export function hasCentralGuardrails(): boolean {
  return !!(
    active &&
    (active.guardrails || active.teamGuardrails || active.projectGuardrails)
  );
}

/**
 * The route policy in force: the central `route` section, else the one
 * loaded from PS_ROUTE_POLICY_FILE.
 */
export function activeRoutePolicy(): RoutePolicy | undefined {
  return active?.route ?? loadedRoutePolicy();
}

/**
 * The central route policy (sensitivity and data-policy stages) for a call
 * whose team and project come from its credential (#349): the project's
 * effective `route` section when the bundle has an entry for the project,
 * else the team's, else the tenant's. Entries are looked up by id only.
 * An entry's sections are already effective (project > team > tenant), so
 * an entry without `route` means no level has one.
 *
 * Callers pass only credential-bound ids (psVirtualKeys' binding, or the
 * team an OIDC policy group maps to; credentialScope.ts), never
 * X-PS-Team / X-PS-Project: a team's `route` replaces the tenant's whole,
 * so a caller who could name the team could pick a laxer data policy.
 */
export function centralRoutePolicyFor(
  team?: string,
  project?: string
): RoutePolicy | undefined {
  if (!active) return undefined;
  const own = <T>(m: Record<string, T> | undefined, k?: string) =>
    k && m && Object.prototype.hasOwnProperty.call(m, k) ? m[k] : undefined;
  const p = own(active.projectEntries, project) as PolicyEntry | undefined;
  if (p) return p.route;
  const t = own(active.teamEntries, team) as PolicyEntry | undefined;
  if (t) return t.route;
  return active.route;
}

/**
 * `policy_version` for telemetry: the central policy's version when one is
 * active, else the route policy file's `policy_version`.
 */
export function activePolicyVersion(): string | undefined {
  return active?.version ?? loadedRoutePolicy()?.policyVersion;
}

/** The tenant's payload logging setting (#352), if it is on. */
export function centralPayloadLogging(): PayloadLoggingSetting | undefined {
  return active?.payloadLogging;
}

/**
 * Whose payload logging setting applies to a call of `project` (#352):
 * the project's own when the bundle has one (`scope` is the project id),
 * else the tenant's (`scope` ''). `setting` is undefined while that one is
 * off. Callers pass only a credential-bound project id (a virtual key's
 * binding), never X-PS-Project: a project's setting may log more than the
 * tenant's, so a caller who could name the project could widen logging.
 */
export function centralPayloadLoggingFor(project?: string): {
  scope: string;
  setting: PayloadLoggingSetting | undefined;
} {
  const own = active?.projectPayloadLogging;
  if (project && own && Object.prototype.hasOwnProperty.call(own, project))
    return { scope: project, setting: own[project] ?? undefined };
  return { scope: '', setting: active?.payloadLogging };
}

/**
 * `policy_version` for a call's telemetry: the effective version of the
 * project it names (X-PS-Project, by id or exact name), else of the team it
 * names, when the bundle has an entry for it; else activePolicyVersion().
 */
export function centralPolicyVersionFor(
  team?: string,
  project?: string
): string | undefined {
  const clean = (v: unknown) =>
    typeof v === 'string' && v.trim() ? v.trim() : undefined;
  const p = entryByIdOrName(active?.projectEntries, clean(project));
  if (p?.[1].version) return p[1].version;
  const t = entryByIdOrName(active?.teamEntries, clean(team));
  if (t?.[1].version) return t[1].version;
  return activePolicyVersion();
}

/** The central `rate_limits` sections, if the active policy has any. */
export function centralRateLimits(): CentralRateLimits | undefined {
  const rl = active?.rateLimits;
  if (!rl) return undefined;
  if (rl.tenant) return rl;
  for (const t of Object.values(rl.teams)) if (t.layer) return rl;
  for (const p of Object.values(rl.projects)) if (p.layer) return rl;
  return undefined;
}
