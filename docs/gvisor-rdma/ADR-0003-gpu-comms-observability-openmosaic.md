# ADR-0003: GPU collective-communication observability (OpenMosaic / NCCL profiler) under Midori's multi-tenant model

**Status:** Proposed — Phase-0 spike validated 2026-12-10; Phase-1 RDMA-transport run validated 2026-12-12 (see "Phase-0 spike result" and "Phase-1 result")
**Date:** 2026-12-10
**Deciders:** midori platform owners (GPU + observability), security sign-off
**Scope:** Whether and how to adopt [OpenMosaic](https://openmosaic.ai) (repo `open-mosaic/mosaic`) — an NCCL collective-communication telemetry pipeline — on Midori. Covers gVisor fit, the multi-tenant deployment model, networking, and the RDMA-correlation opportunity. Builds on the tenant-identity + isolation model of [ADR-0001](ADR-0001-rdmaproxy-tenant-isolation.md) / [ADR-0002](ADR-0002-gpu-initiated-rdma-and-devx.md) and the gpucpd control plane. Not in scope: replacing Midori's existing Prometheus/Grafana; GPU scheduling (gpucpd already owns that).

## Context

Midori can see and enforce GPU **memory** (gpucpd via the gmem device) and **compute** (gpusched credits), but has **no visibility into the collective-communication layer**. On a cluster that deliberately shares ConnectX-6 VFs across tenants with **no per-tenant comms QoS** (the explicit open gap in ADR-0001), runs cross-node GPUDirect RDMA (proven 2026-12-09), and packs tensor-parallel inference onto HAMi-sliced GPUs, the comms layer is exactly where contention and misconfiguration hide — slow/ imbalanced all-reduce, P2P-vs-RDMA transport fallback, a noisy neighbour saturating the shared VF. Today none of that is measurable.

OpenMosaic fills precisely that blind spot. What it actually is (verified against the repo, not just the docs):

- **Data source — NCCL Profiler Plugin (v5)** (`profiler/`, `docs/docs/architecture.md`; loads as `otel-profiler (v5)` under the mosaic image's NCCL 2.32 — see Phase-0 spike): a lightweight `.so` loaded into NCCL inside the workload process. It links **only the CUDA runtime** (`cudaGetDevice` / `cudaGetDeviceProperties` via `profiler_gpu_metadata.cc`) — **no NVML, no `/dev`, `/proc` or `/sys` access, no privilege** — and emits OpenTelemetry metrics over **OTLP/HTTP** to `NCCL_PROFILER_OTEL_TELEMETRY_ENDPOINT` (`profiler/telemetry_runtime.cc`). Metrics include per-collective bytes/time/count, per-rank-pair bytes/latency/rate, and per-channel transfer size/time/latency.
- **Collector — Grafana Alloy**: receives OTLP (4317/gRPC, 4318/HTTP), `remote_write`s metrics to Mimir and forwards a copy to the pipeline-analyzer; also scrapes `mosaic.io/scrape: "true"` pods (`deployments/k8s/alloy-values.yaml`).
- **Pipeline analyzer**: an ordinary (unprivileged — no `securityContext`/`hostPath`/`hostNetwork` in its chart) deployment + OTel-collector sidecar that reconstructs **pipeline-parallel topology** from the comms metrics, keyed on `hostname+uuid+pci` (`deployments/pipeline-analyzer/analyze_pipelines.py`).
- **Backend — LGTM**: Mimir/Loki/Tempo + Grafana dashboards + recording rules. **Helm 3, no operator, no CRDs.** The quickstart runs everything in one `mosaic` namespace with **multi-tenancy, RBAC and NetworkPolicy entirely absent**, and **explicitly scopes multi-node RDMA out** (defers to Multus + SR-IOV, their issue #30). It warns it is "not recommended for production use."

Two facts make the fit tractable: the only GPU-touching piece is the profiler `.so` **inside the tenant workload** (the backend is CPU-only), and **Mimir multi-tenancy is supported but merely disabled in the demo** (`mimir-values.yaml`: `multitenancy_enabled: false`, "clients do not send `X-Scope-OrgID`").

## Decision (proposed)

1. **Adopt the narrow, novel pieces; do not duplicate the stack.** Take the profiler plugin, the pipeline-analyzer, the recording rules and dashboards. **Do not** deploy Mimir/Loki/Tempo/Grafana fresh — point Alloy's `prometheus.remote_write` at Midori's existing Prometheus and render the dashboards in Midori's Grafana.
2. **Run the collector/analyzer as a platform service with per-tenant scoping**, reusing two primitives Midori already has: the **platform-asserted tenant identity** (the OCI-annotation mechanism from ADR-0001) and the **per-tenant `prom-proxy`** scoping. A tenant's profiler telemetry is stamped with its tenant id and lands only in that tenant's metric scope.
3. **Profiler is opt-in per workload**, userspace-only, requiring no change to the gVisor boundary.
4. **Treat RDMA-correlated, per-tenant collective observability as the differentiator** — the thing OpenMosaic itself has not built and that Midori is uniquely positioned to.

## Fit analysis

### gVisor / runtime — low risk
The profiler is CUDA-runtime queries + OTLP-over-network, both already proven under nvproxy/runsc (GPUDirect in ADR-0001; OTLP/HTTP egress in the MidoShell inference validation). No NVML (which would have been the risky dependency), no device files, no privilege. The backend is CPU-only and needs no GPU runtime at all — so the quickstart's assumption of the **NVIDIA GPU Operator** (device plugin + `nvidia` RuntimeClass) is a demo artifact we drop: Midori's **HAMi + gVisor** path already carries the only GPU workload that matters (the tenant's own). **Spike done (2026-12-10): confirmed** — the v5 profiler loads and emits full collective metrics under runsc+nvproxy at ~0.1% hot-path overhead (see "Phase-0 spike result").

### Multi-tenancy — this is the real work (Midori's competency)
The quickstart has none; adopting it means *we* supply it. Options below. The crux is tenant attribution: a single shared Alloy receiving OTLP from all tenants cannot tell them apart unless either (a) each tenant sends to a **per-tenant collector endpoint** that stamps the identity, or (b) the metrics already carry a trustworthy tenant label. Option (a) matches Midori's existing proxy-per-tenant shape and does not trust the workload to label itself honestly.

### Networking — two already-solved shapes
- Tenant workload → collector crosses the **default-deny platform-guard**, so it needs a scoped CiliumNetworkPolicy — **identical in shape to the open "tenant → prom-proxy access" item**. A per-tenant collector keeps the allow tight.
- Set `NCCL_PROFILER_OTEL_TELEMETRY_ENDPOINT` to the collector's **ClusterIP, not a DNS name** — matching the MidoShell finding that by-name DNS breaks under gVisor+Cilium default-deny, and the proxy-by-ClusterIP convention already adopted.

### Security / trust — neutral-to-positive
Nothing in the deploy path is privileged. The profiler runs in-tenant and emits the tenant's *own* comms metadata — information the tenant already possesses — so it does not weaken the sandbox. The only real obligation is **no cross-tenant leakage in the store**, which the per-tenant scoping (and, if Mimir is kept, native `X-Scope-OrgID`) provides.

## Phase-0 spike result (2026-12-10) — Action Item 0

Ran a real 2-GPU **cross-node** NCCL all-reduce (64 MB fp32 × 200 iters) with `openmosaic/mosaic-vllm:latest` (CUDA 12.9.1, NCCL 2.32.3), rank0 on `midori-nv-0` (GPU `03d2…`), rank1 on `midori-nv-1` (GPU `4ce9…`), **both `runtimeClassName: gvisor` + HAMi slices**, OTLP → a throwaway `otel/opentelemetry-collector`. Result — **all four unknowns closed, Option A's gVisor assumptions validated**:

- **Profiler loads under runsc+nvproxy:** NCCL logs `PROFILER/Plugin: Loaded otel-profiler (v5)` from the baked `/usr/local/plugins/lib/libnccl-profiler-otel.so`; it reads GPU UUID/PCI via the CUDA runtime, no NVML/privilege — exactly as the fit analysis predicted. (The plugin is **v5** under NCCL 2.32, not v4.)
- **Cross-node NCCL works under gVisor + Cilium default-deny:** `nranks 2 nNodes 2 Using network Socket` with a scoped CNP allowing intra-namespace traffic + DNS (IB disabled; TCP transport, no RDMA on these pods).
- **Metrics flow end-to-end:** all **10 `nccl_profiler_*` families** (collective/rank/transfer) reached the collector over **OTLP/HTTP to the collector ClusterIP:4318** (by-ClusterIP, per the networking decision; a standalone egress probe from the sandbox returned HTTP 200). Datapoints carry per-GPU/per-rank attribution — `gpu_uuid`, `hostname`, `local_rank`, `comm_type=COLLECTIVE`, `comm_nranks` — the exact keys the pipeline-analyzer and the RDMA-correlation differentiator need.
- **Hot-path overhead negligible:** baseline `1116.224` ms/iter vs. with-profiler `1117.408` ms/iter = **+1.18 ms ≈ 0.1%** (the ~1.1 s/iter is TCP-socket bandwidth with no RDMA, not profiler cost).

Not covered by the spike (deferred to Phase 2 as planned): multi-tenant attribution/scoping (Action Items 1–2), the analyzer's scrape/RBAC surface, and RDMA-transport correlation (Action Item 5).

## Phase-1 result (2026-12-12) — RDMA transport + per-tenant pipeline to Prometheus

Re-ran the cross-node NCCL all-reduce on the **real RoCEv2 RDMA path** (not the Phase-0 TCP socket) with the per-tenant collector wired to Midori's existing Prometheus — the two pieces Phase-0 explicitly left out. Same image, both pods `runtimeClassName: gvisor` + HAMi, rank0 on `midori-nv-0` (`NCCL_IB_HCA=mlx5_0`), rank1 on `midori-nv-1` (`NCCL_IB_HCA=rocep0s7`), `rdma/hca_shared` on each, OTLP → per-tenant collector **by ClusterIP**:4318 → `remote_write` into kube-prometheus-stack (`enableRemoteWriteReceiver: true`).

- **NCCL chose RDMA under gVisor:** logs show `NET/IB: mlx5_0:uverbs0:1/RoCE provider=Mlx5 speed=100000`, `Using network IB` (not Socket), QPs created (`qp_num=228`), and — critically — **`GPU Direct RDMA Enabled for HCA 0 'mlx5_0'`**. The rdmaproxy verbs path + GPUDirect both work for real collective comms through runsc, closing the "does NCCL actually run over the gVisor RDMA path" question (previously only `ibv_devinfo` was proven).
- **Telemetry flows over the RDMA path to Prometheus:** the v5 profiler (`Loaded otel-profiler (v5)`) emitted to the collector (`metrics: 10, data points: 18` per 5s window); **all 26 `nccl_profiler_*` series are live and queryable in Prometheus**, stamped `namespace=tenant-demo-research` by the collector's identity transform — closing Action Item 2's collector plumbing and Action Item 1's remote-write-into-existing-Prometheus question (receiver already enabled; no Mimir needed). This is the "per-tenant comms telemetry over RDMA" capability — ADR-0001's shared-VF noisy-neighbour question is now **measurable at the comms layer** (Consequences §1), the prerequisite for ever enforcing comms QoS.
- **Gotchas for Phase 2:** (a) the OTEL profiler needs **2× window-timeout (≈10s) of sustained collective activity to clear stabilization before it emits** — short jobs flush nothing; drive a ≥30s sustained window or lower the window timeout. (b) nv-1 was near-full from the live overcommit demo (10 cores / ~17 GB free across 2×A6000), so rank1 ran on a **5-gpucore** HAMi slice — that SM time-slice cap, *not* the fabric, dominated busbw (~0.4–1 GB/s); do not read these as fabric numbers (the clean RDMA fabric baseline is [[rdma-perf-qos-baseline]]: ~97.9 Gb/s). (c) series arrive with thin labels (`job=unknown_service`, only `namespace`) — the per-collective/algorithm/transport attributes the analyzer and the AI-5 QPN join need are profiler **resource attributes** that the collector must promote to labels; wire this in Action Item 2/5.

## Options Considered

### Option A: Platform-run backend, per-tenant-scoped collector *(recommended)*
| Dimension | Assessment |
|-----------|------------|
| Complexity | Medium — build per-tenant collector + identity stamp + scoped CNP |
| Cost | Low — reuse existing Prometheus/Grafana; collector is light |
| Isolation | Strong — identity asserted by platform, scoped store, tight CNP |
| Fit | High — mirrors prom-proxy + ADR-0001 identity exactly |

Platform operates one analyzer + a per-tenant OTLP collector that stamps tenant id and remote-writes into that tenant's `prom-proxy`. **Pros:** one backend; reuses two existing primitives; tenant can't spoof identity. **Cons:** we build the per-tenant collector plumbing; cross-tenant topology (one job spanning tenants — not a Midori pattern) isn't represented.

### Option B: Per-tenant in-vcluster install
| Dimension | Assessment |
|-----------|------------|
| Complexity | High — full pipeline per tenant; vcluster→host telemetry crossing |
| Cost | High — N copies of the stack |
| Isolation | Strongest — nothing shared |
| Fit | Medium — heavy; GPU workloads are host-synced so endpoint still crosses |

A tenant helm-installs the pipeline in their own vcluster/namespace. **Pros:** cleanest blast radius; tenant owns it. **Cons:** N stacks; the GPU pods run host-side via the syncer, so the OTLP endpoint still has to cross vcluster→host; most tenants won't operate an LGTM stack.

### Option C: Verbatim quickstart (single `mosaic` namespace, shared, no tenancy)
**Rejected.** No tenant attribution, no RBAC/NetworkPolicy, duplicate LGTM stack; one tenant would see another's comms metrics. Incompatible with Midori's isolation posture. Useful only as the Phase-1 single-tenant spike on a drained node.

## Trade-off Analysis

The decisive axis is **tenant attribution trust**. Option C trusts nothing and leaks everything (shared store). Option B isolates by brute replication. Option A gets the same isolation as B at one-stack cost by reusing the platform-asserted identity Midori already mints for RDMA and the prom-proxy scoping it already enforces — i.e. the marginal new trusted component is small and of a kind we already operate. Keeping Mimir (with `multitenancy_enabled: true` + `X-Scope-OrgID`) is a viable variant of A, but remote-writing into the existing per-tenant Prometheus is lighter and avoids a second metrics system.

## Consequences

- **Easier:** diagnosing TP/pipeline imbalance, transport fallback, and — for the first time — making the shared-VF noisy-neighbour question from ADR-0001 *measurable* (a prerequisite to ever enforcing comms QoS).
- **Harder / new surface:** a per-tenant collector is one more platform component to run and to cover with a CNP; the profiler adds a small per-collective CPU overhead in the hot path (must be measured, and kept opt-in).
- **To revisit:** whether comms metrics should feed back into gpucpd (e.g. VF-saturation signal), and whether to upstream Midori's multi-tenant + RDMA work to OpenMosaic (their issue #30).

## Action Items

0. [x] **Spike — DONE 2026-12-10.** Loaded the profiler (v5) in a 2-GPU cross-node NCCL all-reduce under **runsc + HAMi**, OTLP → a throwaway OTel collector: all 10 collective-metric families flowed with per-GPU attribution, hot-path overhead ≈ 0.1%. gVisor unknown resolved. See "Phase-0 spike result".
1. [x] **Backend decision — DONE 2026-12-12 (Phase-1):** remote-write into Midori's existing kube-prometheus-stack (`enableRemoteWriteReceiver: true` already set); no Mimir. All 26 `nccl_profiler_*` series land and query cleanly. Still to do: read `deployments/pipeline-analyzer/{analyze_pipelines,pipeline_server}.py` to confirm the analyzer's compute + scrape surface.
2. [~] **Tenancy (Option A) — collector built + proven 2026-12-12 (Phase-1):** per-tenant OTLP collector stamps `namespace=<tenant>` and remote-writes to Prometheus; validated end-to-end over RDMA. Remaining: remote-write target to the tenant's own `prom-proxy` (not the shared Prometheus), the scoped CiliumNetworkPolicy (the reachability patch exists but was not applied — default-ns test pods needed no CNP), and promoting profiler resource-attributes to Prometheus labels (today only `namespace` survives; `job=unknown_service`).
3. [ ] **Packaging:** decide how the profiler `.so` reaches tenant workloads (platform-maintained base image layer vs. an opt-in `NCCL_PROFILER_PLUGIN` + injected env; no webhook needed).
4. [ ] **Dashboards + recording rules:** import into Midori's Grafana, scoped per tenant.
5. [~] **RDMA correlation (differentiator) — transport leg proven 2026-12-12 (Phase-1):** collective metrics now flow while NCCL runs over the real RoCE/GPUDirect path under gVisor, so the comms side of the join exists. Remaining: emit the per-collective/transport attributes as labels, and join to the rdmaproxy tenant/QPN identity so per-tenant RDMA collective behaviour is visible — the capability OpenMosaic defers (their issue #30). A clean noisy-neighbour comms-correlation run needs an unthrottled rank1 (free a GPU slice on nv-1) + the label promotion first.

## Open questions / unknowns to close before Phase 2

- Does the pipeline-analyzer need cluster-wide scrape (RBAC) or only in-namespace? (Read the two Python files + its chart RBAC, if any.)
- ~~Exact profiler hot-path overhead under gVisor~~ — **closed: ≈0.1%** (Phase-0 spike, Action Item 0).
- ~~Whether the plugin interface matches the NCCL version shipped in Midori's tenant images~~ — **closed: profiler v5 loads cleanly under NCCL 2.32.3** (mosaic image, Phase-0 spike). Still verify for any non-mosaic tenant image bundling a different NCCL.
- Does any upstream subchart (mimir/loki/tempo/alloy) install CRDs or require privileges we haven't audited? (Only relevant if we keep the LGTM stack rather than reuse Prometheus.)
