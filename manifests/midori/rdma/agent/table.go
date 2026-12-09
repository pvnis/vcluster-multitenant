package main

import "sync"

// qpnTable is this node's in-memory QPN→tenant map. It is high-churn
// (a NCCL job creates O(ranks²) QPs) and deliberately never persisted:
// cross-node resolution forwards to the owning node's agent, which holds the
// live entry; a sandbox's entries are dropped when it tears down.
type qpnTable struct {
	mu      sync.RWMutex
	tenants map[uint32]string
	// sandboxes tracks which QPNs a given sandbox owns, so all of a sandbox's
	// QPs can be dropped at once on teardown (cross-tenant QPN reuse safety).
	sandboxes map[string]map[uint32]struct{}
}

func newQPNTable() *qpnTable {
	return &qpnTable{
		tenants:   make(map[uint32]string),
		sandboxes: make(map[string]map[uint32]struct{}),
	}
}

// register records qpn→tenant, overwriting any stale entry so the map always
// reflects the current owner. sandboxID associates the QP with a connection so
// it can be reclaimed on teardown ("" if unknown).
func (t *qpnTable) register(qpn uint32, tenant, sandboxID string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.tenants[qpn] = tenant
	if sandboxID != "" {
		s := t.sandboxes[sandboxID]
		if s == nil {
			s = make(map[uint32]struct{})
			t.sandboxes[sandboxID] = s
		}
		s[qpn] = struct{}{}
	}
}

func (t *qpnTable) deregister(qpn uint32, sandboxID string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	delete(t.tenants, qpn)
	if sandboxID != "" {
		if s := t.sandboxes[sandboxID]; s != nil {
			delete(s, qpn)
			if len(s) == 0 {
				delete(t.sandboxes, sandboxID)
			}
		}
	}
}

// dropSandbox removes every QPN a sandbox registered (teardown cleanup). This
// is the cross-tenant safety net: a QPN the HCA later reuses for another tenant
// cannot resolve to the old tenant.
func (t *qpnTable) dropSandbox(sandboxID string) int {
	t.mu.Lock()
	defer t.mu.Unlock()
	s := t.sandboxes[sandboxID]
	n := len(s)
	for qpn := range s {
		delete(t.tenants, qpn)
	}
	delete(t.sandboxes, sandboxID)
	return n
}

// lookup returns the tenant owning qpn on this node.
func (t *qpnTable) lookup(qpn uint32) (string, bool) {
	t.mu.RLock()
	defer t.mu.RUnlock()
	tenant, ok := t.tenants[qpn]
	return tenant, ok
}
