package main

import (
	"crypto/subtle"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"time"
)

// peerResolveResp is the agent↔agent resolve reply.
type peerResolveResp struct {
	Tenant string `json:"tenant"`
	Found  bool   `json:"found"`
}

// peerServer answers remote agents' "who owns this QPN on your node?" from the
// local table. It is on the platform network and gated by a shared bearer token
// (a NetworkPolicy should additionally restrict it to agent pods). mTLS is the
// intended hardening (see README).
type peerServer struct {
	table *qpnTable
	token string
}

func (s *peerServer) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/resolve", func(w http.ResponseWriter, r *http.Request) {
		if !s.authorized(r) {
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		qpn, err := strconv.ParseUint(r.URL.Query().Get("qpn"), 10, 32)
		if err != nil {
			http.Error(w, "bad qpn", http.StatusBadRequest)
			return
		}
		tenant, found := s.table.lookup(uint32(qpn))
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(peerResolveResp{Tenant: tenant, Found: found})
	})
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusOK) })
	return mux
}

func (s *peerServer) authorized(r *http.Request) bool {
	if s.token == "" {
		return false // fail closed: never serve without a configured token
	}
	got := r.Header.Get("Authorization")
	want := "Bearer " + s.token
	return subtle.ConstantTimeCompare([]byte(got), []byte(want)) == 1
}

// httpPeerResolver implements peerResolver by calling a remote agent's /resolve.
type httpPeerResolver struct {
	client *http.Client
	token  string
}

func newHTTPPeerResolver(token string) *httpPeerResolver {
	return &httpPeerResolver{
		client: &http.Client{Timeout: 5 * time.Second},
		token:  token,
	}
}

func (p *httpPeerResolver) resolve(agentURL string, qpn uint32) (string, bool, error) {
	u := fmt.Sprintf("%s/resolve?qpn=%s", agentURL, url.QueryEscape(strconv.FormatUint(uint64(qpn), 10)))
	req, err := http.NewRequest(http.MethodGet, u, nil)
	if err != nil {
		return "", false, err
	}
	req.Header.Set("Authorization", "Bearer "+p.token)
	resp, err := p.client.Do(req)
	if err != nil {
		return "", false, err
	}
	defer resp.Body.Close()
	if resp.StatusCode/100 != 2 {
		return "", false, fmt.Errorf("peer resolve %s: %s", agentURL, resp.Status)
	}
	var pr peerResolveResp
	if err := json.NewDecoder(resp.Body).Decode(&pr); err != nil {
		return "", false, err
	}
	return pr.Tenant, pr.Found, nil
}
