#!/usr/bin/env bash
# Generate per-node /etc/netplan/60-fabric.yaml into fabric-netplan.d/.
# The fabric vNIC is a BlueField-2 VF whose kernel name is PCI-slot dependent, so
# it can differ per node — it's the per-node variable here alongside the octet.
# ens3 stays the node's primary IP / default route / Cilium dataplane; these
# subinterfaces carry NO default route. Jumbo MTU 9000. Storage → Ceph 10.33.0.0/24
# via the midori-stor gateway 10.100.2.2.
#
# node-exporter reports enp5s0 on cp-0/1/2/eye-0 and enp0s7 on nv-0/nv-1/amd-0
# (verify per node with `ip -br link` — the VF's kernel name is PCI-slot
# dependent). The .106 vlan also carries the VIP return-path policy routing
# (table 106 + ip rule), persisted below so it survives reboots.
# Re-run this after any iface change to refresh the files.
#   bash gen-fabric-netplan.sh
#   # on each node, install under the SAME per-node name it already uses
#   # (verified 2026-12-04: live is /etc/netplan/60-fabric-<node>.yaml, NOT 60-fabric.yaml):
#   # sudo cp fabric-netplan.d/60-fabric-<node>.yaml /etc/netplan/60-fabric-<node>.yaml
#   # sudo chmod 600 … ; sudo netplan generate ; sudo netplan try ; sudo netplan apply
#   # EXCEPTION cp-0: its live file is /etc/netplan/60-fabric.yaml, hand-edited (3102 B
#   # with extra content) -- MERGE the routing-policy/table block by hand, do NOT overwrite.
set -eu
OUT="$(dirname "$0")/fabric-netplan.d"; mkdir -p "$OUT"

gen() {  # node iface octet
  local node="$1" iface="$2" octet="$3" f="$OUT/60-fabric-$1.yaml"
  cat > "$f" <<EOF
# $node — fabric vNIC: $iface, host octet .$octet (same on all three VLANs).
# Install as /etc/netplan/60-fabric.yaml (separate file; leaves ens3 untouched).
# If '$iface' is wrong, check 'ip -br link' and fix the four refs below.
network:
  version: 2
  renderer: networkd
  ethernets:
    $iface: { dhcp4: no, dhcp6: no, accept-ra: no, mtu: 9000 }   # trunk parent, no IP
  vlans:
    $iface.106:                                                                                     # midori-bgp (BGP + external LB VIPs)
      id: 106
      link: $iface
      mtu: 9000
      dhcp4: no
      addresses: [10.100.0.$octet/24]
      # VIP return-path (symmetric routing): a 119.15.113.128/26 LB VIP can land
      # on ANY node (Cilium BGP peers router0 from every node), and the reply is
      # sourced FROM the VIP -- it must egress the BGP uplink (router0 10.100.0.1)
      # via table 106, not the main default route out ens3 (which blackholes it).
      # Persisted here so it survives reboots -- this was previously applied by
      # hand at runtime and had drifted off cp-1 and nv-1 (verified 2026-12-04).
      routes:
        - { to: default, via: 10.100.0.1, table: 106 }
      routing-policy:
        - { from: 119.15.113.128/26, table: 106, priority: 1000 }
    $iface.107: { id: 107, link: $iface, mtu: 9000, dhcp4: no, addresses: [10.100.1.$octet/24] }   # midori-internal (idle)
    $iface.108:                                                                                     # midori-storage → CephFS
      id: 108
      link: $iface
      mtu: 9000
      dhcp4: no
      addresses: [10.100.2.$octet/24]           # no DHCP; .2 is the storage gateway
      routes:
        - { to: 10.33.0.0/24, via: 10.100.2.2 }  # Ceph net (mons .61-.63); only route out .108
EOF
  echo "wrote $f  ($iface, .$octet)"
}

#    node    iface          octet
gen  cp-0    enp5s0         100
gen  cp-1    enp5s0         101
gen  cp-2    enp5s0         102
gen  eye-0   enp5s0         10
gen  nv-0    enp0s7         110   # VF attached (verified 2026-12-04); confirm with `ip -br link`
gen  nv-1    enp0s7         111
gen  amd-0   enp0s7         120
