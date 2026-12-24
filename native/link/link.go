// Package link implements the existing MWOB v1 transport for compatibility.
// A session has one reader and one writer. No keys or inputs are logged.
package link

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/sha3"
	"crypto/tls"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"time"
)

const MaxFrame = 4 << 20

// ErrFrameTooLarge is returned before any frame bytes or sequence numbers are consumed.
var ErrFrameTooLarge = errors.New("frame too big")

var be = binary.BigEndian

type Message map[string]any
type direction struct {
	enc, mac []byte
	seq      uint64
}
type Session struct {
	Conn       net.Conn
	Peer       Message
	send, recv direction
}

func mac(key []byte, parts ...[]byte) []byte {
	h := hmac.New(sha256.New, key)
	for _, p := range parts {
		h.Write(p)
	}
	return h.Sum(nil)
}
func keys(secret []byte) direction {
	return direction{mac(secret, []byte("enc")), mac(secret, []byte("mac")), 0}
}
func (d *direction) crypt(data, seq []byte) {
	stream := sha3.NewSHAKE128()
	stream.Write(d.enc)
	stream.Write(seq)
	var mask [1024]byte
	for len(data) > 0 {
		n := min(len(data), len(mask))
		stream.Read(mask[:n])
		for i := 0; i < n; i++ {
			data[i] ^= mask[i]
		}
		data = data[n:]
	}
}
func write(c net.Conn, d *direction, m Message) error {
	var data []byte
	var err error
	if m.Text("t") == "clip" {
		// Clipboard text is sent over a framed stream, never embedded in HTML.
		var buf bytes.Buffer
		enc := json.NewEncoder(&buf)
		enc.SetEscapeHTML(false)
		if err = enc.Encode(m); err == nil {
			data = bytes.TrimSuffix(buf.Bytes(), []byte{'\n'})
		}
	} else {
		data, err = json.Marshal(m)
	}
	if err != nil {
		return err
	}
	if len(data) > MaxFrame {
		return ErrFrameTooLarge
	}
	out := make([]byte, 4, 8+len(data)+16)
	be.PutUint32(out, uint32(len(data)))
	if d == nil {
		out = append(out, data...)
	} else {
		if d.seq >= 1<<32 {
			return errors.New("reconnect for new keys")
		}
		seq := be.AppendUint32(nil, uint32(d.seq))
		d.seq++
		d.crypt(data, seq)
		out = append(out, seq...)
		out = append(out, data...)
		out = append(out, mac(d.mac, []byte("mwob1"), seq, data)[:16]...)
	}
	_, err = c.Write(out)
	return err
}
func read(c net.Conn, d *direction) (Message, error) {
	var head [8]byte
	size := 4
	extra := 0
	if d != nil {
		size = 8
		extra = 16
	}
	if _, err := io.ReadFull(c, head[:size]); err != nil {
		return nil, err
	}
	n := int(be.Uint32(head[:4]))
	if n < 2 || n > MaxFrame {
		return nil, errors.New("invalid frame length")
	}
	data := make([]byte, n+extra)
	if _, err := io.ReadFull(c, data); err != nil {
		return nil, err
	}
	if d != nil {
		seq := head[4:]
		if uint64(be.Uint32(seq)) != d.seq || !hmac.Equal(data[n:], mac(d.mac, []byte("mwob1"), seq, data[:n])[:16]) {
			return nil, errors.New("invalid sequence or MAC")
		}
		d.crypt(data[:n], seq)
		d.seq++
	}
	var msg Message
	decoder := json.NewDecoder(bytes.NewReader(data[:n]))
	decoder.UseNumber()
	if err := decoder.Decode(&msg); err != nil {
		return nil, err
	}
	if msg == nil || decoder.InputOffset() != int64(n) {
		return nil, errors.New("invalid message")
	}
	return msg, nil
}
func (s *Session) Write(m Message) error {
	s.Conn.SetWriteDeadline(time.Now().Add(2 * time.Second))
	return write(s.Conn, &s.send, m)
}
func (s *Session) Read() (Message, error) {
	s.Conn.SetReadDeadline(time.Now().Add(8 * time.Second))
	return read(s.Conn, &s.recv)
}
func (m Message) Int(k string) int     { v, _ := m[k].(json.Number); i, _ := v.Int64(); return int(i) }
func (m Message) Text(k string) string { v, _ := m[k].(string); return v }
func Handshake(c net.Conn, client bool, key, name string, layout Message) (*Session, error) {
	if key == "" || name == "" {
		return nil, errors.New("missing key or name")
	}
	c.SetDeadline(time.Now().Add(8 * time.Second))
	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return nil, err
	}
	hello := Message{"t": "hello", "v": 1, "nonce": hex.EncodeToString(nonce[:]), "id": name, "name": name, "layout": layout}
	if client {
		if err := write(c, nil, hello); err != nil {
			return nil, err
		}
	}
	peer, err := read(c, nil)
	if err != nil {
		return nil, err
	}
	expected := "hello"
	if client {
		expected = "hello_ack"
	}
	other, err := hex.DecodeString(peer.Text("nonce"))
	if err != nil || len(other) != 16 || peer.Int("v") != 1 || peer.Text("t") != expected || peer.Text("id") == "" || peer.Text("id") == name {
		return nil, errors.New("bad handshake or duplicate name")
	}
	nc, ns := nonce[:], other
	if !client {
		nc, ns = ns, nc
		hello["t"] = "hello_ack"
		if err = write(c, nil, hello); err != nil {
			return nil, err
		}
	}
	psk := sha256.Sum256([]byte("mwob-psk:" + key))
	derive := func(label string) []byte { return mac(psk[:], []byte("mwob-v1"+label), nc, ns) }
	proof := func(client bool) Message {
		if client {
			return Message{"t": "auth", "proof": hex.EncodeToString(derive("client-auth"))}
		}
		return Message{"t": "auth_ok", "proof": hex.EncodeToString(derive("server-auth"))}
	}
	if client {
		if err = write(c, nil, proof(true)); err != nil {
			return nil, err
		}
	}
	got, err := read(c, nil)
	if err != nil {
		return nil, err
	}
	want := proof(!client)
	if got.Text("t") != want.Text("t") || !hmac.Equal([]byte(got.Text("proof")), []byte(want.Text("proof"))) {
		return nil, errors.New("authentication failed")
	}
	if !client {
		if err = write(c, nil, proof(false)); err != nil {
			return nil, err
		}
	}
	master := derive("session")
	tx, rx := keys(mac(master, []byte("c2s"))), keys(mac(master, []byte("s2c")))
	if !client {
		tx, rx = rx, tx
	}
	c.SetDeadline(time.Time{})
	return &Session{c, peer, tx, rx}, nil
}

// Join uses the relay's MW01 stream upgrade.
func Join(ctx context.Context, address, room string) (net.Conn, bool, error) {
	return JoinFrom(ctx, address, room, nil)
}

// JoinFrom also lets a local load generator select its source address.
func JoinFrom(ctx context.Context, address, room string, local *net.TCPAddr) (net.Conn, bool, error) {
	c, err := dialRelay(ctx, address, room, local)
	if err != nil {
		return nil, false, err
	}
	return joinStream(ctx, c, room, false)
}

func dialRelay(ctx context.Context, address, room string, local *net.TCPAddr) (net.Conn, error) {
	raw, err := hex.DecodeString(room)
	if err != nil || len(raw) != 16 || hex.EncodeToString(raw) != room {
		return nil, errors.New("expected 32 lowercase hex digits")
	}
	host, _, err := net.SplitHostPort(address)
	if err != nil {
		return nil, err
	}
	dial := &net.Dialer{Timeout: 5 * time.Second}
	if local != nil {
		dial.LocalAddr = local
	}
	var c net.Conn
	if host == "127.0.0.1" {
		c, err = dial.DialContext(ctx, "tcp", address)
	} else {
		d := tls.Dialer{NetDialer: dial, Config: &tls.Config{ServerName: host, MinVersion: tls.VersionTLS12}}
		c, err = d.DialContext(ctx, "tcp", address)
	}
	if err != nil {
		return nil, err
	}
	return c, nil
}

func joinStream(ctx context.Context, c net.Conn, room string, rpc bool) (net.Conn, bool, error) {
	var err error
	stop := context.AfterFunc(ctx, func() { c.Close() })
	defer stop()
	c.SetDeadline(time.Now().Add(65 * time.Second))
	var role [1]byte
	if rpc {
		var result uint64
		result, err = call(c, room, 1, 4)
		if result == 4 {
			role[0] = '0'
		} else if result == 5 {
			role[0] = '1'
		}
	} else if _, err = io.WriteString(c, "MW01"+room); err == nil {
		_, err = io.ReadFull(c, role[:])
	}
	if err == nil && role[0] != '0' && role[0] != '1' {
		err = fmt.Errorf("room rejected or busy")
	}
	if err != nil {
		c.Close()
		return nil, false, err
	}
	c.SetDeadline(time.Time{})
	return c, role[0] == '1', nil
}
