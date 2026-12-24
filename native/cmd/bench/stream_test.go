package main

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net"
	"os"
	"testing"
	"time"

	"mwob.native/link"
)

func testRelay(t *testing.T) string {
	t.Helper()
	bin := os.Getenv("MWOB_RELAY_BIN")
	if bin == "" {
		t.Skip("set MWOB_RELAY_BIN")
	}
	addr, stop, err := launch(bin, roomsFile(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(stop)
	return addr
}

func waitState(t *testing.T, address, want string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	for {
		s, _, err := link.Probe(ctx, address, roomA)
		if err == nil && s == want {
			return
		}
		if ctx.Err() != nil {
			t.Fatalf("expected %s, got %s (%v)", want, s, err)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func TestWaitingCancelAndReuse(t *testing.T) {
	addr := testRelay(t)
	for range 12 {
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		go func() {
			c, _, e := link.JoinRPC(ctx, addr, roomA)
			if c != nil {
				c.Close()
			}
			done <- e
		}()
		waitState(t, addr, "waiting")
		cancel()
		select {
		case e := <-done:
			if e == nil {
				t.Fatal("unexpected join")
			}
		case <-time.After(time.Second):
			t.Fatal("join did not cancel")
		}
		waitState(t, addr, "idle")
	}
	p := paired(t, addr, addr, roomA)
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if c, _, err := link.Join(ctx, addr, roomA); err == nil {
		c.Close()
		t.Fatal("third endpoint admitted")
	}
	verify(t, p)
}

// Fill one direction while leaving the other free. The FIN must be delivered
// only after all bytes, and reverse writes must still work after EOF.
func exerciseHalfClose(t *testing.T, p pair) {
	t.Helper()
	a, b := p.a.(*net.TCPConn), p.b.(*net.TCPConn)
	limit := time.Now().Add(15 * time.Second)
	a.SetDeadline(limit)
	b.SetDeadline(limit)
	if err := a.SetWriteBuffer(32768); err != nil {
		t.Fatal(err)
	}
	if err := b.SetReadBuffer(131072); err != nil {
		t.Fatal(err)
	}
	payload := bytes.Repeat([]byte("0123456789abcdef"), 512*1024)
	result := make(chan error, 1)
	go func() {
		_, e := io.Copy(a, bytes.NewReader(payload))
		if e == nil {
			e = a.CloseWrite()
		}
		result <- e
	}()
	time.Sleep(100 * time.Millisecond)
	checkReverse := func() {
		if _, err := b.Write([]byte("ack")); err != nil {
			t.Fatal(err)
		}
		var got [3]byte
		if _, err := io.ReadFull(a, got[:]); err != nil || string(got[:]) != "ack" {
			t.Fatal("reverse", got, err)
		}
	}
	checkReverse()
	got, err := io.ReadAll(io.LimitReader(b, int64(len(payload)+1)))
	if err != nil || !bytes.Equal(got, payload) {
		t.Fatalf("payload length %d: %v", len(got), err)
	}
	if err = <-result; err != nil {
		t.Fatal(err)
	}
	checkReverse()
	if err = b.CloseWrite(); err != nil {
		t.Fatal(err)
	}
	if n, err := a.Read(got[:1]); n != 0 || !errors.Is(err, io.EOF) {
		t.Fatal("missing EOF", n, err)
	}
}
func TestRelayHalfClose(t *testing.T) {
	addr := testRelay(t)
	exerciseHalfClose(t, paired(t, addr, addr, roomA))
	waitState(t, addr, "idle")
}
func TestGatewayHalfClose(t *testing.T) {
	bin := os.Getenv("MWOB_CLUSTER_BIN")
	if bin == "" {
		t.Skip("set MWOB_CLUSTER_BIN")
	}
	l := &lab{}
	defer l.stop()
	if err := l.start(bin, roomsFile(t)); err != nil {
		t.Fatal(err)
	}
	exerciseHalfClose(t, paired(t, l.gates[0], l.gates[1], roomA))
}
func TestIdleReaping(t *testing.T) {
	if os.Getenv("MWOB_LONG_TESTS") != "1" {
		t.Skip("set MWOB_LONG_TESTS=1 for 30s timeout")
	}
	addr := testRelay(t)
	p := paired(t, addr, addr, roomA)
	start := time.Now()
	p.a.SetReadDeadline(start.Add(36 * time.Second))
	var b [1]byte
	if _, err := p.a.Read(b[:]); !errors.Is(err, io.EOF) || time.Since(start) < 29*time.Second {
		t.Fatal("idle close", time.Since(start), err)
	}
	waitState(t, addr, "idle")
	paired(t, addr, addr, roomA)
}
