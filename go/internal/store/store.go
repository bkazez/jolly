// Package store is the queue's files under ~/.cache/stile and who may touch them. It keeps the layout the Python queue
// (simq) kept under ~/.cache/simq, so jobs that one started run on under this one:
//
//	leader            flock held by the one process that decides; its mtime is the time of its last pass
//	leader.json       {pid, start}: that process
//	line.json         what it decided: the order, why each job waits, how busy the machine is
//	locks/ID          flock held for a job's whole life by the queue process that runs it. Held is alive, free is dead
//	jobs/ID.json      the job. The process that queues it writes it once; from then on only the leader does
//	runs/ID.json      {pgid, start}: the process group the job's command runs in
//	requests/*.json   what people ask of a job: {id, set: {...}} or {id, rm: true}. The leader applies and deletes them
//	ended/ID.json     {started, ended, pgid, code}
//	learned.json, learned_cores.json  the memory and cores of the last runs of a kind of command
//	events.jsonl      a line for each moment a job was queued, started or ended, only ever added to (see Record)
package store

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"

	"jolly/internal/machine"
	"jolly/internal/qlog"
	"jolly/internal/types"
)

// Job is a job's record. A map, so fields written by the other version are kept when this one rewrites the file.
type Job map[string]any

func (j Job) F(k string) float64 {
	switch v := j[k].(type) {
	case float64:
		return v
	case int:
		return float64(v)
	case bool:
		if v {
			return 1
		}
	}
	return 0
}
func (j Job) S(k string) string { s, _ := j[k].(string); return s }
func (j Job) B(k string) bool {
	b, _ := j[k].(bool)
	return b
}
func (j Job) I(k string) int { return int(j.F(k)) }
func (j Job) Has(k string) bool {
	v, ok := j[k]
	return ok && v != nil
}
func (j Job) ID() int { return j.I("id") }
func (j Job) Map(k string) map[string]any {
	m, _ := j[k].(map[string]any)
	return m
}

type Dirs struct {
	Root, Locks, Jobs, Runs, Requests, Ended               string
	Leader, LeaderInfo, Line, Learned, LearnedCores, Spawn string
	Events                                                 string
}

func New(root string) Dirs {
	j := func(n string) string { return filepath.Join(root, n) }
	return Dirs{Root: root, Locks: j("locks"), Jobs: j("jobs"), Runs: j("runs"), Requests: j("requests"), Ended: j("ended"),
		Leader: j("leader"), LeaderInfo: j("leader.json"), Line: j("line.json"), Learned: j("learned.json"),
		LearnedCores: j("learned_cores.json"), Spawn: j("spawn"), Events: j("events.jsonl")}
}

// Default is STILE_DIR, or ~/.cache/stile.
func Default() Dirs {
	if d := types.Getenv("DIR"); d != "" {
		return New(d)
	}
	home, _ := os.UserHomeDir()
	MoveIn(filepath.Join(home, ".local/state"))
	return New(MoveIn(filepath.Join(home, ".cache")))
}

// MoveIn is PARENT/stile, the Python queue's PARENT/simq moved there first if it is still a folder of its own. The two
// are swapped in one step, and PARENT/simq left as a link to PARENT/stile, so a process of the old queue that is still
// running finds its files where it looks.
func MoveIn(parent string) string {
	dir, before := filepath.Join(parent, types.Name), filepath.Join(parent, types.Before)
	if st, err := os.Lstat(dir); err == nil && st.IsDir() {
		return dir
	}
	if st, err := os.Lstat(before); err != nil || !st.IsDir() {
		return dir
	}
	lock, err := os.OpenFile(filepath.Join(parent, "."+types.Name+".move"), os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return dir
	}
	defer lock.Close()
	if syscall.Flock(int(lock.Fd()), syscall.LOCK_EX) != nil {
		return dir
	}
	if st, err := os.Lstat(dir); err == nil && st.IsDir() { // another one moved it while this one waited
		return dir
	}
	os.Remove(dir)
	// The link's text is relative: once the two change places, it is the old name and names the new one.
	if os.Symlink(types.Name, dir) == nil && swap(before, dir) != nil {
		os.Remove(dir)
	}
	return dir
}

func (d Dirs) Make() {
	for _, p := range []string{d.Locks, d.Jobs, d.Runs, d.Requests, d.Ended} {
		_ = os.MkdirAll(p, 0o755)
	}
}

func ReadJSON(path string, into any) bool {
	b, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	return json.Unmarshal(b, into) == nil
}

// WriteJSON is whole or not at all, so nobody ever reads half a file.
func WriteJSON(path string, v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	tmp := filepath.Join(filepath.Dir(path), fmt.Sprintf(".%s.%d.tmp", filepath.Base(path), os.Getpid()))
	if err := os.WriteFile(tmp, b, 0o644); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	return os.Rename(tmp, path)
}

func (d Dirs) JobPath(id int) string { return filepath.Join(d.Jobs, strconv.Itoa(id)+".json") }

func (d Dirs) ReadJob(id int) Job {
	var j Job
	if !ReadJSON(d.JobPath(id), &j) {
		return nil
	}
	return j
}

func numbered(dir, suffix string) []int {
	ents, _ := os.ReadDir(dir)
	var ids []int
	for _, e := range ents {
		name := strings.TrimSuffix(e.Name(), suffix)
		if n, err := strconv.Atoi(name); err == nil && strings.HasSuffix(e.Name(), suffix) {
			ids = append(ids, n)
		}
	}
	sort.Ints(ids)
	return ids
}

func (d Dirs) JobIDs() []int   { return numbered(d.Jobs, ".json") }
func (d Dirs) RunIDs() []int   { return numbered(d.Runs, ".json") }
func (d Dirs) EndedIDs() []int { return numbered(d.Ended, ".json") }

func (d Dirs) ReadJobs() []Job {
	var out []Job
	for _, id := range d.JobIDs() {
		if j := d.ReadJob(id); j != nil {
			out = append(out, j)
		}
	}
	return out
}

// TryLock takes a lock on f without waiting.
func TryLock(f *os.File, how int) bool {
	return syscall.Flock(int(f.Fd()), how|syscall.LOCK_NB) == nil
}

// LockedElsewhere: some process holds the lock at path; ok false if there is no such file.
func LockedElsewhere(path string) (locked, ok bool) {
	f, err := os.Open(path)
	if err != nil {
		return false, false
	}
	defer f.Close()
	return !TryLock(f, syscall.LOCK_SH), true
}

func (d Dirs) Alive(j Job) bool {
	l, _ := LockedElsewhere(filepath.Join(d.Locks, strconv.Itoa(j.ID())))
	return l
}

// Claim is a new id and its lock. The file appears with the lock already taken, so nobody sees a new job as a dead one.
func (d Dirs) Claim() (int, *os.File, error) {
	d.Make()
	var rb [8]byte
	_, _ = rand.Read(rb[:])
	tmp := filepath.Join(d.Locks, "."+hex.EncodeToString(rb[:]))
	lock, err := os.OpenFile(tmp, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		return 0, nil, err
	}
	defer os.Remove(tmp)
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX); err != nil {
		return 0, nil, err
	}
	n := 0
	for _, i := range d.JobIDs() {
		if i > n {
			n = i
		}
	}
	for _, i := range numbered(d.Locks, "") {
		if i > n {
			n = i
		}
	}
	for n++; ; n++ {
		err := os.Link(tmp, filepath.Join(d.Locks, strconv.Itoa(n)))
		if err == nil {
			return n, lock, nil
		}
		if !errors.Is(err, os.ErrExist) {
			return 0, nil, err
		}
	}
}

// LogDir is in the queue's own folder when a test gives it one.
func (d Dirs) LogDir() string { return qlog.Dir() }

const (
	LogMaxFiles  = 200
	LogMaxAgeSec = 7 * 86400
)

// PruneLogs deletes stale and excess job logs so they never fill the disk; those of jobs in keep are untouched.
func (d Dirs) PruneLogs(keep map[int]bool) {
	ents, err := os.ReadDir(d.LogDir())
	if err != nil {
		return
	}
	type old struct {
		mtime time.Time
		path  string
	}
	var inactive []old
	for _, e := range ents {
		name, isLog := strings.CutSuffix(e.Name(), ".log")
		if !isLog {
			continue
		}
		if n, err := strconv.Atoi(name); err == nil && keep[n] {
			continue
		}
		info, err := e.Info()
		if err != nil {
			continue
		}
		path := filepath.Join(d.LogDir(), e.Name())
		if time.Since(info.ModTime()).Seconds() > LogMaxAgeSec {
			_ = os.Remove(path)
		} else {
			inactive = append(inactive, old{info.ModTime(), path})
		}
	}
	if len(inactive) > LogMaxFiles {
		sort.Slice(inactive, func(a, b int) bool { return inactive[a].mtime.Before(inactive[b].mtime) })
		for _, o := range inactive[:len(inactive)-LogMaxFiles] {
			_ = os.Remove(o.path)
		}
	}
}

// BeatAge is seconds since the leader's last pass; ok false before its first; below 0 is from before a restart.
func (d Dirs) BeatAge() (float64, bool) {
	st, err := os.Stat(d.Leader)
	if err != nil {
		return 0, false
	}
	return machine.Clock() - float64(st.ModTime().UnixNano())/1e9, true
}

// Touch sets the leader file's mtime to the machine clock (the leader's beat).
func (d Dirs) Touch() {
	ts := machine.Clock()
	t := time.Unix(int64(ts), int64((ts-float64(int64(ts)))*1e9))
	_ = os.Chtimes(d.Leader, t, t)
}

// Ask leaves requests for the leader; whether it took them all up within wait seconds (wait < 0: as long as it takes).
func (d Dirs) Ask(requests []map[string]any, wait float64, ensure func()) bool {
	d.Make()
	var files []string
	for i, r := range requests {
		var rb [4]byte
		_, _ = rand.Read(rb[:])
		f := filepath.Join(d.Requests, fmt.Sprintf("%d-%04d-%s.json", time.Now().UnixNano(), i, hex.EncodeToString(rb[:])))
		_ = WriteJSON(f, r)
		files = append(files, f)
	}
	until := time.Now().Add(time.Duration(wait * float64(time.Second)))
	for {
		left := false
		for _, f := range files {
			if _, err := os.Stat(f); err == nil {
				left = true
			}
		}
		if !left {
			return true
		}
		if wait >= 0 && time.Now().After(until) {
			return false
		}
		if ensure != nil {
			ensure()
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// Record adds event of job to events.jsonl: "queued" (again, when it goes back in line or to another computer's),
// "started", and once "ended". A computer that ran it for another says "done", as its files still have to go back. at 0
// is now; more may name another host.
func (d Dirs) Record(j Job, event string, at float64, more map[string]any) error {
	uid := j.S("uid")
	if uid == "" { // queued by a version from before the record
		return nil
	}
	if event == "ended" && j.B("guest") {
		event = "done"
	}
	if at == 0 {
		at = float64(time.Now().UnixNano()) / 1e9
	}
	t := time.Unix(0, int64(at*1e9)).UTC()
	line := map[string]any{"at": t.Format("2006-01-02T15:04:05") + fmt.Sprintf(".%03dZ", t.Nanosecond()/1e6), "job": uid, "event": event,
		"id": j.ID(), "host": machine.Hostname(), "worker": j.S("worker")}
	for k, v := range more {
		line[k] = v
	}
	b, err := json.Marshal(line)
	if err != nil {
		return err
	}
	f, err := os.OpenFile(d.Events, os.O_WRONLY|os.O_APPEND|os.O_CREATE, 0o644)
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = f.Write(append(b, '\n')) // one write: lines of two processes never mix
	return err
}
