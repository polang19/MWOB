//go:build !windows

package transfer

import "os"

func publish(src, dst string) error {
	if err := os.Link(src, dst); err != nil {
		return err
	}
	return os.Remove(src)
}
