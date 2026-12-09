package main

import (
	"log"
	"net"
	"time"
)

// serveLocal accepts connections from the local rdmaproxy (sentry) on the
// host-local Unix socket and handles one request per connection (the client
// dials per call).
func serveLocal(ln net.Listener, table *qpnTable, res *resolver) {
	for {
		conn, err := ln.Accept()
		if err != nil {
			log.Printf("rdma-agent: local accept: %v", err)
			return
		}
		go handleLocalConn(conn, table, res)
	}
}

func handleLocalConn(conn net.Conn, table *qpnTable, res *resolver) {
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))

	body, err := readFrame(conn)
	if err != nil {
		return
	}
	req, err := decodeRequest(body)
	if err != nil {
		_ = writeFrame(conn, encodeResponse(statusError, ""))
		return
	}
	switch req.op {
	case opRegister:
		table.register(req.qpn, req.tenant, "")
		_ = writeFrame(conn, encodeResponse(statusOK, ""))
	case opDeregister:
		table.deregister(req.qpn, "")
		_ = writeFrame(conn, encodeResponse(statusOK, ""))
	case opQuery:
		tenant, found, err := res.query(req.dgid, req.qpn)
		switch {
		case err != nil:
			log.Printf("rdma-agent: query qpn=%d failed: %v", req.qpn, err)
			_ = writeFrame(conn, encodeResponse(statusError, ""))
		case !found:
			_ = writeFrame(conn, encodeResponse(statusNotFound, ""))
		default:
			_ = writeFrame(conn, encodeResponse(statusOK, tenant))
		}
	default:
		_ = writeFrame(conn, encodeResponse(statusError, ""))
	}
}
