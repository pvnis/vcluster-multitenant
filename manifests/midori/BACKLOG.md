# midori backlog

Planned work not yet started. Each item: the problem, the decision (if made), and
the plan. Move to a design doc / runbook once picked up.

---

## Lock down the tenant control-plane API — ZTNA as the sole scoped route

**Status:** planned (decision made: **B2**). Not started.

**Problem.** Enabling Teleport (ZTNA) added an identity-scoped path to each tenant's
vCluster API, but it did **not** close the pre-existing one. The API is still a plain
**NodePort** (e.g. tenant-aisware `https://10.30.30.226:31002`) open on **every node
across the mgmt network `10.30.30.0/24`**. Anything routed to that subnet (incl. the
admin VPN `10.0.105.0/24`) can hit it directly with the admin kubeconfig. So "no
network-reachable API" is not actually true — Teleport is additive, not a lockdown.

**Why there's no easy knob.**
- NodePorts can't be source-allowlisted (only `type: LoadBalancer` honors
  `loadBalancerSourceRanges`).
- Cilium Host Firewall is **off** (`enable-host-firewall: false`); enabling it is a
  risky cluster-wide change (a bad host policy can cut node/SSH on all nodes).
- The Teleport **agent and the controller both reach the API via the NodePort**
  (`10.30.30.226:31002`), not the ClusterIP — so the NodePort can't just be removed
  without first moving them to the in-cluster endpoint.

**Decision — B2 (allowlisted LB VIP), not B1 (ClusterIP-only).**
B1 (drop all external endpoints, Teleport + ClusterIP only) was rejected because:
- Teleport grants only least-privilege (`<tenant>-runner`: pods/jobs in `default`,
  no secrets/other-ns/cluster-scoped) — **useless for operator admin / break-glass**.
- The only admin fallback under B1 would be a host-side `kubectl port-forward` to the
  ClusterIP — but **port-forward doesn't work against gVisor pods**, and the vCluster
  control plane runs under gVisor. This is the very reason the NodePort kubeconfig
  exists. B1 deletes the workaround and walks back into the wall it was built for.
- B1 makes **Teleport a single point of failure** for all tenant API access, with no
  break-glass if it's down.

B2 keeps a real, directly-usable admin endpoint (full admin kubeconfig) on a
LoadBalancer VIP restricted by `loadBalancerSourceRanges` to the operator subnet —
independent of Teleport, so it's both the admin plane and the break-glass — while
closing the open mgmt-network NodePort. Same mechanism as the console/Grafana VIPs.

**Plan (per-tenant, controller-level).**
1. **Decouple in-cluster consumers from the NodePort.** Controller change so the
   Teleport agent kubeconfig and the controller's own vCluster client use the
   in-cluster endpoint `https://<tenant>.<ns>.svc:443`. Requires adding that FQDN to
   the vCluster proxy `extraSANs` (the API cert currently SANs the node IPs, not the
   service DNS/ClusterIP) → a values change + control-plane restart.
2. **Replace the NodePort with an allowlisted LB VIP** for operator admin: vCluster
   `controlPlane.service` → `type: LoadBalancer` on an operator VIP, `lb-pool: public`
   label, `loadBalancerSourceRanges` = operator/VPN subnet. Drop the NodePort.
3. Scoped agents already route via Teleport (Proxy VIP `119.15.113.134`).

**Also fixes:** the dashboard-downloaded kubeconfig pointing at an unreachable
NodePort — it would point at the allowlisted VIP instead.

**Touches:** `controller/src/components/vcluster.ts` (service type, SANs, kubeconfig
server), `controller/src/components/teleport.ts` (agent kubeconfig server),
`controller/src/templates.ts` (`vclusterValues`). No active worktree for this.
