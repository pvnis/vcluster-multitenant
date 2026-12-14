# ADR-0004: Storage-isolated multi-tenant metrics with Grafana Mimir

**Status:** Accepted — pilot (tenant-demo-research) validated 2026-12-14; generalization in progress
**Date:** 2026-12-14
**Deciders:** midori platform owners (observability), security sign-off
**Scope:** Replace read-time label-injection (`prom-label-proxy`) with a natively multi-tenant metrics store that isolates tenants at the **storage** layer, symmetric with how Loki already isolates logs. Realizes the Mimir direction named in [ADR-0003](ADR-0003-gpu-comms-observability-openmosaic.md) ("Mimir multi-tenancy is supported but merely disabled in the demo"). Not in scope: replacing Grafana, Loki, or the scrape pipeline; GPU scheduling.

## Context

Midori's metrics isolation today is **read-time label injection**: each tenant's Grafana org points at `prom-proxy-<tenant>` (prom-label-proxy), which rewrites every query to pin `namespace="<tenant>"` before forwarding to **one shared, single-tenant Prometheus**. All tenants' series live in one TSDB; separation exists only in the query path.

That model works (and stays in place through migration), but it has three limits:

1. **Single blast radius.** Every tenant's data is in one TSDB. The *only* thing preventing tenant A from reading tenant B's series is that A's queries are forced through a correctly-configured proxy and A cannot reach Prometheus directly. The network wall (Cilium egressDeny on vcluster-managed pods) holds today, but isolation is one misconfiguration — a proxy flag, a NetworkPolicy — away from exposure. Isolation is a *filter*, not a *boundary*.
2. **Asymmetry with logs.** Loki already isolates tenants at storage via `X-Scope-OrgID` (per-tenant streams, physically separate). Metrics were the odd layer out — a weaker guarantee for the same threat model.
3. **No home for per-tenant pushed metrics.** [ADR-0003](ADR-0003-gpu-comms-observability-openmosaic.md) introduces per-tenant OpenMosaic NCCL comms telemetry pushed via OTLP. prom-label-proxy only *reads*; it has no multi-tenant *write* story. Those metrics currently land in the shared Prometheus keyed by a stamped `namespace` label — the same filter-not-boundary weakness.

**Grafana Mimir** closes all three. It is Prometheus-compatible, speaks Prometheus remote-write on the write path and PromQL on the read path, and enforces **storage-level** multi-tenancy keyed on the `X-Scope-OrgID` header: each org's blocks are physically separate, and a query for org X **cannot** return org Y's series regardless of PromQL — there is no shared TSDB to filter. This is the exact mechanism Loki already uses, so metrics and logs converge on one isolation model.

The trust anchor is unchanged from the prom-label-proxy model and is the crux of the design: **the org id is set by the platform, never by the tenant.** On write, the per-tenant OTLP collector (one per tenant, value fixed at deploy time) stamps it; on the Prometheus fan-out, a per-tenant `write_relabel`+header sets it; on read, the per-tenant proxy injects it and *overwrites* any client-supplied header. A tenant cannot forge, request, or leak into another org.

## Decision

Deploy **Mimir (monolithic, multitenancy enabled)** in the `observability` namespace as the multi-tenant metrics store, and move tenant metrics onto it additively:

- **Write path — two feeders, both platform-keyed:**
  - *OTLP push* (per-tenant OpenMosaic collectors): each `om-collector-<tenant>` gains a second `prometheus_remote_write` exporter to `mimir.observability:8080/api/v1/push` carrying `X-Scope-OrgID: <tenant>`, alongside (during migration) its existing shared-Prometheus exporter — **dual-write**, so nothing breaks.
  - *Scrape fan-out* (platform metrics re-keyed to `namespace` by `rules.yaml`): the shared Prometheus gets one `remote_write` block **per tenant**, each with `write_relabel_configs` keeping `namespace="<tenant>"` and a static `X-Scope-OrgID: <tenant>` header, plus a `platform`-org block for admin-view/node/dcgm series. This puts the same series tenants see today into Mimir, per-org.
- **Read path — per-tenant header-injection proxy:** `mimir-proxy-<tenant>` (nginx) forwards to Mimir `/prometheus` and sets `X-Scope-OrgID: <tenant>` with `proxy_set_header`, which **replaces** any inbound header. This is the Mimir analog of prom-label-proxy — header-based instead of PromQL-rewriting, and therefore spoof-proof by construction (no query is rewritten, so no rewrite can be evaded). Each tenant's Grafana org gains a `Mimir` datasource pointing here.
- **Migration:** dual-run. Grafana keeps the `Prometheus` (prom-label-proxy) datasource and gains a `Mimir` one; after a soak confirming parity, prom-label-proxy and its shared-Prometheus reads are retired and Mimir becomes the default metrics datasource.
- **Storage backend:** filesystem on a local PVC on eye-0 for now (same single-node durability as the existing Prometheus PVC). Object storage is a tracked hardening follow-up (see Action Items) — a config-only switch, no re-architecture.

## Options Considered

### Option A: Keep prom-label-proxy (status quo)
| Dimension | Assessment |
|-----------|------------|
| Complexity | Low (already built) |
| Cost | None |
| Isolation strength | Filter, not boundary — single shared TSDB |
| Write multi-tenancy | None (read-only) |

**Pros:** zero work; already operating. **Cons:** does not address any of the three context limits; leaves metrics weaker than logs; no home for OTLP push.

### Option B: Grafana Mimir (chosen)
| Dimension | Assessment |
|-----------|------------|
| Complexity | Medium — one new component, per-tenant proxies + fan-out config |
| Cost | ~1 small pod + per-tenant nginx (10m/16Mi each) |
| Isolation strength | **Storage boundary** per org (`X-Scope-OrgID`) |
| Team familiarity | High — Prometheus-compatible; same model as our Loki |

**Pros:** storage-level isolation symmetric with Loki; same `X-Scope-OrgID` mechanism already operated for logs; native multi-tenant write *and* read; Prometheus remote-write + PromQL so Grafana and the scrape pipeline are unchanged; horizontal path to object storage + scale when needed. **Cons:** a new stateful component to run; per-tenant proxy + fan-out block is boilerplate (mitigated by templating in the controller).

### Option C: Thanos
| Dimension | Assessment |
|-----------|------------|
| Complexity | High — sidecar + store + query + compactor |
| Isolation | Multi-tenancy weaker/bolt-on vs Mimir's first-class orgs |

**Pros:** mature, good for long-term object-storage querying. **Cons:** heavier topology; tenancy is not its primary design axis; more moving parts than the problem warrants at this scale.

### Option D: Cortex / VictoriaMetrics cluster
**Pros:** also multi-tenant. **Cons:** Cortex is effectively Mimir's upstream (Mimir is the maintained Grafana fork, and we already run Grafana+Loki); VictoriaMetrics' tenancy (per-tenant URL path) is a different model from our Loki `X-Scope-OrgID` convention — divergence for no gain. Mimir maximizes reuse of what we already operate.

## Trade-off Analysis

The central trade is **a new stateful component** (Option B) versus **a weaker isolation guarantee** (Option A). Given Midori deliberately shares infrastructure across tenants (GPU slices, ConnectX VFs) and sells isolation as the product, a storage *boundary* for metrics — matching logs — is worth one small pod. Mimir over Thanos/Cortex/VM is chosen for **convergence**: it reuses the exact `X-Scope-OrgID` tenancy model, Prometheus wire protocols, and Grafana integration already in production, so the new concept surface is near zero. The per-tenant proxy/fan-out boilerplate is the real recurring cost; it is mechanical and belongs in the tenant controller's reconcile loop (templated like `prom-proxy`).

## Consequences

**Easier:** metrics isolation becomes a boundary, not a filter; OTLP-pushed per-tenant metrics have a correct multi-tenant home; metrics and logs share one tenancy model and one mental model; a path to durable object storage and horizontal scale opens.

**Harder / to revisit:** one more stateful service to run and back up; each new tenant needs a proxy + a Prometheus fan-out block + a Grafana datasource (must be templated in the controller, else drift); the shared-Prometheus `remote_write` list grows with tenant count (acceptable at tens; revisit if it reaches hundreds — at which point scraping into Mimir directly, or Mimir's own agent, supersedes the fan-out).

**Security:** the guarantee rests entirely on the org id being platform-set on every write and read path. Any new path into Mimir must set `X-Scope-OrgID` from platform-fixed config and never from tenant input. The read proxy's `proxy_set_header` overwrite (not add) is load-bearing and is covered by the pilot's spoof test.

## Pilot result (validated 2026-12-14, tenant-demo-research)

Mimir live (`grafana/mimir:2.14.2`, `-target=all`, multitenancy on, filesystem backend, eye-0). `om-collector-tenant-demo-research` dual-writes (legacy Prometheus + Mimir with `X-Scope-OrgID`). `mimir-proxy-tenant-demo-research` serves the read path. A probe metric pushed through the collector:

| check | expected | result |
|---|---|---|
| **[A]** Mimir direct, org `tenant-demo-research` | sees probe | ✅ value returned |
| **[B]** Mimir direct, org `tenant-demo-chat` | empty | ✅ empty (storage isolation — not a label filter) |
| **[C]** read proxy, no header | sees probe | ✅ proxy injects org |
| **[D]** read proxy, **spoofed** `X-Scope-OrgID: tenant-demo-chat` | still demo-research | ✅ proxy **overrode** the spoof |

[B] and [D] are the load-bearing results: another org sees nothing, and a caller cannot ask for another org. Query without any org id is rejected (`no org id`).

## Action Items

1. [x] Deploy Mimir (monolithic, multitenant) — `manifests/midori/observability/mimir.yaml`
2. [x] Pilot write path — dual-write `om-collector-tenant-demo-research` to Mimir with `X-Scope-OrgID`
3. [x] Pilot read proxy — `manifests/midori/observability/mimir-read-proxy-demo-research.yaml`
4. [x] Validate storage isolation (A/B/C/D above)
5. [ ] **Generalize:** per-tenant `mimir-proxy-<tenant>` for all tenants; shared-Prometheus per-tenant `remote_write` fan-out; add a `Mimir` datasource to each tenant's Grafana org (`grafana-tenants.py`)
6. [ ] **Fold into the tenant controller** so a new tenant gets proxy + fan-out block + datasource automatically (templated like `prom-proxy`)
7. [ ] **Soak + cutover:** confirm Mimir/prom-label-proxy parity, then make Mimir the default metrics datasource and retire prom-label-proxy
8. [ ] **Durable object storage (hardening):** request a dedicated least-privilege RGW user + `mimir-blocks` bucket from the Ceph/OpenStack (Kolla) admin, then switch `common.storage` to `s3` (endpoint `openstack-lab.phoenix.tyo:6780`, `insecure_skip_verify` for the KollaTestCA) + allow observability→RGW egress. The broad project key is explicitly **not** to be reused for Mimir (registry/weights blast radius). Config-only change.
