//go:build windows && amd64

package main

import (
	"mwob.native/link"
	"strings"
	"syscall"
	"time"
	"unicode/utf16"
	"unsafe"
)

var kernel = syscall.NewLazyDLL("kernel32.dll")
var seq uintptr
var lastPoll time.Time
var pendingText string

const maxText = 1_000_000

func sequence() uintptr { v, _, _ := user.NewProc("GetClipboardSequenceNumber").Call(); return v }
func clipboard(text string) (string, bool) {
	ok, _, _ := user.NewProc("OpenClipboard").Call(root)
	if ok == 0 {
		return "", false
	}
	defer user.NewProc("CloseClipboard").Call()
	if text == "" {
		if v, _, _ := user.NewProc("IsClipboardFormatAvailable").Call(15); v != 0 {
			return "", true
		}
		h, _, _ := user.NewProc("GetClipboardData").Call(13)
		if h == 0 {
			return "", true
		}
		size, _, _ := kernel.NewProc("GlobalSize").Call(h)
		if size < 2 || size > 4*maxText+64 {
			return "", true
		}
		p, _, _ := kernel.NewProc("GlobalLock").Call(h)
		if p == 0 {
			return "", false
		}
		defer kernel.NewProc("GlobalUnlock").Call(h)
		return syscall.UTF16ToString(unsafe.Slice((*uint16)(unsafe.Pointer(p)), int(size/2))), true
	}
	u := append(utf16.Encode([]rune(text)), 0)
	h, _, _ := kernel.NewProc("GlobalAlloc").Call(2, uintptr(len(u)*2))
	if h == 0 {
		return "", false
	}
	p, _, _ := kernel.NewProc("GlobalLock").Call(h)
	if p != 0 {
		copy(unsafe.Slice((*uint16)(unsafe.Pointer(p)), len(u)), u)
		kernel.NewProc("GlobalUnlock").Call(h)
		if v, _, _ := user.NewProc("EmptyClipboard").Call(); v != 0 {
			if v, _, _ := user.NewProc("SetClipboardData").Call(13, h); v != 0 {
				return "", true
			}
		}
	}
	kernel.NewProc("GlobalFree").Call(h)
	return "", false
}
func validText(s string) bool {
	return len(s) > 0 && len(s) <= maxText && !strings.ContainsRune(s, 0)
}
func pollClipboard() {
	if !sharing || cancel == nil || time.Since(lastPoll) < 200*time.Millisecond {
		return
	}
	lastPoll = time.Now()
	if pendingText != "" && sequence() != seq {
		pendingText = ""
	}
	if pendingText != "" {
		if _, ok := clipboard(pendingText); ok {
			seq = sequence()
			pendingText = ""
		}
		return
	}
	cur := sequence()
	if cur == seq {
		return
	}
	s, ok := clipboard("")
	if !ok {
		return
	}
	seq = cur
	if !validText(s) {
		return
	}
	for _, peer := range peers {
		if peer == nil {
			continue
		}
		select {
		case <-peer.clip:
		default:
		}
		select {
		case peer.clip <- link.Message{"t": "clip", "k": "text", "d": s}:
		default:
		}
	}
}
