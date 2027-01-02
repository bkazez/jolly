// Package lead is the leader: the one process that starts, limits and clears jobs. It owns no job, so killing it at any
// moment loses nothing: every queue process checks once a second that there is one, and the next reads the same files.
// A port of lib/simq_lead.py.
package lead

import (
	"fmt"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"

	"jolly/internal/machine"
	"jolly/internal/qlog"
	"jolly/internal/sched"
	"jolly/internal/store"
	"jolly/internal/types"
)

const (
	PassSec      = 1.0
	MaxGapSec    = 5.0
	SaveRanSec   = 10.0
	ReadMachine  = 15.0
	TidySec      = 600.0
	KeepLocks    = 200
	KeepRuns     = 50
	LeastCores   = 0.5
	IdleCores    = 0.05 // what a job that only waits still uses: its polling
	BusySec      = 30.0
	YoungSec     = 60.0
	RunawayShare = 0.75
)

var Rank = []string{"low", "normal", "high", "urgent"}

func rank(p string) int {
	for i, r := range Rank {
		if r == p {
			return i
		}
	}
	return 1
}

func killAfter() float64  { return machine.ForcedFloat("kill_after_sec", 30) }
func unlaunched() float64 { return machine.ForcedFloat("unlaunched_sec", 120) }
func emptySec() float64   { return machine.ForcedFloat("empty_sec", 60) }
func settled() float64    { return machine.ForcedFloat("settled_sec", 180) }
func taught() float64     { return machine.ForcedFloat("taught_sec", 10) }
func idleAfter() float64  { return machine.ForcedFloat("idle_sec", 20) }

func note(format string, a ...any) {
	fmt.Fprintf(os.Stderr, "%s %s\n", time.Now().Format("2006-01-02 15:04:05 MST"), fmt.Sprintf(format, a...))
}

func SignalAll(pids []int, sig syscall.Signal) {
	for _, p := range pids {
		_ = machine.Signal(p, sig)
	}
}

var isoLayouts = []string{time.RFC3339Nano, "2006-01-02T15:04:05", "2006-01-02T15:04:05Z07:00", "2006-01-02 15:04:05"}

// ParseISO reads a deadline the way lib/deadlines.py stores it; 0 for none.
func ParseISO(s string) float64 {
	for _, l := range isoLayouts {
		if t, err := time.Parse(l, s); err == nil {
			return float64(t.UnixNano()) / 1e9
		}
	}
	return 0
}

func OrderNumber(j store.Job) float64 {
	var due *float64
	if s := j.S("due_at"); s != "" {
		if v := ParseISO(s); v != 0 {
			due = &v
		}
	}
	return sched.OrderNumber(j.F("enqueued"), j.S("priority"), due, j.F("est_sec"))
}

// CeilingGB is the memory at which a job is stopped, whatever the rest of the machine is doing.
func CeilingGB(j store.Job) float64 {
	if j.F("max_ram_gb") != 0 {
		return j.F("max_ram_gb")
	}
	req := j.F("req_ram_gb")
	return math.Max(req, math.Min(math.Max(2.5*req, 8), machine.RAM()*machine.RAMShare*0.9))
}

// Job converts to the scheduler's view of it.
func ToSched(j store.Job) sched.Job {
	s := sched.Job{ID: j.ID(), At: j.F("at"), ReqCores: j.F("req_cores"), ReqRAM: j.F("req_ram_gb"), NowGB: j.F("now_gb"),
		TimeoutMin: j.F("timeout_min"), Ran: j.F("ran"), Calm: j.B("calm"), Cwd: j.S("cwd"), ReadsOnly: j.B("reads_only"), Idle: j.B("idle")}
	if j.Has("enqueued") {
		e := j.F("enqueued")
		s.Enqueued = &e
	}
	return s
}

type sample struct{ ran, cpu float64 }

type Leader struct {
	d        store.Dirs
	clocks   map[string]float64
	peaks    map[int]float64
	meters   map[int]*machine.CpuMeter
	used     map[int][]sample
	unsaved  map[int]store.Job
	last     time.Time
	gap      float64
	mach     machine.State
	machAt   time.Time
	ticks    *[2]uint64
	stretch  []stretchPt
	busy     float64
	tidied   time.Time
	table    machine.Table
	haveBusy bool
	why      map[int]string // id -> why it still waited at the last pass
}

type stretchPt struct {
	t time.Time
	c *[2]uint64
}

func New(d store.Dirs) *Leader {
	return &Leader{d: d, clocks: map[string]float64{}, peaks: map[int]float64{}, meters: map[int]*machine.CpuMeter{},
		used: map[int][]sample{}, unsaved: map[int]store.Job{}, last: time.Now(), machAt: time.Now().Add(-time.Hour),
		tidied: time.Now().Add(-time.Hour)}
}

func key(id int, what string) string { return strconv.Itoa(id) + ":" + what }

// tick is seconds what has been true of job since a pass first saw it.
func (l *Leader) tick(j store.Job, what string) float64 {
	k := key(j.ID(), what)
	if v, ok := l.clocks[k]; ok {
		l.clocks[k] = v + l.gap
	} else {
		l.clocks[k] = 0
	}
	return l.clocks[k]
}

// save: on a full disk the job is kept here instead, for the job that filled it still has to be stopped.
func (l *Leader) save(j store.Job) {
	if err := store.WriteJSON(l.d.JobPath(j.ID()), j); err != nil {
		l.unsaved[j.ID()] = j
		note("#%d not saved: %v", j.ID(), err)
		return
	}
	delete(l.unsaved, j.ID())
}

func (l *Leader) record(j store.Job, event string, at float64, more map[string]any) {
	if err := l.d.Record(j, event, at, more); err != nil {
		note("#%d %s, not recorded: %v", j.ID(), event, err)
	}
}

// usage is the seconds job ran, the CPU seconds it used and the most memory it held in GB, as far as it was watched.
func (l *Leader) usage(j store.Job) (ran, cpu, peak float64) {
	ran, cpu = j.F("ran"), j.F("cpu_sec")
	if u := l.used[j.ID()]; len(u) > 0 {
		ran, cpu = u[len(u)-1].ran, u[len(u)-1].cpu
	}
	return ran, cpu, math.Max(l.peaks[j.ID()], j.F("peak_gb"))
}

func round(x float64, places int) float64 {
	p := math.Pow(10, float64(places))
	return math.Round(x*p) / p
}

// drop: the job is over, and its room is free.
func (l *Leader) drop(j store.Job) {
	id := j.ID()
	var end map[string]any
	if !store.ReadJSON(filepath.Join(l.d.Ended, fmt.Sprintf("%d.json", id)), &end) {
		store.ReadJSON(filepath.Join(l.d.Runs, fmt.Sprintf("%d.json", id)), &end)
	}
	_, cpu, peak := l.usage(j)
	why, _ := stopMark(j)["why"].(string)
	if _, ok := end["code"]; why == "" && !ok {
		why = "killed"
	}
	at, _ := end["ended"].(float64)
	more := map[string]any{"exit": end["code"], "cpu_sec": round(cpu, 1), "peak_gb": round(peak, 2), "why": why}
	for _, k := range []string{"image", "image_id"} {
		if v, _ := end[k].(string); v != "" {
			more[k] = v
		}
	}
	l.record(j, "ended", at, more)
	if j.Has("started") {
		if _, err := os.Stat(filepath.Join(l.d.Ended, fmt.Sprintf("%d.json", id))); err != nil {
			rec := map[string]any{"id": id, "started": j["started"], "ended": float64(time.Now().UnixNano()) / 1e9, "pgid": j["pgid"]}
			_ = store.WriteJSON(filepath.Join(l.d.Ended, fmt.Sprintf("%d.json", id)), rec)
		}
		l.learn(j)
	}
	os.Remove(l.d.JobPath(id))
	os.Remove(filepath.Join(l.d.Runs, fmt.Sprintf("%d.json", id)))
	for k := range l.clocks {
		if strings.HasPrefix(k, strconv.Itoa(id)+":") {
			delete(l.clocks, k)
		}
	}
	delete(l.peaks, id)
	delete(l.meters, id)
	delete(l.used, id)
	delete(l.unsaved, id)
}

func (l *Leader) learn(j store.Job) {
	sig := j.S("sig")
	if sig == "" {
		return
	}
	ran, cpu, peak := l.usage(j)
	var cores *float64
	if ran >= taught() {
		c := cpu / ran
		cores = &c
	}
	var mem *float64
	if peak != 0 {
		mem = &peak
	}
	for _, it := range []struct {
		path string
		seen *float64
	}{{l.d.Learned, mem}, {l.d.LearnedCores, cores}} {
		if it.seen == nil {
			continue
		}
		learned := map[string][]float64{}
		store.ReadJSON(it.path, &learned)
		learned[sig] = append(learned[sig], math.Round(*it.seen*100)/100)
		if n := len(learned[sig]); n > KeepRuns {
			learned[sig] = learned[sig][n-KeepRuns:]
		}
		_ = store.WriteJSON(it.path, learned)
	}
}

// book: once a job has been watched for settled seconds it books the cores it uses.
func (l *Leader) book(j store.Job, ran float64, pids map[int]bool, t machine.Table) {
	id := j.ID()
	m := l.meters[id]
	if m == nil {
		m = machine.NewCpuMeter()
		l.meters[id] = m
		m.Read(pids, t)
		m.Total = math.Max(m.Total, j.F("cpu_sec"))
	}
	u := append(l.used[id], sample{ran, m.Read(pids, t)})
	for len(u) > 1 && ran-u[1].ran >= settled() {
		u = u[1:]
	}
	l.used[id] = u
	since, before, total := u[0].ran, u[0].cpu, u[len(u)-1].cpu
	j["cpu_sec"] = math.Round(total*10) / 10
	if idle(u, ran) {
		j["idle"] = true
		if len(u) > 1 {
			j["idle_sec"] = math.Round((j.F("idle_sec")+ran-u[len(u)-2].ran)*10) / 10
		}
	} else {
		delete(j, "idle")
	}
	if ran-since >= settled() {
		uses := math.Max(math.Max(total/ran, (total-before)/(ran-since)), math.Max(j.F("known_cores"), LeastCores))
		if !j.Has("cores") {
			j["cores"] = j["req_cores"]
		}
		j["req_cores"] = math.Round(math.Min(j.F("cores"), uses)*100) / 100
	}
}

// idle: the job's processes used next to no CPU over the last idleAfter seconds. It waits for a lock, a shared build
// or another job, and books only the memory it holds until it goes on: the known cores of its kind would keep others
// waiting behind a job that waits itself.
func idle(u []sample, ran float64) bool {
	w := math.Min(idleAfter(), settled())
	for i := len(u) - 1; i >= 0; i-- {
		if u[i].ran <= ran-w {
			return (u[len(u)-1].cpu-u[i].cpu)/(ran-u[i].ran) < IdleCores
		}
	}
	return false
}

// coming: the cores a job has booked and the CPU reading over the last sec seconds does not show yet.
func (l *Leader) coming(j store.Job, sec float64) float64 {
	ran := j.F("ran")
	if ran >= YoungSec || j.B("idle") {
		return 0
	}
	u := l.used[j.ID()]
	if len(u) == 0 {
		u = []sample{{0, 0}}
	}
	before := 0.0
	for i := len(u) - 1; i >= 0; i-- {
		if u[i].ran <= ran-sec {
			before = u[i].cpu
			break
		}
	}
	return math.Max(0, j.F("req_cores")-(u[len(u)-1].cpu-before)/math.Max(sec, PassSec))
}

func (l *Leader) idleCores(running []store.Job) float64 {
	if len(l.stretch) == 0 {
		return math.Inf(1)
	}
	first, last := l.stretch[0], l.stretch[len(l.stretch)-1]
	sec := last.t.Sub(first.t).Seconds()
	busy := machine.BusyPct(first.c, last.c)
	if busy < 0 {
		return math.Inf(1)
	}
	l.mach.CoresBusy = math.Round(busy/100*float64(l.mach.CPUs)*10) / 10
	free := machine.CoresToFill(l.mach) - l.mach.CoresBusy
	for _, j := range running {
		free -= l.coming(j, sec)
	}
	return free
}

func stopMark(j store.Job) map[string]any { return j.Map("stop") }

// stop marks a job to be stopped. The mark is on disk before any signal, so its queue process knows why it ended.
func (l *Leader) stop(j store.Job, why, text string) {
	if stopMark(j) == nil {
		j["stop"] = map[string]any{"why": why, "text": text}
		l.save(j)
	}
}

func (l *Leader) press(j store.Job, pids map[int]bool) {
	s := stopMark(j)
	ps := keys(pids)
	if s["asked"] != true {
		s["asked"] = true
		l.save(j)
		SignalAll(ps, syscall.SIGTERM)
	} else if l.tick(j, "stopping") > killAfter() {
		SignalAll(ps, syscall.SIGKILL)
	}
}

func keys(m map[int]bool) []int {
	var out []int
	for k := range m {
		out = append(out, k)
	}
	return out
}

func (l *Leader) tend(j store.Job) {
	living := l.d.Alive(j)
	if !living {
		l.table = machine.Processes() // older than its last breath, the table may miss what it just started
	}
	t := l.table
	if t == nil {
		return
	}
	var run map[string]any
	store.ReadJSON(filepath.Join(l.d.Runs, fmt.Sprintf("%d.json", j.ID())), &run)
	if run != nil && !j.Has("pgid") {
		j["pgid"], j["pgid_start"] = run["pgid"], run["start"]
		l.save(j)
	}
	pids := map[int]bool{}
	if j.Has("pgid") {
		pids = machine.Family(j.I("pgid"), j.F("pgid_start"), t)
	}
	switch {
	case !living:
		if len(pids) == 0 {
			l.drop(j)
			return
		}
		l.stop(j, "orphan", "what it left running was stopped")
	case j.B("held"):
		l.measureHeld(j, t)
		return
	case run == nil:
		extra := 0.0
		if j.B("calm") {
			extra = j.F("calm_minutes") * 60
		}
		if l.tick(j, "unlaunched") > unlaunched()+extra {
			l.killRunner(j)
		}
		return
	default:
		l.limit(j, pids, t)
	}
	if stopMark(j) != nil && len(pids) > 0 {
		l.press(j, pids)
	}
}

func (l *Leader) measureHeld(j store.Job, t machine.Table) {
	l.book(j, j.F("ran"), machine.Family(j.I("pid"), 0, t), t)
	if l.tick(j, "unsaved") >= SaveRanSec {
		l.save(j)
		l.clocks[key(j.ID(), "unsaved")] = 0
	}
}

func (l *Leader) limit(j store.Job, pids map[int]bool, t machine.Table) {
	if len(pids) == 0 {
		if l.tick(j, "empty") > emptySec() {
			l.killRunner(j)
		}
		return
	}
	delete(l.clocks, key(j.ID(), "empty"))
	ran := j.F("ran") + l.tick(j, "unsaved")
	gb := 0.0
	for p := range pids {
		gb += machine.FootprintGB(p, t)
	}
	l.book(j, ran, pids, t)
	l.peaks[j.ID()] = math.Max(gb, func() float64 {
		if v, ok := l.peaks[j.ID()]; ok {
			return v
		}
		return j.F("peak_gb")
	}())
	sj := ToSched(j)
	switch {
	case ran > sched.LimitSec(sj):
		l.stop(j, "timeout", fmt.Sprintf("ran past %g minutes; stopping it", j.F("timeout_min")))
	case gb > CeilingGB(j):
		l.stop(j, "memory", fmt.Sprintf("stopped: %.1f GB of memory exceeds its hard ceiling %.1f GB", gb, CeilingGB(j)))
	}
	if l.clocks[key(j.ID(), "unsaved")] >= SaveRanSec {
		j["ran"], j["peak_gb"] = math.Round(ran*10)/10, math.Round(l.peaks[j.ID()]*100)/100
		l.save(j)
		l.clocks[key(j.ID(), "unsaved")] = 0
	}
	j["ran"], j["now_gb"], j["now_processes"] = ran, gb, len(pids)
}

// killRunner: the job's queue process holds its lock but does nothing. With it gone the job clears like any other.
func (l *Leader) killRunner(j store.Job) {
	pid := j.I("holder")
	if pid == 0 {
		pid = j.I("pid")
	}
	if p, ok := l.table[pid]; ok && machine.SameStart(p.Start, j.F("pid_start")) {
		note("#%d: its queue process %d holds the lock but does nothing; killing it", j.ID(), pid)
		SignalAll([]int{pid}, syscall.SIGKILL)
	}
}

// relieve: only when the machine is out of memory or nearly out of processes does it stop a job.
func (l *Leader) relieve(running []store.Job) {
	for _, j := range running {
		if stopMark(j) != nil {
			return
		}
	}
	count, limit := l.mach.Processes, l.mach.ProcessLimit
	var most store.Job
	for _, j := range running {
		if most == nil || j.F("now_processes") > most.F("now_processes") {
			most = j
		}
	}
	if limit > 0 && most != nil && float64(count) > RunawayShare*float64(limit) && most.F("now_processes") > float64(count)/2 {
		l.stop(most, "processes", fmt.Sprintf("stopped: it held %d of the %d processes this machine allows", most.I("now_processes"), limit))
		return
	}
	if l.mach.MemoryPressure <= machine.Critical {
		return
	}
	var over store.Job
	for _, j := range running {
		if over == nil || j.F("now_gb")-j.F("req_ram_gb") > over.F("now_gb")-over.F("req_ram_gb") {
			over = j
		}
	}
	if over != nil && over.F("now_gb") > over.F("req_ram_gb") {
		l.stop(over, "pressure", fmt.Sprintf("stopped: the machine ran out of memory and it held %.1f GB after reserving %.1f", over.F("now_gb"), over.F("req_ram_gb")))
	}
}

// heed applies what people asked for.
func (l *Leader) heed(jobs map[int]store.Job) {
	ents, _ := os.ReadDir(l.d.Requests)
	var names []string
	for _, e := range ents {
		if strings.HasSuffix(e.Name(), ".json") {
			names = append(names, e.Name())
		}
	}
	sort.Strings(names)
	for _, n := range names {
		f := filepath.Join(l.d.Requests, n)
		var r map[string]any
		store.ReadJSON(f, &r)
		id := 0
		if v, ok := r["id"].(float64); ok {
			id = int(v)
		}
		j := jobs[id]
		set, _ := r["set"].(map[string]any)
		switch {
		case j != nil && r["place"] != nil:
			if j.S("state") == "waiting" {
				p, _ := r["place"].(map[string]any)
				placed := map[string]any{"since": float64(time.Now().UnixNano()) / 1e9}
				for k, v := range p {
					placed[k] = v
				}
				j["state"], j["placed"] = "placed", placed
				l.save(j)
				event := "queued"
				if r["starts"] == true {
					event = "started"
				}
				l.record(j, event, 0, map[string]any{"host": p["host"]})
			}
		case j != nil && r["note"] != nil:
			for k, v := range r["note"].(map[string]any) {
				j[k] = v
			}
			l.save(j)
		case j != nil && r["unplace"] != nil:
			if j.S("state") == "placed" {
				j["state"] = "waiting"
				delete(j, "placed")
				for k, v := range set {
					j[k] = v
				}
				l.save(j)
				l.record(j, "queued", 0, map[string]any{"why": j.S("placement")})
			}
		case j != nil && r["rm"] != nil:
			switch {
			case j.S("state") == "placed":
				SignalAll([]int{j.I("pid")}, syscall.SIGTERM)
			case j.S("state") == "waiting":
				os.Remove(l.d.JobPath(id))
				l.record(j, "ended", 0, map[string]any{"why": "removed"})
				delete(jobs, id)
			case j.B("held"):
				if j.Has("holder") {
					SignalAll([]int{j.I("holder")}, syscall.SIGTERM)
				}
			default:
				l.stop(j, "removed", "stopped: somebody took it out of the queue")
			}
		case j != nil:
			for k, v := range set {
				if v == nil {
					delete(j, k)
				} else {
					j[k] = v
				}
			}
			if _, a := set["priority"]; a {
				j["at"] = OrderNumber(j)
			} else if _, b := set["due_at"]; b {
				j["at"] = OrderNumber(j)
			}
			l.save(j)
		}
		os.Remove(f)
	}
}

// TimeHeld: nothing counts the time of room somebody holds, so it is all of the time since.
func TimeHeld(j store.Job) {
	if j.B("held") && j.Has("started") {
		j["ran"] = float64(time.Now().UnixNano())/1e9 - j.F("started")
	}
}

func (l *Leader) onePass() bool {
	now := time.Now()
	l.gap = math.Min(math.Max(0, now.Sub(l.last).Seconds()), MaxGapSec)
	l.last = now
	l.d.Touch()
	if now.Sub(l.machAt).Seconds() >= ReadMachine {
		l.mach, l.machAt = machine.Read(), now
	} else {
		l.mach.MemoryPressure = machine.MemoryPressure()
	}
	ticks := machine.CPUTicks()
	if b := machine.BusyPct(l.ticks, ticks); b >= 0 {
		l.busy, l.haveBusy = b, true
	}
	l.ticks = ticks
	l.stretch = append(l.stretch, stretchPt{now, ticks})
	for len(l.stretch) > 1 && now.Sub(l.stretch[1].t).Seconds() >= BusySec {
		l.stretch = l.stretch[1:]
	}
	l.mach.Processes, l.mach.ProcessLimit = machine.ProcessCount()

	jobs := map[int]store.Job{}
	for _, j := range l.d.ReadJobs() {
		if u, ok := l.unsaved[j.ID()]; ok {
			j = u
		}
		jobs[j.ID()] = j
	}
	var unread []int
	for _, i := range l.d.JobIDs() {
		if jobs[i] == nil {
			unread = append(unread, i)
		}
	}
	for _, i := range unread { // a power cut leaves empty files, and one nobody holds would keep the queue shut for ever
		if locked, _ := store.LockedElsewhere(filepath.Join(l.d.Locks, strconv.Itoa(i))); !locked {
			var x any
			if !store.ReadJSON(l.d.JobPath(i), &x) {
				os.Remove(l.d.JobPath(i))
			}
		}
	}
	for _, j := range jobs {
		TimeHeld(j)
	}
	l.heed(jobs)
	var waiting, running []store.Job
	for _, j := range sortedJobs(jobs) {
		if j.S("state") == "running" {
			running = append(running, j)
		}
	}
	l.table = nil
	if len(running) > 0 {
		l.table = machine.Processes()
	}
	for _, j := range running {
		l.tend(j)
	}
	l.relieve(running)
	for _, j := range sortedJobs(jobs) {
		if j.S("state") != "waiting" {
			continue
		}
		if _, err := os.Stat(l.d.JobPath(j.ID())); err != nil {
			continue
		}
		if l.d.Alive(j) {
			waiting = append(waiting, j)
		} else {
			l.drop(j)
		}
	}
	for _, j := range sortedJobs(jobs) {
		if j.S("state") == "placed" && !l.d.Alive(j) {
			l.drop(j) // the queue process that sent it is gone, and with it the command there
		}
	}
	var still []store.Job
	for _, j := range running {
		if _, err := os.Stat(l.d.JobPath(j.ID())); err == nil {
			still = append(still, j)
		}
	}
	running = still
	rules := machine.PolicyOf(l.mach)
	barred := map[int]string{}
	for _, j := range waiting {
		if rank(j.S("priority")) < rank(rules.Floor) {
			barred[j.ID()] = rules.Reason
		}
		if why := j.S("readying"); why != "" { // what its queue client gets ready first, such as cno
			barred[j.ID()] = why
		}
	}
	wj, rj := toSched(waiting), toSched(running)
	start, why := sched.Plan(wj, rj, sched.Budget{Cores: rules.Cores, RAM: rules.RAM}, float64(time.Now().UnixNano())/1e9, barred, rules.Stop, l.idleCores(running))
	started := map[int]bool{}
	if len(unread) == 0 {
		for _, s := range start {
			j := jobs[s.ID]
			j["state"], j["started"] = "running", float64(time.Now().UnixNano())/1e9
			_ = store.WriteJSON(l.d.JobPath(j.ID()), j) // on a full disk nothing starts: its queue process could not know
			l.record(j, "started", j.F("started"), map[string]any{"why": l.why[j.ID()]})
			started[s.ID] = true
		}
	}
	l.why = why
	if now.Sub(l.tidied).Seconds() >= TidySec {
		l.tidied = now
		l.tidy()
	}
	all := append(append([]sched.Job{}, rj...), filterStart(start)...)
	u := sched.Used(all)
	var order, runIDs []int
	for _, s := range sched.InLine(wj) {
		if !inStart(start, s.ID) {
			order = append(order, s.ID)
		}
	}
	for _, s := range all {
		runIDs = append(runIDs, s.ID)
	}
	whyOut := map[string]string{}
	for k, v := range why {
		whyOut[strconv.Itoa(k)] = v
	}
	var busy any
	if l.haveBusy {
		busy = l.busy
	}
	_ = store.WriteJSON(l.d.Line, map[string]any{"beat": machine.Clock(), "order": nonNil(order), "why": whyOut, "running": nonNil(runIDs),
		"cpu_busy_pct": busy, "machine": l.mach, "mode": rules.Mode, "reason": rules.Reason, "stop": rules.Stop,
		"budget": []float64{rules.Cores, rules.RAM}, "used": []float64{u.Cores, u.RAM}})
	return len(jobs) > 0
}

func nonNil(x []int) []int {
	if x == nil {
		return []int{}
	}
	return x
}

func filterStart(s []sched.Job) []sched.Job { return s }

func inStart(start []sched.Job, id int) bool {
	for _, s := range start {
		if s.ID == id {
			return true
		}
	}
	return false
}

func toSched(js []store.Job) []sched.Job {
	out := make([]sched.Job, 0, len(js))
	for _, j := range js {
		out = append(out, ToSched(j))
	}
	return out
}

func sortedJobs(m map[int]store.Job) []store.Job {
	var out []store.Job
	for _, j := range m {
		out = append(out, j)
	}
	sort.Slice(out, func(a, b int) bool { return out[a].ID() < out[b].ID() })
	return out
}

func (l *Leader) tidy() {
	ids := map[int]bool{}
	for _, i := range l.d.JobIDs() {
		ids[i] = true
	}
	ents, _ := os.ReadDir(l.d.Locks)
	var locks []int
	for _, e := range ents {
		if n, err := strconv.Atoi(e.Name()); err == nil {
			locks = append(locks, n)
		}
	}
	sort.Sort(sort.Reverse(sort.IntSlice(locks)))
	if len(locks) > KeepLocks {
		for _, i := range locks[KeepLocks:] { // the newest stay: they are what keeps ids from being used twice
			if !ids[i] {
				os.Remove(filepath.Join(l.d.Locks, strconv.Itoa(i)))
			}
		}
	}
	for _, i := range l.d.RunIDs() {
		if !ids[i] {
			os.Remove(filepath.Join(l.d.Runs, fmt.Sprintf("%d.json", i)))
		}
	}
	qlog.Prune(ids)
	lg := filepath.Join(l.d.Root, "leader.log")
	if st, err := os.Stat(lg); err == nil && st.Size() > 1<<20 {
		_ = os.Truncate(lg, 0)
	}
}

// Holds: the open file turn is still the leader's lock file.
func holds(d store.Dirs, turn *os.File) bool {
	a, err := turn.Stat()
	if err != nil {
		return false
	}
	b, err := os.Stat(d.Leader)
	return err == nil && os.SameFile(a, b)
}

// Lead works until there are no jobs, or until the lock turn is no longer the queue's.
//
// It also ends when its own program has been replaced and the new one checks out: then the new one takes over in place.
func (l *Leader) Lead(turn *os.File) {
	_ = store.WriteJSON(l.d.LeaderInfo, map[string]any{"pid": os.Getpid(), "start": machine.Started(os.Getpid())})
	mine, refused := loaded, ""
	for {
		busy := true
		func() {
			defer func() {
				if r := recover(); r != nil {
					note("pass failed: %v", r)
				}
			}()
			busy = l.onePass()
		}()
		if !holds(l.d, turn) {
			return
		}
		if !busy && len(l.d.JobIDs()) == 0 && !anyRequests(l.d) {
			os.Remove(l.d.LeaderInfo)
			return
		}
		if found := signature(); found != mine && found != refused {
			time.Sleep(time.Duration(PassSec * float64(time.Second))) // the install may still be writing it
			if found == signature() {
				check := exec.Command(program, "lead", "--check")
				if _, err := runFor(check, 60*time.Second); err == nil {
					_ = syscall.Exec(program, []string{program, "lead", "--serve"}, os.Environ())
				}
				note("the new %s fails its own check; the old one stays", types.Name)
				refused = found
			}
		}
		time.Sleep(time.Duration(PassSec * float64(time.Second)))
	}
}

// program is this leader's own executable, named as it was started: a new build installed there replaces it.
var program = func() string { p, _ := os.Executable(); return p }()

// signature is the program file's modification time and size, "" when it is missing.
func signature() string {
	st, err := os.Stat(program)
	if err != nil {
		return ""
	}
	return fmt.Sprintf("%d/%d", st.ModTime().UnixNano(), st.Size())
}

var loaded = signature() // taken before anything can change under a leader that has just started

func runFor(cmd *exec.Cmd, timeout time.Duration) (string, error) {
	var out strings.Builder
	cmd.Stdout, cmd.Stderr = &out, &out
	if err := cmd.Start(); err != nil {
		return "", err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case err := <-done:
		return out.String(), err
	case <-time.After(timeout):
		_ = cmd.Process.Kill()
		<-done
		return out.String(), os.ErrDeadlineExceeded
	}
}

func anyRequests(d store.Dirs) bool {
	ents, _ := os.ReadDir(d.Requests)
	for _, e := range ents {
		if strings.HasSuffix(e.Name(), ".json") {
			return true
		}
	}
	return false
}

// Main is `lead`: take the leader lock and work. `lead --check` plans once, which a new build must pass before it
// replaces the leader; `lead --serve` is the replacement, which keeps the process, and the session, it is given.
func Main(d store.Dirs, args []string) {
	d.Make()
	if len(args) == 1 && args[0] == "--check" {
		var waiting, running []store.Job
		for _, j := range d.ReadJobs() {
			switch j.S("state") {
			case "waiting":
				waiting = append(waiting, j)
			case "running":
				running = append(running, j)
			}
		}
		rules := machine.PolicyOf(machine.Read())
		sched.Plan(toSched(waiting), toSched(running), sched.Budget{Cores: rules.Cores, RAM: rules.RAM}, float64(time.Now().UnixNano())/1e9,
			map[int]string{}, rules.Stop, 0)
		return
	}
	f, err := os.OpenFile(d.Leader, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return
	}
	until := time.Now().Add(2 * time.Second)
	for !store.TryLock(f, syscall.LOCK_EX) { // a queue process looking whether there is a leader holds it for a moment
		if time.Now().After(until) {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	New(d).Lead(f)
}
