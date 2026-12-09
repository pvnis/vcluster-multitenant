# gVisor RDMA on nv-0 / nv-1 (ConnectX-6 VF, RoCE)

Enables `rdmaproxy` so gVisor (runsc) sandboxes can use the Mellanox VF's RDMA
verbs (libibverbs / NCCL / GPUDirect). Background: [[gvisor-rdma-rdmaproxy]].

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
