//go:build windows && amd64

package main

import (
	"context"
	"fmt"
	"mwob.native/link"
	"net"
	"time"
)

type config struct {
	name, key, address, room string
	layout                   link.Message
}
type update struct {
	status string
	live   *stream
	msg    link.Message
}
type stream struct {
	out  chan link.Message
	conn net.Conn
}

func serve(ctx context.Context, cfg config, updates chan<- update) {
	push := func(u update) bool {
		select {
		case updates <- u:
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
		case listener != nil:
			push(update{status: "等待直连 " + cfg.address})
			c, err = listener.Accept()
		case cfg.room != "":
			push(update{status: "正在连接中继并等待配对"})
			c, client, err = link.Join(ctx, cfg.address, cfg.room)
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
				live := &stream{make(chan link.Message, 256), c}
				if push(update{status: "已连接 " + session.Peer.Text("id"), live: live, msg: session.Peer}) {
					err = pump(ctx, session, live, updates)
				}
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
		for {
			var m link.Message
			select {
			case <-ctx.Done():
				return
			case m = <-live.out:
			case now := <-ticker.C:
				m = link.Message{"t": "ping", "n": now.UnixMilli()}
			}
			if s.Write(m) != nil {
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
		if m.Text("t") == "ping" {
			select {
			case live.out <- link.Message{"t": "pong", "n": m["n"]}:
			case <-ctx.Done():
				return ctx.Err()
			}
			continue
		}
		select {
		case updates <- update{live: live, msg: m}:
			wake()
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}
