//go:build windows && amd64

// Input is forwarded only while a visible control window owns focus.
package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"mwob.native/link"
	"os"
	"runtime"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

type winClass struct {
	Size, Style                   uint32
	Proc                          uintptr
	ClassExtra, WindowExtra       int32
	Instance, Icon, Cursor, Brush uintptr
	Menu, Name                    *uint16
	SmallIcon                     uintptr
}
type winMsg struct {
	Window  uintptr
	ID      uint32
	W, L    uintptr
	Time    uint32
	Pos     point
	Private uint32
}

func str(s string) *uint16 { p, _ := syscall.UTF16PtrFromString(s); return p }
func label(h uintptr, s string) {
	user.NewProc("SetWindowTextW").Call(h, uintptr(unsafe.Pointer(str(s))))
}
func value(h uintptr) string {
	var buf [512]uint16
	user.NewProc("GetWindowTextW").Call(h, uintptr(unsafe.Pointer(&buf[0])), 512)
	return strings.TrimSpace(syscall.UTF16ToString(buf[:]))
}

var root, instance, name, address, secret, room, state, toggle, control, latency uintptr
var updates chan update
var cancel context.CancelFunc
var live *stream
var remote rect
var controlling, receiving bool
var lastCursor, lastRx time.Time
var samples int
var sumRTT time.Duration
var probeStart time.Time
var pendingMove link.Message
var finished chan struct{}

func child(class, text string, id, x, y, w, h, style int) uintptr {
	v, _, _ := user.NewProc("CreateWindowExW").Call(0, uintptr(unsafe.Pointer(str(class))), uintptr(unsafe.Pointer(str(text))), uintptr(style|0x50000000), uintptr(x), uintptr(y), uintptr(w), uintptr(h), root, uintptr(id), instance, 0)
	font, _, _ := syscall.NewLazyDLL("gdi32.dll").NewProc("GetStockObject").Call(17)
	user.NewProc("SendMessageW").Call(v, 0x30, font, 1)
	return v
}
func generate() {
	var key [16]byte
	if _, e := rand.Read(key[:]); e == nil {
		text := hex.EncodeToString(key[:])
		label(secret, text)
		user.NewProc("MessageBoxW").Call(root, uintptr(unsafe.Pointer(str(text))), uintptr(unsafe.Pointer(str("双机密钥 · 请在对端输入相同内容"))), 0)
	}
}
func fields() {
	host, _ := os.Hostname()
	field := func(title, initial string, y, style int) uintptr {
		child("STATIC", title, 0, 18, y+4, 130, 24, 0)
		return child("EDIT", initial, 0, 152, y, 486, 25, 0x00800080|style)
	}
	name = field("本机名称", host, 16, 0)
	address = field("地址", ":45870", 48, 0)
	secret = field("双机密钥", "", 80, 32)
	room = field("中继房间码（可选）", "", 112, 32)
	child("STATIC", "监听填 :端口；直连填 IP:端口；中继填 域名:端口 和房间码。", 0, 18, 146, 620, 22, 0)
	toggle = child("BUTTON", "启动", 1, 18, 174, 96, 32, 0)
	control = child("BUTTON", "控制对端", 2, 126, 174, 105, 32, 0)
	child("BUTTON", "收回控制", 3, 244, 174, 104, 32, 0)
	child("BUTTON", "生成密钥", 4, 362, 174, 104, 32, 0)
	latency = child("STATIC", "RTT --", 0, 485, 183, 155, 24, 0)
	state = child("STATIC", "未启动 · 密钥和房间码不会保存", 0, 18, 219, 620, 28, 0)
	options()
	fileControls()
	user.NewProc("SetTimer").Call(root, 1, 10, 0)
}

func send(m link.Message) {
	if live == nil {
		return
	}
	select {
	case live.out <- m:
	default:
		live.conn.Close()
	}
}
func flushMove() {
	if pendingMove != nil {
		send(pendingMove)
		pendingMove = nil
	}
}
func reset(notify bool) {
	was := controlling
	controlling = false
	if was {
		user.NewProc("ReleaseCapture").Call()
	}
	endCross()
	cool = time.Now().Add(350 * time.Millisecond)
	armed = false
	samples = 0
	pendingMove = nil
	if notify && was {
		send(link.Message{"t": "leave", "why": "local"})
	}
	if notify && receiving {
		send(link.Message{"t": "reclaim"})
	}
	release()
	receiving = false
	controlling = false
	if live != nil {
		label(state, "已连接 · 本地控制")
	}
}
func run() {
	if cancel != nil {
		reset(true)
		for i := range 4 {
			user.NewProc("UnregisterHotKey").Call(root, uintptr(10+i))
		}
		cancel()
		cancel = nil
		if live != nil {
			live.conn.Close()
		}
		live = nil
		updates = nil
		peers = [4]*stream{}
		displays = [4]rect{}
		pendingText = ""
		filePeer = nil
		lockSettings(false)
		label(toggle, "启动")
		label(state, "已停止")
		label(latency, "RTT --")
		return
	}
	if finished != nil {
		select {
		case <-finished:
		default:
			label(state, "正在释放连接，请稍后再试")
			return
		}
	}
	cfg := config{name: value(name), address: value(address), key: value(secret), room: value(room)}
	if cfg.name == "" || cfg.key == "" || cfg.address == "" {
		label(state, "请输入机器名称、地址和共同密钥")
		return
	}
	configs, e := settings(cfg)
	if e != nil {
		label(state, e.Error())
		return
	}
	localScreens = screens()
	seq = sequence()
	for i := range configs {
		configs[i].layout = desktop().layout(cfg.name)
	}
	ctx, stop := context.WithCancel(context.Background())
	cancel = stop
	updates = make(chan update, 512)
	finished = make(chan struct{})
	go runAll(ctx, configs, updates, finished)
	for i := range 4 {
		user.NewProc("RegisterHotKey").Call(root, uintptr(10+i), 0x4003, uintptr(0x70+i))
	}
	lockSettings(true)
	label(toggle, "停止")
}
func handle(u update) {
	if u.status != "" {
		if peers[u.slot] != nil && peers[u.slot] == live {
			reset(false)
			live = nil
			pendingText = ""
		}
		peers[u.slot] = u.live
		if u.live != nil {
			displays[u.slot] = bounds(u.msg)
			if live == nil || (!controlling && !receiving && u.slot == side) {
				choose(u.slot)
			}
			select {
			case u.live.out <- link.Message{"t": "layout", "layout": desktop().layout(value(name))}:
			default:
				u.live.conn.Close()
			}
			if live == u.live {
				lastRx = time.Now()
			}
			seq = sequence()
		} else if live == nil {
			anyPeer()
		}
		if !controlling && !receiving {
			label(state, u.status)
			showStatus()
			if live == nil {
				label(latency, "RTT --")
			}
		}
		return
	}
	if u.live == nil || peers[u.slot] != u.live {
		return
	}
	m := u.msg
	kind := m.Text("t")
	if kind == "layout" {
		layout, _ := m["layout"].(map[string]any)
		u.live.fileCapable = layout["file_v1"] == true
		displays[u.slot] = bounds(m)
	}
	if kind == "clip" && sharing && m.Text("k") == "text" && validText(m.Text("d")) {
		pendingText = m.Text("d")
		return
	}
	if u.live != live {
		if kind != "enter" {
			return
		}
		if receiving || controlling {
			select {
			case u.live.out <- link.Message{"t": "reclaim"}:
			default:
				u.live.conn.Close()
			}
			return
		}
		choose(u.slot)
	}
	lastRx = time.Now()
	switch kind {
	case "layout":
		if controlling && remote != displays[u.slot] {
			reset(true)
		}
		remote = displays[u.slot]
	case "enter":
		if controlling {
			send(link.Message{"t": "leave", "why": "busy"})
			return
		}
		receiving = true
		label(state, "正在被控制 · 点击收回控制可终止")
		apply(m)
	case "leave", "reclaim":
		reset(false)
	case "pong":
		if samples > 0 && m.Int("n") == -samples {
			sumRTT += time.Since(probeStart)
			if samples == 40 {
				samples = 0
				label(latency, fmt.Sprintf("平均 %.2f ms", float64(sumRTT.Microseconds())/40000))
				return
			}
			samples++
			probeStart = time.Now()
			send(link.Message{"t": "ping", "n": -samples})
			return
		}
		ms := time.Now().UnixMilli() - int64(m.Int("n"))
		if samples == 0 && ms >= 0 && ms < 8000 && time.Since(probeStart) > 8*time.Second {
			label(latency, fmt.Sprintf("RTT %d ms", ms))
		}
	default:
		if receiving {
			apply(m)
		}
	}
}
func tick() {
	if cancel != nil && finished != nil {
		select {
		case <-finished:
			// A failed bind exits all transport workers without a manual Stop.
			for i := range 4 {
				user.NewProc("UnregisterHotKey").Call(root, uintptr(10+i))
			}
			cancel()
			cancel = nil
			lockSettings(false)
			label(toggle, "启动")
		default:
		}
	}
	for i := 0; i < 128; i++ {
		select {
		case u := <-updates:
			handle(u)
		default:
			i = 128
		}
	}
	flushMove()
	edgeTick()
	pollClipboard()
	fileTick()
	if samples > 0 && time.Since(probeStart) > 3*time.Second {
		samples = 0
		label(latency, "测量超时")
	}
	if (receiving || controlling) && time.Since(lastRx) > 4*time.Second {
		reset(true)
	}
	if receiving && time.Since(lastCursor) > 400*time.Millisecond {
		var p point
		user.NewProc("GetCursorPos").Call(uintptr(unsafe.Pointer(&p)))
		send(link.Message{"t": "cursor", "x": p.X, "y": p.Y})
		lastCursor = time.Now()
	}
}
func proc(h uintptr, id uint32, w, l uintptr) uintptr {
	if panel != 0 && h == panel {
		if id == 0x10 || id == 8 || id == 0x215 {
			if crossed && controlling {
				reset(true)
			}
			return 0
		}
		if id == 0x200 && crossed {
			relativeMove()
			return 0
		}
		if id == 0x20 && crossed {
			user.NewProc("SetCursor").Call(0)
			return 1
		}
	}
	switch id {
	case 0xff:
		localMouse(l)
	case 0x7e:
		localScreens = screens()
		if cancel != nil {
			reset(true)
			for _, p := range peers {
				if p != nil {
					select {
					case p.out <- link.Message{"t": "layout", "layout": desktop().layout("")}:
					default:
						p.conn.Close()
					}
				}
			}
		}
	case 0x111:
		switch w & 65535 {
		case 6, 7, 8, 9, 10:
			fileCommand(w & 65535)
		case 1:
			run()
		case 2:
			if live == nil || !remote.area().Valid() || receiving || controlling {
				label(state, "请先连接并确认对端已释放控制")
				return 0
			}
			user.NewProc("SetFocus").Call(root)
			controlling = true
			lastRx = time.Now()
			send(link.Message{"t": "enter", "x": remote.x + remote.w/2, "y": remote.y + remote.h/2})
			label(state, "正在控制对端 · Esc 退出")
		case 3:
			reset(true)
		case 5:
			if live != nil && samples == 0 {
				samples = 1
				sumRTT = 0
				probeStart = time.Now()
				send(link.Message{"t": "ping", "n": -1})
				label(latency, "测量中…")
			}
		case 4:
			if cancel == nil {
				generate()
			}
		}
		return 0
	case 0x312:
		reset(true)
		if w >= 10 && w < 14 && cancel != nil {
			cross(int(w-10), cursor())
		}
		return 0
	case 0x113, 0x8001:
		tick()
		return 0
	case 0x8:
		if controlling && !crossed {
			reset(true)
		}
	case 0x10:
		if cancel != nil {
			run()
		}
		user.NewProc("DestroyWindow").Call(h)
		return 0
	case 2:
		user.NewProc("PostQuitMessage").Call(0)
		return 0
	}
	if controlling && ((crossed && h == panel) || (!crossed && h == root)) {
		x, y := int(int16(l)), int(int16(l>>16))
		inside := crossed || (x >= 16 && x < 640 && y >= 352 && y < 492)
		switch id {
		case 0x200:
			if inside {
				pendingMove = link.Message{"t": "move", "x": remote.x + (x-16)*(remote.w-1)/623, "y": remote.y + (y-352)*(remote.h-1)/139}
				wake()
			}
			return 0
		case 0x201, 0x202, 0x204, 0x205, 0x207, 0x208:
			down := (id-0x201)%3 == 0
			if inside || !down {
				flushMove()
				b := []string{"left", "right", "middle"}[(id-0x201)/3]
				if down {
					user.NewProc("SetCapture").Call(h)
				} else if !crossed {
					user.NewProc("ReleaseCapture").Call()
				}
				send(link.Message{"t": "button", "b": b, "down": down})
			}
			return 0
		case 0x20a, 0x20e:
			flushMove()
			send(link.Message{"t": "wheel", "d": int16(w >> 16), "h": id == 0x20e})
			return 0
		case 0x100, 0x101, 0x104, 0x105:
			if w == 27 || (w == 0x73 && id == 0x104) {
				reset(true)
				return 0
			}
			flushMove()
			send(link.Message{"t": "key", "vk": w, "scan": (l >> 16) & 255, "down": id == 0x100 || id == 0x104, "ext": l&(1<<24) != 0})
			return 0
		}
	}
	r, _, _ := user.NewProc("DefWindowProcW").Call(h, uintptr(id), w, l)
	return r
}
func wake() { user.NewProc("PostMessageW").Call(root, 0x8001, 0, 0) }
func main() {
	runtime.LockOSThread()
	user.NewProc("SetProcessDPIAware").Call()
	instance, _, _ = syscall.NewLazyDLL("kernel32.dll").NewProc("GetModuleHandleW").Call(0)
	cls := winClass{Proc: syscall.NewCallback(proc), Instance: instance, Brush: 6, Name: str("MwobGo")}
	cls.Size = uint32(unsafe.Sizeof(cls))
	cls.Cursor, _, _ = user.NewProc("LoadCursorW").Call(0, 32512)
	user.NewProc("RegisterClassExW").Call(uintptr(unsafe.Pointer(&cls)))
	root, _, _ = user.NewProc("CreateWindowExW").Call(0, uintptr(unsafe.Pointer(cls.Name)), uintptr(unsafe.Pointer(str("MWOB · Native"))), 0x00ca0000, 0x80000000, 0x80000000, 680, 685, 0, 0, instance, 0)
	if root == 0 {
		panic("window creation failed")
	}
	fields()
	initPanel(cls.Name)
	if len(os.Args) == 2 && os.Args[1] == "--self-test" {
		if value(address) != ":45870" || secret == 0 || control == 0 || room == 0 || state == 0 || latency == 0 || panel == 0 || edgeBox == 0 || sideBox == 0 || speedBox == 0 || fileLabel == 0 || fileAction == 0 {
			os.Exit(2)
		}
		label(state, "自检通过")
		if value(state) != "自检通过" {
			os.Exit(3)
		}
		user.NewProc("DestroyWindow").Call(root)
		return
	}
	watchMouse()
	user.NewProc("RegisterHotKey").Call(root, 2, 0x4003, 0x7b)
	ok, _, _ := user.NewProc("RegisterHotKey").Call(root, 1, 0x4003, 0x77)
	if ok == 0 {
		label(state, "Ctrl+Alt+F8 已被占用，请用收回控制按钮")
	} else {
		label(state, "Ctrl+Alt+F12 或 F8 收回控制 · 只在控制窗口内发送输入")
	}
	user.NewProc("ShowWindow").Call(root, 5)
	var msg winMsg
	for {
		r, _, _ := user.NewProc("GetMessageW").Call(uintptr(unsafe.Pointer(&msg)), 0, 0, 0)
		if int32(r) <= 0 {
			break
		}
		user.NewProc("TranslateMessage").Call(uintptr(unsafe.Pointer(&msg)))
		user.NewProc("DispatchMessageW").Call(uintptr(unsafe.Pointer(&msg)))
	}
}
