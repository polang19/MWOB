package main

import (
	"context"
	"net"
	"strings"
	"testing"
	"time"

	"mwob.native/link"
)

func TestDuplicateEndpoints(t *testing.T) {
	for _, address := range []string{":45870;:45870", "host:10;HOST:10", ":45870;:045870"} {
		if _, err := parseAddresses(config{address: address}, 0); err == nil {
			t.Errorf("duplicate accepted: %s", address)
		}
	}
}

// Use an actual authenticated connection; oversized optional payloads
// must not cost the user their keyboard/mouse session.
func TestClipboardFrameBudget(t *testing.T) {
	for _, ch := range []string{"&", "\x01"} {
		t.Run(ch, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			a, b := net.Pipe()
			defer a.Close()
			defer b.Close()
			peer := &stream{conn: b, out: make(chan link.Message, 4), clip: make(chan link.Message, 1)}
			done := make(chan error, 1)
			go func() {
				s, e := link.Handshake(b, false, "test", "receiver", nil)
				if e == nil {
					e = pump(ctx, s, peer, make(chan update, 1))
				}
				done <- e
			}()
			s, e := link.Handshake(a, true, "test", "sender", nil)
			if e != nil {
				t.Fatal(e)
			}
			body := strings.Repeat(ch, 1_000_000)
			peer.clip <- link.Message{"t": "clip", "k": "text", "d": body}
			limit := time.Now().Add(time.Second)
			for len(peer.clip) != 0 && time.Now().Before(limit) {
				time.Sleep(time.Millisecond)
			}
			if e = s.Write(link.Message{"t": "ping", "n": 77}); e != nil {
				t.Fatal(e)
			}
			seen := false
			for range 4 {
				m, e := s.Read()
				if e != nil {
					t.Fatalf("clipboard interrupted session: %v", e)
				}
				if m.Text("t") == "clip" {
					if m.Text("d") != body {
						t.Fatal("clipboard mismatch")
					}
					seen = true
				}
				if m.Text("t") == "pong" && m.Int("n") == 77 {
					if ch == "&" && !seen {
						continue
					}
					break
				}
				if seen {
					break
				}
			}
			if ch == "&" && !seen {
				t.Fatal("HTML text lost")
			}
			if e = s.Write(link.Message{"t": "ping", "n": 78}); e != nil {
				t.Fatal(e)
			}
			for {
				m, e := s.Read()
				if e != nil {
					t.Fatal(e)
				}
				if m.Text("t") == "pong" && m.Int("n") == 78 {
					break
				}
			}
			cancel()
			a.Close()
			select {
			case <-done:
			case <-time.After(time.Second):
				t.Fatal("reader stuck")
			}
		})
	}
}

func TestStopDuringHandshake(t *testing.T) {
	l, e := net.Listen("tcp4", "127.0.0.1:0")
	if e != nil {
		t.Fatal(e)
	}
	defer l.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go runAll(ctx, []config{{address: l.Addr().String(), key: "key", name: "p"}}, make(chan update, 8), done)
	l.(*net.TCPListener).SetDeadline(time.Now().Add(2 * time.Second))
	c, e := l.Accept()
	if e != nil {
		t.Fatal(e)
	}
	defer c.Close()
	var h [4]byte
	c.SetReadDeadline(time.Now().Add(time.Second))
	if _, e = c.Read(h[:]); e != nil {
		t.Fatal(e)
	}
	cancel()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("handshake did not stop")
	}
}
