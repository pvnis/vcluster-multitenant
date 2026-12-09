package main

import (
	"encoding/hex"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// gidEntry is one RoCEv2 GID of the local VF.
type gidEntry struct {
	index int
	gid   [16]byte
	ndev  string
}

// hexGID renders a GID as 32 lowercase hex chars (no separators), the form used
// in the Node annotation and matched against the sentry's dgid bytes.
func hexGID(g [16]byte) string { return hex.EncodeToString(g[:]) }

// readRoCEv2GIDs returns the RoCEv2 GIDs of the given IB device/port, optionally
// filtered to a single netdev (e.g. the RDMA VLAN sub-interface). On the shared
// VF there is typically one such GID per node, which is the node's identity.
func readRoCEv2GIDs(sysfsRoot, dev string, port int, ndevFilter string) ([]gidEntry, error) {
	base := filepath.Join(sysfsRoot, "class/infiniband", dev, "ports", fmt.Sprint(port))
	gidDir := filepath.Join(base, "gids")
	entries, err := os.ReadDir(gidDir)
	if err != nil {
		return nil, fmt.Errorf("reading %s: %w", gidDir, err)
	}
	var out []gidEntry
	for _, e := range entries {
		idx := e.Name()
		gidStr, err := readTrim(filepath.Join(gidDir, idx))
		if err != nil {
			continue
		}
		g, ok := parseGID(gidStr)
		if !ok || g == ([16]byte{}) {
			continue
		}
		typ, _ := readTrim(filepath.Join(base, "gid_attrs/types", idx))
		if !strings.Contains(strings.ToLower(typ), "roce v2") {
			continue
		}
		ndev, _ := readTrim(filepath.Join(base, "gid_attrs/ndevs", idx))
		if ndevFilter != "" && ndev != ndevFilter {
			continue
		}
		var i int
		fmt.Sscanf(idx, "%d", &i)
		out = append(out, gidEntry{index: i, gid: g, ndev: ndev})
	}
	return out, nil
}

func readTrim(path string) (string, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(b)), nil
}

// parseGID parses a sysfs GID string ("fe80:0000:...:0001") into 16 bytes.
func parseGID(s string) ([16]byte, bool) {
	var g [16]byte
	groups := strings.Split(s, ":")
	if len(groups) != 8 {
		return g, false
	}
	for i, grp := range groups {
		if len(grp) != 4 {
			return g, false
		}
		b, err := hex.DecodeString(grp)
		if err != nil {
			return g, false
		}
		g[i*2], g[i*2+1] = b[0], b[1]
	}
	return g, true
}
