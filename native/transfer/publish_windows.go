package transfer

import (
	"os"
	"syscall"
)

// MoveFileW fails rather than replacing a concurrent destination.
func publish(src, dst string) error {
	a, e := syscall.UTF16PtrFromString(src)
	if e != nil {
		return e
	}
	b, e := syscall.UTF16PtrFromString(dst)
	if e != nil {
		return e
	}
	if err := syscall.MoveFile(a, b); err != nil {
		return &os.LinkError{Op: "move", Old: src, New: dst, Err: err}
	}
	return nil
}
