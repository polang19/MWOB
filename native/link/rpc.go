package link

import (
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"time"
)

// MR04 uses three empty oneof messages. Only the two scalar Response
// fields are supported by this bounded codec (see relay/mwob_rpc.proto).
func call(c net.Conn, room string, id uint64, method byte) (uint64, error) {
	bad := errors.New("invalid MR04 response")
	payload := binary.AppendUvarint([]byte{8}, id)
	payload = append(payload, 18, 32)
	payload = append(payload, room...)
	payload = append(payload, method<<3|2, 0)
	frame := binary.BigEndian.AppendUint16([]byte("MR04"), uint16(len(payload)))
	if _, err := c.Write(append(frame, payload...)); err != nil {
		return 0, err
	}
	var hdr [6]byte
	if _, err := io.ReadFull(c, hdr[:]); err != nil {
		return 0, err
	}
	n := binary.BigEndian.Uint16(hdr[4:])
	if string(hdr[:4]) != "MR04" || n == 0 || n > 512 {
		return 0, bad
	}
	buf := make([]byte, n)
	if _, err := io.ReadFull(c, buf); err != nil {
		return 0, err
	}
	var got, result uint64
	for len(buf) > 0 {
		tag := buf[0]
		v, k := binary.Uvarint(buf[1:])
		if k <= 0 {
			return 0, bad
		}
		buf = buf[1+k:]
		switch tag {
		case 8:
			got = v
		case 16:
			result = v
		default:
			return 0, bad
		}
	}
	if got != id || result == 0 {
		return 0, bad
	}
	if result >= 7 {
		return 0, fmt.Errorf("relay rejected request (%d)", result)
	}
	return result, nil
}
func JoinRPC(ctx context.Context, address, room string) (net.Conn, bool, error) {
	c, e := dialRelay(ctx, address, room, nil)
	if e != nil {
		return nil, false, e
	}
	return joinStream(ctx, c, room, true)
}

func Probe(ctx context.Context, address, room string) (string, time.Duration, error) {
	c, e := dialRelay(ctx, address, room, nil)
	if e != nil {
		return "", 0, e
	}
	defer c.Close()
	defer context.AfterFunc(ctx, func() { c.Close() })()
	c.SetDeadline(time.Now().Add(5 * time.Second))
	s, e := call(c, room, 1, 3)
	if e != nil {
		return "", 0, e
	}
	if s < 1 || s > 3 {
		return "", 0, errors.New("unexpected status")
	}
	start := time.Now()
	pong, e := call(c, room, 2, 5)
	if e != nil {
		return "", 0, e
	}
	if pong != 6 {
		return "", 0, errors.New("unexpected ping response")
	}
	return []string{"", "idle", "waiting", "paired"}[s], time.Since(start), nil
}
