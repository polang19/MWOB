// Local-only benchmark. Starts its own relay and creates synthetic rooms.
package main

import (
	"bufio"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"mwob.native/link"
)

type pair struct{ a, b net.Conn }

var relayPID int

func relayRSS() int {
	row, err := os.ReadFile(fmt.Sprintf("/proc/%d/statm", relayPID))
	if err != nil {
		return -1
	}
	var virtual, resident int
	if _, err = fmt.Sscan(string(row), &virtual, &resident); err != nil {
		return -1
	}
	return resident * os.Getpagesize() / 1024
}

func launch(path, file string) (string, func(), error) {
	cmd := exec.Command(path, "0", "4")
	for _, v := range os.Environ() {
		if !strings.HasPrefix(v, "MWOB_") {
			cmd.Env = append(cmd.Env, v)
		}
	}
	cmd.Env = append(cmd.Env, "MWOB_ROOMS_FILE="+file)
	cmd.Stderr = os.Stderr
	out, err := cmd.StdoutPipe()
	if err != nil {
		return "", nil, err
	}
	if err = cmd.Start(); err != nil {
		return "", nil, err
	}
	relayPID = cmd.Process.Pid
	stop := func() {
		cmd.Process.Signal(os.Interrupt)
		timer := time.AfterFunc(3*time.Second, func() { cmd.Process.Kill() })
		defer timer.Stop()
		cmd.Wait()
	}
	scanner := bufio.NewScanner(out)
	if !scanner.Scan() || !strings.HasPrefix(scanner.Text(), "listening 127.0.0.1:") {
		stop()
		return "", nil, errors.New("relay startup failed")
	}
	return strings.TrimPrefix(scanner.Text(), "listening "), stop, nil
}

func connect(addr, other, room string, index int) (pair, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	type end struct {
		c    net.Conn
		role bool
		err  error
	}
	ch := make(chan end, 2)
	for i := 0; i < 2; i++ {
		go func() {
			// Distribute ephemeral ports across loopback only. No system tuning.
			local := &net.TCPAddr{IP: net.IPv4(127, 0, 0, byte(2+(index*2+i)%16))}
			target := addr
			if i == 1 {
				target = other
			}
			c, r, e := link.JoinFrom(ctx, target, room, local)
			if e != nil {
				cancel()
			}
			ch <- end{c, r, e}
		}()
	}
	x, y := <-ch, <-ch
	if x.err != nil || y.err != nil || x.role == y.role {
		if x.c != nil {
			x.c.Close()
		}
		if y.c != nil {
			y.c.Close()
		}
		return pair{}, fmt.Errorf("pair failed: %v / %v", x.err, y.err)
	}
	return pair{x.c, y.c}, nil
}

func trip(p pair, i, j int) error {
	var msg, buf [32]byte
	binary.BigEndian.PutUint64(msg[:], uint64(i))
	binary.BigEndian.PutUint64(msg[8:], uint64(j))
	for _, pass := range [2]pair{p, {p.b, p.a}} {
		if _, e := pass.a.Write(msg[:]); e != nil {
			return e
		}
		if _, e := io.ReadFull(pass.b, buf[:]); e != nil {
			return e
		}
		if buf != msg {
			return errors.New("payload mismatch")
		}
	}
	return nil
}

func run() error {
	cluster := flag.String("cluster", "", "directory with local gateway, relay and Kafka fixture")
	bin := flag.String("relay", "./mwob-relay", "local C++ relay executable")
	n := flag.Int("rooms", 512, "concurrent room count")
	count := flag.Int("rounds", 64, "round trips per room")
	active := flag.Int("active", 0, "rooms sending traffic (0 = all)")
	flag.Parse()
	if *active == 0 {
		*active = *n
	}
	if *n < 1 || *n > 50000 || *active < 1 || *active > *n || *count < 1 || *count > 5000000 / *active {
		return errors.New("invalid workload")
	}
	file, err := os.CreateTemp("", "mwob-rooms-")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	rooms := make([]string, *n)
	for i := range rooms {
		rooms[i] = fmt.Sprintf("%032x", i+1)
		if _, err = fmt.Fprintln(file, rooms[i]); err != nil {
			file.Close()
			return err
		}
	}
	if err = file.Close(); err != nil {
		return err
	}
	var addr, other string
	if *cluster != "" {
		l := &lab{}
		defer l.stop()
		if err = l.start(*cluster, file.Name()); err != nil {
			return err
		}
		addr, other = l.gates[0], l.gates[1]
	} else {
		a, stop, e := launch(*bin, file.Name())
		if e != nil {
			return e
		}
		defer stop()
		addr, other = a, a
	}
	pairs := make([]pair, *n)
	defer func() {
		for _, p := range pairs {
			if p.a != nil {
				p.a.Close()
				p.b.Close()
			}
		}
	}()
	var wg sync.WaitGroup
	sem := make(chan struct{}, 32)
	var bad atomic.Int64
	start := time.Now()
	for i := range rooms {
		sem <- struct{}{}
		wg.Add(1)
		go func() {
			defer wg.Done()
			defer func() { <-sem }()
			p, e := connect(addr, other, rooms[i], i)
			if e != nil {
				if bad.Add(1) == 1 {
					fmt.Fprintln(os.Stderr, e)
				}
				return
			}
			pairs[i] = p
		}()
	}
	wg.Wait()
	if bad.Load() > 0 {
		return fmt.Errorf("%d failed joins", bad.Load())
	}
	setup := time.Since(start)
	rssReady := relayRSS()
	samples := make([]int64, (*active)*(*count))
	gate := make(chan struct{})
	for i, p := range pairs[:*active] {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-gate
			deadline := time.Now().Add(30 * time.Second)
			p.a.SetDeadline(deadline)
			p.b.SetDeadline(deadline)
			for j := 0; j < *count; j++ {
				t := time.Now()
				if e := trip(p, i, j); e != nil {
					if bad.Add(1) == 1 {
						fmt.Fprintln(os.Stderr, e)
					}
					return
				}
				samples[i**count+j] = time.Since(t).Nanoseconds()
			}
		}()
	}
	start = time.Now()
	close(gate)
	wg.Wait()
	elapsed := time.Since(start)
	if bad.Load() > 0 {
		return fmt.Errorf("%d streams failed", bad.Load())
	}
	rssDone := relayRSS()
	// Check each previously idle path after measurement so expired sessions
	// cannot inflate the reported concurrency.
	if *active < *n {
		for i := *active; i < *n; i++ {
			sem <- struct{}{}
			wg.Add(1)
			go func() {
				defer wg.Done()
				defer func() { <-sem }()
				p := pairs[i]
				deadline := time.Now().Add(3 * time.Second)
				p.a.SetDeadline(deadline)
				p.b.SetDeadline(deadline)
				if trip(p, i, 0) != nil {
					bad.Add(1)
				}
			}()
		}
		wg.Wait()
		if bad.Load() != 0 {
			return fmt.Errorf("%d idle rooms failed validation", bad.Load())
		}
	}
	sort.Slice(samples, func(i, j int) bool { return samples[i] < samples[j] })
	pct := func(p int) float64 { return float64(samples[(len(samples)*p+99)/100-1]) / 1e6 }
	return json.NewEncoder(os.Stdout).Encode(map[string]any{"cluster": *cluster != "", "active": *active, "relay_ready_kib": rssReady, "relay_end_kib": rssDone, "rooms": *n, "clients": 2 * *n, "setup_ms": setup.Milliseconds(), "seconds": elapsed.Seconds(), "trips": len(samples), "trips_s": int(float64(len(samples)) / elapsed.Seconds()), "rtt_ms": []float64{pct(50), pct(95), pct(99)}, "errors": 0})
}
func main() {
	if e := run(); e != nil {
		fmt.Fprintln(os.Stderr, e)
		os.Exit(1)
	}
}
