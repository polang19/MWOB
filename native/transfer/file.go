package transfer

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"hash"
	"io"
	"mwob.native/link"
	"os"
	"path/filepath"
	"strings"
)

func prefix(j *job, f *os.File, n int64) (hash.Hash, error) {
	h := sha256.New()
	buf := make([]byte, 256*1024)
	for n > 0 {
		if j.ctx.Err() != nil {
			return nil, j.ctx.Err()
		}
		b := buf[:min(int64(len(buf)), n)]
		if _, err := io.ReadFull(f, b); err != nil {
			return nil, err
		}
		h.Write(b)
		n -= int64(len(b))
	}
	return h, nil
}
func same(f *os.File, info File) bool {
	s, e := f.Stat()
	return e == nil && s.Mode().IsRegular() && s.Size() == info.Size && s.ModTime().UnixNano() == info.Modified
}
func (p *Pipe) sendFile(j *job, path string, meta File, base int64) error {
	ready, e := j.next("ready")
	if e != nil {
		return e
	}
	off := int64(ready.Int("offset"))
	if off < 0 || off > meta.Size {
		return errors.New("续传位置无效")
	}
	f, e := os.Open(path)
	if e != nil {
		return e
	}
	defer f.Close()
	if !same(f, meta) {
		return errors.New("源文件已变化，请重新发送")
	}
	p.progress(base, 0, "核对断点")
	h, e := prefix(j, f, off)
	if e != nil {
		return e
	}
	if e = p.emit(j, link.Message{"t": "file.prefix", "sha": hex.EncodeToString(h.Sum(nil))}); e != nil {
		return e
	}
	start, e := j.next("start")
	if e != nil {
		return e
	}
	if start.Int("offset") == 0 && off > 0 {
		if _, e = f.Seek(0, io.SeekStart); e != nil {
			return e
		}
		off = 0
		h.Reset()
	}
	if int64(start.Int("offset")) != off {
		return errors.New("起始偏移不匹配")
	}
	p.progress(base+off, off, meta.Name)
	buf := make([]byte, Chunk)
	ack := off
	for ack < meta.Size {
		for off < meta.Size && off-ack < Window*Chunk {
			b := buf[:min(int64(Chunk), meta.Size-off)]
			if _, e = io.ReadFull(f, b); e != nil {
				return e
			}
			h.Write(b)
			if e = p.emit(j, link.Message{"t": "file.data", "offset": off, "data": base64.StdEncoding.EncodeToString(b)}); e != nil {
				return e
			}
			off += int64(len(b))
		}
		m, e := j.next("ack")
		if e != nil {
			return e
		}
		next := int64(m.Int("offset"))
		if next != min(ack+Chunk, meta.Size) || next > off {
			return errors.New("文件确认偏移错误")
		}
		ack = next
		p.progress(base+ack, 0, meta.Name)
	}
	if !same(f, meta) {
		return errors.New("文件传输中发生修改")
	}
	if e = p.emit(j, link.Message{"t": "file.finish", "sha": hex.EncodeToString(h.Sum(nil))}); e != nil {
		return e
	}
	_, e = j.next("saved")
	return e
}

func partPath(dir string, f File) string {
	k := sha256.Sum256([]byte(fmt.Sprintf("%d:%d:%s", f.Size, f.Modified, f.Name)))
	return filepath.Join(dir, fmt.Sprintf("%x.part", k))
}
func (p *Pipe) receiveBatch(j *job, dir string, files []File) ([]string, error) {
	tmp := filepath.Join(dir, ".incomplete")
	if err := os.MkdirAll(tmp, 0700); err != nil {
		return nil, err
	}
	s, e := os.Lstat(tmp)
	if e != nil || !s.IsDir() {
		return nil, errors.New("接收缓存目录不可用")
	}
	var paths []string
	var base int64
	for _, f := range files {
		path, e := p.receiveFile(j, dir, tmp, f, base)
		if e != nil {
			return paths, e
		}
		paths = append(paths, path)
		base += f.Size
		if e = p.emit(j, link.Message{"t": "file.saved"}); e != nil {
			return paths, e
		}
	}
	return paths, nil
}
func (p *Pipe) receiveFile(j *job, dir, tmp string, meta File, base int64) (string, error) {
	part := partPath(tmp, meta)
	if st, e := os.Lstat(part); e == nil && !st.Mode().IsRegular() {
		return "", errors.New("无效的缓存文件")
	}
	f, e := os.OpenFile(part, os.O_CREATE|os.O_RDWR, 0600)
	if e != nil {
		return "", e
	}
	defer f.Close()
	st, e := f.Stat()
	if e != nil {
		return "", e
	}
	off := st.Size()
	if off > meta.Size {
		off = 0
	}
	p.progress(base, 0, "核对断点")
	if e = p.emit(j, link.Message{"t": "file.ready", "offset": off}); e != nil {
		return "", e
	}
	h, e := prefix(j, f, off)
	if e != nil {
		return "", e
	}
	m, e := j.next("prefix")
	if e != nil {
		return "", e
	}
	if m.Text("sha") != hex.EncodeToString(h.Sum(nil)) {
		off = 0
		h.Reset()
		if _, e = f.Seek(0, io.SeekStart); e != nil {
			return "", e
		}
	}
	if e = f.Truncate(off); e != nil {
		return "", e
	}
	if e = p.emit(j, link.Message{"t": "file.start", "offset": off}); e != nil {
		return "", e
	}
	p.progress(base+off, off, meta.Name)
	buf := make([]byte, Chunk)
	for off < meta.Size {
		m, e = j.next("data")
		if e != nil {
			return "", e
		}
		raw := m.Text("data")
		if m["offset"] == nil || int64(m.Int("offset")) != off || len(raw) > base64.StdEncoding.EncodedLen(Chunk) {
			return "", errors.New("数据块越界")
		}
		n, err := base64.StdEncoding.Decode(buf, []byte(raw))
		if err != nil || int64(n) != min(int64(Chunk), meta.Size-off) {
			return "", errors.New("数据块长度错误")
		}
		if _, e = f.Write(buf[:n]); e != nil {
			return "", e
		}
		h.Write(buf[:n])
		off += int64(n)
		p.progress(base+off, 0, meta.Name)
		if e = p.emit(j, link.Message{"t": "file.ack", "offset": off}); e != nil {
			return "", e
		}
	}
	end, e := j.next("finish")
	if e != nil {
		return "", e
	}
	if end.Text("sha") != hex.EncodeToString(h.Sum(nil)) {
		return "", errors.New("SHA-256 校验失败，已保留断点")
	}
	if e = f.Sync(); e != nil {
		return "", e
	}
	if e = f.Close(); e != nil {
		return "", e
	}
	if j.ctx.Err() != nil {
		return "", j.ctx.Err()
	}
	ext := filepath.Ext(meta.Name)
	stem := strings.TrimSuffix(meta.Name, ext)
	for i := 0; i < 10000; i++ {
		name := meta.Name
		if i > 0 {
			name = fmt.Sprintf("%s (%d)%s", stem, i, ext)
		}
		dest := filepath.Join(dir, name)
		err := publish(part, dest)
		if err == nil {
			return dest, nil
		}
		if !os.IsExist(err) {
			return "", err
		}
	}
	return "", errors.New("同名文件过多")
}
