// Package qlog is the output each job leaves behind: a bounded log, written while the caller still sees it live.
package qlog

import (
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"jolly/internal/types"
)

const (
	MaxFiles  = 200
	MaxAgeSec = 7 * 86400
)

func maxBytes() int64 {
	if s := types.Getenv("LOG_MAX_BYTES"); s != "" {
		if n, err := strconv.ParseInt(s, 10, 64); err == nil && n > 8192 {
			return n
		}
		return 8192
	}
	return 2 * 1024 * 1024
}

func Dir() string {
	if d := types.Getenv("LOG_DIR"); d != "" {
		return d
	}
	if d := types.Getenv("DIR"); d != "" {
		return filepath.Join(d, "logs")
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".local/state", types.Name, "logs")
}

func Path(id int) string { return filepath.Join(Dir(), strconv.Itoa(id)+".log") }

// Prune deletes stale and excess logs; those of active jobs stay.
func Prune(active map[int]bool) {
	ents, err := os.ReadDir(Dir())
	if err != nil {
		return
	}
	type f struct {
		t time.Time
		p string
	}
	var inactive []f
	for _, e := range ents {
		name := e.Name()
		if !strings.HasSuffix(name, ".log") {
			continue
		}
		if n, err := strconv.Atoi(strings.TrimSuffix(name, ".log")); err == nil && active[n] {
			continue
		}
		info, err := e.Info()
		if err != nil {
			continue
		}
		p := filepath.Join(Dir(), name)
		if time.Since(info.ModTime()).Seconds() > MaxAgeSec {
			os.Remove(p)
		} else {
			inactive = append(inactive, f{info.ModTime(), p})
		}
	}
	if len(inactive) > MaxFiles {
		sort.Slice(inactive, func(a, b int) bool { return inactive[a].t.Before(inactive[b].t) })
		for _, x := range inactive[:len(inactive)-MaxFiles] {
			os.Remove(x.p)
		}
	}
}

// Writer is a thread-safe bounded append log for one job: past max bytes it keeps the newest half.
type Writer struct {
	mu        sync.Mutex
	path      string
	f         *os.File
	size, max int64
}

func Open(path string) *Writer {
	_ = os.MkdirAll(filepath.Dir(path), 0o755)
	w := &Writer{path: path, max: maxBytes()}
	w.f, _ = os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	return w
}

func (w *Writer) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.f == nil {
		return len(p), nil
	}
	n, err := w.f.Write(p)
	w.size += int64(n)
	if w.size > w.max { // after the write: one read of a pipe can be larger than the whole bound
		w.roll()
	}
	if err != nil {
		return len(p), nil // a full disk must not stop the job
	}
	return n, nil
}

func (w *Writer) roll() {
	keep := w.max / 2
	b, err := os.ReadFile(w.path)
	if err != nil {
		return
	}
	if int64(len(b)) > keep {
		b = b[int64(len(b))-keep:]
	}
	_ = w.f.Truncate(0)
	_, _ = w.f.Seek(0, 0)
	n, _ := w.f.Write(b)
	w.size = int64(n)
}

func (w *Writer) Close() {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.f != nil {
		w.f.Close()
		w.f = nil
	}
}

// Tee copies r to each of the writers until r ends.
func Tee(r io.Reader, to ...io.Writer) {
	buf := make([]byte, 32*1024)
	for {
		n, err := r.Read(buf)
		if n > 0 {
			for _, w := range to {
				_, _ = w.Write(buf[:n])
			}
		}
		if err != nil {
			return
		}
	}
}

// Tail is the last lines of the file (all when lines is 0), read from at most the last 256 KB.
func Tail(path string, lines int) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	st, _ := f.Stat()
	off := int64(0)
	if st.Size() > 256*1024 {
		off = st.Size() - 256*1024
	}
	b := make([]byte, st.Size()-off)
	_, _ = f.ReadAt(b, off)
	text := strings.TrimRight(string(b), "\n")
	if lines > 0 {
		all := strings.Split(text, "\n")
		if len(all) > lines {
			all = all[len(all)-lines:]
		}
		text = strings.Join(all, "\n")
	}
	return text
}
