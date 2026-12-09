# ADR-0001: RDMA tenant isolation via gVisor rdmaproxy control-path admission

**Status:** Proposed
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

Implement tenant isolation **in rdmaproxy as a control-path admission layer**, using
**GID/VLAN as the per-tenant label** and the **HCA's PD/rkey checks as the backstop**, on
the shared VF. Concretely:

- Assign each RDMA-using tenant its own **VLAN + GID** (we already carry `.106/.107/.108`;
  generalize to a per-tenant allocation). The GID is a routable tenant identity.
- rdmaproxy **pins each sandbox to its tenant's GID** and **enforces on `modify_qp` (RTR)
  that the remote GID is in the tenant's own subnet/VLAN** — this is the cut that blocks
  cross-tenant connection setup, and it needs no cross-node QPN registry because the GID
  subnet carries the tenant.
- rdmaproxy runs as a **default-deny allowlist** over the uverbs ioctls, **rejects
  raw-packet QPs** (`IBV_QPT_RAW_PACKET`) and `create_flow`, restricts/forbids **DC**
  unless per-tenant DC keys can be enforced, **caps MR count/size**, and **maps only the
  calling QP's doorbell/buffers** (nothing device-global).
- Connection setup (RDMA-CM) stays on the **Cilium-policed pod network**, so a neighbor
  cannot even discover a tenant's QPs — the control-plane half of the boundary, reusing
  existing tenant-netpol.

This is "software-defined RDMA tenancy": we accept that the root of the RDMA tenant
boundary is **gVisor's sandbox integrity + rdmaproxy's allowlist completeness**, rather
than a hardware VF boundary.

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
| Complexity | Medium — a policy engine inside rdmaproxy (GID pin, modify_qp rule, QP-type allowlist, MR caps); no new CNI |
| Cost | No hardware dependency; reuses the one VF + existing VLANs + tenant-netpol |
| Scalability | Good — GID/VLAN per tenant; limited by VLAN/GID allocation, not VFs |
| Team familiarity | Medium — extends the rdmaproxy work already underway |

**Pros:** Ships on current hardware; makes finishing rdmaproxy *more* valuable (it becomes
the policy enforcement point, not a bare port); memory isolation argument is sound given
the control-path reduction above.
**Cons:** Security reduces to "gVisor unescapable AND rdmaproxy is a complete allowlist" —
strictly weaker-in-depth than Option A by exactly the gVisor-escape surface; covers memory,
not performance (shared VF ⇒ NIC-resource contention is a separate QoS problem); correctness
depends on the allowlist being exhaustive (one un-proxied control ioctl = a hole).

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

The central trade-off is **hardware boundary (A) vs. software boundary on shared hardware
(B)**, gated by what we can provision and what threat we accept:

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
given the control-path reduction, and turns the in-flight rdmaproxy work into the right
artifact. We keep **Option A as the migration target** the moment per-tenant VFs/SFs are
available, and the Option B policy engine (GID-pinning, QP-type allowlist) is reused
unchanged on top of per-tenant VFs as defense-in-depth.

## Consequences

**Easier**
- RDMA ships to tenants on the existing single-VF hardware, no hypervisor dependency.
- The rdmaproxy device-init work (currently blocked — see `../../manifests/midori/rdma/README.md`
  "Troubleshooting → Diagnosed") gains a clear, testable set of acceptance criteria beyond
  "make a device appear."

**Harder**
- rdmaproxy must be an *exhaustive* default-deny allowlist; proving completeness (no
  un-proxied ioctl/mmap reaches the shared device) becomes a security-review obligation.
- We take an explicit dependency on gVisor sandbox integrity as the RDMA tenant-boundary
  root, and must state it in the tenant-facing security model.

**To revisit**
- Migrate to Option A (per-tenant VF/SF + `rdma netns exclusive`) when hardware allows;
  re-scope for cross-tenant (use-case-2) RDMA if that ever becomes a product requirement.
- Performance isolation (per-tenant QP/bandwidth QoS on the shared VF) is unaddressed here
  and needs its own treatment.

## Action Items

1. [ ] **rdmaproxy policy engine** — implement, as a default-deny uverbs-ioctl allowlist:
   - [ ] GID pinning: force `sgid_index` to the tenant's GID on `get_context`/`modify_qp`/`create_ah`; reject others.
   - [ ] `modify_qp` (RTR) rule: remote GID must be in the tenant's subnet/VLAN.
   - [ ] QP-type gate: reject `IBV_QPT_RAW_PACKET` and `create_flow`; restrict/forbid DC absent per-tenant DC keys; gate `create_ah` destinations for UD.
   - [ ] MR caps: per-sandbox count + total-bytes limit.
   - [ ] mmap handler maps only the calling QP's doorbell/buffers.
2. [ ] **Tenant→GID/VLAN mapping** — how rdmaproxy learns "my tenant's GID" (pod spec / annotation / device assignment), and VLAN-per-tenant allocation.
3. [ ] **Finish rdmaproxy device materialization** — the currently-diagnosed gap (flag reaches runsc; sentry doesn't synthesize a proxied uverbs device). Acceptance now includes 1–2 above, not just a working `ibv_devinfo`.
4. [ ] **Completeness review** — enumerate the uverbs ioctl surface; confirm unknown ioctls default-deny and no mmap backdoor reaches the device.
5. [ ] **Document the gVisor-root caveat** in the tenant security model; get security sign-off on Option B as interim.
6. [ ] **Record Option A migration triggers** (per-tenant VF/SF availability) and keep the policy engine portable to it.
