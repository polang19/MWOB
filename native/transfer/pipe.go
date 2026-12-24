// Package transfer moves explicitly approved batches over an authenticated
// MWOB session. One goroutine owns disk I/O for each peer.
package transfer

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf8"

	"mwob.native/link"
)

const Chunk = 48 * 1024
const Window = 8
const MaxFiles = 64
const maxSize = int64(1 << 50)

type File struct {
	Name     string
	Size     int64
	Modified int64
}
type State struct {
	ID, Phase, Detail    string
	Files                []File
	Total, Done, Resumed int64
	Paths                []string
}

func (s State) Busy() bool {
	return s.Phase == "pending" || s.Phase == "sending" || s.Phase == "receiving"
}

type job struct {
	ctx          context.Context
	cancel       context.CancelFunc
	id           string
	in           chan link.Message
	stopReason   string
	remoteCancel bool
}
type Pipe struct {
	ctx     context.Context
	Out     chan link.Message
	mu      sync.Mutex
	current *job
	state   State
}

func New(ctx context.Context) *Pipe { return &Pipe{ctx: ctx, Out: make(chan link.Message, 2)} }
func (p *Pipe) Status() State       { p.mu.Lock(); defer p.mu.Unlock(); return p.state }
func (p *Pipe) Cancel() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if j := p.current; j != nil {
		j.stopReason = "本机取消"
		j.cancel()
	}
}
func (p *Pipe) begin(id, phase string) *job {
	ctx, cancel := context.WithCancel(p.ctx)
	j := &job{ctx: ctx, cancel: cancel, id: id, in: make(chan link.Message, Window+4)}
	p.current = j
	p.state = State{ID: id, Phase: phase}
	return j
}

func validName(name string) bool {
	if name == "" || len(name) > 255 || !utf8.ValidString(name) || !filepath.IsLocal(name) || strings.ContainsAny(name, "/\\:*?\"<>|") || strings.HasSuffix(name, ".") || strings.TrimSpace(name) != name {
		return false
	}
	for _, r := range name {
		if unicode.IsControl(r) || unicode.Is(unicode.Cf, r) {
			return false
		}
	}
	stem := strings.ToUpper(strings.TrimSpace(strings.SplitN(name, ".", 2)[0]))
	switch stem {
	case "NUL", "CON", "PRN", "AUX", "CONIN$", "CONOUT$":
		return false
	}
	if len(stem) == 4 && (strings.HasPrefix(stem, "COM") || strings.HasPrefix(stem, "LPT")) && stem[3] >= '0' && stem[3] <= '9' {
		return false
	}
	return true
}
func manifest(files []File) (int64, error) {
	if len(files) == 0 || len(files) > MaxFiles {
		return 0, fmt.Errorf("请选择 1 到 %d 个文件", MaxFiles)
	}
	var total int64
	for _, f := range files {
		if !validName(f.Name) || f.Size < 0 || f.Size > maxSize || total > math.MaxInt64-f.Size {
			return 0, fmt.Errorf("文件名或大小无效")
		}
		total += f.Size
	}
	return total, nil
}

func (p *Pipe) Start(paths []string) error {
	if len(paths) == 0 || len(paths) > MaxFiles {
		return fmt.Errorf("请选择 1 到 %d 个文件", MaxFiles)
	}
	var key [16]byte
	if _, err := rand.Read(key[:]); err != nil {
		return err
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.current != nil {
		return errors.New("请先完成当前传输")
	}
	if p.ctx.Err() != nil {
		return p.ctx.Err()
	}
	j := p.begin(hex.EncodeToString(key[:]), "sending")
	src := append([]string(nil), paths...)
	go func() { p.finish(j, p.sendBatch(j, src), nil) }()
	return nil
}

// Deliver never waits for disk or the Windows message loop.
func (p *Pipe) Deliver(m link.Message) {
	id := m.Text("id")
	if len(id) != 32 {
		return
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if m.Text("t") == "file.offer" {
		if p.current != nil {
			select {
			case p.Out <- link.Message{"t": "file.cancel", "id": id}:
			default:
			}
			return
		}
		items, ok := m["items"].([]any)
		if !ok || len(items) > MaxFiles {
			return
		}
		raw, e := json.Marshal(items)
		if e != nil || len(raw) > 65536 {
			return
		}
		var files []File
		if json.Unmarshal(raw, &files) != nil {
			return
		}
		total, e := manifest(files)
		if e != nil {
			return
		}
		j := p.begin(id, "pending")
		p.state.Files = files
		p.state.Total = total
		go func() {
			select {
			case <-j.ctx.Done():
				p.finish(j, j.ctx.Err(), nil)
			case <-time.After(2 * time.Minute):
				p.finish(j, errors.New("等待确认超时"), nil)
			case req := <-j.in:
				if req.Text("t") != "local.accept" {
					p.finish(j, errors.New("未批准接收"), nil)
					return
				}
				paths, err := p.receiveBatch(j, req.Text("dir"), files)
				p.finish(j, err, paths)
			}
		}()
		return
	}
	j := p.current
	if j == nil || j.id != id {
		return
	}
	if m.Text("t") == "file.cancel" {
		j.remoteCancel = true
		j.stopReason = "对端拒绝或取消"
		j.cancel()
		return
	}
	if p.state.Phase == "pending" || !strings.HasPrefix(m.Text("t"), "file.") {
		return
	}
	select {
	case j.in <- m:
	default:
		j.stopReason = "文件队列已满"
		j.cancel()
	}
}

func (p *Pipe) Accept(id, dir string) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	if !filepath.IsAbs(dir) || p.current == nil || p.state.ID != id || p.state.Phase != "pending" {
		return false
	}
	p.state.Phase = "receiving"
	p.current.in <- link.Message{"t": "local.accept", "dir": dir}
	return true
}
func (p *Pipe) finish(j *job, e error, paths []string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	j.cancel()
	if p.current != j {
		return
	}
	p.current = nil
	if e != nil {
		p.state.Phase = "failed"
		p.state.Detail = e.Error()
		if j.stopReason != "" {
			p.state.Detail = j.stopReason
		}
		// Discard queued data from this batch so cancellation can always
		// reach the wire, even if the sender was blocked behind a slow link.
		if !j.remoteCancel {
			for {
				select {
				case p.Out <- link.Message{"t": "file.cancel", "id": j.id}:
					return
				default:
					select {
					case <-p.Out:
					default:
					}
				}
			}
		}
		return
	}
	p.state.Phase = "done"
	p.state.Paths = paths
	p.state.Done = p.state.Total
}
func (p *Pipe) progress(n, resumed int64, detail string) {
	p.mu.Lock()
	p.state.Done = n
	p.state.Resumed += resumed
	p.state.Detail = detail
	p.mu.Unlock()
}
func (p *Pipe) emit(j *job, m link.Message) error {
	if j.ctx.Err() != nil {
		return j.ctx.Err()
	}
	m["id"] = j.id
	select {
	case p.Out <- m:
		return nil
	case <-j.ctx.Done():
		return j.ctx.Err()
	}
}
func (j *job) next(kind string) (link.Message, error) {
	timer := time.NewTimer(3 * time.Minute)
	defer timer.Stop()
	select {
	case <-j.ctx.Done():
		return nil, j.ctx.Err()
	case <-timer.C:
		return nil, errors.New("文件传输超时")
	case m := <-j.in:
		if m.Text("t") != "file."+kind {
			return nil, fmt.Errorf("文件传输状态不匹配，期望 %s", kind)
		}
		return m, nil
	}
}
func (p *Pipe) sendBatch(j *job, paths []string) error {
	files := make([]File, len(paths))
	for i, path := range paths {
		s, e := os.Lstat(path)
		if e != nil {
			return e
		}
		if !s.Mode().IsRegular() {
			return errors.New("仅支持普通文件，文件夹请先压缩")
		}
		files[i] = File{filepath.Base(path), s.Size(), s.ModTime().UnixNano()}
	}
	total, e := manifest(files)
	if e != nil {
		return e
	}
	p.mu.Lock()
	p.state.Files = files
	p.state.Total = total
	p.state.Detail = "等待对端确认"
	p.mu.Unlock()
	if e = p.emit(j, link.Message{"t": "file.offer", "items": files}); e != nil {
		return e
	}
	var base int64
	for i, f := range files {
		if e = p.sendFile(j, paths[i], f, base); e != nil {
			return e
		}
		base += f.Size
	}
	return nil
}
