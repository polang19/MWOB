package main

import "testing"

func TestStats(t *testing.T) {
	s := newStats(1)
	row := []byte(`{"v":1,"event":"closed","session":"a","duration_ms":20,"bytes":5,"reason":"eof"}`)
	s.record(row)
	s.record(row)
	s.record([]byte("{}"))
	s.record([]byte(`{"v":1,"event":"opened","session":"b","duration_ms":0,"bytes":0,"reason":"opened"}`))
	s.record(row)
	r := s.report()
	if r["avg_duration_ms"] != 20.0 || s.counts["duplicates"] != 1 || s.counts["invalid"] != 1 || s.counts["bytes"] != 10 {
		t.Fatal(r)
	}
}
