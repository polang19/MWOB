//go:build windows && amd64

package main

import (
	"mwob.native/desk"
	"mwob.native/link"
	"syscall"
	"unsafe"
)

var user = syscall.NewLazyDLL("user32.dll")
var sendInput = user.NewProc("SendInput")

type point struct{ X, Y int32 }
type rect struct{ x, y, w, h int }

func metric(i int) int {
	r, _, _ := user.NewProc("GetSystemMetrics").Call(uintptr(i))
	return int(int32(r))
}
func desktop() rect { return rect{metric(76), metric(77), metric(78), metric(79)} }
func (r rect) layout(name string) link.Message {
	var monitors []any
	for i, m := range screens() {
		monitors = append(monitors, link.Message{"x": m.X, "y": m.Y, "w": m.W, "h": m.H, "primary": i == 0})
	}
	return link.Message{"id": name, "name": name, "monitors": monitors, "file_v1": true}
}
func bounds(m link.Message) rect {
	layout, _ := m["layout"].(map[string]any)
	monitors, _ := layout["monitors"].([]any)
	var r rect
	for _, v := range monitors {
		raw, _ := v.(map[string]any)
		p := link.Message(raw)
		x, y, w, h := p.Int("x"), p.Int("y"), p.Int("w"), p.Int("h")
		if w <= 0 || h <= 0 || w > 100000 || h > 100000 || x < -100000 || y < -100000 || x > 100000 || y > 100000 {
			continue
		}
		if r.w == 0 {
			r = rect{x, y, w, h}
			continue
		}
		right, bottom := max(x+w, r.x+r.w), max(y+h, r.y+r.h)
		r.x = min(r.x, x)
		r.y = min(r.y, y)
		r.w = right - r.x
		r.h = bottom - r.y
	}
	return r
}

type input struct {
	kind, pad uint32
	data      [32]byte
}
type mouse struct {
	dx, dy       int32
	value, flags uint32
}
type key struct {
	vk, scan uint16
	flags    uint32
}

func injectMouse(flags, value uint32) {
	i := input{}
	*(*mouse)(unsafe.Pointer(&i.data)) = mouse{0, 0, value, flags}
	sendInput.Call(1, uintptr(unsafe.Pointer(&i)), unsafe.Sizeof(i))
}
func injectKey(k key, down bool) {
	if !down {
		k.flags |= 2
	}
	i := input{kind: 1}
	*(*key)(unsafe.Pointer(&i.data)) = k
	sendInput.Call(1, uintptr(unsafe.Pointer(&i)), unsafe.Sizeof(i))
}

var buttons = map[string]uint32{"left": 2, "right": 8, "middle": 32}
var heldKeys = map[uint16]key{}
var heldButtons = map[string]bool{}

func release() {
	for _, k := range heldKeys {
		injectKey(k, false)
	}
	for b := range heldButtons {
		injectMouse(buttons[b]<<1, 0)
	}
	clear(heldButtons)
	clear(heldKeys)
}
func apply(m link.Message) {
	switch m.Text("t") {
	case "enter", "move":
		r := desktop()
		x, y := max(r.x, min(r.x+r.w-1, m.Int("x"))), max(r.y, min(r.y+r.h-1, m.Int("y")))
		pos := desk.Nearest(desk.Point{X: x, Y: y}, localScreens)
		setCursor(pos)
	case "button":
		b := m.Text("b")
		flags := buttons[b]
		if flags == 0 {
			return
		}
		if m["down"] == true {
			heldButtons[b] = true
		} else {
			delete(heldButtons, b)
			flags <<= 1
		}
		injectMouse(flags, 0)
	case "wheel":
		flags := uint32(0x800)
		if m["h"] == true {
			flags = 0x1000
		}
		injectMouse(flags, uint32(m.Int("d")))
	case "key":
		if m.Int("vk") < 1 || m.Int("vk") > 254 {
			return
		}
		k := key{uint16(m.Int("vk")), uint16(m.Int("scan")), 0}
		if m["ext"] == true {
			k.flags = 1
		}
		down := m["down"] == true
		if down {
			heldKeys[k.vk] = k
		} else {
			delete(heldKeys, k.vk)
		}
		injectKey(k, down)
	}
}
