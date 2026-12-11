# gpucpd compute-weight enforcement — benchmark results (2026-12-11)

Validation of per-tenant GPU **compute-weight** enforcement on the midori A6000 nodes,
before and after the Sentry-pid fix. Two workloads: a synthetic matmul saturation bench,
and a real vLLM TTFT/TPOT inference bench.

## TL;DR

- **Before the fix:** weights were completely inert — a clean **1:1** split on every
  metric. (Root cause: the deployed runsc announced `sentry_pid=0`, so gpucpd's credit
  planner dropped every weighted tenant. See References.)
- **After the fix, under a genuinely saturated GPU:** weights are respected **almost
  exactly** — synthetic matmul 3:1 → **2.39:1**, and vLLM 3:1 → **3.07:1** (prefill flood,
  `GPU_UTIL` pinned at 100%).
- **The weight effect is only as strong as the contention.** An initial vLLM run divided
  only ~1.3–1.5:1 — but DCGM showed that run never loaded the card past **73% `GPU_UTIL`**
  (avg 8%). The credit scheduler only divides time that two tenants actually fight over; a
  Qwen2.5-1.5B model in eager mode is far too light to saturate an A6000, so there was
  almost nothing to divide. Once the card is saturated the ratio snaps to ~3:1.
- **Takeaway:** always confirm `DCGM_FI_DEV_GPU_UTIL ≈ 100%` for both tenants before
  trusting a weight-ratio measurement.

## Environment

- Node: `midori-nv-1`, 2× RTX A6000 (46 068 MiB/card), driver 610.43.02. Bench card:
  `GPU-4ce9082e`.
- runsc: `9090a21033c8` (gvisor `gpuslicing`, with the CRI Sentry-pid fix).
- gpucpd: `main` `7c806f3` (backfill + pid=0 warning + per-Hello admission log).
- Enforcement path on midori: gpucpd → `/proc/driver/nvidia/gpusched` runlist detach/attach,
  keyed by the Sentry host pid (the in-Sentry computeGate is **off** here — `CUTOVER(gpucpd)`).
  See ADR-0004 for the two-engine distinction.
- Weight knob: pod annotation `dev.gvisor.flag.nvproxy-gpu-weight`. Two tenants pinned to
  one card, **equal HAMi gpucores** so HAMi cannot itself create the asymmetry; the only
  asymmetry is the gpucpd weight.

## Workload 1 — synthetic (matmul saturation)

Two gVisor pods on one card run a tight Torch 4096×4096 matmul loop (continuous SM demand,
no idle gaps), weights 3 and 1. Manifest: `bench/gpucpd-weight/matmul-bench-w.yaml`.

| | w3 (iters/s) | w1 (iters/s) | ratio (target 3:1) |
|---|---|---|---|
| Before fix (pid=0) | — | — | **1.00 : 1** (flat) |
| After fix | ≈110.6 | ≈46.2 | **2.39 : 1** |

A saturating matmul contends every tick, so this is a clean duty-cycle division; 2.39:1
(not exact 3:1) is the credit planner's coarse detach dead-band, matching the ~2.34:1
previously seen on the `fury` reference box.

## Workload 2 — vLLM TTFT/TPOT (Qwen2.5-1.5B)

Two vLLM servers (`--enforce-eager`), weights 3 and 1, one card, equal gpucores. Client
(`bench/gpucpd-weight/bench.py`) drives the OpenAI completions API with **unique
per-request prefixes** (`--unique`) so every request does a real prefill.

### 2a. Saturated run — the real answer

Pure-prefill flood: `--concurrency 96 --prompt-repeat 48 --max-tokens 4 --unique`, both
servers, 150 s. Manifest: `bench/gpucpd-weight/10-vllm-sat.yaml`. **`GPU_UTIL` pinned at
100%** on the bench card for the whole run (`MEM_COPY` ~58% → compute-bound, not
bandwidth-bound).

| | reqs | TTFT md | TPOT md | throughput |
|---|---|---|---|---|
| w3 | 2130 | 6 473 ms | 93.6 ms | 56.8 tok/s |
| w1 | 695 | 19 887 ms | 276.6 ms | 18.5 tok/s |
| **ratio** | **3.06 : 1** | **3.07 : 1** | **2.95 : 1** | **3.07 : 1** |

**Under genuine saturation, vLLM respects a 3:1 weight at 3.07:1** — on every metric. The
low-weight tenant's requests queue ~3× longer (TTFT 19.9 s vs 6.5 s) and it completes ~⅓
the work. This is the headline result.

### 2b. Initial run — under-saturated (do not trust)

First attempt: `--concurrency 16–24`, mixed prefill/decode.

| Scenario | TTFT md | TPOT md | throughput | reqs |
|---|---|---|---|---|
| S1 w3 alone | 388 ms | 55 ms | 273 tok/s | 48 |
| S2 w3 (contended) | 276 ms | 57 ms | 273 tok/s | 64 |
| S2 w1 (contended) | 446 ms | 78 ms | 205 tok/s | 48 |
| S3 w3 (prefill-heavy) | 379 ms | 75 ms | 296 tok/s | 370 |
| S3 w1 (prefill-heavy) | 564 ms | 104 ms | 212 tok/s | 265 |

Divergence only ~1.33–1.49:1 — which initially *looked* like vLLM "not respecting" the
weights. It wasn't. **The card was never loaded.**

### Why 2b under-divided — the diagnosis

Three independent lines of evidence, all pointing at under-saturation:

1. **DCGM `GPU_UTIL` on the bench card peaked at 73% (avg 8%)** during the initial runs,
   while the demo card on the *same node/exporter* was pinned at 100%/avg 84%. In the
   saturated run 2a it held a flat 100%. So the initial workload genuinely under-loaded the
   GPU; it is not a measurement artifact.
2. **Aggregate throughput rose 273 → ~508 tok/s** from one server to two. If one server
   saturated the card, two couldn't nearly double it — there was spare capacity.
3. **Only 4% of planner ticks (37/930) issued the 3-command detach/attach cycling** that
   real contention produces; 76% were steady single-command ticks.

**Mechanism** (`gpucpd/src/compute.rs::plan`): a tenant only accrues/charges credit while
it is a *participant* — `!c.idle`, i.e. the driver reports it actively submitting work
*that tick* — and is detached only when it overdraws past a 4 ms dead-band **and** another
tenant is runnable. On an unsaturated card the two servers interleave in the slack rather
than competing for the same cycles, so neither sustains enough debt to be detached and the
planner has nothing to divide. Saturate the card (2a) and both tenants are active every
tick → continuous contention → clean ~3:1 division.

Secondary factors that *would* blunt the ratio even under load — but were **not** the cause
here — are memory-bound decode (the runlist divides compute time, not HBM bandwidth) and
the inability of a `/proc` runlist detach to preempt a *running* kernel
(`NVIDIA-COMPUTE-ISOLATION.md` CORRECTION 2). The saturated run minimized both by being
prefill-dominated and compute-bound (`MEM_COPY` only 58%), which is why it reached a clean
3:1; a decode-heavy saturated workload would land somewhat lower.

### Enforcement evidence (both workloads)

- Every tenant's Hello carried a **valid non-zero pid** and its weight, ADMITTED.
- gpucpd logged a steady planning loop with detach/attach cycling on the low-weight pid;
  **zero** `pid=0` warnings.

## Reproduce

Rigs in `bench/gpucpd-weight/`. On a node running the fixed runsc + gpucpd, with two free
GPU slots on one card:

```sh
# synthetic
kubectl apply -f bench/gpucpd-weight/matmul-bench-w.yaml

# vLLM — SATURATING run (the one to trust)
kubectl apply -f bench/gpucpd-weight/00-ns-pvc.yaml -f bench/gpucpd-weight/01-fetch-job.yaml
kubectl apply -f bench/gpucpd-weight/10-vllm-sat.yaml -f bench/gpucpd-weight/20-client.yaml
kubectl -n bench-gpucpd exec bench-client -- python3 /bench/bench.py \
  --target w3=http://vllm-a:8000 --target w1=http://vllm-b:8000 \
  --concurrency 96 --duration 150 --warmup 15 --max-tokens 4 --prompt-repeat 48 --unique
```

**Always gate on saturation.** Query DCGM for the run window and confirm the bench card's
`DCGM_FI_DEV_GPU_UTIL ≈ 100%` before trusting the ratio:

```promql
DCGM_FI_DEV_GPU_UTIL{UUID=~"GPU-4ce9082e.*"}   # expect ~100 during the run
DCGM_FI_DEV_MEM_COPY_UTIL{UUID=~"GPU-4ce9082e.*"} # <100 → compute-bound, good
```

Freeing a card may require cordoning the node and evicting GPU tenants off the target card;
the bench pods tolerate the cordon taint and fill the card. Restore (uncordon) afterward.

## References

- Fix: gvisor `fix/gpucpd-announce-sentry-pid` → `gpuslicing` (`9090a2103`, deployed as
  `9090a21033c8`); gpucpd `fix/compute-pid-recovery` → `main` (`7c806f3`).
- Architecture / two engines: **ADR-0004** (gvisor
  `gpuslicing:ADR-0004-compute-enforcement-engines.md`); convergence tracker
  **`pvnis/gpucpd#1`**.
- Prior in-Sentry-computeGate results (the other engine): gvisor
  `website/blog/2026-08-07-gpu-slicing.md`, `GPU-ISOLATION.md`, `NVIDIA-COMPUTE-ISOLATION.md`.
