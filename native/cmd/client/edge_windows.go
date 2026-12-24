//go:build windows && amd64

package main

import (
	"fmt"
	"math"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unsafe"

	"mwob.native/desk"
	"mwob.native/link"
)

var edgeBox, clipBox, discoverBox, scaleBox, rpcBox, speedBox, sideBox, panel, probe uintptr
var automatic, sharing, scaled, crossed bool
var speed float64
var peers [4]*stream
var displays [4]rect
var localScreens []desk.Rect
var motion desk.Motion
var origin, anchor, previous desk.Point
var armed bool
var cool time.Time
var side int
var dir = []string{"右", "左", "下", "上"}
var moveCursor = user.NewProc("SetCursorPos")
var getCursor = user.NewProc("GetCursorPos")

func cursor() desk.Point {
	var pt point
	getCursor.Call(uintptr(unsafe.Pointer(&pt)))
	return desk.Point{X: int(pt.X), Y: int(pt.Y)}
}
func setCursor(p desk.Point)   { moveCursor.Call(uintptr(p.X), uintptr(p.Y)) }
func (r rect) area() desk.Rect { return desk.Rect{X: r.x, Y: r.y, W: r.w, H: r.h} }

var collected []desk.Rect
var collectMonitor = syscall.NewCallback(func(h, dc, p, arg uintptr) uintptr {
	r := (*[4]int32)(unsafe.Pointer(p))
	collected = append(collected, desk.Rect{X: int(r[0]), Y: int(r[1]), W: int(r[2] - r[0]), H: int(r[3] - r[1])})
	return 1
})

func screens() []desk.Rect {
	collected = nil
	user.NewProc("EnumDisplayMonitors").Call(0, 0, collectMonitor, 0)
	if len(collected) == 0 {
		return []desk.Rect{desktop().area()}
	}
	return collected
}

func checked(h uintptr) bool {
	v, _, _ := user.NewProc("SendMessageW").Call(h, 0xf0, 0, 0)
	return v == 1
}
func lockSettings(locked bool) {
	var enabled uintptr
	if !locked {
		enabled = 1
	}
	for _, h := range []uintptr{name, address, secret, room, edgeBox, clipBox, discoverBox, scaleBox, rpcBox, speedBox, sideBox} {
		user.NewProc("EnableWindow").Call(h, enabled)
	}
}
func options() {
	check := func(title string, x, y, w int) uintptr { return child("BUTTON", title, 0, x, y, w, 25, 3) }
	edgeBox = check("边缘穿屏", 18, 253, 110)
	clipBox = check("共享文本剪贴板", 134, 253, 152)
	discoverBox = check("局域网发现", 292, 253, 120)
	scaleBox = check("分辨率补偿", 419, 253, 120)
	rpcBox = check("RPC", 550, 253, 90)
	child("STATIC", "首个对端方向", 0, 18, 290, 115, 22, 0)
	sideBox = child("COMBOBOX", "", 0, 135, 285, 90, 150, 3)
	for _, s := range dir {
		user.NewProc("SendMessageW").Call(sideBox, 0x143, 0, uintptr(unsafe.Pointer(str(s))))
	}
	user.NewProc("SendMessageW").Call(sideBox, 0x14e, 0, 0)
	child("STATIC", "倍率", 0, 242, 290, 50, 22, 0)
	speedBox = child("EDIT", "1.0", 0, 295, 286, 69, 24, 0x00800080)
	probe = child("BUTTON", "测延迟", 5, 390, 283, 102, 31, 0)
	child("STATIC", "停止后修改设置", 0, 505, 290, 140, 22, 0)
	child("STATIC", "控制区  |  Esc 或 Ctrl+Alt+F12 收回 · Ctrl+Alt+F1～F4 切换", 0, 18, 326, 625, 22, 0)
	child("STATIC", "", 0, 16, 352, 624, 140, 0x10)
}
func settings(cfg config) ([]config, error) {
	v, e := strconv.ParseFloat(value(speedBox), 64)
	if e != nil || math.IsNaN(v) || v < 0.1 || v > 5 {
		return nil, fmt.Errorf("倍率应为 0.1 到 5")
	}
	speed = v
	automatic = checked(edgeBox)
	sharing = checked(clipBox)
	scaled = checked(scaleBox)
	cfg.rpc = checked(rpcBox)
	cfg.discover = checked(discoverBox)
	cfg.wake = wake
	sideIndex, _, _ := user.NewProc("SendMessageW").Call(sideBox, 0x147, 0, 0)
	side = int(sideIndex) & 3
	return parseAddresses(cfg, side)
}

func choose(i int) bool {
	if peers[i] == nil {
		return false
	}
	live = peers[i]
	remote = displays[i]
	return true
}
func anyPeer() {
	live = nil
	for i := range 4 {
		if choose((side + i) % 4) {
			return
		}
	}
}
func showStatus() {
	var names []string
	for i, p := range peers {
		if p != nil {
			names = append(names, dir[i]+" "+p.name)
		}
	}
	if len(names) > 0 {
		label(state, "在线 · "+strings.Join(names, "  |  "))
	}
}
func cross(i int, p desk.Point) {
	if controlling || receiving || panel == 0 || !choose(i) || !remote.area().Valid() {
		return
	}
	from := desktop().area()
	origin = p
	motion = desk.Motion{From: from, To: remote.area(), Side: desk.Side(i), Speed: speed, Scale: scaled}
	motion.Position = desk.Enter(from, motion.To, p, motion.Side)
	a := localScreens[0]
	for _, r := range localScreens {
		if r.Clamp(p) == p {
			a = r
			break
		}
	}
	anchor = desk.Point{X: a.X + a.W/2, Y: a.Y + a.H/2}
	user.NewProc("SetWindowPos").Call(panel, ^uintptr(0), uintptr(anchor.X-175), uintptr(anchor.Y-52), 350, 104, 0x40)
	user.NewProc("SetForegroundWindow").Call(panel)
	user.NewProc("SetFocus").Call(panel)
	fg, _, _ := user.NewProc("GetForegroundWindow").Call()
	if fg != panel {
		user.NewProc("ShowWindow").Call(panel, 0)
		label(state, "系统未允许切换焦点，请先激活 MWOB 窗口")
		cool = time.Now().Add(time.Second)
		return
	}
	crossed = true
	controlling = true
	lastRx = time.Now()
	user.NewProc("SetCapture").Call(panel)
	setCursor(anchor)
	label(state, "正在控制 "+live.name+" · Esc 收回")
	send(link.Message{"t": "enter", "x": motion.Position.X, "y": motion.Position.Y})
}
func endCross() {
	if !crossed {
		return
	}
	crossed = false
	cool = time.Now().Add(350 * time.Millisecond)
	armed = false
	user.NewProc("ShowWindow").Call(panel, 0)
	setCursor(desk.Nearest(origin, localScreens))
}
func edgeTick() {
	if cancel == nil || live == nil || controlling || receiving || !automatic || time.Now().Before(cool) {
		return
	}
	p := cursor()
	if p == previous {
		return
	}
	previous = p
	r := desktop().area()
	for i, peer := range peers {
		if peer == nil || !r.At(p, desk.Side(i)) {
			continue
		}
		if armed {
			for _, key := range []uintptr{1, 2, 4, 16, 17, 18, 91, 92} {
				if v, _, _ := user.NewProc("GetAsyncKeyState").Call(key); v&0x8000 != 0 {
					return
				}
			}
			armed = false
			cross(i, p)
		}
		return
	}
	armed = true
}
func relativeMove() {
	p := cursor()
	if p == anchor {
		return
	}
	q, back := motion.Step(p.X-anchor.X, p.Y-anchor.Y)
	if back {
		origin = q
		reset(true)
		return
	}
	setCursor(anchor)
	pendingMove = link.Message{"t": "move", "x": q.X, "y": q.Y}
	wake()
}

func initPanel(cls *uint16) {
	panel, _, _ = user.NewProc("CreateWindowExW").Call(0x88, uintptr(unsafe.Pointer(cls)), 0, 0x80800000, 0, 0, 350, 104, 0, 0, instance, 0)
	if panel == 0 {
		return
	}
	user.NewProc("CreateWindowExW").Call(0, uintptr(unsafe.Pointer(str("STATIC"))), uintptr(unsafe.Pointer(str("MWOB   正在控制对端 · Esc 收回"))), 0x50000001, 0, 10, 344, 25, panel, 0, instance, 0)
}

// Physical mouse activity can always reclaim a receiving desktop.
// RAWINPUTHEADER.hDevice is null for synthetic SendInput packets.
func watchMouse() {
	type device struct {
		page, usage uint16
		flags       uint32
		target      uintptr
	}
	d := device{1, 2, 0x100, root}
	user.NewProc("RegisterRawInputDevices").Call(uintptr(unsafe.Pointer(&d)), 1, unsafe.Sizeof(d))
}
func localMouse(l uintptr) {
	if !receiving {
		return
	}
	var hdr struct {
		kind, size    uint32
		device, param uintptr
	}
	n := uint32(unsafe.Sizeof(hdr))
	r, _, _ := user.NewProc("GetRawInputData").Call(l, 0x10000005, uintptr(unsafe.Pointer(&hdr)), uintptr(unsafe.Pointer(&n)), unsafe.Sizeof(hdr))
	if r == unsafe.Sizeof(hdr) && hdr.device != 0 && hdr.kind == 0 {
		reset(true)
	}
}
