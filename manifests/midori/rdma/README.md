# gVisor RDMA on nv-0 / nv-1 (ConnectX-6 VF, RoCE)

Enables `rdmaproxy` so gVisor (runsc) sandboxes can use the Mellanox VF's RDMA
verbs (libibverbs / NCCL / GPUDirect). Background: [[gvisor-rdma-rdmaproxy]].

**Tenant isolation model:** this enablement is scoped to RDMA *within* a single
tenant's trust domain. How cross-tenant memory isolation is enforced (rdmaproxy
as a control-path admission layer on the shared VF, GID/VLAN as the tenant label,
HCA PD/rkey as backstop) is decided in
[../../docs/gvisor-rdma/ADR-0001-rdmaproxy-tenant-isolation.md](../../docs/gvisor-rdma/ADR-0001-rdmaproxy-tenant-isolation.md).
The ADR's Action Items are the acceptance criteria for finishing the rdmaproxy
work below — not just a working `ibv_devinfo`.

Hardware: each node has one `ConnectX Family mlx5Gen Virtual Function`
(`15b3:101e`), RoCE (Ethernet link_layer), bound to netdev `ens7`. Kernel
`6.8.0-88-generic`.

## Phase 1 — host RDMA stack  ✅ DONE (2026-12-09, both nodes)

The archive dropped `linux-modules-extra-6.8.0-88`, so `mlx5_ib`/`ib_uverbs`
were absent. Rather than the kernel upgrade in `../KERNEL-UPGRADE.md`, the
**official prebuilt `-88` modules** were fetched from Launchpad and installed
(no reboot, exact vermagic match, `mlx5_core` not reloaded → `ens7`/storage/VIP
VLANs never dropped):

```sh
# on each node (what was done, for the record / to reproduce on a fresh node)
apt-get install -y --no-install-recommends ubuntu-dev-tools dpkg-dev
pull-lp-debs linux-modules-extra-6.8.0-88-generic 6.8.0-88.89     # 108 MiB from launchpadlibrarian
dpkg-deb -x linux-modules-extra-*_amd64.deb x
cp -a x/lib/modules/6.8.0-88-generic/kernel/. /lib/modules/6.8.0-88-generic/kernel/   # whole tree: mlx5_ib needs macsec
depmod -a 6.8.0-88-generic
modprobe mlx5_ib
echo mlx5_ib > /etc/modules-load.d/mlx5-rdma.conf                 # persist across reboot
apt-get install -y --no-install-recommends rdma-core ibverbs-providers ibverbs-utils
```

Verified on both nodes: `rdma link` → `link mlx5_0/1 state ACTIVE physical_state
LINK_UP netdev ens7`; `ibv_devinfo` → `mlx5_0 … PORT_ACTIVE`, fw `24.46.1006`.
The port being ACTIVE confirms the hypervisor PF has exposed RDMA on the VF.

## Phase 2 — enable rdmaproxy in runsc  ⛔ NODE STEP (run on nv-0 AND nv-1)

The repo source of truth `../runsc-config.toml` already carries the line; apply
it to the live node file. The shim reads this file **at container-create**, so
there is **no restart** and it affects **only newly-created sandboxes**; it is
inert for pods that don't request an RDMA device, so running GPU/tenant
sandboxes are unaffected.

```sh
sudo cp -a /etc/runsc/config.toml /etc/runsc/config.toml.bak-$(date +%F)
# add  rdmaproxy = "true"  under [runsc_config]:
sudo sed -i '/^\[runsc_config\]/a\  rdmaproxy = "true"' /etc/runsc/config.toml
grep -n rdmaproxy /etc/runsc/config.toml     # confirm
```

Revert: `sudo cp -a /etc/runsc/config.toml.bak-YYYY-MM-DD /etc/runsc/config.toml`.

## Phase 3 — expose the device + prove it

1. Build & push the tiny verbs-tools image (see `ibv-test.Dockerfile`) to the
   in-cluster registry as `127.0.0.1:30500/ibv-test:latest`.
2. Apply the device plugin (advertises `rdma/hca_shared`, injects
   `/dev/infiniband/*` into requesting pods). If ghcr is unreachable from the
   nodes, mirror its image into the in-cluster registry first.
   ```sh
   kubectl apply -f 10-rdma-shared-dp.yaml
   kubectl -n kube-system rollout status ds/rdma-shared-dp
   kubectl get nodes -o json | jq '.items[] | {name:.metadata.name, rdma:.status.allocatable["rdma/hca_shared"]}'
   # expect rdma/hca_shared allocatable on nv-0 and nv-1
   ```
3. Run the proof pod and read its log:
   ```sh
   kubectl apply -f 20-gvisor-rdma-test.yaml
   kubectl wait --for=condition=Ready pod/gvisor-rdma-test --timeout=120s
   kubectl logs gvisor-rdma-test
   ```
   PASS = inside the gVisor sandbox, `/dev/infiniband/uverbs0` is present and
   `ibv_devinfo` reports `mlx5_0 … PORT_ACTIVE`. That means rdmaproxy is proxying
   the verbs ioctls into the sandbox.
   ```sh
   kubectl delete -f 20-gvisor-rdma-test.yaml    # cleanup
   ```

## Cross-node test: two pods, each a GPU slice + RDMA (nv-0 ↔ nv-1)

Yes — this is the real validation. `30-gpu-rdma-pair.yaml` runs one gVisor pod on
each node, each with a HAMi GPU slice **and** `rdma/hca_shared`. Stage it so each
layer is isolated:

**The one real unknown is the cross-node RoCE data path** between the two VFs
(fabric L2/L3 + PFC/ECN). Settle it FIRST with a host↔host run (no k8s, no gVisor):

```sh
# find the RoCEv2 GID index whose netdev is the VLAN that both nodes share
# (10.100.0.0/24: nv-0=.110, nv-1=.111). Run on either node:
for i in /sys/class/infiniband/mlx5_0/ports/1/gids/*; do idx=${i##*/};
  g=$(cat "$i"); [ "$g" = 0000:0000:0000:0000:0000:0000:0000:0000 ] && continue;
  echo "gidx=$idx type=$(cat /sys/class/infiniband/mlx5_0/ports/1/gid_attrs/types/$idx 2>/dev/null) ndev=$(cat /sys/class/infiniband/mlx5_0/ports/1/gid_attrs/ndevs/$idx 2>/dev/null) gid=$g"; done
# pick the entry with type "RoCE v2" and ndev = enp0s7.106 -> that gidx is <G>

# nv-0 host (server):     ib_write_bw -d mlx5_0 -x <G> -F
# nv-1 host (client):     ib_write_bw -d mlx5_0 -x <G> -F 10.100.0.110
```

If that reports a BW number, the fabric is good and any pod-level failure is the
gVisor/plugin layer. If it hangs, the RoCE fabric between the VFs needs fixing
(PFC / routing) — independent of midori.

**Then the pod↔pod test:**

1. Build & push the perftest image (`perftest.Dockerfile`) to
   `127.0.0.1:30500/perftest:latest`.
2. Ensure Phase 2 (rdmaproxy) + `10-rdma-shared-dp.yaml` are applied.
3. `kubectl apply -f 30-gpu-rdma-pair.yaml` ; wait both Ready.
4. Confirm each sandbox sees the device: `kubectl exec rdma-gpu-nv0 -- ibv_devinfo | grep -E 'hca_id|state'` → `mlx5_0 … PORT_ACTIVE`.
5. Run the transfer. The ib_write_bw TCP handshake goes over the **pod network**
   (Cilium routes pod→pod across nodes); the RDMA data path uses the **GID** (`-x <G>`),
   so point the client at the server **pod IP** for the handshake:
   ```sh
   SRV=$(kubectl get pod rdma-gpu-nv0 -o jsonpath='{.status.podIP}')
   kubectl exec rdma-gpu-nv0 -- ib_write_bw -d mlx5_0 -x <G> -F &     # server
   kubectl exec rdma-gpu-nv1 -- ib_write_bw -d mlx5_0 -x <G> -F "$SRV" # client
   ```
   PASS = a bandwidth table prints on the client → RDMA worked between two gVisor
   sandboxes on different nodes, each also holding a GPU slice.
6. Cleanup: `kubectl delete -f 30-gpu-rdma-pair.yaml`.

### GPUDirect (RDMA straight from GPU memory)

The distro perftest is not CUDA-enabled, so steps above move **host** memory. For
true GPUDirect RDMA (dma-buf path, which gVisor rdmaproxy supports), use a
CUDA-enabled perftest and add `--use_cuda=0` to both sides:
`ib_write_bw -d mlx5_0 -x <G> --use_cuda=0 -F [SRV]`. Build perftest from source
with `./autogen.sh && ./configure --enable-cuda --with-cuda=/usr/local/cuda` in a
CUDA devel image, or use the MOFED/DOCA perftest. GPUDirect also needs the
`nvidia-peermem`/dma-buf path available to the VF — verify on the host first.

## Troubleshooting: rdmaproxy not activating (observed 2026-12-09)

Status after Phases 1-3 on nv-1: host RDMA works, the device plugin **correctly
injects** `/dev/infiniband/{uverbs0,rdma_cm,umad0,issm0}` into the gVisor sandbox
(verified), but inside the sandbox `/sys/class/infiniband` is **absent** and
`ibv_devinfo` returns **"Function not implemented" (ENOSYS)** — i.e. runsc's
rdmaproxy is not materialising the RDMA device, even though:

- `rdmaproxy = "true"` is set under `[runsc_config]` in `/etc/runsc/config.toml`
  (same quoting as the working `nvproxy-*` flags), and the sandbox was created
  after that edit;
- the `containerd-shim-runsc-v1` binary **does** contain the `rdmaproxy` option
  (and `allow-flag-override`), so the key is not an unknown-field drop;
- the host side is fully up (`rdma link` ACTIVE, `ibv_devinfo` = PORT_ACTIVE).

### Diagnosed 2026-12-09 (debug-log is enabled on nv-1, `/var/log/runsc/<id>.log`)

Root cause is **in the runsc build's rdmaproxy, not our config/wiring.** Reading
the gvisor-rdma-test sandbox's boot log proved:

- `--rdmaproxy=true` reaches **every** layer: `runsc create`, the `runsc-sandbox
  … boot …` sentry invocation, and `runsc-gofer`. So the config-file flag is
  plumbed correctly end-to-end — NOT a dropped key, NOT a quoting issue, and the
  config path needs **no** `allow-flag-override`.
- The sentry boot even reports `NVProxyCaps=compute,utility,rdma`.
- But the sentry logs **no rdmaproxy activity at all** — no device init, no
  uverbs handling, no `/sys/class/infiniband` synthesis.
- The in-sandbox `/dev/infiniband/uverbs0` carries the **real host major:minor
  (231:192)** → it's a generic gofer **passthrough** device node, not a
  gVisor-synthesised proxy device. A passthrough char device has no ioctl
  implementation in the sentry ⇒ `ibv_*` → ENOSYS.

**CONFIRMED FROM SOURCE 2026-12-09.** The runsc fork's `--rdmaproxy` is sysfs-only
and explicitly WIP. `runsc/config/flags.go` registers it as *"WIP: enable RDMA
support…"* and `runsc/config/config.go` says it *"currently gates only the RDMA
device sysfs topology; the verbs device proxy that makes it usable is still in
development."* The whole fork has two RDMA commits (sysfs-topology + GPU PCI
topology) and **no verbs-ioctl proxy** — zero uverbs-ioctl handlers across all six
local gVisor branches. So the sandbox can *discover* the device via `/sys` but the
`/dev/infiniband/uverbs0` node is a raw gofer passthrough (host 231:192) with no
sentry handler ⇒ verbs ioctls ENOSYS. The missing sysfs in our test means the
deployed binary is at/before the sysfs commit; even with it, verbs would still
ENOSYS. This is **not a bug and not fixable by node config or the device plugin** —
the verbs device proxy must be built.

**Next step is a gVisor feature build (the verbs device proxy), not a node-config
change.** The verbs-ioctl forwarding + doorbell/BAR mmap handling in the sentry
has to be written; the sysfs scaffolding (`pkg/rdma`, `pkg/sentry/fsimpl/sys/
rdma.go`) is already there to build on. Scope + the tenant-isolation requirements
for that proxy are in
[../../docs/gvisor-rdma/ADR-0001-rdmaproxy-tenant-isolation.md](../../docs/gvisor-rdma/ADR-0001-rdmaproxy-tenant-isolation.md)
(Action Item 0 is the gating fund/scope decision).

What is NOT the problem: host driver (done), device scheduling/injection (works),
flag plumbing (verified). See [[gvisor-rdma-rdmaproxy]].

## Notes / gotchas

- `mlx5_ib` depends on `macsec` (symbol `macsec_netdev_is_offloaded`), also in
  modules-extra — install the whole `kernel/` tree, not just `drivers/infiniband/`.
- `rdma system` is `netns shared`, so the single shared VF's RDMA device is
  visible in pod netns without moving a netdev. Once rdmaproxy owns the RDMA
  interface, gVisor's netstack excludes it (RDMA only; no regular in-sandbox IP
  on that device).
- The runsc `nvproxy-gpu-scheduler-socket` fail-closed gate applies to **GPU**
  sandboxes; the no-GPU proof pod is not gated by it.
- To combine RDMA with GPU in one sandbox, request both the GPU (HAMi) and
  `rdma/hca_shared` in the same pod.
