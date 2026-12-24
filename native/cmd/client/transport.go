package main

import (
	"context"
	"encoding/hex"
	"errors"
	"fmt"
	"mwob.native/link"
	"mwob.native/transfer"
	"net"
	"strconv"
	"strings"
	"sync"
	"time"
)

type config struct {
	name, key, address, room string
	layout                   link.Message
	slot                     int
	discover, rpc            bool
	wake                     func()
}
type update struct {
	slot   int
	status string
	live   *stream
	msg    link.Message
}
type stream struct {
	fileCapable bool // owned by the UI thread
	files       *transfer.Pipe
	name        string
	out         chan link.Message
	clip        chan link.Message
	slot        int
	wake        func()
	conn        net.Conn
}

func serve(ctx context.Context, cfg config, updates chan<- update) {
	push := func(u update) bool {
		u.slot = cfg.slot
		select {
		case updates <- u:
			if cfg.wake != nil {
				cfg.wake()
			}
			return true
		case <-ctx.Done():
			return false
		}
	}
	var listener net.Listener
	if cfg.room == "" {
		host, _, err := net.SplitHostPort(cfg.address)
		if err != nil {
			push(update{status: "地址格式为 host:port 或 :port"})
			return
		}
		if host == "" {
			listener, err = net.Listen("tcp4", cfg.address)
			if err != nil {
				push(update{status: err.Error()})
				return
			}
			defer listener.Close()
			defer context.AfterFunc(ctx, func() { listener.Close() })()
		}
	}
	delay := time.Second
	for ctx.Err() == nil {
		var c net.Conn
		var client bool
		var err error
		switch {
		case listener != nil && cfg.discover:
			push(update{status: "发现中 · UDP 45875"})
			c, client, err = link.Discover(ctx, listener, cfg.name, cfg.key)
		case listener != nil:
			push(update{status: "等待直连 " + cfg.address})
			c, err = listener.Accept()
		case cfg.room != "":
			push(update{status: "正在连接中继并等待配对"})
			if cfg.rpc {
				c, client, err = link.JoinRPC(ctx, cfg.address, cfg.room)
			} else {
				c, client, err = link.Join(ctx, cfg.address, cfg.room)
			}
		default:
			push(update{status: "正在直连 " + cfg.address})
			client = true
			d := net.Dialer{Timeout: 5 * time.Second}
			c, err = d.DialContext(ctx, "tcp", cfg.address)
		}
		if err == nil {
			stop := context.AfterFunc(ctx, func() { c.Close() })
			var session *link.Session
			session, err = link.Handshake(c, client, cfg.key, cfg.name, cfg.layout)
			if err == nil {
				delay = time.Second
				fileCtx, stopFiles := context.WithCancel(ctx)
				live := &stream{files: transfer.New(fileCtx), name: session.Peer.Text("id"), out: make(chan link.Message, 256), clip: make(chan link.Message, 1), conn: c, slot: cfg.slot, wake: cfg.wake}
				if push(update{status: "已连接 " + session.Peer.Text("id"), live: live, msg: session.Peer}) {
					err = pump(ctx, session, live, updates)
				}
				stopFiles()
			}
			stop()
			c.Close()
		}
		if ctx.Err() != nil {
			return
		}
		push(update{status: fmt.Sprintf("连接断开，%s 后重试 · %v", delay, err)})
		select {
		case <-ctx.Done():
			return
		case <-time.After(delay):
		}
		delay = min(8*time.Second, 2*delay)
	}
}

func pump(parent context.Context, s *link.Session, live *stream, updates chan<- update) error {
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	go func() {
		ticker := time.NewTicker(2 * time.Second)
		defer ticker.Stop()
		var bulk <-chan link.Message
		if live.files != nil {
			bulk = live.files.Out
		}
		for {
			var m link.Message
			// Drain queued input before scheduling another file chunk.
			select {
			case <-ctx.Done():
				return
			case m = <-live.out:
			default:
				select {
				case m = <-bulk:
				case <-ctx.Done():
					return
				case m = <-live.out:
				case m = <-live.clip:
				case now := <-ticker.C:
					m = link.Message{"t": "ping", "n": now.UnixMilli()}
				}
			}
			if err := s.Write(m); err != nil {
				if m.Text("t") == "clip" && errors.Is(err, link.ErrFrameTooLarge) {
					continue
				}
				s.Conn.Close()
				return
			}
		}
	}()
	for {
		m, e := s.Read()
		if e != nil {
			return e
		}
		if strings.HasPrefix(m.Text("t"), "file.") {
			if live.files != nil {
				live.files.Deliver(m)
			}
			continue
		}
		if m.Text("t") == "ping" {
			select {
			case live.out <- link.Message{"t": "pong", "n": m["n"]}:
			default:
				return fmt.Errorf("control queue busy")
			}
			continue
		}
		select {
		case updates <- update{slot: live.slot, live: live, msg: m}:
			if live.wake != nil {
				live.wake()
			}
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}

func parseAddresses(cfg config, side int) ([]config, error) {
	if cfg.room != "" {
		raw, e := hex.DecodeString(cfg.room)
		if e != nil || len(raw) != 16 || hex.EncodeToString(raw) != cfg.room {
			return nil, fmt.Errorf("房间码须为 32 位小写十六进制")
		}
	}
	parts := strings.Split(cfg.address, ";")
	if len(parts) > 4 || ((cfg.room != "" || cfg.discover) && len(parts) != 1) || len(cfg.name) > 256 {
		return nil, fmt.Errorf("最多 4 个直连地址，中继或发现仅支持一对一")
	}
	var out []config
	seen := make(map[string]bool)
	for i, address := range parts {
		cfg.address = strings.TrimSpace(address)
		host, p, e := net.SplitHostPort(cfg.address)
		port, err := strconv.Atoi(p)
		if e != nil || err != nil || port < 1 || port > 65535 {
			return nil, fmt.Errorf("请填写 IP:端口 或 :端口")
		}
		if cfg.discover && (host != "" || cfg.room != "") {
			return nil, fmt.Errorf("发现模式请填写 :端口 并清空房间码")
		}
		if cfg.room != "" && host == "" {
			return nil, fmt.Errorf("请填写中继地址")
		}
		endpoint := net.JoinHostPort(strings.ToLower(host), strconv.Itoa(port))
		if seen[endpoint] {
			return nil, fmt.Errorf("地址重复：%s", cfg.address)
		}
		seen[endpoint] = true
		cfg.slot = (side + i) % 4
		out = append(out, cfg)
	}
	return out, nil
}
func runAll(ctx context.Context, configs []config, ch chan<- update, done chan struct{}) {
	defer close(done)
	var group sync.WaitGroup
	for _, cfg := range configs {
		group.Add(1)
		go func() { defer group.Done(); serve(ctx, cfg, ch) }()
	}
	group.Wait()
}
