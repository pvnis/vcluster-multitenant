package main

import (
	"bytes"
	"errors"
	"testing"
)

// buildReqBody mirrors the sentry's encoder (registry.go) for decode tests.
func buildReqBody(op byte, qpn uint32, dgid []byte, tenant string) []byte {
	body := []byte{op}
	var qb [4]byte
	byteOrder.PutUint32(qb[:], qpn)
	body = append(body, qb[:]...)
	body = append(body, byte(len(dgid)))
	body = append(body, dgid...)
	var tl [2]byte
	byteOrder.PutUint16(tl[:], uint16(len(tenant)))
	body = append(body, tl[:]...)
	body = append(body, tenant...)
	return body
}

func TestDecodeRequest(t *testing.T) {
	dgid := bytes.Repeat([]byte{0xab}, 16)
	req, err := decodeRequest(buildReqBody(opRegister, 42, dgid, "tenant-a"))
	if err != nil {
		t.Fatalf("decode: %v", err)
	}
	if req.op != opRegister || req.qpn != 42 || req.tenant != "tenant-a" || !bytes.Equal(req.dgid, dgid) {
		t.Fatalf("decoded wrong: %+v", req)
	}
	if _, err := decodeRequest([]byte{opQuery}); err == nil {
		t.Fatal("expected error on short request")
	}
}

func TestFrameRoundTrip(t *testing.T) {
	var buf bytes.Buffer
	want := encodeResponse(statusOK, "tenant-x")
	if err := writeFrame(&buf, want); err != nil {
		t.Fatal(err)
	}
	got, err := readFrame(&buf)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, want) {
		t.Fatalf("frame mismatch: %v vs %v", got, want)
	}
	if got[0] != statusOK {
		t.Fatalf("status byte = %d", got[0])
	}
}

func TestTable(t *testing.T) {
	tb := newQPNTable()
	tb.register(7, "tenant-a", "sbx1")
	tb.register(8, "tenant-a", "sbx1")
	if v, ok := tb.lookup(7); !ok || v != "tenant-a" {
		t.Fatalf("lookup 7 = %q,%v", v, ok)
	}
	// Overwrite reflects the current owner.
	tb.register(7, "tenant-b", "sbx2")
	if v, _ := tb.lookup(7); v != "tenant-b" {
		t.Fatalf("overwrite failed: %q", v)
	}
	tb.deregister(8, "sbx1")
	if _, ok := tb.lookup(8); ok {
		t.Fatal("deregister 8 failed")
	}
	// Dropping sbx2 removes qpn 7.
	if n := tb.dropSandbox("sbx2"); n != 1 {
		t.Fatalf("dropSandbox returned %d", n)
	}
	if _, ok := tb.lookup(7); ok {
		t.Fatal("dropSandbox left qpn 7")
	}
}

type fakeDir struct {
	own string
	m   map[string]dirEntry
}

func (f *fakeDir) ownNode() string { return f.own }
func (f *fakeDir) lookupByGID(dgid []byte) (string, string, bool) {
	e, ok := f.m[hexGID(to16(dgid))]
	return e.node, e.agentURL, ok
}

type fakePeer struct {
	m   map[uint32]string
	err error
}

func (f *fakePeer) resolve(_ string, qpn uint32) (string, bool, error) {
	if f.err != nil {
		return "", false, f.err
	}
	t, ok := f.m[qpn]
	return t, ok, nil
}

func TestResolver(t *testing.T) {
	localGID := [16]byte{1}
	remoteGID := [16]byte{2}
	dir := &fakeDir{
		own: "nv-0",
		m: map[string]dirEntry{
			hexGID(localGID):  {node: "nv-0", agentURL: "http://local"},
			hexGID(remoteGID): {node: "nv-1", agentURL: "http://nv-1"},
		},
	}
	tb := newQPNTable()
	tb.register(100, "tenant-a", "")
	peer := &fakePeer{m: map[uint32]string{200: "tenant-b"}}
	r := &resolver{dir: dir, table: tb, peers: peer}

	t.Run("local hit", func(t *testing.T) {
		tnt, found, err := r.query(localGID[:], 100)
		if err != nil || !found || tnt != "tenant-a" {
			t.Fatalf("got %q,%v,%v", tnt, found, err)
		}
	})
	t.Run("local miss", func(t *testing.T) {
		_, found, err := r.query(localGID[:], 999)
		if err != nil || found {
			t.Fatalf("expected not-found, got found=%v err=%v", found, err)
		}
	})
	t.Run("remote via peer", func(t *testing.T) {
		tnt, found, err := r.query(remoteGID[:], 200)
		if err != nil || !found || tnt != "tenant-b" {
			t.Fatalf("got %q,%v,%v", tnt, found, err)
		}
	})
	t.Run("unknown gid is not-found", func(t *testing.T) {
		_, found, err := r.query([]byte{9, 9, 9}, 1)
		if err != nil || found {
			t.Fatalf("expected not-found for unknown gid, got found=%v err=%v", found, err)
		}
	})
	t.Run("peer error propagates (fail-closed upstream)", func(t *testing.T) {
		r2 := &resolver{dir: dir, table: tb, peers: &fakePeer{err: errors.New("boom")}}
		if _, _, err := r2.query(remoteGID[:], 200); err == nil {
			t.Fatal("expected error from peer")
		}
	})
}

func TestParseGID(t *testing.T) {
	g, ok := parseGID("fe80:0000:0000:0000:0000:0000:0000:0001")
	if !ok {
		t.Fatal("parse failed")
	}
	if g[0] != 0xfe || g[1] != 0x80 || g[15] != 0x01 {
		t.Fatalf("parsed wrong: %x", g)
	}
	if _, ok := parseGID("not:a:gid"); ok {
		t.Fatal("expected parse failure")
	}
}
