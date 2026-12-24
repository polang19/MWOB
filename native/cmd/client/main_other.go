//go:build !windows || !amd64

package main

import (
	"fmt"
	"os"
)

func main() {
	fmt.Fprintln(os.Stderr, "MWOB desktop requires Windows amd64. Build with GOOS=windows GOARCH=amd64 go build ./cmd/client")
	os.Exit(2)
}
