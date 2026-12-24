// Aggregate mwob.session.v1 JSON lines from stdin with bounded deduplication.
package main

import (
	"bufio"
	"encoding/json"
	"flag"
	"fmt"
	"math"
	"os"
)

type row struct {
	V                      int
	Session, Event, Reason string
	Bytes                  *uint64
	Duration               *uint64 `json:"duration_ms"`
}
type stats struct {
	counts map[string]uint64
	seen   map[[2]string]bool
	ring   [][2]string
	next   int
}

func newStats(n int) *stats {
	return &stats{counts: map[string]uint64{}, seen: map[[2]string]bool{}, ring: make([][2]string, n)}
}
func (s *stats) record(b []byte) {
	var r row
	if json.Unmarshal(b, &r) != nil || r.V != 1 || len(r.Session) == 0 || len(r.Session) > 128 || r.Bytes == nil || r.Duration == nil || (r.Event != "opened" && r.Event != "closed") {
		s.counts["invalid"]++
		return
	}
	switch r.Reason {
	case "opened", "eof", "idle", "io_error", "shutdown":
	default:
		s.counts["invalid"]++
		return
	}
	key := [2]string{r.Session, r.Event}
	if s.seen[key] {
		s.counts["duplicates"]++
		return
	}
	delete(s.seen, s.ring[s.next])
	s.ring[s.next] = key
	s.next = (s.next + 1) % len(s.ring)
	s.seen[key] = true
	s.counts[r.Event]++
	if r.Event == "closed" {
		s.counts["bytes"] += *r.Bytes
		s.counts["duration_ms"] += *r.Duration
		s.counts["closed_"+r.Reason]++
	}
}
func (s *stats) report() map[string]any {
	out := map[string]any{}
	for k, v := range s.counts {
		out[k] = v
	}
	if n := s.counts["closed"]; n > 0 {
		out["avg_duration_ms"] = math.Round(100*float64(s.counts["duration_ms"])/float64(n)) / 100
	}
	return out
}
func main() {
	every := flag.Int("every", 100, "print every N rows, 0 for final report only")
	flag.Parse()
	s := newStats(65536)
	in := bufio.NewScanner(os.Stdin)
	out := json.NewEncoder(os.Stdout)
	i := 0
	for in.Scan() {
		s.record(in.Bytes())
		i++
		if *every > 0 && i%*every == 0 {
			out.Encode(s.report())
		}
	}
	if err := in.Err(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if i == 0 || *every <= 0 || i%*every != 0 {
		out.Encode(s.report())
	}
}
