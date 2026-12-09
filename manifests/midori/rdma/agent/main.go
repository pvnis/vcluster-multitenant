package main

import (
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"strings"
	"time"
)

func env(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func main() {
	log.SetFlags(log.LstdFlags | log.Lmsgprefix)
	log.SetPrefix("rdma-agent: ")

	var (
		socketPath = env("SOCKET_PATH", "/run/rdmaproxy/agent.sock")
		peerListen = env("PEER_LISTEN", ":8099")
		peerPort   = env("PEER_PORT", "8099")
		nodeName   = os.Getenv("NODE_NAME")
		podIP      = os.Getenv("POD_IP")
		ibDevice   = env("IB_DEVICE", "mlx5_0")
		ibPort     = env("IB_PORT", "1")
		ibNdev     = os.Getenv("IB_NDEV") // optional netdev filter (RDMA VLAN)
		sysfsRoot  = env("SYSFS_ROOT", "/sys")
		tokenFile  = env("PEER_TOKEN_FILE", "/etc/rdma-agent/peer-token")
	)
	if nodeName == "" || podIP == "" {
		log.Fatal("NODE_NAME and POD_IP must be set (downward API)")
	}
	tokenB, err := os.ReadFile(tokenFile)
	if err != nil {
		log.Fatalf("reading peer token %s: %v", tokenFile, err)
	}
	token := strings.TrimSpace(string(tokenB))
	if token == "" {
		log.Fatal("peer token is empty")
	}

	table := newQPNTable()

	dir, err := newK8sDirectory(nodeName)
	if err != nil {
		log.Fatalf("directory: %v", err)
	}

	// Read the VF's RoCEv2 GID(s) and publish them (+ our agent URL) on our Node.
	var port int
	fmt.Sscanf(ibPort, "%d", &port)
	gids, err := readRoCEv2GIDs(sysfsRoot, ibDevice, port, ibNdev)
	if err != nil {
		log.Printf("WARNING: reading GIDs for %s/%d: %v (same-node resolution only)", ibDevice, port, err)
	}
	var gidHex []string
	for _, g := range gids {
		gidHex = append(gidHex, hexGID(g.gid))
	}
	agentURL := fmt.Sprintf("http://%s:%s", podIP, peerPort)
	if err := dir.annotateSelf(gidHex, agentURL); err != nil {
		log.Printf("WARNING: annotating own Node: %v", err)
	}
	log.Printf("node=%s gids=%v agentURL=%s", nodeName, gidHex, agentURL)

	stop := make(chan struct{})
	go dir.run(stop, 30*time.Second)

	// Agent↔agent resolve endpoint (platform network).
	ps := &peerServer{table: table, token: token}
	go func() {
		log.Printf("peer HTTP listening on %s", peerListen)
		if err := http.ListenAndServe(peerListen, ps.handler()); err != nil {
			log.Fatalf("peer server: %v", err)
		}
	}()

	res := &resolver{dir: dir, table: table, peers: newHTTPPeerResolver(token)}

	// Local Unix socket for the sentry.
	_ = os.Remove(socketPath)
	if err := os.MkdirAll(dirOf(socketPath), 0o755); err != nil {
		log.Fatalf("socket dir: %v", err)
	}
	ln, err := net.Listen("unix", socketPath)
	if err != nil {
		log.Fatalf("listen %s: %v", socketPath, err)
	}
	if err := os.Chmod(socketPath, 0o600); err != nil {
		log.Fatalf("chmod socket: %v", err)
	}
	log.Printf("local socket listening on %s", socketPath)
	serveLocal(ln, table, res)
}

func dirOf(p string) string {
	if i := strings.LastIndexByte(p, '/'); i > 0 {
		return p[:i]
	}
	return "."
}
