package main

// directory maps a peer GID to the node that owns it (and that node's agent
// endpoint). It is backed by the low-churn Kubernetes node→GID annotations.
type directory interface {
	// lookupByGID returns the node name and its agent base URL for a GID.
	lookupByGID(dgid []byte) (node, agentURL string, ok bool)
	// ownNode is this agent's node name.
	ownNode() string
}

// peerResolver asks another node's agent for the tenant owning a QPN.
type peerResolver interface {
	resolve(agentURL string, qpn uint32) (tenant string, found bool, err error)
}

// resolver answers a sentry Query: given the peer's (dgid, qpn), find the
// peer's tenant. It resolves the GID to a node; if that is this node it reads
// the local table, otherwise it forwards to the owning node's agent.
type resolver struct {
	dir   directory
	table *qpnTable
	peers peerResolver
}

func (r *resolver) query(dgid []byte, qpn uint32) (tenant string, found bool, err error) {
	node, agentURL, ok := r.dir.lookupByGID(dgid)
	if !ok {
		// Unknown GID → no mapping; the sentry treats this as deny (fail-closed).
		return "", false, nil
	}
	if node == r.dir.ownNode() {
		t, ok := r.table.lookup(qpn)
		return t, ok, nil
	}
	return r.peers.resolve(agentURL, qpn)
}
