# gpucpd compute-weight enforcement — benchmark results (2026-12-11)

First validation of per-tenant GPU **compute-weight** enforcement on the midori
A6000 nodes, before and after the Sentry-pid fix. Two workloads: a synthetic
matmul saturation bench, and a real vLLM TTFT/TPOT inference bench.

## TL;DR

- **Before the fix:** weights were completely inert — a clean **1:1** split on every
  metric, both workloads. (Root cause: the deployed runsc announced `sentry_pid=0`,
  so gpucpd's credit planner dropped every weighted tenant. See References.)
- **After the fix:** weights bite. Synthetic matmul at a 3:1 weight divides **2.39:1**;
  real vLLM inference divides **~1.3–1.5:1** and the high-weight tenant is **protected**
  (holds its solo throughput under contention while the low-weight tenant absorbs the
  loss).
- The gap between vLLM (~1.4:1) and matmul (2.39:1) for the same 3:1 weight is expected
  and explained below (bursty, partly memory-bandwidth-bound serving vs. a saturating
  compute loop).

## Environment

- Nodes: `midori-nv-1` (both benches), 2× RTX A6000 (46 068 MiB/card), driver 610.43.02.
- runsc: `9090a21033c8` (gvisor `gpuslicing`, with the CRI Sentry-pid fix).
- gpucpd: `main` `7c806f3` (de-noised; backfill + pid=0 warning + per-Hello admission log).
- Enforcement path on midori: gpucpd → `/proc/driver/nvidia/gpusched` runlist detach/attach,
  keyed by the Sentry host pid (the in-Sentry computeGate is **off** here — `CUTOVER(gpucpd)`).
  See ADR-0004 for the two-engine distinction.
- Weight knob: pod annotation `dev.gvisor.flag.nvproxy-gpu-weight`. Two tenants pinned to
  one card (`nvidia.com/use-gpuuuid`), **equal HAMi gpucores** so HAMi cannot itself create
  the asymmetry; the only asymmetry is the gpucpd weight.

## Workload 1 — synthetic (matmul saturation)

Two gVisor pods on one card run a tight Torch 4096×4096 matmul loop (continuous SM
demand, no idle gaps), weights 3 and 1, equal gpucores. Manifest:
`bench/gpucpd-weight/matmul-bench-w.yaml`.

| | w3 (iters/s) | w1 (iters/s) | ratio (target 3:1) |
|---|---|---|---|
| Before fix (pid=0) | — | — | **1.00 : 1** (flat) |
| After fix | **≈110.6** | **≈46.2** | **2.39 : 1** |

2.39:1 (not an exact 3:1) is the credit planner's coarse detach dead-band — it matches
the ~2.34:1 previously measured on the `fury` reference box. A saturating matmul is the
best case for a time-slice scheduler, so this is the realistic ceiling for this weight.

## Workload 2 — vLLM TTFT/TPOT (Qwen2.5-1.5B)

Two vLLM servers (`vllm serve`, `--enforce-eager --max-model-len 8192 --max-num-seqs 64`),
weights 3 and 1, one card. Client (`bench/gpucpd-weight/bench.py`) drives the OpenAI
completions API with **unique per-request prefixes** (`--unique`) so every request does a
real prefill (defeats the prefix cache). Manifests: `bench/gpucpd-weight/10-vllm-drain.yaml`
(+ `00/01/20-*.yaml`).

| Scenario | TTFT md | TPOT md | throughput | reqs |
|---|---|---|---|---|
| **S1** w3 alone (baseline) | 388 ms | 55 ms | 273 tok/s | 48 |
| **S2** w3 under contention | 276 ms | 57 ms | 273 tok/s | 64 |
| **S2** w1 under contention | 446 ms | 78 ms | 205 tok/s | 48 |
| **S3** w3 prefill-heavy (conc 24, prompt×12) | 379 ms | 75 ms | 296 tok/s | 370 |
| **S3** w1 prefill-heavy | 564 ms | 104 ms | 212 tok/s | 265 |

Divergence under contention: **S2** throughput 1.33:1, TTFT 1.61:1, TPOT 1.37:1;
**S3** throughput 1.39:1, completed-reqs 1.40:1, TTFT 1.49:1. Before the fix: flat 1:1 on
every metric.

### Interpretation

- **The high-weight tenant is protected.** Under contention, w3 holds its *solo* baseline
  throughput (273→273, TTFT actually improves 388→276 ms) while w1 absorbs the entire
  degradation. The scheduler reallocates time rather than adding overhead.
- **Realized ratio ~1.4:1 for a 3:1 weight** (vs matmul's 2.39:1) because LLM serving is
  **bursty** (request scheduling, batching, inter-token gaps leave micro-windows where both
  are served) and **partly HBM-bandwidth-bound** — decode especially. Compute-weight
  time-slicing governs the compute-bound **prefill** (TTFT diverges 1.5–1.6:1) more than
  memory-bound decode (TPOT ~1.37:1).
- A runlist-only detach also cannot preempt a *running* kernel on this GSP
  (`NVIDIA-COMPUTE-ISOLATION.md` CORRECTION 2), which further blunts the ratio under bursty
  load. The in-Sentry computeGate (ADR-0004 Option C) is the path to a sharper, adversarial-
  robust division — tracked in `pvnis/gpucpd#1`.

### Enforcement evidence (both workloads)

- Every tenant's Hello carried a **valid non-zero pid** and its weight, ADMITTED
  (e.g. `weight=3 pid=1177892` / `weight=1 pid=1178001`).
- gpucpd logged a steady planning loop (`2 clients -> N cmds`, ~821 cycles over one run)
  with detach/attach cycling on the low-weight pid; **zero** `pid=0` warnings.

## Reproduce

Rigs live in `bench/gpucpd-weight/`. On a node running the fixed runsc + gpucpd, with two
free GPU slots on one card:

```sh
# synthetic
kubectl apply -f bench/gpucpd-weight/matmul-bench-w.yaml
kubectl -n bench-w logs -f -l bench=hb-w3   # compare iters/s between hb-w3 and hb-w1

# vLLM
kubectl apply -f bench/gpucpd-weight/00-ns-pvc.yaml -f bench/gpucpd-weight/01-fetch-job.yaml
kubectl apply -f bench/gpucpd-weight/10-vllm-drain.yaml -f bench/gpucpd-weight/20-client.yaml
kubectl -n bench-gpucpd exec bench-client -- python3 /bench/bench.py \
  --target w3=http://vllm-a:8000 --target w1=http://vllm-b:8000 \
  --concurrency 24 --duration 60 --warmup 10 --max-tokens 48 --prompt-repeat 12 --unique
```

Freeing a card may require cordoning the node and evicting GPU tenants off the target
card; the bench pods tolerate the cordon taint and fill the card. Restore afterward.

## References

- Fix: gvisor `fix/gpucpd-announce-sentry-pid` → `gpuslicing` (`9090a2103`, deployed as
  `9090a21033c8`); gpucpd `fix/compute-pid-recovery` → `main` (`7c806f3`).
- Architecture / why two engines, and why the ratio is blunted: **ADR-0004** (gvisor
  `gpuslicing:ADR-0004-compute-enforcement-engines.md`); convergence tracker
  **`pvnis/gpucpd#1`**.
- Prior in-Sentry-computeGate results (the other engine): gvisor
  `website/blog/2026-08-07-gpu-slicing.md`, `GPU-ISOLATION.md`, `NVIDIA-COMPUTE-ISOLATION.md`.
