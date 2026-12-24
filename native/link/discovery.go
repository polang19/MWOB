package link

import (
	"context"
	"crypto/hmac"
	"encoding/binary"
	"errors"
	"net"
	"strconv"
	"time"
)

func beacon(name, key string, port int, now time.Time) []byte {
	b := binary.BigEndian.AppendUint64([]byte("MWD1"), uint64(now.Unix()))
	b = binary.BigEndian.AppendUint16(b, uint16(port))
	b = append(b, name...)
	return append(b, mac([]byte(key), b)...)
}
func parseBeacon(b []byte, key string, now time.Time) (string, int) {
	if len(b) < 47 || len(b) > 302 || string(b[:4]) != "MWD1" {
		return "", 0
	}
	n := len(b) - 32
	if !hmac.Equal(b[n:], mac([]byte(key), b[:n])) {
		return "", 0
	}
	t := int64(binary.BigEndian.Uint64(b[4:]))
	if t < now.Unix()-30 || t > now.Unix()+30 {
		return "", 0
	}
	return string(b[14:n]), int(binary.BigEndian.Uint16(b[12:]))
}

// Discover only advertises an existing listener. A single deterministic
// dialer avoids simultaneous connections. Session authentication is mandatory.
func Discover(ctx context.Context, l net.Listener, name, key string) (net.Conn, bool, error) {
	group := &net.UDPAddr{IP: net.IPv4(239, 255, 45, 87), Port: 45875}
	rx, e := net.ListenMulticastUDP("udp4", nil, group)
	if e != nil {
		return nil, false, e
	}
	defer rx.Close()
	tx, e := net.DialUDP("udp4", nil, group)
	if e != nil {
		return nil, false, e
	}
	return discover(ctx, l, name, key, rx, tx)
}

// A TCP dial can succeed while the peer is still waiting for our datagram.
// Keep advertising until the handshake receives its first response.
type announcingConn struct {
	net.Conn
	cancel context.CancelFunc
}

func (c *announcingConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	c.cancel()
	return n, err
}
func (c *announcingConn) Close() error {
	c.cancel()
	return c.Conn.Close()
}

func discover(ctx context.Context, l net.Listener, name, key string, rx, tx *net.UDPConn) (net.Conn, bool, error) {
	port := l.Addr().(*net.TCPAddr).Port
	ctx, cancel := context.WithCancel(ctx)
	keep := false
	defer func() {
		if !keep {
			cancel()
		}
	}()
	defer context.AfterFunc(ctx, func() { rx.Close() })()
	go func() {
		defer tx.Close()
		tick := time.NewTicker(time.Second)
		defer tick.Stop()
		for {
			tx.Write(beacon(name, key, port, time.Now()))
			select {
			case <-ctx.Done():
				return
			case <-tick.C:
			}
		}
	}()
	var buf [512]byte
	for ctx.Err() == nil {
		n, peer, err := rx.ReadFromUDP(buf[:])
		if err != nil {
			return nil, false, err
		}
		other, p := parseBeacon(buf[:n], key, time.Now())
		if other == "" || other == name || p == 0 {
			continue
		}
		if name < other {
			d := net.Dialer{Timeout: 4 * time.Second}
			c, err := d.DialContext(ctx, "tcp4", net.JoinHostPort(peer.IP.String(), strconv.Itoa(p)))
			if err != nil {
				return nil, false, err
			}
			keep = true
			return &announcingConn{c, cancel}, true, nil
		}
		tcp, ok := l.(*net.TCPListener)
		if !ok {
			return nil, false, errors.New("expected TCP listener")
		}
		tcp.SetDeadline(time.Now().Add(5 * time.Second))
		defer tcp.SetDeadline(time.Time{})
		c, err := tcp.Accept()
		return c, false, err
	}
	return nil, false, ctx.Err()
}
