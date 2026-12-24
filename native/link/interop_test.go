package link

import (
	"bufio"
	"context"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

// Optional reference-client interoperability test. Not linked into binaries.
func TestPythonPeer(t *testing.T) {
	if os.Getenv("MWOB_TEST_PYTHON") == "" {
		t.Skip("set MWOB_TEST_PYTHON for reference-client tests")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	script := `
import asyncio
from mwob.config import Config
from mwob.agent import Agent
from mwob.platform.fake import FakeBackend
async def run():
    a=Agent(Config(machine_id="reference",bind="127.0.0.1",port=0,key="test-interop",clipboard=False),FakeBackend(1280,720,name="reference"))
    try:
        await a.start()
        print(a._server.sockets[0].getsockname()[1],flush=True)
        while "native" not in a._links:
            await asyncio.sleep(.01)
        await a._links["native"].closed_event.wait()
    finally:
        await a.aclose()
asyncio.run(run())
`
	cmd := exec.CommandContext(ctx, "python3", "-B", "-c", script)
	cmd.Dir = filepath.Join("..", "..")
	cmd.Stderr = os.Stderr
	stdout, e := cmd.StdoutPipe()
	if e != nil {
		t.Fatal(e)
	}
	if e = cmd.Start(); e != nil {
		t.Fatal(e)
	}
	defer func() { cancel(); cmd.Wait() }()
	scan := bufio.NewScanner(stdout)
	if !scan.Scan() {
		t.Fatal("no reference agent")
	}
	c, e := net.DialTimeout("tcp", "127.0.0.1:"+scan.Text(), time.Second)
	if e != nil {
		t.Fatal(e)
	}
	defer c.Close()
	s, e := Handshake(c, true, "test-interop", "native", Message{"id": "native", "monitors": []Message{{"x": 0, "y": 0, "w": 1920, "h": 1080}}})
	if e != nil {
		t.Fatal(e)
	}
	if s.Peer.Text("id") != "reference" {
		t.Fatal("peer identity")
	}
	for _, m := range []Message{{"t": "enter", "x": 10, "y": 11}, {"t": "move", "x": 80, "y": 91}, {"t": "ping", "n": 1234}} {
		if e = s.Write(m); e != nil {
			t.Fatal(e)
		}
	}
	for i := 0; i < 12; i++ {
		m, e := s.Read()
		if e != nil {
			t.Fatal(e)
		}
		if m.Text("t") == "pong" && m.Int("n") == 1234 {
			return
		}
	}
	t.Fatal("no pong")
}
