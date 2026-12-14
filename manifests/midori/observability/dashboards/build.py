#!/usr/bin/env python3
"""Generates midori's Grafana dashboards (JSON) next to this file.

    python3 build.py

tenant-overview.json  every tenant org: its pods, quota, GPU slice, network
                      drops and logs, by the names the tenant itself uses.
tenant-serving.json   tenant orgs that serve models (vLLM): load, latency,
                      KV cache, tokens.
admin-midori.json     the admin org: GPUs, the slicing broker, the services
                      that fail closed, per-tenant usage, alerts.

Tenant dashboards query datasources uid "prom" and "loki", which in a tenant
org are that tenant's prom-label-proxy and Loki tenant; every query is
therefore pinned to the tenant whatever it says.

gVisor note: cAdvisor sees a gVisor sandbox as ONE pod-level cgroup, with no
per-container series, so CPU/memory here use container="" -- dashboards that
filter container!="" (as kube-prometheus's do) show gVisor pods as empty.
"""
import json, os

HERE = os.path.dirname(os.path.abspath(__file__))
PROM = {"type": "prometheus", "uid": "prom"}
LOKI = {"type": "loki", "uid": "loki"}

# Node-exporter series (incl. the broker's textfile metrics) carry only
# instance=<ip>:9100; this adds the node's name.
NODENAME = '* on (instance) group_left (nodename) node_uname_info'
# The broker names a GPU by PCI address (0000:00:05.0), DCGM by node + index
# with pci_bus_id 00000000:00:05.0. This joins the two on node and bus, so a
# GPU reads "midori-nv-0 gpu0" in every panel.
GPU_INDEX = ('* on (nodename, bus) group_left (gpu) (label_replace(label_replace('
             'max by (hostname, pci_bus_id, gpu) (DCGM_FI_DEV_FB_USED), "nodename", "$1", "hostname", "(.+)"), '
             '"bus", "$1", "pci_bus_id", "0+:(.+)") * 0 + 1)')

# GPU memory a pod HOLDS, per (namespace, pod): a slice counts its
# nvidia.com/gpumem (per device) x its GPUs; a pod with GPUs but no gpumem
# holds whole cards, counted at a card's full memory. Running pods only, and
# max-by-labels first so two kube-state-metrics instances during a restart
# cannot double-count (they did: 41 GB spikes for one 20 GiB pod).
CARD_MIB = 46068  # RTX A6000; change if the cards change
def gpu_alloc(by):
    lim = lambda r: f'max by (namespace, pod, container) (kube_pod_container_resource_limits{{resource="{r}", namespace=~"tenant-.+"}})'
    return (f'sum by ({by}) ((({lim("nvidia_com_gpumem")} * on (namespace, pod, container) {lim("nvidia_com_gpu")}) '
            f'or on (namespace, pod, container) {lim("nvidia_com_gpu")} * {CARD_MIB}) '
            f'* on (namespace, pod) group_left () max by (namespace, pod) (kube_pod_status_phase{{phase="Running", namespace=~"tenant-.+"}} == 1))')
def per_pod_running(resource):
    return (f'sum by (namespace, pod) (max by (namespace, pod, container) (kube_pod_container_resource_limits{{resource="{resource}", namespace=~"tenant-.+"}}) '
            f'* on (namespace, pod) group_left () max by (namespace, pod) (kube_pod_status_phase{{phase="Running", namespace=~"tenant-.+"}} == 1))')

# AMD GPU VRAM a pod HOLDS, per namespace: its amd.com/gpu-vram-mib request
# (512-MiB units) x 512 MiB, running pods only. There is no AMD utilisation
# exporter (no DCGM equivalent), so this is allocation, not physical use.
AMD_UNIT_MIB = 512
def amd_alloc(by):
    lim = 'max by (namespace, pod, container) (kube_pod_container_resource_limits{resource="amd_com_gpu_vram_mib", namespace=~"tenant-.+"})'
    return (f'sum by ({by}) ({lim} * {AMD_UNIT_MIB} '
            f'* on (namespace, pod) group_left () max by (namespace, pod) (kube_pod_status_phase{{phase="Running", namespace=~"tenant-.+"}} == 1))')

# Host pod name -> the tenant's own pod name, via kube-state-metrics.
VPOD = ('* on (namespace, pod) group_left (vpod) '
        'label_replace(max by (namespace, pod, annotation_vcluster_loft_sh_object_name) '
        '(kube_pod_annotations{annotation_vcluster_loft_sh_object_name!=""}), '
        '"vpod", "$1", "annotation_vcluster_loft_sh_object_name", "(.+)")')


class Board:
    def __init__(self, uid, title, tags):
        self.uid, self.title, self.tags = uid, title, tags
        self.panels, self.y, self.next_id = [], 0, 1

    def row(self, title):
        self.panels.append({"type": "row", "title": title, "id": self._id(), "collapsed": False,
                            "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1}})
        self.y += 1

    def _id(self):
        self.next_id += 1
        return self.next_id

    def add(self, panels, h=8):
        """panels: list of (width, panel dict) laid out left to right."""
        x = 0
        for w, p in panels:
            p["id"] = self._id()
            p["gridPos"] = {"x": x, "y": self.y, "w": w, "h": h}
            self.panels.append(p)
            x += w
        self.y += h

    def json(self, variables=()):
        return {"uid": self.uid, "title": self.title, "tags": self.tags, "schemaVersion": 39,
                "editable": True, "time": {"from": "now-6h", "to": "now"}, "refresh": "30s",
                "templating": {"list": list(variables)}, "panels": self.panels}


def ts(title, targets, unit="short", ds=PROM, stack=False, desc=None, legend_calc="lastNotNull"):
    p = {"type": "timeseries", "title": title, "datasource": ds,
         "fieldConfig": {"defaults": {"unit": unit, "custom": {"fillOpacity": 10,
                         "stacking": {"mode": "normal" if stack else "none"}}}, "overrides": []},
         # Legend sorted by series name by default, so "midori-nv-0 gpu0" comes
         # before "midori-nv-0 gpu1" before "midori-nv-1 gpu0" -- node, then GPU.
         # Without it the order is whatever Prometheus returns.
         "options": {"legend": {"displayMode": "table", "placement": "right", "calcs": [legend_calc],
                                "sortBy": "Name", "sortDesc": False},
                     "tooltip": {"mode": "multi"}},
         "targets": [{"refId": chr(65 + i), "expr": e, "legendFormat": l, "datasource": ds}
                     for i, (e, l) in enumerate(targets)]}
    if desc:
        p["description"] = desc
    return p


def stat(title, expr, unit="short", thresholds=None, desc=None, legend=""):
    p = {"type": "stat", "title": title, "datasource": PROM,
         "fieldConfig": {"defaults": {"unit": unit, "thresholds": {"mode": "absolute",
                         "steps": thresholds or [{"color": "green", "value": None}]}}, "overrides": []},
         "options": {"colorMode": "background", "reduceOptions": {"calcs": ["lastNotNull"]}, "textMode": "value_and_name"},
         "targets": [{"refId": "A", "expr": expr, "legendFormat": legend, "datasource": PROM}]}
    if desc:
        p["description"] = desc
    return p


def bargauge(title, expr, legend, unit="percentunit", desc=None):
    p = {"type": "bargauge", "title": title, "datasource": PROM,
         "fieldConfig": {"defaults": {"unit": unit, "min": 0, "max": 1 if unit == "percentunit" else None,
                         "thresholds": {"mode": "absolute", "steps": [
                             {"color": "green", "value": None}, {"color": "orange", "value": 0.8},
                             {"color": "red", "value": 0.95}]}}, "overrides": []},
         "options": {"orientation": "horizontal", "displayMode": "gradient",
                     "reduceOptions": {"calcs": ["lastNotNull"]}},
         "targets": [{"refId": "A", "expr": expr, "legendFormat": legend, "datasource": PROM}]}
    if desc:
        p["description"] = desc
    return p


def table(title, expr, desc=None, rename=None):
    p = {"type": "table", "title": title, "datasource": PROM,
         "targets": [{"refId": "A", "expr": expr, "format": "table", "instant": True, "datasource": PROM}],
         "transformations": [{"id": "organize", "options": {"excludeByName": {"Time": True},
                                                            "renameByName": rename or {}}}]}
    if desc:
        p["description"] = desc
    return p


def logs(title, expr):
    return {"type": "logs", "title": title, "datasource": LOKI,
            "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending"},
            "targets": [{"refId": "A", "expr": expr, "datasource": LOKI}]}


# ------------------------------------------------------------------ tenant
def tenant_overview():
    b = Board("tenant-overview", "Tenant overview", ["midori", "tenant"])
    vns = {"type": "query", "name": "vnamespace", "label": "Namespace", "datasource": PROM,
           "query": {"query": 'label_values(kube_pod_labels{label_vcluster_loft_sh_namespace!=""}, label_vcluster_loft_sh_namespace)',
                     "refId": "v"},
           "includeAll": True, "multi": True, "current": {"text": "All", "value": "$__all"}, "refresh": 2}
    sel = ('* on (namespace, pod) group_left () max by (namespace, pod) '
           '(kube_pod_labels{label_vcluster_loft_sh_namespace=~"$vnamespace"})')
    b.row("Quota (set by the platform; your hard limits)")
    b.add([(12, bargauge("Quota used", 'kube_resourcequota{type="used"} / on (resource) kube_resourcequota{type="hard"}',
                         "{{resource}}", desc="Share of each ResourceQuota line in use. GPU lines are whole devices "
                         "(nvidia.com/gpu) and MiB of GPU memory (nvidia.com/gpumem).")),
           (12, table("Quota, raw", 'max by (resource, type) (kube_resourcequota)',
                      desc="type=hard is the limit, type=used the current sum."))], h=9)
    b.row("Workloads (by your own pod names)")
    b.add([(12, ts("CPU", [(f'sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{{container="", pod!=""}}[5m])) {VPOD} {sel}',
                            "{{vpod}}")], unit="cores", stack=True,
                   desc="Per pod: a gVisor sandbox is one cgroup, so there is no per-container split.")),
           (12, ts("Memory (working set)", [(f'sum by (namespace, pod) (container_memory_working_set_bytes{{container="", pod!=""}}) {VPOD} {sel}',
                                            "{{vpod}}")], unit="bytes", stack=True))])
    b.add([(12, ts("Container restarts (last 1h)", [(f'sum by (namespace, pod) (increase(kube_pod_container_status_restarts_total[1h])) {VPOD} {sel}',
                                                    "{{vpod}}")])),
           (12, table("Pods not running", f'(sum by (namespace, pod, phase) (kube_pod_status_phase{{phase!~"Running|Succeeded"}}) > 0) {VPOD} {sel}',
                      rename={"vpod": "pod (yours)", "pod": "pod (host)"}))])
    b.row("GPU (your slices; the card itself is shared and not shown)")
    b.add([(8, ts("GPU memory held", [(f'{gpu_alloc("namespace, pod")} {VPOD}', "{{vpod}}")], unit="decmbytes", stack=True,
                  desc="Per running pod: a slice (nvidia.com/gpumem) counts its GPU memory on each of its GPUs; a pod "
                       "holding whole GPUs counts each card's full memory. Inside a slice the sandbox sees exactly that "
                       "much, and allocations past it are refused by gVisor.")),
           (8, ts("GPU time weight", [(f'{per_pod_running("nvidia_com_gpucores")} {VPOD}', "{{vpod}}")],
                  desc="nvidia.com/gpucores per running pod: its share of GPU time against neighbours on the same card, "
                       "re-divided every period; an idle neighbour costs you nothing. 100 = the whole card.")),
           (8, stat("Devices held", 'sum(kube_pod_container_resource_limits{resource="nvidia_com_gpu"})', legend="GPUs"))])
    b.row("Network (Cilium)")
    b.add([(12, ts("Dropped packets from your pods", [('tenant:network_drops:rate5m', "{{reason}} {{protocol}}")], unit="pps",
                   desc="POLICY_DENY to the internet is expected: tenant egress outside the cluster is blocked by design.")),
           (12, ts("Policy denials", [('tenant:policy_denied:rate5m', "{{direction}}")], unit="pps",
                   desc="Ingress denials do not say who was denied."))])
    b.row("Logs")
    b.add([(24, logs("Logs", '{vnamespace=~"${vnamespace:regex}"}'))], h=12)
    return b.json([vns])


def tenant_serving():
    b = Board("tenant-serving", "Model serving (vLLM)", ["midori", "tenant", "vllm"])
    b.row("Load")
    b.add([(8, ts("Requests running / waiting", [('sum by (model_name) (vllm:num_requests_running)', "running {{model_name}}"),
                                                ('sum by (model_name) (vllm:num_requests_waiting)', "waiting {{model_name}}")])),
           (8, ts("KV cache usage", [('max by (model_name) (vllm:kv_cache_usage_perc)', "{{model_name}}")], unit="percentunit",
                  desc="Of the KV cache vLLM sized against its GPU memory SLICE, not the whole card.")),
           (8, ts("Requests finished", [('sum by (model_name, finished_reason) (rate(vllm:request_success_total[5m]))',
                                         "{{model_name}} {{finished_reason}}")], unit="reqps"))])
    b.row("Latency")
    b.add([(12, ts("Time to first token", [
               ('histogram_quantile(0.5, sum by (le, model_name) (rate(vllm:time_to_first_token_seconds_bucket[5m])))', "p50 {{model_name}}"),
               ('histogram_quantile(0.95, sum by (le, model_name) (rate(vllm:time_to_first_token_seconds_bucket[5m])))', "p95 {{model_name}}")], unit="s")),
           (12, ts("End-to-end request latency", [
               ('histogram_quantile(0.5, sum by (le, model_name) (rate(vllm:e2e_request_latency_seconds_bucket[5m])))', "p50 {{model_name}}"),
               ('histogram_quantile(0.95, sum by (le, model_name) (rate(vllm:e2e_request_latency_seconds_bucket[5m])))', "p95 {{model_name}}")], unit="s"))])
    b.row("Throughput")
    b.add([(12, ts("Tokens per second", [('sum by (model_name) (rate(vllm:generation_tokens_total[5m]))', "generated {{model_name}}"),
                                         ('sum by (model_name) (rate(vllm:prompt_tokens_total[5m]))', "prompt {{model_name}}")])),
           (12, ts("Prefix cache hit rate", [('sum by (model_name) (rate(vllm:prefix_cache_hits_total[5m])) / sum by (model_name) (rate(vllm:prefix_cache_queries_total[5m]))',
                                             "{{model_name}}")], unit="percentunit"))])
    return b.json()


# ------------------------------------------------------------------- admin
def admin():
    b = Board("midori-admin", "midori: GPU slicing and platform", ["midori", "admin"])
    red = [{"color": "green", "value": None}, {"color": "red", "value": 1}]
    b.row("Things that fail closed or silently")
    b.add([(4, stat("Broker table_full (10m)", 'sum(increase(gpusched_table_full_total[10m]))', thresholds=red,
                    desc="> 0: the driver broker ran out of group slots and time-slicing is NOT enforced for new contexts.")),
           (4, stat("Broker refused/failed (10m)", 'sum(increase(gpusched_refused_total[10m]) + increase(gpusched_cmds_failed_total[10m]))', thresholds=red)),
           (4, stat("runsc-gpu-scheduler down", 'count(midori_systemd_unit_active{unit="runsc-gpu-scheduler"} == 0) or vector(0)', thresholds=red,
                    desc="Fail-closed: no GPU pod starts on a node whose scheduler is down.")),
           (4, stat("Quota webhook ready", 'sum(kube_deployment_status_replicas_available{namespace="e2e", deployment="gvisor-webhook"})',
                    thresholds=[{"color": "red", "value": None}, {"color": "green", "value": 1}],
                    desc="failurePolicy Fail: 0 means no pod can be created in any tenant.")),
           (4, stat("S3 gateway ready", 'sum(kube_deployment_status_replicas_available{namespace="s3-gateway"})',
                    thresholds=[{"color": "red", "value": None}, {"color": "green", "value": 1}])),
           (4, stat("Firing alerts", 'count(ALERTS{alertstate="firing", alertname!="Watchdog"}) or vector(0)',
                    thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]))], h=5)
    b.row("GPUs (physical)")
    # Both vendors in one view: NVIDIA via DCGM (label gpu), AMD's R9700 via
    # device-metrics-exporter (label gpu_id). Each metric is per card, so every
    # GPU is its own line; the vendor whose metric is absent contributes nothing.
    b.add([(8, ts("GPU memory used", [('DCGM_FI_DEV_FB_USED', "{{hostname}} gpu{{gpu}}"), ('gpu_used_vram', "{{hostname}} gpu{{gpu_id}}")], unit="decmbytes")),
           (8, ts("GPU utilisation", [('DCGM_FI_DEV_GPU_UTIL', "{{hostname}} gpu{{gpu}}"), ('gpu_gfx_activity', "{{hostname}} gpu{{gpu_id}}")], unit="percent")),
           (8, ts("Power", [('DCGM_FI_DEV_POWER_USAGE', "{{hostname}} gpu{{gpu}}"), ('gpu_average_package_power', "{{hostname}} gpu{{gpu_id}}")], unit="watt"))])
    b.add([(8, ts("Broker commands / s", [(f'sum by (instance) (rate(gpusched_cmds_ok_total[5m])) {NODENAME}', "ok {{nodename}}"),
                                          (f'sum by (instance) (rate(gpusched_cmds_failed_total[5m])) {NODENAME}', "failed {{nodename}}"),
                                          (f'sum by (instance) (rate(gpusched_restarts_teardown_total[5m])) {NODENAME}', "teardown restarts {{nodename}}")])),
           (8, ts("Sandboxes per GPU (broker)", [(f'label_replace(gpusched_sandboxes {NODENAME}, "bus", "$1", "pci", "0+:(.+)") {GPU_INDEX}', "{{nodename}} gpu{{gpu}}")])),
           (8, ts("GPU memory held, by tenant", [(gpu_alloc("namespace"), "{{namespace}}"), (amd_alloc("namespace"), "{{namespace}}")],
                  unit="decmbytes", stack=True, legend_calc="last",
                  desc="What each tenant's running pods hold: NVIDIA slices (nvidia.com/gpumem x GPUs) plus whole cards at "
                       f"{CARD_MIB} MiB each, and AMD amd.com/gpu-vram-mib x 512. Deduplicated across kube-state-metrics "
                       "restarts. Compare with physical use (GPU memory used) above."))])
    b.row("Tenants")
    b.add([(12, table("Quota use by tenant",
                      'max by (namespace, resource) (kube_resourcequota{type="used", namespace=~"tenant-.+"}) / on (namespace, resource) max by (namespace, resource) (kube_resourcequota{type="hard", namespace=~"tenant-.+"})',
                      rename={"Value": "used / hard"})),
           (12, ts("Tenant memory (all pods)", [('sum by (namespace) (container_memory_working_set_bytes{container="", pod!="", namespace=~"tenant-.+"})', "{{namespace}}")],
                   unit="bytes", stack=True))])
    b.add([(12, ts("Cilium drops by source", [('sum by (source, reason) (rate(hubble_drop_total[5m]))', "{{source}} {{reason}}")], unit="pps")),
           (12, ts("vCluster control-plane restarts (1h)", [('sum by (namespace) (increase(kube_pod_container_status_restarts_total{pod=~"tenant-.+-0"}[1h]))', "{{namespace}}")]))])
    b.row("Nodes")
    b.add([(12, ts("Memory available", [(f'node_memory_MemAvailable_bytes {NODENAME}', "{{nodename}}")], unit="bytes")),
           (12, ts("Root filesystem free", [(f'(node_filesystem_avail_bytes{{mountpoint="/"}} / node_filesystem_size_bytes{{mountpoint="/"}}) {NODENAME}', "{{nodename}}")], unit="percentunit"))])
    return b.json()


# ------------------------------------------------------------------- comms
def tenant_comms():
    # GPU collective-communication (NCCL) metrics from the OpenMosaic profiler
    # (ADR-0003/0004), namespace-pinned by the tenant's prom-label-proxy. The
    # `operation` label encodes collective + algorithm + protocol + channels
    # (e.g. AllReduce_RING_LL_1Chnl); `nccl_profiler_rank_bytes` carries
    # source_rank/dest_rank. Latency/size are OpenTelemetry histograms (le).
    # Populated only while a workload runs with NCCL_PROFILER_PLUGIN=otel; set
    # the time range to a run if a panel looks empty.
    b = Board("tenant-comms", "GPU collective comms (NCCL)", ["midori", "tenant", "nccl"])
    b.row("Overview")
    b.add([(6, stat("Bytes moved (range)", 'sum(increase(nccl_profiler_collective_bytes[$__range]))', unit="decbytes",
                    desc="Total bytes across all collectives in the selected range.")),
           (6, stat("Collectives (range)", 'sum(increase(nccl_profiler_collective_count_count[$__range]))',
                    desc="Number of collective operations observed.")),
           (6, stat("Ranks", 'count(count by (rank) (nccl_profiler_collective_bytes))', desc="Distinct NCCL ranks reporting.")),
           (6, stat("Communicators", 'count(count by (communicator) (nccl_profiler_collective_bytes))',
                    desc="Distinct NCCL communicators."))], h=4)
    b.row("Collective throughput & rate")
    b.add([(12, ts("Bytes/s by operation", [('sum by (operation) (rate(nccl_profiler_collective_bytes[5m]))', "{{operation}}")],
                   unit="Bps", desc="Algorithm+protocol are in the operation label (RING/LL/SIMPLE, channel count).")),
           (12, ts("Collectives/s by operation", [('sum by (operation) (rate(nccl_profiler_collective_count_count[5m]))', "{{operation}}")],
                   unit="ops"))])
    b.row("Collective latency")
    b.add([(12, ts("Collective time p50/p95", [
               ('histogram_quantile(0.5, sum by (le, operation) (rate(nccl_profiler_collective_time_bucket[5m])))', "p50 {{operation}}"),
               ('histogram_quantile(0.95, sum by (le, operation) (rate(nccl_profiler_collective_time_bucket[5m])))', "p95 {{operation}}")],
               unit="s", desc="Per-collective duration (seconds). A rising p95 on a shared ConnectX VF is the comms-contention "
                              "signal ADR-0001 flags (no per-tenant comms QoS yet).")),
           (12, ts("Mean collective time by operation", [
               ('sum by (operation) (rate(nccl_profiler_collective_time_sum[5m])) / sum by (operation) (rate(nccl_profiler_collective_time_count[5m]))',
                "{{operation}}")], unit="s"))])
    b.row("Per-rank-pair (imbalance / hotspots)")
    b.add([(12, ts("Bytes/s by rank pair", [('sum by (source_rank, dest_rank) (rate(nccl_profiler_rank_bytes[5m]))', "{{source_rank}}->{{dest_rank}}")],
                   unit="Bps", desc="Asymmetry flags a slow link or an imbalanced pipeline stage.")),
           (12, ts("Rank-pair rate p95", [
               ('histogram_quantile(0.95, sum by (le, source_rank, dest_rank) (rate(nccl_profiler_rank_rate_bucket[5m])))', "{{source_rank}}->{{dest_rank}}")],
               unit="Bps"))])
    b.row("Transfers (channel level)")
    b.add([(8, ts("Transfer size p50/p95", [
               ('histogram_quantile(0.5, sum by (le) (rate(nccl_profiler_transfer_size_bucket[5m])))', "p50"),
               ('histogram_quantile(0.95, sum by (le) (rate(nccl_profiler_transfer_size_bucket[5m])))', "p95")], unit="decbytes")),
           (8, ts("Transfer time p50/p95", [
               ('histogram_quantile(0.5, sum by (le) (rate(nccl_profiler_transfer_time_bucket[5m])))', "p50"),
               ('histogram_quantile(0.95, sum by (le) (rate(nccl_profiler_transfer_time_bucket[5m])))', "p95")], unit="s")),
           (8, ts("Transfers per collective p95", [
               ('histogram_quantile(0.95, sum by (le, operation) (rate(nccl_profiler_collective_num_transfers_bucket[5m])))', "{{operation}}")]))])
    return b.json()


for name, fn in [("tenant-overview", tenant_overview), ("tenant-serving", tenant_serving), ("tenant-comms", tenant_comms), ("admin-midori", admin)]:
    with open(os.path.join(HERE, name + ".json"), "w") as f:
        json.dump(fn(), f, indent=1)
    print("wrote", name + ".json")
