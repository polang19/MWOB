package link

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"net"
	"testing"
	"time"
)

func TestRoundTrip(t *testing.T) {
	a, b := net.Pipe()
	defer a.Close()
	defer b.Close()
	done := make(chan error, 1)
	go func() {
		s, e := Handshake(b, false, "test", "b", nil)
		if e == nil {
			var m Message
			m, e = s.Read()
			if e == nil {
				e = s.Write(m)
			}
		}
		done <- e
	}()
	s, e := Handshake(a, true, "test", "a", nil)
	if e != nil {
		t.Fatal(e)
	}
	data := string(bytes.Repeat([]byte("控制"), 512))
	if e = s.Write(Message{"t": "clip", "d": data, "n": int64(9007199254740993)}); e != nil {
		t.Fatal(e)
	}
	m, e := s.Read()
	if e != nil || m.Text("d") != data || m.Int("n") != 9007199254740993 {
		t.Fatal(e)
	}
	if e = <-done; e != nil {
		t.Fatal(e)
	}
}
func TestRejectWrongKey(t *testing.T) {
	a, b := net.Pipe()
	defer a.Close()
	go func() { defer b.Close(); Handshake(b, false, "no", "b", nil) }()
	if _, e := Handshake(a, true, "yes", "a", nil); e == nil {
		t.Fatal("accepted wrong key")
	}
}
func TestFrameVector(t *testing.T) {
	a, b := net.Pipe()
	defer a.Close()
	defer b.Close()
	d := keys([]byte("test"))
	go write(a, &d, Message{"t": "ping"})
	buf := make([]byte, 128)
	b.SetReadDeadline(time.Now().Add(time.Second))
	n, e := b.Read(buf)
	if e != nil {
		t.Fatal(e)
	}
	hash := sha256.Sum256(buf[:n])
	if hex.EncodeToString(hash[:]) != "8fb1f6b97333b1c96237d2aecb7dead8b14dad5992911b885bcfaa2550ab8502" {
		t.Fatalf("unexpected frame: %x", buf[:n])
	}
	check := func(want bool) {
		go a.Write(buf[:n])
		_, e := read(b, &d)
		if (e == nil) != want {
			t.Fatal("MAC/sequence check", e)
		}
	}
	d = keys([]byte("test"))
	buf[n-1] ^= 1
	check(false)
	buf[n-1] ^= 1
	check(true)
	check(false)
}
