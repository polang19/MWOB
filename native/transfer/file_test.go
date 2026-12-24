package transfer

import (
	"bytes"
	"context"
	"encoding/json"
	"mwob.native/link"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func connected(t *testing.T, change func(link.Message)) (a, b *Pipe, stop context.CancelFunc) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	a = New(ctx)
	b = New(ctx)
	wire := func(src, dst *Pipe, forward bool) {
		for {
			select {
			case <-ctx.Done():
				return
			case m := <-src.Out:
				raw, _ := json.Marshal(m)
				var v link.Message
				d := json.NewDecoder(bytes.NewReader(raw))
				d.UseNumber()
				if err := d.Decode(&v); err != nil {
					panic(err)
				}
				if forward && change != nil {
					change(v)
				}
				dst.Deliver(v)
			}
		}
	}
	go wire(a, b, true)
	go wire(b, a, false)
	return a, b, cancel
}
func wait(t *testing.T, p *Pipe, phase string) State {
	t.Helper()
	deadline := time.Now().Add(15 * time.Second)
	for {
		s := p.Status()
		if s.Phase == phase {
			return s
		}
		if s.Phase == "failed" || time.Now().After(deadline) {
			t.Fatalf("wanted %s got %s %s", phase, s.Phase, s.Detail)
		}
		time.Sleep(time.Millisecond)
	}
}
func makeSrc(t *testing.T, body []byte) string {
	src := filepath.Join(t.TempDir(), "传输测试.bin")
	if e := os.WriteFile(src, body, 0600); e != nil {
		t.Fatal(e)
	}
	return src
}

func TestNameSafety(t *testing.T) {
	for _, name := range []string{"", "..", ".", "a/b", "..\\a", "NUL.txt", "f:meta", "foo.", "CON", "a\x00", "x\u202egpj.exe", "  ", "COM2", "f*"} {
		if validName(name) {
			t.Error(name)
		}
	}
	for _, name := range []string{"数据 02.zip", "a&b.bin", "photo.jpg"} {
		if !validName(name) {
			t.Error(name)
		}
	}
	if _, e := manifest([]File{{Name: "a", Size: 1 << 33}}); e != nil {
		t.Fatal(e)
	}
	if _, e := manifest([]File{{Name: "a", Size: -1}}); e == nil {
		t.Fatal("negative size")
	}
}
func TestBatchNeverOverwrite(t *testing.T) {
	a, b, _ := connected(t, nil)
	dst := t.TempDir()
	payload := bytes.Repeat([]byte("hello"), Chunk)
	paths := []string{makeSrc(t, nil), makeSrc(t, payload), makeSrc(t, []byte("third"))}
	first := filepath.Join(dst, filepath.Base(paths[0]))
	os.WriteFile(first, []byte("existing"), 0600)
	if e := a.Start(paths); e != nil {
		t.Fatal(e)
	}
	offer := wait(t, b, "pending")
	if b.Accept("wrong", dst) {
		t.Fatal("stale offer accepted")
	}
	if !b.Accept(offer.ID, dst) {
		t.Fatal("accept failed")
	}
	s := wait(t, b, "done")
	wait(t, a, "done")
	if len(s.Paths) != 3 {
		t.Fatal(s)
	}
	for i, path := range s.Paths {
		want, e := os.ReadFile(paths[i])
		if e != nil {
			t.Fatal(e)
		}
		got, e := os.ReadFile(path)
		if e != nil || !bytes.Equal(want, got) {
			t.Fatal(path, e)
		}
	}
	if got, _ := os.ReadFile(first); string(got) != "existing" {
		t.Fatal("overwrote existing file")
	}
}
func TestDecline(t *testing.T) {
	a, b, _ := connected(t, nil)
	if e := a.Start([]string{makeSrc(t, []byte("secret"))}); e != nil {
		t.Fatal(e)
	}
	wait(t, b, "pending")
	b.Cancel()
	wait(t, b, "failed")
	wait(t, a, "failed")
}
func TestCorruption(t *testing.T) {
	for _, bad := range []string{"offset", "sha"} {
		t.Run(bad, func(t *testing.T) {
			a, b, _ := connected(t, func(m link.Message) {
				if bad == "offset" && m.Text("t") == "file.data" {
					m["offset"] = json.Number("1")
				}
				if bad == "sha" && m.Text("t") == "file.finish" {
					m["sha"] = "invalid"
				}
			})
			src := makeSrc(t, []byte("123"))
			dst := t.TempDir()
			if e := a.Start([]string{src}); e != nil {
				t.Fatal(e)
			}
			b.Accept(wait(t, b, "pending").ID, dst)
			wait(t, b, "failed")
			wait(t, a, "failed")
			if _, e := os.Stat(filepath.Join(dst, filepath.Base(src))); !os.IsNotExist(e) {
				t.Fatal("published bad data")
			}
		})
	}
}
func TestResumeAndRestart(t *testing.T) {
	for _, damage := range []bool{false, true} {
		t.Run(map[bool]string{true: "corrupt-prefix", false: "valid-prefix"}[damage], func(t *testing.T) {
			dst := t.TempDir()
			body := bytes.Repeat([]byte("abcdef"), 256*1024)
			src := makeSrc(t, body)
			a, b, stop := connected(t, func(m link.Message) {
				if m.Text("t") == "file.data" && m.Int("offset") >= Chunk*4 {
					time.Sleep(20 * time.Millisecond)
				}
			})
			if e := a.Start([]string{src}); e != nil {
				t.Fatal(e)
			}
			offer := wait(t, b, "pending")
			b.Accept(offer.ID, dst)
			until := time.Now().Add(4 * time.Second)
			for b.Status().Done < Chunk*2 {
				if time.Now().After(until) {
					t.Fatal("stalled")
				}
				time.Sleep(time.Millisecond)
			}
			stop()
			wait(t, b, "failed")
			wait(t, a, "failed")
			part := partPath(filepath.Join(dst, ".incomplete"), offer.Files[0])
			st, e := os.Stat(part)
			if e != nil || st.Size() == 0 || st.Size() >= int64(len(body)) {
				t.Fatal("partial file", st, e)
			}
			if damage {
				f, e := os.OpenFile(part, os.O_WRONLY, 0)
				if e != nil {
					t.Fatal(e)
				}
				f.Write([]byte("bad"))
				f.Close()
			}
			a, b, _ = connected(t, nil)
			if e = a.Start([]string{src}); e != nil {
				t.Fatal(e)
			}
			b.Accept(wait(t, b, "pending").ID, dst)
			s := wait(t, b, "done")
			wait(t, a, "done")
			if damage && s.Resumed != 0 || !damage && s.Resumed != st.Size() {
				t.Fatal("offset", s.Resumed, st.Size())
			}
			got, e := os.ReadFile(s.Paths[0])
			if e != nil || !bytes.Equal(got, body) {
				t.Fatal("mismatch", e)
			}
		})
	}
}
func TestSourceChangedBeforeAccept(t *testing.T) {
	a, b, _ := connected(t, nil)
	src := makeSrc(t, []byte("before"))
	a.Start([]string{src})
	s := wait(t, b, "pending")
	os.WriteFile(src, []byte(strings.Repeat("new", 40)), 0600)
	b.Accept(s.ID, t.TempDir())
	wait(t, a, "failed")
	wait(t, b, "failed")
}

func TestCancelWithFullQueue(t *testing.T) {
	p := New(context.Background())
	p.mu.Lock()
	j := p.begin("example", "sending")
	p.mu.Unlock()
	for range cap(p.Out) {
		p.Out <- link.Message{"t": "file.data", "id": "example"}
	}
	p.Cancel()
	p.finish(j, context.Canceled, nil)
	for len(p.Out) > 0 {
		if (<-p.Out).Text("t") == "file.cancel" {
			return
		}
	}
	t.Fatal("cancellation lost")
}
func TestResumeAcross4GiB(t *testing.T) {
	if os.Getenv("MWOB_LARGE_FILES") != "1" {
		t.Skip("opt-in sparse file test")
	}
	const off = int64(1<<32) - 123
	src := makeSrc(t, nil)
	f, err := os.OpenFile(src, os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	tail := bytes.Repeat([]byte("large"), Chunk)
	if _, err = f.WriteAt(tail, off); err != nil {
		t.Fatal(err)
	}
	if err = f.Close(); err != nil {
		t.Fatal(err)
	}
	dst := t.TempDir()
	a, b, _ := connected(t, nil)
	if err = a.Start([]string{src}); err != nil {
		t.Fatal(err)
	}
	s := wait(t, b, "pending")
	d := filepath.Join(dst, ".incomplete")
	if err = os.Mkdir(d, 0700); err != nil {
		t.Fatal(err)
	}
	part, e := os.Create(partPath(d, s.Files[0]))
	if e != nil {
		t.Fatal(e)
	}
	if e = part.Truncate(off); e != nil {
		t.Fatal(e)
	}
	part.Close()
	b.Accept(s.ID, dst)
	until := time.Now().Add(2 * time.Minute)
	for b.Status().Phase == "receiving" && time.Now().Before(until) {
		time.Sleep(10 * time.Millisecond)
	}
	out := wait(t, b, "done")
	wait(t, a, "done")
	if out.Resumed != off || out.Done != off+int64(len(tail)) {
		t.Fatal(out)
	}
	g, e := os.Open(out.Paths[0])
	if e != nil {
		t.Fatal(e)
	}
	defer g.Close()
	got := make([]byte, len(tail))
	if _, e = g.ReadAt(got, off); e != nil || !bytes.Equal(got, tail) {
		t.Fatal("large offset corrupted", e)
	}
	t.Logf("resumed at %d, saved %d", out.Resumed, out.Done)
}
