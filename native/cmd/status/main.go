package main

import (
	"context"
	"fmt"
	"mwob.native/link"
	"os"
)

func main() {
	if len(os.Args) != 2 {
		fmt.Fprintln(os.Stderr, "Usage: set MWOB_ROOM and run mwob-status host:port")
		os.Exit(2)
	}
	s, d, e := link.Probe(context.Background(), os.Args[1], os.Getenv("MWOB_ROOM"))
	if e != nil {
		fmt.Fprintln(os.Stderr, e)
		os.Exit(1)
	}
	fmt.Println(s, "relay RTT", d)
}
