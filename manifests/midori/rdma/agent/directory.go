package main

import (
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"
)

// Node annotation keys for the low-churn node→GID directory (ADR-0001).
const (
	annoGIDs     = "rdma.midori/gids"      // comma-separated 32-hex-char GIDs
	annoAgentURL = "rdma.midori/agent-url" // this node's agent base URL
)

// dirEntry is the resolution target for a GID.
type dirEntry struct {
	node     string
	agentURL string
}

// k8sDirectory keeps the gid→node directory in sync via the Kubernetes Node
// objects, using the in-cluster service account over the REST API (no
// client-go dependency). Nodes are low-churn, so it polls rather than watches.
type k8sDirectory struct {
	apiBase string
	http    *http.Client
	token   string
	node    string

	mu    sync.RWMutex
	byGID map[string]dirEntry
}

func newK8sDirectory(nodeName string) (*k8sDirectory, error) {
	host := os.Getenv("KUBERNETES_SERVICE_HOST")
	port := os.Getenv("KUBERNETES_SERVICE_PORT")
	if host == "" || port == "" {
		return nil, fmt.Errorf("not running in-cluster (KUBERNETES_SERVICE_HOST unset)")
	}
	const sa = "/var/run/secrets/kubernetes.io/serviceaccount"
	token, err := os.ReadFile(sa + "/token")
	if err != nil {
		return nil, fmt.Errorf("reading service account token: %w", err)
	}
	caPEM, err := os.ReadFile(sa + "/ca.crt")
	if err != nil {
		return nil, fmt.Errorf("reading service account CA: %w", err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(caPEM) {
		return nil, fmt.Errorf("parsing service account CA")
	}
	return &k8sDirectory{
		apiBase: fmt.Sprintf("https://%s:%s", host, port),
		token:   strings.TrimSpace(string(token)),
		node:    nodeName,
		http: &http.Client{
			Timeout:   10 * time.Second,
			Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12}},
		},
		byGID: map[string]dirEntry{},
	}, nil
}

func (d *k8sDirectory) ownNode() string { return d.node }

func (d *k8sDirectory) lookupByGID(dgid []byte) (string, string, bool) {
	key := hexGID(to16(dgid))
	d.mu.RLock()
	defer d.mu.RUnlock()
	e, ok := d.byGID[key]
	return e.node, e.agentURL, ok
}

func to16(b []byte) [16]byte {
	var g [16]byte
	copy(g[:], b)
	return g
}

// annotateSelf publishes this node's GIDs and agent URL onto its Node object.
func (d *k8sDirectory) annotateSelf(gids []string, agentURL string) error {
	patch := map[string]any{
		"metadata": map[string]any{
			"annotations": map[string]string{
				annoGIDs:     strings.Join(gids, ","),
				annoAgentURL: agentURL,
			},
		},
	}
	body, _ := json.Marshal(patch)
	req, err := http.NewRequest(http.MethodPatch, d.apiBase+"/api/v1/nodes/"+d.node, strings.NewReader(string(body)))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+d.token)
	req.Header.Set("Content-Type", "application/merge-patch+json")
	resp, err := d.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode/100 != 2 {
		b, _ := io.ReadAll(resp.Body)
		return fmt.Errorf("annotate node %s: %s: %s", d.node, resp.Status, string(b))
	}
	return nil
}

// refresh rebuilds the gid→node map from all Node annotations.
func (d *k8sDirectory) refresh() error {
	req, err := http.NewRequest(http.MethodGet, d.apiBase+"/api/v1/nodes", nil)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+d.token)
	resp, err := d.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode/100 != 2 {
		b, _ := io.ReadAll(resp.Body)
		return fmt.Errorf("list nodes: %s: %s", resp.Status, string(b))
	}
	var list struct {
		Items []struct {
			Metadata struct {
				Name        string            `json:"name"`
				Annotations map[string]string `json:"annotations"`
			} `json:"metadata"`
		} `json:"items"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&list); err != nil {
		return err
	}
	next := map[string]dirEntry{}
	for _, it := range list.Items {
		gids := it.Metadata.Annotations[annoGIDs]
		url := it.Metadata.Annotations[annoAgentURL]
		if gids == "" || url == "" {
			continue
		}
		for _, g := range strings.Split(gids, ",") {
			g = strings.TrimSpace(strings.ToLower(g))
			if g != "" {
				next[g] = dirEntry{node: it.Metadata.Name, agentURL: url}
			}
		}
	}
	d.mu.Lock()
	d.byGID = next
	d.mu.Unlock()
	return nil
}

// run refreshes the directory on an interval until ctx-like stop closes.
func (d *k8sDirectory) run(stop <-chan struct{}, interval time.Duration) {
	t := time.NewTicker(interval)
	defer t.Stop()
	for {
		if err := d.refresh(); err != nil {
			log.Printf("rdma-agent: directory refresh failed: %v", err)
		}
		select {
		case <-stop:
			return
		case <-t.C:
		}
	}
}
