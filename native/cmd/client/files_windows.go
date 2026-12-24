//go:build windows && amd64

package main

import (
	"encoding/binary"
	"fmt"
	"mwob.native/transfer"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

var shell = syscall.NewLazyDLL("shell32.dll")
var fileLabel, fileAction uintptr
var filePeer *stream
var filePoll time.Time
var completedID, acceptedID string
var acceptedSeq uintptr
var lastFiles []string

func fileControls() {
	child("BUTTON", "发送剪贴板文件", 6, 16, 509, 145, 31, 0)
	fileAction = child("BUTTON", "确认接收", 7, 170, 509, 108, 31, 0)
	child("BUTTON", "取消传输", 8, 287, 509, 105, 31, 0)
	child("BUTTON", "复制已收文件", 9, 401, 509, 126, 31, 0)
	child("BUTTON", "接收目录", 10, 536, 509, 104, 31, 0)
	fileLabel = child("STATIC", "在资源管理器复制文件，再点击「发送剪贴板文件」。", 0, 17, 549, 624, 61, 0x80)
}

func downloads() (string, error) {
	home, e := os.UserHomeDir()
	if e != nil {
		return "", e
	}
	return filepath.Join(home, "Downloads", "MWOB"), nil
}

// Read only Explorer's list of local file paths. File contents are never
// fetched while the clipboard is open.
func copiedPaths() ([]string, error) {
	ok, _, _ := user.NewProc("OpenClipboard").Call(root)
	if ok == 0 {
		return nil, fmt.Errorf("剪贴板忙，请重试")
	}
	defer user.NewProc("CloseClipboard").Call()
	h, _, _ := user.NewProc("GetClipboardData").Call(15)
	if h == 0 {
		return nil, fmt.Errorf("请在资源管理器中选中文件并按 Ctrl+C")
	}
	return dropPaths(h)
}
func dropPaths(h uintptr) ([]string, error) {
	query := shell.NewProc("DragQueryFileW")
	n, _, _ := query.Call(h, 0xffffffff, 0, 0)
	if n == 0 || n > transfer.MaxFiles {
		return nil, fmt.Errorf("请选择 1 到 %d 个普通文件", transfer.MaxFiles)
	}
	var paths []string
	for i := uintptr(0); i < n; i++ {
		k, _, _ := query.Call(h, i, 0, 0)
		if k == 0 || k > 32767 {
			return nil, fmt.Errorf("文件路径无效")
		}
		buf := make([]uint16, k+1)
		got, _, _ := query.Call(h, i, uintptr(unsafe.Pointer(&buf[0])), k+1)
		if got != k {
			return nil, fmt.Errorf("无法读取文件名")
		}
		path := syscall.UTF16ToString(buf)
		if !filepath.IsAbs(path) || strings.HasPrefix(path, "\\\\") {
			return nil, fmt.Errorf("请选择本地磁盘的文件")
		}
		paths = append(paths, path)
	}
	return paths, nil
}

// DROPFILES contains a 20-byte header and a double-NUL terminated UTF-16 list.
func dropHandle(paths []string) uintptr {
	if len(paths) == 0 {
		return 0
	}
	data := make([]byte, 20)
	binary.LittleEndian.PutUint32(data, 20)
	binary.LittleEndian.PutUint32(data[16:], 1)
	for _, path := range paths {
		s, e := syscall.UTF16FromString(path)
		if e != nil {
			return 0
		}
		for _, v := range s {
			data = binary.LittleEndian.AppendUint16(data, v)
		}
	}
	data = append(data, 0, 0)
	h, _, _ := kernel.NewProc("GlobalAlloc").Call(2, uintptr(len(data)))
	if h == 0 {
		return 0
	}
	ptr, _, _ := kernel.NewProc("GlobalLock").Call(h)
	if ptr != 0 {
		copy(unsafe.Slice((*byte)(unsafe.Pointer(ptr)), len(data)), data)
		kernel.NewProc("GlobalUnlock").Call(h)
		return h
	}
	kernel.NewProc("GlobalFree").Call(h)
	return 0
}
func copyPaths(paths []string, expected uintptr) bool {
	ok, _, _ := user.NewProc("OpenClipboard").Call(root)
	if ok == 0 {
		return false
	}
	defer user.NewProc("CloseClipboard").Call()
	if expected != 0 && expected != sequence() {
		return false
	}
	h := dropHandle(paths)
	if h == 0 {
		return false
	}
	if ok, _, _ := user.NewProc("EmptyClipboard").Call(); ok != 0 {
		if ok, _, _ := user.NewProc("SetClipboardData").Call(15, h); ok != 0 {
			return true
		}
	}
	kernel.NewProc("GlobalFree").Call(h)
	return false
}
func fileSize(n int64) string {
	if n < 1024 {
		return fmt.Sprintf("%d B", n)
	}
	for _, u := range []struct {
		size int64
		name string
	}{{1 << 40, "TiB"}, {1 << 30, "GiB"}, {1 << 20, "MiB"}, {1024, "KiB"}} {
		if n >= u.size {
			return fmt.Sprintf("%.2f %s", float64(n)/float64(u.size), u.name)
		}
	}
	return ""
}
func ask(title, body string) bool {
	v, _, _ := user.NewProc("MessageBoxW").Call(root, uintptr(unsafe.Pointer(str(body))), uintptr(unsafe.Pointer(str(title))), 0x124)
	return v == 6
}
func fileCommand(id uintptr) {
	dir, e := downloads()
	if e != nil {
		label(fileLabel, e.Error())
		return
	}
	switch id {
	case 6:
		peer := live
		if peer == nil {
			label(fileLabel, "请先连接对端")
			return
		}
		if filePeer != nil && filePeer.files.Status().Busy() {
			return
		}
		if !peer.fileCapable {
			label(fileLabel, "对端未声明文件传输支持，请确认两台电脑均已更新。")
			return
		}
		paths, err := copiedPaths()
		if err != nil {
			label(fileLabel, err.Error())
			return
		}
		if !ask("确认发送", fmt.Sprintf("向 %s 发送 %d 个文件？\n%s", peer.name, len(paths), filepath.Base(paths[0]))) || peer != live {
			return
		}
		if err = peer.files.Start(paths); err != nil {
			label(fileLabel, err.Error())
			return
		}
		filePeer = peer
	case 7:
		peer := filePeer
		if peer == nil {
			return
		}
		s := peer.files.Status()
		if s.Phase != "pending" {
			return
		}
		var names []string
		for _, f := range s.Files {
			names = append(names, f.Name)
		}
		if len(names) > 10 {
			names = append(names[:10], "…")
		}
		if !ask("确认接收文件", fmt.Sprintf("来自 %s，共 %d 个文件，%s\n保存到 %s\n\n%s\n\n仅接收可信文件。接收完成后若剪贴板未变化，会复制文件供粘贴。", peer.name, len(s.Files), fileSize(s.Total), dir, strings.Join(names, "\n"))) {
			if peer.files.Status().ID == s.ID {
				peer.files.Cancel()
			}
			return
		}
		if peer == filePeer && peer.files.Accept(s.ID, dir) {
			acceptedID = s.ID
			acceptedSeq = sequence()
		}
	case 8:
		if filePeer != nil {
			filePeer.files.Cancel()
		}
	case 9:
		if copyPaths(lastFiles, 0) {
			label(fileLabel, "文件已复制，可到目标文件夹按 Ctrl+V")
		} else {
			label(fileLabel, "没有已接收文件，或剪贴板忙")
		}
	case 10:
		if err := os.MkdirAll(dir, 0700); err != nil {
			label(fileLabel, err.Error())
			return
		}
		shell.NewProc("ShellExecuteW").Call(root, uintptr(unsafe.Pointer(str("open"))), uintptr(unsafe.Pointer(str(dir))), 0, 0, 1)
	}
}
func fileTick() {
	if time.Since(filePoll) < 160*time.Millisecond {
		return
	}
	filePoll = time.Now()
	if filePeer != nil && peers[filePeer.slot] != filePeer {
		filePeer = nil
		label(fileLabel, "连接已断开。重新发送相同文件可从断点恢复。")
	}
	if filePeer == nil {
		for _, p := range peers {
			if p != nil && p.files.Status().Busy() {
				if p.files.Status().Phase == "pending" {
					user.NewProc("FlashWindow").Call(root, 1)
				}
				filePeer = p
				break
			}
		}
	}
	if filePeer == nil {
		return
	}
	s := filePeer.files.Status()
	switch s.Phase {
	case "pending":
		label(fileLabel, fmt.Sprintf("%s 请求发送 %d 个文件，共 %s。点击确认接收或取消传输。\n%s", filePeer.name, len(s.Files), fileSize(s.Total), s.Files[0].Name))
	case "sending", "receiving":
		action := "发送给"
		if s.Phase == "receiving" {
			action = "接收自"
		}
		label(fileLabel, fmt.Sprintf("%s %s   %.1f%%   %s / %s\n%s", action, filePeer.name, 100*float64(s.Done)/float64(max(1, s.Total)), fileSize(s.Done), fileSize(s.Total), s.Detail))
	case "done":
		if completedID != s.ID {
			completedID = s.ID
			msg := fmt.Sprintf("已完成 %d 个文件，%s，SHA-256 校验通过。", len(s.Files), fileSize(s.Total))
			if len(s.Paths) > 0 {
				lastFiles = s.Paths
				if acceptedID == s.ID && acceptedSeq == sequence() && copyPaths(lastFiles, acceptedSeq) {
					msg += "\n可直接 Ctrl+V 粘贴。"
				} else {
					msg += "\n可点击「复制已收文件」或「接收目录」。"
				}
			}
			label(fileLabel, msg)
		}
		filePeer = nil
	case "failed":
		label(fileLabel, "传输停止 · "+s.Detail)
		filePeer = nil
	}
}
