package main

import (
	"bufio"
	"context"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"time"
)

// The lab only runs child processes on loopback. Existing MWOB_* and
// Redis authentication settings are never inherited by these processes.
type lab struct {
	dir, port string
	env       []string
	children  []*exec.Cmd
	redis     *exec.Cmd
	nodes     [2]*exec.Cmd
	gates     [2]string
	events    atomic.Int64
}

func stopChild(c *exec.Cmd) {
	if c == nil || c.ProcessState != nil {
		return
	}
	c.Process.Signal(os.Interrupt)
	timer := time.AfterFunc(2*time.Second, func() { c.Process.Kill() })
	defer timer.Stop()
	c.Wait()
}
func (l *lab) stop() {
	for i := len(l.children) - 1; i >= 0; i-- {
		stopChild(l.children[i])
	}
	if l.dir != "" {
		os.RemoveAll(l.dir)
	}
}
func (l *lab) cli(args ...string) string {
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "redis-cli", append([]string{"-h", "127.0.0.1", "-p", l.port, "--raw"}, args...)...)
	cmd.Env = l.env
	o, _ := cmd.Output()
	return strings.TrimSpace(string(o))
}
func (l *lab) spawn(bin string, args []string, extra ...string) (*exec.Cmd, string, error) {
	c := exec.Command(bin, args...)
	c.Env = append(append([]string{}, l.env...), extra...)
	c.Stderr = os.Stderr
	pipe, e := c.StdoutPipe()
	if e != nil {
		return nil, "", e
	}
	if e = c.Start(); e != nil {
		return nil, "", e
	}
	l.children = append(l.children, c)
	first := make(chan string, 1)
	go func() {
		sc := bufio.NewScanner(pipe)
		if sc.Scan() {
			first <- sc.Text()
		} else {
			first <- ""
		}
		for sc.Scan() {
			if strings.Contains(sc.Text(), "\"event\"") {
				l.events.Add(1)
			}
		}
	}()
	select {
	case line := <-first:
		if !strings.Contains(line, "127.0.0.1:") {
			return nil, "", fmt.Errorf("%s startup failed: %s", bin, line)
		}
		return c, line[strings.Index(line, "127.0.0.1:"):], nil
	case <-time.After(8 * time.Second):
		return nil, "", fmt.Errorf("%s startup timeout", bin)
	}
}
func (l *lab) start(bin, rooms string) error {
	for _, v := range os.Environ() {
		if !strings.HasPrefix(v, "MWOB_") && !strings.HasPrefix(v, "REDISCLI_") {
			l.env = append(l.env, v)
		}
	}
	var e error
	l.dir, e = os.MkdirTemp("", "mwob-lab-")
	if e != nil {
		return e
	}
	sock, e := net.Listen("tcp4", "127.0.0.1:0")
	if e != nil {
		return e
	}
	_, l.port, _ = net.SplitHostPort(sock.Addr().String())
	sock.Close()
	l.redis = exec.Command("redis-server", "--bind", "127.0.0.1", "--port", l.port, "--dir", l.dir, "--save", "", "--appendonly", "no")
	l.redis.Env = l.env
	if e = l.redis.Start(); e != nil {
		return e
	}
	l.children = append(l.children, l.redis)
	pid := fmt.Sprintf("process_id:%d\r", l.redis.Process.Pid)
	for i := 0; !strings.Contains(l.cli("info", "server"), pid); i++ {
		if i > 60 {
			return fmt.Errorf("isolated Redis failed to start")
		}
		time.Sleep(50 * time.Millisecond)
	}
	_, broker, e := l.spawn(filepath.Join(bin, "mwob-kafka-test"), nil)
	if e != nil {
		return e
	}
	l.env = append(l.env, "MWOB_ROOMS_FILE="+rooms, "MWOB_REDIS_PORT="+l.port, "MWOB_KAFKA="+broker)
	var names []string
	for i, name := range []string{"a", "b"} {
		c, addr, e := l.spawn(filepath.Join(bin, "mwob-relay"), []string{"0", "2"}, "MWOB_NODE="+name)
		if e != nil {
			return e
		}
		l.nodes[i] = c
		_, port, _ := net.SplitHostPort(addr)
		names = append(names, name+"="+port)
	}
	for i := 0; l.cli("exists", "mwob:node:a", "mwob:node:b") != "2"; i++ {
		if i > 90 {
			return fmt.Errorf("nodes did not register")
		}
		time.Sleep(50 * time.Millisecond)
	}
	for i := range l.gates {
		_, addr, e := l.spawn(filepath.Join(bin, "mwob-gateway"), []string{"0"}, "MWOB_NODES="+strings.Join(names, ","))
		if e != nil {
			return e
		}
		l.gates[i] = addr
	}
	return nil
}
