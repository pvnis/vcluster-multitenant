# ADR-0002: GPU-initiated RDMA (IBGDA) and closing the DEVX isolation gap

**Status:** Proposed
**Date:** 2026-12-09
**Deciders:** midori platform owners (RDMA/gVisor), security sign-off
**Scope:** GPU-*initiated* RDMA under gVisor rdmaproxy — a CUDA kernel driving the
NIC directly, with the CPU out of the critical path (NVSHMEM IBGDA / GPUDirect
Async kernel-initiated) — and the mlx5 **DEVX** interface it depends on. Builds on
[ADR-0001](ADR-0001-rdmaproxy-tenant-isolation.md) (tenant isolation) and the
GPUDirect RDMA data path (`reg_dmabuf_mr`, validated live). Performance/QoS
isolation on the shared VF remains out of scope (see ADR-0001).

## Context

Two different capabilities are easy to conflate:

- **GPUDirect RDMA (done, validated live).** GPU VRAM is the RDMA buffer, but the
  **CPU** posts the work request (`ibv_post_send`) and rings the doorbell. Proven
  under gVisor same-node and cross-node, including inside a fractional GPU slice.
- **GPU-initiated RDMA (this ADR).** A **GPU SM** writes the work-queue entries and
  rings the NIC doorbell itself; the CPU is not in the send path. This is what
  NVSHMEM's **IBGDA** transport does, and it is the latency-optimal path for
  GPU-driven collectives / all-to-all (the ADR-0001 training & disaggregated
  prefill/decode use case).

IBGDA (and GPUDirect Async kernel-initiated) require three things:

1. the QP **work-queue (SQ)** and **doorbell record (DBR)** placed in GPU memory;
2. the NIC **UAR** (doorbell BAR page) mapped into the **GPU** address space so an
   SM can MMIO the doorbell;
3. all of it built through **`mlx5dv_devx`** (direct firmware objects), not the
   standard `create_qp`/`modify_qp` verbs.

### Current state under gVisor (what exists vs. what is missing)

| Piece | Status |
|---|---|
| GPU VRAM as an MR (`reg_dmabuf_mr`) | **Done** — reusable for IBGDA's GPU-resident buffers |
| Doorbell/UAR mmap | CPU-sandbox **identity passthrough, lazy** (`uverbs_fd_mmap.go`); **no** GPU-BAR peer path |
| DEVX (`mlx5dv_devx_*`) | **None** — rdmaproxy has zero DEVX awareness |
| Isolation coverage | ADR-0001 hooks the **standard** `modify_qp→RTR` + create-path QP-type/flow gating; DEVX is outside it |

So the hard "GPU memory ↔ NIC" half is already proven; the unbuilt parts are all
**control-plane**: DEVX, and getting the NIC doorbell into the GPU.

## The DEVX isolation gap (independent of GPU-initiated — close now)

DEVX (`UVERBS_OBJECT_DEVX`) lets userspace create arbitrary firmware objects —
QPs, flow-steering, counters — bypassing the standard verbs surface. In
rdmaproxy's policy, `verbAllowed` does **not** list DEVX, so with `enforce` **on**
it is default-denied. But `enforce` is **off by default** (audit mode), and in
that mode DEVX ioctls are **forwarded unchecked**.

Consequence: a tenant on the shared VF could use DEVX to stand up QPs that never
reach `checkModifyQP` (escaping the peer-tenant admission of ADR-0001), or create
`RAW_PACKET`/flow-steering objects the standard path refuses. **This is a latent
hole today, even without GPU-initiated transfers.** It should be closed on its own
schedule, not bundled with the IBGDA work.

## Decision (proposed)

1. **Near term — close the DEVX gap, fail-closed.** Refuse `UVERBS_OBJECT_DEVX`
   (and the mlx5 DEVX object id) in rdmaproxy **unconditionally**, independent of
   `enforce`/audit mode, with a clear log ("advanced mlx5 DEVX not supported under
   RDMA tenant isolation"). Small, high-value, removes a latent escape.
2. **Medium term — build GPU-initiated as a gated capability**, in slices, and do
   **not** ship DEVX open before its isolation is modeled (Slice D gates Slice E).

## Options Considered

### Option A: CPU-initiated GPUDirect only (no GPU-initiated)
Keep what we have. Simplest; forgoes the CPU-out-of-loop latency win. Legitimate if
NVSHMEM IBGDA is not a near-term requirement. **Close the DEVX gap regardless.**

### Option B: GPU-initiated via DEVX, fully modeled under isolation *(target)*
Build DEVX proxying, the UAR→GPU mapping, and extend ADR-0001 admission to cover
DEVX-created QPs. Unlocks IBGDA/NVSHMEM. Enlarges the trust surface (firmware
commands) and the isolation model.

### Option C: DEVX passthrough without isolation modeling
Fast, but breaks ADR-0001 on the shared VF. **Rejected** (this is exactly the gap
Action Item 0 closes).

## Trade-off Analysis

- Option B's boundary root grows to "gVisor unescapable **AND** rdmaproxy allowlist
  complete **AND** DEVX QP-create interception complete" — strictly more to get
  right than ADR-0001's already-accepted software-isolation posture.
- The **UAR-into-GPU** mapping is the riskiest unknown: it needs a peer path
  spanning nvproxy and rdmaproxy, and SM MMIO to the doorbell must be validated
  against gVisor's lazy/fault-driven device-mmap model (untested, may need an
  eager mapping for doorbell command offsets).
- A future **per-tenant SR-IOV VF/SF** (ADR-0001 Option A, migration target)
  largely dissolves the DEVX-isolation problem: with a dedicated VF per tenant, the
  VF boundary enforces isolation and DEVX can be allowed within it. If per-VF
  hardware lands first, Slice D shrinks dramatically.

## Consequences

- Closing the DEVX gap (AI-0) may reject some advanced mlx5 apps on the shared VF
  until Slice D lands — acceptable; they are not the ADR-0001 workloads.
- GPU-initiated, once built, is still subject to the same per-QP tenant admission
  (a DEVX QP is admitted the same way), so cross-tenant GPU-initiated stays refused
  by construction — provided Slice D is complete before Slice E ships.

## Action Items

0. [x] **Close the DEVX isolation gap now:** fail-closed the whole driver-specific
   (mlx5 DEVX) uverbs object namespace in `policy.checkVerb`, independent of
   `enforce` mode; unit tests prove DEVX → EPERM in both audit and enforce mode
   while core objects still pass in audit mode. **Done — gvisor `b78949012`**
   (refuses any object id in a non-zero uverbs namespace, which covers DEVX,
   DEVX_OBJ/UMEM, FLOW_MATCHER, UAR, VAR, ...; replaced by a modeled allow when
   Slice D lands).
1. [ ] **Slice A — DEVX marshalling:** object/method/attr ABI, FD attributes,
   mmap-command offsets, opaque firmware-blob passthrough in the generic marshaller.
2. [ ] **Slice B — UAR→GPU peer mapping:** expose the NIC UAR to CUDA (dma-buf /
   peer map) spanning nvproxy↔rdmaproxy; validate SM doorbell MMIO under gVisor's
   device-mmap model (may require eager mapping for doorbell command offsets, cf.
   the dynamic-UAR note in ADR-0001 / the rdmaproxy README).
3. [ ] **Slice C — WQ/DBR in GPU memory** via DEVX (reuse `reg_dmabuf_mr` for the
   GPU-resident control buffers).
4. [ ] **Slice D — extend ADR-0001 admission to DEVX-created QPs:** intercept the
   DEVX QP-create / connect firmware command, resolve the peer, run the same
   fail-closed peer-tenant check. **Gates Slice E.**
5. [ ] **Slice E — validate NVSHMEM IBGDA** end-to-end on the shared VF + GPU slice
   (same-node, then cross-node), mirroring the GPUDirect RDMA validation in ADR-0001.
6. [ ] **Revisit under per-tenant VF/SF** (ADR-0001 Option A): a dedicated VF per
   tenant lets DEVX be allowed within the VF boundary and shrinks Slice D.
