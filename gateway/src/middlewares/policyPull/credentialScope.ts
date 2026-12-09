/**
 * PS fork (#349): the team and project a call's credential binds it to.
 *
 * A virtual key (psVirtualKeys, #343) carries the team and project an
 * administrator bound it to; the caller cannot choose them. A caller
 * authenticated by OIDC whose policy entry (the tenant's central `access`
 * section, else PS_OIDC_POLICY) maps its identity-provider groups to a
 * team (`team`) gets that team, and no project. Policy that must not be
 * picked by a request header (a team's `route` section, which replaces the
 * tenant's whole) is looked up with these ids only. Calls with neither
 * have no credential scope.
 *
 * Precedence: the virtual key's binding (even a key bound to no team),
 * then the OIDC group's team, then nothing (the headers apply where they
 * may: guardrails, rate limits and budgets can only add to the tenant's).
 */
import { virtualKeyOfContext } from '../psVirtualKeys';
import { oidcIdentityOf } from '../psOidc/identity';
import { RoutePolicy } from '../router/types';
import { loadedRoutePolicy } from '../router/policyDoc';
import { centralRoutePolicyFor } from './state';

export interface CredentialScope {
  team?: string;
  project?: string;
}

/** The credential's binding, or undefined for a call without one. */
export function credentialScope(c: {
  get: (key: string) => unknown;
}): CredentialScope | undefined {
  const vk = virtualKeyOfContext(c)?.virtualKey;
  if (vk)
    return {
      team: vk.team_id || undefined,
      project: vk.project_id || undefined,
    };
  const team = oidcIdentityOf(c as any)?.group?.team;
  return team ? { team } : undefined;
}

/**
 * The route policy for a call: the central policy's for the credential's
 * project or team (else the tenant's), else PS_ROUTE_POLICY_FILE's.
 * Without a credential scope this is activeRoutePolicy().
 */
export function routePolicyForCall(c: {
  get: (key: string) => unknown;
}): RoutePolicy | undefined {
  const scope = credentialScope(c);
  return (
    centralRoutePolicyFor(scope?.team, scope?.project) ?? loadedRoutePolicy()
  );
}
