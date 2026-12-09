# ADR-0001: RDMA tenant isolation via gVisor rdmaproxy control-path admission

**Status:** Proposed — **data path + tenant isolation VALIDATED LIVE 2026-12-09** (see *Validation*)
**Date:** 2026-12-09
**Deciders:** midori platform owners (RDMA/gVisor), security sign-off
**Scope:** Use case 1 only — RDMA *within* a single tenant's trust domain (distributed
training, disaggregated prefill/decode KV-cache transfer). Cross-tenant RDMA as a
tenant-facing capability (mutually-distrusting peers sharing a fabric) is explicitly
**out of scope** and would require a separate ADR.

## Context

We want to offer RDMA (RoCEv2 over ConnectX-6) to tenant workloads so a tenant's own
pods, spread across `nv-0`/`nv-1`, can move data NIC-to-NIC at line rate — the realistic
driver being KV-cache transfer for disaggregated inference and gradient exchange for
training. The host driver stack (`mlx5_ib` + `rdma-core`) is installed and the RDMA link
is ACTIVE on both nodes; device injection into gVisor sandboxes works via the
`rdma-shared-dev-plugin`. What remains is the *isolation model*: what stops tenant B from
reading tenant A's memory on a remote node.

> **Prerequisite status — source-verified 2026-12-09 (⚠ blocks everything below).**
> The `--rdmaproxy` support in our runsc fork is **sysfs-only and explicitly WIP**. The
> flag's own help reads *"WIP: enable RDMA support…"* and `runsc/config/config.go` states
> it *"currently gates only the RDMA device sysfs topology; the verbs device proxy that
> makes it usable is still in development."* The whole fork contains exactly two RDMA
> commits (sysfs-topology construction + GPU PCI topology), **no verbs-ioctl proxy**, and
> **zero** uverbs-ioctl handlers across all six local gVisor branches. In other words the
> sandbox can *discover* the RDMA device via `/sys` but cannot *use* it: `/dev/infiniband/
> uverbs0` is a raw gofer passthrough node (host 231:192) with no sentry handler, so verbs
> ioctls return ENOSYS. **RDMA under gVisor here is non-functional today and cannot be made
> functional by node config or the device plugin — a verbs device proxy must be built
> first.** This proxy is a prerequisite for *any* gVisor-RDMA, Option A or B alike; the
> isolation question this ADR decides only becomes live once that proxy exists, and the
> decision below is therefore about *how the proxy should be built*, not a bolt-on.

Three forces make this hard and specific to RDMA:

1. **RDMA bypasses the two layers midori's tenancy normally rests on.** gVisor isolates
   the sandbox and Cilium NetworkPolicy isolates pod traffic — but RDMA is a kernel *and*
   hypervisor bypass. The HCA DMAs directly into/out of registered host memory with no CPU
   in the loop, and RoCEv2 data packets are offloaded NIC-to-NIC on the VLAN. So **gVisor
   cannot interpose on the RDMA data path, and Cilium never sees it.** Any cross-tenant
   guarantee must come from the RDMA hardware and/or the control path.

2. **We have one shared VF per node, not per-tenant hardware.** Each node's VM was handed a
   single ConnectX-6 VF (`00:07.0`). The `rdma-shared-dev-plugin` + `rdma system netns
   shared` model we wired is the *cooperative-cluster* model: all pods share one RDMA
   device and (today) one GID per VLAN. There is no per-tenant hardware boundary.

3. **Even for use-case-1, the cross-tenant boundary must hold against malice.** Scoping the
   *use case* to within-tenant removes the need to isolate a tenant's pods from *each
   other* — it does **not** remove the obligation to keep a (possibly hostile) neighbor
   tenant out of tenant A's fabric. So the requirement is a *per-tenant partition*, not
   per-pod authorization.

### What the RDMA hardware actually enforces (and the key insight)

To RDMA-read remote memory an attacker needs an **RC QP connected to a QP in the victim's
protection domain (PD)** plus a valid 32-bit **rkey**. The control operations —
`create_qp`, and critically `modify_qp`→RTR which burns the *remote QPN + remote GID +
sgid_index* into hardware QP context — are **uverbs ioctls that rdmaproxy mediates**. The
fast path (`post_send`/doorbell) bypasses rdmaproxy by design, but it *cannot escape the
box the control path drew*: for an RC QP the WQE carries no destination (the HCA sends only
to the peer fixed at `modify_qp`), and the remote HCA validates the WQE's rkey against the
PD of the QP it is connected to.

**Therefore cross-tenant memory isolation reduces to a single control-path rule:
"an RC QP may only be connected to a remote endpoint belonging to the same tenant."**
If tenant B's QP can never be connected to a tenant-A endpoint, the hardware will never let
B's (unmediated) `post_send` touch A's PD. Admission control at `modify_qp` is sufficient;
per-operation policing is neither possible nor required.

## Decision

Implement tenant isolation **in rdmaproxy as a control-path admission layer** enforced **at
connection setup**, with the **HCA's PD/rkey checks + RC connection asymmetry as the
backstop**, on the shared VF.

**Decision update (2026-12-09): no per-tenant VPC for now.** The RDMA fabric is a single
flat Hedgehog VPC — one VLAN (106), one GID subnet, effectively one RoCEv2 GID per node
(see `manifests/midori/rdma/README.md` and `infra-handoff.md`). Per-tenant VLAN→VPC
segmentation is deferred (and is an open question even for the bare-metal product). **The
tenant label therefore cannot be the GID/VLAN** — on a flat VPC a GID identifies a *node*,
not a tenant, so GID-subnet matching and `sgid_index` pinning cannot separate tenants.
Instead the tenant boundary is enforced **as an explicit same-tenant admission check at
`modify_qp`→RTR**, keyed on the peer's identity carried in that command. Concretely:

- rdmaproxy mediates every QP lifecycle op. On `create_qp` it records the new QPN against
  the sandbox's tenant; on `modify_qp`→RTR it reads the **peer identity** burned into the
  QP — `dgid` (→ remote node) + `dest_qp_num` (remote QPN) — resolves that peer's tenant,
  and **refuses the transition if the peer is not the sandbox's own tenant.** Both the
  initiator and the acceptor enforce this, so neither a cross-tenant *initiate* nor a
  cross-tenant *accept* (e.g. a listening RDMA server accepting a neighbor) can form a
  connection. This is the cut that blocks cross-tenant connection setup.
- Resolving a **remote** (node, QPN)→tenant needs cluster-wide state (the peer's QPN was
  allocated on another node). **Chosen mechanism: a per-node agent (DaemonSet)**, split by
  churn:
  - **Tenant identity is platform-asserted**, not looked up: the sandbox's tenant is set by
    the platform in the runsc OCI spec annotation, so rdmaproxy knows its *own* tenant at
    boot. On `create_qp` it registers `(QPN → own tenant)` with its **local** node agent over
    a **host-local Unix socket** (the sentry↔agent transport — no kube credentials in the
    sentry, not reachable by tenant code); it deregisters on `destroy_qp` and the agent drops
    a sandbox's QPNs on teardown.
  - The agent holds its node's `QPN→tenant` table **in memory** (ephemeral, high-churn — a
    NCCL job alone is O(ranks²) QPs; this must never touch etcd).
  - **K8s holds only the low-churn `node→GID` directory**: each agent reads its VF's RoCE GID
    from sysfs and annotates its `Node` object; agents read the directory via an informer
    cache to map a peer `dgid → node → agent endpoint`.
  - At `modify_qp`→RTR, rdmaproxy hands the local agent `(dgid, dest_qp_num)`; the agent maps
    `dgid→node`, queries **that node's agent** for `QPN→tenant` (agent↔agent on the platform
    network, authenticated, tenant-unreachable), and the transition is refused unless the
    peer's tenant equals the sandbox's. **Fail-closed** on any miss/unreachable — connection
    setup is slow, so the lookup RTT is affordable.

  Alternatives (a central aggregator, a CM broker) are recorded under *Peer-tenant
  resolution* below. **IB/RoCE PKey partitioning was considered and rejected** as the
  hardware alternative: mlx5 RoCE PKey enforcement is not trustworthy as a tenant boundary.
- rdmaproxy runs as a **default-deny allowlist** over the uverbs ioctls, **rejects
  raw-packet QPs** (`IBV_QPT_RAW_PACKET`) and `create_flow`, restricts/forbids **DC**
  unless per-tenant DC keys can be enforced, **caps MR count/size**, and **maps only the
  calling QP's doorbell/buffers** (nothing device-global).
- Connection setup (RDMA-CM) stays on the **Cilium-policed pod network**, so a neighbor
  cannot even *discover* a tenant's QPs through the legitimate handshake — a defense-in-depth
  layer. We do **not** rely on it as the boundary (on a flat L2 the RoCE-CM UDP path itself
  is shared), which is exactly why the rdmaproxy RTR admission check above is the primary
  control.

This is "software-defined RDMA tenancy": the root of the RDMA tenant boundary is **gVisor's
sandbox integrity + rdmaproxy's allowlist completeness + the registry's correctness**,
rather than a hardware VF or fabric-VPC boundary.

## Options Considered

### Option A: Per-tenant SR-IOV VF (or mlx5 SubFunction), `rdma netns exclusive`

Give each tenant its own `mlx5` function, move its RDMA device into the tenant pod's netns,
pin it to the tenant VLAN. The NIC eSwitch isolates functions in hardware.

| Dimension | Assessment |
|-----------|------------|
| Complexity | High — new SR-IOV/SF device plugin + CNI; replaces the shared plugin |
| Cost | Needs hypervisor to expose multiple VFs per node (today: 1), or SF support off the VF (unverified in-guest); an external/PF-side dependency |
| Scalability | Bounded by VF/SF count; fine for a handful of RDMA tenants |
| Team familiarity | Low — SR-IOV-CNI + RDMA-exclusive-netns is new to this platform |

**Pros:** Hardware-enforced boundary; a gVisor escape only yields that tenant's own VF;
strongest security-in-depth; the "correct" multi-tenant RDMA design.
**Cons:** Blocked on hardware/hypervisor provisioning we don't control today; larger build;
overkill if the threat model treats tenants as non-hostile for the RDMA fabric.

### Option B: rdmaproxy control-path admission on the shared VF  *(chosen)*

| Dimension | Assessment |
|-----------|------------|
| Complexity | **High** — requires *building the verbs device proxy itself* (currently WIP/absent), with the policy engine (GID pin, modify_qp rule, QP-type allowlist, MR caps) designed in from the start; no new CNI |
| Cost | No hardware dependency; reuses the one VF + existing VLANs + tenant-netpol. But the engineering cost is a substantial gVisor feature, not a config change — see the prerequisite note in Context |
| Scalability | Good — GID/VLAN per tenant; limited by VLAN/GID allocation, not VFs |
| Team familiarity | Low/Medium — the sysfs scaffolding exists; the verbs proxy does not |

**Pros:** Ships on current hardware (no SR-IOV/hypervisor dependency); the verbs proxy must
be built for *any* gVisor-RDMA anyway, so building the policy *into* it is marginal extra
cost over A, which needs the same proxy **plus** per-tenant VF hardware + CNI; memory
isolation argument is sound given the control-path reduction above.
**Cons:** Security reduces to "gVisor unescapable AND rdmaproxy is a complete allowlist" —
strictly weaker-in-depth than Option A by exactly the gVisor-escape surface; covers memory,
not performance (shared VF ⇒ NIC-resource contention is a separate QoS problem); correctness
depends on the allowlist being exhaustive (one un-proxied control ioctl = a hole).

#### Peer-tenant resolution (Option B sub-decision, flat-VPC model)

Because there is no per-tenant VPC, the RTR admission check must resolve a *remote*
(node, QPN)→tenant. Three ways to get that mapping, evaluated 2026-12-09:

| Mechanism | How | Pros | Cons |
|-----------|-----|------|------|
| **Per-node agent** *(chosen, now)* | DaemonSet agent per node; holds its node's `QPN→tenant` in memory (fed by local rdmaproxy over a host-local socket); K8s holds only `node→GID`; agent↔agent query at RTR, fail-closed | Keeps high-churn per-QP state out of etcd; tenant identity is platform-asserted (no pod→tenant lookup); the local socket is also the clean sentry↔registry transport (no kube creds in the sentry); scales with nodes, not jobs | Agent↔agent query + authn to build; a new per-node component; RTR lookup is a cross-node RTT (acceptable on the slow connect path) |
| **Central aggregator** *(future)* | A single service aggregates all nodes' QPN→tenant (streamed from node agents) and answers queries | One query endpoint; no agent↔agent fan-out | Needs HA; still must hold the high-churn table (in memory, not etcd); the node agent is the fan-out-free equivalent without a central SPOF |
| **CM broker / pairing** *(future)* | rdmaproxy or a per-node agent mediates the out-of-band QPN/GID/rkey exchange so only same-tenant endpoints are ever paired | Strongest — a tenant never even *sees* a cross-tenant peer; does not depend on apps using modify_qp "honestly" | Highest app-compatibility friction (raw-libibverbs apps must use the provided CM endpoint); larger build; revisit to move from "confirm the peer at RTR" to "a tenant can never discover a cross-tenant peer" |
| **IB/RoCE PKey partitioning** *(rejected)* | Assign each tenant a PKey; HCA refuses cross-partition RC connect in hardware → no registry at all | Would delete the registry; hardware-enforced | **mlx5 RoCE PKey enforcement is not trustworthy** as a tenant boundary (commonly only the default `0xffff` partition); cannot be relied on |

Start with the per-node agent; a central aggregator only if agent↔agent fan-out becomes a
problem, and the CM broker if we need to move from "confirm the peer at RTR" to "a tenant can
never discover a cross-tenant peer." PKey is out — we cannot trust it on this NIC.

### Option C: Do not expose RDMA to tenants (host-/platform-only)

Keep RDMA for platform-internal use (e.g. a platform-run data mover) and never hand uverbs
to a tenant sandbox.

| Dimension | Assessment |
|-----------|------------|
| Complexity | Low |
| Cost | Lowest |
| Scalability | n/a |
| Team familiarity | High |

**Pros:** No tenant-facing RDMA attack surface at all.
**Cons:** Doesn't deliver the capability tenants want (in-tenant training/KV transfer);
defers rather than answers the question.

## Trade-off Analysis

**Shared prerequisite (applies to A and B):** a gVisor **verbs device proxy** must be built
either way — without it a sandbox cannot use RDMA at all (Context prerequisite note). So the
proxy's cost is *not* a differentiator between A and B; it is a precondition for offering
gVisor-RDMA in any form. What A adds on top is per-tenant VF hardware + an SR-IOV/SF CNI;
what B adds is the isolation *policy* inside that same proxy. Given the proxy is unavoidable,
B's marginal cost over "just make RDMA work" is small, whereas A's is the hardware stack.

The central trade-off is then **hardware boundary (A) vs. software boundary on shared
hardware (B)**, gated by what we can provision and what threat we accept:

- If the bar is **"neighbors may be actively hostile and we still owe a hardware-grade
  guarantee,"** only Option A satisfies it, and it is blocked on getting >1 VF per node (or
  verifying in-guest SF creation). Option B's dependence on gVisor-non-escape is then not
  acceptable as the *sole* boundary.
- If the bar is **"tenants are mutually non-hostile for the RDMA fabric; we must prevent
  cross-tenant access and accidental crosstalk, and gVisor is already our tenancy root for
  everything else,"** Option B is consistent with the platform's existing posture and ships
  now. The incremental risk it adds over the status quo is precisely the case where a
  tenant *escapes gVisor* — in which it would reach the shared RDMA device directly; but a
  gVisor escape already compromises that tenant's isolation platform-wide, so RDMA widens
  the blast radius (now the memory/network fabric, not just the local node) without
  introducing a *new* root of trust.

We choose **Option B** for now because it is buildable on current hardware, is coherent
given the control-path reduction, and because the verbs proxy it requires must be written
anyway — so designing the isolation policy into that proxy is the efficient path. We keep
**Option A as the migration target** the moment per-tenant VFs/SFs are available, and the
Option B policy engine (GID-pinning, QP-type allowlist) is reused unchanged on top of
per-tenant VFs as defense-in-depth.

**Caveat on the choice:** Option B's headline cost is now understood to be large — it means
implementing a gVisor verbs device proxy (an upstream-scale feature), not finishing a
nearly-done one. That does not change the *direction* (B is still the right how), but it
makes Option C (defer tenant-facing RDMA; keep it platform-internal) a legitimate
*sequencing* choice if the verbs-proxy effort can't be funded now. This ADR records the
target architecture; it does not commit a delivery date.

## Consequences

**Easier**
- Once the verbs proxy exists, RDMA ships on the existing single-VF hardware with no
  hypervisor dependency, and the isolation policy is already built into the proxy.
- The verbs-proxy work gets a clear, testable set of acceptance criteria (the policy below)
  from day one, rather than being retrofitted after a bare port.

**Harder**
- The verbs device proxy does not exist yet and must be built — a substantial gVisor
  feature (verbs-ioctl forwarding + doorbell/BAR mmap handling), on top of the sysfs
  scaffolding that is already present. This is the real cost and the gating item.
- rdmaproxy must be an *exhaustive* default-deny allowlist; proving completeness (no
  un-proxied ioctl/mmap reaches the shared device) becomes a security-review obligation.
- We take an explicit dependency on gVisor sandbox integrity as the RDMA tenant-boundary
  root, and must state it in the tenant-facing security model.

**To revisit**
- Migrate to Option A (per-tenant VF/SF + `rdma netns exclusive`) when hardware allows;
  re-scope for cross-tenant (use-case-2) RDMA if that ever becomes a product requirement.
- Performance isolation (per-tenant QP/bandwidth QoS on the shared VF) is unaddressed here
  and needs its own treatment.

## Validation (2026-12-09, live on midori nv-0 / nv-1, ConnectX-6 RoCEv2 VFs)

The full RDMA verbs path now works end-to-end under gVisor rdmaproxy, and the ADR-0001
connection-setup admission is **proven live** — not just unit-tested.

**Data path:** `ibv_devinfo` → `alloc_pd` → `reg_mr` (guest-VA→host-VA translation) →
`create_cq`/`create_qp` (UHW translation + forced-static-UAR) → `modify_qp` (INIT→RTR→RTS)
→ `ibv_rc_pingpong` all succeed, same-node and cross-node (nv-0↔nv-1), including in a sandbox
that also holds a GPU slice.

**Isolation (adversarial test):** tenant identity set via the OCI annotation
`dev.gvisor.rdma.tenant`; node-agent DaemonSet live on both nodes. Pods sharing the one VF/GID:

| Client | Server | Resolution path | `modify_qp`→RTR |
|---|---|---|---|
| tenant-B | tenant-B (same node) | local QPN→tenant table, **match** | **admitted** ✅ |
| tenant-A | tenant-B (same node) | local table, **mismatch** | **refused (EPERM)** ⛔ |
| tenant-B (nv-1) | tenant-B (nv-0) | agent↔agent forward, **match** | **admitted** ✅ |
| tenant-A (nv-1) | tenant-B (nv-0) | agent↔agent forward, **mismatch** | **refused (EPERM)** ⛔ |

Same VF, same GID, same server QP pool — only the client's tenant varies — so the refusal is
genuine tenant discrimination, not a blanket failure (the same-tenant control succeeds). An
adversarial tenant therefore cannot establish a cross-tenant RC connection, and so cannot read
the victim's memory or disrupt its connection (the HCA only ever wires a QP to the peer fixed at
RTR, which is exactly where admission denies).

**Two platform-integration gaps the live test caught (both invisible to unit tests):**
- The tenant annotation was being **dropped by CRI**: containerd matches a runtime handler's
  `pod_annotations` allowlist with `filepath.Match`, whose `*` does not cross `/`. The original
  key `dev.gvisor.rdma/tenant` did not match the cluster's `dev.gvisor.*` allowlist (which nvproxy's
  dot-form `dev.gvisor.flag.*` keys do), so it never reached the sandbox and isolation sat inert in
  passthrough. Fixed by using the dot-form key `dev.gvisor.rdma.tenant` (+ `…registry-socket`).
- The sentry **could not reach the node-agent socket** after `pivot_root`: the registry client's
  host-side `connect()` on a filesystem path finds nothing inside the sandbox chroot, so every
  register/query silently `ENOENT`'d and the policy fail-closed *all* RDMA (same-tenant included).
  Fixed by bind-mounting the agent socket (read-only) into the sandbox chroot before `pivot_root`
  for annotated pods (`rdmaRegistrySocketUpdateChroot` in `runsc/cmd/chroot.go`), mirroring how the
  RDMA sysfs topology is already staged; a missing socket now fails the sandbox loudly.

## Action Items

0. [x] **GATING: the gVisor verbs device proxy.** — **DONE / validated live** (see *Validation*).
   Original note retained below for history.
0b. [~] **GATING: the gVisor verbs device proxy.** Slices 1 and 2 are BUILT (gVisor fork
   branch `feat/rdma-verbs-proxy`; slice 1 `288b3fed6`, slice 2 `26aa98b4c`). Slice 1:
   host-fd device proxy, generic `RDMA_VERBS_IOCTL` marshaller, doorbell/BAR mmap
   passthrough, policy hooks. Slice 2: the legacy `write()` path incl. `modify_qp`
   forwarding (QP state transitions / connection establishment) and the GID-isolation
   rule (remote-GID subnet check + source-GID pinning on RTR), unit-tested. Compiles,
   unit test passes, `nogo` clean with Bazel 8.3.1. **Remaining before it is usable
   end-to-end:** tenant GID/VLAN config plumbing (Action Item 2) to *activate* GID
   isolation (it is a passthrough until then); FD-attribute translation; extended (EX)
   `write()` commands; then hardware validation, gated behind the node steps in
   `manifests/midori/rdma/README.md`. Resource creation, device discovery, and QP state
   transitions are now proxyable. **Remaining to *activate* isolation:** the connection-setup
   peer-tenant registry (Action Item 2) — not GID/VLAN plumbing, which the flat-VPC decision
   retired. Option C (platform-internal RDMA first) remains a valid sequencing choice while
   those land.
1. [~] **Verbs-proxy policy engine** — structure BUILT (`policy.go`); as a default-deny uverbs-ioctl allowlist:
   - [x] **Connection-setup same-tenant check (the primary control, flat-VPC model):** on `modify_qp`→RTR, read the peer identity (`dgid`→node + `dest_qp_num`) and refuse if the peer's tenant ≠ the sandbox's. BUILT in slice 3 (`policy.checkModifyQP` → `checkPeerTenant` → registry, fail-closed; enforced on initiator and acceptor), unit-tested. Commit `8202e3ff0`.
   - [~] GID-subnet check + `sgid_index` pinning: BUILT in slice 2 (`policy.checkModifyQP`, unit-tested) but **SUPERSEDED by the flat-VPC decision** — on one VPC/one GID subnet these do not separate tenants, so they are inert. Kept in tree (cheap, and they become meaningful again under a future per-tenant VPC / per-tenant GID), but they are not the enforcement path.
   - [x] QP-type gate: reject `IBV_QPT_RAW_PACKET` and `create_flow` (DONE for the ioctl create path; the write() create path is refused wholesale). DC restriction + `create_ah` UD destination gating still TODO.
   - [x] MR caps: per-sandbox count cap implemented (total-bytes cap + destroy-decrement still TODO).
   - [x] mmap handler maps only the calling QP's doorbell/buffers (identity passthrough of the host fd).
2. [~] **Per-node agent + sandbox tenant identity** — BUILT; remaining is deploy + hardware. Parts:
   - [x] (a) **Sandbox tenant identity** via platform-set OCI annotation `dev.gvisor.rdma.tenant`, read by rdmaproxy at boot (`runsc/specutils`, `boot/vfs.go` → `Policy.SetRegistry`). Platform-asserted (absent ⇒ single-tenant passthrough). Commit `8202e3ff0`.
   - [x] (b) rdmaproxy **registers `QPN→tenant` on `create_qp`** over a **host-local Unix socket** (binary protocol in `registry.go`; seccomp scoped to AF_UNIX socket/connect/read/close). Reads the QPN via the output-attr marshaller fix (`f188a0b4f`). Deregistration on destroy left as hygiene (needs handle→QPN map; overwrite-on-create + agent teardown-drop keep it correct).
   - [x] (c) **Node-agent DaemonSet** (`manifests/midori/rdma/agent`, commit `078ff78`): in-memory `QPN→tenant`; reads VF GID from sysfs and publishes `node→GID` as a `Node` annotation (stdlib REST, polled); **agent↔agent `/resolve`** (bearer token + NetworkPolicy; mTLS is the hardening) answering `(dgid, QPN)→tenant`, fail-closed. Unit-tested and **now running live on nv-0/nv-1** (image built/pushed, nodes labelled), exercised by the adversarial test above through both the same-node local-table path and the cross-node agent↔agent `/resolve` path.
   - [x] (d) `policy.checkModifyQP` repointed to the peer-tenant query, enforced on initiator and acceptor (`8202e3ff0`).
   See *Peer-tenant resolution* for the chosen mechanism and alternatives. **Remaining: deploy the agent + hardware validation; FD-attribute translation and extended-write() commands for full verb coverage.**
3. [ ] **Completeness review** — enumerate the uverbs ioctl + mmap surface; confirm unknown ioctls default-deny and no mmap backdoor reaches the device.
4. [ ] **Document the gVisor-root caveat** in the tenant security model; get security sign-off on Option B as interim.
5. [ ] **Record Option A migration triggers** (per-tenant VF/SF availability) and keep the policy engine portable to it.
