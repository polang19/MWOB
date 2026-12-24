package link

import (
	"context"
	"io"
	"net"
	"testing"
	"time"
)

func TestDiscovery(t *testing.T) {
	now := time.Now()
	b := beacon("desk", "key", 45870, now)
	if n, p := parseBeacon(b, "key", now); n != "desk" || p != 45870 {
		t.Fatal(n, p)
	}
	if n, _ := parseBeacon(b, "other", now); n != "" {
		t.Fatal(n)
	}
	if n, _ := parseBeacon(b, "key", now.Add(time.Minute)); n != "" {
		t.Fatal(n)
	}
	for i := 0; i < len(b); i++ {
		if n, _ := parseBeacon(b[:i], "key", now); n != "" {
			t.Fatal(i)
		}
	}
}
func TestLateDiscoveryBeacon(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	udp := func() *net.UDPConn {
		s, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { s.Close() })
		return s
	}
	a, b := udp(), udp()
	tx, err := net.DialUDP("udp4", nil, b.LocalAddr().(*net.UDPAddr))
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Close()
	l, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	port := l.Addr().(*net.TCPAddr).Port
	if _, err = b.WriteToUDP(beacon("b", "key", port, time.Now()), a.LocalAddr().(*net.UDPAddr)); err != nil {
		t.Fatal(err)
	}
	c, dialed, err := discover(ctx, l, "a", "key", a, tx)
	if err != nil || !dialed {
		t.Fatal(err)
	}
	defer c.Close()
	var buf [512]byte
	b.SetReadDeadline(time.Now().Add(3 * time.Second))
	// Lose the first datagram. The listener has not called Accept yet.
	for range 2 {
		n, _, err := b.ReadFromUDP(buf[:])
		if err != nil {
			t.Fatal(err)
		}
		if name, _ := parseBeacon(buf[:n], "key", time.Now()); name != "a" {
			t.Fatal(name)
		}
	}
	other, err := l.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer other.Close()
	if _, err = other.Write([]byte("x")); err != nil {
		t.Fatal(err)
	}
	if _, err = io.ReadFull(c, buf[:1]); err != nil {
		t.Fatal(err)
	}
}
func TestRPCResponse(t *testing.T) {
	for _, tc := range []struct {
		body  string
		valid bool
	}{{"MR04\x00\x04\x08\x01\x10\x06", true}, {"MR04\x00\x04\x08\x02\x10\x06", false}, {"MR04\x02\x01", false}, {"MW01\x00\x00", false}} {
		a, b := net.Pipe()
		a.SetDeadline(time.Now().Add(time.Second))
		go func() { defer b.Close(); io.ReadFull(b, make([]byte, 44)); io.WriteString(b, tc.body) }()
		v, e := call(a, "0123456789abcdef0123456789abcdef", 1, 5)
		a.Close()
		if (e == nil) != tc.valid || tc.valid && v != 6 {
			t.Fatal(v, e)
		}
	}
}
