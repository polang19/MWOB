package main

import (
	"context"
	"crypto/sha256"
	"fmt"
	"mwob.native/link"
	"net"
	"os"
	"strings"
	"testing"
	"time"
)

func paired(t *testing.T, a, b, room string) pair {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	type endpoint struct {
		c    net.Conn
		role bool
		e    error
	}
	ch := make(chan endpoint, 1)
	go func() { c, r, e := link.JoinRPC(ctx, a, room); ch <- endpoint{c, r, e} }()
	c, r, e := link.Join(ctx, b, room)
	d := <-ch
	if c != nil {
		t.Cleanup(func() { c.Close() })
	}
	if d.c != nil {
		t.Cleanup(func() { d.c.Close() })
	}
	if e != nil || d.e != nil || r == d.role {
		t.Fatal(e, d.e, r, d.role)
	}
	p := pair{c, d.c}
	verify(t, p)
	return p
}
func verify(t *testing.T, p pair) {
	p.a.SetDeadline(time.Now().Add(3 * time.Second))
	p.b.SetDeadline(time.Now().Add(3 * time.Second))
	if e := trip(p, 1, 2); e != nil {
		t.Fatal(e)
	}
}
func roomsFile(t *testing.T) string {
	p := t.TempDir() + "/rooms"
	if err := os.WriteFile(p, []byte(roomA+"\n"+roomB+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	return p
}

const roomA = "00000000000000000000000000000001"
const roomB = "00000000000000000000000000000002"

func TestRelay(t *testing.T) {
	bin := os.Getenv("MWOB_RELAY_BIN")
	if bin == "" {
		t.Skip("set MWOB_RELAY_BIN")
	}
	a, stop, e := launch(bin, roomsFile(t))
	if e != nil {
		t.Fatal(e)
	}
	defer stop()
	probe := func(room string) (string, error) { s, _, e := link.Probe(context.Background(), a, room); return s, e }
	if _, e = probe(strings.Repeat("f", 32)); e == nil {
		t.Fatal("unregistered room")
	}
	for i := 0; i < 6; i++ {
		for j := 0; ; j++ {
			s, e := probe(roomA)
			if s == "idle" && e == nil {
				break
			}
			if j > 50 {
				t.Fatal(s, e)
			}
			time.Sleep(20 * time.Millisecond)
		}
		p := paired(t, a, a, roomA)
		if s, e := probe(roomA); s != "paired" || e != nil {
			t.Fatal(s, e)
		}
		p.a.Close()
		p.b.Close()
	}
}
func TestClusterRecovery(t *testing.T) {
	bin := os.Getenv("MWOB_CLUSTER_BIN")
	if bin == "" {
		t.Skip("set MWOB_CLUSTER_BIN")
	}
	l := &lab{}
	defer l.stop()
	if e := l.start(bin, roomsFile(t)); e != nil {
		t.Fatal(e)
	}
	pairRoom := func(r string) pair { return paired(t, l.gates[0], l.gates[1], r) }
	first := pairRoom(roomA)
	second := pairRoom(roomB)
	key := func(r string) string { return fmt.Sprintf("mwob:route:%x", sha256.Sum256([]byte(r))) }
	owner := func(r string) string { return strings.Split(l.cli("get", key(r)), ":")[0] }
	a, b := owner(roomA), owner(roomB)
	if a == b || a == "" || b == "" {
		t.Fatal("balancing", a, b)
	}
	if l.cli("expire", key(roomB), "4") != "1" {
		t.Fatal("route missing")
	}
	time.Sleep(1600 * time.Millisecond)
	var ttl int
	fmt.Sscan(l.cli("ttl", key(roomB)), &ttl)
	if ttl < 60 {
		t.Fatal("lease not renewed", ttl)
	}
	for i := 0; l.events.Load() == 0; i++ {
		if i >= 50 {
			t.Fatal("missing Kafka event")
		}
		time.Sleep(100 * time.Millisecond)
	}
	idx := 0
	if a == "b" {
		idx = 1
	}
	stopChild(l.nodes[idx])
	first.a.Close()
	first.b.Close()
	for i := 0; l.cli("exists", "mwob:node:"+a) != "0"; i++ {
		if i > 70 {
			t.Fatal("lease stuck")
		}
		time.Sleep(100 * time.Millisecond)
	}
	replacement := pairRoom(roomA)
	if owner(roomA) != b {
		t.Fatal("failover failed")
	}
	verify(t, second)
	l.cli("set", key(roomB), b+":replacement", "EX", "30")
	second.a.SetReadDeadline(time.Now().Add(5 * time.Second))
	var one [1]byte
	if _, e := second.a.Read(one[:]); e == nil {
		t.Fatal("stale connection active")
	} else if n, ok := e.(net.Error); ok && n.Timeout() {
		t.Fatal("fencing timeout")
	}
	stopChild(l.redis)
	verify(t, replacement)
}
