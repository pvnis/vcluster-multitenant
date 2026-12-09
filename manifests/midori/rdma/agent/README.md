# rdma-tenant-agent

The per-node agent of **ADR-0001** (`docs/gvisor-rdma`). On a shared ConnectX VF
with **no per-tenant VPC**, RDMA tenant isolation is enforced at connection setup
by gVisor's `rdmaproxy`: at `modify_qp`→RTR it asks "does the peer QP belong to
my tenant?" This agent answers that.

## What it does

- **Local Unix socket** (`/run/rdmaproxy/agent.sock`) — the node's `rdmaproxy`
  (sentry) connects here to:
  - `Register(qpn, tenant)` when a QP is created (overwrite-on-create keeps the
    map reflecting the current owner — the security-critical invariant),
  - `Deregister(qpn)` on destroy,
  - `Query(dgid, qpn)` at RTR to resolve a peer's tenant.
  Wire protocol matches `pkg/sentry/devices/rdmaproxy/registry.go` (length-
  prefixed, native-endian; same host, so endianness matches).
- **QPN→tenant table** — in memory only (high-churn: a NCCL job is O(ranks²)
  QPs; never persisted, never in etcd).
- **node→GID directory** — reads the VF's RoCEv2 GID from sysfs and publishes it
  (plus this agent's URL) as annotations on its own `Node`; polls all Nodes to
  map a peer `dgid → owning node`. This is the only state kept in Kubernetes
  (low-churn). Uses the in-cluster REST API directly (no client-go dependency).
- **agent↔agent `/resolve`** — when a `Query`'s `dgid` is a remote node, the
  local agent forwards to that node's agent (bearer-token auth, pod network,
  restricted by NetworkPolicy).

Resolution: `Query(dgid, qpn)` → `dgid→node`; if local, read the table; else ask
that node's agent. Unknown GID or unreachable peer ⇒ not-found/error ⇒ the sentry
**fails closed** (refuses the connection).

## Build & deploy

```sh
# build + push to the in-cluster registry (from this dir)
docker build -t 127.0.0.1:30500/rdma-tenant-agent:latest .
docker push 127.0.0.1:30500/rdma-tenant-agent:latest

kubectl label node midori-nv-0 midori-nv-1 midori.rdma/agent=true
kubectl -n kube-system create secret generic rdma-tenant-agent-peer \
  --from-literal=token="$(openssl rand -hex 32)"
kubectl apply -f k8s/rbac.yaml -f k8s/daemonset.yaml -f k8s/networkpolicy.yaml
```

Then the sandbox side activates by setting the platform annotation
`dev.gvisor.rdma.tenant=<tenant-id>` on the pod (read by `runsc` boot), with the
agent socket at the default `/run/rdmaproxy/agent.sock`.

## Configuration (env)

| Var | Default | Meaning |
|-----|---------|---------|
| `NODE_NAME` / `POD_IP` | (downward API) | node identity / agent URL host |
| `SOCKET_PATH` | `/run/rdmaproxy/agent.sock` | sentry-facing Unix socket |
| `PEER_LISTEN` / `PEER_PORT` | `:8099` / `8099` | agent↔agent endpoint |
| `IB_DEVICE` / `IB_PORT` | `mlx5_0` / `1` | the VF's RDMA device/port |
| `IB_NDEV` | *(unset)* | RDMA VLAN netdev filter (e.g. `enp0s7.106`) |
| `SYSFS_ROOT` | `/sys` | sysfs mount (container: `/host-sys`) |
| `PEER_TOKEN_FILE` | `/etc/rdma-agent/token` | agent↔agent shared secret |

## Security notes / limitations (first cut)

- **Overwrite-on-create** is the invariant that keeps the map correct across QPN
  reuse; explicit per-sandbox teardown GC (`dropSandbox`) exists but is not yet
  driven by a teardown signal — unreferenced stale entries are a memory-hygiene
  issue, not a cross-tenant hole (a stale entry resolves to a *dead* tenant).
- Agent↔agent auth is a **shared bearer token + NetworkPolicy**; **mTLS is the
  intended hardening**.
- `node→GID` refresh is a 30s poll (nodes are low-churn); a watch is a later
  optimization.
- Not yet run against a live cluster; core logic (`proto`, `table`, `resolver`,
  `parseGID`) is unit-tested (`go test ./...`).
