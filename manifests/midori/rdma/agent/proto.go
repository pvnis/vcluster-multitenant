// Package main implements the per-node RDMA tenant agent.
//
// It is the "per-node agent" of ADR-0001 (docs/gvisor-rdma): it maps QP numbers
// to tenants so that gVisor's rdmaproxy can admit a connection (modify_qp→RTR)
// only between QPs of the same tenant, on a shared ConnectX VF with no
// per-tenant VPC.
//
// Two interfaces:
//   - a host-local Unix socket the local rdmaproxy (sentry) speaks to, to
//     Register/Deregister its QPs and to Query a peer's tenant at connection
//     setup;
//   - an agent↔agent HTTP endpoint on the platform network, so a Query for a
//     peer QP on another node can be forwarded to the node that owns it.
//
// The low-churn node→GID directory lives in Kubernetes (each agent annotates
// its own Node); the high-churn QPN→tenant table is in memory only.
package main

import (
	"encoding/binary"
	"errors"
	"io"
)

// Wire protocol with the sentry (must match
// pkg/sentry/devices/rdmaproxy/registry.go). Each message is a 4-byte
// native-endian length prefix followed by that many bytes. The agent runs on
// the same host as the sentry, so native (little-endian on amd64) order
// matches; byteOrder below encodes that coupling.
//
// Request body:  op(1) | qpn(4) | dgidLen(1) | dgid | tenantLen(2) | tenant
// Response body: status(1) | tenantLen(2) | tenant
const (
	opRegister   = 1
	opDeregister = 2
	opQuery      = 3

	statusOK       = 0 // query: mapping found; register/deregister: applied
	statusNotFound = 1 // query: no mapping
	statusError    = 2 // agent-side error

	maxMsg    = 4096
	maxTenant = 256
	dgidLen   = 16
)

var byteOrder = binary.LittleEndian

// request is a decoded sentry request.
type request struct {
	op     byte
	qpn    uint32
	dgid   []byte
	tenant string
}

// readFrame reads one length-prefixed message body.
func readFrame(r io.Reader) ([]byte, error) {
	var lb [4]byte
	if _, err := io.ReadFull(r, lb[:]); err != nil {
		return nil, err
	}
	n := int(byteOrder.Uint32(lb[:]))
	if n < 0 || n > maxMsg {
		return nil, errors.New("rdma-agent: frame too large")
	}
	buf := make([]byte, n)
	if _, err := io.ReadFull(r, buf); err != nil {
		return nil, err
	}
	return buf, nil
}

// writeFrame writes a length-prefixed message body.
func writeFrame(w io.Writer, body []byte) error {
	var lb [4]byte
	byteOrder.PutUint32(lb[:], uint32(len(body)))
	if _, err := w.Write(lb[:]); err != nil {
		return err
	}
	_, err := w.Write(body)
	return err
}

// decodeRequest parses a request body.
func decodeRequest(body []byte) (request, error) {
	var req request
	if len(body) < 1+4+1 {
		return req, errors.New("rdma-agent: short request")
	}
	req.op = body[0]
	req.qpn = byteOrder.Uint32(body[1:5])
	dl := int(body[5])
	off := 6
	if dl > dgidLen || off+dl > len(body) {
		return req, errors.New("rdma-agent: bad dgid length")
	}
	req.dgid = body[off : off+dl]
	off += dl
	if off+2 > len(body) {
		return req, errors.New("rdma-agent: missing tenant length")
	}
	tl := int(byteOrder.Uint16(body[off : off+2]))
	off += 2
	if tl > maxTenant || off+tl > len(body) {
		return req, errors.New("rdma-agent: bad tenant length")
	}
	req.tenant = string(body[off : off+tl])
	return req, nil
}

// encodeResponse builds a response body.
func encodeResponse(status byte, tenant string) []byte {
	body := make([]byte, 0, 3+len(tenant))
	body = append(body, status)
	var tl [2]byte
	byteOrder.PutUint16(tl[:], uint16(len(tenant)))
	body = append(body, tl[:]...)
	body = append(body, tenant...)
	return body
}
