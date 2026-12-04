# Kernel upgrade on the GPU nodes (nv-0, nv-1): 6.8.0-88 → 6.8.0-149

Runbook to move the NVIDIA GPU nodes from the pinned `6.8.0-88-generic` to
`6.8.0-149-generic`, rebuilding the out-of-tree NVIDIA driver for the new kernel
in the same pass.

**Why.** The RDMA work ([../../HETEROGENEOUS-GPUS.md], the ConnectX-6 VF path)
needs the guest RDMA stack (`mlx5_ib` / `ib_uverbs`), which lives in
`linux-modules-extra`. On `6.8.0-88` that package is **gone from the archive**
(`Candidate: (none)`), so the modules can't be installed. On `6.8.0-149` the
package **is** available and **does** carry them (verified 2026-12-03:
`linux-modules-extra-6.8.0-149-generic` contains `mlx5/mlx5_ib.ko` and
`core/ib_uverbs.ko`). Moving to -149 also realigns the GPU nodes with the rest
of the fleet (cp/eye nodes already run -149).

> The kernel on these nodes is intentionally **pinned** (`apt-mark hold`) because
> the NVIDIA driver is an **out-of-tree, hand-built fork** — not DKMS — so it
> does not auto-rebuild on a kernel change. A kernel bump therefore *must* be
> paired with a driver rebuild. See `BAREMETAL-DEPLOYMENT.md`.

---

## Target decision

**`6.8.0-149-generic`** (recommended, chosen).

- Same 6.8 series as the working -88 → minimal kernel-API delta → lowest risk the
  `610.43.02` open/`gpuslicing` driver fork needs source changes to build.
- `linux-modules-extra-6.8.0-149` is installable and carries `mlx5_ib`/`ib_uverbs`.
- Matches cp/eye nodes.

Alternative (not chosen): **7.0.x** (as on midori-amd-0). On 7.0 every module
ships in base `linux-modules` (no `-extra`), but the 6.8→7.0 jump is a large
kernel-API change with higher risk to the out-of-tree driver. Only go there if
7.0 is wanted for other reasons.

**Scope:** only the **kernel modules** (the `nvidia-ghost` driver) must be
rebuilt. **gVisor / `runsc` is userspace and is NOT rebuilt** — it talks to the
driver by ioctl and the driver version stays `610.43.02`.

---

## Verified current state (2026-12-03)

| Item | nv-0 / nv-1 |
|---|---|
| Kernel | `6.8.0-88-generic`, **held** (`linux-image/headers/modules-6.8.0-88` + `linux-*-generic` metas) |
| Installed kernels | only -88 |
| NVIDIA driver | `610.43.02` open, `nvidia-ghost` fork (`pvnis/open-gpu-kernel-modules` @ `gpuslicing`), **not DKMS** |
| Driver modules | `/lib/modules/6.8.0-88-generic/updates/nvidia-ghost/*.ko`, srcversion `FBBE1E6A…` |
| Boot mode | **legacy BIOS, no Secure Boot** → unsigned modules load (no signing step) |
| Toolchain | gcc, make, depmod, modprobe present |
| Driver source | `/home/ubuntu/open-gpu-kernel-modules` present on-node |
| Persistence | `/etc/modules-load.d/nvidia.conf` (nvidia, nvidia-uvm, nvidia-modeset); `/etc/modprobe.d/nvidia-ghost.conf` (`options nvidia GhostTpcCount=0`) |
| VF | ConnectX-6 SR-IOV VF `ens7` (`mlx5_core`), carries CephFS VLANs 10.100.0-2.x; `rdma system` already `netns shared` |

---

## Pre-flight (before touching a node)

- [x] **`mlx5_ib` is in the target package** — verified in `linux-modules-extra-6.8.0-149-generic`.
- [x] **No Secure Boot** — legacy BIOS; unsigned out-of-tree modules are fine.
- [x] **Toolchain + driver source present** on nv-0 (`/home/ubuntu/open-gpu-kernel-modules`). **Confirm the same on nv-1.**
- [ ] **PF-side VF-RDMA enabled on the hypervisor.** HARD DEPENDENCY, not visible
      from inside the VM: if the host PF did not enable RDMA on the VF, `mlx5_ib`
      will load but **no `/dev/infiniband` device appears**. Confirm with the VM
      host owner before the window (`mlxconfig`/`devlink`/`ip link show` VF
      `rdma` on the PF) — otherwise the upgrade gets the module but not RDMA.
- [ ] **Snapshot the deployed driver ref** to rebuild the same: README says
      `gpuslicing 423ceb90`; on-node `modinfo nvidia | grep srcversion` →
      `FBBE1E6A…`. Confirm the source tree is on that commit.
- [ ] **Maintenance window + tenant notice** — these are shared prod nodes
      (tenant control planes under runsc, GPU slicing, CephFS over the VF).

---

## Procedure — one node at a time, **nv-1 first (canary)**, then nv-0

All steps are **user-run on the node** (root). Keep -88 installed throughout as
the rollback path.

### 1. Drain
```bash
kubectl cordon midori-nv-1
kubectl drain midori-nv-1 --ignore-daemonsets --delete-emptydir-data --force --grace-period=60
```
Expect tenant GPU pods and any tenant control planes on this node to move/stop
for the window. CephFS PVCs on the node detach with the pods.

### 2. Install the new kernel (keep -88)
```bash
# Sanity first (2026-12-04 `apt-mark showhold` came back empty on a probe -- confirm
# the holds and the actually-booted kernel before changing anything):
uname -r                      # expect 6.8.0-88-generic
apt-mark showhold             # expect the -88 image/headers/modules + the metas
K88="linux-image-6.8.0-88-generic linux-headers-6.8.0-88-generic linux-modules-6.8.0-88-generic"
sudo apt-mark unhold $K88 linux-image-generic linux-headers-generic linux-modules-6.8.0-88-generic linux-generic
sudo apt-get update
sudo apt-get install -y \
  linux-image-6.8.0-149-generic linux-headers-6.8.0-149-generic \
  linux-modules-6.8.0-149-generic linux-modules-extra-6.8.0-149-generic
# DO NOT purge -88. Make -149 the default but leave -88 as a GRUB entry.
```

### 3. Reboot into -149
```bash
sudo reboot        # select/confirm 6.8.0-149-generic
# after boot: uname -r  -> 6.8.0-149-generic
```

### 4. Rebuild the nvidia-ghost driver for -149
Build the `gpuslicing` fork against the new kernel and install into the
per-kernel `updates/nvidia-ghost/` path, then run the module reload sequence.
Exact build + reload steps are in `b300/README.md` ("Deploying the fixes") and
`SETUP.md`; summary:
```bash
cd /home/ubuntu/open-gpu-kernel-modules
# CONFIRM the build ref first: this tree is on the deployed `gpuslicing` commit
# (README: 423ceb90; on-node `modinfo nvidia | grep srcversion` -> FBBE1E6A...).
# NOTE 2026-12-04: `git` state was unreadable on nv-0 (git may not be installed, or
# this is an export, not a checkout) -- verify the tree/ref before building, and
# install `git` if the checkout step is needed.
git checkout gpuslicing   # if a git checkout; no local edits needed
# build modules against 6.8.0-149 headers (see SETUP.md / DRIVER-CHANGES.md for flags)
# reload sequence:
sudo /usr/local/bin/k3s-killall.sh
sudo systemctl stop runsc-gpu-scheduler nvidia-dcgm nvidia-fabricmanager nvidia-persistenced
sudo rmmod nvidia_uvm nvidia_modeset nvidia   # (unload in dependency order)
sudo mkdir -p /lib/modules/6.8.0-149-generic/updates/nvidia-ghost
sudo cp <built>/*.ko /lib/modules/6.8.0-149-generic/updates/nvidia-ghost/
sudo depmod -a
sudo modprobe nvidia         # honors /etc/modprobe.d/nvidia-ghost.conf (GhostTpcCount=0)
sudo systemctl start nvidia-fabricmanager   # wait for fabric "Completed"
sudo systemctl start nvidia-persistenced nvidia-dcgm runsc-gpu-scheduler
sudo systemctl start k3s     # or k3s-agent
```
`/etc/modules-load.d/nvidia.conf` and `/etc/modprobe.d/nvidia-ghost.conf` are
kernel-agnostic and carry over; the per-kernel `.ko`s + `depmod` give persistence.

### 5. Load the RDMA stack (now available)
```bash
sudo modprobe mlx5_ib ib_uverbs
echo -e "mlx5_ib\nib_uverbs" | sudo tee /etc/modules-load.d/rdma.conf   # persist
# verify:
ls -l /dev/infiniband/            # expect uverbs0, rdma_cm
rdma link show                    # expect a link on the ConnectX VF
ibv_devinfo                       # expect mlx5_0 PORT_ACTIVE  (install rdma-core if ibv_* absent)
```
If `/dev/infiniband` is still empty here, the PF-side VF-RDMA gate (pre-flight)
is not enabled — stop and resolve that with the hypervisor owner.

### 5b. Persist the VIP return-path routing (the reboot wiped it)
The `ip rule` + `table 106` that source-routes LB-VIP replies out the BGP uplink
is **runtime-only** and was wiped by the reboot in step 3. Install the persistent
netplan now (node is drained, so the fabric reconcile is harmless). Verified
2026-12-04: on the GPU nodes the live `/etc/netplan/60-fabric-<node>.yaml` is the
plain generated file (no routing-policy), so this is a clean **additive** overwrite.
```bash
# from the repo checkout; copy to THIS node's existing per-node path (NOT 60-fabric.yaml)
sudo cp fabric-netplan.d/60-fabric-nv-1.yaml /etc/netplan/60-fabric-nv-1.yaml   # use -nv-0 on nv-0
sudo chmod 600 /etc/netplan/60-fabric-nv-1.yaml
sudo netplan generate && sudo netplan apply
# verify the rule is back AND now persistent:
ip rule show | grep '119.15.113.128/26 lookup 106'
ip route show table 106            # -> default via 10.100.0.1 dev enp0s7.106
```
(cp-0 is the only node whose fabric file is hand-edited (`60-fabric.yaml`, 3102 B)
and must be **merged by hand**, not overwritten — but cp-0 is not a GPU node and
not part of this upgrade.)

### 6. Verify the node is whole
```bash
nvidia-smi                        # driver 610.43.02, all GPUs present
nvidia-smi topo -m                # PCI topology (uses rdma.CollectGPUs path)
kubectl get node midori-nv-1 -o wide   # Ready, kernel 6.8.0-149
# schedule a HAMi GPU test pod; confirm it runs
# confirm a tenant control plane on this node is healthy under runsc
# confirm CephFS mounts over the VF
```

### 7. Re-pin and return to service
```bash
sudo apt-mark hold \
  linux-image-6.8.0-149-generic linux-headers-6.8.0-149-generic \
  linux-modules-6.8.0-149-generic linux-modules-extra-6.8.0-149-generic \
  linux-image-generic linux-headers-generic linux-generic
kubectl uncordon midori-nv-1
```
Bake in and watch ~24h before doing **nv-0** (repeat 1–7).

---

## Rollback

If the driver won't build or GPUs don't initialize on -149:
```bash
sudo reboot        # select the 6.8.0-88-generic GRUB entry (still installed)
# -88's nvidia-ghost modules are untouched -> node returns to known-good
sudo apt-mark hold <the -88 packages>
kubectl uncordon midori-nv-1
```
No data loss: -88 kernel + its driver modules were never removed.

---

## Risks / open items

- **Shared prod nodes** → strictly one at a time, real drain, maintenance window.
- **PF VF-RDMA enablement (hypervisor)** is the one gate not verifiable from the
  guest; without it the upgrade yields `mlx5_ib` but no IB device.
- `mlx5_ib` adds the RoCE personality alongside `ens7`'s Ethernet/CephFS netdev
  (normally non-disruptive); the reboot itself drops that node's storage for the
  window (drain covers it).
- Enabling `rdmaproxy` in gVisor and the SR-IOV/RDMA CNI plumbing are **separate
  follow-on steps** — this runbook only makes the host RDMA stack exist. Set
  `rdmaproxy=true` in `/etc/runsc/config.toml` and wire the device plugin after
  `/dev/infiniband/uverbs0` is confirmed. See [HETEROGENEOUS-GPUS.md].

<!-- Verified facts gathered 2026-12-03 via read-only `kubectl debug node/` pods. -->
