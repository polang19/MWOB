package main

import (
	"context"
	"mwob.native/link"
	"net"
	"strings"
	"testing"
	"time"
)

func TestSettings(t *testing.T) {
	for _, addr := range []string{"", ":0", ":99999", "host", "bad:hi", strings.Repeat(":42;", 5)} {
		if _, e := parseAddresses(config{address: addr}, 0); e == nil {
			t.Fatal(addr)
		}
	}
	cfg, e := parseAddresses(config{address: ":10;example.org:20"}, 3)
	if e != nil || cfg[1].slot != 0 {
		t.Fatal(cfg, e)
	}
	if _, e = parseAddresses(config{address: "host:42", discover: true}, 0); e == nil {
		t.Fatal("invalid discovery")
	}
}
func TestStopReconnectAndRebind(t *testing.T) {
	l, e := net.Listen("tcp4", "127.0.0.1:0")
	if e != nil {
		t.Fatal(e)
	}
	_, port, _ := net.SplitHostPort(l.Addr().String())
	l.Close()
	for range 2 {
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		ch := make(chan update, 16)
		done := make(chan struct{})
		go runAll(ctx, []config{{name: "a", key: "secret", address: ":" + port}}, ch, done)
		next := func() update {
			select {
			case u := <-ch:
				return u
			case <-time.After(4 * time.Second):
				t.Fatal("timeout")
				return update{}
			}
		}
		for i := 0; i < 2; i++ {
			for !strings.Contains(next().status, "等待直连") {
			}
			c, e := net.DialTimeout("tcp", "127.0.0.1:"+port, time.Second)
			if e != nil {
				t.Fatal(e)
			}
			s, e := link.Handshake(c, true, "secret", "b", nil)
			if e != nil {
				t.Fatal(e)
			}
			peer := next().live
			if peer == nil {
				t.Fatal("missing client")
			}
			if e = s.Write(link.Message{"t": "ping", "n": 3}); e != nil {
				t.Fatal(e)
			}
			if m, e := s.Read(); e != nil || m.Int("n") != 3 {
				t.Fatal(m, e)
			}
			if e = s.Write(link.Message{"t": "enter"}); e != nil {
				t.Fatal(e)
			}
			if next().msg.Text("t") != "enter" {
				t.Fatal("event lost")
			}
			peer.clip <- link.Message{"t": "clip", "d": "中文"}
			if m, e := s.Read(); e != nil || m.Text("d") != "中文" {
				t.Fatal(m, e)
			}
			if i == 1 {
				cancel()
			}
			c.Close()
		}
		select {
		case <-done:
		case <-time.After(time.Second):
			t.Fatal("listener not released")
		}
	}
}
