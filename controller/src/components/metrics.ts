// The shared Prometheus fans out one remote_write per tenant into that
// tenant's Mimir org, keyed on X-Scope-OrgID, keeping only series labelled
// namespace="<tenant>". This puts the same per-tenant signals rules.yaml
// re-keys onto `namespace` into Mimir's storage-isolated store, so a tenant's
// Grafana Mimir datasource (through mimir-proxy-<tenant>) sees exactly its own
// series -- a storage boundary that replaces prom-label-proxy's query-time
// filter. The org header is set here by the platform, never by the tenant.
// See docs/gvisor-rdma/ADR-0004-multitenant-metrics-mimir.md.
//
// Owned as one field manager: the controller rebuilds the COMPLETE
// spec.remoteWrite list from the whole tenant set on every global pass (like
// reconcileAdminLoki rebuilds the admin Loki header), so removing a tenant
// removes its block. The admin Grafana org keeps reading Prometheus directly,
// so there is deliberately no platform-org block (no full-series duplication).

import type { KubernetesObject } from '@kubernetes/client-node';
import type { Kube } from '../kube.ts';

const NS = 'observability';
const PROM = 'kps-kube-prometheus-stack-prometheus';
const MIMIR_PUSH = 'http://mimir.observability.svc.cluster.local:8080/api/v1/push';
const MANAGER = 'midori-tenant-controller/metrics-fanout';

export async function reconcileMetricsRemoteWrite(kube: Kube, tenants: string[]): Promise<void> {
  const remoteWrite = [...tenants].sort().map((t) => ({
    url: MIMIR_PUSH,
    name: `mimir-${t}`,
    headers: { 'X-Scope-OrgID': t },
    // Tenant names contain no regex metacharacters; relabel regexes are fully
    // anchored, so this keeps only series whose namespace is exactly <tenant>.
    writeRelabelConfigs: [{ sourceLabels: ['namespace'], regex: t, action: 'keep' }],
  }));
  await kube.apply(
    {
      apiVersion: 'monitoring.coreos.com/v1',
      kind: 'Prometheus',
      metadata: { name: PROM, namespace: NS },
      spec: { remoteWrite },
    } as unknown as KubernetesObject,
    false,
    MANAGER,
  );
}
