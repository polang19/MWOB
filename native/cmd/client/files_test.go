package main

import (
	"bufio"
	"context"
	"crypto/sha256"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"

	"mwob.native/link"
	"mwob.native/transfer"
)

func filePair(t *testing.T, relay bool) (*stream, *stream, <-chan update) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	var a, b net.Conn
	var err error
	role := true
	if relay {
		bin := os.Getenv("MWOB_RELAY_BIN")
		if bin == "" {
			t.Skip("set MWOB_RELAY_BIN")
		}
		room := strings.Repeat("9", 32)
		cmd := exec.Command(bin, "0", "2")
		for _, v := range os.Environ() {
			if !strings.HasPrefix(v, "MWOB_") {
				cmd.Env = append(cmd.Env, v)
			}
		}
		cmd.Env = append(cmd.Env, "MWOB_ROOMS="+room)
		cmd.Stderr = os.Stderr
		pipe, e := cmd.StdoutPipe()
		if e != nil {
			t.Fatal(e)
		}
		if e = cmd.Start(); e != nil {
			t.Fatal(e)
		}
		t.Cleanup(func() {
			cmd.Process.Signal(os.Interrupt)
			timer := time.AfterFunc(3*time.Second, func() { cmd.Process.Kill() })
			cmd.Wait()
			timer.Stop()
		})
		sc := bufio.NewScanner(pipe)
		if !sc.Scan() {
			t.Fatal("relay did not start")
		}
		addr := strings.TrimPrefix(sc.Text(), "listening ")
		dialCtx, stop := context.WithTimeout(ctx, 6*time.Second)
		defer stop()
		ch := make(chan net.Conn, 1)
		go func() { c, _, _ := link.JoinRPC(dialCtx, addr, room); ch <- c }()
		a, role, err = link.Join(dialCtx, addr, room)
		b = <-ch
		if err != nil || b == nil {
			t.Fatal("relay pairing", err)
		}
	} else {
		l, e := net.Listen("tcp4", "127.0.0.1:0")
		if e != nil {
			t.Fatal(e)
		}
		defer l.Close()
		a, e = net.Dial("tcp4", l.Addr().String())
		if e != nil {
			t.Fatal(e)
		}
		b, e = l.Accept()
		if e != nil {
			t.Fatal(e)
		}
	}
	t.Cleanup(func() { cancel(); a.Close(); b.Close() })
	hs := make(chan *link.Session, 1)
	go func() { s, _ := link.Handshake(b, !role, "test", "b", nil); hs <- s }()
	sa, e := link.Handshake(a, role, "test", "a", nil)
	if e != nil {
		t.Fatal(e)
	}
	sb := <-hs
	if sb == nil {
		t.Fatal("receiver handshake")
	}
	updates := make(chan update, 64)
	start := func(s *link.Session) *stream {
		p := &stream{conn: s.Conn, files: transfer.New(ctx), out: make(chan link.Message, 256), clip: make(chan link.Message, 1)}
		go func() { defer s.Conn.Close(); pump(ctx, s, p, updates) }()
		return p
	}
	return start(sa), start(sb), updates
}

func TestFileWithInput(t *testing.T) {
	for _, relay := range []bool{false, true} {
		t.Run(map[bool]string{true: "relay", false: "direct"}[relay], func(t *testing.T) {
			a, b, updates := filePair(t, relay)
			size := int64(8 << 20)
			if os.Getenv("MWOB_LARGE_FILES") == "1" {
				size = 1 << 30
			}
			src := filepath.Join(t.TempDir(), "大文件.bin")
			f, e := os.Create(src)
			if e != nil {
				t.Fatal(e)
			}
			block := make([]byte, 1<<20)
			for i := range block {
				block[i] = byte(i * 31)
			}
			digest := sha256.New()
			for i := int64(0); i < size; i += int64(len(block)) {
				block[0] = byte(i >> 20)
				if _, e = f.Write(block); e != nil {
					t.Fatal(e)
				}
				digest.Write(block)
			}
			if e = f.Close(); e != nil {
				t.Fatal(e)
			}
			if e = a.files.Start([]string{src}); e != nil {
				t.Fatal(e)
			}
			dst := t.TempDir()
			deadline := time.Now().Add(8 * time.Second)
			for b.files.Status().Phase != "pending" {
				if time.Now().After(deadline) {
					t.Fatal("offer timeout", a.files.Status(), b.files.Status())
				}
				time.Sleep(time.Millisecond)
			}
			start := time.Now()
			b.files.Accept(b.files.Status().ID, dst)
			tick := time.NewTicker(25 * time.Millisecond)
			defer tick.Stop()
			limit := time.After(4 * time.Minute)
			var rtts []time.Duration
			var ping time.Time
			for {
				select {
				case <-limit:
					t.Fatal("transfer timeout", a.files.Status(), b.files.Status())
				case <-tick.C:
					if ping.IsZero() {
						ping = time.Now()
						a.out <- link.Message{"t": "ping", "n": -1000}
					}
				case u := <-updates:
					if u.live == a && u.msg.Text("t") == "pong" && u.msg.Int("n") == -1000 {
						rtts = append(rtts, time.Since(ping))
						ping = time.Time{}
					}
				}
				sa, sb := a.files.Status(), b.files.Status()
				if sa.Phase == "failed" || sb.Phase == "failed" {
					t.Fatal(sa.Detail, sb.Detail)
				}
				if sa.Phase == "done" && sb.Phase == "done" && len(rtts) > 0 {
					elapsed := time.Since(start)
					sort.Slice(rtts, func(i, j int) bool { return rtts[i] < rtts[j] })
					t.Logf("%d MiB, %.2f MiB/s, %d in-band pings p95 %v max %v", size>>20, float64(size>>20)/elapsed.Seconds(), len(rtts), rtts[len(rtts)*95/100], rtts[len(rtts)-1])
					in, e := os.Open(sb.Paths[0])
					if e != nil {
						t.Fatal(e)
					}
					defer in.Close()
					sum := sha256.New()
					n, e := io.Copy(sum, in)
					if e != nil || n != size || fmt.Sprintf("%x", digest.Sum(nil)) != fmt.Sprintf("%x", sum.Sum(nil)) {
						t.Fatal("file differs from original", e, n)
					}
					break
				}
			}
		})
	}
}
